package com.tavern.remote

import android.content.Context
import java.io.BufferedReader
import java.io.File
import java.io.InputStreamReader
import java.net.InetAddress
import java.net.ServerSocket
import java.util.ArrayDeque
import java.util.Locale
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

internal fun tomlQuote(value: String): String {
    val sb = StringBuilder(value.length + 2)
    sb.append('"')
    for (ch in value) {
        when (ch) {
            '\\' -> sb.append("\\\\")
            '"' -> sb.append("\\\"")
            '\b' -> sb.append("\\b")
            '\t' -> sb.append("\\t")
            '\n' -> sb.append("\\n")
            '\u000C' -> sb.append("\\f")
            '\r' -> sb.append("\\r")
            else -> {
                val code = ch.code
                if (code < 0x20 || code == 0x7F) {
                    sb.append(String.format(Locale.US, "\\u%04X", code))
                } else {
                    sb.append(ch)
                }
            }
        }
    }
    sb.append('"')
    return sb.toString()
}

internal fun buildEasyTierToml(config: EasyTierConfig): String {
    val sb = StringBuilder()
    sb.append("instance_name = \"tavern-remote-android\"\n")
    sb.append("hostname = \"tavern-android\"\n")
    sb.append("dhcp = true\n\n")
    sb.append("[network_identity]\n")
    sb.append("network_name = ").append(tomlQuote(config.networkName)).append('\n')
    sb.append("network_secret = ").append(tomlQuote(config.networkSecret)).append('\n')
    for (peer in config.peers) {
        val cleanPeer = peer.trim()
        if (cleanPeer.isNotEmpty()) {
            sb.append("\n[[peer]]\n")
            sb.append("uri = ").append(tomlQuote(cleanPeer)).append('\n')
        }
    }
    sb.append("\n[flags]\n")
    sb.append("no_tun = true\n")
    sb.append("use_smoltcp = true\n")
    return sb.toString()
}

class EasyTierManager(context: Context) {

    enum class State {
        STOPPED,
        STARTING,
        RUNNING,
        MISSING_BINARY,
        ERROR,
    }

    data class StatusSnapshot(
        val state: State,
        val running: Boolean,
        val localPort: Int,
        val binaryAvailable: Boolean,
        val errorMessage: String,
        val stderrTail: List<String>,
    )

    private val appContext = context.applicationContext
    private val lifecycleLock = Any()
    private val stateLock = Any()
    private val active = AtomicBoolean(false)
    private val activeProcess = AtomicReference<Process?>(null)
    private val stderrRing = ArrayDeque<String>(STDERR_MAX_LINES)

    @Volatile
    private var supervisorThread: Thread? = null

    @Volatile
    private var state: State = State.STOPPED

    @Volatile
    private var localForwardPort: Int = 0

    @Volatile
    private var errorMessage: String = ""

    fun coreBinaryFile(): File {
        return File(appContext.applicationInfo.nativeLibraryDir, CORE_BINARY_NAME)
    }

    fun jniLibraryFile(): File {
        return File(appContext.applicationInfo.nativeLibraryDir, JNI_LIBRARY_NAME)
    }

    fun runtimeConfigFile(): File {
        return File(appContext.filesDir, RUNTIME_TOML_NAME)
    }

    fun isBinaryAvailable(): Boolean {
        val bin = coreBinaryFile()
        return bin.isFile && bin.length() > 0L
    }

    fun start(config: EasyTierConfig, remotePort: Int): Int {
        synchronized(lifecycleLock) {
            stopInternal()
            if (!config.enabled) {
                return 0
            }
            if (config.networkName.isBlank() || config.networkSecret.isBlank() || remotePort !in 1..65535) {
                synchronized(stateLock) {
                    state = State.ERROR
                    errorMessage = "EasyTier 专线配置不完整"
                    localForwardPort = 0
                }
                return 0
            }

            val coreBin = coreBinaryFile()
            if (!isBinaryAvailable()) {
                synchronized(stateLock) {
                    state = State.MISSING_BINARY
                    localForwardPort = 0
                    errorMessage = if (jniLibraryFile().isFile) {
                        "当前安装包仅含 JNI 库，缺少可执行核心 $CORE_BINARY_NAME；局域网 Wi-Fi 直连仍可正常使用"
                    } else {
                        "未检测到内置 EasyTier 核心；局域网 Wi-Fi 直连与自定义地址仍可正常使用"
                    }
                }
                return 0
            }

            val forwardPort = allocateLoopbackPort()
            synchronized(stateLock) {
                stderrRing.clear()
                localForwardPort = forwardPort
                state = State.STARTING
                errorMessage = ""
                active.set(true)

                val thread = Thread(
                    { runSupervisorLoop(coreBin, config, remotePort, forwardPort) },
                    "tavern-easytier-supervisor",
                ).apply {
                    isDaemon = true
                }
                supervisorThread = thread
                thread.start()
            }
            return forwardPort
        }
    }

    fun stop() {
        synchronized(lifecycleLock) {
            stopInternal()
        }
    }

    private fun stopInternal() {
        val threadToJoin: Thread?
        synchronized(stateLock) {
            active.set(false)
            threadToJoin = supervisorThread
            supervisorThread = null
            destroyProcess(activeProcess.getAndSet(null))
            deleteConfigFiles()
            state = State.STOPPED
            localForwardPort = 0
            errorMessage = ""
        }
        threadToJoin?.interrupt()
        if (threadToJoin != null && threadToJoin !== Thread.currentThread()) {
            try {
                threadToJoin.join(1000)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
            }
        }
        deleteConfigFiles()
    }

    fun statusSnapshot(): StatusSnapshot {
        synchronized(stateLock) {
            val running = active.get() && state == State.RUNNING && activeProcess.get()?.isAlive == true
            return StatusSnapshot(
                state = state,
                running = running,
                localPort = localForwardPort,
                binaryAvailable = isBinaryAvailable(),
                errorMessage = errorMessage,
                stderrTail = stderrRing.toList(),
            )
        }
    }

    private fun runSupervisorLoop(
        coreBin: File,
        config: EasyTierConfig,
        remotePort: Int,
        forwardPort: Int,
    ) {
        var backoffMs = 1000L
        val cleanPcIp = config.virtualIp.substringBefore('/').trim().ifEmpty { "10.144.144.1" }
        val forwardSpec = "tcp://127.0.0.1:$forwardPort/$cleanPcIp:$remotePort"

        while (active.get() && !Thread.currentThread().isInterrupted) {
            val startedAtMs = System.currentTimeMillis()
            val configFile = runtimeConfigFile()
            var process: Process? = null
            try {
                writeTomlAtomically(configFile, buildEasyTierToml(config))
                if (!coreBin.canExecute()) {
                    coreBin.setExecutable(true, true)
                }
                val pb = ProcessBuilder(
                    coreBin.absolutePath,
                    "-c",
                    configFile.absolutePath,
                    "--no-tun",
                    "--port-forward",
                    forwardSpec,
                )
                pb.directory(appContext.filesDir)
                pb.redirectErrorStream(false)
                process = pb.start()
                activeProcess.set(process)
                synchronized(stateLock) {
                    if (active.get()) {
                        state = State.RUNNING
                        errorMessage = ""
                    }
                }

                val stdoutReader = spawnOutputReader(process.inputStream, config.networkSecret, recordStderr = false)
                val stderrReader = spawnOutputReader(process.errorStream, config.networkSecret, recordStderr = true)

                val exitCode = process.waitFor()
                stdoutReader.join(500)
                stderrReader.join(500)

                if (!active.get()) {
                    break
                }
                val livedMs = System.currentTimeMillis() - startedAtMs
                if (livedMs >= 30_000L) {
                    backoffMs = 1000L
                }
                synchronized(stateLock) {
                    if (active.get()) {
                        state = State.ERROR
                        errorMessage = "EasyTier 隧道意外退出 (退出码 $exitCode)，正在重连…"
                    }
                }
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                break
            } catch (exc: Exception) {
                if (!active.get()) break
                synchronized(stateLock) {
                    state = State.ERROR
                    errorMessage = redactLogLine("EasyTier 启动失败: ${exc.message}", config.networkSecret)
                }
            } finally {
                activeProcess.compareAndSet(process, null)
                destroyProcess(process)
                deleteConfigFiles()
            }

            if (!active.get()) break
            try {
                Thread.sleep(backoffMs)
            } catch (_: InterruptedException) {
                Thread.currentThread().interrupt()
                break
            }
            backoffMs = minOf(backoffMs * 2L, MAX_BACKOFF_MS)
        }
    }

    private fun spawnOutputReader(
        stream: java.io.InputStream,
        secretToRedact: String,
        recordStderr: Boolean,
    ): Thread {
        val readerThread = Thread(
            {
                try {
                    BufferedReader(InputStreamReader(stream, Charsets.UTF_8)).use { reader ->
                        while (true) {
                            val line = reader.readLine() ?: break
                            if (recordStderr && line.isNotBlank()) {
                                val cleaned = redactLogLine(line, secretToRedact)
                                synchronized(stateLock) {
                                    if (stderrRing.size >= STDERR_MAX_LINES) {
                                        stderrRing.removeFirst()
                                    }
                                    stderrRing.addLast(cleaned)
                                }
                            }
                        }
                    }
                } catch (_: Exception) {
                    // ignore stream close on shutdown
                }
            },
            if (recordStderr) "tavern-easytier-err" else "tavern-easytier-out",
        ).apply {
            isDaemon = true
            start()
        }
        return readerThread
    }

    private fun writeTomlAtomically(dest: File, content: String) {
        dest.parentFile?.mkdirs()
        val tmp = File(dest.parentFile, "${dest.name}.tmp")
        tmp.writeText(content, Charsets.UTF_8)
        if (!tmp.renameTo(dest)) {
            dest.writeText(content, Charsets.UTF_8)
            tmp.delete()
        }
    }

    private fun deleteConfigFiles() {
        try {
            val cfg = runtimeConfigFile()
            cfg.delete()
            File(cfg.parentFile, "${cfg.name}.tmp").delete()
        } catch (_: Exception) {
            // ignore cleanup errors
        }
    }

    private fun destroyProcess(process: Process?) {
        if (process == null) return
        try {
            if (process.isAlive) {
                process.destroy()
                if (!process.waitFor(500, TimeUnit.MILLISECONDS)) {
                    process.destroyForcibly()
                    process.waitFor(500, TimeUnit.MILLISECONDS)
                }
            }
        } catch (_: InterruptedException) {
            process.destroyForcibly()
            Thread.currentThread().interrupt()
        } catch (_: Exception) {
            // ignore teardown error
        } finally {
            try {
                process.inputStream.close()
            } catch (_: Exception) {
            }
            try {
                process.errorStream.close()
            } catch (_: Exception) {
            }
            try {
                process.outputStream.close()
            } catch (_: Exception) {
            }
        }
    }

    private fun allocateLoopbackPort(): Int {
        return try {
            ServerSocket(0, 1, InetAddress.getByName("127.0.0.1")).use { it.localPort }
        } catch (_: Exception) {
            DEFAULT_FORWARD_PORT
        }
    }

    private fun redactLogLine(line: String, extraSecret: String): String {
        var out = line
        if (extraSecret.length >= 4) {
            out = out.replace(extraSecret, "[REDACTED]")
        }
        out = out.replace(Regex("""(?i)\b(network_secret|pair_secret|token|authorization)\s*[:=]\s*\S+"""), "$1=[REDACTED]")
        return out
    }

    companion object {
        const val CORE_BINARY_NAME = "libeasytier_core.so"
        const val JNI_LIBRARY_NAME = "libeasytier_android_jni.so"
        private const val RUNTIME_TOML_NAME = "easytier_runtime.toml"
        private const val DEFAULT_FORWARD_PORT = 28792
        private const val STDERR_MAX_LINES = 40
        private const val MAX_BACKOFF_MS = 15_000L
    }
}
