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
import android.os.Build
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
    private var usbBulk: UsbBulk? = null          // OTG 線連著時的 USB 傳輸
    private var fastboot: Fastboot? = null        // 對方在 Bootloader（Fastboot）模式時
    private lateinit var fbInfo: TextView
    private lateinit var progPanel: LinearLayout
    private lateinit var progTitle: TextView
    private lateinit var progBar: android.widget.ProgressBar
    private lateinit var progDetail: TextView
    private var pickAction: ((android.net.Uri) -> Unit)? = null
    private val picker = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.OpenDocument()) { uri ->
        val act = pickAction
        pickAction = null
        if (uri != null && act != null) act(uri)
    }
    private var lastShot: ByteArray? = null
    private var apps: List<AppInfo> = emptyList()
    private var appMode = "user"                       // user／all／disabled
    private var appCat = ""                            // 空字串＝全部分類，"\u0000"＝未分類
    private var appSort = "name"
    private var appCats: MutableMap<String, String> = mutableMapOf()   // 手動分類（存在對方手機，跟電腦版共用）
    private var appsDetailed = false
    private lateinit var appCatRow: LinearLayout
    private lateinit var appSortBtn: MaterialButton
    private var appModeBtns: List<Pair<String, MaterialButton>> = emptyList()

    private val dark get() = when (prefs.getString("theme", "system")) {
        "light" -> false
        "dark" -> true
        else -> (resources.configuration.uiMode and android.content.res.Configuration.UI_MODE_NIGHT_MASK) ==
                android.content.res.Configuration.UI_MODE_NIGHT_YES
    }
    private fun fgFor(d: Boolean) = if (d) Color.parseColor("#E5E7EB") else Color.parseColor("#111827")
    private val fg get() = fgFor(dark)
    private val muted get() = Color.parseColor("#8B95A5")
    private val cardBg get() = if (dark) Color.parseColor("#1F2937") else Color.parseColor("#F1F5F9")

    // ------------------------------------------------------------------ 字體大小
    private val fontSteps = listOf(0.85f to "小", 1.0f to "中", 1.2f to "大", 1.4f to "特大")
    private var fontScale = 1.0f
    private lateinit var fontBtn: MaterialButton
    private lateinit var rootView: View

    private fun fontLabel() = "Aa" + (fontSteps.firstOrNull { it.first == fontScale }?.second ?: "中")

    private fun cycleFont() {
        val i = fontSteps.indexOfFirst { it.first == fontScale }
        fontScale = fontSteps[(i + 1) % fontSteps.size].first
        prefs.edit().putFloat("font_scale", fontScale).apply()
        fontBtn.text = fontLabel()
        applyFont(rootView)
        toast("字體：" + fontLabel().removePrefix("Aa"))
    }

    /** 依目前倍率調整所有文字（記住每個元件原本的大小，重複套用不會越變越大） */
    private fun applyFont(v: View) {
        if (v is TextView && v.getTag(R.id.tag_applied_scale) != fontScale) {
            val base = (v.getTag(R.id.tag_base_sp) as? Float)
                ?: (v.textSize / resources.displayMetrics.scaledDensity).also { v.setTag(R.id.tag_base_sp, it) }
            v.setTag(R.id.tag_applied_scale, fontScale)
            v.setTextSize(android.util.TypedValue.COMPLEX_UNIT_SP, base * fontScale)
        }
        if (v is ViewGroup) for (i in 0 until v.childCount) applyFont(v.getChildAt(i))
    }

    // ------------------------------------------------------------------ 主題（跟隨系統／淺色／深色）
    private var currentTab = 0
    private var tabsView: TabLayout? = null
    private var easySteps: TextView? = null
    private var easyHint: TextView? = null
    private var easyBtn: MaterialButton? = null
    private var easyModeBtns: List<MaterialButton> = emptyList()
    private val easyRom: Boolean get() = prefs.getString("easy_mode", "root") == "rom"
    private lateinit var themeBtn: MaterialButton

    /** 標題列的小按鈕：不要預設的最小寬度，讓標題有空間 */
    private fun compact(b: MaterialButton) {
        b.minWidth = 0; b.minimumWidth = 0
        b.setPadding(dp(10), b.paddingTop, dp(10), b.paddingBottom)
    }

    private fun themeLabel() = when (prefs.getString("theme", "system")) { "light" -> "☀️"; "dark" -> "🌙"; else -> "🌓" }

    private fun applyThemeMode() {
        delegate.localNightMode = when (prefs.getString("theme", "system")) {
            "light" -> androidx.appcompat.app.AppCompatDelegate.MODE_NIGHT_NO
            "dark" -> androidx.appcompat.app.AppCompatDelegate.MODE_NIGHT_YES
            else -> androidx.appcompat.app.AppCompatDelegate.MODE_NIGHT_FOLLOW_SYSTEM
        }
    }

    private fun cycleTheme() {
        val next = when (prefs.getString("theme", "system")) { "system" -> "light"; "light" -> "dark"; else -> "system" }
        prefs.edit().putString("theme", next).apply()
        toast("主題：" + when (next) { "light" -> "淺色"; "dark" -> "深色"; else -> "跟隨系統" })
        themeBtn.text = themeLabel()
        applyThemeMode()
        main.postDelayed({ if (dark != lastDark) rebuildUi() }, 150)
    }

    override fun onConfigurationChanged(newConfig: android.content.res.Configuration) {
        val oldDark = lastDark
        super.onConfigurationChanged(newConfig)
        if (::logView.isInitialized && dark != oldDark) rebuildUi()
    }

    private var lastDark = false

    /** 換主題時重建畫面，保留連線、日誌、目前分頁 */
    private fun rebuildUi() {
        if (!::logView.isInitialized) return
        val oldFg = fgFor(lastDark)
        // 一般文字的顏色跟著主題換：拿掉舊主題的前景色
        val log = android.text.SpannableStringBuilder(logView.text).also { sb ->
            sb.getSpans(0, sb.length, android.text.style.ForegroundColorSpan::class.java)
                .filter { it.foregroundColor == oldFg }.forEach { sb.removeSpan(it) }
        }
        val info = infoText.text
        val fb = fbInfo.text
        val host = hostEdit.text.toString()
        val tab = currentTab
        buildUi()
        logView.text = log
        infoText.text = info
        fbInfo.text = fb
        hostEdit.setText(host)
        tabsView?.getTabAt(tab)?.select()
        updateStatus()
        refreshHistory()
        if (apps.isNotEmpty()) { renderCatChips(); renderApps() }
        logScroll.post { logScroll.fullScroll(View.FOCUS_DOWN) }
    }

    private fun buildUi() {
        lastDark = dark
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setBackgroundColor(if (dark) Color.parseColor("#111827") else Color.WHITE)
            fitsSystemWindows = true
        }
        val head = LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(dp(16), dp(12), dp(10), dp(2))
        }
        head.addView(TextView(this).apply {
            text = "⚡ 刷機小幫手 v${BuildConfigCompat.versionName(this@MainActivity)}"
            textSize = 20f
            setTypeface(typeface, Typeface.BOLD)
            setTextColor(fg)
        }, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f))
        fontBtn = button(fontLabel(), "#334155") { cycleFont() }.also { compact(it) }
        head.addView(fontBtn, LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginEnd = dp(6) })
        themeBtn = button(themeLabel(), "#334155") { cycleTheme() }.also { compact(it) }
        head.addView(themeBtn,
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginEnd = dp(6) })
        head.addView(button("🔄 更新", "#475569") { checkUpdate(silent = false) }.also { compact(it) },
            LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT))
        root.addView(head)
        statusText = TextView(this).apply {
            textSize = 15f
            setTypeface(typeface, Typeface.BOLD)
            setPadding(dp(16), dp(2), dp(16), dp(6))
        }
        root.addView(statusText)

        val tabs = TabLayout(this)
        listOf("📶 連線", "⚡ 刷機", "🧰 工具", "📦 App", "⌨️ 指令").forEach { tabs.addTab(tabs.newTab().setText(it)) }
        root.addView(tabs)
        tabsView = tabs

        pages = FrameLayout(this)
        root.addView(pages, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 6f))
        val pageViews = listOf(buildConnectPage(), buildFlashPage(), buildToolsPage(), buildAppsPage(), buildCmdPage())
        pageViews.forEachIndexed { i, v -> v.visibility = if (i == 0) View.VISIBLE else View.GONE; pages.addView(v) }
        tabs.addOnTabSelectedListener(object : TabLayout.OnTabSelectedListener {
            override fun onTabSelected(tab: TabLayout.Tab) {
                currentTab = tab.position
                pageViews.forEachIndexed { i, v -> v.visibility = if (i == tab.position) View.VISIBLE else View.GONE }
                if (tab.position == 3 && apps.isEmpty() && connectedHost != null && fastboot == null) loadApps()
            }
            override fun onTabUnselected(tab: TabLayout.Tab) {}
            override fun onTabReselected(tab: TabLayout.Tab) {}
        })

        // 進度（所有分頁共用）
        progPanel = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            setPadding(dp(12), dp(8), dp(12), dp(8))
            background = GradientDrawable().apply { setColor(cardBg); cornerRadius = dp(8).toFloat() }
            visibility = View.GONE
        }
        progTitle = TextView(this).apply { textSize = 14f; setTypeface(typeface, Typeface.BOLD); setTextColor(fg) }
        progBar = android.widget.ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal).apply { max = 1000 }
        progDetail = TextView(this).apply { textSize = 12.5f; setTextColor(muted); typeface = Typeface.MONOSPACE }
        progPanel.addView(progTitle); progPanel.addView(progBar); progPanel.addView(progDetail)
        root.addView(progPanel, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply {
            setMargins(dp(8), dp(4), dp(8), 0)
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
        logHead.addView(smallButton("匯出") { exportLog() })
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
        rootView = root
        // 之後才建立的元件（App 清單、分類標籤…）在下一次排版時套用字體大小
        root.viewTreeObserver.addOnGlobalLayoutListener { applyFont(root) }
    }

    // ------------------------------------------------------------------ 版面
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        fontScale = prefs.getFloat("font_scale", 1.0f).takeIf { f -> fontSteps.any { it.first == f } } ?: 1.0f
        applyThemeMode()
        buildUi()

        updateStatus()
        log("💡 歡迎使用刷機小幫手手機版：用這支手機操作另一支手機")
        log("👉 用 OTG 轉接頭／雙頭 Type-C 線把兩支手機接起來，按「🔌 ① 用 USB 線連接」；對方要先開「USB 偵錯」")
        log("💡 沒有線也可以用 Wi-Fi：到「連線」頁的「進階連線」（Bootloader／Recovery 模式只能用 USB）")
        prefs.getString("last_host", null)?.let { hostEdit.setText(it) }
        refreshHistory()
        // 可由捷徑或 adb 直接指定要連的位址：am start -n com.chi828.flasher/.MainActivity --es connect 192.168.1.23:5555
        handleUsbIntent(intent)
        handleShortcut(intent)
        // 開啟時在背景檢查一次新版（一天最多一次），有新版才跳出提示
        val lastCheck = prefs.getLong("update_checked", 0)
        if (intent?.getBooleanExtra("check_update", false) == true) main.postDelayed({ checkUpdate(silent = false) }, 1500)
        else if (System.currentTimeMillis() - lastCheck > 6 * 3600 * 1000L) main.postDelayed({ checkUpdate(silent = true) }, 2500)
    }

    // ------------------------------------------------------------------ 檢查更新
    private fun checkUpdate(silent: Boolean) {
        if (!silent) log("🔄 檢查新版…")
        bg.execute {
            try {
                val rel = Updater.latest()
                prefs.edit().putLong("update_checked", System.currentTimeMillis()).apply()
                val cur = BuildConfigCompat.versionName(this)
                if (rel == null) {
                    if (!silent) log("❌ GitHub 上找不到手機版的版本")
                    return@execute
                }
                if (!Updater.isNewer(rel.version, cur)) {
                    if (!silent) log("✅ 已經是最新版（v$cur）")
                    return@execute
                }
                main.post {
                    if (isFinishing) return@post
                    val notes = rel.notes.lines()
                        .filter { it.isNotBlank() && !it.trimStart().startsWith("|") && !it.contains("<img") }
                        .joinToString("\n") { it.replace("**", "").replace("### ", "").replace("## ", "") }
                        .take(1200)
                    AlertDialog.Builder(this)
                        .setTitle("有新版 v${rel.version}（目前 v$cur）")
                        .setMessage(notes.ifBlank { "要下載並安裝嗎？" })
                        .setPositiveButton("下載並安裝") { _, _ -> downloadUpdate(rel) }
                        .setNegativeButton("稍後", null)
                        .show()
                }
                log("🆕 有新版 v${rel.version}")
            } catch (e: Throwable) {
                ErrorLog.w(e)
                log((if (silent) "ℹ️ 自動檢查更新失敗：" else "❌ 檢查更新失敗：") + (e.message ?: e.javaClass.simpleName))
            }
        }
    }

    private var pendingUpdate: AppRelease? = null

    private fun downloadUpdate(rel: AppRelease) {
        if (!packageManager.canRequestPackageInstalls()) {
            toast("請允許「刷機小幫手」安裝應用程式，允許後回來會自動繼續下載")
            pendingUpdate = rel
            startActivity(Intent(android.provider.Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                android.net.Uri.parse("package:$packageName")))
            return
        }
        log("📥 下載 ${rel.apkName}（${rel.size / 1048576} MB）")
        bg.execute {
            try {
                val f = Updater.download(rel, File(cacheDir, "update")) { done, total ->
                    setProgress("下載新版 ${rel.apkName}", done, total)
                }
                progFinish("✅ 新版下載完成")
                log("🔒 SHA-256 校驗通過，開啟安裝畫面…")
                main.post {
                    updateStatus()
                    val uri = FileProvider.getUriForFile(this, "$packageName.files", f)
                    startActivity(Intent(Intent.ACTION_VIEW).apply {
                        setDataAndType(uri, "application/vnd.android.package-archive")
                        addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_ACTIVITY_NEW_TASK)
                    })
                }
            } catch (e: Exception) {
                ErrorLog.w(e)
                log("❌ 下載新版失敗：${e.message}")
                progFinish("❌ 下載新版失敗", ok = false)
            }
        }
    }

    private fun handleShortcut(i: Intent?) {
        when (i?.getStringExtra("do")) {
            "usb" -> main.postDelayed({ connectUsb() }, 500)
            "search" -> main.postDelayed({ search() }, 500)
        }
        i?.getStringExtra("connect")?.takeIf { it.isNotBlank() }?.let { connect(it) }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handleShortcut(intent)
        handleUsbIntent(intent)
    }

    /** 插上 OTG 線時系統會把這個 App 叫起來（manifest 的 USB_DEVICE_ATTACHED），自動連線 */
    private fun handleUsbIntent(i: Intent?) {
        if (i?.action == android.hardware.usb.UsbManager.ACTION_USB_DEVICE_ATTACHED) {
            main.postDelayed({ connectUsb() }, 600)
        }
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
        // 新手區：三步驟＋一顆大按鈕；無線連線等進階項目收進下面的「進階連線」
        col.addView(card {
            // 先選要做什麼：Root（系統不變）或刷 ROM（整包換系統）
            val rootB = button("🔓 我要 Root", "#2563EB") { prefs.edit().putString("easy_mode", "root").apply(); updateEasy() }
            val romB = button("📦 我要刷 ROM", "#475569") { prefs.edit().putString("easy_mode", "rom").apply(); updateEasy() }
            easyModeBtns = listOf(rootB, romB)
            addView(LinearLayout(this@MainActivity).apply {
                orientation = LinearLayout.HORIZONTAL
                addView(rootB, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply { setMargins(0, 0, dp(4), 0) })
                addView(romB, LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply { setMargins(dp(4), 0, 0, 0) })
            })
            easySteps = TextView(this@MainActivity).apply { setTextColor(fg); textSize = 16f; setTypeface(typeface, Typeface.BOLD) }
            easyHint = TextView(this@MainActivity).apply { setTextColor(muted); textSize = 14f; setPadding(0, dp(4), 0, dp(6)) }
            addView(easySteps); addView(easyHint)
            easyBtn = button("🔌 ① 用 USB 線連接", "#2563EB") { easyAction() }.apply { textSize = 17f; minHeight = dp(56); minimumHeight = dp(56) }
            addView(easyBtn)
            addView(hint("用 OTG 轉接頭／雙頭 Type-C 線把兩支手機接起來：這支當主控，對方可以在系統、Recovery、Bootloader（Fastboot）任何模式。"))
            addView(hint("顏色：藍＝安全（只讀取）　紅＝會寫入對方手機　橘＝救援"))
        })
        val adv = column(padding = 0)
        adv.visibility = View.GONE
        lateinit var advBtn: MaterialButton
        advBtn = button("▶ 進階連線（無線 IP、配對、QR、搜尋）", "#475569") {
            val open = adv.visibility != View.VISIBLE
            adv.visibility = if (open) View.VISIBLE else View.GONE
            advBtn.text = if (open) "▼ 進階連線（無線 IP、配對、QR、搜尋）" else "▶ 進階連線（無線 IP、配對、QR、搜尋）"
        }
        col.addView(advBtn)
        col.addView(adv)

        adv.addView(section("🔗 用 IP 連線"))
        hostEdit = edit("對方手機 IP:埠號，例如 192.168.1.23:5555", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI)
        adv.addView(hostEdit)
        adv.addView(button("🔗 連線", "#0EA5E9") { connect(hostEdit.text.toString()) })
        historyRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        adv.addView(HorizontalScrollView(this).apply { addView(historyRow); isHorizontalScrollBarEnabled = false })

        adv.addView(section("🔐 配對碼配對（Android 11+，第一次連線用）"))
        adv.addView(hint("在對方手機：開發人員選項 → 無線偵錯 → 使用配對碼配對裝置，輸入畫面上的 IP:埠號與 6 位數配對碼。"))
        pairHostEdit = edit("配對用的 IP:埠號（例如 192.168.1.23:37155）", InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI)
        pairCodeEdit = edit("6 位數配對碼", InputType.TYPE_CLASS_NUMBER)
        adv.addView(pairHostEdit)
        adv.addView(pairCodeEdit)
        adv.addView(button("🔐 配對", "#6366F1") { pair() })
        adv.addView(button("📷 用 QR Code 配對（不用輸入配對碼）", "#4F46E5") { qrPair() })

        adv.addView(section("🔍 搜尋區網內的手機"))
        btnSearch = button("🔍 自動搜尋", "#0F766E") { search() }
        adv.addView(btnSearch)
        foundBox = column(padding = 0)
        adv.addView(foundBox)
        updateStatus()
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
        col.addView(section("📁 檔案"))
        col.addView(button("📁 管理對方手機的檔案", "#0F766E") { showFileManager() })
        col.addView(hint("重新啟動後連線會中斷。Bootloader／Recovery 模式沒有 Wi-Fi，請改用 OTG 線：到「連線」頁按「🔌 用 USB 線連接」，再到「⚡ 刷機」分頁操作。"))

        col.addView(section("📸 截圖"))
        col.addView(row(
            button("📸 擷取畫面", "#0284C7") { screenshot() },
            button("💾 存到相簿", "#475569") { saveShot() },
            button("↗ 分享", "#475569") { shareShot() },
        ))
        shotView = ImageView(this).apply { adjustViewBounds = true; visibility = View.GONE }
        col.addView(shotView, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, dp(360)))

        col.addView(section("💾 備份對方分割區（需要 Root）"))
        col.addView(button("💾 選擇分割區並備份", "#0D9488") { backupParts() })
        col.addView(button("🛡️ 備份基頻／IMEI（刷機前建議，需 Root）", "#0369A1") { backupImei() })
        col.addView(hint("對方手機開機進系統、已 Root（Magisk／KSU 要允許 Shell 的 Root 請求），備份檔存到這支手機的「下載/FlasherTool」。刷機前先備份 boot／init_boot，刷壞了可以刷回去。"))

        col.addView(button("🔍 驗證分割區（比對剛刷的鏡像）", "#0369A1") { verifyPartition() })
        col.addView(hint("刷完開機進系統後，選剛刷的 .img 跟對方手機上的分割區逐位元比對（需要 Root，不支援 sparse 鏡像）。"))

        col.addView(section("📜 Logcat／🎬 錄影"))
        col.addView(button("📜 Logcat 檢視（可依等級與關鍵字篩選）", "#4F46E5") { showLogcat() })
        recBtn = button("🎬 開始錄影（最長 3 分鐘）", "#BE123C") { toggleRecord() }
        col.addView(recBtn)
        col.addView(hint("錄影存在對方手機，停止後自動拉回這支手機的「下載/FlasherTool」，可以分享。"))

        col.addView(section("🕘 刷機紀錄"))
        col.addView(button("🕘 查看刷機紀錄", "#475569") { showHistory() })
        col.addView(button("🧾 查看錯誤日誌", "#475569") { showErrorLog() })
        col.addView(button("📌 主畫面捷徑設定", "#475569") {
            val opts = arrayOf("0（不顯示最近連過的手機）", "1", "2", "3", "4")
            AlertDialog.Builder(this).setTitle("長按 App 圖示時，列出幾支最近連過的手機？")
                .setSingleChoiceItems(opts, prefs.getInt("shortcut_hosts", 3).coerceIn(0, 4)) { d, w ->
                    prefs.edit().putInt("shortcut_hosts", w).apply(); refreshHistory(); d.dismiss(); toast("已設定：$w 支")
                }.show()
        })

        col.addView(section("📡 免配對重連"))
        col.addView(button("開啟 5555 埠（adb tcpip 5555）", "#0891B2") { tcpip() })
        col.addView(hint("開啟後可直接用「IP:5555」連線，不用每次找無線偵錯的埠號；對方手機重新開機後會失效。"))
        return scroll(col)
    }

    private fun buildAppsPage(): View {
        val outer = column()
        appModeBtns = listOf(
            "user" to button("第三方", "#0EA5E9") { setAppMode("user") },
            "all" to button("全部", "#475569") { setAppMode("all") },
            "disabled" to button("已停用", "#475569") { setAppMode("disabled") },
        )
        outer.addView(row(*appModeBtns.map { it.second }.toTypedArray()))
        appFilter = edit("搜尋 App 名稱或套件名稱", InputType.TYPE_CLASS_TEXT)
        appFilter.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun afterTextChanged(s: Editable?) { renderApps() }
        })
        outer.addView(appFilter)
        appSortBtn = button("排序：名稱", "#334155") { chooseSort() }
        outer.addView(row(
            appSortBtn,
            button("🔄 重新整理", "#334155") { loadApps() },
            button("安裝 APK", "#16A34A") { pickApk() },
        ))
        appCatRow = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        outer.addView(HorizontalScrollView(this).apply { isHorizontalScrollBarEnabled = false; addView(appCatRow) })
        appCount = hint("切到這頁會自動載入；點一下 App 可以停用／啟用／移除／設定分類")
        outer.addView(appCount)
        batchBar = column(padding = 0).apply { visibility = View.GONE }
        batchLabel = hint("")
        batchBar.addView(batchLabel)
        batchBar.addView(row(
            button("⛔ 停用", "#B45309") { batch("停用") },
            button("✅ 啟用", "#16A34A") { batch("啟用") },
            button("🗑 移除", "#DC2626") { batch("移除") },
        ))
        batchBar.addView(row(
            button("💾 備份", "#0D9488") { batch("備份") },
            button("🗄 備份資料", "#0F766E") { batch("備份資料") },
            button("全選", "#475569") { selectAllShown() },
            button("取消選取", "#6B7280") { selected.clear(); renderApps() },
        ))
        outer.addView(batchBar)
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
                try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
                closeUsb()
                val ok = adb.connect(hp.first, hp.second)
                if (ok || adb.isConnected) {
                    connectedHost = addr
                    rememberHost(addr)
                    log("✅ 已連上 $addr")
                    apps = emptyList()
                    main.post { updateStatus() }
                    readInfoNow()
                } else {
                    log("❌ 無法連到 $addr")
                }
            } catch (e: AdbPairingRequiredException) {
                log("🔐 這支手機需要先配對：請用下方「配對碼配對」")
            } catch (e: Exception) {
                ErrorLog.w(e)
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
                ErrorLog.w(e)
                log("❌ 配對失敗：${e.message ?: e.javaClass.simpleName}\n  配對碼約 1 分鐘就失效、埠號每次不同，請在對方手機重新產生後再試")
            }
        }
    }

    /** 無線偵錯的 QR Code 配對：這支顯示 QR Code，對方「使用 QR 圖碼配對裝置」掃描後自動配對並連線 */
    private fun qrPair() {
        val chars = "abcdefghijkmnpqrstuvwxyz23456789"
        val rnd = java.security.SecureRandom()
        val name = "FlasherTool-" + (1..6).map { chars[rnd.nextInt(chars.length)] }.joinToString("")
        val pass = (1..10).map { chars[rnd.nextInt(chars.length)] }.joinToString("")
        val size = dp(260)
        val bmp = try {
            val m = com.google.zxing.qrcode.QRCodeWriter().encode("WIFI:T:ADB;S:$name;P:$pass;;", com.google.zxing.BarcodeFormat.QR_CODE, size, size,
                mapOf(com.google.zxing.EncodeHintType.MARGIN to 1))
            android.graphics.Bitmap.createBitmap(size, size, android.graphics.Bitmap.Config.ARGB_8888).apply {
                for (x in 0 until size) for (y in 0 until size) setPixel(x, y, if (m[x, y]) Color.BLACK else Color.WHITE)
            }
        } catch (e: Exception) { ErrorLog.w(e); return toast("無法產生 QR Code：${e.message}") }
        val box = column()
        box.addView(ImageView(this).apply { setImageBitmap(bmp) }, LinearLayout.LayoutParams(size, size).apply { gravity = Gravity.CENTER_HORIZONTAL })
        val status = hint("在對方手機：開發人員選項 → 無線偵錯 → 「使用 QR 圖碼配對裝置」，掃描上面的 QR Code。\n兩支手機要在同一個 Wi-Fi。\n\n⏳ 等待對方掃描…")
        box.addView(status)
        var cancelled = false
        val dlg = AlertDialog.Builder(this).setTitle("📷 QR Code 配對").setView(box)
            .setNegativeButton("取消") { _, _ -> cancelled = true }
            .setOnDismissListener { cancelled = true }.show()
        log("📷 QR Code 配對：等待對方掃描（$name）")
        bg.execute {
            val f = Discovery.waitPairing(this, name, 120) { cancelled }
            if (f == null) {
                if (!cancelled) { log("❌ 2 分鐘內沒有等到對方掃描"); main.post { status.text = "❌ 逾時，請重新產生 QR Code" } }
                return@execute
            }
            main.post { status.text = "🔐 已掃描，配對中（${f.addr}）…" }
            io.execute {
                try {
                    adb.pair(f.host, f.port, pass)
                    log("✅ QR Code 配對成功，搜尋連線埠號…")
                    main.post { dlg.dismiss() }
                    val c = Discovery.search(this, 5).firstOrNull { it.host == f.host && !it.needPair }
                    if (c != null) main.post { connect(c.addr) }
                    else {
                        log("👉 請輸入對方「無線偵錯」主畫面上的「IP 位址和通訊埠」來連線")
                        main.post { hostEdit.setText("${f.host}:"); hostEdit.requestFocus() }
                    }
                } catch (e: Exception) {
                    ErrorLog.w(e)
                    log("❌ QR Code 配對失敗：${e.message ?: e.javaClass.simpleName}")
                    main.post { status.text = "❌ 配對失敗：${e.message}" }
                }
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
            try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
            closeUsb()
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

    private fun hostNames(): org.json.JSONObject =
        try { org.json.JSONObject(prefs.getString("host_names", "{}") ?: "{}") } catch (err: Exception) { ErrorLog.d(err); org.json.JSONObject() }

    private fun rememberHostName(addr: String, model: String) {
        if (model.isBlank() || model == "—") return
        val o = hostNames().put(addr, model)
        prefs.edit().putString("host_names", o.toString()).apply()
        main.post { refreshHistory() }
    }

    private fun refreshHistory() {
        historyRow.removeAllViews()
        val names = hostNames()
        val hosts = (prefs.getString("hosts", "") ?: "").split("\n").filter { it.isNotBlank() }
        hosts.forEach { h ->
            val m = names.optString(h, "")
            historyRow.addView(smallButton(if (m.isEmpty()) h else "$m\n$h") { connect(h) })
        }
        try {
            val list = hosts.take(prefs.getInt("shortcut_hosts", 3)).map { h ->
                val m = names.optString(h, "")
                androidx.core.content.pm.ShortcutInfoCompat.Builder(this, "host_$h")
                    .setShortLabel(if (m.isEmpty()) h else m)
                    .setLongLabel("連線 ${if (m.isEmpty()) "" else "$m　"}$h")
                    .setIcon(androidx.core.graphics.drawable.IconCompat.createWithResource(this, R.mipmap.ic_launcher))
                    .setIntent(Intent(this, MainActivity::class.java).setAction(Intent.ACTION_VIEW).putExtra("connect", h))
                    .build()
            }
            androidx.core.content.pm.ShortcutManagerCompat.setDynamicShortcuts(this, list)
        } catch (err: Exception) { ErrorLog.d(err) }
    }

    private fun requireConn(allowSideload: Boolean = false): Boolean {
        if (!allowSideload && connectedHost != null && fastboot == null && inSideloadMode()) {
            toast("對方在 Sideload 模式，只能傳 ROM；請到「⚡ 刷機」頁按 Sideload")
            log("💡 對方在 Recovery 的 Sideload 模式，這個模式只接受傳 ROM／zip，其他功能要等對方回到系統或 Recovery 主畫面")
            return false
        }
        if (fastboot != null) {
            toast("對方現在是 Fastboot 模式，請用「⚡ 刷機」分頁操作")
            return false
        }
        if (connectedHost == null || !adb.isConnected) {
            connectedHost = null
            updateStatus()
            toast("請先在「連線」頁連上對方手機")
            return false
        }
        return true
    }

    private fun extractCurrentBoot() {
        if (!requireConn()) return
        val opts = arrayOf("boot", "init_boot（Android 13+ 新機）")
        AlertDialog.Builder(this).setTitle("提取哪一個？")
            .setItems(opts) { _, i ->
                io.execute { doBackup(listOf(if (i == 0) "boot" else "init_boot")) }
            }
            .setNegativeButton("取消", null).show()
    }

    private fun showRescueHelp() {
        val saved = restoreFiles()
        val b = android.app.AlertDialog.Builder(this).setTitle("一直重開怎麼辦")
        if (saved.isEmpty()) {
            b.setMessage("1. 讓對方手機進 Fastboot（關機後按住 電源鍵＋音量減）\n2. 這支手機用 OTG 線連上，到「刷機」頁\n3. 用「💾 刷入鏡像」把沒修補的原廠 boot 刷回去\n4. 重開機，應該就能正常開機（會失去 Root）\n\n原廠 boot 可以從該版 ROM 的 payload.bin 取出。\n" +
                    "（之後用這支手機做 Magisk 修補時，會自動留一份原廠鏡像，這裡就能一鍵刷回）")
                .setPositiveButton("知道了", null)
        } else {
            val list = saved.joinToString("\n") { (part, f) -> "  • $part（${prefs.getString("restore_src_$part", null) ?: f.name}，${f.length() / 1048576} MB）" }
            b.setMessage("上次 Magisk 修補前留了原廠鏡像：\n$list\n\n按「🛟 刷回原廠」會讓對方重開到 Bootloader（需要 OTG 線），把它刷回去。刷回後會失去 Root，但應該能正常開機。\n\n" +
                    "對方開不了機、ADB 連不上時：關機後按住 電源鍵＋音量減 進 Fastboot，再用 OTG 線接上。")
                .setPositiveButton("🛟 刷回原廠") { _, _ ->
                    if (saved.size == 1) restoreOriginal(saved[0].first)
                    else AlertDialog.Builder(this).setTitle("刷回哪一個？")
                        .setItems(saved.map { it.first }.toTypedArray()) { _, w -> restoreOriginal(saved[w].first) }.show()
                }
                .setNegativeButton("取消", null)
        }
        b.show()
    }

    /** Magisk 修補前留下的原廠鏡像（分割區, 檔案） */
    private fun restoreFiles(): List<Pair<String, File>> =
        listOf("boot", "init_boot").mapNotNull { p -> File(File(filesDir, "restore"), "$p.img").takeIf { it.isFile && it.length() > 0 }?.let { p to it } }

    /** 修補前先把原廠鏡像複製一份到 App 資料夾，刷壞時可以一鍵刷回；複製失敗只記錄，不影響修補 */
    private fun saveOriginal(img: android.net.Uri, part: String) {
        try {
            val dir = File(filesDir, "restore").apply { mkdirs() }
            val tmp = File(dir, "$part.img.tmp")
            contentResolver.openInputStream(img)!!.use { i -> tmp.outputStream().use { o -> i.copyTo(o, 1 shl 20) } }
            val dst = File(dir, "$part.img")
            if (!tmp.renameTo(dst)) { tmp.copyTo(dst, overwrite = true); tmp.delete() }
            prefs.edit().putString("restore_src_$part", uriName(img)).apply()
            log("🛟 已留一份原廠 $part（${uriName(img)}），刷壞時按「🛟 一直重開？看救援方法」可以一鍵刷回")
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("⚠️ 沒能留下原廠 $part 的備份（${e.message}），修補照常進行")
        }
    }

    private fun restoreOriginal(part: String) {
        val f = File(File(filesDir, "restore"), "$part.img")
        if (!f.isFile) return toast("找不到原廠 $part")
        AlertDialog.Builder(this).setTitle("🛟 刷回原廠 $part")
            .setMessage("要把 ${prefs.getString("restore_src_$part", null) ?: f.name} 刷回對方的 $part 嗎？\n\n對方要用 OTG 線連著；若現在開機在系統，會先重開到 Bootloader。\n\n目標：${connectedHost ?: "（稍後用 USB 連接）"}${fastbootSummary()}")
            .setPositiveButton("刷回") { _, _ ->
                batteryCheck {
                    io.execute {
                        try {
                            if (fastboot == null) {
                                if (adb.isConnected && connectedHost != null) {
                                    log("🔁 讓對方重開到 Bootloader…")
                                    adb.fire("reboot:bootloader"); try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
                                    closeUsb(); connectedHost = null; main.post { updateStatus() }
                                } else log("👉 請讓對方進 Fastboot（關機後按住 電源鍵＋音量減），並用 OTG 線接上")
                                if (!waitUsb(fastbootMode = true)) return@execute
                            }
                            if (fbUnlocked == "no") { log("❌ 對方 Bootloader 已鎖定，沒辦法刷回"); return@execute }
                            if (!flashItems(listOf(part to android.net.Uri.fromFile(f)))) return@execute
                            addHistory("刷回原廠", part, true)
                            if (askBlocking("✅ 已刷回原廠 $part", "要讓對方重新開機進系統嗎？", "重新開機", "稍後")) {
                                try { fastboot?.command("reboot") } catch (err: Exception) { ErrorLog.d(err) }
                                closeUsb(); connectedHost = null; main.post { updateStatus() }
                                log("🔁 已重新開機")
                            }
                        } catch (e: Exception) {
                            ErrorLog.w(e)
                            log("❌ 刷回原廠失敗：${e.message}")
                        }
                    }
                }
            }
            .setNegativeButton("取消", null).show()
    }

    private fun easyAction() {
        when {
            connectedHost == null -> connectUsb()
            !easyRom -> magiskPatch()
            fastboot != null -> tabsView?.getTabAt(1)?.select()
            adb.mode == "sideload" -> pickSideload("ROM")
            else -> reboot("sideload", "Recovery 的 Sideload 模式")
        }
    }

    private fun updateEasy() {
        val ok = connectedHost != null
        val rom = easyRom
        easyModeBtns.forEachIndexed { i, b ->
            val on = (i == 1) == rom
            b.backgroundTintList = android.content.res.ColorStateList.valueOf(Color.parseColor(if (on) "#2563EB" else "#475569"))
        }
        val (text, color, hint) = if (!rom) {
            easySteps?.text = (if (ok) "✅ ① 連接　👉 ② Magisk 修補　③ 刷入" else "👉 ① 連接　② Magisk 修補　③ 刷入") +
                "\n🔓 取得 Root：系統和資料都不變，只修補並刷入 boot"
            if (!ok) Triple("🔌 ① 用 USB 線連接", "#2563EB", "先用 OTG 線接上對方手機，並在對方手機允許 USB 偵錯。")
            else Triple("🩹 ② 用對方的 Magisk 修補並刷入", "#C2410C",
                "已連線。下一步：選對方「目前裝的那版」ROM，推到對方用 Magisk 修補，修好會自動拉回並刷入（刷入前會再確認）。對方要開機進系統。")
        } else {
            val sideload = ok && fastboot == null && adb.mode == "sideload"
            easySteps?.text = (when {
                !ok -> "👉 ① 連接　② 進 Sideload　③ 刷入 ROM"
                sideload -> "✅ ① 連接　✅ ② 進 Sideload　👉 ③ 刷入 ROM"
                else -> "✅ ① 連接　👉 ② 進 Sideload　③ 刷入 ROM"
            }) + "\n📦 刷 ROM：整包換系統，原本的 Root 會消失，有些 ROM 要清資料"
            when {
                !ok -> Triple("🔌 ① 用 USB 線連接", "#2563EB", "先用 OTG 線接上對方手機，並在對方手機允許 USB 偵錯。")
                fastboot != null -> Triple("⚡ 前往刷機頁", "#475569", "對方在 Fastboot。請在對方手機用音量鍵選 Recovery 進入，再選「Apply update → Apply from ADB」，然後重新連線。")
                sideload -> Triple("📦 ③ Sideload 刷入 ROM", "#DC2626", "對方已在 Sideload 畫面。最後一步：選 ROM 刷機包（.zip）刷入，刷入前會檢查電量。")
                else -> Triple("↻ ② 重開到 Sideload 模式", "#2563EB", "已連線。下一步：讓對方重開到 Recovery 的 Sideload 模式（有些 Recovery 要再手動選「Apply from ADB」），重新連線後再刷入。")
            }
        }
        easyHint?.text = hint
        easyBtn?.let {
            it.text = text
            it.backgroundTintList = android.content.res.ColorStateList.valueOf(Color.parseColor(color))
        }
    }

    private fun updateStatus() {
        updateEasy()
        val h = connectedHost
        if (h != null) {
            val m = if (fastboot != null) "" else when (adb.mode) {
                "sideload" -> "（Sideload 模式）"; "recovery" -> "（Recovery）"; "rescue" -> "（Rescue 模式）"; else -> ""
            }
            statusText.text = (if (usbBulk != null) "🟢 已連線 · 🔌 $h" else "🟢 已連線 · 📶 $h") + m
            statusText.setTextColor(Color.parseColor("#10B981"))
        } else {
            statusText.text = "⚪ 尚未連線"
            statusText.setTextColor(muted)
        }
    }

    // ------------------------------------------------------------------ USB（OTG）
    private fun closeUsb() {
        try { fastboot?.close() } catch (err: Exception) { ErrorLog.d(err) }
        try { usbBulk?.close() } catch (err: Exception) { ErrorLog.d(err) }
        fastboot = null
        usbBulk = null
        fbProduct = ""; fbUnlocked = ""
    }

    private fun connectUsb() {
        val targets = UsbFinder.find(this)
        if (targets.isEmpty()) {
            val usbMgr = getSystemService(Context.USB_SERVICE) as android.hardware.usb.UsbManager
            val others = usbMgr.deviceList.values.toList()
            val batt = registerReceiver(null, android.content.IntentFilter(Intent.ACTION_BATTERY_CHANGED))
            val plugged = batt?.getIntExtra(android.os.BatteryManager.EXTRA_PLUGGED, 0) ?: 0
            if (others.isEmpty() && plugged == android.os.BatteryManager.BATTERY_PLUGGED_USB) {
                log("🔌 沒偵測到對方，而且這支手機正在「被充電」：代表 USB 角色反了，這支變成了被控端。\n" +
                        "  • 把線拔掉，兩頭對調再插（OTG 轉接頭要插在這支）\n" +
                        "  • 或到「設定 → 其他連線方式／更多設定 → OTG」重新開啟（小米、OPPO 閒置約 10 分鐘會自動關閉 OTG）\n" +
                        "  • 部分機型插上後，下拉通知「USB 用途」可切換成「這支手機供電／主控」")
                return
            }
            if (others.isNotEmpty()) {
                log("🔌 有接到 USB 裝置（${others.joinToString("、") { it.productName ?: "未知裝置" }}），但它沒有開放 ADB／Fastboot：\n" +
                        "  • 對方在系統模式：開啟「開發人員選項 → USB 偵錯」，USB 用途選「檔案傳輸」\n" +
                        "  • 對方畫面若跳出「允許 USB 偵錯」，請按允許後再按一次「用 USB 線連接」")
                return
            }
            log("🔌 沒偵測到 USB 裝置。請確認：\n  1. 用 OTG 轉接頭或雙頭 Type-C 線連接，這支手機要當「主控」（有些線要把 OTG 端插在這支）\n" +
                    "  2. 這支手機的設定裡已開啟 OTG（部分小米、OPPO 需要手動開）\n" +
                    "  3. 對方在系統模式要開「USB 偵錯」；在 Bootloader／Recovery 模式則不用")
            return
        }
        if (targets.size == 1) {
            connectUsbTarget(targets[0])
        } else {
            AlertDialog.Builder(this).setTitle("選擇要連接的裝置")
                .setItems(targets.map { it.label }.toTypedArray()) { _, w -> connectUsbTarget(targets[w]) }
                .show()
        }
    }

    private fun connectUsbTarget(t: UsbTarget) {
        log("🔌 連接 USB：${t.label}")
        io.execute { openUsbTarget(t) }
    }

    /** 在 io 執行緒呼叫：取得權限、開啟 USB，依模式連上 ADB 或 Fastboot；成功回傳 true */
    private fun openUsbTarget(t: UsbTarget): Boolean {
        var ok = false
        try {
            try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
            closeUsb()
            if (!UsbFinder.ensurePermission(this, t.device)) {
                log("❌ 沒有取得 USB 使用權限：請在跳出的視窗按「確定」")
                return false
            }
            val bulk = UsbFinder.open(this, t)
            usbBulk = bulk
            if (t.fastboot) {
                fastboot = Fastboot(bulk)
                connectedHost = t.device.productName ?: "Fastboot"
                log("✅ 已用 USB 連上（Fastboot 模式）")
                main.post { updateStatus(); infoText.text = "Fastboot 模式：請到「⚡ 刷機」分頁操作" }
                readFastbootInfo()
                ok = true
            } else {
                log("⏳ 第一次連線請看對方手機螢幕，勾選「一律允許」後按「允許」")
                bulk.drain()
                val c = adb.connect(bulk.input, bulk.adbOutput, bulk)
                if (c || adb.isConnected) {
                    connectedHost = t.device.productName ?: "USB"
                    apps = emptyList()
                    log("✅ 已用 USB 連上 ${connectedHost}")
                    main.post { updateStatus() }
                    readInfoNow()
                    ok = true
                } else {
                    log("❌ USB 連線沒有回應：請在對方手機按「允許 USB 偵錯」，再按一次「用 USB 線連接」")
                    closeUsb()
                }
            }
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("❌ USB 連線失敗：${e.message ?: e.javaClass.simpleName}")
            closeUsb()
        }
        main.post { updateStatus() }
        return ok
    }

    /** 等對方重開到指定模式後自動重新連線（一鍵流程用），最多等 timeoutSec 秒 */
    private fun waitUsb(fastbootMode: Boolean, timeoutSec: Int = 90): Boolean {
        val end = System.currentTimeMillis() + timeoutSec * 1000L
        log(if (fastbootMode) "⏳ 等待對方進入 Fastboot 模式…" else "⏳ 等待對方的 ADB（Recovery／Sideload）出現…")
        while (System.currentTimeMillis() < end) {
            val t = UsbFinder.find(this).firstOrNull { it.fastboot == fastbootMode }
            if (t != null && openUsbTarget(t)) return true
            Thread.sleep(1500)
        }
        log("❌ 等了 $timeoutSec 秒還沒偵測到對方，請確認 OTG 線與對方手機的畫面")
        return false
    }

    /** 從背景執行緒跳出對話框並等使用者回答 */
    // ------------------------------------------------------------------ 日誌匯出
    private fun exportLog() {
        val text = logView.text.toString()
        if (text.isBlank()) return toast("日誌是空的")
        try {
            val name = "log_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date()) + ".txt"
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, name)
                put(MediaStore.Downloads.MIME_TYPE, "text/plain")
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FlasherTool")
            }
            val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw java.io.IOException("無法建立檔案")
            contentResolver.openOutputStream(uri)!!.use { it.write(text.toByteArray(Charsets.UTF_8)) }
            log("📄 日誌已存到「下載/FlasherTool/$name」")
            AlertDialog.Builder(this).setTitle("📄 已匯出日誌").setMessage("下載/FlasherTool/$name")
                .setPositiveButton("分享") { _, _ -> share(uri, "text/plain") }
                .setNegativeButton("好", null).show()
        } catch (e: Exception) {
            ErrorLog.w(e)
            toast("匯出失敗：${e.message}")
        }
    }

    private fun share(uri: android.net.Uri, mime: String) {
        startActivity(Intent.createChooser(Intent(Intent.ACTION_SEND).apply {
            type = mime
            putExtra(Intent.EXTRA_STREAM, uri)
            addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION)
        }, "分享"))
    }

    // ------------------------------------------------------------------ Logcat
    @Volatile private var logcatStream: io.github.muntashirakon.adb.AdbStream? = null

    private fun showLogcat() {
        if (!requireConn()) return
        val levels = listOf("V" to "全部", "D" to "除錯", "I" to "資訊", "W" to "警告", "E" to "錯誤")
        var level = prefs.getString("logcat_level", "W") ?: "W"
        val lines = ArrayDeque<String>()
        var paused = false
        val box = column()
        val levelBtn = smallButton("") {}
        val filter = edit("關鍵字（可用 | 分隔多個，例如 magisk|avc）", InputType.TYPE_CLASS_TEXT)
        val out = TextView(this).apply { typeface = Typeface.MONOSPACE; textSize = 11f * fontScale; setTextColor(fg); setTextIsSelectable(true) }
        val sv = ScrollView(this).apply { addView(out) }
        fun lvlText() = "等級：" + levels.first { it.first == level }.second
        fun refresh() {
            val q = filter.text.toString().trim()
            val re = q.takeIf { it.isNotEmpty() }?.let { try { Regex(it, RegexOption.IGNORE_CASE) } catch (err: Exception) { ErrorLog.d(err); Regex(Regex.escape(it), RegexOption.IGNORE_CASE) } }
            val shown = synchronized(lines) { lines.filter { re == null || re.containsMatchIn(it) }.takeLast(600) }
            out.text = colorLogcat(shown)
            sv.post { sv.fullScroll(View.FOCUS_DOWN) }
        }
        levelBtn.text = lvlText()
        val pauseBtn = smallButton("⏸ 暫停") {}
        pauseBtn.setOnClickListener { paused = !paused; pauseBtn.text = if (paused) "▶ 繼續" else "⏸ 暫停"; if (!paused) refresh() }
        filter.addTextChangedListener(object : TextWatcher {
            override fun beforeTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun onTextChanged(s: CharSequence?, a: Int, b: Int, c: Int) {}
            override fun afterTextChanged(s: Editable?) { refresh() }
        })
        box.addView(row(levelBtn, pauseBtn, smallButton("🧹 清空") { synchronized(lines) { lines.clear() }; refresh() },
            smallButton("💾 存檔") { saveText("logcat", synchronized(lines) { lines.joinToString("\n") }) }))
        box.addView(filter)
        box.addView(sv, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, (resources.displayMetrics.heightPixels * 0.55).toInt()))
        var gen = 0
        fun start() {
            logcatStream?.let { try { it.close() } catch (err: Exception) { ErrorLog.d(err) } }
            val my = ++gen
            synchronized(lines) { lines.clear() }
            bg.execute {
                try {
                    val st = adb.openExec("logcat -v time -T 300 *:$level")
                    logcatStream = st
                    val reader = st.openInputStream().bufferedReader()
                    var last = 0L
                    while (my == gen) {
                        val l = try { reader.readLine() } catch (err: Exception) { ErrorLog.d(err); null } ?: break
                        synchronized(lines) { lines.addLast(l); while (lines.size > 3000) lines.removeFirst() }
                        val now = System.currentTimeMillis()
                        if (!paused && now - last > 400) { last = now; main.post { refresh() } }
                    }
                    main.post { if (!paused) refresh() }
                } catch (e: Exception) {
                    ErrorLog.w(e)
                    log("❌ Logcat：${e.message}")
                }
            }
        }
        levelBtn.setOnClickListener {
            val i = levels.indexOfFirst { it.first == level }
            level = levels[(i + 1) % levels.size].first
            prefs.edit().putString("logcat_level", level).apply()
            levelBtn.text = lvlText()
            start()
        }
        start()
        AlertDialog.Builder(this).setTitle("📜 Logcat（$connectedHost）").setView(box)
            .setPositiveButton("關閉", null)
            .setOnDismissListener { gen++; logcatStream?.let { try { it.close() } catch (err: Exception) { ErrorLog.d(err) } }; logcatStream = null }
            .show()
    }

    private fun colorLogcat(lines: List<String>): CharSequence {
        val sb = android.text.SpannableStringBuilder()
        for (l in lines) {
            val start = sb.length
            sb.append(l).append('\n')
            val lv = Regex("^\\S+ \\S+ ([VDIWEF])/").find(l)?.groupValues?.get(1)
            val c = when (lv) { "E", "F" -> "#EF4444"; "W" -> "#F59E0B"; "I" -> if (dark) "#93C5FD" else "#1D4ED8"; "D" -> null; else -> "#8B95A5" }
            if (c != null) sb.setSpan(android.text.style.ForegroundColorSpan(Color.parseColor(c)), start, sb.length, 0)
        }
        return sb
    }

    // ------------------------------------------------------------------ 📁 對方手機的檔案管理
    private data class FmItem(val name: String, val dir: Boolean, val size: Long, val date: String)

    private var fmPath = "/sdcard"
    private var fmDialog: android.app.Dialog? = null
    private var fmList: android.widget.ListView? = null
    private var fmPathView: TextView? = null
    private var fmItems: List<FmItem> = emptyList()

    /** 單引號包起來給 sh 用（中文檔名也沒問題：adb 協定直接傳 UTF-8） */
    private fun sq(s: String) = "'" + s.replace("'", "'\\''") + "'"
    private fun fmJoin(name: String) = if (fmPath == "/") "/$name" else fmPath.trimEnd('/') + "/" + name

    private val fmUploadPicker = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        if (!uris.isNullOrEmpty()) fmUpload(uris)
    }

    private fun showFileManager() {
        if (!requireConn()) return
        val root = column()
        fmPathView = TextView(this).apply { setTextColor(fg); textSize = 15f; setTypeface(typeface, Typeface.BOLD) }
        root.addView(fmPathView)
        root.addView(row(
            button("⬆ 上一層", "#475569") { fmGo(fmPath.trimEnd('/').substringBeforeLast('/', "").ifEmpty { "/" }) },
            button("🔄", "#475569") { fmRefresh() },
        ))
        root.addView(row(
            button("📱 內部", "#334155") { fmGo("/sdcard") },
            button("⬇️ 下載", "#334155") { fmGo("/sdcard/Download") },
            button("📷 相機", "#334155") { fmGo("/sdcard/DCIM") },
        ))
        root.addView(row(
            button("⬆️ 上傳到這裡", "#16A085") { fmUploadPicker.launch(arrayOf("*/*")) },
            button("📁 新資料夾", "#475569") { fmMkdir() },
        ))
        root.addView(hint("點資料夾進入；點檔案可以下載到這支手機、改名或刪除。下載的檔案在這支手機的「下載/FlasherTool」。"))
        val list = android.widget.ListView(this)
        fmList = list
        list.setOnItemClickListener { _, _, pos, _ ->
            val it = fmItems.getOrNull(pos) ?: return@setOnItemClickListener
            if (it.dir) fmGo(fmJoin(it.name)) else fmFileMenu(it)
        }
        list.setOnItemLongClickListener { _, _, pos, _ -> fmItems.getOrNull(pos)?.let { fmFileMenu(it) }; true }
        root.addView(list, LinearLayout.LayoutParams(ViewGroup.LayoutParams.MATCH_PARENT, 0, 1f))
        root.addView(button("關閉", "#475569") { fmDialog?.dismiss() })
        val d = android.app.Dialog(this, android.R.style.Theme_DeviceDefault_NoActionBar)
        d.setContentView(root)
        d.setOnDismissListener { fmDialog = null; fmList = null }
        fmDialog = d
        d.show()
        fmRefresh()
    }

    private fun fmGo(path: String) { fmPath = path; fmRefresh() }

    private fun fmRefresh() {
        fmPathView?.text = "📂 $fmPath"
        io.execute {
            val out = try { adb.shell("ls -lA ${sq(fmPath.trimEnd('/') + "/")} 2>&1") } catch (e: Exception) { ErrorLog.w(e); "error: ${e.message}" }
            val re = Regex("^([dlcbps-])[rwxsStT-]{9}\\S*\\s+\\d+\\s+\\S+\\s+\\S+\\s+(\\d+)\\s+(\\d{4}-\\d\\d-\\d\\d\\s+\\d\\d:\\d\\d)\\s+(.+)$")
            val items = mutableListOf<FmItem>()
            var err: String? = null
            for (raw in out.lines()) {
                val line = raw.trimEnd('\r')
                val m = re.find(line)
                if (m == null) { if (line.isNotBlank() && !line.startsWith("total")) err = err ?: line.trim(); continue }
                val (t, size, date, nameRaw) = m.destructured
                val name = if (t == "l") nameRaw.substringBefore(" -> ") else nameRaw
                items += FmItem(name, t == "d" || t == "l", size.toLongOrNull() ?: 0L, date)
            }
            val sorted = items.sortedWith(compareBy<FmItem>({ !it.dir }, { it.name.lowercase() }))
            runOnUiThread {
                fmItems = sorted
                val labels = sorted.map { (if (it.dir) "📁 " else "📄 ") + it.name + if (it.dir) "" else "　${fmtSize(it.size)}" }
                fmList?.adapter = android.widget.ArrayAdapter(this, android.R.layout.simple_list_item_1, labels)
                fmPathView?.text = "📂 $fmPath（${sorted.size} 個）" + if (sorted.isEmpty() && err != null) "\n⚠️ $err" else ""
            }
        }
    }

    private fun fmFileMenu(it: FmItem) {
        val actions = mutableListOf<Pair<String, () -> Unit>>()
        if (!it.dir) actions += "⬇️ 下載到這支手機" to { fmDownload(it) }
        actions += "✏️ 重新命名" to { fmRename(it) }
        actions += "🗑️ 刪除" to { fmDelete(it) }
        actions += "📋 複製路徑" to {
            (getSystemService(CLIPBOARD_SERVICE) as android.content.ClipboardManager)
                .setPrimaryClip(android.content.ClipData.newPlainText("path", fmJoin(it.name)))
            toast("已複製路徑")
        }
        AlertDialog.Builder(this).setTitle(it.name).setItems(actions.map { a -> a.first }.toTypedArray()) { _, i -> actions[i].second() }.show()
    }

    private fun fmDownload(it: FmItem) {
        val remote = fmJoin(it.name)
        io.execute {
            try {
                val values = ContentValues().apply {
                    put(MediaStore.Downloads.DISPLAY_NAME, it.name)
                    put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FlasherTool")
                }
                val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw java.io.IOException("無法建立檔案")
                val n = contentResolver.openOutputStream(uri)!!.use { out ->
                    adb.execTo("cat ${sq(remote)}", out) { d -> setProgress("下載 ${it.name}", d, it.size) }
                }
                if (n == it.size) {
                    progFinish("✅ 已下載到 下載/FlasherTool/${it.name}", bytes = n)
                    log("✅ 已下載 ${it.name} 到這支手機的「下載/FlasherTool」")
                } else {
                    progFinish("❌ 下載不完整", ok = false)
                    log("❌ 下載 ${it.name} 不完整（$n／${it.size}）")
                }
            } catch (e: Exception) {
                ErrorLog.w(e)
                progFinish("❌ 下載失敗", ok = false)
                log("❌ 下載 ${it.name} 失敗：${e.message}")
            }
        }
    }

    private fun fmUpload(uris: List<android.net.Uri>) {
        val dir = fmPath
        io.execute {
            var ok = 0
            for (u in uris) {
                val name = uriName(u)
                val size = uriSize(u)
                val dest = (if (dir == "/") "" else dir.trimEnd('/')) + "/" + name
                try {
                    contentResolver.openInputStream(u)!!.use { inp ->
                        adb.execIn("sh -c ${sq("head -c $size > ${sq(dest)}")}", inp, size) { d -> setProgress("上傳 $name", d, size) }
                    }
                    val sz = adb.shell("stat -c %s ${sq(dest)}").trim().toLongOrNull()
                    if (sz == size) { ok++; log("⬆️ 已上傳 $name → $dir") } else log("❌ $name 上傳後大小不符（$sz／$size）")
                } catch (e: Exception) {
                    ErrorLog.w(e)
                    log("❌ 上傳 $name 失敗：${e.message}")
                }
            }
            progFinish(if (ok == uris.size) "✅ 上傳完成（$ok 個）" else "⚠️ 上傳 $ok／${uris.size} 個", ok = ok == uris.size)
            runOnUiThread { fmRefresh() }
        }
    }

    private fun fmInput(title: String, init: String, done: (String) -> Unit) {
        val e = android.widget.EditText(this).apply { setText(init); setSelection(init.length) }
        AlertDialog.Builder(this).setTitle(title).setView(e)
            .setPositiveButton("確定") { _, _ -> e.text.toString().trim().takeIf { it.isNotEmpty() && !it.contains('/') }?.let(done) }
            .setNegativeButton("取消", null).show()
    }

    private fun fmShell(cmd: String, okMsg: String) {
        io.execute {
            val out = try { adb.shell("$cmd 2>&1; echo __RC=\$?") } catch (e: Exception) { ErrorLog.w(e); "__RC=1 ${e.message}" }
            val rc = Regex("__RC=(\\d+)").find(out)?.groupValues?.get(1)?.toIntOrNull() ?: 1
            val msg = out.substringBefore("__RC=").trim()
            if (rc == 0) log(okMsg) else log("❌ 失敗：${msg.ifEmpty { rc.toString() }}")
            runOnUiThread { fmRefresh() }
        }
    }

    private fun fmMkdir() = fmInput("新資料夾名稱", "") { n -> fmShell("mkdir -p ${sq(fmJoin(n))}", "📁 已建立 ${fmJoin(n)}") }

    private fun fmRename(it: FmItem) = fmInput("重新命名", it.name) { n ->
        if (n != it.name) fmShell("mv ${sq(fmJoin(it.name))} ${sq(fmJoin(n))}", "✏️ ${it.name} → $n")
    }

    private fun fmDelete(it: FmItem) {
        AlertDialog.Builder(this).setTitle("刪除")
            .setMessage("確定要刪除對方手機上的「${it.name}」嗎？" + (if (it.dir) "\n資料夾裡的檔案會一起刪除。" else "") + "\n刪了救不回來。")
            .setPositiveButton("刪除") { _, _ -> fmShell("rm -rf ${sq(fmJoin(it.name))}", "🗑️ 已刪除 ${it.name}") }
            .setNegativeButton("取消", null).show()
    }

    private fun saveText(prefix: String, text: String) {
        try {
            val name = prefix + "_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date()) + ".txt"
            val values = ContentValues().apply {
                put(MediaStore.Downloads.DISPLAY_NAME, name)
                put(MediaStore.Downloads.MIME_TYPE, "text/plain")
                put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FlasherTool")
            }
            val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: return
            contentResolver.openOutputStream(uri)!!.use { it.write(text.toByteArray(Charsets.UTF_8)) }
            toast("已存到 下載/FlasherTool/$name")
        } catch (e: Exception) { ErrorLog.w(e); toast("存檔失敗：${e.message}") }
    }

    // ------------------------------------------------------------------ 螢幕錄影
    private lateinit var recBtn: MaterialButton
    @Volatile private var recording = false

    private fun toggleRecord() {
        if (recording) {
            recBtn.isEnabled = false
            bg.execute { try { adb.shell("pkill -INT screenrecord") } catch (err: Exception) { ErrorLog.d(err) } }
            return
        }
        if (!requireConn()) return
        recording = true
        recBtn.text = "⏹ 停止錄影並存檔"
        val remote = "/sdcard/Download/flasher_rec.mp4"
        log("🎬 開始錄影（對方手機）…")
        bg.execute {
            try {
                setProgress("🎬 錄影中（按「停止錄影」結束）", 0, 0)
                adb.shell("rm -f $remote; screenrecord --time-limit 180 $remote")
                Thread.sleep(800)   // 等檔案寫完
                val size = adb.shell("stat -c %s $remote").trim().toLongOrNull() ?: 0L
                if (size <= 0) throw java.io.IOException("對方沒有產生錄影檔（部分機型不支援 screenrecord）")
                val name = "record_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date()) + ".mp4"
                val values = ContentValues().apply {
                    put(MediaStore.Downloads.DISPLAY_NAME, name)
                    put(MediaStore.Downloads.MIME_TYPE, "video/mp4")
                    put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FlasherTool")
                }
                val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw java.io.IOException("無法建立檔案")
                contentResolver.openOutputStream(uri)!!.use { o -> adb.execTo("cat $remote", o) { d -> setProgress("拉回錄影 $name", d, size) } }
                adb.shell("rm -f $remote")
                progFinish("✅ 錄影已存到 下載/FlasherTool/$name", bytes = size)
                main.post {
                    AlertDialog.Builder(this).setTitle("🎬 錄影完成").setMessage("下載/FlasherTool/$name（${mb(size)}）")
                        .setPositiveButton("分享") { _, _ -> share(uri, "video/mp4") }
                        .setNegativeButton("好", null).show()
                }
            } catch (e: Exception) {
                ErrorLog.w(e)
                progFinish("❌ 錄影失敗", ok = false)
                log("❌ 錄影失敗：${e.message}")
            }
            recording = false
            main.post { recBtn.isEnabled = true; recBtn.text = "🎬 開始錄影（最長 3 分鐘）" }
        }
    }

    // ------------------------------------------------------------------ 刷機紀錄
    private fun addHistory(action: String, detail: String, ok: Boolean) {
        synchronized(this) {
            val arr = try { org.json.JSONArray(prefs.getString("history", "[]")) } catch (err: Exception) { ErrorLog.d(err); org.json.JSONArray() }
            arr.put(org.json.JSONObject().put("t", System.currentTimeMillis()).put("a", action).put("d", detail)
                .put("ok", ok).put("dev", connectedHost ?: prefs.getString("last_device", "") ?: ""))
            val keep = org.json.JSONArray()
            for (i in maxOf(0, arr.length() - 300) until arr.length()) keep.put(arr.get(i))
            prefs.edit().putString("history", keep.toString()).apply()
        }
    }

    private fun showHistory() {
        val arr = try { org.json.JSONArray(prefs.getString("history", "[]")) } catch (err: Exception) { ErrorLog.d(err); org.json.JSONArray() }
        val df = SimpleDateFormat("yyyy/MM/dd HH:mm", Locale.US)
        val text = (arr.length() - 1 downTo 0).joinToString("\n\n") { i ->
            val o = arr.getJSONObject(i)
            (if (o.optBoolean("ok")) "✅ " else "❌ ") + df.format(Date(o.optLong("t"))) + "　" + o.optString("a") +
                    o.optString("dev").takeIf { it.isNotEmpty() }?.let { "（$it）" }.orEmpty() + "\n" + o.optString("d")
        }.ifEmpty { "還沒有紀錄。刷入鏡像、Sideload、備份、提取、修補、安裝 APK 都會記在這裡。" }
        val tv = TextView(this).apply { this.text = text; setTextIsSelectable(true); textSize = 13f * fontScale; setPadding(dp(20), dp(12), dp(20), dp(12)) }
        AlertDialog.Builder(this).setTitle("🕘 刷機紀錄（${arr.length()} 筆）").setView(ScrollView(this).apply { addView(tv) })
            .setPositiveButton("關閉", null)
            .setNegativeButton("匯出／匯入") { _, _ ->
                AlertDialog.Builder(this).setTitle("刷機紀錄").setItems(arrayOf("📤 匯出到「下載/FlasherTool」", "📥 從檔案匯入（合併，不會重複）")) { _, w ->
                    if (w == 0) exportHistory() else importHistory()
                }.show()
            }
            .setNeutralButton("清除") { _, _ ->
                AlertDialog.Builder(this).setTitle("清除全部紀錄？").setPositiveButton("清除") { _, _ -> prefs.edit().remove("history").apply(); toast("已清除") }
                    .setNegativeButton("取消", null).show()
            }.show()
    }

    /** 錯誤日誌：App 內部被略過或沒被抓到的錯誤，刷機失敗找原因、回報問題時用 */
    private fun showErrorLog() {
        val text = ErrorLog.read().ifBlank { "目前沒有錯誤紀錄。\n\nApp 內部被略過或沒被抓到的錯誤會記在這裡，刷機失敗找原因時可以看，也可以分享給開發者。" }
        val tv = TextView(this).apply {
            this.text = text; setTextIsSelectable(true); textSize = 11f * fontScale
            typeface = android.graphics.Typeface.MONOSPACE; setPadding(dp(16), dp(12), dp(16), dp(12))
        }
        val sv = ScrollView(this).apply { addView(tv) }
        sv.post { sv.fullScroll(View.FOCUS_DOWN) }  // 最新的在最下面
        AlertDialog.Builder(this).setTitle("🧾 錯誤日誌").setView(sv)
            .setPositiveButton("關閉", null)
            .setNegativeButton("分享") { _, _ -> shareErrorLog() }
            .setNeutralButton("清除") { _, _ ->
                AlertDialog.Builder(this).setTitle("清除錯誤日誌？").setPositiveButton("清除") { _, _ -> ErrorLog.clear(); toast("已清除") }
                    .setNegativeButton("取消", null).show()
            }.show()
    }

    private fun shareErrorLog() {
        try {
            val text = ErrorLog.read(Int.MAX_VALUE)
            if (text.isBlank()) return toast("目前沒有錯誤紀錄")
            val dir = File(cacheDir, "logs").apply { mkdirs() }
            val name = "flasher_error_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date()) + ".txt"
            dir.listFiles()?.forEach { it.delete() }
            val f = File(dir, name).apply { writeText("刷機小幫手 v${BuildConfigCompat.versionName(this@MainActivity)}\n" + text) }
            share(FileProvider.getUriForFile(this, "$packageName.files", f), "text/plain")
        } catch (e: Exception) {
            ErrorLog.w(e)
            toast("分享失敗：${e.message}")
        }
    }

    private fun exportHistory() {
        try {
            val name = "history_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date()) + ".json"
            val out = newDownload("FlasherTool", name)
            contentResolver.openOutputStream(out)!!.use { it.write((prefs.getString("history", "[]") ?: "[]").toByteArray(Charsets.UTF_8)) }
            toast("已匯出：下載/FlasherTool/$name")
        } catch (e: Exception) { ErrorLog.w(e); toast("匯出失敗：${e.message}") }
    }

    private fun importHistory() {
        pickAction = { uri ->
            try {
                val incoming = org.json.JSONArray(contentResolver.openInputStream(uri)!!.use { String(it.readBytes(), Charsets.UTF_8) })
                synchronized(this) {
                    val cur = try { org.json.JSONArray(prefs.getString("history", "[]")) } catch (err: Exception) { ErrorLog.d(err); org.json.JSONArray() }
                    val seen = HashSet<String>()
                    val all = ArrayList<org.json.JSONObject>()
                    for (arr in listOf(cur, incoming)) for (i in 0 until arr.length()) {
                        val o = arr.getJSONObject(i)
                        if (seen.add(o.optLong("t").toString() + "|" + o.optString("a") + "|" + o.optString("d"))) all += o
                    }
                    all.sortBy { it.optLong("t") }
                    val keep = org.json.JSONArray()
                    all.takeLast(300).forEach { keep.put(it) }
                    prefs.edit().putString("history", keep.toString()).apply()
                    toast("已匯入，共 ${keep.length()} 筆")
                }
            } catch (e: Exception) { ErrorLog.w(e); toast("匯入失敗：不是刷機紀錄檔（${e.message}）") }
        }
        picker.launch(arrayOf("application/json", "*/*"))
    }

    // ------------------------------------------------------------------ 電量檢查
    private fun ownBattery(): Pair<Int, Boolean> {
        val b = registerReceiver(null, android.content.IntentFilter(Intent.ACTION_BATTERY_CHANGED))
        val level = b?.getIntExtra(android.os.BatteryManager.EXTRA_LEVEL, -1) ?: -1
        val scale = b?.getIntExtra(android.os.BatteryManager.EXTRA_SCALE, 100) ?: 100
        val plugged = (b?.getIntExtra(android.os.BatteryManager.EXTRA_PLUGGED, 0) ?: 0) != 0
        return (if (level >= 0) level * 100 / scale.coerceAtLeast(1) else -1) to plugged
    }

    /** 對方電量（%）；Fastboot 讀 battery-level，沒有就用電壓估算；Sideload 模式讀不到回傳 null */
    private fun targetBattery(): Int? = try {
        val fb = fastboot
        when {
            fb != null -> fb.getvar("battery-level").filter { it.isDigit() }.toIntOrNull()
                ?: fb.getvar("battery-voltage").filter { it.isDigit() }.toIntOrNull()?.let { mv ->
                    val v = if (mv > 100000) mv / 1000 else mv   // 有些回傳 µV
                    ((v - 3400) * 100 / 800).coerceIn(0, 100)
                }
            connectedHost != null && adb.isConnected && !inSideloadMode() ->
                adb.shell("cat /sys/class/power_supply/battery/capacity 2>/dev/null || dumpsys battery | grep level")
                    .let { Regex("(\\d+)").find(it)?.groupValues?.get(1)?.toIntOrNull() }
            else -> null
        }
    } catch (err: Exception) { ErrorLog.d(err); null }

    /** 刷機前檢查兩支手機電量，低於 30% 就警告 */
    private fun batteryCheck(then: () -> Unit) {
        io.execute {
            val warn = mutableListOf<String>()
            val (own, plugged) = ownBattery()
            if (own in 0..29 && !plugged) warn += "📱 這支手機電量只有 $own%"
            val t = targetBattery()
            if (t != null && t < 30) warn += "📱 對方手機電量只有 $t%"
            if (t != null || own >= 0) log("🔋 電量：這支 ${if (own >= 0) "$own%" else "—"}${if (plugged) "（充電中）" else ""}、對方 ${t?.let { "$it%" } ?: "讀不到"}")
            main.post {
                if (warn.isEmpty()) then()
                else AlertDialog.Builder(this).setTitle("⚠️ 電量不足")
                    .setMessage(warn.joinToString("\n") + "\n\n刷到一半沒電可能讓對方無法開機，建議兩支都充到 30% 以上再刷。")
                    .setPositiveButton("仍要繼續") { _, _ -> then() }
                    .setNegativeButton("取消", null).show()
            }
        }
    }

    private fun askBlocking(title: String, msg: String, ok: String = "繼續", cancel: String = "取消"): Boolean {
        val latch = java.util.concurrent.CountDownLatch(1)
        var answer = false
        main.post {
            AlertDialog.Builder(this).setTitle(title).setMessage(msg).setCancelable(false)
                .setPositiveButton(ok) { _, _ -> answer = true; latch.countDown() }
                .setNegativeButton(cancel) { _, _ -> latch.countDown() }
                .show()
        }
        latch.await()
        return answer
    }

    // ------------------------------------------------------------------ 刷機（Fastboot／Sideload）
    private val flashParts = arrayOf(
        "boot", "init_boot", "vendor_boot", "dtbo", "vbmeta", "vbmeta_system", "vbmeta_vendor", "recovery",
        "system", "system_ext", "vendor", "product", "odm", "vendor_dlkm", "system_dlkm", "super", "自訂分割區名稱…",
    )

    private fun buildFlashPage(): View {
        val col = column()
        col.addView(card {
            addView(TextView(this@MainActivity).apply { text = "👉 ② 選檔　③ 刷入"; setTextColor(fg); textSize = 16f; setTypeface(typeface, Typeface.BOLD) })
            addView(hint("只刷一個檔：用下面紅色「💾 刷入鏡像」，選分割區和檔案，刷入前會再確認。整包換 ROM：用紫色「🚀 一鍵流程」。\n顏色：紅＝會寫入對方手機、藍／灰＝安全。"))
            addView(button("📥 從手機提取目前 boot.img（需 Root）", "#475569") { extractCurrentBoot() })
            addView(button("🛟 一直重開？看救援方法", "#B45309") { showRescueHelp() })
        })
        col.addView(hint("刷機要用 OTG 線連接（Bootloader／Recovery 模式沒有 Wi-Fi）。先在「連線」頁按「🔌 用 USB 線連接」。"))

        col.addView(section("🚀 一鍵完整刷機流程"))
        col.addView(hint("依序：刷前置鏡像（Fastboot）→ 重開到 Recovery → Sideload ROM → Sideload Root（可選）→ 開機。每一步需要你在對方手機上操作時會跳出提示。"))
        col.addView(button("🚀 開始一鍵流程", "#7C3AED") { startOneClick() })

        col.addView(section("⚡ Fastboot（Bootloader／Fastbootd 模式）"))
        col.addView(card {
            fbInfo = TextView(this@MainActivity).apply { setTextColor(fg); textSize = 14f; text = "尚未連上 Fastboot 裝置" }
            addView(fbInfo)
            addView(button("🔄 讀取資訊", "#475569") { io.execute { readFastbootInfo() } })
        })
        col.addView(button("💾 刷入鏡像（選分割區）", "#DC2626") { pickFlash() })
        col.addView(hint("或直接按分割區：選好檔案後確認就刷入，不用再選分割區。"))
        col.addView(LinearLayout(this).apply {
            orientation = LinearLayout.HORIZONTAL
            for (part in listOf("boot", "init_boot", "vendor_boot", "dtbo", "recovery")) {
                addView(smallButton("⚡ $part") { pickFlashPart(part) },
                    LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f).apply { setMargins(2, 0, 2, 0) })
            }
        })
        col.addView(button("📂 一次刷多個鏡像（依檔名自動對應分割區）", "#B91C1C") { pickFlashMany() })
        col.addView(hint("system／vendor／product 等動態分割區要在 Fastbootd 模式刷；超過單次上限的大檔會自動分段傳送。"))
        col.addView(button("♻️ 從備份還原（選「🧰 工具 → 備份」存的 .img）", "#0F766E") { pickRestore() })
        col.addView(hint("刷壞開不了機時：讓對方進 Bootloader，選備份資料夾（下載/FlasherTool/backup_日期）裡的檔案，會依檔名刷回原本的分割區（含 _a／_b 槽位）。"))
        col.addView(row(
            button("切到 A 槽", "#3B82F6") { fbSimple("set_active:a", "切換到 A 槽") },
            button("切到 B 槽", "#3B82F6") { fbSimple("set_active:b", "切換到 B 槽") },
        ))
        col.addView(row(
            button("重開到系統", "#10B981") { fbSimple("reboot", "重新啟動到系統", closeAfter = true) },
            button("Bootloader", "#6B7280") { fbSimple("reboot-bootloader", "重新啟動到 Bootloader", closeAfter = true) },
        ))
        col.addView(row(
            button("Recovery", "#6B7280") { fbSimple("reboot-recovery", "重新啟動到 Recovery", closeAfter = true) },
            button("Fastbootd", "#6B7280") { fbSimple("reboot-fastboot", "重新啟動到 Fastbootd", closeAfter = true) },
        ))
        col.addView(button("🔓 解鎖 Bootloader（會清除對方所有資料）", "#991B1B") { unlockBootloader() })

        col.addView(section("📦 Sideload（Recovery 的 Apply update from ADB）"))
        col.addView(hint("對方手機進 Recovery → 選「Apply update from ADB」（或用「🧰 工具 → Sideload 模式」），再用 USB 線連接。"))
        col.addView(button("📦 Sideload 刷入 ROM", "#7C3AED") { pickSideload("ROM") })
        col.addView(row(
            button("🧩 Sideload 刷入 Root zip", "#0D9488") { pickSideload("Root（Magisk／KSU）") },
            button("⬇️ 下載 Root App", "#0F766E") { chooseRootApp() },
        ))
        col.addView(button("📂 已下載的 Root App（安裝／傳到對方手機）", "#115E59") { showRootFiles() })
        col.addView(hint("可下載 Magisk、KernelSU、KernelSU Next、APatch 的最新版 APK，再用 ADB 直接安裝到對方手機，或傳到對方的「下載」資料夾。Magisk 的 APK 也可以直接當 zip 用 Sideload 刷入。"))

        col.addView(section("🩹 Root 修補（不用電腦）"))
        col.addView(button("📤 從 ROM 提取 boot／init_boot", "#9333EA") { extractFromRom() })
        col.addView(button("🩹 用對方的 Magisk 修補並刷入", "#C2410C") { magiskPatch() })
        col.addView(hint("流程：提取 ROM 裡的 boot（A/B 機型從 payload.bin，非 A/B 機型直接取 zip 裡的 boot.img；Android 13 以後出廠的機型用 init_boot）→ 推到對方手機用 Magisk 修補 → 自動拉回 → 重開到 Bootloader 刷入。對方要開機進系統，修補後刷入需要 OTG 線。"))
        return scroll(col)
    }

    // ------------------------------------------------------------------ 進度與速度
    private var progTask = ""
    private var progStart = 0L
    private var progLastDone = 0L
    private var progLastUi = 0L
    private var progToken = 0
    private val progSamples = ArrayDeque<Pair<Long, Long>>()   // (時間, 已完成位元組)，算最近 3 秒的速度

    private fun mb(b: Long) = if (b >= 1L shl 30) "%.2f GB".format(b / 1073741824.0) else "%.1f MB".format(b / 1048576.0)

    private fun dur(ms: Long): String {
        val s = ms / 1000
        return if (s >= 3600) "%d:%02d:%02d".format(s / 3600, s / 60 % 60, s % 60) else "%d:%02d".format(s / 60, s % 60)
    }

    /** 更新進度：task 是工作名稱（換工作就重新計時）；total 0 代表不知道總量 */
    private fun setProgress(task: String, done: Long, total: Long) {
        val now = System.currentTimeMillis()
        synchronized(progSamples) {
            if (task != progTask || done < progLastDone) {
                progTask = task; progStart = now; progSamples.clear(); progLastUi = 0
            }
            progLastDone = done
            progSamples.addLast(now to done)
            while (progSamples.size > 2 && now - progSamples.first().first > 3000) progSamples.removeFirst()
            if (now - progLastUi < 250 && done != total) return
            progLastUi = now
        }
        val first = synchronized(progSamples) { progSamples.first() }
        val dt = now - first.first
        val speed = if (dt > 300) (done - first.second) * 1000.0 / dt else if (now > progStart) done * 1000.0 / (now - progStart) else 0.0
        val elapsed = now - progStart
        val parts = mutableListOf<String>()
        if (total > 0) parts += "%.1f%%".format(done * 100.0 / total)
        if (done > 0 || total > 0) parts += if (total > 0) "${mb(done)} / ${mb(total)}" else mb(done)
        val line1 = parts.joinToString("　")
        val line2 = mutableListOf<String>()
        if (done > 0 && speed > 0) line2 += "⚡ ${mb(speed.toLong())}/s"
        line2 += "⏱ 已用 ${dur(elapsed)}"
        if (total > 0 && speed > 1 && done < total) line2 += "剩餘 ${dur(((total - done) / speed * 1000).toLong())}"
        val pct = if (total > 0) (done * 100 / total).toInt() else -1
        FlashService.update(this, task, listOf(line1, line2.joinToString("　")).filter { it.isNotEmpty() }.joinToString("\n"), pct)
        val token = ++progToken
        main.post {
            busyStart()
            if (token != progToken) return@post
            progPanel.visibility = View.VISIBLE
            progTitle.setTextColor(fg)
            progTitle.text = "⏳ $task"
            progBar.isIndeterminate = total <= 0
            if (total > 0) progBar.progress = (done * 1000 / total).toInt()
            progDetail.text = listOf(line1, line2.joinToString("　")).filter { it.isNotEmpty() }.joinToString("\n")
        }
    }

    /** 工作結束：顯示總用時與平均速度，成功的 15 秒後自動收起 */
    private fun progFinish(text: String, ok: Boolean = true, bytes: Long = progLastDone) {
        val elapsed = System.currentTimeMillis() - progStart
        val detail = if (ok && bytes > 0 && progStart > 0)
            "共 ${mb(bytes)}　⏱ 用時 ${dur(elapsed)}　平均 ${mb((bytes * 1000.0 / elapsed.coerceAtLeast(1)).toLong())}/s" else ""
        val token = ++progToken
        synchronized(progSamples) { progTask = ""; progLastDone = 0 }
        if (elapsed > 3000 && progStart > 0) {
            vibrate(ok)
            if (!resumed) FlashService.done(this, text, detail.ifEmpty { "點一下回到刷機小幫手" })
        }
        main.post {
            busyEnd()
            if (token != progToken) return@post
            progPanel.visibility = View.VISIBLE
            progBar.isIndeterminate = false
            progBar.progress = if (ok) 1000 else progBar.progress
            progTitle.text = text
            progTitle.setTextColor(Color.parseColor(if (ok) "#16A34A" else "#DC2626"))
            progDetail.text = detail
            main.postDelayed({ if (token == progToken) progPanel.visibility = View.GONE }, if (ok) 15_000 else 30_000)
        }
    }

    // ------------------------------------------------------------------ 執行中：螢幕常亮、前景服務、完成提醒
    private var busy = false
    private var resumed = false

    override fun onResume() {
        super.onResume()
        resumed = true
        // 剛去設定頁允許「安裝未知應用程式」回來：自動接著下載更新，不用再按一次
        val rel = pendingUpdate ?: return
        pendingUpdate = null
        if (packageManager.canRequestPackageInstalls()) downloadUpdate(rel)
    }
    override fun onPause() { super.onPause(); resumed = false }

    private fun busyStart() {
        if (busy) return
        busy = true
        window.addFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        if (Build.VERSION.SDK_INT >= 33 && !prefs.getBoolean("asked_notify", false) &&
            checkSelfPermission(android.Manifest.permission.POST_NOTIFICATIONS) != android.content.pm.PackageManager.PERMISSION_GRANTED) {
            prefs.edit().putBoolean("asked_notify", true).apply()
            requestPermissions(arrayOf(android.Manifest.permission.POST_NOTIFICATIONS), 7)
        }
    }

    private fun busyEnd() {
        if (!busy) return
        busy = false
        window.clearFlags(android.view.WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON)
        FlashService.stop(this)
    }

    private fun vibrate(ok: Boolean) {
        try {
            val v = if (Build.VERSION.SDK_INT >= 31) getSystemService(android.os.VibratorManager::class.java).defaultVibrator
            else @Suppress("DEPRECATION") getSystemService(Context.VIBRATOR_SERVICE) as android.os.Vibrator
            val pattern = if (ok) longArrayOf(0, 120, 100, 120) else longArrayOf(0, 500, 200, 500, 200, 500)
            v.vibrate(android.os.VibrationEffect.createWaveform(pattern, -1))
        } catch (err: Exception) { ErrorLog.d(err) }
    }

    private fun progHide() {
        val token = ++progToken
        synchronized(progSamples) { progTask = "" }
        main.post { busyEnd(); if (token == progToken) progPanel.visibility = View.GONE }
    }

    private var fbProduct = ""
    private var fbUnlocked = ""

    /** 確認視窗用：「（機型 X · Bootloader 已解鎖）」；還沒讀過 Fastboot 資訊回傳空字串 */
    private fun fastbootSummary(): String {
        if (fastboot == null || (fbProduct.isEmpty() && fbUnlocked.isEmpty())) return ""
        val bl = when (fbUnlocked) { "yes" -> "Bootloader 已解鎖"; "no" -> "⚠️ Bootloader 已鎖定"; else -> "Bootloader 狀態不明" }
        return "\n機型：${fbProduct.ifEmpty { "—" }} · $bl"
    }

    private fun readFastbootInfo() {
        val fb = fastboot ?: run {
            main.post { fbInfo.text = "尚未連上 Fastboot 裝置：對方重開到 Bootloader 後，在「連線」頁按「🔌 用 USB 線連接」" }
            return
        }
        try {
            val product = fb.getvar("product")
            val slot = fb.getvar("current-slot")
            val unlocked = fb.getvar("unlocked")
            val userspace = fb.getvar("is-userspace")
            val maxDl = Fastboot.parseNum(fb.getvar("max-download-size"))
            fbProduct = product; fbUnlocked = unlocked
            val bl = when (unlocked) { "yes" -> "🔓 已解鎖"; "no" -> "🔒 已鎖定"; else -> "—" }
            val mode = if (userspace == "yes") "Fastbootd" else "Bootloader"
            val text = "機型：${product.ifEmpty { "—" }}　模式：$mode\n槽位：${slot.uppercase().ifEmpty { "—" }}　Bootloader：$bl\n" +
                    "單次可傳：${if (maxDl > 0) "${maxDl / 1048576} MB" else "—"}"
            main.post { fbInfo.text = text }
            rememberDevice(product)
            log("⚡ Fastboot：$product · $mode · 槽位 ${slot.ifEmpty { "—" }} · $bl")
            if (unlocked == "no") log("💡 Bootloader 已鎖定，刷入鏡像會被拒絕（Flashing is not allowed in Lock State）")
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("❌ 讀取 Fastboot 資訊失敗：${e.message}")
            if (usbBulk?.isOpen != true) { closeUsb(); connectedHost = null; main.post { updateStatus() } }
        }
    }

    private fun requireFastboot(): Fastboot? {
        val fb = fastboot
        if (fb == null) toast("請先讓對方進 Bootloader（Fastboot）模式，並在「連線」頁按「🔌 用 USB 線連接」")
        return fb
    }

    private fun fbSimple(cmd: String, label: String, closeAfter: Boolean = false) {
        val fb = requireFastboot() ?: return
        AlertDialog.Builder(this).setTitle(label).setMessage("確定要執行「$label」嗎？")
            .setPositiveButton("確定") { _, _ ->
                log("❯ fastboot $cmd")
                io.execute {
                    try {
                        val r = fb.command(cmd, { log("  $it") })
                        log("✅ $label 完成" + (if (r.isNotBlank()) "：$r" else ""))
                        if (closeAfter) {
                            closeUsb(); connectedHost = null
                            log("🔁 對方重新啟動中，USB 連線已中斷；進入新模式後再按一次「🔌 用 USB 線連接」")
                            main.post { updateStatus(); fbInfo.text = "尚未連上 Fastboot 裝置" }
                        } else readFastbootInfo()
                    } catch (e: Exception) {
                        ErrorLog.w(e)
                        log("❌ $label 失敗：${e.message}")
                    }
                }
            }.setNegativeButton("取消", null).show()
    }

    private fun unlockBootloader() {
        val fb = requireFastboot() ?: return
        AlertDialog.Builder(this).setTitle("⚠️ 解鎖 Bootloader")
            .setMessage("解鎖會清除對方手機的所有資料（照片、App、帳號），而且部分品牌會失去保固。\n\n" +
                    "解鎖前對方手機要先在「開發人員選項」開啟「OEM 解鎖」。小米／Redmi／POCO 要用官方解鎖工具，這裡無法解鎖。\n\n確定要解鎖嗎？")
            .setPositiveButton("我了解，繼續") { _, _ ->
                AlertDialog.Builder(this).setTitle("最後確認")
                    .setMessage("送出後請看對方手機，用音量鍵選「Unlock the bootloader」，再按電源鍵確認。")
                    .setPositiveButton("送出解鎖指令") { _, _ ->
                        io.execute {
                            try {
                                log("❯ fastboot flashing unlock")
                                try {
                                    fb.command("flashing unlock", { log("  $it") }, 120_000)
                                } catch (e: FastbootException) {
                                    if (e.message?.contains("unknown", true) == true) {
                                        log("❯ fastboot oem unlock（舊機型）")
                                        fb.command("oem unlock", { log("  $it") }, 120_000)
                                    } else throw e
                                }
                                log("✅ 已送出解鎖指令，請在對方手機上確認；完成後手機會清除資料並重開")
                            } catch (e: Exception) {
                                ErrorLog.w(e)
                                log("❌ 解鎖失敗：${e.message}\n  請確認已開啟「OEM 解鎖」，或這個品牌需要官方解鎖工具")
                            }
                        }
                    }.setNegativeButton("取消", null).show()
            }.setNegativeButton("取消", null).show()
    }

    private fun pickFlash() {
        requireFastboot() ?: return
        AlertDialog.Builder(this).setTitle("要刷入哪個分割區？").setItems(flashParts) { _, w ->
            if (w == flashParts.size - 1) {
                val e = edit("分割區名稱，例如 modem", InputType.TYPE_CLASS_TEXT)
                AlertDialog.Builder(this).setTitle("自訂分割區").setView(e)
                    .setPositiveButton("選擇檔案") { _, _ ->
                        val part = e.text.toString().trim()
                        if (part.isNotEmpty()) { pickAction = { uri -> confirmFlash(listOf(part to uri)) }; picker.launch(arrayOf("*/*")) }
                    }.setNegativeButton("取消", null).show()
            } else {
                val part = flashParts[w]
                pickAction = { uri -> confirmFlash(listOf(part to uri)) }
                picker.launch(arrayOf("*/*"))
            }
        }.show()
    }

    /** 直接指定分割區：選好檔案就進確認畫面 */
    private fun pickFlashPart(part: String) {
        requireFastboot() ?: return
        pickAction = { uri -> confirmFlash(listOf(part to uri)) }
        picker.launch(arrayOf("*/*"))
    }

    private val multiPicker = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        if (uris.isNullOrEmpty()) return@registerForActivityResult
        val items = mutableListOf<Pair<String, android.net.Uri>>()
        val skipped = mutableListOf<String>()
        for (u in uris) {
            val part = partFromName(uriName(u))
            if (part != null) items += part to u else skipped += uriName(u)
        }
        if (skipped.isNotEmpty()) log("💡 看不出要刷哪個分割區，已略過：${skipped.joinToString("、")}")
        if (items.isEmpty()) toast("沒有可以對應分割區的 .img 檔") else confirmFlash(items)
    }

    /** 依檔名判斷分割區：boot.img → boot、magisk_patched-xxx.img → boot（需要確認）、vendor_boot_a.img → vendor_boot */
    private fun partFromName(name: String): String? {
        val n = name.lowercase()
        if (!n.endsWith(".img")) return null
        var base = n.removeSuffix(".img").removeSuffix("_a").removeSuffix("_b")
        if (base.startsWith("magisk_patched") || base.startsWith("kernelsu") || base.startsWith("apatch")) return null
        base = base.replace('-', '_')
        return flashParts.dropLast(1).firstOrNull { it == base }
    }

    // ------------------------------------------------------------------ 從備份還原
    private val restorePicker = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        if (uris.isNullOrEmpty()) return@registerForActivityResult
        val items = mutableListOf<Pair<String, android.net.Uri>>()
        val skipped = mutableListOf<String>()
        for (u in uris) {
            val part = restorePart(uriName(u))
            if (part != null) items += part to u else skipped += uriName(u)
        }
        if (skipped.isNotEmpty()) log("💡 不是備份的分割區鏡像，已略過：${skipped.joinToString("、")}")
        if (items.isEmpty()) { toast("沒有可以還原的 .img 檔"); return@registerForActivityResult }
        val lines = items.joinToString("\n") { (p, u) -> "  • $p ← ${uriName(u)}（${"%.1f".format(uriSize(u) / 1048576.0)} MB）" }
        val sensitive = items.map { it.first.substringBefore("_a").substringBefore("_b") }
            .filter { it in setOf("persist", "modem", "efs", "efs1", "efs2", "fsg", "modemst1", "modemst2", "nvdata", "nvram", "sec_efs") }
        AlertDialog.Builder(this).setTitle("♻️ 從備份還原")
            .setMessage("即將把備份刷回對方手機：\n\n$lines\n\n" +
                    "會刷到檔名上的分割區（例如 boot_a 就刷 A 槽的 boot），不管目前是哪個槽位。\n" +
                    (if (sensitive.isNotEmpty()) "\n⚠️ ${sensitive.joinToString("、")} 存有基頻／IMEI／校正資料，只能刷回「同一支手機」自己的備份，刷別支手機的會讓網路或感測器失效。\n" else "") +
                    "\n目標：$connectedHost")
            .setPositiveButton("還原") { _, _ -> batteryCheck { io.execute { log("\n=== ♻️ 從備份還原 ==="); flashItems(items) } } }
            .setNegativeButton("取消", null).show()
    }

    /** 備份檔名 → 分割區：boot_a.img → boot_a、persist.img → persist */
    private fun restorePart(name: String): String? {
        val n = name.lowercase()
        if (!n.endsWith(".img")) return null
        val base = n.removeSuffix(".img").replace(Regex(" \\(\\d+\\)$"), "")  // 下載重複時系統會加「 (1)」
        return base.takeIf { Regex("^[a-z0-9_]{2,40}$").matches(it) && !it.startsWith("magisk_patched") }
    }

    private fun pickRestore() {
        requireFastboot() ?: return
        restorePicker.launch(arrayOf("*/*"))
    }

    private fun pickFlashMany() {
        requireFastboot() ?: return
        multiPicker.launch(arrayOf("*/*"))
    }

    private fun uriName(uri: android.net.Uri): String {
        contentResolver.query(uri, arrayOf(android.provider.OpenableColumns.DISPLAY_NAME), null, null, null)?.use {
            if (it.moveToFirst()) return it.getString(0) ?: "檔案"
        }
        return uri.lastPathSegment ?: "檔案"
    }

    private fun uriSize(uri: android.net.Uri): Long =
        contentResolver.openFileDescriptor(uri, "r")?.use { it.statSize } ?: -1L

    private fun confirmFlash(items: List<Pair<String, android.net.Uri>>) {
        val lines = items.joinToString("\n") { (p, u) -> "  • $p ← ${uriName(u)}（${uriSize(u) / 1048576} MB）" }
        items.forEach { (_, u) -> if (!uriName(u).lowercase().endsWith(".img")) log("💡 ${uriName(u)} 不是 .img，請確認是要刷的鏡像") }
        val patched = items.any { (_, u) -> uriName(u).lowercase().let { "patched" in it || "magisk" in it } }
        var warn = if (patched) "\n\n⚠️ 這是修補過的鏡像（Root 用）。若刷了之後一直重開，按「🛟 一直重開？看救援方法」可以刷回原廠。" else ""
        if (fastboot != null && fbUnlocked == "no") warn += "\n\n⛔ 對方 Bootloader 已鎖定，刷入會被拒絕（Flashing is not allowed in Lock State）。要先解鎖 Bootloader。"
        AlertDialog.Builder(this).setTitle("確認刷入")
            .setMessage("即將刷入對方手機：\n\n$lines\n\n刷錯檔案可能無法開機，確定嗎？$warn\n\n目標：$connectedHost${fastbootSummary()}")
            .setPositiveButton("刷入") { _, _ -> batteryCheck { io.execute { flashItems(items) } } }
            .setNegativeButton("取消", null).show()
    }

    /** 在 io 執行緒依序刷入，任何一個失敗就停止；回傳是否全部成功 */
    private fun flashItems(items: List<Pair<String, android.net.Uri>>): Boolean {
        val fb = fastboot ?: run { log("❌ 沒有連上 Fastboot 裝置"); return false }
        for ((i, pair) in items.withIndex()) {
            val (part, uri) = pair
            val name = uriName(uri)
            log("❯ fastboot flash $part $name（${i + 1}/${items.size}）")
            try {
                contentResolver.openFileDescriptor(uri, "r")!!.use { pfd ->
                    val ch = java.io.FileInputStream(pfd.fileDescriptor).channel
                    val size = pfd.statSize
                    val target = fb.flashImage(part, ch, size, { log("  $it") }) { done, total ->
                        setProgress("刷入 $part（${i + 1}/${items.size}）", done, total)
                    }
                    log("✅ 已刷入 $target ← $name")
                }
            } catch (e: Exception) {
                ErrorLog.w(e)
                log("❌ 刷入 $part 失敗：${e.message}")
                progFinish("❌ 刷入 $part 失敗", ok = false)
                addHistory("刷入鏡像", "$part ← $name：${e.message}", false)
                return false
            }
        }
        progFinish("✅ 全部刷入完成（${items.size} 個）")
        addHistory("刷入鏡像", items.joinToString("、") { "${it.first} ← ${uriName(it.second)}" }, true)
        log("🎉 ${items.size} 個鏡像全部刷入成功")
        log("💡 想確認有沒有寫對：開機進系統後（需 Root），用「🧰 工具 → 🔍 驗證分割區」比對")
        return true
    }

    private fun pickSideload(label: String) {
        if (fastboot != null) return toast("對方現在是 Fastboot 模式；Sideload 要在 Recovery 的「Apply update from ADB」畫面")
        if (connectedHost == null || !adb.isConnected) return toast("請先讓對方進入 Recovery 的 Sideload 畫面，並用 USB 線連接")
        pickAction = { uri ->
            if (label == "ROM") checkRom(uri) { confirmSideload(uri, label) } else confirmSideload(uri, label)
        }
        picker.launch(arrayOf("application/zip", "application/vnd.android.package-archive", "application/octet-stream", "*/*"))
    }

    private fun confirmSideload(uri: android.net.Uri, label: String) {
        val name = uriName(uri)
        val size = uriSize(uri)
        if (size <= 0) toast("讀不到檔案大小")
        else AlertDialog.Builder(this).setTitle("確認 Sideload $label")
            .setMessage("即將把\n\n  $name（${size / 1048576} MB）\n\n透過 Sideload 刷入對方手機。過程中不要拔線、兩支手機都要有足夠電量，確定嗎？")
            .setPositiveButton("開始") { _, _ -> batteryCheck { io.execute { sideloadUri(uri, label) } } }
            .setNegativeButton("取消", null).show()
    }

    // ------------------------------------------------------------------ ROM 檢查
    private fun rememberDevice(code: String) {
        val c = code.trim()
        if (c.isNotEmpty() && c != "—") prefs.edit().putString("last_device", c).apply()
    }

    /** 檢查 ROM：檔案壞掉就擋下；機型不符就警告，使用者確認後才呼叫 ok */
    private fun checkRom(uri: android.net.Uri, ok: () -> Unit) {
        val name = uriName(uri)
        log("🔎 檢查 ROM：$name")
        setProgress("檢查 ROM：$name", 0, 0)
        bg.execute {
            val info = try {
                contentResolver.openFileDescriptor(uri, "r")!!.use { pfd ->
                    java.io.FileInputStream(pfd.fileDescriptor).channel.let { ch -> RomCheck.read(ch, ch.size()) }
                }
            } catch (e: Exception) {
                ErrorLog.w(e)
                null.also { log("💡 無法檢查這個檔案（${e.message}），略過 ROM 檢查") }
            }
            main.post {
                progHide()
                if (info == null) { ok(); return@post }
                if (info.error != null) {
                    log("❌ ROM 檢查失敗：${info.error}")
                    AlertDialog.Builder(this).setTitle("❌ ROM 檔案有問題")
                        .setMessage("$name\n\n${info.error}\n\n請重新下載後再刷，刷入損壞的 ROM 可能讓對方無法開機。")
                        .setPositiveButton("好", null).show()
                    return@post
                }
                val summary = info.summary().ifEmpty { "（沒有機型資訊）" }
                log("📄 $summary")
                info.warnings.forEach { log("💡 $it") }
                val device = prefs.getString("last_device", null)
                val match = info.matches(device)
                val msgs = mutableListOf<String>()
                if (match == false) msgs += "⚠️ 這個 ROM 是給「${info.devices.joinToString("、")}」的，但對方手機是「$device」！\n刷錯機型的 ROM 很可能變磚。"
                if (match == null && info.devices.isNotEmpty())
                    msgs += "還不知道對方的機型代號（先用 ADB 或 Fastboot 連一次就會記住），請自行確認對方是「${info.devices.joinToString("、")}」。"
                msgs += info.warnings
                if (match == true) log("✅ 機型相符：$device")
                if (match == false) log("❌ 機型不符：ROM 給 ${info.devices.joinToString("、")}，對方是 $device")
                if (msgs.isEmpty() || (match == true && info.warnings.isEmpty())) { ok(); return@post }
                AlertDialog.Builder(this).setTitle(if (match == false) "⚠️ 機型不符" else "ROM 檢查")
                    .setMessage("$name\n$summary\n\n" + msgs.joinToString("\n\n"))
                    .setPositiveButton(if (match == false) "我確定，仍要刷" else "繼續") { _, _ -> ok() }
                    .setNegativeButton("取消", null).show()
            }
        }
    }

    private fun sideloadUri(uri: android.net.Uri, label: String): Boolean =
        sideloadRetry(uriName(uri), label) { contentResolver.openFileDescriptor(uri, "r")!! }

    private fun sideloadFile(f: File, label: String): Boolean =
        sideloadRetry(f.name, label) { android.os.ParcelFileDescriptor.open(f, android.os.ParcelFileDescriptor.MODE_READ_ONLY) }

    /** Sideload；傳送中斷（例如 OTG 線鬆動）時，請對方重新進入 Sideload 後自動重傳，最多再試 2 次 */
    private fun sideloadRetry(name: String, label: String, open: () -> android.os.ParcelFileDescriptor): Boolean {
        for (attempt in 0..2) {
            if (attempt > 0) {
                val usb = usbBulk != null || lastWasUsb
                try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
                closeUsb(); connectedHost = null; main.post { updateStatus() }
                if (!askBlocking("🔁 重新傳送（第 $attempt 次）",
                        "Sideload 中斷了。\n\n請檢查 OTG 線，在對方 Recovery 再選一次「Apply from ADB」，出現等待畫面後按「繼續」，會從頭重新傳送 $name。")) break
                if (usb) { if (!waitUsb(fastbootMode = false)) break }
                else if (!adb.isConnected) { log("❌ Wi-Fi 連線已中斷，請重新連線後再刷"); break }
            }
            val ok = open().use { sideloadPfd(it, name, label) }
            if (ok) return true
        }
        return false
    }

    private fun sideloadPfd(pfd: android.os.ParcelFileDescriptor, name: String, label: String): Boolean {
        val size = pfd.statSize
        log("❯ adb sideload $name（$label）")
        lastWasUsb = usbBulk != null
        return try {
            adb.sideload(pfd, size) { done ->
                setProgress("Sideload $label：$name", done, size)
            }
            progFinish("✅ Sideload $label 傳送完成", bytes = size)
            log("🎉 Sideload $label 傳送完成，請看對方手機 Recovery 的畫面確認安裝結果")
            addHistory("Sideload $label", name, true)
            true
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("❌ Sideload $label 失敗：${e.message}")
            progFinish("❌ Sideload $label 失敗", ok = false)
            addHistory("Sideload $label", "$name：${e.message}", false)
            false
        }
    }

    private var lastWasUsb = false

    // ------------------------------------------------------------------ 從 payload.bin 提取
    private fun newDownload(folder: String, name: String): android.net.Uri {
        val values = ContentValues().apply {
            put(MediaStore.Downloads.DISPLAY_NAME, name)
            put(MediaStore.Downloads.MIME_TYPE, "application/octet-stream")
            put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/" + folder)
        }
        return contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw java.io.IOException("無法在「下載」建立檔案")
    }

    /** 可提取的項目：A/B 機型從 payload.bin，非 A/B 機型（例如 K20 Pro）直接從 zip 裡的 .img */
    private class ExtractItem(val name: String, val size: Long, val ok: Boolean, val zipEntry: String? = null,
                              val incremental: Boolean = false, val note: String = "")

    private fun openChannel(uri: android.net.Uri, pfd: android.os.ParcelFileDescriptor): java.nio.channels.FileChannel {
        val ch = java.io.FileInputStream(pfd.fileDescriptor).channel
        val size = try { ch.size() } catch (err: Exception) { ErrorLog.d(err); 0L }
        if (size <= 0) throw java.io.IOException("這個檔案無法直接讀取（可能還在雲端或下載中）：請先完整下載到手機，再從「下載」資料夾選取")
        return ch
    }

    private fun listExtractable(ch: java.nio.channels.FileChannel): Pair<List<ExtractItem>, String> {
        val len = ch.size()
        val payloadErr = try {
            val p = Payload.open(ch, len)
            return p.partitions.map {
                ExtractItem(it.name, it.size, it.canExtract, incremental = it.isIncremental,
                    note = when { !it.canExtract -> "　⚠️ 不支援：${it.unsupported.joinToString("、")}"; it.isIncremental -> "　增量（需要舊版鏡像）"; else -> "" })
            } to (if (p.partitions.any { it.isIncremental }) "payload.bin（增量更新包）" else "payload.bin（A/B 機型）")
        } catch (e: java.io.IOException) { e }
        val zip = try { ChannelZip(ch, len) } catch (e: ZipFormatException) {
            throw java.io.IOException("不是 ROM zip 也不是 payload.bin（${e.message}）")
        }
        val imgs = zip.entries.values.filter { it.name.lowercase().endsWith(".img") && it.size > 0 && !it.name.endsWith("/") }
        if (imgs.isEmpty()) throw payloadErr
        return imgs.map { e ->
            val base = e.name.substringAfterLast('/').removeSuffix(".img").removeSuffix(".IMG")
            ExtractItem(base, e.size, true, e.name)
        }.sortedBy { it.name } to "zip 裡的鏡像檔（非 A/B 機型）"
    }

    private fun extractFromRom() {
        pickAction = { uri ->
            val rom = uriName(uri)
            setProgress("讀取 ROM：$rom", 0, 0)
            bg.execute {
                try {
                    val (items, kind) = contentResolver.openFileDescriptor(uri, "r")!!.use { pfd -> listExtractable(openChannel(uri, pfd)) }
                    progHide()
                    if (items.isEmpty()) { log("❌ $rom 裡沒有可提取的分割區"); return@execute }
                    log("📦 $rom：${items.size} 個鏡像，來源：$kind")
                    main.post {
                        val names = items.map { "${it.name}（${mb(it.size)}）" + it.note }.toTypedArray()
                        val pre = setOf("boot", "init_boot")
                        val checked = BooleanArray(items.size) { items[it].name in pre && items[it].ok }
                        AlertDialog.Builder(this).setTitle("要提取哪些分割區？")
                            .setMultiChoiceItems(names, checked) { _, w, c -> checked[w] = c }
                            .setPositiveButton("提取") { _, _ ->
                                val sel = items.filterIndexed { i, _ -> checked[i] && items[i].ok }
                                if (sel.isNotEmpty()) askOldImages(sel.filter { it.incremental }, mutableMapOf()) { olds -> bg.execute { doExtract(uri, rom, sel, olds) } }
                            }.setNegativeButton("取消", null).show()
                    }
                } catch (e: Exception) {
                    ErrorLog.w(e)
                    progFinish("❌ 讀取 ROM 失敗", ok = false)
                    log("❌ 無法提取 $rom（${mb(uriSize(uri))}）：${e.message}")
                }
            }
        }
        picker.launch(arrayOf("application/zip", "application/octet-stream", "*/*"))
    }

    /** 增量包：依序請使用者選每個分割區「更新前」的舊版鏡像 */
    private fun askOldImages(todo: List<ExtractItem>, got: MutableMap<String, android.net.Uri>, done: (Map<String, android.net.Uri>) -> Unit) {
        val next = todo.firstOrNull { it.name !in got } ?: return done(got)
        AlertDialog.Builder(this).setTitle("${next.name} 是增量更新")
            .setMessage("增量更新包只記錄「差異」，需要更新前手機上的 ${next.name}.img 才能還原出新版。\n\n請選擇舊版的 ${next.name}.img（例如「🧰 工具 → 備份」存的，或舊版完整包提取的）。")
            .setPositiveButton("選擇舊版鏡像") { _, _ ->
                pickAction = { u -> got[next.name] = u; askOldImages(todo, got, done) }
                picker.launch(arrayOf("*/*"))
            }.setNegativeButton("取消", null).show()
    }

    private fun doExtract(uri: android.net.Uri, rom: String, sel: List<ExtractItem>, olds: Map<String, android.net.Uri> = emptyMap()) {
        val folder = "FlasherTool/extract_" + rom.substringBeforeLast('.').take(40).replace(Regex("[^A-Za-z0-9._-]"), "_")
        log("\n=== 📤 從 ROM 提取 ===")
        var ok = 0
        var bytes = 0L
        val start = System.currentTimeMillis()
        try {
            contentResolver.openFileDescriptor(uri, "r")!!.use { pfd ->
                val ch = openChannel(uri, pfd)
                val payload = if (sel.any { it.zipEntry == null }) Payload.open(ch, ch.size()) else null
                val zip = if (sel.any { it.zipEntry != null }) ChannelZip(ch, ch.size()) else null
                for (item in sel) {
                    val name = item.name
                    val out = newDownload(folder, "$name.img")
                    try {
                        if (item.zipEntry != null) {
                            val e = zip!![item.zipEntry]!!
                            contentResolver.openOutputStream(out)!!.use { o ->
                                zip.openStream(e).use { input ->
                                    val buf = ByteArray(1 shl 20); var d = 0L
                                    while (true) { val n = input.read(buf); if (n < 0) break; o.write(buf, 0, n); d += n; setProgress("提取 $name.img", d, e.size) }
                                    if (d != e.size) throw java.io.IOException("大小不符（$d／${e.size}）")
                                }
                            }
                        } else {
                            val part = payload!!.partitions.first { it.name == name }
                            val oldPfd = olds[name]?.let { contentResolver.openFileDescriptor(it, "r") }
                            try {
                                contentResolver.openFileDescriptor(out, "rw")!!.use { o ->
                                    java.io.FileOutputStream(o.fileDescriptor).channel.use { oc ->
                                        payload.extract(part, oc, oldPfd?.let { java.io.FileInputStream(it.fileDescriptor).channel }) { d, t -> setProgress("提取 $name.img", d, t) }
                                    }
                                }
                                contentResolver.openFileDescriptor(out, "r")!!.use { r ->
                                    when (payload.verify(part, java.io.FileInputStream(r.fileDescriptor).channel)) {
                                        true -> log("🔒 $name.img 通過 SHA-256 驗證")
                                        false -> throw java.io.IOException("提取出的 $name.img 驗證失敗（SHA-256 不符）")
                                        null -> {}
                                    }
                                }
                            } finally { oldPfd?.close() }
                        }
                        prefs.edit().putString("extract_$name", out.toString()).apply()
                        log("✅ $name.img（${mb(item.size)}）")
                        ok++; bytes += item.size
                    } catch (e: Exception) {
                        ErrorLog.w(e)
                        contentResolver.delete(out, null, null)
                        log("❌ 提取 $name 失敗：${e.message}")
                    }
                }
            }
            progStart = start
            progFinish(if (ok == sel.size) "✅ 提取完成 $ok 個：下載/$folder" else "⚠️ 提取完成 $ok／${sel.size}", ok = ok > 0, bytes = bytes)
            log("🎉 存在這支手機的「下載/$folder」" + if (sel.any { it.name == "boot" || it.name == "init_boot" }) "；可以接著按「🩹 用對方的 Magisk 修補並刷入」" else "")
            addHistory("提取鏡像", "$rom → ${sel.joinToString("、") { it.name }}", ok > 0)
        } catch (e: Exception) {
            ErrorLog.w(e)
            progFinish("❌ 提取失敗", ok = false)
            log("❌ 提取失敗：${e.message}")
        }
    }

    // ------------------------------------------------------------------ Magisk 修補
    private fun magiskPatch() {
        if (!requireConn()) return
        if (adb.mode != "device" && adb.mode.isNotEmpty()) return toast("對方要開機進系統（Magisk App 在系統裡）")
        val choices = mutableListOf<Pair<String, android.net.Uri?>>()
        for (p in listOf("init_boot", "boot")) prefs.getString("extract_$p", null)?.let { u ->
            val uri = android.net.Uri.parse(u)
            if (uriSize(uri) > 0) choices += "剛提取的 $p.img" to uri
        }
        choices += "選擇 .img 檔…" to null
        AlertDialog.Builder(this).setTitle("要修補哪個鏡像？").setItems(choices.map { it.first }.toTypedArray()) { _, w ->
            val u = choices[w].second
            if (u != null) startPatch(u, if (choices[w].first.contains("init_boot")) "init_boot" else "boot")
            else {
                pickAction = { uri -> startPatch(uri, if (uriName(uri).lowercase().contains("init_boot")) "init_boot" else "boot") }
                picker.launch(arrayOf("*/*"))
            }
        }.show()
    }

    private fun startPatch(img: android.net.Uri, part: String) {
        AlertDialog.Builder(this).setTitle("🩹 Magisk 修補")
            .setMessage("鏡像：${uriName(img)}\n要刷入的分割區：$part\n\n1. 推到對方手機的「下載」資料夾\n2. 打開對方的 Magisk，請你在對方手機按「安裝 → 選擇並修補一個檔案」，選 flasher_$part.img\n" +
                    "3. 修補完成後自動拉回這支手機\n4. 問你要不要重開到 Bootloader 刷入（需要 OTG 線）\n\n目標：$connectedHost")
            .setPositiveButton("開始") { _, _ -> io.execute { runPatch(img, part) } }
            .setNegativeButton("取消", null).show()
    }

    @Volatile private var patchCancel = false

    private fun runPatch(img: android.net.Uri, part: String) {
        log("\n=== 🩹 Magisk 修補 $part ===")
        try {
            // 1. 對方要有 Magisk App（可能被隱藏成別的套件名稱，所以找有 Magisk 介面的套件）
            var pkg = adb.shell("pm list packages com.topjohnwu.magisk").lines().firstOrNull { it.contains("magisk") }?.removePrefix("package:")?.trim()
            if (pkg.isNullOrEmpty()) {
                if (!askBlocking("對方沒有 Magisk App", "要先把最新版 Magisk 安裝到對方手機嗎？\n（若 Magisk 被「隱藏」成別的名字，請按取消，直接在對方手機打開它）", "安裝", "我自己開")) {
                    pkg = null
                } else {
                    val apk = prefs.getString("magisk_file", null)?.let { File(it) }?.takeIf { it.exists() } ?: run {
                        val latch = java.util.concurrent.CountDownLatch(1)
                        var f: File? = null
                        downloadMagisk(thenFlash = true) { r -> f = r; latch.countDown() }
                        latch.await(); f
                    } ?: run { log("❌ 沒有 Magisk APK"); return }
                    log("📥 安裝 ${apk.name} 到對方手機…")
                    val res = apk.inputStream().use { adb.execIn("cmd package install -r -S ${apk.length()}", it, apk.length()) { d -> setProgress("安裝 ${apk.name}", d, apk.length()) } }
                    progHide()
                    if (!res.contains("Success")) { log("❌ 安裝 Magisk 失敗：${res.trim()}"); return }
                    pkg = "com.topjohnwu.magisk"
                    log("✅ 已安裝 Magisk")
                }
            }
            // 2. 推送鏡像（先在這支手機留一份原廠鏡像，刷壞時可以一鍵刷回）
            saveOriginal(img, part)
            val remote = "/sdcard/Download/flasher_$part.img"
            val size = uriSize(img)
            adb.shell("rm -f /sdcard/Download/magisk_patched*.img; mkdir -p /sdcard/Download")
            contentResolver.openInputStream(img)!!.use { input ->
                adb.execIn("sh -c 'head -c $size > $remote'", input, size) { d -> setProgress("推送 flasher_$part.img", d, size) }
            }
            val remoteSize = adb.shell("stat -c %s $remote").trim().toLongOrNull()
            if (remoteSize != size) { progFinish("❌ 推送失敗", ok = false); log("❌ 推送後大小不符（$remoteSize／$size）"); return }
            progFinish("✅ 已推送到對方「下載/flasher_$part.img」", bytes = size)
            // 3. 打開 Magisk，等對方修補
            if (pkg != null) adb.shell("monkey -p $pkg -c android.intent.category.LAUNCHER 1 >/dev/null 2>&1")
            log("👉 請在對方手機的 Magisk 按「安裝」→「選擇並修補一個檔案」→ 選「下載/flasher_$part.img」→「開始」")
            patchCancel = false
            main.post {
                patchDialog = AlertDialog.Builder(this).setTitle("⏳ 等待對方在 Magisk 修補…")
                    .setMessage("請在對方手機的 Magisk：\n安裝 → 選擇並修補一個檔案 → 下載/flasher_$part.img → 開始\n\n修補完成後會自動拉回（最多等 10 分鐘）。")
                    .setCancelable(false).setNegativeButton("取消") { _, _ -> patchCancel = true }.show()
            }
            var patched: String? = null
            var lastSize = -1L
            val end = System.currentTimeMillis() + 10 * 60_000
            setProgress("等待 Magisk 修補 $part", 0, 0)
            while (System.currentTimeMillis() < end && !patchCancel) {
                Thread.sleep(2000)
                val f = adb.shell("ls -t /sdcard/Download/magisk_patched*.img 2>/dev/null | head -1").trim()
                if (f.isEmpty() || !f.startsWith("/")) continue
                val sz = adb.shell("stat -c %s '$f'").trim().toLongOrNull() ?: continue
                if (sz > 0 && sz == lastSize) { patched = f; break }   // 大小連續兩次相同＝寫完了
                lastSize = sz
            }
            main.post { patchDialog?.dismiss() }
            if (patched == null) { progFinish(if (patchCancel) "⏹ 已取消" else "❌ 等待修補逾時", ok = false); log(if (patchCancel) "⏹ 已取消修補" else "❌ 10 分鐘內沒有等到修補好的檔案"); return }
            // 4. 拉回
            val pname = patched.substringAfterLast('/')
            val out = newDownload("FlasherTool/patched", pname)
            val n = contentResolver.openOutputStream(out)!!.use { o -> adb.execTo("cat '$patched'", o) { d -> setProgress("拉回 $pname", d, lastSize) } }
            if (n != lastSize) { contentResolver.delete(out, null, null); progFinish("❌ 拉回失敗", ok = false); log("❌ 拉回的大小不符（$n／$lastSize）"); return }
            progFinish("✅ 已拉回 $pname", bytes = n)
            log("✅ 修補好的鏡像存在「下載/FlasherTool/patched/$pname」")
            addHistory("Magisk 修補", "$part → $pname", true)
            // 5. 刷入
            if (!askBlocking("刷入修補好的 $part", "要讓對方重開到 Bootloader，並把 $pname 刷入 $part 嗎？\n\n需要用 OTG 線連接兩支手機。", "重開並刷入", "稍後")) {
                log("💡 之後可以在「⚡ 刷機 → 刷入鏡像」選 $pname 刷入 $part"); return
            }
            adb.fire("reboot:bootloader"); try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }; closeUsb(); connectedHost = null
            main.post { updateStatus() }
            if (!waitUsb(fastbootMode = true)) return
            if (!flashItems(listOf(part to out))) return
            if (askBlocking("✅ 已刷入", "要讓對方重新開機進系統嗎？開機後打開 Magisk 確認已 Root。", "重新開機", "稍後")) {
                try { fastboot?.command("reboot") } catch (err: Exception) { ErrorLog.d(err) }
                closeUsb(); connectedHost = null; main.post { updateStatus() }
                log("🎉 已重新開機，開機後打開 Magisk 確認")
            }
        } catch (e: Exception) {
            ErrorLog.w(e)
            main.post { patchDialog?.dismiss() }
            progFinish("❌ 修補流程失敗", ok = false)
            log("❌ 修補流程失敗：${e.message}")
            addHistory("Magisk 修補", e.message ?: "", false)
        }
    }

    private var patchDialog: AlertDialog? = null

    /** 從 GitHub 下載最新的 Magisk（APK 可直接當 zip Sideload），存在 App 的資料夾 */
    private val rootApps = listOf(
        "Magisk" to "topjohnwu/Magisk",
        "KernelSU" to "tiann/KernelSU",
        "KernelSU Next" to "KernelSU-Next/KernelSU-Next",
        "APatch" to "bmax121/APatch",
    )

    private fun chooseRootApp() {
        AlertDialog.Builder(this).setTitle("下載哪個 Root App？")
            .setItems(rootApps.map { it.first + "（GitHub 最新版）" }.toTypedArray()) { _, w ->
                val (name, repo) = rootApps[w]
                downloadRootApp(name, repo) { f -> if (f != null) main.post { rootFileActions(f) } }
            }.show()
    }

    /** 從 GitHub 下載 Root App 的最新 APK（驗證 SHA-256），存在 App 的資料夾 */
    private fun downloadRootApp(name: String, repo: String, done: (File?) -> Unit) {
        log("⬇️ 查詢最新的 $name…")
        bg.execute {
            val f = try {
                val conn = java.net.URL("https://api.github.com/repos/$repo/releases/latest").openConnection() as java.net.HttpURLConnection
                conn.setRequestProperty("User-Agent", "FlasherTool-Mobile")
                val json = org.json.JSONObject(conn.inputStream.use { it.readBytes().toString(Charsets.UTF_8) })
                val assets = json.getJSONArray("assets")
                var rel: AppRelease? = null
                for (i in 0 until assets.length()) {
                    val a = assets.getJSONObject(i)
                    val an = a.getString("name")
                    if (an.endsWith(".apk") && !an.contains("debug", true)) {
                        rel = AppRelease(json.optString("tag_name"), "", a.getString("browser_download_url"), an,
                            a.optLong("size"), a.optString("digest", "").removePrefix("sha256:").lowercase().ifEmpty { null })
                        break
                    }
                }
                rel ?: throw java.io.IOException("$name 的最新版沒有 APK")
                log("📥 下載 ${rel.apkName}（${rel.size / 1048576} MB）")
                val file = Updater.download(rel, File(filesDir, "root")) { d, t -> setProgress("下載 $name", d, t) }
                progFinish("✅ 已下載 ${rel.apkName}")
                log("✅ 已下載 ${rel.apkName}" + if (rel.sha256 != null) "（SHA-256 校驗通過）" else "")
                if (name == "Magisk") prefs.edit().putString("magisk_file", file.absolutePath).apply()
                addHistory("下載 Root App", rel.apkName, true)
                file
            } catch (e: Exception) {
                ErrorLog.w(e)
                progFinish("❌ 下載 $name 失敗", ok = false)
                log("❌ 下載 $name 失敗：${e.message}")
                null
            }
            done(f)
        }
    }

    private fun showRootFiles() {
        val files = File(filesDir, "root").listFiles { f -> f.name.endsWith(".apk") }?.sortedByDescending { it.lastModified() }.orEmpty()
        if (files.isEmpty()) return toast("還沒有下載過，先按「⬇️ 下載 Root App」")
        AlertDialog.Builder(this).setTitle("已下載的 Root App")
            .setItems(files.map { "${it.name}（${mb(it.length())}）" }.toTypedArray()) { _, w -> rootFileActions(files[w]) }
            .setNeutralButton("全部刪除") { _, _ -> files.forEach { it.delete() }; prefs.edit().remove("magisk_file").apply(); toast("已刪除") }
            .show()
    }

    /** 下載好的 Root App：安裝到對方、傳到對方、存到這支、Sideload 刷入 */
    private fun rootFileActions(f: File) {
        val items = listOf(
            "📲 用 ADB 安裝到對方手機" to { installFileToTarget(f) },
            "📤 傳到對方手機的「下載」資料夾" to { pushFileToTarget(f) },
            "💾 存到這支手機的「下載/FlasherTool」" to { saveFileHere(f) },
            "🧩 Sideload 刷入（對方在 Recovery 的 Apply from ADB）" to {
                if (fastboot != null || !adb.isConnected || connectedHost == null) toast("請先讓對方進入 Recovery 的 Sideload 畫面，並用 USB 線連接")
                else batteryCheck { io.execute { sideloadFile(f, "Root（${f.name}）") } }
            },
        )
        AlertDialog.Builder(this).setTitle(f.name)
            .setItems(items.map { it.first }.toTypedArray()) { _, w -> items[w].second() }
            .setNegativeButton("關閉", null).show()
    }

    private fun installFileToTarget(f: File) {
        if (!requireConn()) return
        io.execute {
            log("❯ adb install ${f.name}")
            try {
                val res = f.inputStream().use { adb.execIn("cmd package install -r -S ${f.length()}", it, f.length()) { d -> setProgress("安裝 ${f.name}", d, f.length()) } }.trim()
                if (res.contains("Success")) {
                    progFinish("✅ 已安裝 ${f.name}", bytes = f.length())
                    log("✅ 已安裝到對方手機：${f.name}（在對方的 App 清單找它，第一次開啟可能要再下載完整版）")
                    addHistory("安裝 Root App", f.name, true)
                } else {
                    progFinish("❌ 安裝失敗", ok = false)
                    log("❌ 安裝 ${f.name} 失敗：${res.ifEmpty { "沒有回應" }}")
                    addHistory("安裝 Root App", "${f.name}：$res", false)
                }
            } catch (e: Exception) {
                ErrorLog.w(e)
                progFinish("❌ 安裝失敗", ok = false)
                log("❌ 安裝 ${f.name} 失敗：${e.message}")
            }
        }
    }

    private fun pushFileToTarget(f: File) {
        if (!requireConn()) return
        io.execute {
            val remote = "/sdcard/Download/${f.name}"
            log("❯ adb push ${f.name} $remote")
            try {
                f.inputStream().use { adb.execIn("sh -c 'mkdir -p /sdcard/Download && head -c ${f.length()} > \"$remote\"'", it, f.length()) { d -> setProgress("傳送 ${f.name}", d, f.length()) } }
                val sz = adb.shell("stat -c %s \"$remote\"").trim().toLongOrNull()
                if (sz == f.length()) {
                    progFinish("✅ 已傳到對方「下載/${f.name}」", bytes = f.length())
                    log("✅ 已傳到對方手機的「下載/${f.name}」，可以在對方用檔案管理員點它安裝，或在 Recovery 刷入")
                    addHistory("傳送檔案", f.name, true)
                } else {
                    progFinish("❌ 傳送失敗", ok = false)
                    log("❌ 傳送後大小不符（$sz／${f.length()}）")
                }
            } catch (e: Exception) {
                ErrorLog.w(e)
                progFinish("❌ 傳送失敗", ok = false)
                log("❌ 傳送 ${f.name} 失敗：${e.message}")
            }
        }
    }

    private fun saveFileHere(f: File) {
        bg.execute {
            try {
                val values = ContentValues().apply {
                    put(MediaStore.Downloads.DISPLAY_NAME, f.name)
                    put(MediaStore.Downloads.MIME_TYPE, "application/vnd.android.package-archive")
                    put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/FlasherTool")
                }
                val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw java.io.IOException("無法建立檔案")
                contentResolver.openOutputStream(uri)!!.use { o -> f.inputStream().use { it.copyTo(o) } }
                log("✅ 已存到這支手機的「下載/FlasherTool/${f.name}」")
                main.post { toast("已存到 下載/FlasherTool") }
            } catch (e: Exception) {
                ErrorLog.w(e)
                log("❌ 存檔失敗：${e.message}")
            }
        }
    }

    private fun downloadMagisk(thenFlash: Boolean, done: ((File?) -> Unit)? = null) {
        log("⬇️ 查詢最新的 Magisk…")
        bg.execute {
            val f = try {
                val conn = java.net.URL("https://api.github.com/repos/topjohnwu/Magisk/releases/latest").openConnection() as java.net.HttpURLConnection
                conn.setRequestProperty("User-Agent", "FlasherTool-Mobile")
                val json = org.json.JSONObject(conn.inputStream.use { it.readBytes().toString(Charsets.UTF_8) })
                val assets = json.getJSONArray("assets")
                var rel: AppRelease? = null
                for (i in 0 until assets.length()) {
                    val a = assets.getJSONObject(i)
                    val name = a.getString("name")
                    if (name.endsWith(".apk") && !name.contains("debug")) {
                        rel = AppRelease(json.optString("tag_name"), "", a.getString("browser_download_url"), name,
                            a.optLong("size"), a.optString("digest", "").removePrefix("sha256:").lowercase().ifEmpty { null })
                        break
                    }
                }
                rel ?: throw java.io.IOException("找不到 Magisk APK")
                log("📥 下載 ${rel.apkName}（${rel.size / 1048576} MB）")
                val file = Updater.download(rel, File(filesDir, "root")) { d, t -> setProgress("下載 Magisk", d, t) }
                progFinish("✅ 已下載 ${rel.apkName}")
                log("✅ 已下載 ${rel.apkName}（SHA-256 校驗通過）")
                prefs.edit().putString("magisk_file", file.absolutePath).apply()
                file
            } catch (e: Exception) {
                ErrorLog.w(e)
                log("❌ 下載 Magisk 失敗：${e.message}")
                null
            }
            if (done != null) done(f)
            else if (f != null && !thenFlash) main.post {
                AlertDialog.Builder(this).setTitle("已下載 Magisk")
                    .setMessage("${f.name}\n\n對方手機在 Recovery 的「Apply update from ADB」並用 USB 連上後，可以直接刷入。要現在刷入嗎？")
                    .setPositiveButton("刷入") { _, _ ->
                        if (fastboot != null || !adb.isConnected) toast("請先讓對方進入 Recovery 的 Sideload 畫面，並用 USB 線連接")
                        else io.execute { android.os.ParcelFileDescriptor.open(f, android.os.ParcelFileDescriptor.MODE_READ_ONLY).use { sideloadPfd(it, f.name, "Root（Magisk）") } }
                    }.setNegativeButton("稍後", null).show()
            }
        }
    }

    // ------------------------------------------------------------------ 一鍵流程
    private var ocImages: List<Pair<String, android.net.Uri>> = emptyList()
    private var ocRom: android.net.Uri? = null

    private val ocImagesPicker = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        ocImages = (uris ?: emptyList()).mapNotNull { u -> partFromName(uriName(u))?.let { it to u } }
        ocAskRom()
    }

    private fun startOneClick() {
        AlertDialog.Builder(this).setTitle("🚀 一鍵完整刷機流程")
            .setMessage("步驟 1／3：要先用 Fastboot 刷前置鏡像嗎？（例如新 ROM 附的 boot、init_boot、vendor_boot、dtbo、vbmeta）\n\n" +
                    "選「選擇鏡像」可一次選多個 .img，會依檔名自動對應分割區。")
            .setPositiveButton("選擇鏡像") { _, _ -> ocImagesPicker.launch(arrayOf("*/*")) }
            .setNeutralButton("略過") { _, _ -> ocImages = emptyList(); ocAskRom() }
            .setNegativeButton("取消", null).show()
    }

    private fun ocAskRom() {
        AlertDialog.Builder(this).setTitle("步驟 2／3：選擇 ROM")
            .setMessage("選擇要用 Sideload 刷入的 ROM（.zip）。")
            .setPositiveButton("選擇 ROM") { _, _ ->
                pickAction = { uri -> checkRom(uri) { ocRom = uri; ocAskRoot() } }
                picker.launch(arrayOf("application/zip", "application/octet-stream", "*/*"))
            }
            .setNegativeButton("取消", null).show()
    }

    private fun ocAskRoot() {
        val saved = prefs.getString("magisk_file", null)?.let { File(it) }?.takeIf { it.exists() }
        val items = mutableListOf("不刷 Root", "選擇 Root zip（Magisk／KSU／APatch）", "下載最新 Magisk 並刷入")
        if (saved != null) items.add(1, "使用已下載的 ${saved.name}")
        AlertDialog.Builder(this).setTitle("步驟 3／3：要一起刷 Root 嗎？")
            .setItems(items.toTypedArray()) { _, w ->
                when (items[w]) {
                    "不刷 Root" -> ocConfirm(null, null)
                    "下載最新 Magisk 並刷入" -> downloadMagisk(thenFlash = true) { f -> main.post { if (f != null) ocConfirm(null, f) } }
                    "選擇 Root zip（Magisk／KSU／APatch）" -> {
                        pickAction = { uri -> ocConfirm(uri, null) }
                        picker.launch(arrayOf("application/zip", "application/vnd.android.package-archive", "*/*"))
                    }
                    else -> ocConfirm(null, saved)
                }
            }.show()
    }

    private fun ocConfirm(rootUri: android.net.Uri?, rootFile: File?) {
        val rom = ocRom ?: return
        val steps = mutableListOf<String>()
        if (ocImages.isNotEmpty()) steps += "刷入前置鏡像：" + ocImages.joinToString("、") { it.first }
        if (ocImages.isNotEmpty()) steps.add(0, "刷機前自動備份 boot／init_boot／vbmeta 與要刷的分割區（對方在系統模式且已 Root 時）")
        steps += "重開到 Recovery → Sideload ROM：${uriName(rom)}"
        val rootName = rootUri?.let { uriName(it) } ?: rootFile?.name
        if (rootName != null) steps += "Sideload Root：$rootName"
        steps += "完成後在對方 Recovery 選「Reboot system now」"
        AlertDialog.Builder(this).setTitle("確認一鍵流程")
            .setMessage(steps.mapIndexed { i, s -> "${i + 1}. $s" }.joinToString("\n") +
                    "\n\n過程中不要拔線，兩支手機都要有足夠電量。需要你在對方手機上操作時會跳出提示。\n\n目標：${connectedHost ?: "（稍後用 USB 連接）"}")
            .setPositiveButton("開始") { _, _ -> batteryCheck { io.execute { runOneClick(ocImages, rom, rootUri, rootFile) } } }
            .setNegativeButton("取消", null).show()
    }

    private fun runOneClick(images: List<Pair<String, android.net.Uri>>, rom: android.net.Uri, rootUri: android.net.Uri?, rootFile: File?) {
        log("\n=== 🚀 一鍵完整刷機流程 ===")
        if (images.isNotEmpty() && fastboot == null && adb.isConnected && connectedHost != null && adb.mode == "device") {
            val parts = (listOf("boot", "init_boot", "vbmeta") + images.map { it.first.removeSuffix("_a").removeSuffix("_b") }).distinct()
            val n = doBackup(parts, "💾 刷機前自動備份")
            if (n <= 0 && !askBlocking("沒有備份", "刷機前的自動備份沒有成功（對方需要已 Root）。\n\n沒有備份的話，刷壞時無法用「從備份還原」救回。仍要繼續刷機嗎？", "繼續刷機")) {
                log("⏹ 一鍵流程已取消"); return
            }
        } else if (images.isNotEmpty()) {
            log("💡 對方不在系統模式，略過刷機前自動備份（需要開機進系統、已 Root）")
        }
        if (images.isNotEmpty()) {
            if (fastboot == null) {
                if (adb.isConnected && connectedHost != null) {
                    log("🔁 對方目前在 ADB 模式，重開到 Bootloader…")
                    adb.fire("reboot:bootloader"); try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }; closeUsb()
                } else if (!askBlocking("連接 Fastboot", "請讓對方手機進入 Bootloader（Fastboot）模式並接上 OTG 線，然後按「繼續」。")) return
                if (!waitUsb(fastbootMode = true)) return
            }
            if (!flashItems(images)) { log("⏹ 一鍵流程已停止（刷入鏡像失敗）"); return }
            log("🔁 重開到 Recovery…")
            try { fastboot?.command("reboot-recovery", { log("  $it") }) } catch (e: Exception) { ErrorLog.w(e); log("⚠️ ${e.message}") }
            closeUsb(); connectedHost = null; main.post { updateStatus() }
        }
        if (!askBlocking("進入 Sideload", "請在對方手機的 Recovery 選「Apply update」→「Apply from ADB」（或 Install update from ADB），出現等待畫面後按「繼續」。")) {
            log("⏹ 一鍵流程已取消"); return
        }
        if (!(adb.isConnected && fastboot == null && connectedHost != null) && !waitUsb(fastbootMode = false)) return
        if (!sideloadUri(rom, "ROM")) { log("⏹ 一鍵流程已停止（Sideload ROM 失敗）"); return }
        if (rootUri != null || rootFile != null) {
            try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
            closeUsb(); connectedHost = null; main.post { updateStatus() }
            if (!askBlocking("刷入 Root", "ROM 已傳送完成。\n\n請等對方 Recovery 顯示安裝完成；如果它要求「先重開到 Recovery」請照做。\n然後再選一次「Apply from ADB」，出現等待畫面後按「繼續」。")) {
                log("⏹ 已略過 Root"); return
            }
            if (!waitUsb(fastbootMode = false)) return
            val ok = if (rootUri != null) sideloadUri(rootUri, "Root")
            else sideloadFile(rootFile!!, "Root")
            if (!ok) { log("⏹ Root 刷入失敗，ROM 已刷好，可以先開機再另外刷 Root"); return }
        }
        log("🎉 一鍵流程完成！請在對方 Recovery 選「Reboot system now」開機（第一次開機會比較久）")
        addHistory("🚀 一鍵刷機", uriName(rom), true)
        main.post {
            AlertDialog.Builder(this).setTitle("🎉 完成").setMessage("請在對方手機的 Recovery 選「Reboot system now」開機，第一次開機會比較久。")
                .setPositiveButton("好", null).show()
        }
    }

    // ------------------------------------------------------------------ 裝置資訊
    private fun readInfo() {
        if (!requireConn()) return
        io.execute { readInfoNow() }
    }

    /** 對方在 Recovery 的「Apply update from ADB」（Sideload）模式時，只接受傳 ROM，其他指令都會被拒絕 */
    private fun inSideloadMode(): Boolean = adb.mode == "sideload"

    private fun readInfoNow() {
        if (inSideloadMode()) {
            val t = "📦 對方在 Sideload 模式（Recovery 的「Apply update from ADB」）\n只能用「⚡ 刷機 → Sideload」傳 ROM／Root zip，讀資訊、指令、App 管理在這個模式都不能用。"
            main.post { infoText.text = t }
            log("📦 對方在 Sideload 模式：可以直接到「⚡ 刷機」頁按「Sideload ROM」；這個模式不能讀裝置資訊")
            return
        }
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
            rememberDevice(v(1))
            connectedHost?.let { rememberHostName(it, v(0)) }
            log("📱 ${v(0)} · Android ${v(2)} · 槽位 $slot · $boot · 電量 $battery")
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("❌ 讀取裝置資訊失敗：${e.message}")
        }
    }

    // ------------------------------------------------------------------ 工具
    private fun reboot(target: String, label: String) {
        if (!requireConn(allowSideload = true)) return
        AlertDialog.Builder(this)
            .setTitle("重新啟動")
            .setMessage("確定要讓對方手機重新啟動到「$label」嗎？\n\n目標：$connectedHost")
            .setPositiveButton("確定") { _, _ ->
                log("❯ adb reboot $target")
                io.execute {
                    adb.fire("reboot:$target")
                    try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
                    connectedHost = null
                    log("🔁 已送出重新啟動指令，Wi-Fi 連線已中斷")
                    main.post { updateStatus() }
                }
            }
            .setNegativeButton("取消", null)
            .show()
    }

    /** 基頻／IMEI 相關分割區：手機上沒有的會自動略過；刷壞時 IMEI 消失可以刷回 */
    private fun backupImei() {
        if (!requireConn()) return
        val parts = listOf("modemst1", "modemst2", "fsg", "fsc", "persist", "efs", "sec_efs", "nvdata", "nvram",
            "nvcfg", "protect1", "protect2", "proinfo", "oplusreserve1")
        AlertDialog.Builder(this).setTitle("🛡️ 備份基頻／IMEI")
            .setMessage("會把對方手機的基頻與 IMEI 相關分割區（modemst、fsg、persist、efs、nvram…）存到這支手機的「下載」資料夾，沒有的分割區會自動略過。\n\n刷壞時 IMEI 消失，可以用「刷入鏡像」把它們刷回。建議把備份另外存一份到雲端。\n\n需要對方已 Root（或在 Recovery）。")
            .setPositiveButton("開始備份") { _, _ -> io.execute { doBackup(parts, "🛡️ 備份基頻／IMEI") } }
            .setNegativeButton("取消", null).show()
    }

    private fun backupParts() {
        if (!requireConn()) return
        val parts = arrayOf("boot", "init_boot", "vendor_boot", "dtbo", "vbmeta", "vbmeta_system", "recovery", "persist", "modem", "efs")
        val checked = BooleanArray(parts.size) { it < 2 }
        AlertDialog.Builder(this).setTitle("要備份哪些分割區？")
            .setMultiChoiceItems(parts, checked) { _, w, c -> checked[w] = c }
            .setPositiveButton("開始備份") { _, _ ->
                val sel = parts.filterIndexed { i, _ -> checked[i] }
                if (sel.isNotEmpty()) io.execute { doBackup(sel) }
            }.setNegativeButton("取消", null).show()
    }

    /** 刷完之後比對：對方分割區的前 N 位元組 SHA-256 是否跟選的鏡像一樣 */
    private fun verifyPartition() {
        if (!requireConn()) return
        pickAction = { uri ->
            val name = uriName(uri)
            var guess = name.substringBeforeLast('.').replace(Regex("(_patched.*|-patched.*)$"), "")
            if (guess.startsWith("magisk")) guess = "boot"
            val e = edit("分割區名稱，例如 boot、init_boot（自動加上目前槽位）", InputType.TYPE_CLASS_TEXT)
            e.setText(guess)
            AlertDialog.Builder(this).setTitle("要比對哪個分割區？").setView(e)
                .setPositiveButton("開始比對") { _, _ ->
                    val part = e.text.toString().trim()
                    if (part.isNotEmpty()) io.execute { doVerify(uri, name, part) }
                }.setNegativeButton("取消", null).show()
        }
        picker.launch(arrayOf("*/*"))
    }

    private fun doVerify(uri: android.net.Uri, name: String, part: String) {
        log("\n=== 🔍 驗證分割區 $part ===")
        try {
            val size = uriSize(uri)
            val head = ByteArray(4)
            contentResolver.openInputStream(uri)!!.use { it.read(head) }
            if (head[0] == 0x3a.toByte() && head[1] == 0xff.toByte() && head[2] == 0x26.toByte() && head[3] == 0xed.toByte()) {
                log("⚠️ 這是 sparse 格式的鏡像，內容跟分割區上的不會逐位元相同，無法用這個方式比對"); return
            }
            if (!adb.shell("su -c id 2>&1").contains("uid=0")) { log("❌ 需要 Root：請在 Magisk／KSU 允許「Shell」的 Root 請求"); return }
            val suffix = adb.shell("getprop ro.boot.slot_suffix").trim()
            val names = if (part.endsWith("_a") || part.endsWith("_b")) listOf(part) else listOf(part + suffix, part).distinct()
            val path = names.flatMap { n -> listOf("/dev/block/by-name/$n", "/dev/block/bootdevice/by-name/$n") }
                .firstOrNull { adb.shell("su -c 'ls $it' 2>/dev/null").trim() == it }
            if (path == null) { log("❌ 手機上找不到 $part 分割區"); return }
            val md = java.security.MessageDigest.getInstance("SHA-256")
            contentResolver.openInputStream(uri)!!.use { inp ->
                val buf = ByteArray(1 shl 20)
                var done = 0L
                while (true) {
                    val n = inp.read(buf)
                    if (n < 0) break
                    md.update(buf, 0, n)
                    done += n
                    setProgress("計算鏡像 SHA-256", done, size)
                }
            }
            val local = md.digest().joinToString("") { "%02x".format(it) }
            setProgress("讀取手機上的 $path", 0, 0)
            val remote = adb.shell("su -c 'head -c $size $path | sha256sum'").trim().split(Regex("\\s+")).firstOrNull().orEmpty().lowercase()
            log("鏡像 $name：$local")
            log("手機 $path：${remote.ifEmpty { "?" }}")
            if (remote == local) {
                log("✅ 完全相同：$name 已正確寫入")
                progFinish("✅ 驗證通過")
                addHistory("驗證分割區", "$part ← $name 相同", true)
            } else {
                log("❌ 不相同：可能刷到另一個槽位、刷入失敗，或手機已被修改")
                progFinish("❌ 驗證失敗", ok = false)
                addHistory("驗證分割區", "$part ← $name 不相同", false)
            }
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("❌ 驗證失敗：${e.message}")
            progFinish("❌ 驗證失敗", ok = false)
        }
    }

    /** 備份分割區，回傳成功的個數（-1 代表沒有 Root 或失敗） */
    private fun doBackup(parts: List<String>, title: String = "💾 備份分割區"): Int {
        log("\n=== $title ===")
        try {
            if (!adb.shell("su -c id 2>&1").contains("uid=0")) {
                log("❌ 沒有 Root 權限：請確認對方已 Root，並在 Magisk／KSU 允許「Shell」的 Root 請求（對方螢幕可能有跳出詢問）")
                return -1
            }
            val suffix = adb.shell("getprop ro.boot.slot_suffix").trim()
            val folder = "FlasherTool/backup_" + SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
            var ok = 0
            var backupBytes = 0L
            val backupStart = System.currentTimeMillis()
            for (p in parts) {
                val cands = listOf("$p$suffix", p).distinct().flatMap { listOf("/dev/block/by-name/$it", "/dev/block/bootdevice/by-name/$it") }
                val path = cands.firstOrNull { adb.shell("su -c 'ls $it' 2>/dev/null").trim() == it }
                if (path == null) { log("⏭️ 沒有 $p 分割區，略過"); continue }
                val name = path.substringAfterLast("/") + ".img"
                val values = ContentValues().apply {
                    put(MediaStore.Downloads.DISPLAY_NAME, name)
                    put(MediaStore.Downloads.MIME_TYPE, "application/octet-stream")
                    put(MediaStore.Downloads.RELATIVE_PATH, Environment.DIRECTORY_DOWNLOADS + "/" + folder)
                }
                val uri = contentResolver.insert(MediaStore.Downloads.EXTERNAL_CONTENT_URI, values) ?: throw IllegalStateException("無法建立檔案")
                log("📥 備份 $path …")
                val total = adb.shell("su -c 'blockdev --getsize64 $path' 2>/dev/null").trim().toLongOrNull() ?: 0L
                val n = contentResolver.openOutputStream(uri)!!.use { out ->
                    adb.execTo("su -c 'cat $path'", out) { d -> setProgress("備份 $name", d, total) }
                }
                backupBytes += n
                if (n <= 0) { contentResolver.delete(uri, null, null); log("❌ $name 讀不到資料"); continue }
                log("✅ $name（${"%.1f".format(n / 1048576.0)} MB）")
                ok++
            }
            log("🎉 備份完成 $ok 個，存在這支手機的「下載/$folder」")
            progStart = backupStart
            progFinish("✅ 備份完成 $ok 個：下載/$folder", bytes = backupBytes)
            addHistory("備份分割區", "$ok 個 → 下載/$folder", ok > 0)
            return ok
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("❌ 備份失敗：${e.message}")
            progFinish("❌ 備份失敗", ok = false)
            addHistory("備份分割區", e.message ?: "", false)
            return -1
        }
    }

    private fun tcpip() {
        if (!requireConn()) return
        val host = connectedHost!!.substringBeforeLast(":")
        log("❯ adb tcpip 5555")
        io.execute {
            log(adb.fire("tcpip:5555").trim().ifEmpty { "已送出" })
            try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }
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
                ErrorLog.w(e)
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
            ErrorLog.w(e)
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
    private val helperRemote = "/data/local/tmp/flasher_helper.jar"

    private fun loadApps() {
        if (!requireConn()) return
        appCount.text = "讀取中…"
        io.execute {
            try {
                apps = readAppsDetailed() ?: readAppsBasic()
                appCats = Categories.parse(adb.shell("cat ${Categories.REMOTE} 2>/dev/null"))
                main.post { renderCatChips(); renderApps() }
                loadIcons(apps)
            } catch (e: Exception) {
                ErrorLog.w(e)
                log("❌ 讀取 App 清單失敗：${e.message}")
                main.post { appCount.text = "讀取失敗" }
            }
        }
    }

    /** 用小程式 flasher_helper.jar 讀 App 名稱、版本、大小、安裝日期（跟電腦版同一支） */
    private fun readAppsDetailed(): List<AppInfo>? = try {
        val jar = assets.open("flasher_helper.jar").use { it.readBytes() }
        val remoteSize = adb.shell("stat -c %s $helperRemote 2>/dev/null").trim().toLongOrNull()
        if (remoteSize != jar.size.toLong()) {
            adb.execIn("sh -c 'head -c ${jar.size} > $helperRemote; chmod 644 $helperRemote'", jar.inputStream(), jar.size.toLong())
        }
        val out = String(adb.exec("CLASSPATH=$helperRemote app_process / flasher.AppLister"), Charsets.UTF_8)
        AppParse.parse(out)?.takeIf { it.isNotEmpty() }.also { appsDetailed = it != null }
    } catch (e: Exception) {
        ErrorLog.w(e)
        log("💡 讀不到 App 名稱（${e.message}），改用套件名稱")
        null
    }

    private fun readAppsBasic(): List<AppInfo> {
        appsDetailed = false
        val all = AppParse.pmList(adb.shell("pm list packages"))
        val sys = AppParse.pmList(adb.shell("pm list packages -s"))
        val off = AppParse.pmList(adb.shell("pm list packages -d"))
        return all.map { AppInfo(it, it, system = it in sys, enabled = it !in off) }
    }

    private fun setAppMode(m: String) {
        appMode = m
        if (apps.isEmpty()) { loadApps(); return }
        appCat = ""
        renderCatChips(); renderApps()
    }

    private fun catOf(a: AppInfo): String = appCats[a.pkg] ?: Categories.guess(a.pkg, a.label, a.system)

    private fun modeApps(): List<AppInfo> = when (appMode) {
        "user" -> apps.filter { !it.system }
        "disabled" -> apps.filter { !it.enabled }
        else -> apps
    }

    private fun renderCatChips() {
        appCatRow.removeAllViews()
        val counts = modeApps().groupingBy { catOf(it) }.eachCount()
        val names = (Categories.names + appCats.values).distinct().filter { (counts[it] ?: 0) > 0 } +
                (if ((counts[""] ?: 0) > 0) listOf("\u0000") else emptyList())
        fun chip(key: String, text: String, color: String) {
            val on = appCat == key
            appCatRow.addView(TextView(this).apply {
                this.text = text
                textSize = 13f
                setTextColor(if (on) Color.WHITE else fg)
                setPadding(dp(12), dp(6), dp(12), dp(6))
                background = GradientDrawable().apply {
                    cornerRadius = dp(16).toFloat()
                    if (on) setColor(Color.parseColor(color)) else setStroke(dp(1), Color.parseColor(color))
                }
                layoutParams = LinearLayout.LayoutParams(ViewGroup.LayoutParams.WRAP_CONTENT, ViewGroup.LayoutParams.WRAP_CONTENT).apply { marginEnd = dp(6); topMargin = dp(4); bottomMargin = dp(4) }
                setOnClickListener { appCat = key; renderCatChips(); renderApps() }
            })
        }
        chip("", "全部 ${modeApps().size}", "#475569")
        names.forEach { n ->
            if (n == "\u0000") chip(n, "未分類 ${counts[""] ?: 0}", "#64748B")
            else chip(n, "$n ${counts[n] ?: 0}", Categories.color(n))
        }
    }

    private val sortNames = linkedMapOf("name" to "名稱", "pkg" to "套件名稱", "size" to "大小（大→小）",
        "install" to "安裝日期（新→舊）", "update" to "更新日期（新→舊）", "cat" to "分類")

    private fun chooseSort() {
        val keys = sortNames.keys.toList()
        AlertDialog.Builder(this).setTitle("排序方式").setSingleChoiceItems(sortNames.values.toTypedArray(), keys.indexOf(appSort)) { d, w ->
            appSort = keys[w]; d.dismiss(); renderApps()
            if (!appsDetailed && appSort in setOf("size", "install", "update")) toast("目前讀不到大小／日期，需要能執行 flasher_helper.jar")
        }.show()
    }

    private fun fmtSize(b: Long) = when {
        b <= 0 -> ""
        b >= 1L shl 30 -> "%.1f GB".format(b / 1073741824.0)
        b >= 1L shl 20 -> "%.1f MB".format(b / 1048576.0)
        else -> "${b / 1024} KB"
    }

    private fun renderApps() {
        appModeBtns.forEach { (m, b) ->
            b.backgroundTintList = android.content.res.ColorStateList.valueOf(Color.parseColor(if (m == appMode) "#0EA5E9" else "#475569"))
        }
        appSortBtn.text = "排序：" + (sortNames[appSort] ?: "名稱").substringBefore("（")
        if (appCatRow.childCount == 0 && apps.isNotEmpty()) renderCatChips()
        val q = appFilter.text.toString().trim().lowercase()
        var shown = modeApps().filter { q.isEmpty() || it.pkg.lowercase().contains(q) || it.label.lowercase().contains(q) }
        when (appCat) {
            "" -> {}
            "\u0000" -> shown = shown.filter { catOf(it).isEmpty() }
            else -> shown = shown.filter { catOf(it) == appCat }
        }
        val byName = compareBy<AppInfo, String>(java.text.Collator.getInstance(Locale.TAIWAN)) { it.label }
        shown = when (appSort) {
            "pkg" -> shown.sortedBy { it.pkg }
            "size" -> shown.sortedByDescending { it.size }
            "install" -> shown.sortedByDescending { it.firstInstall }
            "update" -> shown.sortedByDescending { it.lastUpdate }
            "cat" -> shown.sortedWith(compareBy<AppInfo> { catOf(it).ifEmpty { "￿" } }.then(byName))
            else -> shown.sortedWith(byName)
        }
        lastShown = shown
        val total = modeApps().size
        appCount.text = "共 $total 個，顯示 ${shown.size} 個（點一下可停用／啟用／移除／設定分類）"
        appList.removeAllViews()
        updateBatchBar()
        val df = SimpleDateFormat("yyyy/MM/dd", Locale.US)
        val sig = "$appMode|$appCat|$q|$appSort"
        if (sig != appSig) { appSig = sig; appLimit = 120 }
        shown.take(appLimit).forEach { a ->
            val cat = catOf(a)
            val off = !a.enabled
            val icon = appIcons[a.pkg]
            appList.addView(LinearLayout(this).apply {
                orientation = LinearLayout.VERTICAL
                setPadding(dp(8), dp(8), dp(8), dp(8))
                addView(LinearLayout(this@MainActivity).apply {
                    orientation = LinearLayout.HORIZONTAL
                    gravity = Gravity.CENTER_VERTICAL
                    addView(TextView(this@MainActivity).apply {
                        text = (if (off) "⛔ " else "") + a.label
                        textSize = 15f
                        setTypeface(typeface, Typeface.BOLD)
                        if (icon != null) {
                            val d = android.graphics.drawable.BitmapDrawable(resources, icon)
                            d.setBounds(0, 0, dp(30), dp(30))
                            if (off) d.alpha = 110
                            setCompoundDrawablesRelative(d, null, null, null)
                            compoundDrawablePadding = dp(10)
                            gravity = Gravity.CENTER_VERTICAL
                        }
                        setTextColor(if (off) muted else fg)
                        layoutParams = LinearLayout.LayoutParams(0, ViewGroup.LayoutParams.WRAP_CONTENT, 1f)
                    })
                    if (cat.isNotEmpty()) addView(TextView(this@MainActivity).apply {
                        text = cat
                        textSize = 11f
                        setTextColor(Color.WHITE)
                        setPadding(dp(8), dp(2), dp(8), dp(2))
                        background = GradientDrawable().apply { cornerRadius = dp(10).toFloat(); setColor(Color.parseColor(Categories.color(cat))) }
                    })
                })
                val meta = mutableListOf(a.pkg)
                if (a.version.isNotEmpty()) meta += "v${a.version}"
                fmtSize(a.size).takeIf { it.isNotEmpty() }?.let { meta += it }
                when (appSort) {
                    "install" -> if (a.firstInstall > 0) meta += "安裝 ${df.format(Date(a.firstInstall))}"
                    "update" -> if (a.lastUpdate > 0) meta += "更新 ${df.format(Date(a.lastUpdate))}"
                }
                if (a.system) meta += "系統"
                addView(TextView(this@MainActivity).apply { text = meta.joinToString(" · "); textSize = 12f; setTextColor(muted) })
                if (a.pkg in selected) background = GradientDrawable().apply { cornerRadius = dp(8).toFloat(); setColor(Color.parseColor(if (dark) "#1E3A5F" else "#DBEAFE")) }
                setOnClickListener { if (selected.isNotEmpty()) toggleSelect(a) else appActions(a) }
                setOnLongClickListener { toggleSelect(a); true }
            })
        }
        if (shown.size > appLimit) appList.addView(button("顯示更多（還有 ${shown.size - appLimit} 個）", "#475569") {
            appLimit += 150; renderApps()
        })
    }

    // ------------------------------------------------------------------ App 圖示（flasher_helper.jar 的 flasher.AppIcons）
    private val appIcons = java.util.concurrent.ConcurrentHashMap<String, android.graphics.Bitmap>()
    private val appIconCodes = java.util.concurrent.ConcurrentHashMap<String, Long>()
    private var appLimit = 120
    private var appSig = ""

    private fun loadIcons(list: List<AppInfo>) {
        // 畫面上目前列出的順序優先：先載看得到的，其餘排後面
        val order = lastShown.withIndex().associate { it.value.pkg to it.index }
        val need = list.filter { appIconCodes[it.pkg] != it.code || !appIcons.containsKey(it.pkg) }
            .sortedBy { order[it.pkg] ?: Int.MAX_VALUE }
        if (need.isEmpty() || !appsDetailed) return
        bg.execute {
          // 分批（每批 40 個），每批載完就刷新畫面，不用等全部
          for (chunk in need.chunked(40)) try {
                val args = chunk.joinToString(" ") { it.pkg }
                val out = String(adb.exec("CLASSPATH=$helperRemote app_process / flasher.AppIcons 96 $args"), Charsets.UTF_8)
                var started = false
                var n = 0
                for (line in out.lineSequence()) {
                    if (line.startsWith("FLASHER_ICONS")) { started = true; continue }
                    if (line.startsWith("FLASHER_END")) break
                    if (!started) continue
                    val f = line.trimEnd('\r').split('\t')
                    if (f.size != 3) continue
                    try {
                        val bytes = android.util.Base64.decode(f[2], android.util.Base64.DEFAULT)
                        android.graphics.BitmapFactory.decodeByteArray(bytes, 0, bytes.size)?.let {
                            appIcons[f[0]] = it; appIconCodes[f[0]] = f[1].toLongOrNull() ?: 0; n++
                        }
                    } catch (err: Exception) { ErrorLog.d(err) }
                }
                if (n > 0) main.post { renderApps() }
            } catch (err: Exception) { ErrorLog.d(err); return@execute }
        }
    }

    private fun appActions(a: AppInfo) {
        val off = !a.enabled
        val pkg = a.pkg
        val items = arrayOf(if (off) "✅ 啟用" else "⛔ 停用（可隨時再啟用）", "🗑 移除（僅目前使用者，可用指令恢復）",
            "🏷 設定分類（目前：${catOf(a).ifEmpty { "未分類" }}）", "📋 複製套件名稱", "💾 備份 APK", "☑️ 多選（批次操作）",
            "🗄 備份 App 資料（需要 Root）", "♻️ 還原 App 資料（需要 Root）")
        AlertDialog.Builder(this).setTitle(if (a.label != pkg) "${a.label}\n$pkg" else pkg).setItems(items) { _, which ->
            when (which) {
                0 -> runAppCmd(if (off) "pm enable $pkg" else "pm disable-user --user 0 $pkg")
                1 -> AlertDialog.Builder(this).setTitle("移除 App")
                    .setMessage("確定要移除 ${a.label}（$pkg）嗎？\n\n系統 App 移除後可用指令恢復：\ncmd package install-existing $pkg")
                    .setPositiveButton("移除") { _, _ -> runAppCmd("pm uninstall --user 0 $pkg") }
                    .setNegativeButton("取消", null).show()
                2 -> chooseCategory(a)
                3 -> {
                    (getSystemService(Context.CLIPBOARD_SERVICE) as ClipboardManager).setPrimaryClip(ClipData.newPlainText("pkg", pkg))
                    toast("已複製")
                }
                4 -> backupApks(listOf(a))
                5 -> toggleSelect(a)
                6 -> backupAppData(listOf(a))
                7 -> restoreAppData(a)
            }
        }.show()
    }

    /** 備份 App 資料（/data/data、/data/user_de、/sdcard/Android/data），需要對方已 Root；存成 .tar.gz */
    private fun backupAppData(list: List<AppInfo>) {
        if (!requireConn()) return
        io.execute {
            log("\n=== 🗄 備份 App 資料 ===")
            if (!adb.shell("su -c id 2>&1").contains("uid=0")) {
                log("❌ 備份 App 資料需要 Root：請在 Magisk／KSU 允許「Shell」的 Root 請求")
                return@execute
            }
            val stamp = SimpleDateFormat("yyyyMMdd_HHmmss", Locale.US).format(Date())
            var ok = 0
            val start = System.currentTimeMillis()
            var bytes = 0L
            for (a in list) try {
                adb.shell("am force-stop ${a.pkg}")
                val pkg = a.pkg
                val cmd = "su -c 'cd / && L=; for d in /data/data/$pkg /data/user_de/0/$pkg /sdcard/Android/data/$pkg; do " +
                        "[ -d \$d ] && L=\"\$L \${d#/}\"; done; [ -n \"\$L\" ] && tar -czf - --exclude=*/cache --exclude=*/code_cache \$L 2>/dev/null'"
                val out = newDownload("FlasherTool/appdata", "${pkg}_$stamp.tar.gz")
                val n = contentResolver.openOutputStream(out)!!.use { o -> adb.execTo(cmd, o) { d -> setProgress("備份資料 ${a.label}", d, 0) } }
                if (n < 100) { contentResolver.delete(out, null, null); log("❌ ${a.label}：沒有讀到資料"); continue }
                bytes += n
                ok++
                log("✅ ${a.label} → 下載/FlasherTool/appdata/${pkg}_$stamp.tar.gz（${mb(n)}）")
            } catch (e: Exception) { ErrorLog.w(e); log("❌ ${a.label}：${e.message}") }
            progStart = start
            progFinish("✅ App 資料備份完成 $ok／${list.size}", ok = ok > 0, bytes = bytes)
            log("💡 還原前要先在對方手機裝好同一個 App")
            addHistory("備份 App 資料", list.joinToString("、") { it.label }, ok > 0)
        }
    }

    private fun restoreAppData(a: AppInfo) {
        if (!requireConn()) return
        pickAction = { uri ->
            val name = uriName(uri)
            if (!name.endsWith(".tar.gz")) toast("請選 App 資料備份（.tar.gz）")
            else AlertDialog.Builder(this).setTitle("還原 App 資料")
                .setMessage("即將用\n\n  $name\n\n覆蓋 ${a.label} 目前的資料，確定嗎？\n（備份檔的套件名稱要跟 ${a.pkg} 相同）")
                .setPositiveButton("還原") { _, _ -> io.execute { doRestoreAppData(a, uri, name) } }
                .setNegativeButton("取消", null).show()
        }
        picker.launch(arrayOf("application/gzip", "application/x-gzip", "application/octet-stream", "*/*"))
    }

    private fun doRestoreAppData(a: AppInfo, uri: android.net.Uri, name: String) {
        log("\n=== ♻️ 還原 ${a.label} 的資料 ===")
        if (!name.startsWith(a.pkg + "_")) { log("❌ 備份檔「$name」不是 ${a.pkg} 的"); return }
        try {
            if (!adb.shell("su -c id 2>&1").contains("uid=0")) { log("❌ 需要 Root"); return }
            val pkg = a.pkg
            val remote = "/data/local/tmp/flasher_restore_$pkg.tar.gz"
            val size = uriSize(uri)
            contentResolver.openInputStream(uri)!!.use { inp ->
                adb.execIn("head -c $size > $remote", inp, size) { d -> setProgress("推送備份 ${a.label}", d, size) }
            }
            val script = "am force-stop $pkg; tar -xzf $remote -C / && u=\$(stat -c %u /data/data/$pkg) && chown -R \$u:\$u /data/data/$pkg && " +
                    "( [ -d /data/user_de/0/$pkg ] && chown -R \$u:\$u /data/user_de/0/$pkg; true ) && " +
                    "restorecon -RF /data/data/$pkg /data/user_de/0/$pkg 2>/dev/null; rm -f $remote; echo FLASHER_OK"
            val out = adb.shell("su -c '$script'")
            if (out.contains("FLASHER_OK")) {
                log("✅ 已還原 ${a.label}")
                progFinish("✅ 已還原 ${a.label} 的資料")
                addHistory("還原 App 資料", a.label, true)
            } else {
                log("❌ 還原失敗：${out.trim().takeLast(300)}")
                progFinish("❌ 還原失敗", ok = false)
                addHistory("還原 App 資料", "${a.label}：${out.trim().takeLast(100)}", false)
            }
        } catch (e: Exception) {
            ErrorLog.w(e)
            log("❌ 還原失敗：${e.message}")
            progFinish("❌ 還原失敗", ok = false)
        }
    }

    private fun chooseCategory(a: AppInfo) {
        val names = (Categories.names + appCats.values).distinct()
        val items = names + listOf("＋ 新分類…", "↩️ 清除手動分類（改回自動判斷）")
        AlertDialog.Builder(this).setTitle("${a.label} 的分類").setItems(items.toTypedArray()) { _, w ->
            when {
                w < names.size -> saveCategory(a.pkg, names[w])
                w == names.size -> {
                    val e = edit("分類名稱", InputType.TYPE_CLASS_TEXT)
                    AlertDialog.Builder(this).setTitle("新分類").setView(e)
                        .setPositiveButton("確定") { _, _ -> e.text.toString().trim().takeIf { it.isNotEmpty() }?.let { saveCategory(a.pkg, it) } }
                        .setNegativeButton("取消", null).show()
                }
                else -> saveCategory(a.pkg, null)
            }
        }.show()
    }

    /** 分類存在對方手機的 /sdcard/FlasherTool/app_categories.json，電腦版讀得到 */
    private fun saveCategory(pkg: String, cat: String?) {
        if (!requireConn()) return
        io.execute {
            try {
                val m = Categories.parse(adb.shell("cat ${Categories.REMOTE} 2>/dev/null"))
                if (cat == null) m.remove(pkg) else m[pkg] = cat
                val data = Categories.toJson(m).toByteArray(Charsets.UTF_8)
                adb.execIn("sh -c 'mkdir -p ${Categories.REMOTE_DIR} && head -c ${data.size} > ${Categories.REMOTE}'", data.inputStream(), data.size.toLong())
                appCats = m
                log("🏷 $pkg → ${cat ?: "自動判斷"}（已存到對方手機，電腦版也會套用）")
                main.post { renderCatChips(); renderApps() }
            } catch (e: Exception) {
                ErrorLog.w(e)
                log("❌ 儲存分類失敗：${e.message}")
            }
        }
    }

    // ------------------------------------------------------------------ 安裝 APK
    private val apkPicker = registerForActivityResult(androidx.activity.result.contract.ActivityResultContracts.OpenMultipleDocuments()) { uris ->
        if (uris.isNullOrEmpty()) return@registerForActivityResult
        val names = uris.joinToString("\n") { "  • ${uriName(it)}（${fmtSize(uriSize(it))}）" }
        AlertDialog.Builder(this).setTitle("安裝 APK")
            .setMessage("即將安裝到對方手機（已安裝的會直接更新）：\n\n$names\n\n目標：$connectedHost")
            .setPositiveButton("安裝") { _, _ -> io.execute { installApks(uris) } }
            .setNegativeButton("取消", null).show()
    }

    private fun pickApk() {
        if (!requireConn()) return
        apkPicker.launch(arrayOf("application/vnd.android.package-archive", "application/octet-stream", "application/zip", "*/*"))
    }

    private fun installApks(uris: List<android.net.Uri>) {
        var ok = 0
        var installBytes = 0L
        val installStart = System.currentTimeMillis()
        for ((i, u) in uris.withIndex()) {
            val name = uriName(u)
            if (name.lowercase().matches(Regex(".*\\.(apks|xapk|apkm|zip)$"))) {
                log("❯ 安裝分割安裝包 $name（${i + 1}/${uris.size}）")
                try {
                    val res = installSplit(u, name, "${i + 1}/${uris.size}")
                    if (res.contains("Success")) { ok++; installBytes += uriSize(u); log("✅ 已安裝 $name") }
                    else log("❌ 安裝 $name 失敗：${res.ifEmpty { "沒有回應" }}")
                } catch (e: Exception) {
                    ErrorLog.w(e)
                    log("❌ 安裝 $name 失敗：${e.message}")
                }
                continue
            }
            if (!name.lowercase().endsWith(".apk")) {
                log("⏭️ $name 不是 APK，略過")
                continue
            }
            log("❯ 安裝 $name（${i + 1}/${uris.size}）")
            try {
                val res = contentResolver.openFileDescriptor(u, "r")!!.use { pfd ->
                    val size = pfd.statSize
                    java.io.FileInputStream(pfd.fileDescriptor).use { input ->
                        adb.execIn("cmd package install -r -S $size", input, size) { d ->
                            setProgress("安裝 $name（${i + 1}/${uris.size}）", d, size)
                        }
                    }
                }.trim()
                if (res.contains("Success")) { ok++; installBytes += uriSize(u); log("✅ 已安裝 $name") }
                else log("❌ 安裝 $name 失敗：${res.ifEmpty { "沒有回應" }}")
            } catch (e: Exception) {
                ErrorLog.w(e)
                log("❌ 安裝 $name 失敗：${e.message}")
            }
        }
        progStart = installStart
        progFinish(if (ok == uris.size) "✅ APK 安裝完成 $ok／${uris.size}" else "⚠️ APK 安裝完成 $ok／${uris.size}", ok = ok > 0, bytes = installBytes)
        main.post { toast("安裝完成 $ok／${uris.size}"); loadApps() }
    }

    /** .apks／.xapk／.apkm：用安裝工作階段一次裝入 base 和所有 split APK */
    private fun installSplit(u: android.net.Uri, name: String, idx: String): String {
        contentResolver.openFileDescriptor(u, "r")!!.use { pfd ->
            val ch = java.io.FileInputStream(pfd.fileDescriptor).channel
            val zip = try { ChannelZip(ch, ch.size()) } catch (e: ZipFormatException) { throw java.io.IOException("不是有效的安裝包（${e.message}）；.apkm 若有加密請用 APKMirror Installer") }
            val apks = zip.entries.values.filter { it.name.lowercase().endsWith(".apk") && it.size > 0 }
            if (apks.isEmpty()) throw java.io.IOException("裡面沒有 APK")
            // XAPK 的 OBB 資料檔：manifest.json 的 expansions 指定位置，沒有就用 zip 裡 Android/obb/ 的路徑
            val obbs = mutableListOf<Pair<ChannelZip.Entry, String>>()
            zip["manifest.json"]?.let { m ->
                try {
                    val ex = org.json.JSONObject(String(zip.readBytes(m), Charsets.UTF_8)).optJSONArray("expansions")
                    for (i in 0 until (ex?.length() ?: 0)) {
                        val o = ex!!.getJSONObject(i)
                        val e = zip[o.optString("file")] ?: continue
                        val dst = o.optString("install_path").trimStart('/')
                        if (dst.isNotEmpty()) obbs += e to dst
                    }
                } catch (err: Exception) { ErrorLog.d(err) }
            }
            if (obbs.isEmpty()) zip.entries.values.filter { it.name.lowercase().let { n -> n.startsWith("android/obb/") && n.endsWith(".obb") } }
                .forEach { obbs += it to it.name }
            if (obbs.isNotEmpty()) log("📦 含 ${obbs.size} 個 OBB 資料檔，安裝完會放到對方的 Android/obb")
            val total = apks.sumOf { it.size }
            val created = adb.shell("cmd package install-create -r -S $total")
            val id = Regex("\\[(\\d+)]").find(created)?.groupValues?.get(1) ?: return created
            var done = 0L
            try {
                for ((k, e) in apks.withIndex()) {
                    val split = "${k}_" + e.name.substringAfterLast('/').replace(Regex("[^A-Za-z0-9._-]"), "_")
                    val r = zip.openStream(e).use { input ->
                        adb.execIn("cmd package install-write -S ${e.size} $id $split -", input, e.size) { d ->
                            setProgress("安裝 $name（$idx）", done + d, total)
                        }
                    }
                    if (!r.contains("Success")) throw java.io.IOException("寫入 ${e.name} 失敗：${r.trim()}")
                    done += e.size
                }
                val res = adb.shell("cmd package install-commit $id").trim()
                if (res.contains("Success")) for ((e, dst) in obbs) {
                    val remote = "/sdcard/" + dst.replace("'", "")
                    try {
                        zip.openStream(e).use { input ->
                            adb.execIn("sh -c 'mkdir -p \"${remote.substringBeforeLast('/')}\" && head -c ${e.size} > \"$remote\"'", input, e.size) { d ->
                                setProgress("放入 OBB ${remote.substringAfterLast('/')}", d, e.size)
                            }
                        }
                        val sz = adb.shell("stat -c %s \"$remote\"").trim().toLongOrNull()
                        log(if (sz == e.size) "📁 已放入 OBB：$remote" else "⚠️ OBB 大小不符（$sz／${e.size}）：$remote")
                    } catch (ex: Exception) {
                        ErrorLog.w(ex)
                        log("⚠️ OBB 推送失敗：$remote：${ex.message}")
                    }
                }
                return res
            } catch (e: Exception) {
                ErrorLog.w(e)
                try { adb.shell("cmd package install-abandon $id") } catch (err: Exception) { ErrorLog.d(err) }
                throw e
            }
        }
    }

    // ------------------------------------------------------------------ 備份 APK
    private fun safeName(s: String) = s.replace(Regex("[\\\\/:*?\"<>|\\s]+"), "_").take(60)

    /** 把對方的 App 備份成 APK（有分割 APK 的打包成 .apks，可以用「安裝 APK」裝回去） */
    private fun backupApk(a: AppInfo): Boolean {
        val paths = adb.shell("pm path ${a.pkg}").lines().mapNotNull { it.trim().removePrefix("package:").takeIf { p -> p.startsWith("/") } }
        if (paths.isEmpty()) { log("❌ ${a.label}：找不到 APK 路徑"); return false }
        val base = safeName(a.label) + (if (a.version.isNotEmpty()) "_v" + safeName(a.version) else "")
        val sizes = paths.map { adb.shell("stat -c %s '$it'").trim().toLongOrNull() ?: 0L }
        val total = sizes.sum()
        var done = 0L
        if (paths.size == 1) {
            val out = newDownload("FlasherTool/apk", "$base.apk")
            val n = contentResolver.openOutputStream(out)!!.use { o -> adb.execTo("cat '${paths[0]}'", o) { d -> setProgress("備份 ${a.label}", d, total) } }
            if (n <= 0) { contentResolver.delete(out, null, null); log("❌ ${a.label}：讀不到 APK"); return false }
            log("✅ ${a.label} → 下載/FlasherTool/apk/$base.apk（${mb(n)}）")
        } else {
            val out = newDownload("FlasherTool/apk", "$base.apks")
            contentResolver.openOutputStream(out)!!.use { o ->
                java.util.zip.ZipOutputStream(o).use { z ->
                    z.setLevel(0)
                    for ((i, p) in paths.withIndex()) {
                        z.putNextEntry(java.util.zip.ZipEntry(p.substringAfterLast('/')))
                        adb.execTo("cat '$p'", z) { d -> setProgress("備份 ${a.label}", done + d, total) }
                        z.closeEntry()
                        done += sizes[i]
                    }
                }
            }
            log("✅ ${a.label} → 下載/FlasherTool/apk/$base.apks（${paths.size} 個分割 APK）")
        }
        return true
    }

    private fun backupApks(list: List<AppInfo>) {
        if (!requireConn()) return
        io.execute {
            val start = System.currentTimeMillis()
            var ok = 0
            for (a in list) try { if (backupApk(a)) ok++ } catch (e: Exception) { ErrorLog.w(e); log("❌ ${a.label}：${e.message}") }
            progStart = start
            progFinish("✅ APK 備份完成 $ok／${list.size}：下載/FlasherTool/apk", ok = ok > 0)
            addHistory("備份 APK", list.joinToString("、") { it.label }, ok > 0)
        }
    }

    // ------------------------------------------------------------------ 批次操作
    private val selected = linkedSetOf<String>()
    private var lastShown: List<AppInfo> = emptyList()

    private fun selectAllShown() { lastShown.take(400).forEach { selected += it.pkg }; renderApps() }
    private lateinit var batchBar: LinearLayout
    private lateinit var batchLabel: TextView

    private fun toggleSelect(a: AppInfo) {
        if (!selected.add(a.pkg)) selected.remove(a.pkg)
        renderApps()
    }

    private fun updateBatchBar() {
        batchBar.visibility = if (selected.isEmpty()) View.GONE else View.VISIBLE
        batchLabel.text = "已選 ${selected.size} 個（點 App 可加選／取消）"
    }

    private fun batch(action: String) {
        val list = apps.filter { it.pkg in selected }
        if (list.isEmpty()) return
        val names = list.take(8).joinToString("、") { it.label } + if (list.size > 8) " 等 ${list.size} 個" else ""
        fun run(cmd: (String) -> String) {
            if (!requireConn()) return
            io.execute {
                var ok = 0
                for ((i, a) in list.withIndex()) {
                    setProgress("$action（${i + 1}/${list.size}）", i.toLong(), list.size.toLong())
                    val r = try { adb.shell(cmd(a.pkg)).trim() } catch (e: Exception) { ErrorLog.w(e); e.message ?: "" }
                    if (r.contains("Success") || r.contains("new state") || r.isEmpty()) ok++ else log("❌ ${a.label}：$r")
                }
                progFinish("✅ $action 完成 $ok／${list.size}", ok = ok > 0)
                log("✅ $action：$ok／${list.size}（$names）")
                addHistory("批次$action", names, ok > 0)
                selected.clear()
                main.post { loadApps() }
            }
        }
        when (action) {
            "停用" -> run { "pm disable-user --user 0 $it" }
            "啟用" -> run { "pm enable $it" }
            "移除" -> AlertDialog.Builder(this).setTitle("移除 ${list.size} 個 App？").setMessage("$names\n\n只移除目前使用者，系統 App 之後可用 cmd package install-existing 恢復。")
                .setPositiveButton("移除") { _, _ -> run { "pm uninstall --user 0 $it" } }.setNegativeButton("取消", null).show()
            "備份" -> { backupApks(list); selected.clear(); renderApps() }
            "備份資料" -> { backupAppData(list); selected.clear(); renderApps() }
        }
    }

    private fun runAppCmd(cmd: String) {
        if (!requireConn()) return
        log("❯ $cmd")
        io.execute {
            try {
                log(adb.shell(cmd).trim().ifEmpty { "完成" })
            } catch (e: Exception) {
                ErrorLog.w(e)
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
                ErrorLog.w(e)
                log("❌ ${e.message}")
            }
        }
    }

    // ------------------------------------------------------------------ 小工具
    private val hintShown = HashMap<Int, Long>()

    private fun log(msg: String) {
        logLine(msg)
        if (msg.startsWith("💡") || msg.startsWith("❯")) return
        val (rule, hint) = ErrorHints.explain(msg) ?: return
        val now = System.currentTimeMillis()
        synchronized(hintShown) {
            if (now - (hintShown[rule] ?: 0L) < 20_000) return
            hintShown[rule] = now
        }
        logLine("💡 $hint")
    }

    private fun logLine(msg: String) {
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
        insetTop = 0
        insetBottom = 0
        setPadding(dp(10), dp(6), dp(10), dp(6))
        setOnClickListener { onClick() }
    }

    override fun onDestroy() {
        super.onDestroy()
        io.execute { try { adb.disconnect() } catch (err: Exception) { ErrorLog.d(err) }; closeUsb() }
        io.shutdown()
        bg.shutdownNow()
    }
}

/** 不靠產生的 BuildConfig（AGP 8 預設關閉），從 PackageManager 讀版本號 */
object BuildConfigCompat {
    fun versionName(ctx: Context): String = try {
        ctx.packageManager.getPackageInfo(ctx.packageName, 0).versionName ?: ""
    } catch (err: Exception) {
        ErrorLog.d(err)
        ""
    }
}
