package com.tavern.remote

import org.json.JSONObject
import java.io.ByteArrayOutputStream
import java.io.Closeable
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.Locale
import java.util.concurrent.Callable
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.ExecutorService
import java.util.concurrent.Executors
import java.util.concurrent.Future
import java.util.concurrent.RejectedExecutionException
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.atomic.AtomicReference

enum class RouteMode(val wireName: String, val displayLabel: String, val lanDirect: Boolean) {
    WIFI("wifi", "Wi-Fi 直连", true),
    EASYTIER("easytier", "加密专线", false),
    CUSTOM("custom", "自定义地址", false),
    OFFLINE("offline", "离线", false),
}

data class UpstreamRoute(
    val mode: RouteMode,
    val host: String,
    val port: Int,
    val label: String = mode.displayLabel,
) {
    fun toConnectionInfoJson(): String {
        val obj = JSONObject()
        obj.put("mode", mode.wireName)
        obj.put("label", label)
        obj.put("lanDirect", mode.lanDirect)
        return obj.toString()
    }
}

data class RawHttpResponse(
    val statusCode: Int,
    val headers: Map<String, String>,
    val body: String,
)

class LocalGateway(
    private val onRouteChanged: ((UpstreamRoute) -> Unit)? = null,
    private val onUpstreamConnectFailed: ((UpstreamRoute) -> Unit)? = null,
) {
    private class ActiveTunnel(
        val client: Socket,
        val upstream: Socket,
    ) : Closeable {
        override fun close() {
            closeQuietly(client)
            closeQuietly(upstream)
        }
    }

    private data class RouteState(
        val route: UpstreamRoute,
        val epoch: Long,
    )

    private val running = AtomicBoolean(false)
    private val routeLock = Any()
    private val nextEpoch = AtomicLong(1L)
    private val routeState = AtomicReference(RouteState(UpstreamRoute(RouteMode.OFFLINE, "", 0), 0L))
    private val activeTunnels = ConcurrentHashMap.newKeySet<ActiveTunnel>()
    private val lastFailureNotifyMs = AtomicLong(0L)

    internal var beforeUpstreamConnectHook: (() -> Unit)? = null

    @Volatile
    private var serverSocket: ServerSocket? = null

    @Volatile
    private var acceptThread: Thread? = null

    @Volatile
    private var workerPool: ExecutorService? = null

    @Volatile
    private var probePool: ExecutorService? = null

    val boundPort: Int
        get() = serverSocket?.localPort ?: 0

    val activeRoute: UpstreamRoute
        get() = routeState.get().route

    val activeTunnelCount: Int
        get() = activeTunnels.size

    internal val currentRouteEpoch: Long
        get() = routeState.get().epoch

    fun start(preferredPort: Int = DEFAULT_GATEWAY_PORT): Int {
        if (running.get()) {
            return boundPort
        }
        val loopback = InetAddress.getByName("127.0.0.1")
        val server = try {
            ServerSocket().apply {
                reuseAddress = true
                bind(InetSocketAddress(loopback, preferredPort))
            }
        } catch (exc: IOException) {
            if (preferredPort == 0) throw exc
            ServerSocket().apply {
                reuseAddress = true
                bind(InetSocketAddress(loopback, 0))
            }
        }

        serverSocket = server
        workerPool = Executors.newCachedThreadPool { runnable ->
            Thread(runnable, "tavern-gw-worker").apply { isDaemon = true }
        }
        probePool = Executors.newFixedThreadPool(4) { runnable ->
            Thread(runnable, "tavern-gw-probe").apply { isDaemon = true }
        }
        running.set(true)

        val accept = Thread({ runAcceptLoop(server) }, "tavern-gw-accept").apply {
            isDaemon = true
            start()
        }
        acceptThread = accept
        return server.localPort
    }

    fun stop() {
        if (!running.getAndSet(false) && serverSocket == null) {
            return
        }
        synchronized(routeLock) {
            routeState.set(RouteState(UpstreamRoute(RouteMode.OFFLINE, "", 0), nextEpoch.getAndIncrement()))
        }
        closeQuietly(serverSocket)
        serverSocket = null
        closeAllTunnels()
        acceptThread?.interrupt()
        acceptThread = null
        workerPool?.shutdownNow()
        workerPool = null
        probePool?.shutdownNow()
        probePool = null
    }

    fun switchRoute(newRoute: UpstreamRoute, forceResetSockets: Boolean = false): Boolean {
        val changed: Boolean
        val shouldNotify: Boolean
        synchronized(routeLock) {
            val prev = routeState.get()
            changed = prev.route != newRoute
            shouldNotify = changed || forceResetSockets
            if (shouldNotify) {
                routeState.set(RouteState(newRoute, nextEpoch.getAndIncrement()))
                closeAllTunnels()
            }
        }
        if (shouldNotify) {
            onRouteChanged?.invoke(newRoute)
        }
        return changed
    }

    fun closeAllTunnels() {
        val snapshot = activeTunnels.toList()
        activeTunnels.clear()
        for (tunnel in snapshot) {
            tunnel.close()
        }
    }

    fun probeAndSelectRoute(
        profile: RemoteProfile,
        easyTierLocalPort: Int,
        probeTimeoutMs: Int = DEFAULT_PROBE_TIMEOUT_MS,
        easyTierReady: Boolean = true,
    ): UpstreamRoute {
        val customTarget = profile.resolveCustomTarget()
        val chosen = when (customTarget) {
            is CustomTarget.TcpGateway -> {
                UpstreamRoute(RouteMode.CUSTOM, customTarget.host, customTarget.port)
            }
            is CustomTarget.DirectHttps -> {
                UpstreamRoute(RouteMode.CUSTOM, "", 0)
            }
            null -> {
                val lanWinner = findFirstHealthyLanIp(
                    lanIps = profile.lanIps,
                    remotePort = profile.remotePort,
                    expectedInstanceId = profile.instanceId,
                    timeoutMs = probeTimeoutMs,
                )
                if (lanWinner != null) {
                    UpstreamRoute(RouteMode.WIFI, lanWinner, profile.remotePort)
                } else if (profile.easytier?.enabled == true && easyTierReady && easyTierLocalPort in 1..65535) {
                    UpstreamRoute(RouteMode.EASYTIER, "127.0.0.1", easyTierLocalPort)
                } else {
                    UpstreamRoute(RouteMode.OFFLINE, "", 0)
                }
            }
        }
        switchRoute(chosen)
        return chosen
    }

    fun findFirstHealthyLanIp(
        lanIps: List<String>,
        remotePort: Int,
        expectedInstanceId: String,
        timeoutMs: Int = DEFAULT_PROBE_TIMEOUT_MS,
    ): String? {
        val candidates = lanIps.map { it.trim() }.filter { it.isNotEmpty() }.distinct()
        if (candidates.isEmpty() || remotePort !in 1..65535) return null
        if (candidates.size == 1) {
            val ip = candidates[0]
            return if (probeLanPing(ip, remotePort, expectedInstanceId, timeoutMs)) ip else null
        }

        val ownedPool = probePool == null
        val exec = probePool ?: Executors.newFixedThreadPool(minOf(candidates.size, 4)) { r ->
            Thread(r, "tavern-probe-tmp").apply { isDaemon = true }
        }
        return try {
            val futures: List<Pair<String, Future<Boolean>>> = candidates.map { ip ->
                ip to exec.submit(Callable {
                    probeLanPing(ip, remotePort, expectedInstanceId, timeoutMs)
                })
            }
            val deadlineNs = System.nanoTime() + TimeUnit.MILLISECONDS.toNanos(timeoutMs.toLong() + 250L)
            for ((ip, future) in futures) {
                val remainingMs = TimeUnit.NANOSECONDS.toMillis(deadlineNs - System.nanoTime()).coerceAtLeast(1L)
                val ok = try {
                    future.get(remainingMs, TimeUnit.MILLISECONDS)
                } catch (_: Exception) {
                    false
                }
                if (ok) {
                    for ((otherIp, otherFuture) in futures) {
                        if (otherIp != ip) otherFuture.cancel(true)
                    }
                    return ip
                }
            }
            null
        } finally {
            if (ownedPool) exec.shutdownNow()
        }
    }

    private fun runAcceptLoop(server: ServerSocket) {
        while (running.get() && !server.isClosed) {
            val client = try {
                server.accept()
            } catch (_: IOException) {
                break
            }
            val pool = workerPool
            if (!running.get() || pool == null || pool.isShutdown) {
                closeQuietly(client)
                break
            }
            try {
                pool.execute { handleAcceptedClient(client) }
            } catch (_: RejectedExecutionException) {
                closeQuietly(client)
                break
            }
        }
    }

    private fun handleAcceptedClient(client: Socket) {
        val snapshot = routeState.get()
        val route = snapshot.route
        val expectedEpoch = snapshot.epoch
        if (route.host.isBlank() || route.port !in 1..65535) {
            try {
                val body = """{"detail":"当前尚未连接到电脑端酒馆"}""".toByteArray(Charsets.UTF_8)
                val header = (
                    "HTTP/1.1 503 Service Unavailable\r\n" +
                        "Content-Type: application/json; charset=utf-8\r\n" +
                        "Content-Length: ${body.size}\r\n" +
                        "Cache-Control: no-store\r\n" +
                        "Connection: close\r\n\r\n"
                    ).toByteArray(Charsets.US_ASCII)
                client.getOutputStream().apply {
                    write(header)
                    write(body)
                    flush()
                }
            } catch (_: IOException) {
                // ignore write failure on closed socket
            } finally {
                closeQuietly(client)
            }
            return
        }

        val upstream = Socket()
        try {
            beforeUpstreamConnectHook?.invoke()
            if (!running.get() || routeState.get().epoch != expectedEpoch) {
                closeQuietly(upstream)
                closeQuietly(client)
                return
            }
            client.tcpNoDelay = true
            upstream.tcpNoDelay = true
            upstream.connect(InetSocketAddress(InetAddress.getByName(route.host), route.port), UPSTREAM_CONNECT_TIMEOUT_MS)
        } catch (_: Exception) {
            closeQuietly(upstream)
            closeQuietly(client)
            val now = System.currentTimeMillis()
            val prev = lastFailureNotifyMs.get()
            if (running.get() && routeState.get().epoch == expectedEpoch &&
                now - prev >= 1000L && lastFailureNotifyMs.compareAndSet(prev, now)
            ) {
                onUpstreamConnectFailed?.invoke(route)
            }
            return
        }

        val tunnel = ActiveTunnel(client, upstream)
        if (!running.get() || routeState.get().epoch != expectedEpoch) {
            tunnel.close()
            return
        }
        activeTunnels.add(tunnel)
        if (!running.get() || routeState.get().epoch != expectedEpoch) {
            activeTunnels.remove(tunnel)
            tunnel.close()
            return
        }

        val pool = workerPool
        if (pool == null || pool.isShutdown) {
            activeTunnels.remove(tunnel)
            tunnel.close()
            return
        }

        val remainingSides = AtomicInteger(2)
        val finishSide = { shutdownHalf: () -> Unit, errorClose: Boolean ->
            if (errorClose) {
                activeTunnels.remove(tunnel)
                tunnel.close()
            } else {
                try {
                    shutdownHalf()
                } catch (_: IOException) {
                }
                if (remainingSides.decrementAndGet() <= 0) {
                    activeTunnels.remove(tunnel)
                    tunnel.close()
                }
            }
        }

        try {
            pool.execute {
                val ok = pumpStream(client.getInputStream(), upstream.getOutputStream())
                finishSide({ if (!upstream.isClosed && !upstream.isOutputShutdown) upstream.shutdownOutput() }, !ok)
            }
            pool.execute {
                val ok = pumpStream(upstream.getInputStream(), client.getOutputStream())
                finishSide({ if (!client.isClosed && !client.isOutputShutdown) client.shutdownOutput() }, !ok)
            }
        } catch (_: RejectedExecutionException) {
            activeTunnels.remove(tunnel)
            tunnel.close()
        }
    }

    private fun pumpStream(input: InputStream, output: OutputStream): Boolean {
        val buffer = ByteArray(16 * 1024)
        return try {
            while (true) {
                val read = input.read(buffer)
                if (read < 0) break
                if (read > 0) {
                    output.write(buffer, 0, read)
                    output.flush()
                }
            }
            true
        } catch (_: IOException) {
            false
        }
    }

    companion object {
        const val DEFAULT_GATEWAY_PORT = 28790
        const val DEFAULT_PROBE_TIMEOUT_MS = 800
        private const val UPSTREAM_CONNECT_TIMEOUT_MS = 5000

        fun probeLanPing(
            host: String,
            port: Int,
            expectedInstanceId: String = "",
            timeoutMs: Int = DEFAULT_PROBE_TIMEOUT_MS,
        ): Boolean {
            if (host.isBlank() || port !in 1..65535) return false
            return try {
                val resp = executeRawHttp(
                    host = host,
                    port = port,
                    method = "GET",
                    path = "/api/remote/ping",
                    timeoutMs = timeoutMs,
                )
                if (resp.statusCode != 200) return false
                val json = JSONObject(resp.body)
                if (!json.optBoolean("ok", false)) return false
                if (expectedInstanceId.isNotBlank() && json.has("instance_id")) {
                    val actualId = json.optString("instance_id", "").trim()
                    if (actualId != expectedInstanceId) return false
                }
                true
            } catch (_: Exception) {
                false
            }
        }

        fun executeRawHttp(
            host: String,
            port: Int,
            method: String,
            path: String,
            headers: Map<String, String> = emptyMap(),
            bodyBytes: ByteArray? = null,
            timeoutMs: Int = 5000,
        ): RawHttpResponse {
            val socket = Socket()
            try {
                socket.tcpNoDelay = true
                socket.soTimeout = timeoutMs
                socket.connect(InetSocketAddress(InetAddress.getByName(host), port), timeoutMs)

                val hostHeader = if (host.contains(':') && !host.startsWith("[")) "[$host]:$port" else "$host:$port"
                val reqBuilder = StringBuilder()
                reqBuilder.append(method.uppercase(Locale.US)).append(' ').append(path).append(" HTTP/1.1\r\n")
                reqBuilder.append("Host: ").append(hostHeader).append("\r\n")
                reqBuilder.append("Connection: close\r\n")
                reqBuilder.append("Accept: application/json\r\n")
                for ((k, v) in headers) {
                    reqBuilder.append(k).append(": ").append(v).append("\r\n")
                }
                if (bodyBytes != null) {
                    if (!headers.keys.any { it.equals("Content-Type", ignoreCase = true) }) {
                        reqBuilder.append("Content-Type: application/json; charset=utf-8\r\n")
                    }
                    reqBuilder.append("Content-Length: ").append(bodyBytes.size).append("\r\n")
                }
                reqBuilder.append("\r\n")

                val out = socket.getOutputStream()
                out.write(reqBuilder.toString().toByteArray(Charsets.US_ASCII))
                if (bodyBytes != null && bodyBytes.isNotEmpty()) {
                    out.write(bodyBytes)
                }
                out.flush()

                val rawBytes = readBounded(socket.getInputStream(), 128 * 1024)
                return parseRawHttpResponse(rawBytes)
            } finally {
                closeQuietly(socket)
            }
        }

        private fun readBounded(input: InputStream, maxBytes: Int): ByteArray {
            val baos = ByteArrayOutputStream()
            val buf = ByteArray(4096)
            while (baos.size() < maxBytes) {
                val allowed = minOf(buf.size, maxBytes - baos.size())
                val read = input.read(buf, 0, allowed)
                if (read < 0) break
                if (read > 0) baos.write(buf, 0, read)
            }
            return baos.toByteArray()
        }

        private fun parseRawHttpResponse(rawBytes: ByteArray): RawHttpResponse {
            val headerEndIdx = findHeaderEnd(rawBytes)
            val headerBytes = if (headerEndIdx >= 0) rawBytes.copyOfRange(0, headerEndIdx) else rawBytes
            val sepLen = if (headerEndIdx >= 0 && headerEndIdx + 3 < rawBytes.size &&
                rawBytes[headerEndIdx] == '\r'.code.toByte()
            ) 4 else 2
            val bodyStart = if (headerEndIdx >= 0) minOf(rawBytes.size, headerEndIdx + sepLen) else rawBytes.size
            val bodyBytes = rawBytes.copyOfRange(bodyStart, rawBytes.size)

            val headerLines = String(headerBytes, Charsets.ISO_8859_1).split(Regex("\r?\n"))
            val statusCode = headerLines.firstOrNull()
                ?.split(' ', limit = 3)
                ?.getOrNull(1)
                ?.toIntOrNull()
                ?: 0

            val headersMap = linkedMapOf<String, String>()
            for (line in headerLines.drop(1)) {
                val idx = line.indexOf(':')
                if (idx > 0) {
                    val key = line.substring(0, idx).trim().lowercase(Locale.US)
                    val value = line.substring(idx + 1).trim()
                    headersMap[key] = value
                }
            }

            val transferEncoding = headersMap["transfer-encoding"].orEmpty()
            val decodedBody = if (transferEncoding.contains("chunked", ignoreCase = true)) {
                decodeChunkedBody(bodyBytes)
            } else {
                bodyBytes
            }
            return RawHttpResponse(
                statusCode = statusCode,
                headers = headersMap,
                body = String(decodedBody, Charsets.UTF_8),
            )
        }

        private fun findHeaderEnd(data: ByteArray): Int {
            for (i in 0 until data.size - 3) {
                if (data[i] == '\r'.code.toByte() &&
                    data[i + 1] == '\n'.code.toByte() &&
                    data[i + 2] == '\r'.code.toByte() &&
                    data[i + 3] == '\n'.code.toByte()
                ) {
                    return i
                }
            }
            for (i in 0 until data.size - 1) {
                if (data[i] == '\n'.code.toByte() && data[i + 1] == '\n'.code.toByte()) {
                    return i
                }
            }
            return -1
        }

        private fun decodeChunkedBody(raw: ByteArray): ByteArray {
            val out = ByteArrayOutputStream()
            var pos = 0
            while (pos < raw.size) {
                var lineEnd = -1
                for (i in pos until raw.size - 1) {
                    if (raw[i] == '\r'.code.toByte() && raw[i + 1] == '\n'.code.toByte()) {
                        lineEnd = i
                        break
                    }
                }
                if (lineEnd < 0) break
                val sizeHex = String(raw, pos, lineEnd - pos, Charsets.US_ASCII)
                    .substringBefore(';')
                    .trim()
                val chunkSize = sizeHex.toIntOrNull(16) ?: break
                pos = lineEnd + 2
                if (chunkSize <= 0) break
                val toCopy = minOf(chunkSize, raw.size - pos)
                if (toCopy <= 0) break
                out.write(raw, pos, toCopy)
                pos += toCopy + 2
            }
            return out.toByteArray()
        }

        private fun closeQuietly(closeable: Closeable?) {
            if (closeable == null) return
            try {
                closeable.close()
            } catch (_: IOException) {
            }
        }
    }
}
