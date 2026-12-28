package com.tavern.remote

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.CopyOnWriteArraySet
import java.util.concurrent.Executors
import java.util.concurrent.ScheduledExecutorService
import java.util.concurrent.ScheduledFuture
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

data class RuntimeSnapshot(
    val running: Boolean = false,
    val bindingGeneration: String = "",
    val hostIdentity: String = "",
    val gatewayPort: Int = 0,
    val route: UpstreamRoute = UpstreamRoute(RouteMode.OFFLINE, "", 0),
    val hostReachable: Boolean = false,
    val easyTierStatus: EasyTierManager.StatusSnapshot = EasyTierManager.StatusSnapshot(
        state = EasyTierManager.State.STOPPED,
        running = false,
        localPort = 0,
        binaryAvailable = false,
        errorMessage = "",
        stderrTail = emptyList(),
    ),
    val sseConnected: Boolean = false,
    val authInvalid: Boolean = false,
    val lastError: String = "",
) {
    fun toBridgeConnectionJson(): String = route.toConnectionInfoJson()

    fun matches(profile: RemoteProfile): Boolean =
        profile.instanceId.isNotBlank() && bindingGeneration.isNotBlank() && bindingGeneration == profile.bindingGeneration &&
            hostIdentity == profile.hostIdentity

    fun resolveWebUrl(profile: RemoteProfile?): String? {
        if (profile == null || !matches(profile) || !running || !hostReachable || authInvalid ||
            route.mode == RouteMode.OFFLINE) return null
        val customTarget = profile.resolveCustomTarget()
        if (customTarget is CustomTarget.DirectHttps) {
            return customTarget.baseUrl
        }
        return if (gatewayPort in 1..65535) "http://127.0.0.1:$gatewayPort" else null
    }
}

object RemoteRuntimeBus {
    val snapshot = AtomicReference(RuntimeSnapshot())
    val isMainForeground = AtomicBoolean(false)
    private val listeners = CopyOnWriteArraySet<(RuntimeSnapshot) -> Unit>()

    fun addListener(listener: (RuntimeSnapshot) -> Unit) {
        listeners.add(listener)
        listener(snapshot.get())
    }

    fun removeListener(listener: (RuntimeSnapshot) -> Unit) {
        listeners.remove(listener)
    }

    fun publish(next: RuntimeSnapshot) {
        snapshot.set(next)
        for (listener in listeners) {
            try {
                listener(next)
            } catch (_: Exception) {
            }
        }
    }
}

class RemoteForegroundService : Service() {

    private lateinit var store: PairingConfigStore
    private lateinit var easyTierManager: EasyTierManager
    private lateinit var gateway: LocalGateway
    private lateinit var notificationManager: NotificationManager

    private val controlExecutor: ScheduledExecutorService = Executors.newSingleThreadScheduledExecutor { r ->
        Thread(r, "tavern-remote-ctrl").apply { isDaemon = true }
    }
    private val activeProfile = AtomicReference<RemoteProfile?>(null)
    private val sseGeneration = AtomicLong(0L)
    private val sseRunning = AtomicBoolean(false)
    private val sseConnected = AtomicBoolean(false)
    private val authInvalid = AtomicBoolean(false)
    private val hostReachable = AtomicBoolean(false)
    private val sseConnection = AtomicReference<HttpURLConnection?>(null)
    private val sseLock = Any()
    private val stopped = AtomicBoolean(false)
    private val seenEventIds = LinkedHashSet<String>()
    private var cursorBinding = ""
    private var lastEventId = ""

    @Volatile
    private var easyTierLocalPort: Int = 0

    @Volatile
    private var reprobeFuture: ScheduledFuture<*>? = null

    @Volatile
    private var sseThread: Thread? = null

    @Volatile
    private var networkCallbackRegistered = false

    @Volatile
    private var lastErrorMessage: String = ""

    @Volatile
    private var lastNetworkSignature: String = ""

    private val networkCallback = object : ConnectivityManager.NetworkCallback() {
        override fun onAvailable(network: Network) {
            lastNetworkSignature = ""
            scheduleReprobe(250L)
        }

        override fun onLost(network: Network) {
            lastNetworkSignature = ""
            scheduleReprobe(250L)
        }

        override fun onCapabilitiesChanged(network: Network, networkCapabilities: NetworkCapabilities) {
            val sig = buildString {
                append(networkCapabilities.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)).append(':')
                append(networkCapabilities.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)).append(':')
                append(networkCapabilities.hasTransport(NetworkCapabilities.TRANSPORT_ETHERNET)).append(':')
                append(networkCapabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)).append(':')
                append(networkCapabilities.hasCapability(NetworkCapabilities.NET_CAPABILITY_VALIDATED))
            }
            if (sig != lastNetworkSignature) {
                lastNetworkSignature = sig
                scheduleReprobe(350L)
            }
        }
    }

    override fun onCreate() {
        super.onCreate()
        store = PairingConfigStore(this)
        easyTierManager = EasyTierManager(this)
        notificationManager = getSystemService(Context.NOTIFICATION_SERVICE) as NotificationManager
        gateway = LocalGateway(
            onRouteChanged = {
                // A selected candidate is not yet a verified route.
                stopSseLoop()
                hostReachable.set(false)
            },
            onUpstreamConnectFailed = { failedRoute ->
                val binding = activeProfile.get()
                if (!controlExecutor.isShutdown) runCatching {
                    controlExecutor.execute {
                        if (binding != null && activeProfile.get() === binding && gateway.activeRoute === failedRoute) {
                            stopSseLoop()
                            hostReachable.set(false)
                            lastErrorMessage = "电脑端未开启远程访问或已离线"
                            publishSnapshot()
                            scheduleReprobe(200L)
                        }
                    }
                }
            },
        )

        createNotificationChannels()
        registerNetworkCallbackSafe()
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val action = intent?.action ?: ACTION_START_OR_RELOAD
        if (action == ACTION_DISCONNECT) {
            stopRuntimeAndSelf()
            return START_NOT_STICKY
        }

        stopped.set(false)
        startForegroundCompat(buildConnectionNotification(connectionLabel()))

        when (action) {
            ACTION_REPROBE -> scheduleReprobe(0L)
            else -> controlExecutor.execute { applySavedProfile() }
        }
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        stopped.set(true)
        unregisterNetworkCallbackSafe()
        activeProfile.set(null)
        stopSseLoop()
        reprobeFuture?.cancel(false)
        reprobeFuture = null
        gateway.stop()
        easyTierManager.stop()
        controlExecutor.shutdownNow()
        RemoteRuntimeBus.publish(RuntimeSnapshot())
        super.onDestroy()
    }

    private fun stopRuntimeAndSelf() {
        stopped.set(true)
        activeProfile.set(null)
        stopSseLoop()
        reprobeFuture?.cancel(false)
        gateway.stop()
        easyTierManager.stop()
        RemoteRuntimeBus.publish(RuntimeSnapshot())
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.N) {
            stopForeground(STOP_FOREGROUND_REMOVE)
        } else {
            @Suppress("DEPRECATION")
            stopForeground(true)
        }
        stopSelf()
    }

    private fun applySavedProfile() {
        if (stopped.get()) return
        val profile = store.loadProfile()
        if (profile == null) {
            stopRuntimeAndSelf()
            return
        }
        val previous = activeProfile.get()
        if (previous == profile && gateway.boundPort > 0) {
            reprobeNow(previous)
            return
        }
        stopSseLoop()
        activeProfile.set(null)
        reprobeFuture?.cancel(false)
        hostReachable.set(false)
        authInvalid.set(false)
        lastErrorMessage = ""
        val replacing = previous != null && (previous.bindingGeneration != profile.bindingGeneration ||
            previous.hostIdentity != profile.hostIdentity)
        if (replacing) {
            gateway.stop()
            easyTierManager.stop()
            RemoteRuntimeBus.publish(RuntimeSnapshot())
        }
        if (stopped.get()) return
        activeProfile.set(profile)
        publishSnapshot()

        if (gateway.boundPort <= 0) {
            try {
                gateway.start(if (replacing) 0 else LocalGateway.DEFAULT_GATEWAY_PORT)
            } catch (exc: Exception) {
                lastErrorMessage = "本地网关启动失败: ${exc.message}"
                publishSnapshot()
                return
            }
        }

        val customTarget = profile.resolveCustomTarget()
        val etCfg = profile.easytier
        easyTierLocalPort = if (customTarget == null && etCfg != null && etCfg.enabled) {
            easyTierManager.start(etCfg, profile.remotePort)
        } else {
            easyTierManager.stop()
            0
        }

        if (stopped.get() || activeProfile.get() !== profile) {
            gateway.stop()
            easyTierManager.stop()
            return
        }
        reprobeNow(profile)
    }

    private fun scheduleReprobe(delayMs: Long) {
        if (stopped.get() || controlExecutor.isShutdown) return
        reprobeFuture?.cancel(false)
        reprobeFuture = controlExecutor.schedule(
            {
                if (stopped.get()) return@schedule
                val profile = activeProfile.get()
                if (gateway.boundPort <= 0 || profile == null) applySavedProfile() else reprobeNow(profile)
            },
            delayMs.coerceAtLeast(0L),
            TimeUnit.MILLISECONDS,
        )
    }

    private fun reprobeNow(profile: RemoteProfile) {
        val etAvailable = easyTierManager.isBinaryAvailable() && easyTierLocalPort in 1..65535
        val selected = gateway.probeAndSelectRoute(
            profile = profile,
            easyTierLocalPort = easyTierLocalPort,
            probeTimeoutMs = LocalGateway.DEFAULT_PROBE_TIMEOUT_MS,
            easyTierReady = etAvailable,
        ) { candidate ->
            // The LAN race already checked the peer identity.
            candidate.mode == RouteMode.WIFI || LocalGateway.probeRoute(profile, candidate)
        }
        val reachable = selected.mode != RouteMode.OFFLINE
        // Teardown can run on the main thread while a LAN or tunnel ping is in flight.
        if (activeProfile.get() !== profile) return
        hostReachable.set(reachable)

        if (!reachable) {
            stopSseLoop()
            val etSnap = easyTierManager.statusSnapshot()
            if (profile.easytier?.enabled == true && etSnap.errorMessage.isNotBlank()) {
                lastErrorMessage = etSnap.errorMessage
            } else {
                lastErrorMessage = "电脑端未开启远程访问或暂未在线"
            }
            if (activeProfile.get() != null) {
                scheduleReprobe(4000L)
            }
        } else {
            if (!authInvalid.get()) lastErrorMessage = ""
            if (profile.deviceToken.isNotBlank() && !sseRunning.get()) startSseLoop(profile)
        }
        publishSnapshot()
    }

    private fun publishSnapshot() = synchronized(sseLock) {
        val profile = activeProfile.get() ?: return
        if (stopped.get()) return
        updateForegroundNotification()
        RemoteRuntimeBus.publish(
            RuntimeSnapshot(
                running = gateway.boundPort > 0,
                bindingGeneration = profile.bindingGeneration,
                hostIdentity = profile.hostIdentity,
                gatewayPort = gateway.boundPort,
                route = gateway.activeRoute,
                hostReachable = hostReachable.get(),
                easyTierStatus = easyTierManager.statusSnapshot(),
                sseConnected = sseConnected.get(),
                authInvalid = authInvalid.get(),
                lastError = lastErrorMessage,
            ),
        )
    }

    private fun startSseLoop(profile: RemoteProfile) = synchronized(sseLock) {
        if (stopped.get() || activeProfile.get() !== profile || sseRunning.get()) return
        val gen = sseGeneration.incrementAndGet()
        sseRunning.set(true)
        sseThread = Thread({ runSseLoop(gen, profile) }, "tavern-remote-sse").apply {
            isDaemon = true
            start()
        }
    }

    private fun stopSseLoop() {
        val (oldThread, oldConnection) = synchronized(sseLock) {
            sseGeneration.incrementAndGet()
            sseRunning.set(false)
            sseConnected.set(false)
            val thread = sseThread
            sseThread = null
            thread to sseConnection.getAndSet(null)
        }
        runCatching { oldConnection?.disconnect() }
        oldThread?.interrupt()
        if (oldThread != null && oldThread !== Thread.currentThread()) {
            try {
                oldThread.join(500)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }
    }

    private fun withCurrentSse(generation: Long, action: () -> Unit): Boolean = synchronized(sseLock) {
        if (generation != sseGeneration.get() || !sseRunning.get() || stopped.get()) return false
        action()
        true
    }

    private fun runSseLoop(myGeneration: Long, profile: RemoteProfile) {
        var backoffMs = 1000L
        var reconnect = false
        try {
            while (sseRunning.get() && sseGeneration.get() == myGeneration && !Thread.currentThread().isInterrupted) {
                val streamBase = when (val target = profile.resolveCustomTarget()) {
                    is CustomTarget.DirectHttps -> target.baseUrl
                    else -> "http://127.0.0.1:${gateway.boundPort}"
                }
                var conn: HttpURLConnection? = null
                try {
                    // A reconnect may beat the scheduled route reprobe after a network change.
                    if (reconnect && !LocalGateway.probeRoute(profile, gateway.activeRoute)) break
                    reconnect = true
                    val cursor = synchronized(sseLock) {
                        if (sseGeneration.get() != myGeneration) return
                        if (cursorBinding != profile.bindingGeneration) {
                            cursorBinding = profile.bindingGeneration
                            seenEventIds.clear()
                            lastEventId = ""
                        }
                        lastEventId
                    }
                    val url = URL("$streamBase/api/remote/notifications/stream")
                    conn = (url.openConnection() as HttpURLConnection).apply {
                        requestMethod = "GET"
                        instanceFollowRedirects = false
                        connectTimeout = 10_000
                        readTimeout = 45_000
                        useCaches = false
                        setRequestProperty("Authorization", "Bearer ${profile.deviceToken}")
                        setRequestProperty("Accept", "text/event-stream")
                        setRequestProperty("Cache-Control", "no-cache")
                        if (cursor.isNotEmpty()) setRequestProperty("Last-Event-ID", cursor)
                    }
                    if (!withCurrentSse(myGeneration) { sseConnection.set(conn) }) break
                    val status = conn.responseCode
                    if (status == 401 || status == 403) {
                        withCurrentSse(myGeneration) {
                            seenEventIds.clear()
                            lastEventId = ""
                            authInvalid.set(true)
                            sseConnected.set(false)
                            lastErrorMessage = "设备授权已失效，请重新扫码或输入配对码"
                            publishSnapshot()
                        }
                        break
                    }
                    if (status != 200 || !conn.contentType.orEmpty().startsWith("text/event-stream")) {
                        throw IllegalStateException("SSE HTTP $status")
                    }

                    if (!withCurrentSse(myGeneration) {
                            authInvalid.set(false)
                            lastErrorMessage = ""
                            sseConnected.set(true)
                            publishSnapshot()
                        }) break
                    backoffMs = 1000L

                    BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8)).use { reader ->
                        val dataBuf = StringBuilder()
                        while (sseRunning.get() && sseGeneration.get() == myGeneration && !Thread.currentThread().isInterrupted) {
                            val line = reader.readLine() ?: break
                            if (sseGeneration.get() != myGeneration) break
                            if (line.isEmpty()) {
                                if (dataBuf.isNotEmpty()) {
                                    withCurrentSse(myGeneration) { handleSsePayload(dataBuf.toString()) }
                                    dataBuf.setLength(0)
                                }
                                continue
                            }
                            if (line.startsWith(":")) {
                                continue
                            }
                            if (line.startsWith("data:")) {
                                val chunk = line.substring(5).trimStart()
                                if (dataBuf.isNotEmpty()) dataBuf.append('\n')
                                dataBuf.append(chunk)
                            }
                        }
                        // EOF without the blank line is an incomplete frame. Retry from the last complete one.
                    }
                } catch (_: InterruptedException) {
                    Thread.currentThread().interrupt()
                    break
                } catch (_: Exception) {
                    // fall through to reconnect backoff
                } finally {
                    sseConnection.compareAndSet(conn, null)
                    try {
                        conn?.disconnect()
                    } catch (_: Exception) {
                    }
                    withCurrentSse(myGeneration) {
                        sseConnected.set(false)
                        publishSnapshot()
                        if (!authInvalid.get() && reprobeFuture?.isDone != false) scheduleReprobe(1500L)
                    }
                }

                if (!sseRunning.get() || sseGeneration.get() != myGeneration) break
                if (!sleepInterruptibly(backoffMs)) break
                backoffMs = minOf(backoffMs * 2L, 15_000L)
            }
        } finally {
            withCurrentSse(myGeneration) {
                sseRunning.set(false)
                sseConnected.set(false)
                publishSnapshot()
            }
        }
    }

    private fun handleSsePayload(rawJson: String) {
        val obj = try {
            JSONObject(rawJson)
        } catch (_: Exception) {
            return
        }
        if (obj.optString("type") == "connected") {
            return
        }
        val eventId = obj.optString("event_id", "").trim()
        if (eventId.isNotEmpty() && !markEventSeen(eventId)) {
            return
        }
        val kind = obj.optString("kind", "").trim()
        val sessionId = obj.optString("session_id", "").trim()
        val characterId = obj.optString("character_id", "").trim()
        val charName = obj.optString("character_name", "").trim().ifEmpty { getString(R.string.app_name) }
        val preview = obj.optString("preview", "").trim().ifEmpty {
            if (kind == "proactive") "想和你聊聊天" else "发来了一条新消息"
        }
        if (RemoteRuntimeBus.isMainForeground.get()) {
            return
        }
        postMessageNotification(charName, preview, characterId, sessionId, eventId)
    }

    private fun markEventSeen(eventId: String): Boolean {
        synchronized(sseLock) {
            // The JSON event_id mirrors the SSE id, including on older servers without id lines.
            if (eventId.matches(Regex("[a-zA-Z0-9_.:-]{1,128}"))) lastEventId = eventId
            if (!seenEventIds.add(eventId)) return false
            if (seenEventIds.size > 64) {
                val first = seenEventIds.iterator()
                if (first.hasNext()) {
                    first.next()
                    first.remove()
                }
            }
            return true
        }
    }

    private fun postMessageNotification(title: String, body: String, characterId: String, sessionId: String, eventId: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
                PackageManager.PERMISSION_GRANTED
            if (!granted) return
        }

        if (sessionId.isEmpty() || characterId.isEmpty()) return
        val binding = activeProfile.get()?.bindingGeneration ?: return
        val conversation = Uri.Builder().scheme("tavern").authority("notification")
            .appendPath(binding).appendPath(characterId).appendPath(sessionId).build()
        val launchIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            data = conversation.buildUpon().appendQueryParameter("event", eventId).build()
            putExtra(EXTRA_BINDING, binding)
            putExtra(EXTRA_CHARACTER_ID, characterId)
            putExtra(EXTRA_SESSION_ID, sessionId)
        }
        val contentIntent = PendingIntent.getActivity(
            this,
            NOTIFICATION_ID_MESSAGE,
            launchIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        val notification = NotificationCompat.Builder(this, CHANNEL_MESSAGES)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(title)
            .setContentText(body)
            .setStyle(NotificationCompat.BigTextStyle().bigText(body))
            .setPriority(NotificationCompat.PRIORITY_HIGH)
            .setCategory(NotificationCompat.CATEGORY_MESSAGE)
            .setAutoCancel(true)
            .setContentIntent(contentIntent)
            .build()

        try {
            notificationManager.notify(conversation.toString(), NOTIFICATION_ID_MESSAGE, notification)
        } catch (_: SecurityException) {
        }
    }

    private fun createNotificationChannels() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.O) return
        val connChannel = NotificationChannel(
            CHANNEL_CONNECTION,
            getString(R.string.notification_channel_connection_name),
            NotificationManager.IMPORTANCE_LOW,
        ).apply {
            description = getString(R.string.notification_channel_connection_desc)
            setShowBadge(false)
            setSound(null, null)
            enableVibration(false)
        }
        val msgChannel = NotificationChannel(
            CHANNEL_MESSAGES,
            getString(R.string.notification_channel_messages_name),
            NotificationManager.IMPORTANCE_HIGH,
        ).apply {
            description = getString(R.string.notification_channel_messages_desc)
            setShowBadge(true)
        }
        notificationManager.createNotificationChannel(connChannel)
        notificationManager.createNotificationChannel(msgChannel)
    }

    private fun buildConnectionNotification(statusLine: String): Notification {
        val openIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
        }
        val openPending = PendingIntent.getActivity(
            this,
            1001,
            openIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )
        val disconnectIntent = Intent(this, RemoteForegroundService::class.java).apply {
            action = ACTION_DISCONNECT
        }
        val disconnectPending = PendingIntent.getService(
            this,
            1002,
            disconnectIntent,
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE,
        )

        return NotificationCompat.Builder(this, CHANNEL_CONNECTION)
            .setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(getString(R.string.app_name))
            .setContentText(statusLine)
            .setOngoing(true)
            .setOnlyAlertOnce(true)
            .setPriority(NotificationCompat.PRIORITY_LOW)
            .setContentIntent(openPending)
            .addAction(0, getString(R.string.notification_action_disconnect), disconnectPending)
            .build()
    }

    private fun connectionLabel(): String {
        if (authInvalid.get()) return "设备授权已失效，请重新配对"
        if (!hostReachable.get()) return "正在寻找可用连接…"
        return when (gateway.activeRoute.mode) {
            RouteMode.WIFI -> "已连接（Wi-Fi 直连）"
            RouteMode.EASYTIER -> "已连接（加密专线）"
            RouteMode.CUSTOM -> "已连接（自定义地址）"
            RouteMode.OFFLINE -> "正在寻找可用连接…"
        }
    }

    private fun updateForegroundNotification() {
        try {
            notificationManager.notify(NOTIFICATION_ID_CONNECTION, buildConnectionNotification(connectionLabel()))
        } catch (_: SecurityException) {
        }
    }

    private fun startForegroundCompat(notification: Notification) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(
                NOTIFICATION_ID_CONNECTION,
                notification,
                ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC,
            )
        } else {
            startForeground(NOTIFICATION_ID_CONNECTION, notification)
        }
    }

    private fun registerNetworkCallbackSafe() {
        try {
            val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
            cm.registerDefaultNetworkCallback(networkCallback)
            networkCallbackRegistered = true
        } catch (_: Exception) {
            networkCallbackRegistered = false
        }
    }

    private fun unregisterNetworkCallbackSafe() {
        if (!networkCallbackRegistered) return
        try {
            val cm = getSystemService(Context.CONNECTIVITY_SERVICE) as? ConnectivityManager ?: return
            cm.unregisterNetworkCallback(networkCallback)
        } catch (_: Exception) {
        } finally {
            networkCallbackRegistered = false
        }
    }

    private fun sleepInterruptibly(ms: Long): Boolean {
        return try {
            Thread.sleep(ms)
            true
        } catch (_: InterruptedException) {
            Thread.currentThread().interrupt()
            false
        }
    }

    companion object {
        const val CHANNEL_CONNECTION = "tavern_connection"
        const val CHANNEL_MESSAGES = "tavern_messages"
        const val NOTIFICATION_ID_CONNECTION = 1001
        private const val NOTIFICATION_ID_MESSAGE = 2000
        const val EXTRA_BINDING = "extra_binding"
        const val EXTRA_CHARACTER_ID = "character_id"
        const val EXTRA_SESSION_ID = "extra_session_id"

        const val ACTION_START_OR_RELOAD = "com.tavern.remote.action.START_OR_RELOAD"
        const val ACTION_REPROBE = "com.tavern.remote.action.REPROBE"
        const val ACTION_DISCONNECT = "com.tavern.remote.action.DISCONNECT"

        fun sendAction(context: Context, action: String) {
            val intent = Intent(context, RemoteForegroundService::class.java).apply {
                this.action = action
            }
            try {
                if (action == ACTION_DISCONNECT) {
                    context.startService(intent)
                } else {
                    ContextCompat.startForegroundService(context, intent)
                }
            } catch (_: Exception) {
                try {
                    context.startService(intent)
                } catch (_: Exception) {
                }
            }
        }
    }
}
