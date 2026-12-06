package com.chi828.flasher

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.io.RandomAccessFile
import java.util.zip.CRC32
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

class LogicTest {

    @Test fun errorHints() {
        assertNotNull(ErrorHints.explain("FAILED (remote: 'Flashing is not allowed in Lock State')"))
        assertTrue(ErrorHints.explain("Failure [INSTALL_FAILED_VERSION_DOWNGRADE: Downgrade detected]")!!.second.contains("降版"))
        assertNull(ErrorHints.explain("✅ 完成"))
    }

    @Test fun parseAppLister() {
        val text = "junk\nFLASHER_APPS\t1\t2\ncom.a\tApp A\t1.0\t10\t0\t1\t100\t200\t3000\n" +
                "com.android.settings\t設定\t14\t34\t1\t0\t1\t2\t5\nFLASHER_END\n"
        val list = AppParse.parse(text)!!
        assertEquals(2, list.size)
        assertEquals("App A", list[0].label)
        assertTrue(list[1].system); assertFalse(list[1].enabled)
        assertEquals(3000, list[0].size)
        assertNull(AppParse.parse("package:com.a"))
        assertEquals(setOf("com.a", "com.b"), AppParse.pmList("package:com.a\npackage:com.b\n"))
    }

    @Test fun categories() {
        assertEquals("社群", Categories.guess("jp.naver.line.android", "LINE", false))
        assertEquals("影音", Categories.guess("com.example.videoplayer", "My Player", false))
        assertEquals("", Categories.guess("com.android.phone.player", "x", true))  // 系統 App 不比對關鍵字
        val m = Categories.parse("{\"com.a\":\"工具\",\"com.b\":\"\"}")
        assertEquals(mapOf("com.a" to "工具"), m)
        assertEquals(m, Categories.parse(Categories.toJson(m)))
    }

    private fun zip(file: File, build: ZipOutputStream.() -> Unit) = ZipOutputStream(file.outputStream()).use { it.build() }

    private fun ZipOutputStream.text(name: String, s: String) { putNextEntry(ZipEntry(name)); write(s.toByteArray()); closeEntry() }

    private fun ZipOutputStream.stored(name: String, data: ByteArray) {
        val e = ZipEntry(name).apply {
            method = ZipEntry.STORED; size = data.size.toLong(); compressedSize = data.size.toLong()
            crc = CRC32().apply { update(data) }.value
        }
        putNextEntry(e); write(data); closeEntry()
    }

    @Test fun romAbOta() {
        val f = File.createTempFile("rom", ".zip")
        val payload = "CrAU".toByteArray() + ByteArray(1000)
        zip(f) {
            text("META-INF/com/android/metadata", "ota-type=AB\npre-device=redfin\npost-build=google/redfin/redfin:14/UQ1A/1:user/release-keys\npost-security-patch-level=2024-01-05\n")
            text("payload_properties.txt", "FILE_HASH=x\nFILE_SIZE=${payload.size}\n")
            stored("payload.bin", payload)
        }
        val info = RomCheck.read(f)
        assertNull(info.error)
        assertEquals(listOf("redfin"), info.devices)
        assertEquals("14", info.android)
        assertEquals(true, info.matches("REDFIN"))
        assertEquals(false, info.matches("bramble"))
        assertNull(info.matches(null))

        // 截斷的檔案（下載不完整）
        RandomAccessFile(f, "rw").use { it.setLength(f.length() - 30) }
        assertNotNull(RomCheck.read(f).error)
        f.delete()
    }

    @Test fun romUpdaterScript() {
        val f = File.createTempFile("rom", ".zip")
        zip(f) {
            text("META-INF/com/google/android/update-binary", "#!")
            text("META-INF/com/google/android/updater-script",
                "assert(getprop(\"ro.product.device\") == \"lisa\" || getprop(\"ro.build.product\") == \"lisa\" || abort(\"E3004: This package is for device: lisa; this device is \" + getprop(\"ro.product.device\") + \".\"););")
        }
        val info = RomCheck.read(f)
        assertNull(info.error)
        assertEquals(listOf("lisa"), info.devices)
        assertTrue(info.warnings.isEmpty())
        f.delete()
    }

    @Test fun romBadPayload() {
        val f = File.createTempFile("rom", ".zip")
        zip(f) {
            text("payload_properties.txt", "FILE_SIZE=999\n")
            stored("payload.bin", "CrAU".toByteArray() + ByteArray(10))
        }
        assertNotNull(RomCheck.read(f).error)
        f.delete()
        val g = File.createTempFile("not", ".zip")
        g.writeText("hello")
        assertNotNull(RomCheck.read(g).error)
        g.delete()
    }
}
