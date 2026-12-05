@file:Suppress("DEPRECATION")

package com.chi828.flasher

import android.app.AlertDialog
import android.content.ClipData
import android.content.ClipboardManager
import android.content.ContentValues
import android.content.Context
import android.content.Intent
import android.graphics.BitmapFactory
import android.graphics.Color
import android.graphics.Typeface
import android.graphics.drawable.GradientDrawable
import android.os.Bundle
import android.os.Environment
import android.os.Handler
import android.os.Looper
import android.provider.MediaStore
import android.text.Editable
import android.text.InputType
import android.text.SpannableStringBuilder
import android.text.Spanned
import android.text.TextWatcher
import android.text.style.ForegroundColorSpan
import android.view.Gravity
import android.view.View
import android.view.ViewGroup
import android.widget.EditText
import android.widget.FrameLayout
import android.widget.HorizontalScrollView
import android.widget.ImageView
import android.widget.LinearLayout
import android.widget.ScrollView
import android.widget.TextView
import androidx.appcompat.app.AppCompatActivity
import androidx.core.content.FileProvider
import com.google.android.material.button.MaterialButton
import com.google.android.material.tabs.TabLayout
import io.github.muntashirakon.adb.AdbPairingRequiredException
import java.io.File
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale
import java.util.concurrent.Executors

/**
 * 刷機小幫手（手機版）第一階段：用這支手機透過 Wi-Fi 操作另一支手機。
 * 連線（IP／配對碼／區網搜尋）、裝置資訊、重新啟動到各模式、截圖、App 管理、指令列。
 */
class MainActivity : AppCompatActivity() {

    private val io = Executors.newSingleThreadExecutor()   // ADB 指令一個一個送，避免同時開太多 stream
    private val bg = Executors.newCachedThreadPool()        // 搜尋等不需要 ADB 連線的背景工作
    private val main = Handler(Looper.getMainLooper())
    private val prefs by lazy { getSharedPreferences("flasher", Context.MODE_PRIVATE) }
    private val adb by lazy { AdbManager.get(this) }

    private lateinit var statusText: TextView
    private lateinit var infoText: TextView
    private lateinit var logView: TextView
    private lateinit var logScroll: ScrollView
    private lateinit var pages: FrameLayout
    private lateinit var hostEdit: EditText
    private lateinit var historyRow: LinearLayout
    private lateinit var pairHostEdit: EditText
    private lateinit var pairCodeEdit: EditText
    private lateinit var foundBox: LinearLayout
    private lateinit var btnSearch: MaterialButton
    private lateinit var shotView: ImageView
    private lateinit var appList: LinearLayout
    private lateinit var appFilter: EditText
    private lateinit var appCount: TextView
    private lateinit var cmdEdit: EditText

    private var connectedHost: String? = null
    private var lastShot: ByteArray? = null
    private var packages: List<Pair<String, Boolean>> = emptyList()  // (套件名稱, 是否已停用)
    private var appMode = "-3"

    private val dark get() = (resources.configuration.uiMode and android.content.res.Configuration.UI_MODE_NIGHT_MASK) ==
            android.content.res.Configuration.UI_MODE_NIGHT_YES
    private val fg get() = if (dark) Color.parseColor("#E5E7EB") else Color.parseColor("#111827")
    private val muted get() = Color.parseColor("#8B95A5")
    private val cardBg get() = if (dark) Color.parseColor("#1F2937") else Color.parseColor("#F1F5F9")

    // ------------------------------------------------------------------ 版面
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(if (dark) Color.parseColor("#111827") else Color.WHITE)
            fitsSystemWindows = true
        }
        root.addView(TextView(this).apply {
            text = "⚡ 刷機小幫手 · 手機版 v${BuildConfigCompat.versionName(this@MainActivity)}"
            textSize = 20f
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(fg)
            setPadding(dp(16), dp(12), dp(16), dp(2))
        })
        statusText = TextView(this).apply {
            textSize = 15f
            setTypeface(typeface, Typeface.BOLD)
            setPadding(dp(16), dp(2), dp(16), dp(6))
        }
        root.addView(statusText)

        val tabs = TabLayout(this)
        listOf("📶 連線", "🧰 工具", "📦 App", "⌨️ 指令").forEach { tabs.addTab(tabs.newTab().setText(it)) }
        root.addView(tabs)

        pages = FrameLayout(this)
        root.addView(pages, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 6f))
        val pageViews = listOf(buildConnectPage(), buildToolsPage(), buildAppsPage(), buildCmdPage())
        pageViews.forEachIndexed { i, v -> v.visibility = if (i == 0) View.VISIBLE else View.GONE; pages.addView(v) }
        tabs.addOnTabSelectedListener(object : TabLayout.OnTabSelectedListener {
            override fun onTabSelected(tab: TabLayout.Tab) {
                pageViews.forEachIndexed { i, v -> v.visibility = if (i == tab.position) View.VISIBLE else View.GONE }
                if (tab.position == 2 && packages.isEmpty() && connectedHost != null) loadApps()
            }
            override fun onTabUnselected(tab: TabLayout.Tab) {}
            override fun onTabReselected(tab: TabLayout.Tab) {}
        })

        // 日誌
        val logHead = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL; gravity = Gravity.CENTER_VERTICAL }
        logHead.addView(TextView(this).apply {
            text = "執行日誌"; setTextColor(muted); textSize = 13f
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        logHead.addView(smallButton("複製") {
            (getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager)
                .setPrimaryClip(ClipData.newPlainText("log", logView.text))
            log("📋 已複製日誌")
        })
        logHead.addView(smallButton("清空") { logView.text = "" })
        logHead.setPadding(dp(12), dp(4), dp(8), 0)
        root.addView(logHead)
        logView = TextView(this).apply {
            typeface = Typeface.MONOSPACE
            textSize = 12f
            setTextColor(fg)
            setTextIsSelectable(true)
            setPadding(dp(12), dp(6), dp(12), dp(6))
        }
        logScroll = ScrollView(this).apply {
            addView(logView)
            background = GradientDrawable().apply { setColor(cardBg); cornerRadius = dp(8).toFloat() }
        }
        root.addView(logScroll, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 3f).apply {
            setMargins(dp(8), dp(2), dp(8), dp(8))
        })
        setContentView(root)

        updateStatus()
        log("💡 歡迎使用刷機小幫手手機版：用這支手機透過 Wi-Fi 操作另一支手機")
        log("👉 對方手機要先開「開發人員選項 → 無線偵錯」，第一次需要配對；兩支手機要在同一個 Wi-Fi")
        prefs.getString("last_host", null)?.let { hostEdit.setText(it) }
        refreshHistory()
        // 可由捷徑或 adb 直接指定要連的位址：am start -n com.chi828.flasher/.MainActivity --es connect 192.168.1.23:5555
        intent?.getStringExtra("connect")?.takeIf { it.isNotBlank() }?.let { connect(it) }
    }

    private fun buildConnectPage(): View {
        val col = column()
        col.addView(card {
            infoText = TextView(this@MainActivity).apply { setTextColor(fg); textSize = 14f; text = "尚未連線" }
            addView(infoText)
            addView(row(
                button("🔄 重新讀取", "#475569") { readInfo() },
                button("⛔ 中斷連線", "#6B7280") { disconnect() },
            ))
        })
        col.addView(section("🔗 用 IP 連線"))
        hostEdit = edit("對方手機 IP:埠號，例如 192.168.1.23:5555", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI)
        col.addView(hostEdit)
        col.addView(button("🔗 連線", "#0EA5E9") { connect(hostEdit.text.toString()) })
        historyRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        col.addView(HorizontalScrollView(this).apply { addView(historyRow); isHorizontalScrollBarEnabled = false })

        col.addView(section("🔐 配對碼配對（Android 11+，第一次連線用）"))
        col.addView(hint("在對方手機：開發人員選項 → 無線偵錯 → 使用配對碼配對裝置，輸入畫面上的 IP:埠號與 6 位數配對碼。"))
        pairHostEdit = edit("配對用的 IP:埠號（例如 192.168.1.23:37155）", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI)
        pairCodeEdit = edit("6 位數配對碼", InputType.TYPE_CLASS_NUMBER)
        col.addView(pairHostEdit)
        col.addView(pairCodeEdit)
        col.addView(button("🔐 配對", "#6366F1") { pair() })

        col.addView(section("🔍 搜尋區網內的手機"))
        btnSearch = button("🔍 自動搜尋", "#0F766E") { search() }
        col.addView(btnSearch)
        foundBox = column(padding = 0)
        col.addView(foundBox)
        return scroll(col)
    }

    private fun buildToolsPage(): View {
        val col = column()
        col.addView(section("🔁 重新啟動到…"))
        col.addView(row(
            button("系統", "#10B981") { reboot("", "系統") },
            button("Bootloader", "#6B7280") { reboot("bootloader", "Bootloader（Fastboot）") },
        ))
        col.addView(row(
            button("Recovery", "#6B7280") { reboot("recovery", "Recovery") },
            button("Fastbootd", "#6B7280") { reboot("fastboot", "Fastbootd") },
        ))
        col.addView(button("Sideload 模式", "#6B7280") { reboot("sideload", "Recovery 的 Sideload 模式") })
        col.addView(hint("重新啟動後 Wi-Fi 連線會中斷；Bootloader／Recovery 模式沒有 Wi-Fi ADB，之後要用 OTG 線（下一階段）或電腦操作。"))

        col.addView(section("📸 截圖"))
        col.addView(row(
            button("📸 擷取畫面", "#0284C7") { screenshot() },
            button("💾 存到相簿", "#475569") { saveShot() },
            button("↗ 分享", "#475569") { shareShot() },
        ))
        shotView = ImageView(this).apply { adjustViewBounds = true; visibility = View.GONE }
        col.addView(shotView, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(360)))

        col.addView(section("📡 免配對重連"))
        col.addView(button("開啟 5555 埠（adb tcpip 5555）", "#0891B2") { tcpip() })
        col.addView(hint("開啟後可直接用「IP:5555」連線，不用每次找無線偵錯的埠號；對方手機重新開機後會失效。"))
        return scroll(col)
    }

    private fun buildAppsPage(): View {
        val outer = column()
        outer.addView(row(
            button("第三方", "#0EA5E9") { appMode = "-3"; loadApps() },
            button("全部", "#475569") { appMode = ""; loadApps() },
            button("已停用", "#475569") { appMode = "-d"; loadApps() },
        ))
        appFilter = edit("搜尋套件名稱", InputType.TYPE_CLASS_TEXT)
        appFilter.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun afterTextChanged(s: Editable?) { renderApps() }
        })
        outer.addView(appFilter)
        appCount = hint("切到這頁會自動載入；點一下 App 可以停用／啟用／移除")
        outer.addView(appCount)
        appList = column(padding = 0)
        outer.addView(appList)
        return scroll(outer)
    }

    private fun buildCmdPage(): View {
        val col = column()
        col.addView(section("⌨️ 在對方手機執行 shell 指令"))
        cmdEdit = edit("例如 getprop ro.product.model", InputType.TYPE_CLASS_TEXT)
        col.addView(cmdEdit)
        col.addView(button("▶ 執行", "#0EA5E9") { runCmd(cmdEdit.text.toString()) })
        col.addView(section("常用指令"))
        val quick = listOf(
            "getprop ro.product.model" to "機型",
            "getprop ro.build.version.release" to "Android 版本",
            "getprop ro.boot.slot_suffix" to "目前槽位",
            "dumpsys battery" to "電池資訊",
            "df -h /data" to "儲存空間",
            "wm size; wm density" to "解析度與 DPI",
            "pm list packages -3" to "第三方 App",
            "settings get global adb_wifi_enabled" to "無線偵錯狀態",
        )
        quick.forEach { (c, label) -> col.addView(button("$label　$c", "#334155") { cmdEdit.setText(c); runCmd(c) }) }
        return scroll(col)
    }

    // ------------------------------------------------------------------ 連線
    private fun parseHost(text: String, defPort: Int = 5555): Pair<String, Int>? {
        var t = text.trim().removePrefix("adb connect").trim()
        if (t.isEmpty()) return null
        if (!t.contains(":")) t += ":$defPort"
        val host = t.substringBeforeLast(":")
        val port = t.substringAfterLast(":").toIntOrNull() ?: return null
        return host to port
    }

    private fun connect(text: String) {
        val hp = parseHost(text) ?: return toast("請輸入對方手機的 IP，例如 192.168.1.23:5555")
        val addr = "${hp.first}:${hp.second}"
        hostEdit.setText(addr)
        log("❯ adb connect $addr")
        io.execute {
            try {
                try { adb.disconnect() } catch (_: Exception) {}
                val ok = adb.connect(hp.first, hp.second)
                if (ok || adb.isConnected) {
                    connectedHost = addr
                    rememberHost(addr)
                    log("✅ 已連上 $addr")
                    packages = emptyList()
                    main.post { updateStatus() }
                    readInfoNow()
                } else {
                    log("❌ 無法連到 $addr")
                }
            } catch (e: AdbPairingRequiredException) {
                log("🔐 這支手機需要先配對：請用下方「配對碼配對」")
            } catch (e: Exception) {
                log("❌ 無法連到 $addr：${e.message ?: e.javaClass.simpleName}\n" +
                        "  1. 兩支手機在同一個 Wi-Fi\n  2. 對方已開啟「無線偵錯」，埠號以對方畫面為準（每次會變）\n" +
                        "  3. 第一次要先配對，或在對方手機按「允許」")
            }
            main.post { updateStatus() }
        }
    }

    private fun pair() {
        val hp = parseHost(pairHostEdit.text.toString(), -1)
        val code = pairCodeEdit.text.toString().filter { it.isDigit() }
        if (hp == null || hp.second <= 0) return toast("請輸入配對畫面上的 IP:埠號")
        if (code.length != 6) return toast("請輸入 6 位數配對碼")
        log("❯ adb pair ${hp.first}:${hp.second} ******")
        io.execute {
            try {
                adb.pair(hp.first, hp.second, code)
                log("✅ 配對成功，正在搜尋連線埠號…")
                // 配對後對方會用 mDNS 公告連線用的埠號
                val found = Discovery.search(this, 5).firstOrNull { it.host == hp.first && !it.needPair }
                if (found != null) {
                    main.post { connect(found.addr) }
                } else {
                    log("👉 請輸入對方「無線偵錯」主畫面上的「IP 位址和通訊埠」來連線（跟配對用的埠號不同）")
                    main.post { hostEdit.setText("${hp.first}:"); hostEdit.requestFocus() }
                }
            } catch (e: Exception) {
                log("❌ 配對失敗：${e.message ?: e.javaClass.simpleName}\n  配對碼約 1 分鐘就失效、埠號每次不同，請在對方手機重新產生後再試")
            }
        }
    }

    private fun search() {
        btnSearch.isEnabled = false
        btnSearch.text = "🔍 搜尋中…"
        foundBox.removeAllViews()
        bg.execute {
            val found = Discovery.search(this, 6)
            main.post {
                btnSearch.isEnabled = true
                btnSearch.text = "🔍 自動搜尋"
                if (found.isEmpty()) {
                    foundBox.addView(hint("沒找到。請確認兩支手機在同一個 Wi-Fi，對方已開啟「無線偵錯」，或先用電腦執行 adb tcpip 5555。"))
                    log("📶 區網內沒找到可連線的手機")
                }
                found.forEach { f ->
                    if (f.needPair) {
                        foundBox.addView(button("🔐 ${f.addr} · ${f.desc} · 點此配對", "#6366F1") {
                            pairHostEdit.setText(f.addr); pairCodeEdit.requestFocus()
                            toast("請輸入對方畫面上的 6 位數配對碼")
                        })
                    } else {
                        foundBox.addView(button("🔗 ${f.addr} · ${f.desc}", "#0EA5E9") { connect(f.addr) })
                    }
                }
                if (found.isNotEmpty()) log("📶 找到 ${found.size} 個位址，點一下就能連線／配對")
            }
        }
    }

    private fun disconnect() {
        io.execute {
            try { adb.disconnect() } catch (_: Exception) {}
            connectedHost = null
            log("⛔ 已中斷連線")
            main.post { updateStatus(); infoText.text = "尚未連線" }
        }
    }

    private fun rememberHost(addr: String) {
        val list = (prefs.getString("hosts", "") ?: "").split("\n").filter { it.isNotBlank() && it != addr }
        prefs.edit().putString("hosts", (listOf(addr) + list).take(8).joinToString("\n")).putString("last_host", addr).apply()
        main.post { refreshHistory() }
    }

    private fun refreshHistory() {
        historyRow.removeAllViews()
        (prefs.getString("hosts", "") ?: "").split("\n").filter { it.isNotBlank() }.forEach { h ->
            historyRow.addView(smallButton(h) { connect(h) })
        }
    }

    private fun requireConn(): Boolean {
        if (connectedHost == null || !adb.isConnected) {
            connectedHost = null
            updateStatus()
            toast("請先在「連線」頁連上對方手機")
            return false
        }
        return true
    }

    private fun updateStatus() {
        val h = connectedHost
        if (h != null) {
            statusText.text = "🟢 已連線 · 📶 $h"
            statusText.setTextColor(Color.parseColor("#10B981"))
        } else {
            statusText.text = "⚪ 尚未連線"
            statusText.setTextColor(muted)
        }
    }

    // ------------------------------------------------------------------ 裝置資訊
    private fun readInfo() {
        if (!requireConn()) return
        io.execute { readInfoNow() }
    }

    private fun readInfoNow() {
        try {
            val props = listOf("ro.product.model", "ro.product.device", "ro.build.version.release", "ro.build.id",
                "ro.boot.slot_suffix", "ro.boot.verifiedbootstate", "ro.boot.flash.locked")
            val out = adb.shell(props.joinToString("; ") { "getprop $it" } + "; dumpsys battery | grep level").lines()
            fun v(i: Int) = out.getOrNull(i)?.trim().orEmpty().ifEmpty { "—" }
            val boot = when {
                v(6) == "0" || v(5) == "orange" -> "🔓 已解鎖"
                v(6) == "1" || v(5) == "green" -> "🔒 已鎖定"
                else -> "—"
            }
            val battery = Regex("level:\\s*(\\d+)").find(out.joinToString("\n"))?.groupValues?.get(1)?.let { "$it%" } ?: "—"
            val slot = v(4).removePrefix("_").uppercase().ifEmpty { "—" }
            val text = "型號：${v(0)}（${v(1)}）\nAndroid：${v(2)}　版本：${v(3)}\n槽位：$slot　Bootloader：$boot　🔋 $battery"
            main.post { infoText.text = text }
            log("📱 ${v(0)} · Android ${v(2)} · 槽位 $slot · $boot · 電量 $battery")
        } catch (e: Exception) {
            log("❌ 讀取裝置資訊失敗：${e.message}")
        }
    }

    // ------------------------------------------------------------------ 工具
    private fun reboot(target: String, label: String) {
        if (!requireConn()) return
        AlertDialog.Builder(this)
            .setTitle("重新啟動")
            .setMessage("確定要讓對方手機重新啟動到「$label」嗎？\n\n目標：$connectedHost")
            .setPositiveButton("確定") { _, _ ->
                log("❯ adb reboot $target")
                io.execute {
                    adb.fire("reboot:$target")
                    try { adb.disconnect() } catch (_: Exception) {}
                    connectedHost = null
                    log("🔁 已送出重新啟動指令，Wi-Fi 連線已中斷")
                    main.post { updateStatus() }
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    private fun tcpip() {
        if (!requireConn()) return
        val host = connectedHost!!.substringBeforeLast(":")
        log("❯ adb tcpip 5555")
        io.execute {
            log(adb.fire("tcpip:5555").trim().ifEmpty { "已送出" })
            try { adb.disconnect() } catch (_: Exception) {}
            connectedHost = null
            Thread.sleep(2500)
            main.post { connect("$host:5555") }
        }
    }

    private fun screenshot() {
        if (!requireConn()) return
        log("📸 擷取對方手機畫面…")
        io.execute {
            try {
                val png = adb.exec("screencap -p")
                val bmp = BitmapFactory.decodeByteArray(png, 0, png.size)
                if (bmp == null) {
                    log("❌ 截圖失敗（對方手機可能在鎖定畫面或不是系統模式）")
                    return@execute
                }
                lastShot = png
                main.post { shotView.setImageBitmap(bmp); shotView.visibility = View.VISIBLE }
                log("✅ 截圖完成（${bmp.width}×${bmp.height}），可存到相簿或分享")
            } catch (e: Exception) {
                log("❌ 截圖失敗：${e.message}")
            }
        }
    }

    private fun saveShot() {
        val png = lastShot ?: return toast("請先擷取畫面")
        val name = "flasher_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date()) + ".png"
        try {
            val values = ContentValues().apply {
                put(MediaStore.Images.Media.DISPLAY_NAME, name)
                put(MediaStore.Images.Media.MIME_TYPE, "image/png")
                put(MediaStore.Images.Media.RELATIVE_PATH, Environment.DIRECTORY_PICTURES + "/FlasherTool")
            }
            val uri = contentResolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values)
                ?: throw IllegalStateException("無法建立檔案")
            contentResolver.openOutputStream(uri)?.use { it.write(png) }
            log("💾 已存到相簿：圖片/FlasherTool/$name")
        } catch (e: Exception) {
            log("❌ 儲存失敗：${e.message}")
        }
    }

    private fun shareShot() {
        val png = lastShot ?: return toast("請先擷取畫面")
        val dir = File(cacheDir, "shots").apply { mkdirs() }
        val f = File(dir, "screenshot.png").apply { writeBytes(png) }
        val uri = FileProvider.getUriForFile(this, "$packageName.files", f)
        startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).apply {
            type = "image/png"
            putExtra(Intent.EXTRA_STREAM, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }, "分享截圖"))
    }

    // ------------------------------------------------------------------ App 管理
    private fun loadApps() {
        if (!requireConn()) return
        appCount.text = "讀取中…"
        io.execute {
            try {
                val list = adb.shell("pm list packages $appMode").lines()
                    .mapNotNull { it.trim().removePrefix("package:").takeIf { p -> p.isNotEmpty() && !p.contains(" ") } }
                val disabled = adb.shell("pm list packages -d").lines().map { it.trim().removePrefix("package:") }.toSet()
                packages = list.sorted().map { it to (it in disabled) }
                main.post { renderApps() }
            } catch (e: Exception) {
                log("❌ 讀取 App 清單失敗：${e.message}")
            }
        }
    }

    private fun renderApps() {
        val q = appFilter.text.toString().trim().lowercase()
        val shown = packages.filter { q.isEmpty() || it.first.lowercase().contains(q) }
        appCount.text = "共 ${packages.size} 個，顯示 ${shown.size} 個（點一下可停用／啟用／移除）"
        appList.removeAllViews()
        shown.take(400).forEach { (pkg, off) ->
            appList.addView(TextView(this).apply {
                text = (if (off) "⛔ " else "📦 ") + pkg
                textSize = 14f
                setTextColor(if (off) muted else fg)
                setPadding(dp(8), dp(10), dp(8), dp(10))
                setOnClickListener { appActions(pkg, off) }
            })
        }
        if (shown.size > 400) appList.addView(hint("只顯示前 400 個，請用搜尋縮小範圍"))
    }

    private fun appActions(pkg: String, off: Boolean) {
        val items = arrayOf(if (off) "✅ 啟用" else "⛔ 停用（可隨時再啟用）", "🗑 移除（僅目前使用者，可用指令恢復）", "📋 複製套件名稱")
        AlertDialog.Builder(this).setTitle(pkg).setItems(items) { _, which ->
            when (which) {
                0 -> runAppCmd(if (off) "pm enable $pkg" else "pm disable-user --user 0 $pkg")
                1 -> AlertDialog.Builder(this).setTitle("移除 App")
                    .setMessage("確定要移除 $pkg 嗎？\n\n系統 App 移除後可用指令恢復：\ncmd package install-existing $pkg")
                    .setPositiveButton("移除") { _, _ -> runAppCmd("pm uninstall --user 0 $pkg") }
                    .setNegativeButton("取消", null).show()
                2 -> {
                    (getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(ClipData.newPlainText("pkg", pkg))
                    toast("已複製")
                }
            }
        }.show()
    }

    private fun runAppCmd(cmd: String) {
        if (!requireConn()) return
        log("❯ $cmd")
        io.execute {
            try {
                log(adb.shell(cmd).trim().ifEmpty { "完成" })
            } catch (e: Exception) {
                log("❌ ${e.message}")
            }
            main.post { loadApps() }
        }
    }

    // ------------------------------------------------------------------ 指令
    private fun runCmd(cmd: String) {
        val c = cmd.trim().removePrefix("adb shell").trim()
        if (c.isEmpty()) return
        if (!requireConn()) return
        log("❯ $c")
        io.execute {
            try {
                log(adb.shell(c).trimEnd().ifEmpty { "（沒有輸出）" })
            } catch (e: Exception) {
                log("❌ ${e.message}")
            }
        }
    }

    // ------------------------------------------------------------------ 小工具
    private fun log(msg: String) {
        val time = SimpleDateFormat("HH:mm:ss", Locale.US).format(Date())
        main.post {
            val color = when {
                msg.startsWith("❌") -> Color.parseColor("#E5484D")
                msg.startsWith("✅") || msg.startsWith("🟢") -> Color.parseColor("#2E9E5B")
                msg.startsWith("❯") -> Color.parseColor("#2AA9C9")
                msg.startsWith("💡") || msg.startsWith("👉") || msg.startsWith("🔐") -> Color.parseColor("#5B8DEF")
                else -> fg
            }
            val sb = SpannableStringBuilder()
            if (logView.text.isNotEmpty()) sb.append("\n")
            val start = sb.length
            sb.append("[$time] ")
            sb.setSpan(ForegroundColorSpan(muted), start, sb.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            val s2 = sb.length
            sb.append(msg)
            sb.setSpan(ForegroundColorSpan(color), s2, sb.length, Spanned.SPAN_EXCLUSIVE_EXCLUSIVE)
            logView.append(sb)
            logScroll.post { logScroll.fullScroll(View.FOCUS_DOWN) }
        }
    }

    private fun toast(msg: String) {
        android.widget.Toast.makeText(this, msg, android.widget.Toast.LENGTH_SHORT).show()
    }

    private fun dp(v: Int) = (v * resources.displayMetrics.density).toInt()

    private fun column(padding: Int = 12) = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(padding), dp(padding / 2), dp(padding), dp(padding))
    }

    private fun scroll(v: View) = ScrollView(this).apply { addView(v) }

    private fun row(vararg views: View) = LinearLayout(this).apply {
        orientation = LinearLayout.HORIZONTAL
        views.forEach { addView(it, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply { setMargins(dp(2), 0, dp(2), 0) }) }
    }

    private fun card(build: LinearLayout.() -> Unit) = LinearLayout(this).apply {
        orientation = LinearLayout.VERTICAL
        setPadding(dp(12), dp(10), dp(12), dp(6))
        background = GradientDrawable().apply { setColor(cardBg); cornerRadius = dp(10).toFloat() }
        build()
    }

    private fun section(text: String) = TextView(this).apply {
        this.text = text
        textSize = 15f
        setTypeface(typeface, Typeface.BOLD)
        setTextColor(fg)
        setPadding(0, dp(14), 0, dp(4))
    }

    private fun hint(text: String) = TextView(this).apply {
        this.text = text
        textSize = 12.5f
        setTextColor(muted)
        setPadding(dp(2), dp(2), dp(2), dp(4))
    }

    private fun edit(hintText: String, type: Int) = EditText(this).apply {
        hint = hintText
        inputType = type
        setSingleLine(true)
        textSize = 15f
        setTextColor(fg)
        setHintTextColor(muted)
    }

    private fun button(text: String, color: String, onClick: () -> Unit) = MaterialButton(this).apply {
        this.text = text
        isAllCaps = false
        textSize = 14f
        setTextColor(Color.WHITE)
        backgroundTintList = android.content.res.ColorStateList.valueOf(Color.parseColor(color))
        cornerRadius = dp(8)
        setOnClickListener { onClick() }
    }

    private fun smallButton(text: String, onClick: () -> Unit) = MaterialButton(this, null,
        com.google.android.material.R.attr.materialButtonOutlinedStyle).apply {
        this.text = text
        isAllCaps = false
        textSize = 12f
        minHeight = 0
        minimumHeight = 0
        setPadding(dp(10), dp(2), dp(10), dp(2))
        setOnClickListener { onClick() }
    }

    override fun onDestroy() {
        super.onDestroy()
        io.execute { try { adb.disconnect() } catch (_: Exception) {} }
        io.shutdown()
        bg.shutdownNow()
    }
}

/** 不靠產生的 BuildConfig（AGP 8 預設關閉），從 PackageManager 讀版本號 */
object BuildConfigCompat {
    fun versionName(ctx: Context): String = try {
        ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName ?: ""
    } catch (_: Exception) {
        ""
    }
}
