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
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

data class RuntimeSnapshot(
    val running: Boolean = false,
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

    fun resolveWebUrl(profile: RemoteProfile?): String? {
        if (profile == null) return null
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
    private val messageNotifSeq = AtomicInteger(2000)
    private val seenEventIds = LinkedHashSet<String>()
    private val seenEventsLock = Any()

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
            onRouteChanged = { route ->
                sseConnection.getAndSet(null)?.disconnect()
                updateForegroundNotification(route)
                publishSnapshot()
            },
            onUpstreamConnectFailed = {
                hostReachable.set(false)
                lastErrorMessage = "电脑端未开启远程访问或已离线"
                publishSnapshot()
                scheduleReprobe(200L)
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

        val initialLabel = RemoteRuntimeBus.snapshot.get().route.label
        startForegroundCompat(buildConnectionNotification("${getString(R.string.app_name)} · $initialLabel"))

        when (action) {
            ACTION_REPROBE -> scheduleReprobe(0L)
            else -> controlExecutor.execute { applySavedProfile() }
        }
        return START_STICKY
    }

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onDestroy() {
        unregisterNetworkCallbackSafe()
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
        val profile = store.loadProfile()
        activeProfile.set(profile)
        authInvalid.set(false)
        hostReachable.set(false)
        lastErrorMessage = ""

        if (profile == null) {
            stopRuntimeAndSelf()
            return
        }

        if (gateway.boundPort <= 0) {
            try {
                gateway.start(LocalGateway.DEFAULT_GATEWAY_PORT)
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

        reprobeNow(profile)
        restartSseLoop()
    }

    private fun scheduleReprobe(delayMs: Long) {
        reprobeFuture?.cancel(false)
        reprobeFuture = controlExecutor.schedule(
            {
                if (gateway.boundPort <= 0) {
                    applySavedProfile()
                } else {
                    val profile = activeProfile.get() ?: store.loadProfile()?.also { activeProfile.set(it) }
                    if (profile != null) {
                        reprobeNow(profile)
                    }
                }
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
        )
        val reachable = when (selected.mode) {
            RouteMode.WIFI -> true
            RouteMode.EASYTIER -> LocalGateway.probeLanPing(
                host = "127.0.0.1",
                port = easyTierLocalPort,
                expectedInstanceId = profile.instanceId,
                timeoutMs = 2500,
            )
            RouteMode.CUSTOM -> {
                val custom = profile.resolveCustomTarget()
                if (custom is CustomTarget.TcpGateway) {
                    LocalGateway.probeLanPing(
                        host = custom.host,
                        port = custom.port,
                        expectedInstanceId = "",
                        timeoutMs = 2000,
                    )
                } else {
                    true
                }
            }
            RouteMode.OFFLINE -> false
        }
        hostReachable.set(reachable)

        if (!reachable && profile.resolveCustomTarget() !is CustomTarget.DirectHttps) {
            val etSnap = easyTierManager.statusSnapshot()
            if (selected.mode == RouteMode.OFFLINE && etSnap.errorMessage.isNotBlank()) {
                lastErrorMessage = etSnap.errorMessage
            } else {
                lastErrorMessage = "电脑端未开启远程访问或暂未在线"
            }
            if (activeProfile.get() != null) {
                scheduleReprobe(4000L)
            }
        } else {
            lastErrorMessage = ""
        }
        val notifyRoute = if (reachable) selected else UpstreamRoute(RouteMode.OFFLINE, "", 0, "等待连接电脑端")
        updateForegroundNotification(notifyRoute)
        publishSnapshot()
    }

    private fun publishSnapshot() {
        RemoteRuntimeBus.publish(
            RuntimeSnapshot(
                running = activeProfile.get() != null && gateway.boundPort > 0,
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

    private fun restartSseLoop() {
        stopSseLoop()
        startSseLoop()
    }

    private fun startSseLoop() {
        val gen = sseGeneration.incrementAndGet()
        sseRunning.set(true)
        val thread = Thread({ runSseLoop(gen) }, "tavern-remote-sse").apply {
            isDaemon = true
            start()
        }
        sseThread = thread
    }

    private fun stopSseLoop() {
        sseGeneration.incrementAndGet()
        sseRunning.set(false)
        sseConnected.set(false)
        sseConnection.getAndSet(null)?.disconnect()
        val oldThread = sseThread
        sseThread = null
        oldThread?.interrupt()
        if (oldThread != null && oldThread !== Thread.currentThread()) {
            try {
                oldThread.join(500)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }
    }

    private fun runSseLoop(myGeneration: Long) {
        var backoffMs = 1000L
        try {
            while (sseRunning.get() && sseGeneration.get() == myGeneration && !Thread.currentThread().isInterrupted) {
                val profile = activeProfile.get()
                if (profile == null || profile.deviceToken.isBlank()) {
                    sseConnected.set(false)
                    publishSnapshot()
                    if (!sleepInterruptibly(2000L)) break
                    continue
                }
                val customTarget = profile.resolveCustomTarget()
                val streamBase = when (customTarget) {
                    is CustomTarget.DirectHttps -> customTarget.baseUrl
                    else -> {
                        val gwPort = gateway.boundPort
                        if (gwPort <= 0 || gateway.activeRoute.mode == RouteMode.OFFLINE) "" else "http://127.0.0.1:$gwPort"
                    }
                }
                if (streamBase.isEmpty()) {
                    sseConnected.set(false)
                    publishSnapshot()
                    if (!sleepInterruptibly(1500L)) break
                    continue
                }

                var conn: HttpURLConnection? = null
                try {
                    val url = URL("$streamBase/api/remote/notifications/stream")
                    conn = (url.openConnection() as HttpURLConnection).apply {
                        requestMethod = "GET"
                        connectTimeout = 10_000
                        readTimeout = 45_000
                        useCaches = false
                        setRequestProperty("Authorization", "Bearer ${profile.deviceToken}")
                        setRequestProperty("Accept", "text/event-stream")
                        setRequestProperty("Cache-Control", "no-cache")
                    }
                    sseConnection.set(conn)
                    val status = conn.responseCode
                    if (status == 401 || status == 403) {
                        authInvalid.set(true)
                        sseConnected.set(false)
                        lastErrorMessage = "设备授权已失效，请重新扫码或输入配对码"
                        publishSnapshot()
                        break
                    }
                    if (status != 200) {
                        throw IllegalStateException("SSE HTTP $status")
                    }

                    sseConnected.set(true)
                    backoffMs = 1000L
                    publishSnapshot()

                    BufferedReader(InputStreamReader(conn.inputStream, Charsets.UTF_8)).use { reader ->
                        val dataBuf = StringBuilder()
                        while (sseRunning.get() && sseGeneration.get() == myGeneration && !Thread.currentThread().isInterrupted) {
                            val line = reader.readLine() ?: break
                            if (line.isEmpty()) {
                                if (dataBuf.isNotEmpty()) {
                                    handleSsePayload(dataBuf.toString())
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
                        if (dataBuf.isNotEmpty()) {
                            handleSsePayload(dataBuf.toString())
                        }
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
                    sseConnected.set(false)
                    publishSnapshot()
                }

                if (!sseRunning.get() || sseGeneration.get() != myGeneration) break
                if (!sleepInterruptibly(backoffMs)) break
                backoffMs = minOf(backoffMs * 2L, 15_000L)
            }
        } finally {
            if (sseGeneration.get() == myGeneration) {
                sseRunning.set(false)
            }
            sseConnected.set(false)
            publishSnapshot()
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
        val charName = obj.optString("character_name", "").trim().ifEmpty { getString(R.string.app_name) }
        val preview = obj.optString("preview", "").trim().ifEmpty {
            if (kind == "proactive") "想和你聊聊天" else "发来了一条新消息"
        }
        if (RemoteRuntimeBus.isMainForeground.get()) {
            return
        }
        postMessageNotification(charName, preview, sessionId, eventId)
    }

    private fun markEventSeen(eventId: String): Boolean {
        synchronized(seenEventsLock) {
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

    private fun postMessageNotification(title: String, body: String, sessionId: String, eventId: String) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) ==
                PackageManager.PERMISSION_GRANTED
            if (!granted) return
        }

        val notifId = if (eventId.isNotEmpty()) {
            2000 + (eventId.hashCode() and 0x0FFF)
        } else {
            messageNotifSeq.incrementAndGet()
        }

        val launchIntent = Intent(this, MainActivity::class.java).apply {
            flags = Intent.FLAG_ACTIVITY_SINGLE_TOP or Intent.FLAG_ACTIVITY_CLEAR_TOP
            if (sessionId.isNotEmpty()) {
                putExtra(EXTRA_SESSION_ID, sessionId)
            }
        }
        val contentIntent = PendingIntent.getActivity(
            this,
            notifId,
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
            notificationManager.notify(notifId, notification)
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

    private fun updateForegroundNotification(route: UpstreamRoute) {
        val text = when (route.mode) {
            RouteMode.WIFI -> "已连接（Wi-Fi 直连）"
            RouteMode.EASYTIER -> "已连接（加密专线）"
            RouteMode.CUSTOM -> "已连接（自定义地址）"
            RouteMode.OFFLINE -> "正在寻找可用连接…"
        }
        try {
            notificationManager.notify(NOTIFICATION_ID_CONNECTION, buildConnectionNotification(text))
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
