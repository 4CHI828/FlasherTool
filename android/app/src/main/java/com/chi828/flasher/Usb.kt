package com.chi828.flasher

import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.hardware.usb.UsbConstants
import android.hardware.usb.UsbDevice
import android.hardware.usb.UsbDeviceConnection
import android.hardware.usb.UsbEndpoint
import android.hardware.usb.UsbInterface
import android.hardware.usb.UsbManager
import java.io.Closeable
import java.io.IOException
import java.io.InputStream
import java.io.OutputStream

/** 透過 OTG 線找到的對方手機：ADB（系統／Recovery）或 Fastboot（Bootloader） */
data class UsbTarget(val device: UsbDevice, val iface: UsbInterface, val fastboot: Boolean) {
    val label: String
        get() = (device.productName ?: device.deviceName).let { if (fastboot) "$it（Fastboot）" else "$it（ADB）" }
}

object UsbFinder {
    private const val ACTION_PERMISSION = "com.chi828.flasher.USB_PERMISSION"

    /** ADB 介面：class 0xFF / subclass 0x42 / protocol 0x01；Fastboot：protocol 0x03 */
    fun find(context: Context): List<UsbTarget> {
        val um = context.getSystemService(Context.USB_SERVICE) as UsbManager
        val out = mutableListOf<UsbTarget>()
        for (dev in um.deviceList.values) {
            for (i in 0 until dev.interfaceCount) {
                val itf = dev.getInterface(i)
                if (itf.interfaceClass == 0xFF && itf.interfaceSubclass == 0x42 &&
                    (itf.interfaceProtocol == 0x01 || itf.interfaceProtocol == 0x03)
                ) {
                    out += UsbTarget(dev, itf, itf.interfaceProtocol == 0x03)
                }
            }
        }
        return out
    }

    /** 要求使用者允許存取這個 USB 裝置；在背景執行緒等待結果（最多 60 秒） */
    fun ensurePermission(context: Context, device: UsbDevice): Boolean {
        val um = context.getSystemService(Context.USB_SERVICE) as UsbManager
        if (um.hasPermission(device)) return true
        val pi = PendingIntent.getBroadcast(
            context, 0, Intent(ACTION_PERMISSION).setPackage(context.packageName),
            PendingIntent.FLAG_MUTABLE or PendingIntent.FLAG_UPDATE_CURRENT
        )
        um.requestPermission(device, pi)
        val end = System.currentTimeMillis() + 60_000
        while (System.currentTimeMillis() < end) {
            Thread.sleep(300)
            if (um.hasPermission(device)) return true
        }
        return false
    }

    fun open(context: Context, t: UsbTarget): UsbBulk {
        val um = context.getSystemService(Context.USB_SERVICE) as UsbManager
        val conn = um.openDevice(t.device) ?: throw IOException("無法開啟 USB 裝置")
        if (!conn.claimInterface(t.iface, true)) {
            conn.close()
            throw IOException("無法取得 USB 介面（可能被其他 App 佔用）")
        }
        var epIn: UsbEndpoint? = null
        var epOut: UsbEndpoint? = null
        for (i in 0 until t.iface.endpointCount) {
            val ep = t.iface.getEndpoint(i)
            if (ep.type != UsbConstants.USB_ENDPOINT_XFER_BULK) continue
            if (ep.direction == UsbConstants.USB_DIR_IN) epIn = ep else epOut = ep
        }
        if (epIn == null || epOut == null) {
            conn.close()
            throw IOException("找不到 USB 傳輸端點")
        }
        return UsbBulk(conn, t.iface, epIn, epOut)
    }
}

/** USB bulk 傳輸，包成 InputStream／OutputStream 給 ADB 用，也提供 Fastboot 用的原始讀寫 */
class UsbBulk(
    private val conn: UsbDeviceConnection,
    private val iface: UsbInterface,
    private val epIn: UsbEndpoint,
    private val epOut: UsbEndpoint,
) : Closeable {
    @Volatile var isOpen = true
        private set

    /** 一次傳送一段（太大就切成 16KB），回傳是否成功 */
    fun send(data: ByteArray, off: Int = 0, len: Int = data.size, timeout: Int = 10_000) {
        var o = off
        var left = len
        if (left == 0) {
            if (conn.bulkTransfer(epOut, data, 0, 0, timeout) < 0) throw IOException("USB 傳送失敗")
            return
        }
        while (left > 0) {
            val n = minOf(left, CHUNK)
            val w = conn.bulkTransfer(epOut, data, o, n, timeout)
            if (w < 0) {
                if (!isOpen) throw IOException("USB 已中斷")
                throw IOException("USB 傳送失敗")
            }
            o += w
            left -= w
        }
    }

    /** 丟掉 USB 管線裡上一次連線殘留的資料 */
    fun drain() {
        val buf = ByteArray(CHUNK)
        repeat(64) { if (conn.bulkTransfer(epIn, buf, buf.size, 50) <= 0) return }
    }

    /** 讀一次 bulk 傳輸（timeout 0 = 一直等到有資料或連線關閉） */
    fun receive(buf: ByteArray, timeout: Int = 0): Int {
        while (true) {
            if (!isOpen) throw IOException("USB 已中斷")
            val n = conn.bulkTransfer(epIn, buf, buf.size, if (timeout == 0) 1000 else timeout)
            if (n >= 0) return n
            if (timeout != 0) throw IOException("USB 讀取逾時")
        }
    }

    /** ADB 用：位元組串流 */
    val input: InputStream = object : InputStream() {
        private val buf = ByteArray(CHUNK)
        private var pos = 0
        private var len = 0

        override fun read(): Int {
            val one = ByteArray(1)
            return if (read(one, 0, 1) < 0) -1 else one[0].toInt() and 0xFF
        }

        override fun read(b: ByteArray, off: Int, l: Int): Int {
            if (l == 0) return 0
            while (pos >= len) {
                len = try { receive(buf) } catch (e: IOException) { return -1 }
                pos = 0
            }
            val c = minOf(l, len - pos)
            System.arraycopy(buf, pos, b, off, c)
            pos += c
            return c
        }
    }

    /**
     * ADB 用：libadb 每則訊息呼叫一次 write（24 位元組標頭＋內容）。
     * 手機端的 adbd 要求標頭單獨一次 USB 傳輸、內容另外傳，所以在這裡拆開。
     */
    val adbOutput: OutputStream = object : OutputStream() {
        override fun write(b: Int) = write(byteArrayOf(b.toByte()), 0, 1)
        override fun write(b: ByteArray, off: Int, len: Int) {
            synchronized(this) {
                if (len > 24) {
                    send(b, off, 24)
                    send(b, off + 24, len - 24)
                } else {
                    send(b, off, len)
                }
            }
        }
    }

    override fun close() {
        if (!isOpen) return
        isOpen = false
        try { conn.releaseInterface(iface) } catch (err: Exception) { ErrorLog.d(err) }
        try { conn.close() } catch (err: Exception) { ErrorLog.d(err) }
    }

    companion object {
        const val CHUNK = 16 * 1024
    }
}

class FastbootException(msg: String) : IOException(msg)

/** Fastboot 通訊協定（USB）：送出文字指令，回應是 OKAY／FAIL／INFO／DATA 開頭的字串 */
class Fastboot(private val usb: UsbBulk) : Closeable {

    /** 執行一個指令，回傳 OKAY 後面的內容；INFO 訊息交給 onInfo */
    fun command(cmd: String, onInfo: (String) -> Unit = {}, timeout: Int = 30_000): String {
        usb.send(cmd.toByteArray(Charsets.US_ASCII))
        return response(onInfo, timeout)
    }

    private fun response(onInfo: (String) -> Unit, timeout: Int): String {
        val buf = ByteArray(512)
        while (true) {
            val n = usb.receive(buf, timeout)
            val s = String(buf, 0, n, Charsets.US_ASCII)
            when {
                s.startsWith("OKAY") -> return s.substring(4)
                s.startsWith("FAIL") -> throw FastbootException(s.substring(4).ifEmpty { "FAIL" })
                s.startsWith("INFO") || s.startsWith("TEXT") -> onInfo(s.substring(4))
                s.startsWith("DATA") -> return s
                else -> onInfo(s)
            }
        }
    }

    fun getvar(name: String): String = try { command("getvar:$name").trim() } catch (e: FastbootException) { "" }

    /** 下載資料到手機的暫存區（download:XXXXXXXX → DATA → 資料 → OKAY） */
    fun download(input: InputStream, size: Long, onInfo: (String) -> Unit, progress: (Long) -> Unit) {
        val r = command("download:%08x".format(size), onInfo)
        if (!r.startsWith("DATA")) throw FastbootException("手機沒有回應 DATA：$r")
        val buf = ByteArray(1024 * 1024)
        var sent = 0L
        while (sent < size) {
            val n = input.read(buf, 0, minOf(buf.size.toLong(), size - sent).toInt())
            if (n < 0) throw IOException("檔案讀取中斷")
            usb.send(buf, 0, n, 60_000)
            sent += n
            progress(sent)
        }
        response(onInfo, 120_000)
    }

    /** 刷入一個分割區；A/B 機型且分割區有槽位時自動加上目前槽位的後綴 */
    fun flash(partition: String, input: InputStream, size: Long, onInfo: (String) -> Unit, progress: (Long) -> Unit): String {
        val max = parseNum(getvar("max-download-size"))
        if (max > 0 && size > max) {
            throw FastbootException("檔案 ${size / 1048576} MB 超過手機一次可接收的 ${max / 1048576} MB，這類大檔（system/super）請用電腦版刷入")
        }
        var target = partition
        if (getvar("has-slot:$partition") == "yes") {
            val slot = getvar("current-slot").removePrefix("_")
            if (slot.isNotEmpty()) target = "${partition}_$slot"
        }
        download(input, size, onInfo, progress)
        command("flash:$target", onInfo, 300_000)
        return target
    }

    /**
     * 刷入鏡像（檔案要能隨機讀取）：
     * - A/B 機型且分割區有槽位時自動加上目前槽位的後綴
     * - 動態分割區（system／vendor／product…）要在 Fastbootd，先依鏡像大小調整分割區
     * - 超過手機單次可接收大小時切成多段 sparse 依序刷入
     */
    fun flashImage(partition: String, ch: java.nio.channels.FileChannel, size: Long,
                   onInfo: (String) -> Unit, progress: (Long, Long) -> Unit): String {
        val max = parseNum(getvar("max-download-size"))
        var target = partition
        if (getvar("has-slot:$partition") == "yes") {
            val slot = getvar("current-slot").removePrefix("_")
            if (slot.isNotEmpty()) target = "${partition}_$slot"
        }
        if (getvar("is-logical:$target") == "yes") {
            if (getvar("is-userspace") != "yes") {
                throw FastbootException("「$partition」是動態分割區，要在 Fastbootd 模式刷：請按「Fastbootd」重開，再重新用 USB 連接")
            }
            val expanded = Sparse.expandedSize(ch, size)
            onInfo("調整動態分割區 $target 大小為 ${expanded / 1048576} MB")
            command("resize-logical-partition:$target:$expanded", onInfo, 60_000)
        }
        val pieces = Sparse.plan(ch, size, max)
        if (pieces == null) {
            download(java.nio.channels.Channels.newInputStream(ch.position(0)), size, onInfo) { progress(it, size) }
            command("flash:$target", onInfo, 300_000)
        } else {
            onInfo("檔案 ${size / 1048576} MB 超過單次上限 ${max / 1048576} MB，分成 ${pieces.size} 段傳送")
            val total = pieces.sumOf { it.size }
            var before = 0L
            for ((i, p) in pieces.withIndex()) {
                onInfo("第 ${i + 1}／${pieces.size} 段")
                download(p.open(ch), p.size, onInfo) { progress(before + it, total) }
                command("flash:$target", onInfo, 300_000)
                before += p.size
            }
        }
        return target
    }

    override fun close() = usb.close()

    companion object {
        fun parseNum(v: String): Long = try {
            val t = v.trim()
            if (t.startsWith("0x") || t.startsWith("0X")) t.substring(2).toLong(16) else t.toLong()
        } catch (err: Exception) {
            ErrorLog.d(err)
            0L
        }
    }
}
