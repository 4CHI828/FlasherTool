package com.chi828.flasher

import android.content.Context
import java.io.File
import java.io.PrintWriter
import java.io.StringWriter
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 錯誤日誌：程式裡很多地方抓到錯誤會略過、不讓 App 當掉；以前這些錯誤直接消失，刷機失敗時看不出原因。
 * 現在統一寫到 App 內部的 files/logs/error.log（滿 512 KB 換一個檔，保留上一份 error.log.1），
 * 可在「🕘 刷機紀錄 → 🧾 查看錯誤日誌」查看、分享。
 * 只記錯誤類型、訊息和出錯位置，不記設定內容或其他個人資料。
 *
 * w()：完整錯誤追蹤（真的出錯、會影響結果的地方）
 * d()：只記一行（刻意忽略的小錯誤，例如關閉連線失敗）
 * 同一個位置一直出錯（例如在迴圈裡）時，60 秒內只記一次，之後補上「又發生幾次」。
 * 沒呼叫 init()（例如單元測試）時什麼都不做，記日誌本身出錯也不會讓 App 當掉。
 */
object ErrorLog {
    const val MAX_BYTES = 512 * 1024L
    const val REPEAT_MS = 60_000L
    private const val TAG = "FlasherTool"

    @Volatile private var file: File? = null
    private val seen = HashMap<String, LongArray>()  // 位置 → [上次寫入時間, 之後略過的次數]
    private val df = SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.US)

    /** App 啟動時呼叫：決定檔案位置，並接上「沒被抓到的錯誤」 */
    fun init(ctx: Context, version: String) {
        if (file != null) return
        file = File(ctx.filesDir, "logs/error.log").also { it.parentFile?.mkdirs() }
        val previous = Thread.getDefaultUncaughtExceptionHandler()
        Thread.setDefaultUncaughtExceptionHandler { t, e ->
            write("E", "執行緒 ${t.name}", "沒被抓到的錯誤，App 即將關閉 ${e.javaClass.name}: ${e.message}", e)
            previous?.uncaughtException(t, e)
        }
        val device = try {
            "Android ${android.os.Build.VERSION.RELEASE}，${android.os.Build.MANUFACTURER} ${android.os.Build.MODEL}"
        } catch (_: Throwable) { "?" }
        write("I", "App", "===== 刷機小幫手 v$version 啟動（$device）=====", null)
    }

    /** 單元測試用：只指定檔案位置，不接執行緒的錯誤處理 */
    internal fun useFileForTest(f: File?) {
        file = f
        synchronized(this) { seen.clear() }
    }

    fun w(e: Throwable, note: String = "") = record("W", e, note, withTrace = true)
    fun d(e: Throwable, note: String = "") = record("D", e, note, withTrace = false)

    fun file(): File? = file

    /** 目前的日誌內容（含上一份），最舊的在前 */
    fun read(maxChars: Int = 200_000): String {
        val f = file ?: return ""
        return synchronized(this) {
            val text = listOf(File(f.path + ".1"), f).filter { it.isFile }.joinToString("") { it.readText() }
            if (text.length > maxChars) "…（前面較舊的內容省略）\n" + text.takeLast(maxChars) else text
        }
    }

    fun clear() {
        val f = file ?: return
        synchronized(this) {
            f.delete(); File(f.path + ".1").delete(); seen.clear()
        }
    }

    private fun record(level: String, e: Throwable, note: String, withTrace: Boolean) {
        if (file == null) return
        try {
            val where = caller()
            var repeat = ""
            synchronized(this) {
                val now = System.currentTimeMillis()
                val s = seen[where]
                if (s != null && now - s[0] < REPEAT_MS) { s[1]++; return }
                if (s != null && s[1] > 0) repeat = "（前 60 秒內同一處另外又發生 ${s[1]} 次）"
                seen[where] = longArrayOf(now, 0)
            }
            val msg = (if (note.isNotEmpty()) "$note：" else "") + "${e.javaClass.name}: ${e.message}$repeat"
            write(level, where, msg, if (withTrace) e else null)
        } catch (_: Throwable) {
            // 記日誌本身出錯就算了，不能因此讓 App 當掉
        }
    }

    /** 呼叫 w()/d() 的那一行（檔名:行號 函式） */
    private fun caller(): String {
        val st = Throwable().stackTrace
        val frame = st.firstOrNull { it.className != ErrorLog::class.java.name } ?: return "?"
        val method = frame.methodName.substringBefore('$')
        return "${frame.fileName}:${frame.lineNumber} $method"
    }

    private fun write(level: String, where: String, msg: String, e: Throwable?) {
        val f = file ?: return
        try {
            val sb = StringBuilder()
            synchronized(df) { sb.append(df.format(Date())) }
            sb.append(' ').append(level).append(" [").append(where).append("] ").append(msg).append('\n')
            if (e != null) {
                val sw = StringWriter()
                e.printStackTrace(PrintWriter(sw))
                sb.append(sw.toString().lines().take(40).joinToString("\n")).append('\n')
            }
            synchronized(this) {
                if (f.length() > MAX_BYTES) {
                    val old = File(f.path + ".1")
                    old.delete()
                    f.renameTo(old)
                }
                f.appendText(sb.toString())
            }
            try {
                when (level) {
                    "E" -> android.util.Log.e(TAG, "[$where] $msg", e)
                    "W" -> android.util.Log.w(TAG, "[$where] $msg", e)
                    else -> android.util.Log.d(TAG, "[$where] $msg")
                }
            } catch (_: Throwable) {}
        } catch (_: Throwable) {}
    }
}
