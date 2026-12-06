package com.chi828.flasher

import java.io.InputStream
import java.nio.ByteBuffer
import java.nio.ByteOrder
import java.nio.channels.FileChannel

/**
 * Android sparse 鏡像：把超過手機「單次可接收大小」（max-download-size）的鏡像切成好幾段，
 * 每段都是一個完整的 sparse 檔（用 DONT_CARE 跳過其他段負責的區塊），再依序 download＋flash 同一個分割區。
 * 這跟電腦上的 fastboot 處理大檔的方式相同。
 */
object Sparse {
    const val MAGIC = 0xED26FF3A.toInt()
    private const val RAW = 0xCAC1
    private const val FILL = 0xCAC2
    private const val DONT_CARE = 0xCAC3
    private const val CRC = 0xCAC4
    private const val FILE_HDR = 28
    private const val CHUNK_HDR = 12

    /** 一段要傳的資料：固定位元組、檔案中的一段、或補零 */
    sealed class Seg {
        abstract val length: Long
        class Bytes(val b: ByteArray) : Seg() { override val length get() = b.size.toLong() }
        class Range(val offset: Long, override val length: Long) : Seg()
        class Zero(override val length: Long) : Seg()
    }

    class Piece(val segs: List<Seg>) {
        val size: Long get() = segs.sumOf { it.length }
        fun open(ch: FileChannel): InputStream = SegStream(ch, segs)
    }

    /** 檔案開頭是不是 sparse 格式 */
    fun isSparse(ch: FileChannel): Boolean {
        val b = ByteBuffer.allocate(4).order(ByteOrder.LITTLE_ENDIAN)
        ch.read(b, 0)
        return b.position() == 4 && b.getInt(0) == MAGIC
    }

    /** 刷進去之後實際佔用的大小（調整動態分割區大小用） */
    fun expandedSize(ch: FileChannel, fileSize: Long): Long {
        if (!isSparse(ch)) return fileSize
        val h = header(ch)
        return h.blkSz.toLong() * h.totalBlks
    }

    private class Header(val blkSz: Int, val totalBlks: Long, val totalChunks: Int, val fileHdr: Int, val chunkHdr: Int)

    private fun header(ch: FileChannel): Header {
        val b = ByteBuffer.allocate(FILE_HDR).order(ByteOrder.LITTLE_ENDIAN)
        ch.read(b, 0)
        b.flip()
        b.int // magic
        b.short; b.short // major, minor
        val fileHdr = b.short.toInt() and 0xFFFF
        val chunkHdr = b.short.toInt() and 0xFFFF
        val blkSz = b.int
        val totalBlks = b.int.toLong() and 0xFFFFFFFFL
        val totalChunks = b.int
        return Header(blkSz, totalBlks, totalChunks, fileHdr, chunkHdr)
    }

    private fun fileHeader(blkSz: Int, totalBlks: Long, chunks: Int): ByteArray =
        ByteBuffer.allocate(FILE_HDR).order(ByteOrder.LITTLE_ENDIAN).apply {
            putInt(MAGIC); putShort(1); putShort(0)
            putShort(FILE_HDR.toShort()); putShort(CHUNK_HDR.toShort())
            putInt(blkSz); putInt(totalBlks.toInt()); putInt(chunks); putInt(0)
        }.array()

    private fun chunkHeader(type: Int, blocks: Long, totalBytes: Long): ByteArray =
        ByteBuffer.allocate(CHUNK_HDR).order(ByteOrder.LITTLE_ENDIAN).apply {
            putShort(type.toShort()); putShort(0); putInt(blocks.toInt()); putInt(totalBytes.toInt())
        }.array()

    /** 一般（非 sparse）的鏡像切段：每段 = [前面跳過] + RAW + [後面跳過] */
    private fun planRaw(fileSize: Long, maxDl: Long, blk: Int = 4096): List<Piece> {
        val totalBlks = (fileSize + blk - 1) / blk
        val overhead = FILE_HDR + CHUNK_HDR * 3L
        val perPieceBlks = ((maxDl - overhead - blk) / blk).coerceAtLeast(1)
        val pieces = mutableListOf<Piece>()
        var start = 0L
        while (start < totalBlks) {
            val n = minOf(perPieceBlks, totalBlks - start)
            val segs = mutableListOf<Seg>()
            var chunks = 0
            val body = mutableListOf<Seg>()
            if (start > 0) { body += Seg.Bytes(chunkHeader(DONT_CARE, start, CHUNK_HDR.toLong())); chunks++ }
            body += Seg.Bytes(chunkHeader(RAW, n, CHUNK_HDR + n * blk)); chunks++
            val off = start * blk
            val avail = minOf(n * blk, fileSize - off)
            body += Seg.Range(off, avail)
            if (avail < n * blk) body += Seg.Zero(n * blk - avail)  // 檔案最後不滿一個區塊時補零
            val after = totalBlks - start - n
            if (after > 0) { body += Seg.Bytes(chunkHeader(DONT_CARE, after, CHUNK_HDR.toLong())); chunks++ }
            segs += Seg.Bytes(fileHeader(blk, totalBlks, chunks))
            segs += body
            pieces += Piece(segs)
            start += n
        }
        return pieces
    }

    private class Chunk(val type: Int, val blocks: Long, val dataOff: Long, val dataLen: Long, val startBlk: Long)

    /** 已經是 sparse 的鏡像：讀出所有 chunk，再重新分組成每段不超過 maxDl */
    private fun planSparse(ch: FileChannel, maxDl: Long): List<Piece> {
        val h = header(ch)
        val blk = h.blkSz
        val chunks = mutableListOf<Chunk>()
        var pos = h.fileHdr.toLong()
        var blkPos = 0L
        val hb = ByteBuffer.allocate(h.chunkHdr).order(ByteOrder.LITTLE_ENDIAN)
        repeat(h.totalChunks) {
            hb.clear(); ch.read(hb, pos); hb.flip()
            val type = hb.short.toInt() and 0xFFFF
            hb.short
            val blocks = hb.int.toLong() and 0xFFFFFFFFL
            val total = hb.int.toLong() and 0xFFFFFFFFL
            val dataOff = pos + h.chunkHdr
            val dataLen = total - h.chunkHdr
            if (type != CRC) chunks += Chunk(type, blocks, dataOff, dataLen, blkPos)
            if (type != CRC) blkPos += blocks
            pos += total
        }
        val budget = maxDl - FILE_HDR - CHUNK_HDR * 2L
        val pieces = mutableListOf<Piece>()
        val cur = mutableListOf<Seg>()
        var curBytes = 0L
        var curChunks = 0
        var curStart = -1L
        var curEnd = 0L

        fun flush() {
            if (curChunks == 0) return
            val segs = mutableListOf<Seg>()
            var n = curChunks
            val pre = if (curStart > 0) Seg.Bytes(chunkHeader(DONT_CARE, curStart, CHUNK_HDR.toLong())).also { n++ } else null
            val tail = h.totalBlks - curEnd
            val post = if (tail > 0) Seg.Bytes(chunkHeader(DONT_CARE, tail, CHUNK_HDR.toLong())).also { n++ } else null
            segs += Seg.Bytes(fileHeader(blk, h.totalBlks, n))
            pre?.let { segs += it }
            segs += cur
            post?.let { segs += it }
            pieces += Piece(segs.toList())
            cur.clear(); curBytes = 0; curChunks = 0; curStart = -1
        }

        fun add(type: Int, startBlk: Long, blocks: Long, data: Seg?) {
            val cost = CHUNK_HDR + (data?.length ?: 0L)
            if (curChunks > 0 && curBytes + cost > budget) flush()
            if (curStart < 0) curStart = startBlk
            cur += Seg.Bytes(chunkHeader(type, blocks, cost))
            data?.let { cur += it }
            curBytes += cost
            curChunks++
            curEnd = startBlk + blocks
        }

        for (c in chunks) {
            when (c.type) {
                RAW -> {
                    // 單一 RAW 太大就再切成好幾個 RAW
                    val maxBlks = ((budget - CHUNK_HDR) / blk).coerceAtLeast(1)
                    var done = 0L
                    while (done < c.blocks) {
                        val n = minOf(maxBlks, c.blocks - done)
                        add(RAW, c.startBlk + done, n, Seg.Range(c.dataOff + done * blk, n * blk))
                        done += n
                    }
                }
                FILL -> add(FILL, c.startBlk, c.blocks, Seg.Range(c.dataOff, 4))
                DONT_CARE -> {
                    // 中間的空白不用傳；段落邊界會用 DONT_CARE 補齊
                    if (curChunks > 0) add(DONT_CARE, c.startBlk, c.blocks, null)
                }
            }
        }
        flush()
        return pieces
    }

    /** 依檔案格式切段；不需要切的時候回傳 null（直接整個檔案下載即可） */
    fun plan(ch: FileChannel, fileSize: Long, maxDl: Long): List<Piece>? {
        if (maxDl <= 0 || fileSize <= maxDl) return null
        return if (isSparse(ch)) planSparse(ch, maxDl) else planRaw(fileSize, maxDl)
    }

    private class SegStream(private val ch: FileChannel, segs: List<Seg>) : InputStream() {
        private val it = segs.iterator()
        private var seg: Seg? = null
        private var segPos = 0L

        override fun read(): Int {
            val b = ByteArray(1)
            return if (read(b, 0, 1) < 0) -1 else b[0].toInt() and 0xFF
        }

        override fun read(b: ByteArray, off: Int, len: Int): Int {
            while (seg == null || segPos >= seg!!.length) {
                if (!it.hasNext()) return -1
                seg = it.next(); segPos = 0
            }
            val s = seg!!
            val n = minOf(len.toLong(), s.length - segPos).toInt()
            when (s) {
                is Seg.Bytes -> System.arraycopy(s.b, segPos.toInt(), b, off, n)
                is Seg.Zero -> java.util.Arrays.fill(b, off, off + n, 0)
                is Seg.Range -> {
                    val buf = ByteBuffer.wrap(b, off, n)
                    var p = s.offset + segPos
                    while (buf.hasRemaining()) {
                        val r = ch.read(buf, p)
                        if (r < 0) throw java.io.IOException("檔案讀取中斷")
                        p += r
                    }
                }
            }
            segPos += n
            return n
        }
    }
}
