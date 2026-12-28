package com.tavern.remote

import android.Manifest
import android.annotation.SuppressLint
import android.app.Activity
import android.content.ActivityNotFoundException
import android.content.ClipboardManager
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.PowerManager
import android.provider.Settings
import android.text.InputType
import android.view.Gravity
import android.view.LayoutInflater
import android.view.View
import android.webkit.CookieManager
import android.webkit.JavascriptInterface
import android.webkit.MimeTypeMap
import android.webkit.PermissionRequest
import android.webkit.ValueCallback
import android.webkit.WebChromeClient
import android.webkit.WebResourceError
import android.webkit.WebResourceRequest
import android.webkit.WebResourceResponse
import android.webkit.WebSettings
import android.webkit.WebView
import android.webkit.WebViewClient
import android.widget.Button
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.LinearLayout
import android.widget.ProgressBar
import android.widget.ScrollView
import android.widget.TextView
import android.widget.Toast
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import androidx.appcompat.app.AlertDialog
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.ContextCompat
import org.json.JSONObject
import java.io.BufferedReader
import java.io.InputStreamReader
import java.net.HttpURLConnection
import java.net.URL
import java.util.concurrent.Executors
import java.util.concurrent.atomic.AtomicReference

class MainActivity : AppCompatActivity() {

    private lateinit var store: PairingConfigStore
    private lateinit var webView: WebView
    private lateinit var connectionOverlay: ScrollView
    private lateinit var connectHostBadge: TextView
    private lateinit var connectProgress: ProgressBar
    private lateinit var connectTitleText: TextView
    private lateinit var connectDetailText: TextView
    private lateinit var connectTipsText: TextView
    private lateinit var setupOverlay: ScrollView
    private lateinit var setupStatusText: TextView
    private lateinit var offlineBanner: LinearLayout
    private lateinit var offlineBannerText: TextView
    private lateinit var busyOverlay: FrameLayout
    private lateinit var busyStatusText: TextView

    private val ioExecutor = Executors.newSingleThreadExecutor { r ->
        Thread(r, "tavern-pair-io").apply { isDaemon = true }
    }
    private data class SessionTarget(val sessionId: String, val characterId: String)
    private val pendingSession = AtomicReference<SessionTarget?>(null)
    private var cookieBinding = ""
    private var resetSequence = 0L
    private var pendingWebPermissionRequest: PermissionRequest? = null
    private var pendingFilePathCallback: ValueCallback<Array<Uri>>? = null
    private var activeSettingsDialog: AlertDialog? = null
    private var activeManualDialog: AlertDialog? = null
    private var activePasteDialog: AlertDialog? = null
    private var loadedOriginUrl: String = ""
    private var pageFinishedOnce: Boolean = false
    private var pageLoadInFlight: Boolean = false
    private var lastLoadFailed: Boolean = false
    private var lastRouteMode: RouteMode? = null
    private var audioFocusRequest: AudioFocusRequest? = null

    private val runtimeListener: (RuntimeSnapshot) -> Unit = { snap ->
        runOnUiThread { onRuntimeSnapshotChanged(snap) }
    }

    private val qrScanLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult(),
    ) { result ->
        if (result.resultCode == Activity.RESULT_OK) {
            val raw = result.data?.getStringExtra(QrScanActivity.EXTRA_QR_RAW).orEmpty()
            if (raw.isNotBlank()) {
                handleScannedQrPayload(raw)
            }
        }
    }

    private val audioPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        val req = pendingWebPermissionRequest
        pendingWebPermissionRequest = null
        if (req != null) {
            if (granted) {
                req.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
            } else {
                req.deny()
            }
        }
    }

    private val notificationPermissionLauncher = registerForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { _ -> }

    private val fileChooserLauncher = registerForActivityResult(
        ActivityResultContracts.StartActivityForResult(),
    ) { result ->
        val callback = pendingFilePathCallback
        pendingFilePathCallback = null
        if (callback == null) return@registerForActivityResult
        if (result.resultCode != Activity.RESULT_OK || result.data == null) {
            callback.onReceiveValue(null)
            return@registerForActivityResult
        }
        val uris = extractSelectedUris(result.data)
        callback.onReceiveValue(if (uris.isNotEmpty()) uris else null)
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)

        store = PairingConfigStore(this)
        webView = findViewById(R.id.tavernWebView)
        connectionOverlay = findViewById(R.id.connectionOverlay)
        connectHostBadge = findViewById(R.id.connectHostBadge)
        connectProgress = findViewById(R.id.connectProgress)
        connectTitleText = findViewById(R.id.connectTitleText)
        connectDetailText = findViewById(R.id.connectDetailText)
        connectTipsText = findViewById(R.id.connectTipsText)
        setupOverlay = findViewById(R.id.setupOverlay)
        setupStatusText = findViewById(R.id.setupStatusText)
        offlineBanner = findViewById(R.id.offlineBanner)
        offlineBannerText = findViewById(R.id.offlineBannerText)
        busyOverlay = findViewById(R.id.busyOverlay)
        busyStatusText = findViewById(R.id.busyStatusText)

        configureWebView()
        bindButtons()
        registerBackHandler()
        requestAudioFocus()
        extractDeepLinkSession(intent, dispatchIfReady = false)

        RemoteRuntimeBus.addListener(runtimeListener)

        val existingProfile = store.loadProfile()
        if (existingProfile != null) {
            activateProfile(existingProfile, keepDeepLink = true)
        } else {
            if (store.needsRepair) {
                requireRepair()
            } else {
                showSetupOverlay()
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        extractDeepLinkSession(intent, dispatchIfReady = true)
    }

    override fun onResume() {
        super.onResume()
        RemoteRuntimeBus.isMainForeground.set(true)
        webView.onResume()
        syncTokenCookieBackFromWebView(webView.url)
        if (store.loadProfile() != null) {
            RemoteForegroundService.sendAction(this, RemoteForegroundService.ACTION_REPROBE)
        } else if (store.needsRepair && cookieBinding.isNotEmpty()) {
            requireRepair()
        }
    }

    override fun onPause() {
        syncTokenCookieBackFromWebView(webView.url)
        RemoteRuntimeBus.isMainForeground.set(false)
        webView.onPause()
        super.onPause()
    }

    override fun onDestroy() {
        RemoteRuntimeBus.isMainForeground.set(false)
        RemoteRuntimeBus.removeListener(runtimeListener)
        activeSettingsDialog?.dismiss()
        activeManualDialog?.dismiss()
        activePasteDialog?.dismiss()
        pendingWebPermissionRequest?.deny()
        pendingWebPermissionRequest = null
        pendingFilePathCallback?.onReceiveValue(null)
        pendingFilePathCallback = null
        abandonAudioFocus()
        ioExecutor.shutdownNow()
        webView.removeJavascriptInterface("__TAVERN_MOBILE_BRIDGE__")
        webView.destroy()
        super.onDestroy()
    }

    @SuppressLint("SetJavaScriptEnabled")
    private fun configureWebView() {
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        cm.setAcceptThirdPartyCookies(webView, true)

        webView.settings.apply {
            javaScriptEnabled = true
            domStorageEnabled = true
            databaseEnabled = true
            mediaPlaybackRequiresUserGesture = false
            allowFileAccess = false
            allowContentAccess = true
            cacheMode = WebSettings.LOAD_NO_CACHE
            mixedContentMode = WebSettings.MIXED_CONTENT_NEVER_ALLOW
            userAgentString = "$userAgentString TavernRemoteAndroid/1.0"
        }

        webView.addJavascriptInterface(TavernMobileBridge(), "__TAVERN_MOBILE_BRIDGE__")

        webView.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView?, request: WebResourceRequest?): Boolean {
                val targetUri = request?.url ?: return false
                val targetScheme = targetUri.scheme?.lowercase().orEmpty()
                if (targetScheme != "http" && targetScheme != "https") {
                    return true
                }
                if (targetUri.toString() == "about:blank") {
                    return false
                }
                val currentUri = if (loadedOriginUrl.isNotBlank()) Uri.parse(loadedOriginUrl) else null
                if (currentUri != null &&
                    targetUri.scheme.equals(currentUri.scheme, ignoreCase = true) &&
                    targetUri.host.equals(currentUri.host, ignoreCase = true) &&
                    effectivePort(targetUri) == effectivePort(currentUri)
                ) {
                    return false
                }
                openExternalUrl(targetUri)
                return true
            }

            override fun onPageStarted(view: WebView?, url: String?, favicon: Bitmap?) {
                super.onPageStarted(view, url, favicon)
                if (isBoundPage(url)) {
                    lastLoadFailed = false
                    pageLoadInFlight = true
                }
            }

            override fun onPageFinished(view: WebView?, url: String?) {
                super.onPageFinished(view, url)
                if (!isBoundPage(url)) return
                pageLoadInFlight = false
                if (!pageFinishedOnce) webView.clearHistory()
                syncTokenCookieBackFromWebView(url)
                if (!lastLoadFailed) {
                    pageFinishedOnce = true
                    val profile = store.loadProfile()
                    if (profile != null) {
                        updateConnectionScreen(profile, RemoteRuntimeBus.snapshot.get())
                    }
                    dispatchPendingSessionToWebView()
                    notifyWebBridgeConnectionChanged()
                }
            }

            override fun onReceivedError(
                view: WebView?,
                request: WebResourceRequest?,
                error: WebResourceError?,
            ) {
                super.onReceivedError(view, request, error)
                val profile = store.loadProfile()
                if (request?.isForMainFrame == true && isBoundPage(request.url.toString()) && profile != null) {
                    lastLoadFailed = true
                    pageLoadInFlight = false
                    pageFinishedOnce = false
                    updateConnectionScreen(profile, RemoteRuntimeBus.snapshot.get())
                }
            }

            override fun onReceivedHttpError(
                view: WebView?,
                request: WebResourceRequest?,
                errorResponse: WebResourceResponse?,
            ) {
                super.onReceivedHttpError(view, request, errorResponse)
                val profile = store.loadProfile()
                if (request?.isForMainFrame == true && isBoundPage(request.url.toString()) &&
                    (errorResponse?.statusCode ?: 0) >= 500 &&
                    profile != null
                ) {
                    lastLoadFailed = true
                    pageLoadInFlight = false
                    pageFinishedOnce = false
                    updateConnectionScreen(profile, RemoteRuntimeBus.snapshot.get())
                }
            }
        }

        webView.webChromeClient = object : WebChromeClient() {
            override fun onPermissionRequest(request: PermissionRequest?) {
                if (request == null) return
                runOnUiThread {
                    val wantsAudio = request.resources.contains(PermissionRequest.RESOURCE_AUDIO_CAPTURE)
                    if (!wantsAudio) {
                        request.deny()
                        return@runOnUiThread
                    }
                    val granted = ContextCompat.checkSelfPermission(
                        this@MainActivity,
                        Manifest.permission.RECORD_AUDIO,
                    ) == PackageManager.PERMISSION_GRANTED
                    if (granted) {
                        request.grant(arrayOf(PermissionRequest.RESOURCE_AUDIO_CAPTURE))
                    } else {
                        pendingWebPermissionRequest?.deny()
                        pendingWebPermissionRequest = request
                        audioPermissionLauncher.launch(Manifest.permission.RECORD_AUDIO)
                    }
                }
            }

            override fun onShowFileChooser(
                webView: WebView?,
                filePathCallback: ValueCallback<Array<Uri>>?,
                fileChooserParams: FileChooserParams?,
            ): Boolean {
                pendingFilePathCallback?.onReceiveValue(null)
                pendingFilePathCallback = filePathCallback

                val allowMultiple = fileChooserParams?.mode == FileChooserParams.MODE_OPEN_MULTIPLE
                val mimeTypes = resolveAcceptedMimeTypes(fileChooserParams?.acceptTypes)

                val pickerIntent = Intent(Intent.ACTION_GET_CONTENT).apply {
                    addCategory(Intent.CATEGORY_OPENABLE)
                    putExtra(Intent.EXTRA_ALLOW_MULTIPLE, allowMultiple)
                    if (mimeTypes.size == 1) {
                        type = mimeTypes[0]
                    } else {
                        type = "*/*"
                        if (mimeTypes.isNotEmpty()) {
                            putExtra(Intent.EXTRA_MIME_TYPES, mimeTypes)
                        }
                    }
                }
                return try {
                    fileChooserLauncher.launch(Intent.createChooser(pickerIntent, "选择文件"))
                    true
                } catch (_: ActivityNotFoundException) {
                    pendingFilePathCallback?.onReceiveValue(null)
                    pendingFilePathCallback = null
                    false
                }
            }
        }
    }

    private fun triggerManualReconnect() {
        RemoteForegroundService.sendAction(this, RemoteForegroundService.ACTION_REPROBE)
        val profile = store.loadProfile() ?: return
        val snap = RemoteRuntimeBus.snapshot.get()
        // An offline tap only requests a probe. Keep the failed page pending
        // until a load starts, even if the gateway URL stays the same.
        updateConnectionScreen(profile, snap, forceConnectingHint = true)
        if (isRouteLoadable(snap, profile)) {
            val targetUrl = snap.resolveWebUrl(profile) ?: loadedOriginUrl
            if (targetUrl.isNotBlank()) {
                if (loadedOriginUrl == targetUrl) {
                    reloadWebOrigin(targetUrl, profile.deviceToken)
                } else {
                    loadWebOriginIfNeeded(targetUrl, profile.deviceToken)
                }
            }
        }
    }

    private fun bindButtons() {
        findViewById<Button>(R.id.btnSetupScanQr).setOnClickListener { launchQrScanner() }
        findViewById<Button>(R.id.btnSetupPastePairing).setOnClickListener { showPastePairingDialog() }
        findViewById<Button>(R.id.btnSetupManual).setOnClickListener { showManualConnectDialog() }
        findViewById<Button>(R.id.btnConnectRetry).setOnClickListener { triggerManualReconnect() }
        findViewById<Button>(R.id.btnConnectScanQr).setOnClickListener { launchQrScanner() }
        findViewById<Button>(R.id.btnConnectManual).setOnClickListener { showManualConnectDialog() }
        findViewById<Button>(R.id.btnConnectPastePairing).setOnClickListener { showPastePairingDialog() }
        findViewById<Button>(R.id.btnConnectSettings).setOnClickListener { showSettingsDialog() }
        findViewById<Button>(R.id.btnBannerRetry).setOnClickListener { triggerManualReconnect() }
        findViewById<Button>(R.id.btnBannerSettings).setOnClickListener { showSettingsDialog() }
    }

    private fun registerBackHandler() {
        onBackPressedDispatcher.addCallback(
            this,
            object : OnBackPressedCallback(true) {
                override fun handleOnBackPressed() {
                    val settingsDlg = activeSettingsDialog
                    if (settingsDlg != null && settingsDlg.isShowing) {
                        settingsDlg.dismiss()
                        return
                    }
                    val manualDlg = activeManualDialog
                    if (manualDlg != null && manualDlg.isShowing) {
                        manualDlg.dismiss()
                        return
                    }
                    val pasteDlg = activePasteDialog
                    if (pasteDlg != null && pasteDlg.isShowing) {
                        pasteDlg.dismiss()
                        return
                    }
                    if (webView.visibility == View.VISIBLE && webView.canGoBack()) {
                        webView.goBack()
                        return
                    }
                    isEnabled = false
                    onBackPressedDispatcher.onBackPressed()
                }
            },
        )
    }

    private fun showSetupOverlay(errorMessage: String = "") {
        webView.visibility = View.GONE
        connectionOverlay.visibility = View.GONE
        offlineBanner.visibility = View.GONE
        setupOverlay.visibility = View.VISIBLE
        if (errorMessage.isNotBlank()) {
            setupStatusText.text = errorMessage
            setupStatusText.visibility = View.VISIBLE
        } else {
            setupStatusText.visibility = View.GONE
        }
    }

    private fun isRouteLoadable(snap: RuntimeSnapshot, profile: RemoteProfile): Boolean {
        return cookieBinding == profile.bindingGeneration &&
            snap.matches(profile) && snap.resolveWebUrl(profile) != null
    }

    private fun updateConnectionScreen(
        profile: RemoteProfile,
        snap: RuntimeSnapshot,
        forceConnectingHint: Boolean = false,
    ) {
        setupOverlay.visibility = View.GONE
        setupStatusText.visibility = View.GONE

        val loadable = isRouteLoadable(snap, profile) && !snap.resolveWebUrl(profile).isNullOrBlank()
        val webReady = pageFinishedOnce && !lastLoadFailed && loadable && !snap.authInvalid

        if (webReady) {
            connectionOverlay.visibility = View.GONE
            offlineBanner.visibility = View.GONE
            webView.visibility = View.VISIBLE
            return
        }

        // Never expose Chromium's raw net::ERR_* blank error page while connecting or offline.
        webView.visibility = View.GONE
        offlineBanner.visibility = View.GONE
        connectionOverlay.visibility = View.VISIBLE

        val hostLabel = profile.hostName.ifBlank { profile.customAddress }.ifBlank { "电脑端酒馆" }
        connectHostBadge.text = "已绑定主机 · $hostLabel"

        val isStarting = forceConnectingHint ||
            pageLoadInFlight ||
            (snap.running && snap.hostReachable && !lastLoadFailed && !snap.authInvalid) ||
            (snap.easyTierStatus.state == EasyTierManager.State.STARTING && snap.lastError.isBlank())

        when {
            snap.authInvalid -> {
                connectProgress.visibility = View.GONE
                connectTitleText.setText(R.string.connect_title_auth_invalid)
                connectTitleText.setTextColor(ContextCompat.getColor(this, R.color.tavern_danger))
            }
            isStarting -> {
                connectProgress.visibility = View.VISIBLE
                connectTitleText.setText(R.string.connect_title_connecting)
                connectTitleText.setTextColor(ContextCompat.getColor(this, R.color.tavern_text_primary))
            }
            else -> {
                connectProgress.visibility = View.GONE
                connectTitleText.setText(R.string.connect_title_offline)
                connectTitleText.setTextColor(ContextCompat.getColor(this, R.color.tavern_text_primary))
            }
        }

        val lanSummary = when {
            profile.customAddress.isNotBlank() -> profile.customAddress
            profile.lanIps.isNotEmpty() -> profile.lanIps.joinToString(" / ") { "$it:${profile.remotePort}" }
            else -> "未保存局域网地址"
        }
        val etSummary = when {
            profile.easytier?.enabled != true -> "未配置"
            snap.easyTierStatus.state == EasyTierManager.State.RUNNING -> "已就绪"
            snap.easyTierStatus.state == EasyTierManager.State.STARTING -> "正在接通中…"
            snap.easyTierStatus.state == EasyTierManager.State.ERROR ->
                snap.easyTierStatus.errorMessage.ifBlank { "连接异常" }
            else -> "待命中"
        }

        val statusLabel = if (snap.hostReachable) snap.route.label else "未连接到电脑端"
        connectDetailText.text = buildString {
            append("当前状态：").append(statusLabel)
            append("\n局域网地址：").append(lanSummary)
            append("\n外网专线：").append(etSummary)
            if (snap.authInvalid) {
                append("\n原因：").append(snap.lastError.ifBlank { "配对凭据已过期或被电脑端移除，请重新扫码配对" })
            } else if (lastLoadFailed) {
                append("\n原因：电脑端暂无响应或服务正在重启，点击下方「立即重连」即可重试")
            } else if (snap.lastError.isNotBlank()) {
                append("\n说明：").append(snap.lastError)
            }
        }
        connectTipsText.visibility = if (snap.authInvalid) View.GONE else View.VISIBLE
    }

    private fun requireRepair() {
        pendingSession.set(null)
        resetWebView()
        RemoteForegroundService.sendAction(this, RemoteForegroundService.ACTION_DISCONNECT)
        showSetupOverlay("无法读取安全凭据，请重新配对")
    }

    private fun activateProfile(profile: RemoteProfile, keepDeepLink: Boolean = false) {
        if (isDestroyed || isFinishing) return
        if (!keepDeepLink) pendingSession.set(null)
        requestNotificationPermissionIfNeeded()
        resetWebView {
            if (store.loadProfile()?.bindingGeneration != profile.bindingGeneration) {
                if (store.needsRepair) requireRepair()
                return@resetWebView
            }
            cookieBinding = profile.bindingGeneration
            // Only a confirmed route for this exact pairing may receive its cookie.
            RemoteForegroundService.sendAction(this, RemoteForegroundService.ACTION_START_OR_RELOAD)
            onRuntimeSnapshotChanged(RemoteRuntimeBus.snapshot.get())
        }
        updateConnectionScreen(profile, RuntimeSnapshot(), forceConnectingHint = true)
    }

    private fun onRuntimeSnapshotChanged(snap: RuntimeSnapshot) {
        if (isDestroyed || isFinishing || RemoteRuntimeBus.snapshot.get() !== snap) return
        val profile = store.loadProfile() ?: run {
            if (store.needsRepair && cookieBinding.isNotEmpty()) requireRepair()
            return
        }
        if (cookieBinding != profile.bindingGeneration || !snap.matches(profile)) return
        val targetUrl = snap.resolveWebUrl(profile)
        val loadable = isRouteLoadable(snap, profile) && !targetUrl.isNullOrBlank()
        if (loadable && targetUrl != null && !snap.authInvalid) {
            if (loadedOriginUrl != targetUrl) {
                loadWebOriginIfNeeded(targetUrl, profile.deviceToken)
            } else if (!pageLoadInFlight && lastLoadFailed) {
                reloadWebOrigin(targetUrl, profile.deviceToken)
            }
        }

        updateConnectionScreen(profile, snap)

        if (lastRouteMode != snap.route.mode) {
            lastRouteMode = snap.route.mode
            notifyWebBridgeConnectionChanged()
        }
    }

    private fun loadWebOriginIfNeeded(targetUrl: String, token: String) {
        injectAuthCookie(targetUrl, token)
        if (loadedOriginUrl != targetUrl) {
            loadedOriginUrl = targetUrl
            lastLoadFailed = false
            pageFinishedOnce = false
            pageLoadInFlight = true
            webView.loadUrl(targetUrl)
        }
    }

    private fun reloadWebOrigin(targetUrl: String, token: String) {
        injectAuthCookie(targetUrl, token)
        lastLoadFailed = false
        pageFinishedOnce = false
        pageLoadInFlight = true
        webView.reload()
    }

    private fun clearLoadedPageState() {
        loadedOriginUrl = ""
        pageFinishedOnce = false
        pageLoadInFlight = false
        lastLoadFailed = false
    }

    private fun resetWebView(onCleared: () -> Unit = {}) {
        val sequence = ++resetSequence
        cookieBinding = ""
        clearLoadedPageState()
        lastRouteMode = null
        webView.stopLoading()
        webView.loadUrl("about:blank")
        webView.clearHistory()
        webView.clearCache(true)
        val cookies = CookieManager.getInstance()
        cookies.removeAllCookies {
            if (sequence == resetSequence && !isDestroyed && !isFinishing) {
                cookies.flush()
                onCleared()
            }
        }
    }

    private fun isBoundPage(url: String?): Boolean {
        if (cookieBinding.isEmpty() || loadedOriginUrl.isBlank() || url.isNullOrBlank()) return false
        val actual = Uri.parse(url)
        val expected = Uri.parse(loadedOriginUrl)
        return actual.scheme.equals(expected.scheme, ignoreCase = true) &&
            actual.host.equals(expected.host, ignoreCase = true) && effectivePort(actual) == effectivePort(expected)
    }

    private fun injectAuthCookie(targetUrl: String, token: String) {
        if (token.isBlank() || targetUrl.isBlank()) return
        val cm = CookieManager.getInstance()
        cm.setAcceptCookie(true)
        val secure = if (targetUrl.startsWith("https://")) "; Secure" else ""
        val cookieStr = "tavern_remote_token=$token; Path=/; HttpOnly; SameSite=Lax$secure"
        cm.setCookie(targetUrl, cookieStr)
        cm.flush()
    }

    private fun syncTokenCookieBackFromWebView(url: String?) {
        val target = url?.takeIf { it.isNotBlank() && it != "about:blank" } ?: loadedOriginUrl
        if (!isBoundPage(target)) return
        val profile = store.loadProfile() ?: return
        if (!isRouteLoadable(RemoteRuntimeBus.snapshot.get(), profile)) return
        val rawCookies = CookieManager.getInstance().getCookie(target).orEmpty()
        val tokenPair = rawCookies.split(';')
            .map { it.trim() }
            .firstOrNull { it.startsWith("tavern_remote_token=") }
            ?: return
        val extracted = tokenPair.substringAfter('=', "").trim().removeSurrounding("\"")
        if (extracted.isNotEmpty() && extracted != profile.deviceToken) {
            try {
                if (store.updateToken(profile.bindingGeneration, extracted)) {
                    RemoteForegroundService.sendAction(this, RemoteForegroundService.ACTION_START_OR_RELOAD)
                }
            } catch (_: IllegalStateException) {
                store.clearProfile(repair = true)
                requireRepair()
            }
        }
    }

    private fun notifyWebBridgeConnectionChanged() {
        if (!pageFinishedOnce) return
        webView.evaluateJavascript(
            "window.dispatchEvent(new Event('tavern:bridge-connection'));",
            null,
        )
    }

    private fun extractDeepLinkSession(intent: Intent?, dispatchIfReady: Boolean) {
        val deepLinkId = intent?.getStringExtra(RemoteForegroundService.EXTRA_SESSION_ID)?.trim().orEmpty()
        if (deepLinkId.isEmpty()) return
        val binding = intent?.getStringExtra(RemoteForegroundService.EXTRA_BINDING).orEmpty()
        if (binding.isEmpty() || binding != store.loadProfile()?.bindingGeneration) return
        val characterId = intent?.getStringExtra(RemoteForegroundService.EXTRA_CHARACTER_ID)?.trim().orEmpty()
        if (characterId.isEmpty()) return
        pendingSession.set(SessionTarget(deepLinkId, characterId))
        if (dispatchIfReady) {
            dispatchPendingSessionToWebView()
        }
    }

    private fun dispatchPendingSessionToWebView() {
        val target = pendingSession.get() ?: return
        if (!pageFinishedOnce || cookieBinding != store.loadProfile()?.bindingGeneration) return
        val quoted = JSONObject.quote(target.sessionId)
        val character = JSONObject.quote(target.characterId)
        webView.evaluateJavascript(
            "(function(){ if (window.__TAVERN_OPEN_SESSION__) { window.__TAVERN_OPEN_SESSION__($quoted, $character); return '1'; } return '0'; })();",
        ) { result ->
            if (result == "\"1\"" || result == "1") {
                pendingSession.compareAndSet(target, null)
            }
        }
    }

    private fun launchQrScanner() {
        qrScanLauncher.launch(Intent(this, QrScanActivity::class.java))
    }

    private fun handleScannedQrPayload(rawJson: String) {
        val payload = try {
            parseQrPayload(rawJson)
        } catch (exc: Exception) {
            val msg = exc.message ?: "二维码解析失败"
            showToastOrSetupError(msg)
            return
        }

        setBusy(true, getString(R.string.pairing_in_progress))
        ioExecutor.execute {
            var tempEasyTier: EasyTierManager? = null
            try {
                val deviceName = store.resolveDeviceName()
                val lanIp = LocalGateway(null, null).findFirstHealthyLanIp(
                    lanIps = payload.lanIps,
                    remotePort = payload.remotePort,
                    expectedInstanceId = payload.instanceId,
                    timeoutMs = LocalGateway.DEFAULT_PROBE_TIMEOUT_MS,
                )

                val claimed = if (lanIp != null) {
                    claimPairViaTcp(
                        host = lanIp,
                        port = payload.remotePort,
                        pairCode = payload.pairCode,
                        pairSecret = payload.pairSecret,
                        deviceName = deviceName,
                    )
                } else {
                    val etCfg = payload.easytier
                    if (etCfg == null || !etCfg.enabled) {
                        throw IllegalStateException("未能连上电脑局域网地址，且二维码未开启加密专线")
                    }
                    runOnUiThread {
                        setBusy(true, "局域网未直通，正在建立加密专线并完成配对…")
                    }
                    val et = EasyTierManager(this).also { tempEasyTier = it }
                    val localEtPort = et.start(etCfg, payload.remotePort)
                    if (localEtPort <= 0) {
                        val snap = et.statusSnapshot()
                        throw IllegalStateException(snap.errorMessage.ifBlank { "加密专线未能启动" })
                    }
                    val ready = waitForTunnelPing(localEtPort, payload.instanceId, maxWaitMs = 20_000L)
                    if (!ready) {
                        val snap = et.statusSnapshot()
                        val detail = snap.errorMessage.ifBlank {
                            snap.stderrTail.takeLast(2).joinToString(" | ")
                        }
                        val suffix = if (detail.isNotBlank()) "（$detail）" else ""
                        throw IllegalStateException("加密专线握手超时，请确认电脑端已开启远程访问且两台设备均有网络$suffix")
                    }
                    claimPairViaTcp(
                        host = "127.0.0.1",
                        port = localEtPort,
                        pairCode = payload.pairCode,
                        pairSecret = payload.pairSecret,
                        deviceName = deviceName,
                    )
                }

                tempEasyTier?.stop()
                tempEasyTier = null

                check(claimed.instanceId == payload.instanceId) { "电脑端实例已改变，请重新扫码配对" }
                val profile = RemoteProfile(
                    instanceId = claimed.instanceId,
                    hostName = payload.hostName,
                    lanIps = payload.lanIps,
                    remotePort = payload.remotePort,
                    deviceToken = claimed.token,
                    deviceId = claimed.deviceId,
                    deviceName = deviceName,
                    easytier = payload.easytier,
                    customAddress = "",
                )
                store.saveProfile(profile)

                runOnUiThread {
                    setBusy(false, "")
                    activateProfile(profile)
                    Toast.makeText(this, "已成功连接电脑端酒馆", Toast.LENGTH_SHORT).show()
                }
            } catch (exc: Exception) {
                tempEasyTier?.stop()
                runOnUiThread {
                    setBusy(false, "")
                    showToastOrSetupError(exc.message ?: "扫码配对失败，请重试")
                }
            }
        }
    }

    private fun waitForTunnelPing(localPort: Int, expectedInstanceId: String, maxWaitMs: Long): Boolean {
        val deadline = System.currentTimeMillis() + maxWaitMs
        while (System.currentTimeMillis() < deadline && !Thread.currentThread().isInterrupted) {
            if (LocalGateway.probeLanPing("127.0.0.1", localPort, expectedInstanceId, 800)) {
                return true
            }
            try {
                Thread.sleep(450L)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                return false
            }
        }
        return false
    }

    private fun claimPairViaTcp(
        host: String,
        port: Int,
        pairCode: String,
        pairSecret: String,
        deviceName: String,
    ): PairClaim {
        val body = JSONObject().apply {
            put("pair_code", pairCode)
            put("pair_secret", pairSecret)
            put("device_name", deviceName)
            put("platform", "android")
        }.toString().toByteArray(Charsets.UTF_8)

        val resp = LocalGateway.executeRawHttp(
            host = host,
            port = port,
            method = "POST",
            path = "/api/remote/pair/claim",
            bodyBytes = body,
            timeoutMs = 8000,
        )
        return parseClaimResponse(resp.statusCode, resp.body)
    }

    private fun claimPairViaHttps(
        baseUrl: String,
        pairCode: String,
        deviceName: String,
    ): PairClaim {
        val payload = JSONObject().apply {
            put("pair_code", pairCode)
            put("pair_secret", "")
            put("device_name", deviceName)
            put("platform", "android")
        }.toString().toByteArray(Charsets.UTF_8)

        val conn = (URL("$baseUrl/api/remote/pair/claim").openConnection() as HttpURLConnection).apply {
            requestMethod = "POST"
            instanceFollowRedirects = false
            connectTimeout = 8000
            readTimeout = 8000
            doOutput = true
            setRequestProperty("Content-Type", "application/json; charset=utf-8")
            setRequestProperty("Accept", "application/json")
        }
        try {
            conn.outputStream.use { it.write(payload) }
            val code = conn.responseCode
            val stream = if (code in 200..299) conn.inputStream else (conn.errorStream ?: conn.inputStream)
            val bodyText = BufferedReader(InputStreamReader(stream, Charsets.UTF_8)).use { it.readText() }
            return parseClaimResponse(code, bodyText)
        } finally {
            conn.disconnect()
        }
    }

    private fun showPastePairingDialog() {
        activePasteDialog?.dismiss()
        val pad = (20 * resources.displayMetrics.density).toInt()
        val container = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(pad, pad / 2, pad, 0)
        }
        val editPayload = EditText(this).apply {
            hint = getString(R.string.paste_pairing_hint)
            minLines = 4
            maxLines = 8
            gravity = Gravity.TOP or Gravity.START
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_FLAG_MULTI_LINE
            textSize = 13f
        }
        container.addView(editPayload)

        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.paste_pairing_title)
            .setView(container)
            .setNeutralButton(R.string.btn_paste_clipboard, null)
            .setNegativeButton(R.string.btn_cancel, null)
            .setPositiveButton(R.string.btn_confirm, null)
            .create()

        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_NEUTRAL).setOnClickListener {
                val cm = getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
                val clipText = cm?.primaryClip?.takeIf { it.itemCount > 0 }
                    ?.getItemAt(0)?.coerceToText(this)?.toString().orEmpty().trim()
                if (clipText.isEmpty()) {
                    Toast.makeText(this, "剪贴板为空，请先复制配对信息", Toast.LENGTH_SHORT).show()
                } else {
                    editPayload.setText(clipText)
                    editPayload.setSelection(clipText.length)
                }
            }
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val raw = editPayload.text?.toString().orEmpty().trim()
                if (raw.isEmpty()) {
                    editPayload.error = "请先粘贴配对信息"
                    return@setOnClickListener
                }
                dialog.dismiss()
                handleScannedQrPayload(raw)
            }
        }
        activePasteDialog = dialog
        dialog.show()
    }

    private fun showManualConnectDialog() {
        activeManualDialog?.dismiss()
        val view = LayoutInflater.from(this).inflate(R.layout.dialog_manual_connect, null)
        val editAddress = view.findViewById<EditText>(R.id.editManualAddress)
        val editPairCode = view.findViewById<EditText>(R.id.editManualPairCode)
        val editDeviceName = view.findViewById<EditText>(R.id.editManualDeviceName)

        val currentProfile = store.loadProfile()
        editAddress.setText(currentProfile?.customAddress.orEmpty())
        editDeviceName.setText(store.resolveDeviceName())

        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.btn_manual_connect)
            .setView(view)
            .setNegativeButton(R.string.btn_cancel, null)
            .setPositiveButton(R.string.btn_confirm, null)
            .create()

        dialog.setOnShowListener {
            dialog.getButton(AlertDialog.BUTTON_POSITIVE).setOnClickListener {
                val rawAddr = editAddress.text?.toString().orEmpty().trim()
                val pairCode = editPairCode.text?.toString().orEmpty().trim()
                val devName = editDeviceName.text?.toString().orEmpty().trim().ifEmpty { store.resolveDeviceName() }

                val target = try {
                    classifyCustomAddress(rawAddr)
                } catch (exc: Exception) {
                    editAddress.error = exc.message ?: "地址无效"
                    return@setOnClickListener
                }
                if (pairCode.isNotEmpty() && !pairCode.matches(Regex("\\d{6}"))) {
                    editPairCode.error = "配对码须为 6 位数字，或留空"
                    return@setOnClickListener
                }

                store.saveDeviceName(devName)
                dialog.dismiss()
                connectWithManualAddress(rawAddr, target, pairCode, devName)
            }
        }
        activeManualDialog = dialog
        dialog.show()
    }

    private fun connectWithManualAddress(
        rawAddr: String,
        target: CustomTarget,
        pairCode: String,
        deviceName: String,
    ) {
        setBusy(true, getString(R.string.pairing_in_progress))
        ioExecutor.execute {
            try {
                val pingId = LocalGateway.probeCustomInstance(target)
                    ?: error("未能确认电脑端实例，请检查地址和远程访问设置")
                val claim = if (pairCode.isEmpty()) null else when (target) {
                    is CustomTarget.TcpGateway -> claimPairViaTcp(target.host, target.port, pairCode, "", deviceName)
                    is CustomTarget.DirectHttps -> claimPairViaHttps(target.baseUrl, pairCode, deviceName)
                }
                val profile = manualProfile(
                    rawAddr, target, deviceName, pingId, claim,
                    existing = if (claim == null) store.loadProfile() else null,
                )
                store.saveProfile(profile)
                runOnUiThread {
                    setBusy(false, "")
                    activateProfile(profile)
                }
            } catch (exc: Exception) {
                runOnUiThread {
                    setBusy(false, "")
                    showToastOrSetupError(exc.message ?: "手动配对失败")
                }
            }
        }
    }

    private fun showSettingsDialog() {
        activeSettingsDialog?.dismiss()
        val view = LayoutInflater.from(this).inflate(R.layout.dialog_remote_settings, null)
        val summaryText = view.findViewById<TextView>(R.id.settingsSummaryText)
        val snap = RemoteRuntimeBus.snapshot.get()
        val profile = store.loadProfile()

        val etText = when (snap.easyTierStatus.state) {
            EasyTierManager.State.RUNNING -> "运行中（本地端口 ${snap.easyTierStatus.localPort}）"
            EasyTierManager.State.MISSING_BINARY -> "未内置专线核心，仅支持直连/自定义"
            EasyTierManager.State.STARTING -> "正在连接专线…"
            EasyTierManager.State.ERROR -> snap.easyTierStatus.errorMessage.ifBlank { "连接异常" }
            EasyTierManager.State.STOPPED -> "未启用"
        }
        val hostLabel = profile?.hostName?.ifBlank { profile.customAddress }.orEmpty().ifBlank { "未配对" }
        val gwLabel = if (snap.gatewayPort > 0) "127.0.0.1:${snap.gatewayPort}" else "未启动"
        summaryText.text = buildString {
            append("当前模式：").append(snap.route.label).append('\n')
            append("目标主机：").append(hostLabel).append('\n')
            append("本机网关：").append(gwLabel).append('\n')
            append("专线状态：").append(etText)
        }

        val dialog = AlertDialog.Builder(this)
            .setTitle(R.string.btn_open_settings)
            .setView(view)
            .setNegativeButton(R.string.btn_back, null)
            .create()

        view.findViewById<Button>(R.id.btnSettingsRescan).setOnClickListener {
            dialog.dismiss()
            launchQrScanner()
        }
        view.findViewById<Button>(R.id.btnSettingsPastePairing).setOnClickListener {
            dialog.dismiss()
            showPastePairingDialog()
        }
        view.findViewById<Button>(R.id.btnSettingsManual).setOnClickListener {
            dialog.dismiss()
            showManualConnectDialog()
        }
        view.findViewById<Button>(R.id.btnSettingsBattery).setOnClickListener {
            openBatteryOptimizationWhitelist()
        }
        view.findViewById<Button>(R.id.btnSettingsDisconnect).setOnClickListener {
            dialog.dismiss()
            confirmDisconnectAndClear()
        }

        activeSettingsDialog = dialog
        dialog.show()
    }

    @SuppressLint("BatteryLife")
    private fun openBatteryOptimizationWhitelist() {
        val pm = getSystemService(Context.POWER_SERVICE) as? PowerManager
        if (pm != null && pm.isIgnoringBatteryOptimizations(packageName)) {
            Toast.makeText(this, "已在电池优化白名单中", Toast.LENGTH_SHORT).show()
            return
        }
        try {
            startActivity(
                Intent(
                    Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS,
                    Uri.parse("package:$packageName"),
                ),
            )
        } catch (_: Exception) {
            try {
                startActivity(Intent(Settings.ACTION_IGNORE_BATTERY_OPTIMIZATION_SETTINGS))
            } catch (_: Exception) {
                Toast.makeText(this, "请在系统电池设置中允许本应用后台运行", Toast.LENGTH_LONG).show()
            }
        }
    }

    private fun confirmDisconnectAndClear() {
        AlertDialog.Builder(this)
            .setTitle("断开并清除本机绑定")
            .setMessage("清除后需重新扫码或输入配对码才能连接电脑端酒馆。")
            .setNegativeButton(R.string.btn_cancel, null)
            .setPositiveButton("确认清除") { _, _ -> performDisconnectAndClear() }
            .show()
    }

    private fun performDisconnectAndClear() {
        val profile = store.loadProfile()
        val snap = RemoteRuntimeBus.snapshot.get()
        val appCtx = applicationContext

        store.clearProfile()
        pendingSession.set(null)
        resetWebView()
        showSetupOverlay()

        if (profile == null || profile.deviceToken.isBlank() || snap.resolveWebUrl(profile) == null) {
            RemoteForegroundService.sendAction(appCtx, RemoteForegroundService.ACTION_DISCONNECT)
            return
        }

        Thread(
            {
                try {
                    if (!LocalGateway.probeRoute(profile, snap.route)) return@Thread
                    val custom = profile.resolveCustomTarget()
                    if (custom is CustomTarget.DirectHttps) {
                        val conn = (URL("${custom.baseUrl}/api/remote/logout").openConnection() as HttpURLConnection).apply {
                            requestMethod = "POST"
                            instanceFollowRedirects = false
                            connectTimeout = 2500
                            readTimeout = 2500
                            setRequestProperty("Authorization", "Bearer ${profile.deviceToken}")
                        }
                        try {
                            conn.responseCode
                        } finally {
                            conn.disconnect()
                        }
                    } else if (snap.route.host.isNotBlank() && snap.route.port in 1..65535) {
                        LocalGateway.executeRawHttp(
                            host = snap.route.host,
                            port = snap.route.port,
                            method = "POST",
                            path = "/api/remote/logout",
                            headers = mapOf("Authorization" to "Bearer ${profile.deviceToken}"),
                            bodyBytes = ByteArray(0),
                            timeoutMs = 2500,
                        )
                    } else if (snap.gatewayPort > 0 && snap.route.mode != RouteMode.OFFLINE) {
                        LocalGateway.executeRawHttp(
                            host = "127.0.0.1",
                            port = snap.gatewayPort,
                            method = "POST",
                            path = "/api/remote/logout",
                            headers = mapOf("Authorization" to "Bearer ${profile.deviceToken}"),
                            bodyBytes = ByteArray(0),
                            timeoutMs = 2500,
                        )
                    }
                } catch (_: Exception) {
                    // best-effort server revocation
                } finally {
                    if (store.loadProfile() == null) {
                        RemoteForegroundService.sendAction(appCtx, RemoteForegroundService.ACTION_DISCONNECT)
                    }
                }
            },
            "tavern-logout",
        ).apply {
            isDaemon = true
            start()
        }
    }

    private fun setBusy(busy: Boolean, message: String) {
        if (busy) {
            busyStatusText.text = message.ifBlank { getString(R.string.pairing_in_progress) }
            busyOverlay.visibility = View.VISIBLE
        } else {
            busyOverlay.visibility = View.GONE
        }
    }

    private fun showToastOrSetupError(message: String) {
        if (setupOverlay.visibility == View.VISIBLE) {
            setupStatusText.text = message
            setupStatusText.visibility = View.VISIBLE
        } else {
            Toast.makeText(this, message, Toast.LENGTH_LONG).show()
        }
    }

    private fun requestNotificationPermissionIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            val granted = ContextCompat.checkSelfPermission(
                this,
                Manifest.permission.POST_NOTIFICATIONS,
            ) == PackageManager.PERMISSION_GRANTED
            if (!granted) {
                notificationPermissionLauncher.launch(Manifest.permission.POST_NOTIFICATIONS)
            }
        }
    }

    private fun requestAudioFocus() {
        val am = getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        val attrs = AudioAttributes.Builder()
            .setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_SPEECH)
            .build()
        val req = AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
            .setAudioAttributes(attrs)
            .setAcceptsDelayedFocusGain(true)
            .setOnAudioFocusChangeListener { }
            .build()
        audioFocusRequest = req
        am.requestAudioFocus(req)
    }

    private fun abandonAudioFocus() {
        val am = getSystemService(Context.AUDIO_SERVICE) as? AudioManager ?: return
        audioFocusRequest?.let { am.abandonAudioFocusRequest(it) }
        audioFocusRequest = null
    }

    private fun effectivePort(uri: Uri): Int {
        if (uri.port != -1) return uri.port
        return if (uri.scheme.equals("https", ignoreCase = true)) 443 else 80
    }

    private fun openExternalUrl(uri: Uri) {
        try {
            startActivity(Intent(Intent.ACTION_VIEW, uri))
        } catch (_: Exception) {
        }
    }

    private fun resolveAcceptedMimeTypes(acceptTypes: Array<String>?): Array<String> {
        if (acceptTypes.isNullOrEmpty()) return emptyArray()
        val mimeMap = MimeTypeMap.getSingleton()
        val resolved = linkedSetOf<String>()
        for (raw in acceptTypes) {
            for (token in raw.split(',')) {
                val item = token.trim()
                if (item.isEmpty()) continue
                if (item.contains('/')) {
                    resolved.add(item)
                } else if (item.startsWith('.')) {
                    val ext = item.removePrefix(".").lowercase()
                    val mapped = mimeMap.getMimeTypeFromExtension(ext)
                    if (!mapped.isNullOrBlank()) {
                        resolved.add(mapped)
                    } else {
                        // Custom extensions (.vrm, .ytplugin.zip) must fall back to wildcard so Android picker shows them.
                        return emptyArray()
                    }
                }
            }
        }
        return resolved.toTypedArray()
    }

    private fun extractSelectedUris(data: Intent?): Array<Uri> {
        if (data == null) return emptyArray()
        val clip = data.clipData
        if (clip != null && clip.itemCount > 0) {
            return Array(clip.itemCount) { idx -> clip.getItemAt(idx).uri }
        }
        val single = data.data
        return if (single != null) arrayOf(single) else emptyArray()
    }

    inner class TavernMobileBridge {
        @JavascriptInterface
        fun getConnectionInfo(): String {
            return RemoteRuntimeBus.snapshot.get().toBridgeConnectionJson()
        }

        @JavascriptInterface
        fun openPairingScanner() {
            runOnUiThread { launchQrScanner() }
        }

        @JavascriptInterface
        fun openAppSettings() {
            runOnUiThread { showSettingsDialog() }
        }

        @JavascriptInterface
        fun consumePendingSession(): String {
            val target = pendingSession.getAndSet(null) ?: return ""
            return JSONObject().put("session_id", target.sessionId).put("character_id", target.characterId).toString()
        }

        @JavascriptInterface
        fun consumePendingSessionId(): String = pendingSession.getAndSet(null)?.sessionId.orEmpty()

        @JavascriptInterface
        fun reportBackendOffline(reason: String?) {
            runOnUiThread {
                val profile = store.loadProfile() ?: return@runOnUiThread
                lastLoadFailed = true
                pageLoadInFlight = false
                pageFinishedOnce = false
                RemoteForegroundService.sendAction(this@MainActivity, RemoteForegroundService.ACTION_REPROBE)
                val snap = RemoteRuntimeBus.snapshot.get()
                val errSnap = if (!reason.isNullOrBlank()) snap.copy(hostReachable = false, lastError = reason) else snap.copy(hostReachable = false)
                updateConnectionScreen(profile, errSnap)
            }
        }
    }
}
