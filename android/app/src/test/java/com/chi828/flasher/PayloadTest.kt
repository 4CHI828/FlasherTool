package com.chi828.flasher

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.ByteArrayOutputStream
import java.io.DataOutputStream
import java.io.File
import java.io.RandomAccessFile
import java.util.zip.CRC32
import java.util.zip.ZipEntry
import java.util.zip.ZipOutputStream

class PayloadTest {
    // ---- 簡單的 protobuf 編碼 ----
    private fun ByteArrayOutputStream.varint(v: Long) { var x = v; while (x >= 0x80) { write(((x and 0x7f) or 0x80).toInt()); x = x ushr 7 }; write(x.toInt()) }
    private fun ByteArrayOutputStream.tag(f: Int, t: Int) = varint(((f shl 3) or t).toLong())
    private fun ByteArrayOutputStream.num(f: Int, v: Long) { tag(f, 0); varint(v) }
    private fun ByteArrayOutputStream.msg(f: Int, b: ByteArray) { tag(f, 2); varint(b.size.toLong()); write(b) }
    private fun pb(block: ByteArrayOutputStream.() -> Unit) = ByteArrayOutputStream().apply(block).toByteArray()

    private val bs = 4096

    private fun xz(b: ByteArray) = ByteArrayOutputStream().also { o -> org.tukaani.xz.XZOutputStream(o, org.tukaani.xz.LZMA2Options()).use { it.write(b) } }.toByteArray()
    private fun bz(b: ByteArray) = ByteArrayOutputStream().also { o -> org.apache.commons.compress.compressors.bzip2.BZip2CompressorOutputStream(o).use { it.write(b) } }.toByteArray()

    /** 建一個 payload：boot（2 個 REPLACE_XZ 區塊 + 1 個 ZERO）、dtbo（REPLACE_BZ）、vbmeta（REPLACE） */
    private fun build(): Triple<ByteArray, ByteArray, ByteArray> {
        val boot = ByteArray(3 * bs) { if (it < 2 * bs) (it * 7 % 251).toByte() else 0 }
        val dtbo = ByteArray(bs) { (it % 13).toByte() }
        val vb = ByteArray(bs) { 0x5a }
        val blobs = ByteArrayOutputStream()
        fun op(type: Int, data: ByteArray?, start: Long, n: Long) = pb {
            num(1, type.toLong())
            if (data != null) { num(2, blobs.size().toLong()); num(3, data.size.toLong()); blobs.write(data) }
            msg(6, pb { num(1, start); num(2, n) })
        }
        fun part(name: String, size: Long, ops: List<ByteArray>) = pb {
            msg(1, name.toByteArray()); msg(7, pb { num(1, size) }); ops.forEach { msg(8, it) }
        }
        val manifest = pb {
            num(3, bs.toLong())
            msg(13, part("boot", boot.size.toLong(), listOf(op(8, xz(boot.copyOfRange(0, 2 * bs)), 0, 2), op(6, null, 2, 1))))
            msg(13, part("dtbo", dtbo.size.toLong(), listOf(op(1, bz(dtbo), 0, 1))))
            msg(13, part("vbmeta", vb.size.toLong(), listOf(op(0, vb, 0, 1))))
        }
        val out = ByteArrayOutputStream()
        DataOutputStream(out).apply {
            write("CrAU".toByteArray()); writeLong(2); writeLong(manifest.size.toLong()); writeInt(0)
            write(manifest); write(blobs.toByteArray())
        }
        return Triple(out.toByteArray(), boot, dtbo)
    }

    private fun extract(p: Payload, name: String): ByteArray {
        val f = File.createTempFile("out", ".img")
        RandomAccessFile(f, "rw").use { raf -> p.extract(p.partitions.first { it.name == name }, raf.channel) }
        return f.readBytes().also { f.delete() }
    }

    @Test fun rawPayload() {
        val (payload, boot, dtbo) = build()
        val f = File.createTempFile("payload", ".bin"); f.writeBytes(payload)
        RandomAccessFile(f, "r").use { raf ->
            val p = Payload.open(raf.channel)
            assertEquals(listOf("boot", "dtbo", "vbmeta"), p.partitions.map { it.name })
            assertTrue(p.partitions.all { it.isFull })
            assertArrayEquals(boot, extract(p, "boot"))
            assertArrayEquals(dtbo, extract(p, "dtbo"))
            assertArrayEquals(ByteArray(4096) { 0x5a }, extract(p, "vbmeta"))
        }
        f.delete()
    }

    @Test fun payloadInZip() {
        val (payload, boot, _) = build()
        val f = File.createTempFile("rom", ".zip")
        ZipOutputStream(f.outputStream()).use { z ->
            z.putNextEntry(ZipEntry("META-INF/com/android/metadata")); z.write("ota-type=AB\n".toByteArray()); z.closeEntry()
            z.putNextEntry(ZipEntry("payload.bin").apply {
                method = ZipEntry.STORED; size = payload.size.toLong(); compressedSize = size; crc = CRC32().apply { update(payload) }.value
            })
            z.write(payload); z.closeEntry()
        }
        RandomAccessFile(f, "r").use { raf ->
            val p = Payload.open(raf.channel)
            assertArrayEquals(boot, extract(p, "boot"))
            // 串流讀 zip 裡壓縮過的檔案
            val zip = ChannelZip(raf.channel)
            assertEquals("ota-type=AB\n", String(zip.openStream(zip["META-INF/com/android/metadata"]!!).readBytes()))
        }
        f.delete()
    }

    private fun le(v: Long) = ByteArray(8) { ((v ushr (8 * it)) and 0xff).toByte() }

    /** 增量：block0 SOURCE_COPY（舊 block1）、block1 BSDF2 不壓縮的 bsdiff（舊 block0 + 差異） */
    @Test fun incremental() {
        val old = ByteArray(2 * bs) { (it * 3 % 251).toByte() }
        val new = ByteArray(2 * bs)
        System.arraycopy(old, bs, new, 0, bs)
        for (i in 0 until bs) new[bs + i] = (old[i] + (i % 7)).toByte()
        val diff = ByteArray(bs) { (it % 7).toByte() }
        val ctrl = le(bs.toLong()) + le(0) + le(0)
        val patch = "BSDF2".toByteArray() + byteArrayOf(0, 0, 0) + le(ctrl.size.toLong()) + le(diff.size.toLong()) + le(bs.toLong()) + ctrl + diff
        val sha = { b: ByteArray -> java.security.MessageDigest.getInstance("SHA-256").digest(b) }
        val blobs = ByteArrayOutputStream()
        val op1 = pb { num(1, 4); msg(4, pb { num(1, 1); num(2, 1) }); msg(6, pb { num(1, 0); num(2, 1) }) }
        val op2 = pb { num(1, 10); num(2, 0); num(3, patch.size.toLong()); msg(4, pb { num(1, 0); num(2, 1) }); msg(6, pb { num(1, 1); num(2, 1) }) }
        blobs.write(patch)
        val part = pb {
            msg(1, "boot".toByteArray())
            msg(6, pb { num(1, old.size.toLong()); msg(2, sha(old)) })
            msg(7, pb { num(1, new.size.toLong()); msg(2, sha(new)) })
            msg(8, op1); msg(8, op2)
        }
        val manifest = pb { num(3, bs.toLong()); msg(13, part) }
        val out = ByteArrayOutputStream()
        DataOutputStream(out).apply { write("CrAU".toByteArray()); writeLong(2); writeLong(manifest.size.toLong()); writeInt(0); write(manifest); write(blobs.toByteArray()) }
        val f = File.createTempFile("inc", ".bin"); f.writeBytes(out.toByteArray())
        val o = File.createTempFile("old", ".img"); o.writeBytes(old)
        val r = File.createTempFile("new", ".img")
        RandomAccessFile(f, "r").use { raf ->
            val p = Payload.open(raf.channel)
            val pt = p.partitions[0]
            assertTrue(pt.isIncremental); assertTrue(pt.canExtract)
            RandomAccessFile(o, "r").use { oc -> RandomAccessFile(r, "rw").use { rc -> p.extract(pt, rc.channel, oc.channel); assertEquals(true, p.verify(pt, rc.channel)) } }
            assertArrayEquals(new, r.readBytes())
            // 舊版不對要擋下
            val bad = File.createTempFile("bad", ".img"); bad.writeBytes(ByteArray(old.size))
            var failed = false
            try { RandomAccessFile(bad, "r").use { oc -> RandomAccessFile(r, "rw").use { rc -> p.extract(pt, rc.channel, oc.channel) } } } catch (e: java.io.IOException) { failed = true }
            assertTrue(failed)
        }
    }
}
