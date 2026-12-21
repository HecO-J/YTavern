package com.tavern.remote

import android.content.Context
import android.os.Build
import android.security.keystore.KeyGenParameterSpec
import android.security.keystore.KeyProperties
import android.util.Base64
import org.json.JSONArray
import org.json.JSONObject
import java.net.URI
import java.security.KeyStore
import javax.crypto.Cipher
import javax.crypto.KeyGenerator
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec

data class EasyTierConfig(
    val enabled: Boolean,
    val networkName: String,
    val networkSecret: String,
    val virtualIp: String,
    val peers: List<String>,
)

data class QrPairingPayload(
    val version: Int,
    val instanceId: String,
    val hostName: String,
    val lanIps: List<String>,
    val remotePort: Int,
    val pairCode: String,
    val pairSecret: String,
    val easytier: EasyTierConfig?,
)

data class RemoteProfile(
    val instanceId: String,
    val hostName: String,
    val lanIps: List<String>,
    val remotePort: Int,
    val deviceToken: String,
    val deviceId: String,
    val deviceName: String,
    val easytier: EasyTierConfig?,
    val customAddress: String = "",
) {
    fun resolveCustomTarget(): CustomTarget? {
        val raw = customAddress.trim()
        if (raw.isEmpty()) return null
        return classifyCustomAddress(raw)
    }

    fun toJsonString(): String {
        val root = JSONObject()
        root.put("instance_id", instanceId)
        root.put("host_name", hostName)
        root.put("lan_ips", JSONArray(lanIps))
        root.put("remote_port", remotePort)
        root.put("device_token", deviceToken)
        root.put("device_id", deviceId)
        root.put("device_name", deviceName)
        root.put("custom_address", customAddress)
        if (easytier != null) {
            val et = JSONObject()
            et.put("enabled", easytier.enabled)
            et.put("network_name", easytier.networkName)
            et.put("network_secret", easytier.networkSecret)
            et.put("virtual_ip", easytier.virtualIp)
            et.put("peers", JSONArray(easytier.peers))
            root.put("easytier", et)
        }
        return root.toString()
    }

    companion object {
        fun fromJsonString(raw: String): RemoteProfile? {
            if (raw.isBlank()) return null
            return try {
                val root = JSONObject(raw)
                val lanArray = root.optJSONArray("lan_ips")
                val lanIps = buildList {
                    if (lanArray != null) {
                        for (i in 0 until lanArray.length()) {
                            val ip = lanArray.optString(i, "").trim()
                            if (ip.isNotEmpty()) add(ip)
                        }
                    }
                }
                val etObj = root.optJSONObject("easytier")
                val easytier = etObj?.let { parseEasyTierJson(it) }
                val customAddr = root.optString("custom_address", "").trim()
                val port = root.optInt("remote_port", 0)
                if (customAddr.isEmpty() && port !in 1..65535) return null
                RemoteProfile(
                    instanceId = root.optString("instance_id", "").trim(),
                    hostName = root.optString("host_name", "").trim(),
                    lanIps = lanIps,
                    remotePort = if (port in 1..65535) port else 18791,
                    deviceToken = root.optString("device_token", "").trim(),
                    deviceId = root.optString("device_id", "").trim(),
                    deviceName = root.optString("device_name", "").trim(),
                    easytier = easytier,
                    customAddress = customAddr,
                )
            } catch (_: Exception) {
                null
            }
        }
    }
}

sealed class CustomTarget {
    data class TcpGateway(val host: String, val port: Int) : CustomTarget()
    data class DirectHttps(val baseUrl: String) : CustomTarget()
}

private fun parseEasyTierJson(obj: JSONObject): EasyTierConfig {
    val peersArray = obj.optJSONArray("peers")
    val peers = buildList {
        if (peersArray != null) {
            for (i in 0 until peersArray.length()) {
                val uri = peersArray.optString(i, "").trim()
                if (uri.isNotEmpty()) add(uri)
            }
        }
    }
    val rawVip = obj.optString("virtual_ip", "").trim()
    val cleanVip = rawVip.substringBefore('/').trim()
    return EasyTierConfig(
        enabled = obj.optBoolean("enabled", false),
        networkName = obj.optString("network_name", "").trim(),
        networkSecret = obj.optString("network_secret", "").trim(),
        virtualIp = cleanVip,
        peers = peers,
    )
}

fun parseQrPayload(rawJson: String): QrPairingPayload {
    val text = rawJson.trim()
    if (text.isEmpty()) {
        throw IllegalArgumentException("二维码内容为空")
    }
    val obj = try {
        JSONObject(text)
    } catch (exc: Exception) {
        throw IllegalArgumentException("无法识别为有效的酒馆配对二维码", exc)
    }
    val version = obj.optInt("v", -1)
    if (version != 1) {
        throw IllegalArgumentException("不支持的配对二维码版本: $version")
    }
    val remotePort = obj.optInt("remote_port", -1)
    if (remotePort !in 1..65535) {
        throw IllegalArgumentException("二维码中的远程端口无效")
    }
    val pairCode = obj.optString("pair_code", "").trim()
    if (pairCode.isEmpty()) {
        throw IllegalArgumentException("二维码缺少配对码")
    }
    val lanArray = obj.optJSONArray("lan_ips")
    val lanIps = buildList {
        if (lanArray != null) {
            for (i in 0 until lanArray.length()) {
                val ip = lanArray.optString(i, "").trim()
                if (ip.isNotEmpty()) add(ip)
            }
        }
    }
    val etObj = obj.optJSONObject("easytier")
    val easytier = etObj?.let { parseEasyTierJson(it) }
    val hasEasyTierPath = easytier != null && easytier.enabled &&
        easytier.networkName.isNotEmpty() && easytier.networkSecret.isNotEmpty()
    if (lanIps.isEmpty() && !hasEasyTierPath) {
        throw IllegalArgumentException("二维码缺少可用的局域网或专线连接信息")
    }
    return QrPairingPayload(
        version = version,
        instanceId = obj.optString("instance_id", "").trim(),
        hostName = obj.optString("host_name", "").trim(),
        lanIps = lanIps,
        remotePort = remotePort,
        pairCode = pairCode,
        pairSecret = obj.optString("pair_secret", "").trim(),
        easytier = easytier,
    )
}

fun classifyCustomAddress(url: String): CustomTarget {
    val trimmed = url.trim()
    if (trimmed.isEmpty()) {
        throw IllegalArgumentException("请输入连接地址")
    }
    if (trimmed.any { it.isWhitespace() }) {
        throw IllegalArgumentException("地址不能包含空格")
    }
    val schemeIndex = trimmed.indexOf("://")
    if (schemeIndex >= 0) {
        val scheme = trimmed.substring(0, schemeIndex).lowercase()
        if (scheme != "http" && scheme != "https") {
            throw IllegalArgumentException("仅支持 http:// 或 https:// 协议地址")
        }
        val uri = try {
            URI(trimmed)
        } catch (exc: Exception) {
            throw IllegalArgumentException("地址格式不正确", exc)
        }
        if (uri.userInfo != null) {
            throw IllegalArgumentException("地址中不得包含用户名或认证口令")
        }
        val rawHost = uri.host?.trim().orEmpty()
        if (rawHost.isEmpty()) {
            throw IllegalArgumentException("地址缺少有效的主机名或 IP")
        }
        if (uri.port != -1 && uri.port !in 1..65535) {
            throw IllegalArgumentException("端口号必须在 1–65535 之间")
        }
        return if (scheme == "http") {
            val resolvedPort = if (uri.port == -1) 80 else uri.port
            CustomTarget.TcpGateway(rawHost.removeSurrounding("[", "]"), resolvedPort)
        } else {
            val portSuffix = if (uri.port in 1..65535) ":${uri.port}" else ""
            val cleanPath = uri.rawPath?.trimEnd('/').orEmpty()
            CustomTarget.DirectHttps("https://$rawHost$portSuffix$cleanPath")
        }
    }

    // Bare host:port without scheme (reject pseudo-schemes such as javascript: or ftp:).
    if (trimmed.startsWith("javascript:", ignoreCase = true) ||
        trimmed.startsWith("file:", ignoreCase = true) ||
        trimmed.startsWith("data:", ignoreCase = true)
    ) {
        throw IllegalArgumentException("不支持的地址协议")
    }
    val uri = try {
        URI("http://$trimmed")
    } catch (exc: Exception) {
        throw IllegalArgumentException("地址格式不正确，请填写 host:port 或 https://域名", exc)
    }
    if (uri.userInfo != null) {
        throw IllegalArgumentException("地址中不得包含用户名或认证口令")
    }
    val rawHost = uri.host?.trim().orEmpty()
    if (rawHost.isEmpty() || uri.port !in 1..65535) {
        throw IllegalArgumentException("未带协议前缀时请使用 host:port 格式（例如 127.0.0.1:18791）")
    }
    if (!uri.rawPath.isNullOrEmpty() && uri.rawPath != "/" || uri.rawQuery != null) {
        throw IllegalArgumentException("裸 host:port 地址不支持附带路径或查询参数")
    }
    return CustomTarget.TcpGateway(rawHost.removeSurrounding("[", "]"), uri.port)
}

class PairingConfigStore(context: Context) {
    private val appContext = context.applicationContext
    private val prefs = appContext.getSharedPreferences(PREFS_NAME, Context.MODE_PRIVATE)

    fun loadProfile(): RemoteProfile? {
        val raw = prefs.getString(KEY_PROFILE, null) ?: return null
        val parsed = RemoteProfile.fromJsonString(raw) ?: return null
        val decryptedToken = decryptSecret(prefs.getString(KEY_DEVICE_TOKEN, null).orEmpty())
        val decryptedEt = decryptSecret(prefs.getString(KEY_ET_SECRET, null).orEmpty())
        val updatedEt = parsed.easytier?.let { et ->
            if (decryptedEt.isNotEmpty()) et.copy(networkSecret = decryptedEt) else et
        }
        return parsed.copy(
            deviceToken = if (decryptedToken.isNotEmpty()) decryptedToken else parsed.deviceToken,
            easytier = updatedEt,
        )
    }

    fun saveProfile(profile: RemoteProfile) {
        // Store sensitive credentials separately under Android KeyStore AES-GCM encryption.
        val sanitizedEt = profile.easytier?.copy(networkSecret = "")
        val sanitizedProfile = profile.copy(deviceToken = "", easytier = sanitizedEt)
        val encToken = encryptSecret(profile.deviceToken)
        val encEtSecret = encryptSecret(profile.easytier?.networkSecret.orEmpty())
        prefs.edit()
            .putString(KEY_PROFILE, sanitizedProfile.toJsonString())
            .putString(KEY_DEVICE_TOKEN, encToken)
            .putString(KEY_ET_SECRET, encEtSecret)
            .apply()
    }

    fun clearProfile() {
        prefs.edit()
            .remove(KEY_PROFILE)
            .remove(KEY_DEVICE_TOKEN)
            .remove(KEY_ET_SECRET)
            .apply()
    }

    fun resolveDeviceName(): String {
        val saved = prefs.getString(KEY_DEVICE_NAME, null)?.trim().orEmpty()
        if (saved.isNotEmpty()) return saved
        val model = Build.MODEL?.trim().orEmpty()
        val manufacturer = Build.MANUFACTURER?.trim().orEmpty()
        val combined = when {
            model.isEmpty() -> "Android 手机"
            manufacturer.isNotEmpty() && !model.startsWith(manufacturer, ignoreCase = true) -> "$manufacturer $model"
            else -> model
        }.take(64)
        return combined.ifBlank { "Android 手机" }
    }

    fun saveDeviceName(name: String) {
        val clean = name.trim().take(64)
        if (clean.isNotEmpty()) {
            prefs.edit().putString(KEY_DEVICE_NAME, clean).apply()
        }
    }

    private fun getOrCreateAesKey(): SecretKey? {
        return try {
            val ks = KeyStore.getInstance(ANDROID_KEYSTORE).apply { load(null) }
            val existing = ks.getKey(KEY_ALIAS, null) as? SecretKey
            if (existing != null) return existing
            val generator = KeyGenerator.getInstance(KeyProperties.KEY_ALGORITHM_AES, ANDROID_KEYSTORE)
            val spec = KeyGenParameterSpec.Builder(
                KEY_ALIAS,
                KeyProperties.PURPOSE_ENCRYPT or KeyProperties.PURPOSE_DECRYPT,
            )
                .setBlockModes(KeyProperties.BLOCK_MODE_GCM)
                .setEncryptionPaddings(KeyProperties.ENCRYPTION_PADDING_NONE)
                .setKeySize(256)
                .build()
            generator.init(spec)
            generator.generateKey()
        } catch (_: Exception) {
            null
        }
    }

    private fun encryptSecret(plain: String): String {
        if (plain.isEmpty()) return ""
        val key = getOrCreateAesKey() ?: return plain
        return try {
            val cipher = Cipher.getInstance(AES_GCM_TRANSFORMATION)
            cipher.init(Cipher.ENCRYPT_MODE, key)
            val iv = Base64.encodeToString(cipher.iv, Base64.NO_WRAP)
            val body = Base64.encodeToString(cipher.doFinal(plain.toByteArray(Charsets.UTF_8)), Base64.NO_WRAP)
            "$ENC_PREFIX$iv:$body"
        } catch (_: Exception) {
            plain
        }
    }

    private fun decryptSecret(stored: String): String {
        if (stored.isEmpty()) return ""
        if (!stored.startsWith(ENC_PREFIX)) return stored
        val key = getOrCreateAesKey() ?: return ""
        return try {
            val payload = stored.removePrefix(ENC_PREFIX)
            val sep = payload.indexOf(':')
            if (sep <= 0) return ""
            val iv = Base64.decode(payload.substring(0, sep), Base64.NO_WRAP)
            val cipherBytes = Base64.decode(payload.substring(sep + 1), Base64.NO_WRAP)
            val cipher = Cipher.getInstance(AES_GCM_TRANSFORMATION)
            cipher.init(Cipher.DECRYPT_MODE, key, GCMParameterSpec(128, iv))
            String(cipher.doFinal(cipherBytes), Charsets.UTF_8)
        } catch (_: Exception) {
            ""
        }
    }

    companion object {
        private const val PREFS_NAME = "tavern_remote_prefs"
        private const val KEY_PROFILE = "remote_profile_json"
        private const val KEY_DEVICE_TOKEN = "remote_device_token"
        private const val KEY_ET_SECRET = "remote_et_secret"
        private const val KEY_DEVICE_NAME = "remote_device_name"
        private const val ANDROID_KEYSTORE = "AndroidKeyStore"
        private const val KEY_ALIAS = "tavern_remote_storage_key"
        private const val AES_GCM_TRANSFORMATION = "AES/GCM/NoPadding"
        private const val ENC_PREFIX = "enc:v1:"
    }
}
