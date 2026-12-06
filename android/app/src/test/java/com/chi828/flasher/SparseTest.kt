package com.chi828.flasher

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.io.RandomAccessFile
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.random.Random

/** 驗證大檔分段：把每一段 sparse 依序「刷」到一塊模擬的分割區上，結果要跟原始鏡像一模一樣 */
class SparseTest {

    /** 簡易 sparse 解碼器：把一段 sparse 寫進 disk（DONT_CARE 不動） */
    private fun apply(piece: ByteArray, disk: ByteArray) {
        val b = ByteBuffer.wrap(piece).order(ByteOrder.LITTLE_ENDIAN)
        assertEquals(Sparse.MAGIC, b.int)
        b.short; b.short
        val fh = b.short.toInt(); val ch = b.short.toInt()
        val blk = b.int; val totalBlks = b.int; val chunks = b.int; b.int
        assertEquals(28, fh); assertEquals(12, ch)
        assertEquals(disk.size / blk, totalBlks)
        var pos = 0L
        repeat(chunks) {
            val type = b.short.toInt() and 0xFFFF; b.short
            val n = b.int.toLong(); val total = b.int
            when (type) {
                0xCAC1 -> { b.get(disk, (pos * blk).toInt(), (n * blk).toInt()) }
                0xCAC2 -> { val v = ByteArray(4); b.get(v); for (i in 0 until (n * blk).toInt()) disk[(pos * blk).toInt() + i] = v[i % 4] }
                0xCAC3 -> {}
                else -> error("chunk $type")
            }
            assertEquals(12 + (if (type == 0xCAC1) n * blk else if (type == 0xCAC2) 4 else 0), total.toLong())
            pos += n
        }
        assertEquals(totalBlks.toLong(), pos)
        assertEquals(piece.size, b.position())
    }

    private fun run(file: File, expected: ByteArray, maxDl: Long) {
        RandomAccessFile(file, "r").channel.use { chn ->
            val pieces = Sparse.plan(chn, file.length(), maxDl)!!
            assertTrue(pieces.size > 1)
            val disk = ByteArray(expected.size) { 0x55 }
            for (p in pieces) {
                assertTrue("piece ${p.size} > $maxDl", p.size <= maxDl)
                val bytes = p.open(chn).readBytes()
                assertEquals(p.size, bytes.size.toLong())
                apply(bytes, disk)
            }
            assertArrayEquals(expected, disk)
        }
    }

    @Test fun rawImageSplitsAndReassembles() {
        val data = Random(1).nextBytes(4096 * 300 + 1234)  // 不是 4096 的倍數
        val f = File.createTempFile("raw", ".img").apply { writeBytes(data); deleteOnExit() }
        val padded = data.copyOf(4096 * 301)
        run(f, padded, 4096L * 37 + 500)
    }

    @Test fun smallFileNeedsNoSplit() {
        val f = File.createTempFile("small", ".img").apply { writeBytes(ByteArray(1000)); deleteOnExit() }
        RandomAccessFile(f, "r").channel.use { assertNull(Sparse.plan(it, 1000, 4096)) }
    }

    @Test fun sparseImageResplits() {
        // 自己組一個 sparse：RAW(50) + DONT_CARE(30) + FILL(20) + RAW(80) + DONT_CARE(10)
        val blk = 4096
        val rnd = Random(2)
        val raw1 = rnd.nextBytes(50 * blk); val raw2 = rnd.nextBytes(80 * blk)
        val total = 50 + 30 + 20 + 80 + 10
        val out = java.io.ByteArrayOutputStream()
        fun le(n: Int, size: Int) = ByteBuffer.allocate(size).order(ByteOrder.LITTLE_ENDIAN).apply { if (size == 2) putShort(n.toShort()) else putInt(n) }.array()
        out.write(le(Sparse.MAGIC, 4)); out.write(le(1, 2)); out.write(le(0, 2)); out.write(le(28, 2)); out.write(le(12, 2))
        out.write(le(blk, 4)); out.write(le(total, 4)); out.write(le(5, 4)); out.write(le(0, 4))
        fun chunk(t: Int, n: Int, payload: ByteArray) { out.write(le(t, 2)); out.write(le(0, 2)); out.write(le(n, 4)); out.write(le(12 + payload.size, 4)); out.write(payload) }
        chunk(0xCAC1, 50, raw1); chunk(0xCAC3, 30, ByteArray(0)); chunk(0xCAC2, 20, byteArrayOf(1, 2, 3, 4)); chunk(0xCAC1, 80, raw2); chunk(0xCAC3, 10, ByteArray(0))
        val f = File.createTempFile("sparse", ".img").apply { writeBytes(out.toByteArray()); deleteOnExit() }
        val expected = ByteArray(total * blk) { 0x55 }
        System.arraycopy(raw1, 0, expected, 0, raw1.size)
        for (i in 0 until 20 * blk) expected[80 * blk + i] = (i % 4 + 1).toByte()
        System.arraycopy(raw2, 0, expected, 100 * blk, raw2.size)
        RandomAccessFile(f, "r").channel.use { assertEquals(total.toLong() * blk, Sparse.expandedSize(it, f.length())) }
        run(f, expected, 4096L * 33)
    }
}
