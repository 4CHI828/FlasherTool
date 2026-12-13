package com.chi828.flasher

import android.content.Context
import android.os.Build
import android.sun.misc.BASE64Encoder
import android.sun.security.provider.X509Factory
import android.sun.security.x509.AlgorithmId
import android.sun.security.x509.CertificateAlgorithmId
import android.sun.security.x509.CertificateExtensions
import android.sun.security.x509.CertificateIssuerName
import android.sun.security.x509.CertificateSerialNumber
import android.sun.security.x509.CertificateSubjectName
import android.sun.security.x509.CertificateValidity
import android.sun.security.x509.CertificateVersion
import android.sun.security.x509.CertificateX509Key
import android.sun.security.x509.KeyIdentifier
import android.sun.security.x509.PrivateKeyUsageExtension
import android.sun.security.x509.SubjectKeyIdentifierExtension
import android.sun.security.x509.X500Name
import android.sun.security.x509.X509CertImpl
import android.sun.security.x509.X509CertInfo
import io.github.muntashirakon.adb.AbsAdbConnectionManager
import java.io.ByteArrayOutputStream
import java.io.File
import java.io.FileInputStream
import java.io.FileOutputStream
import java.security.KeyFactory
import java.security.KeyPairGenerator
import java.security.PrivateKey
import java.security.SecureRandom
import java.security.cert.Certificate
import java.security.cert.CertificateFactory
import java.security.spec.PKCS8EncodedKeySpec
import java.util.Date
import java.util.Random
import java.util.concurrent.TimeUnit

/**
 * 跟另一支手機的 adbd 溝通（Wi-Fi）。金鑰與憑證第一次產生後存在 App 私有資料夾，
 * 之後連線就用同一組，對方手機按過「一律允許」或配對過一次就不用再確認。
 */
class AdbManager private constructor(context: Context) : AbsAdbConnectionManager() {

    private val mKey: PrivateKey
    private val mCert: Certificate

    init {
        setApi(Build.VERSION.SDK_INT)
        setTimeout(15, TimeUnit.SECONDS)
        val keyFile = File(context.filesDir, "adb_private.key")
        val certFile = File(context.filesDir, "adb_cert.pem")
        if (keyFile.exists() && certFile.exists()) {
            val kf = KeyFactory.getInstance("RSA")
            mKey = kf.generatePrivate(PKCS8EncodedKeySpec(keyFile.readBytes()))
            mCert = FileInputStream(certFile).use { CertificateFactory.getInstance("X.509").generateCertificate(it) }
        } else {
            val gen = KeyPairGenerator.getInstance("RSA")
            gen.initialize(2048, SecureRandom())
            val pair = gen.generateKeyPair()
            mKey = pair.private
            val publicKey = pair.public
            val algorithm = "SHA512withRSA"
            val notBefore = Date()
            val notAfter = Date(System.currentTimeMillis() + 10L * 365 * 86400000L)
            val ext = CertificateExtensions()
            ext.set("SubjectKeyIdentifier", SubjectKeyIdentifierExtension(KeyIdentifier(publicKey).identifier))
            ext.set("PrivateKeyUsage", PrivateKeyUsageExtension(notBefore, notAfter))
            val name = X500Name("CN=FlasherTool Mobile")
            val info = X509CertInfo()
            info.set("version", CertificateVersion(2))
            info.set("serialNumber", CertificateSerialNumber(Random().nextInt() and Int.MAX_VALUE))
            info.set("algorithmID", CertificateAlgorithmId(AlgorithmId.get(algorithm)))
            info.set("subject", CertificateSubjectName(name))
            info.set("key", CertificateX509Key(publicKey))
            info.set("validity", CertificateValidity(notBefore, notAfter))
            info.set("issuer", CertificateIssuerName(name))
            info.set("extensions", ext)
            val cert = X509CertImpl(info)
            cert.sign(mKey, algorithm)
            mCert = cert
            FileOutputStream(keyFile).use { it.write(mKey.encoded) }
            FileOutputStream(certFile).use { os ->
                os.write(X509Factory.BEGIN_CERT.toByteArray())
                os.write('\n'.code)
                BASE64Encoder().encode(mCert.encoded, os)
                os.write('\n'.code)
                os.write(X509Factory.END_CERT.toByteArray())
            }
        }
    }

    override fun getPrivateKey(): PrivateKey = mKey
    override fun getCertificate(): Certificate = mCert
    override fun getDeviceName(): String = "FlasherTool-Mobile"

    /** 執行 shell 指令，回傳完整輸出（stdout＋stderr） */
    fun shell(cmd: String): String = String(readAll("shell:$cmd"), Charsets.UTF_8)

    /** 執行指令並取得原始位元組（例如 screencap -p 的 PNG） */
    fun exec(cmd: String): ByteArray = readAll("exec:$cmd")

    /** 對方目前的模式：device（系統）、recovery、sideload、bootloader…；不知道就回傳空字串 */
    val mode: String
        get() = try { adbConnection?.banner?.substringBefore(':').orEmpty() } catch (err: Exception) { ErrorLog.d(err); "" }

    /** 開 stream；對方剛連上時偶爾會拒絕第一個請求，稍等再試（最多 3 次） */
    private fun openRetry(dest: String): io.github.muntashirakon.adb.AdbStream {
        var last: Exception? = null
        repeat(3) {
            try {
                return openStream(dest)
            } catch (e: java.net.ConnectException) {
                last = e
                Thread.sleep(500)
            }
        }
        throw last!!
    }

    /** 開一個持續輸出的指令（例如 logcat），由呼叫端讀取並在結束時關閉 */
    fun openExec(cmd: String): io.github.muntashirakon.adb.AdbStream = openRetry("exec:$cmd")

    private fun readAll(dest: String): ByteArray {
        val stream = openRetry(dest)
        val out = ByteArrayOutputStream()
        stream.openInputStream().use { input ->
            val buf = ByteArray(64 * 1024)
            while (true) {
                val n = try {
                    input.read(buf)
                } catch (e: java.io.IOException) {
                    // libadb 在對方送完資料、關閉 stream 時會丟「Stream closed.」，這其實就是讀到結尾
                    if (stream.isClosed) -1 else throw e
                }
                if (n < 0) break
                out.write(buf, 0, n)
            }
        }
        // 對方已經關閉的 stream 不要再 close（libadb 會卡在等回應）
        if (!stream.isClosed) try { stream.close() } catch (err: Exception) { ErrorLog.d(err) }
        return out.toByteArray()
    }

    /** 執行指令並把輸出直接寫進 out（大檔案用，例如備份分割區），回傳位元組數 */
    fun execTo(cmd: String, out: java.io.OutputStream, progress: (Long) -> Unit = {}): Long {
        val stream = openRetry("exec:$cmd")
        var total = 0L
        stream.openInputStream().use { input ->
            val buf = ByteArray(256 * 1024)
            while (true) {
                val n = try {
                    input.read(buf)
                } catch (e: java.io.IOException) {
                    if (stream.isClosed) -1 else throw e
                }
                if (n < 0) break
                out.write(buf, 0, n)
                total += n
                progress(total)
            }
        }
        if (!stream.isClosed) try { stream.close() } catch (err: Exception) { ErrorLog.d(err) }
        return total
    }

    /**
     * 執行指令並把 input 的 size 個位元組送給它的標準輸入，再讀回輸出。
     * 指令要自己知道讀多少（例如 cmd package install -S 大小、head -c 大小 > 檔案）。
     */
    fun execIn(cmd: String, input: java.io.InputStream, size: Long, progress: (Long) -> Unit = {}): String {
        val stream = openRetry("exec:$cmd")
        val maxData = try { adbConnection?.maxData ?: 4096 } catch (err: Exception) { ErrorLog.d(err); 4096 }
        val output = stream.openOutputStream()
        val buf = ByteArray(maxData)
        var sent = 0L
        while (sent < size) {
            val n = input.read(buf, 0, minOf(buf.size.toLong(), size - sent).toInt())
            if (n < 0) throw java.io.IOException("檔案讀取中斷（$sent／$size）")
            output.write(buf, 0, n)
            sent += n
            progress(sent)
        }
        output.flush()
        val res = ByteArrayOutputStream()
        stream.openInputStream().use { inp ->
            val b = ByteArray(16 * 1024)
            while (true) {
                val n = try { inp.read(b) } catch (e: java.io.IOException) { if (stream.isClosed) -1 else throw e }
                if (n < 0) break
                res.write(b, 0, n)
            }
        }
        if (!stream.isClosed) try { stream.close() } catch (err: Exception) { ErrorLog.d(err) }
        return String(res.toByteArray(), Charsets.UTF_8)
    }

    /** 送出不需要讀回結果的服務（reboot:、tcpip: 等），送出後連線通常會中斷 */
    fun fire(dest: String): String {
        return try {
            String(readAll(dest), Charsets.UTF_8)
        } catch (e: Exception) {
            ErrorLog.w(e)
            ""
        }
    }

    /**
     * adb sideload（Recovery 的 Apply update from ADB）：開啟 sideload-host:大小:區塊 服務，
     * 手機會送出 8 位數的區塊編號要資料，電腦（這裡是我們）回傳該區塊，直到手機送出 DONEDONE。
     */
    fun sideload(pfd: android.os.ParcelFileDescriptor, size: Long, progress: (Long) -> Unit) {
        val block = 65536
        val stream = openRetry("sideload-host:$size:$block")
        val input = stream.openInputStream()
        val output = stream.openOutputStream()
        val channel = java.io.FileInputStream(pfd.fileDescriptor).channel
        val maxData = try { adbConnection?.maxData ?: 4096 } catch (err: Exception) { ErrorLog.d(err); 4096 }
        val req = ByteArray(8)
        val buf = java.nio.ByteBuffer.allocate(block)
        var sent = 0L
        val total = (size + block - 1) / block
        while (true) {
            var got = 0
            while (got < 8) {
                val n = try { input.read(req, got, 8 - got) } catch (e: java.io.IOException) { -1 }
                if (n < 0) {
                    if (sent >= total) return  // 手機收完直接關閉
                    throw java.io.IOException("Sideload 連線中斷（已傳 $sent／$total 區塊）")
                }
                got += n
            }
            val s = String(req, Charsets.US_ASCII)
            if (s == "DONEDONE") break
            if (s == "FAILFAIL") throw java.io.IOException("手機回報 Sideload 失敗")
            val idx = s.trim().toLongOrNull() ?: throw java.io.IOException("看不懂手機的要求：$s")
            val offset = idx * block
            if (offset >= size) throw java.io.IOException("手機要求的區塊超出檔案範圍")
            val len = minOf(block.toLong(), size - offset).toInt()
            buf.clear(); buf.limit(len)
            var pos = offset
            while (buf.hasRemaining()) {
                val r = channel.read(buf, pos)
                if (r < 0) throw java.io.IOException("檔案讀取中斷")
                pos += r
            }
            var o = 0
            while (o < len) {  // 每次最多送 maxData，避免一次送出多個 WRTE
                val n = minOf(maxData, len - o)
                output.write(buf.array(), o, n)
                o += n
            }
            output.flush()
            sent++
            progress(minOf(size, (idx + 1) * block))
        }
        if (!stream.isClosed) try { stream.close() } catch (err: Exception) { ErrorLog.d(err) }
    }

    companion object {
        @Volatile private var instance: AdbManager? = null
        fun get(context: Context): AdbManager =
            instance ?: synchronized(this) { instance ?: AdbManager(context.applicationContext).also { instance = it } }
    }
}
