package com.tavern.remote

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertThrows
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.IOException
import java.net.InetAddress
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.CountDownLatch
import java.util.concurrent.FutureTask
import java.util.concurrent.TimeUnit

class GatewayAndPairingTest {

    private fun buildSampleQrJson(
        version: Int = 1,
        instanceId: String = "inst-sample-01",
        lanIps: List<String> = listOf("127.0.0.1"),
        remotePort: Int = 18791,
        pairCode: String = "123456",
        easytierEnabled: Boolean = true,
    ): String {
        val et = JSONObject().apply {
            put("enabled", easytierEnabled)
            put("network_name", "tavern-sample-net")
            put("network_secret", "example-network-secret")
            put("virtual_ip", "10.144.144.1/24")
            put("peers", JSONArray(listOf("tcp://public.easytier.top:11010")))
        }
        return JSONObject().apply {
            put("v", version)
            put("instance_id", instanceId)
            put("host_name", "SampleHost")
            put("lan_ips", JSONArray(lanIps))
            put("remote_port", remotePort)
            put("pair_code", pairCode)
            put("pair_secret", "example-pair-secret")
            put("easytier", et)
        }.toString()
    }

    private fun startOneShotHttpServer(
        statusLine: String,
        jsonBody: String,
        beforeResponse: () -> Unit = {},
    ): Pair<ServerSocket, Thread> {
        val server = ServerSocket(0, 8, InetAddress.getByName("127.0.0.1"))
        val worker = Thread {
            while (!server.isClosed) {
                val client = try {
                    server.accept()
                } catch (_: IOException) {
                    break
                }
                Thread {
                    client.use { sock ->
                        sock.soTimeout = 2000
                        val input = sock.getInputStream()
                        val buf = ByteArray(1024)
                        try {
                            input.read(buf)
                        } catch (_: IOException) {
                        }
                        beforeResponse()
                        val bodyBytes = jsonBody.toByteArray(Charsets.UTF_8)
                        val resp = (
                            "HTTP/1.1 $statusLine\r\n" +
                                "Content-Type: application/json; charset=utf-8\r\n" +
                                "Content-Length: ${bodyBytes.size}\r\n" +
                                "Connection: close\r\n\r\n"
                            ).toByteArray(Charsets.US_ASCII)
                        sock.getOutputStream().apply {
                            write(resp)
                            write(bodyBytes)
                            flush()
                        }
                    }
                }.apply {
                    isDaemon = true
                    start()
                }
            }
        }.apply {
            isDaemon = true
            start()
        }
        return server to worker
    }

    private fun reserveClosedPort(): Int {
        ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { sock ->
            return sock.localPort
        }
    }

    @Test
    fun parseQrPayload_parsesValidPayloadAndNormalizesVirtualIp() {
        val payload = parseQrPayload(buildSampleQrJson())
        assertEquals(1, payload.version)
        assertEquals("inst-sample-01", payload.instanceId)
        assertEquals("SampleHost", payload.hostName)
        assertEquals(listOf("127.0.0.1"), payload.lanIps)
        assertEquals(18791, payload.remotePort)
        assertEquals("123456", payload.pairCode)
        assertEquals("example-pair-secret", payload.pairSecret)
        val et = payload.easytier!!
        assertTrue(et.enabled)
        assertEquals("tavern-sample-net", et.networkName)
        assertEquals("10.144.144.1", et.virtualIp)
        assertEquals(listOf("tcp://public.easytier.top:11010"), et.peers)
    }

    @Test
    fun parseQrPayload_rejectsUnsupportedVersionAndMissingCode() {
        assertThrows(IllegalArgumentException::class.java) {
            parseQrPayload(buildSampleQrJson(version = 2))
        }
        assertThrows(IllegalArgumentException::class.java) {
            parseQrPayload(buildSampleQrJson(pairCode = ""))
        }
        assertThrows(IllegalArgumentException::class.java) {
            parseQrPayload("{not-json")
        }
    }

    @Test
    fun classifyCustomAddress_handlesHttpBareHostPortHttpsAndRejectsInvalidSchemes() {
        val httpTarget = classifyCustomAddress("http://198.51.100.10:18791/")
        assertEquals(CustomTarget.TcpGateway("198.51.100.10", 18791), httpTarget)

        val bareTarget = classifyCustomAddress("198.51.100.10:18791")
        assertEquals(CustomTarget.TcpGateway("198.51.100.10", 18791), bareTarget)

        val httpsTarget = classifyCustomAddress("https://tavern.example.com:8443/chat/")
        assertEquals(CustomTarget.DirectHttps("https://tavern.example.com:8443/chat"), httpsTarget)

        assertThrows(IllegalArgumentException::class.java) {
            classifyCustomAddress("ftp://example.com:21")
        }
        assertThrows(IllegalArgumentException::class.java) {
            classifyCustomAddress("javascript:alert(1)")
        }
        assertThrows(IllegalArgumentException::class.java) {
            classifyCustomAddress("no-port-host")
        }
    }

    @Test
    fun localGateway_forwardsTcpTrafficAndFallsBackWhenPreferredPortIsBusy() {
        val (upstream, _) = startOneShotHttpServer("200 OK", """{"ok":true,"source":"upstream-a"}""")
        val busyBlocker = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val gateway = LocalGateway()
        try {
            val gwPort = gateway.start(preferredPort = busyBlocker.localPort)
            assertTrue(gwPort > 0)
            assertTrue(gwPort != busyBlocker.localPort)

            gateway.switchRoute(UpstreamRoute(RouteMode.WIFI, "127.0.0.1", upstream.localPort))
            val resp = LocalGateway.executeRawHttp("127.0.0.1", gwPort, "GET", "/api/remote/session")
            assertEquals(200, resp.statusCode)
            assertTrue(resp.body.contains("upstream-a"))
            assertEquals("wifi", JSONObject(gateway.activeRoute.toConnectionInfoJson()).getString("mode"))
        } finally {
            gateway.stop()
            busyBlocker.close()
            upstream.close()
        }
    }

    @Test
    fun probeAndSelectRoute_prefersHealthyLanAndFallsBackToEasyTierOnFailureOrMismatch() {
        val (healthyPingServer, _) = startOneShotHttpServer(
            "200 OK",
            """{"ok":true,"instance_id":"inst-alpha","remote":true}""",
        )
        val (mismatchedPingServer, _) = startOneShotHttpServer(
            "200 OK",
            """{"ok":true,"instance_id":"inst-wrong","remote":true}""",
        )
        val deadPort = reserveClosedPort()
        val gateway = LocalGateway()
        try {
            gateway.start(0)
            val etCfg = EasyTierConfig(
                enabled = true,
                networkName = "tavern-sample-net",
                networkSecret = "example-network-secret",
                virtualIp = "10.144.144.1",
                peers = listOf("tcp://public.easytier.top:11010"),
            )

            val wifiProfile = RemoteProfile(
                instanceId = "inst-alpha",
                hostName = "PC",
                lanIps = listOf("127.0.0.1"),
                remotePort = healthyPingServer.localPort,
                deviceToken = "dummy-token-value",
                deviceId = "dev-1",
                deviceName = "Phone",
                easytier = etCfg,
            )
            val selectedWifi = gateway.probeAndSelectRoute(wifiProfile, easyTierLocalPort = 28799, probeTimeoutMs = 500)
            assertEquals(RouteMode.WIFI, selectedWifi.mode)
            assertEquals(healthyPingServer.localPort, selectedWifi.port)

            val mismatchedProfile = wifiProfile.copy(remotePort = mismatchedPingServer.localPort)
            val fallbackAfterMismatch = gateway.probeAndSelectRoute(
                mismatchedProfile,
                easyTierLocalPort = 28799,
                probeTimeoutMs = 500,
            )
            assertEquals(RouteMode.EASYTIER, fallbackAfterMismatch.mode)
            assertEquals("127.0.0.1", fallbackAfterMismatch.host)
            assertEquals(28799, fallbackAfterMismatch.port)

            val deadLanProfile = wifiProfile.copy(remotePort = deadPort)
            val fallbackAfterDeadLan = gateway.probeAndSelectRoute(
                deadLanProfile,
                easyTierLocalPort = 28801,
                probeTimeoutMs = 300,
            )
            assertEquals(RouteMode.EASYTIER, fallbackAfterDeadLan.mode)
            assertEquals(28801, fallbackAfterDeadLan.port)
        } finally {
            gateway.stop()
            healthyPingServer.close()
            mismatchedPingServer.close()
        }
    }

    @Test
    fun stop_discardsPendingLanProbeEvenAfterRestart() {
        for (restart in listOf(false, true)) {
            val probing = CountDownLatch(1)
            val release = CountDownLatch(1)
            val (server, _) = startOneShotHttpServer("200 OK", """{"ok":true,"instance_id":"pc"}""") {
                probing.countDown()
                release.await(3, TimeUnit.SECONDS)
            }
            val changes = mutableListOf<RouteMode>()
            val gateway = LocalGateway(onRouteChanged = { changes.add(it.mode) })
            try {
                gateway.start(0)
                val profile = RemoteProfile("pc", "PC", listOf("127.0.0.1"), server.localPort, "", "", "", null)
                val probe = FutureTask { gateway.probeAndSelectRoute(profile, 0, probeTimeoutMs = 3000) }
                Thread(probe).apply { isDaemon = true }.start()
                assertTrue(probing.await(2, TimeUnit.SECONDS))
                gateway.stop()
                if (restart) gateway.start(0)
                release.countDown()
                assertEquals(RouteMode.OFFLINE, probe.get(3, TimeUnit.SECONDS).mode)
                assertEquals(RouteMode.OFFLINE, gateway.activeRoute.mode)
                assertTrue(changes.isEmpty())
            } finally {
                release.countDown()
                gateway.stop()
                server.close()
            }
        }
    }

    @Test
    fun switchRoute_closesExistingActiveSocketsAndRoutesNewConnectionsToNewTarget() {
        val serverA = ServerSocket(0, 4, InetAddress.getByName("127.0.0.1"))
        val acceptedOnA = CountDownLatch(1)
        val serverASocketHolder = arrayOfNulls<Socket>(1)
        Thread {
            try {
                serverASocketHolder[0] = serverA.accept()
                acceptedOnA.countDown()
            } catch (_: IOException) {
            }
        }.apply { isDaemon = true; start() }

        val (serverB, _) = startOneShotHttpServer("200 OK", """{"ok":true,"source":"upstream-b"}""")
        val gateway = LocalGateway()
        try {
            val gwPort = gateway.start(0)
            gateway.switchRoute(UpstreamRoute(RouteMode.WIFI, "127.0.0.1", serverA.localPort))

            val staleClient = Socket()
            staleClient.connect(InetSocketAddress(InetAddress.getByName("127.0.0.1"), gwPort), 2000)
            staleClient.soTimeout = 2000
            assertTrue("Upstream A should accept tunneled socket", acceptedOnA.await(2, TimeUnit.SECONDS))

            // Wait briefly until active tunnel is registered before switching route.
            val deadline = System.currentTimeMillis() + 1500L
            while (gateway.activeTunnelCount == 0 && System.currentTimeMillis() < deadline) {
                Thread.sleep(20L)
            }
            assertTrue(gateway.activeTunnelCount >= 1)

            val changed = gateway.switchRoute(UpstreamRoute(RouteMode.EASYTIER, "127.0.0.1", serverB.localPort))
            assertTrue(changed)

            // Existing tunneled socket must be terminated immediately upon route change.
            val readResult = try {
                staleClient.getInputStream().read()
            } catch (_: IOException) {
                -1
            }
            assertEquals(-1, readResult)
            assertFalse(gateway.activeTunnelCount > 0)
            staleClient.close()

            // Subsequent request over the same gateway port reaches upstream B cleanly.
            val respB = LocalGateway.executeRawHttp("127.0.0.1", gwPort, "GET", "/api/remote/ping")
            assertEquals(200, respB.statusCode)
            assertTrue(respB.body.contains("upstream-b"))
        } finally {
            gateway.stop()
            serverASocketHolder[0]?.close()
            serverA.close()
            serverB.close()
        }
    }

    @Test
    fun buildEasyTierToml_preservesForwardSlashesAndEscapesControlChars() {
        val cfg = EasyTierConfig(
            enabled = true,
            networkName = "tavern-sample-net",
            networkSecret = "example-network-secret",
            virtualIp = "10.144.144.1",
            peers = listOf("tcp://public.easytier.top:11010", "udp://198.51.100.2:11010"),
        )
        val toml = buildEasyTierToml(cfg)
        assertTrue(toml.contains("uri = \"tcp://public.easytier.top:11010\""))
        assertTrue(toml.contains("uri = \"udp://198.51.100.2:11010\""))
        assertFalse("TOML must never contain JSON-escaped slashes", toml.contains("\\/"))
        assertTrue(toml.contains("no_tun = true"))

        val quoted = tomlQuote("a/b\\c\"d\ne\tf\u000C")
        assertEquals("\"a/b\\\\c\\\"d\\ne\\tf\\f\"", quoted)
        assertFalse(quoted.contains("\\/"))
    }

    @Test
    fun switchRoute_cancelsInFlightConnectBeforeTunnelRegistration() {
        val (serverA, _) = startOneShotHttpServer("200 OK", """{"ok":true,"source":"upstream-a"}""")
        val (serverB, _) = startOneShotHttpServer("200 OK", """{"ok":true,"source":"upstream-b"}""")
        val gateway = LocalGateway()
        val enteredHook = CountDownLatch(1)
        val allowHookProceed = CountDownLatch(1)
        try {
            val gwPort = gateway.start(0)
            gateway.switchRoute(UpstreamRoute(RouteMode.WIFI, "127.0.0.1", serverA.localPort))
            val initialEpoch = gateway.currentRouteEpoch

            gateway.beforeUpstreamConnectHook = {
                if (enteredHook.count > 0) {
                    enteredHook.countDown()
                    allowHookProceed.await(2, TimeUnit.SECONDS)
                }
            }

            val inFlightClient = Socket()
            inFlightClient.connect(InetSocketAddress(InetAddress.getByName("127.0.0.1"), gwPort), 2000)
            inFlightClient.soTimeout = 2000
            assertTrue("Worker should enter connect hook", enteredHook.await(2, TimeUnit.SECONDS))

            // Route switches while the first client is mid-connect.
            gateway.switchRoute(UpstreamRoute(RouteMode.EASYTIER, "127.0.0.1", serverB.localPort))
            assertTrue(gateway.currentRouteEpoch > initialEpoch)
            allowHookProceed.countDown()

            val staleRead = try {
                inFlightClient.getInputStream().read()
            } catch (_: IOException) {
                -1
            }
            assertEquals(-1, staleRead)
            assertEquals(0, gateway.activeTunnelCount)
            inFlightClient.close()

            gateway.beforeUpstreamConnectHook = null
            val respB = LocalGateway.executeRawHttp("127.0.0.1", gwPort, "GET", "/api/remote/ping")
            assertEquals(200, respB.statusCode)
            assertTrue(respB.body.contains("upstream-b"))
        } finally {
            gateway.stop()
            serverA.close()
            serverB.close()
        }
    }

    @Test
    fun stop_whileConnectInFlight_closesClientCleanly() {
        val (serverA, _) = startOneShotHttpServer("200 OK", """{"ok":true}""")
        val gateway = LocalGateway()
        val enteredHook = CountDownLatch(1)
        val allowHookProceed = CountDownLatch(1)
        try {
            val gwPort = gateway.start(0)
            gateway.switchRoute(UpstreamRoute(RouteMode.WIFI, "127.0.0.1", serverA.localPort))
            gateway.beforeUpstreamConnectHook = {
                enteredHook.countDown()
                allowHookProceed.await(2, TimeUnit.SECONDS)
            }

            val client = Socket()
            client.connect(InetSocketAddress(InetAddress.getByName("127.0.0.1"), gwPort), 2000)
            client.soTimeout = 2000
            assertTrue(enteredHook.await(2, TimeUnit.SECONDS))

            gateway.stop()
            allowHookProceed.countDown()

            val readVal = try {
                client.getInputStream().read()
            } catch (_: IOException) {
                -1
            }
            assertEquals(-1, readVal)
            assertEquals(0, gateway.activeTunnelCount)
            client.close()
        } finally {
            gateway.stop()
            serverA.close()
        }
    }
}
