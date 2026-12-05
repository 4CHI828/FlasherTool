package com.chi828.flasher

import org.json.JSONArray
import java.io.File
import java.io.FileOutputStream
import java.net.HttpURLConnection
import java.net.URL
import java.security.MessageDigest

/** GitHub 上的手機版新版（標籤 android-v版本號） */
data class AppRelease(val version: String, val notes: String, val apkUrl: String, val apkName: String,
                      val size: Long, val sha256: String?)

/** 檢查 GitHub Releases 有沒有比目前新的手機版，並下載 APK（驗證 SHA-256） */
object Updater {
    private const val API = "https://api.github.com/repos/4CHI828/FlasherTool/releases?per_page=30"

    fun latest(): AppRelease? {
        val conn = URL(API).openConnection() as HttpURLConnection
        conn.setRequestProperty("User-Agent", "FlasherTool-Mobile")
        conn.setRequestProperty("Accept", "application/vnd.github+json")
        conn.connectTimeout = 15000
        conn.readTimeout = 20000
        val text = conn.inputStream.use { it.readBytes().toString(Charsets.UTF_8) }
        val arr = JSONArray(text)
        for (i in 0 until arr.length()) {
            val r = arr.getJSONObject(i)
            val tag = r.optString("tag_name")
            if (!tag.startsWith("android-v") || r.optBoolean("draft") || r.optBoolean("prerelease")) continue
            val assets = r.optJSONArray("assets") ?: continue
            for (j in 0 until assets.length()) {
                val a = assets.getJSONObject(j)
                val name = a.optString("name")
                if (!name.endsWith(".apk")) continue
                val digest = a.optString("digest", "").removePrefix("sha256:").lowercase().ifEmpty { null }
                return AppRelease(tag.removePrefix("android-v"), r.optString("body"), a.optString("browser_download_url"),
                    name, a.optLong("size"), digest)
            }
        }
        return null
    }

    /** a 比 b 新就回傳 true（逐段比較數字，例如 0.10.0 > 0.9.3） */
    fun isNewer(a: String, b: String): Boolean {
        val x = a.split(".").map { it.filter(Char::isDigit).toIntOrNull() ?: 0 }
        val y = b.split(".").map { it.filter(Char::isDigit).toIntOrNull() ?: 0 }
        for (i in 0 until maxOf(x.size, y.size)) {
            val p = x.getOrElse(i) { 0 }
            val q = y.getOrElse(i) { 0 }
            if (p != q) return p > q
        }
        return false
    }

    fun download(rel: AppRelease, dir: File, progress: (Long, Long) -> Unit): File {
        dir.mkdirs()
        val out = File(dir, rel.apkName)
        var url = URL(rel.apkUrl)
        var conn: HttpURLConnection
        var hops = 0
        while (true) {  // GitHub 下載會轉址到 objects.githubusercontent.com
            conn = url.openConnection() as HttpURLConnection
            conn.instanceFollowRedirects = false
            conn.setRequestProperty("User-Agent", "FlasherTool-Mobile")
            conn.connectTimeout = 15000
            conn.readTimeout = 30000
            val code = conn.responseCode
            if (code in 300..399 && hops < 5) {
                url = URL(url, conn.getHeaderField("Location"))
                hops++
                continue
            }
            if (code != 200) throw java.io.IOException("下載失敗（HTTP $code）")
            break
        }
        val total = if (conn.contentLengthLong > 0) conn.contentLengthLong else rel.size
        val md = MessageDigest.getInstance("SHA-256")
        conn.inputStream.use { input ->
            FileOutputStream(out).use { os ->
                val buf = ByteArray(256 * 1024)
                var done = 0L
                var last = 0L
                while (true) {
                    val n = input.read(buf)
                    if (n < 0) break
                    os.write(buf, 0, n)
                    md.update(buf, 0, n)
                    done += n
                    if (done - last > 512 * 1024 || done == total) { progress(done, total); last = done }
                }
            }
        }
        val sha = md.digest().joinToString("") { "%02x".format(it) }
        if (rel.sha256 != null && sha != rel.sha256) {
            out.delete()
            throw java.io.IOException("SHA-256 校驗不符，檔案可能損毀，已刪除")
        }
        return out
    }
}
