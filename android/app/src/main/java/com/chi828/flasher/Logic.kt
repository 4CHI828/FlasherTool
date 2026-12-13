package com.chi828.flasher

import org.json.JSONObject
import java.io.File

/** 錯誤訊息的中文說明（對應電腦版的 ERROR_HINTS，文字改成手機版的操作方式） */
object ErrorHints {
    private val rules: List<Pair<Regex, String>> = listOf(
        "not allowed in lock(ed)? state|flashing is not allowed|Device is locked|locked device" to
            "Bootloader 還是鎖定狀態，不能刷入。請先在「⚡ 刷機」頁按「🔓 解鎖 Bootloader」（會清除對方所有資料）。",
        "no such partition|partition (does not exist|not found)|Couldn't parse partition size|unknown partition" to
            "對方沒有這個分割區：可能選錯了檔案、對方不是 A/B 機型，或 system／vendor 這類動態分割區要在 Fastbootd 模式刷（按「Fastbootd」重開）。",
        "partition table doesn't exist" to
            "分割區表讀不到：請確認對方在 Bootloader（Fastboot）模式，換一條 OTG 線再試。",
        "AdbPairingRequired|pairing required|not paired" to
            "這支手機還沒配對：請在對方「開發人員選項 → 無線偵錯 → 使用配對碼配對裝置」，在「連線」頁輸入配對碼。",
        "actively rejected" to
            "對方拒絕了這個請求：最常見的原因是對方停在 Recovery 的「Apply update from ADB」（Sideload）畫面，這個模式只接受傳 ROM。要讀資訊或下指令，請讓對方回到系統或 Recovery 主畫面；要刷 ROM 就直接用「Sideload ROM」。",
        "Connection refused|ECONNREFUSED" to
            "對方拒絕連線：確認對方已開啟「無線偵錯」，而且 IP 與連接埠正確（無線偵錯的連接埠每次開啟都會變）。",
        "timed out|SocketTimeout|EHOSTUNREACH|No route to host|Network is unreachable" to
            "連不到對方：兩支手機要在同一個 Wi-Fi，訪客網路或 AP 隔離會擋住；也可以改用 OTG 線連接。",
        "unauthorized|USB 權限" to
            "對方還沒允許這支手機偵錯：請看對方螢幕，勾選「一律允許」後按「允許」；沒跳出來就把 OTG 線拔掉重插。",
        "device offline" to
            "對方顯示離線：把 OTG 線拔掉重插；還是不行就到對方「開發人員選項」撤銷 USB 偵錯授權後重新允許。",
        "Invalid sparse file format|too many links|Size too large|sparse.*error" to
            "鏡像檔格式或大小不對：可能下載不完整，或這個檔案不是給 Fastboot 刷的（例如要 Sideload 的 zip）。",
        "signature verification failed|E:footer is wrong|verification failed" to
            "ROM 簽章驗證失敗：官方 Recovery 只接受官方簽章的更新包，第三方 ROM 要先刷入第三方 Recovery。",
        "Sideload 連線中斷|sideload connection failed" to
            "Sideload 連線中斷：確認對方停在 Recovery 的「Apply update from ADB」畫面，兩支手機電量足夠、OTG 線沒有鬆動，再重新開始。",
        "unknown command" to
            "對方的 Bootloader 不支援這個指令：不同品牌指令不同（例如小米解鎖要用官方工具）。",
        "Bulk transfer|USB 傳輸|bulkTransfer|Broken pipe" to
            "USB 傳輸失敗：換一條 OTG 線或轉接頭，避開 USB Hub；兩支手機都不要進入省電模式。",
        "set_active.*(not supported|unknown)|Slot.*not supported" to
            "對方不是 A/B 機型，沒有 A／B 槽位可以切換。",
        "su: not found|su: inaccessible|su: .*denied" to
            "權限不足：這個動作需要 Root，請確認對方已 Root，並在 Magisk／KernelSU 允許「Shell」的 Root 請求。",
        "INSTALL_FAILED_VERSION_DOWNGRADE" to
            "對方已裝了更新的版本，不能降版安裝：先移除舊的 App 再安裝。",
        "INSTALL_FAILED_UPDATE_INCOMPATIBLE|INSTALL_FAILED_SHARED_USER_INCOMPATIBLE|signatures do not match" to
            "簽章和對方已安裝的版本不同（例如官方版換成修改版）：先移除原本的 App 再安裝（資料會清除）。",
        "INSTALL_FAILED_INSUFFICIENT_STORAGE" to
            "對方的儲存空間不足：先清出空間再安裝。",
        "INSTALL_FAILED_NO_MATCHING_ABIS|INSTALL_FAILED_CPU_ABI_INCOMPATIBLE" to
            "這個 APK 不支援對方的 CPU（例如只有 x86 或 32 位元版本）：請下載 arm64-v8a 版本。",
        "INSTALL_FAILED_OLDER_SDK|requires newer sdk" to
            "對方的 Android 版本太舊，這個 App 不支援。",
        "INSTALL_PARSE_FAILED|INSTALL_FAILED_INVALID_APK" to
            "APK 檔案損壞或不完整：請重新下載；.apks／.xapk 這類分割安裝包要先解壓縮。",
        "INSTALL_FAILED_USER_RESTRICTED|INSTALL_FAILED_VERIFICATION_FAILURE" to
            "對方拒絕了安裝：請看對方螢幕按「允許」，小米等機型要在開發人員選項開啟「USB 安裝」。",
        "INSTALL_FAILED_ALREADY_EXISTS" to
            "對方已經裝了這個 App：會自動用覆蓋安裝，若仍失敗請先移除。",
    ).map { (p, h) -> Regex(p, RegexOption.IGNORE_CASE) to h }

    /** 回傳 (規則編號, 中文說明)，找不到對應就回傳 null */
    fun explain(line: String): Pair<Int, String>? {
        for ((i, r) in rules.withIndex()) if (r.first.containsMatchIn(line)) return i to r.second
        return null
    }
}

/** App 清單的一筆資料（對應 flasher_helper.jar 的輸出欄位） */
data class AppInfo(
    val pkg: String,
    val label: String,
    val version: String = "",
    val code: Long = 0,
    val system: Boolean = false,
    val enabled: Boolean = true,
    val firstInstall: Long = 0,
    val lastUpdate: Long = 0,
    val size: Long = 0,
)

object AppParse {
    /** 解析 AppLister 的輸出；沒有標頭就回傳 null（改用 pm list） */
    fun parse(text: String): List<AppInfo>? {
        val lines = text.lines()
        val start = lines.indexOfFirst { it.startsWith("FLASHER_APPS\t") }
        if (start < 0) return null
        val out = mutableListOf<AppInfo>()
        for (l in lines.drop(start + 1)) {
            if (l.startsWith("FLASHER_END")) break
            val f = l.trimEnd('\r').split('\t')
            if (f.size < 9 || f[0].isBlank()) continue
            out += AppInfo(
                pkg = f[0], label = f[1].ifBlank { f[0] }, version = f[2], code = f[3].toLongOrNull() ?: 0,
                system = f[4] == "1", enabled = f[5] != "0", firstInstall = f[6].toLongOrNull() ?: 0,
                lastUpdate = f[7].toLongOrNull() ?: 0, size = f[8].toLongOrNull() ?: 0,
            )
        }
        return out
    }

    /** pm list packages 的輸出 → 套件名稱集合 */
    fun pmList(text: String): Set<String> =
        text.lines().mapNotNull { it.trim().removePrefix("package:").takeIf { p -> p.isNotEmpty() && !p.contains(" ") } }.toSet()
}

/** App 分類，規則與電腦版的 DEFAULT_CAT_RULES 相同；手動分類存在對方手機 /sdcard/FlasherTool/app_categories.json，兩邊共用 */
object Categories {
    const val REMOTE_DIR = "/sdcard/FlasherTool"
    const val REMOTE = "$REMOTE_DIR/app_categories.json"

    data class Rule(val name: String, val pkgs: Set<String>, val keywords: List<String>)

    val rules = listOf(
        Rule("市場", setOf("co.tech.apkgames", "com.apkpure.aegon", "com.liteapks.androidapps", "com.android.vending",
            "com.revanced.net.revancedmanager"),
            listOf("apk", "store", "market", "revanced", "商店", "市集")),
        Rule("系統", setOf("ccc71.at.free", "com.catalinagroup.callrecorder", "com.catalinagroup.callrecorder.helper",
            "com.chiller3.bcr", "com.topjohnwu.magisk", "me.weishu.kernelsu", "me.bmax.apatch",
            "io.chaldeaprjkt.gamespace", "org.lunaris.dolby", "com.android.axion.sandbox",
            "com.google.android.apps.safetyhub"),
            listOf("magisk", "kernelsu", "apatch", "root", "battery", "recorder", "dolby", "安全", "電池", "錄音")),
        Rule("影音", setOf("com.hgplayer.app", "cc.astron.player", "com.codex.publicmediadownloader",
            "com.google.android.apps.photos", "com.android.camera", "com.caf.fmradio", "com.google.android.youtube"),
            listOf("player", "video", "music", "camera", "photo", "gallery", "radio", "youtube", "播放", "影音", "音樂", "相機", "相簿")),
        Rule("網路", setOf("alook.browser", "com.google.android.googlequicksearchbox", "com.google.android.apps.bard",
            "org.zwanoo.android.speedtest", "com.overlook.android.fing", "com.idea.share"),
            listOf("browser", "speedtest", "wifi", "vpn", "share", "瀏覽器", "網路")),
        Rule("導航天氣", setOf("com.kingwaytek.naviking3d", "tw.com.ainvest.outpack", "de.mdiener.rain.usa",
            "com.droid27.sensev2flipclockweather", "com.google.android.apps.weather", "com.t11.skyview",
            "com.google.android.apps.maps"),
            listOf("navi", "map", "weather", "rain", "導航", "天氣", "氣象", "測速")),
        Rule("社群", setOf("com.facebook.katana", "com.instagram.android", "com.phantom.checker", "jp.naver.line.android",
            "com.facebook.orca", "org.telegram.messenger", "com.whatsapp", "com.discord"),
            listOf("facebook", "instagram", "whatsapp", "telegram", "messenger", "threads", "twitter", "discord")),
        Rule("工具", setOf("com.estrongs.android.pop", "com.google.android.apps.nbu.files", "com.google.android.calculator",
            "com.google.android.calendar", "com.google.android.deskclock", "com.google.android.contacts",
            "com.clover.daysmatter"),
            listOf("file", "calculator", "calendar", "clock", "contacts", "notes", "檔案", "計算機", "日曆", "時鐘")),
    )

    val names get() = rules.map { it.name }

    /** 依規則猜分類；猜不到回傳空字串（系統 App 只看套件清單，不比對關鍵字） */
    fun guess(pkg: String, label: String, system: Boolean): String {
        rules.firstOrNull { pkg in it.pkgs }?.let { return it.name }
        if (system) return ""
        val text = "$pkg\n$label".lowercase()
        for (r in rules) for (k in r.keywords) {
            val hit = try { Regex(k.lowercase()).containsMatchIn(text) } catch (err: Exception) { ErrorLog.d(err); text.contains(k.lowercase()) }
            if (hit) return r.name
        }
        return ""
    }

    fun parse(json: String): MutableMap<String, String> {
        val m = mutableMapOf<String, String>()
        try {
            val o = JSONObject(json.trim().ifEmpty { "{}" })
            for (k in o.keys()) { val v = o.optString(k); if (v.isNotEmpty()) m[k] = v }
        } catch (err: Exception) { ErrorLog.d(err) }
        return m
    }

    fun toJson(m: Map<String, String>): String {
        val o = JSONObject()
        m.toSortedMap().forEach { (k, v) -> o.put(k, v) }
        return o.toString(1)
    }

    private val palette = listOf("#0EA5E9", "#F59E0B", "#10B981", "#8B5CF6", "#EF4444", "#14B8A6", "#EC4899", "#84CC16")

    fun color(name: String): String {
        val i = names.indexOf(name)
        return if (i >= 0) palette[i % palette.size] else palette[(name.hashCode() and 0x7fffffff) % palette.size]
    }
}

/** ROM（zip）檢查：機型、Android 版本、檔案是否完整 */
data class RomInfo(
    val error: String? = null,          // 有值代表檔案壞掉，不能刷
    val devices: List<String> = emptyList(),
    val android: String = "",
    val patch: String = "",
    val type: String = "",
    val warnings: List<String> = emptyList(),
) {
    fun summary(): String {
        val parts = mutableListOf<String>()
        if (devices.isNotEmpty()) parts += "適用機型：${devices.joinToString("、")}"
        if (android.isNotEmpty()) parts += "Android $android"
        if (patch.isNotEmpty()) parts += "安全性更新 $patch"
        if (type.isNotEmpty()) parts += type
        return parts.joinToString("　")
    }

    /** 已知對方機型代號時，判斷是否符合；不知道就回傳 null */
    fun matches(device: String?): Boolean? {
        if (device.isNullOrBlank() || devices.isEmpty()) return null
        return devices.any { it.equals(device, true) }
    }
}

/** zip 格式錯誤（檔案壞掉或下載不完整） */
class ZipFormatException(msg: String) : Exception(msg)

/**
 * 只靠 FileChannel 讀 zip（支援 ZIP64、超過 4GB 的 ROM）。
 * 不用 java.util.zip.ZipFile，因為從檔案挑選器拿到的檔案常常沒有路徑可以開（/proc/self/fd 會被拒絕）。
 */
class ChannelZip(private val ch: java.nio.channels.FileChannel, private val length: Long = ch.size()) {
    class Entry(val name: String, val method: Int, val compSize: Long, val size: Long, val localOffset: Long)

    val entries = LinkedHashMap<String, Entry>()
    private var cdOffset = 0L

    private fun read(pos: Long, len: Int): java.nio.ByteBuffer {
        if (pos < 0 || pos + len > length) throw ZipFormatException("資料超出檔案範圍，檔案下載不完整")
        val b = java.nio.ByteBuffer.allocate(len).order(java.nio.ByteOrder.LITTLE_ENDIAN)
        var p = pos
        while (b.hasRemaining()) { val n = ch.read(b, p); if (n < 0) throw ZipFormatException("檔案提早結束，下載不完整"); p += n }
        b.flip()
        return b
    }

    private fun u16(b: java.nio.ByteBuffer, i: Int) = b.getShort(i).toInt() and 0xffff
    private fun u32(b: java.nio.ByteBuffer, i: Int) = b.getInt(i).toLong() and 0xffffffffL

    init {
        if (length < 22) throw ZipFormatException("檔案太小，不是 zip")
        val tailLen = minOf(length, 65_557L).toInt()
        val tailPos = length - tailLen
        val tail = read(tailPos, tailLen)
        var e = -1
        for (i in tailLen - 22 downTo 0) if (tail.getInt(i) == 0x06054b50) { e = i; break }
        if (e < 0) throw ZipFormatException("找不到 zip 結尾目錄，檔案下載不完整或不是 zip")
        var count = u16(tail, e + 10).toLong()
        var cdSize = u32(tail, e + 12)
        cdOffset = u32(tail, e + 16)
        val eocdPos = tailPos + e
        if (count == 0xffffL || cdSize == 0xffffffffL || cdOffset == 0xffffffffL) {
            if (eocdPos < 20) throw ZipFormatException("ZIP64 結尾目錄不完整")
            val loc = read(eocdPos - 20, 20)
            if (loc.getInt(0) != 0x07064b50) throw ZipFormatException("ZIP64 結尾目錄不完整")
            val z = read(loc.getLong(8), 56)
            if (z.getInt(0) != 0x06064b50) throw ZipFormatException("ZIP64 結尾目錄損壞")
            count = z.getLong(32); cdSize = z.getLong(40); cdOffset = z.getLong(48)
        }
        if (cdOffset < 0 || cdSize < 0 || cdOffset + cdSize > eocdPos) throw ZipFormatException("中央目錄超出檔案範圍，檔案下載不完整")
        if (cdSize > 64L shl 20) throw ZipFormatException("中央目錄太大，檔案可能損壞")
        val cd = read(cdOffset, cdSize.toInt())
        var p = 0
        for (k in 0 until count) {
            if (p + 46 > cd.limit() || cd.getInt(p) != 0x02014b50) throw ZipFormatException("中央目錄損壞")
            val method = u16(cd, p + 10)
            var comp = u32(cd, p + 20); var size = u32(cd, p + 24)
            val nl = u16(cd, p + 28); val xl = u16(cd, p + 30); val cl = u16(cd, p + 32)
            var off = u32(cd, p + 42)
            if (p + 46 + nl + xl > cd.limit()) throw ZipFormatException("中央目錄損壞")
            val nameBytes = ByteArray(nl); cd.position(p + 46); cd.get(nameBytes)
            var x = p + 46 + nl
            val xEnd = x + xl
            while (x + 4 <= xEnd) {
                val id = u16(cd, x); val len = u16(cd, x + 2)
                if (id == 1) {
                    var q = x + 4
                    if (size == 0xffffffffL) { size = cd.getLong(q); q += 8 }
                    if (comp == 0xffffffffL) { comp = cd.getLong(q); q += 8 }
                    if (off == 0xffffffffL) { off = cd.getLong(q) }
                }
                x += 4 + len
            }
            val name = String(nameBytes, Charsets.UTF_8)
            entries[name] = Entry(name, method, comp, size, off)
            p += 46 + nl + xl + cl
        }
    }

    operator fun get(name: String) = entries[name]

    /** 資料起點；同時檢查資料有沒有超出檔案（下載不完整） */
    fun dataStart(e: Entry): Long {
        val h = read(e.localOffset, 30)
        if (h.getInt(0) != 0x04034b50) throw ZipFormatException("${e.name} 的檔頭損壞")
        val start = e.localOffset + 30 + u16(h, 26) + u16(h, 28)
        if (start + e.compSize > cdOffset) throw ZipFormatException("${e.name} 超出檔案範圍，檔案下載不完整")
        return start
    }

    fun readBytes(e: Entry, max: Int = 4 shl 20): ByteArray {
        val start = dataStart(e)
        return when (e.method) {
            0 -> { val n = minOf(e.size, max.toLong()).toInt(); val b = read(start, n); ByteArray(n).also { b.get(it) } }
            8 -> {
                val comp = read(start, minOf(e.compSize, 64L shl 20).toInt())
                val inf = java.util.zip.Inflater(true)
                val src = ByteArray(comp.remaining()).also { comp.get(it) }
                inf.setInput(src)
                val out = java.io.ByteArrayOutputStream()
                val buf = ByteArray(64 * 1024)
                try {
                    while (!inf.finished() && out.size() < max) {
                        val n = inf.inflate(buf)
                        if (n == 0 && (inf.needsInput() || inf.needsDictionary())) break
                        out.write(buf, 0, n)
                    }
                } catch (ex: java.util.zip.DataFormatException) {
                    throw ZipFormatException("${e.name} 解壓縮失敗，檔案損壞")
                } finally { inf.end() }
                out.toByteArray()
            }
            else -> throw ZipFormatException("${e.name} 使用不支援的壓縮方式（${e.method}）")
        }
    }

    /** 串流讀取一個檔案（大檔也不會整個讀進記憶體） */
    fun openStream(e: Entry): java.io.InputStream {
        val raw = ChannelRangeStream(ch, dataStart(e), e.compSize)
        return when (e.method) {
            0 -> raw
            8 -> java.util.zip.InflaterInputStream(raw.buffered(1 shl 16), java.util.zip.Inflater(true), 1 shl 16)
            else -> throw ZipFormatException("${e.name} 使用不支援的壓縮方式（${e.method}）")
        }
    }

    fun text(name: String): String? = this[name]?.let { String(readBytes(it), Charsets.UTF_8) }
}

object RomCheck {
    private val assertRe = Regex("getprop\\(\"ro\\.(?:product\\.device|build\\.product|product\\.vendor\\.device)\"\\)\\s*==\\s*\"([^\"]+)\"")
    private val abortRe = Regex("This package is for (?:device|\")[: ]*([A-Za-z0-9_,\\- ]+)")

    fun read(file: File): RomInfo = java.io.RandomAccessFile(file, "r").use { read(it.channel, file.length()) }

    /** 讀取錯誤（例如沒有權限）會丟 IOException，由呼叫端決定略過；格式錯誤會回傳 error */
    fun read(ch: java.nio.channels.FileChannel, length: Long): RomInfo = try {
        readZip(ChannelZip(ch, length), length)
    } catch (e: ZipFormatException) {
        RomInfo(error = e.message)
    }

    private fun readZip(z: ChannelZip, length: Long): RomInfo {
        if (z.entries.isEmpty()) return RomInfo(error = "zip 裡面沒有任何檔案")
        val warnings = mutableListOf<String>()
        val devices = linkedSetOf<String>()
        var android = ""; var patch = ""; var type = ""

        z.text("META-INF/com/android/metadata")?.let { t ->
            val props = t.lines()
                .mapNotNull { l -> l.indexOf('=').takeIf { it > 0 }?.let { l.substring(0, it).trim() to l.substring(it + 1).trim() } }.toMap()
            props["pre-device"]?.split(',')?.map { it.trim() }?.filter { it.isNotEmpty() }?.let { devices += it }
            android = props["post-build"]?.substringAfter(':', "")?.substringBefore('/')?.takeIf { it.isNotBlank() } ?: ""
            patch = props["post-security-patch-level"] ?: ""
            type = when (props["ota-type"]) { "AB" -> "A/B 完整包"; "BLOCK" -> "非 A/B 完整包"; else -> "" }
            if (props.containsKey("pre-build")) {
                type = "增量更新包"
                warnings += "這是增量（Incremental）更新包，只能套用在特定的舊版本上，刷錯版本會失敗。"
            }
        }
        val script = z.text("META-INF/com/google/android/updater-script")
        if (script != null) {
            assertRe.findAll(script).forEach { devices += it.groupValues[1] }
            abortRe.findAll(script).forEach { m -> m.groupValues[1].split(',').map { it.trim() }.filter { it.isNotEmpty() }.forEach { devices += it } }
            if (type.isEmpty()) type = "Recovery 刷機包"
        }
        val payload = z["payload.bin"]
        if (payload != null) {
            if (payload.method != 0) warnings += "payload.bin 被壓縮過，Recovery 可能無法直接讀取。"
            val propsSize = z.text("payload_properties.txt")?.lines()?.firstOrNull { it.startsWith("FILE_SIZE=") }
                ?.substringAfter('=')?.trim()?.toLongOrNull()
            if (propsSize != null && propsSize != payload.size)
                return RomInfo(error = "payload.bin 大小（${payload.size}）和 payload_properties.txt 記載的（$propsSize）不同，檔案可能損壞")
            if (payload.size > length) return RomInfo(error = "payload.bin 比整個檔案還大，下載不完整")
            z.dataStart(payload)   // 檢查資料是否完整在檔案裡
            if (payload.method == 0) {
                val head = z.readBytes(payload, 4)
                if (String(head, Charsets.US_ASCII) != "CrAU") return RomInfo(error = "payload.bin 開頭不對，不是有效的 OTA 檔案")
            }
        }
        z.text("android-info.txt")?.let { s ->
            Regex("require (?:board|product)=([^\\s|]+(?:\\|[^\\s|]+)*)").findAll(s).forEach { m -> m.groupValues[1].split('|').forEach { devices += it } }
            warnings += "這是 Fastboot 用的鏡像套件（含 android-info.txt），不能用 Sideload 刷：請解壓縮後用「一次刷多個鏡像」。"
            if (type.isEmpty()) type = "Fastboot 鏡像套件"
        }
        if (payload == null && script == null && z["META-INF/com/google/android/update-binary"] == null && z["android-info.txt"] == null)
            warnings += "找不到 payload.bin 或 updater-script，看起來不是 ROM 刷機包。"
        return RomInfo(devices = devices.toList(), android = android, patch = patch, type = type, warnings = warnings)
    }
}
