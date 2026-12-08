package com.chi828.flasher

import java.io.IOException
import java.io.InputStream
import java.nio.ByteBuffer
import java.nio.channels.FileChannel

/** 讀 FileChannel 的一段範圍，當成 InputStream（不改變 channel 的位置，可多段同時讀） */
class ChannelRangeStream(private val ch: FileChannel, start: Long, private val length: Long) : InputStream() {
    private var pos = start
    private val end = start + length

    override fun read(): Int {
        val b = ByteArray(1)
        return if (read(b, 0, 1) <= 0) -1 else b[0].toInt() and 0xff
    }

    override fun read(b: ByteArray, off: Int, len: Int): Int {
        if (pos >= end) return -1
        val n = minOf(len.toLong(), end - pos).toInt()
        val r = ch.read(ByteBuffer.wrap(b, off, n), pos)
        if (r <= 0) return -1
        pos += r
        return r
    }

    override fun available(): Int = minOf(Int.MAX_VALUE.toLong(), end - pos).toInt()
}

/** 最簡單的 protobuf 讀取器：只處理 payload 的 manifest 需要的欄位 */
private class Proto(private val b: ByteArray, private var p: Int = 0, private val end: Int = b.size) {
    fun hasMore() = p < end
    fun varint(): Long {
        var r = 0L; var s = 0
        while (true) {
            if (p >= end) throw IOException("manifest 損壞")
            val x = b[p++].toInt() and 0xff
            r = r or ((x and 0x7f).toLong() shl s)
            if (x < 0x80) return r
            s += 7
            if (s > 63) throw IOException("manifest 損壞")
        }
    }
    /** 回傳 (欄位編號, 型別) */
    fun tag(): Pair<Int, Int> { val t = varint(); return (t ushr 3).toInt() to (t and 7).toInt() }
    fun bytes(): Proto { val n = varint().toInt(); if (n < 0 || p + n > end) throw IOException("manifest 損壞"); val r = Proto(b, p, p + n); p += n; return r }
    fun rawBytes(): ByteArray { val n = varint().toInt(); val r = b.copyOfRange(p, p + n); p += n; return r }
    fun string(): String { val n = varint().toInt(); val s = String(b, p, n, Charsets.UTF_8); p += n; return s }
    fun skip(type: Int) {
        when (type) {
            0 -> varint()
            1 -> p += 8
            2 -> { val n = varint().toInt(); p += n }
            5 -> p += 4
            else -> throw IOException("manifest 有不支援的欄位型別 $type")
        }
    }
}

/**
 * 從 OTA 的 payload.bin 提取分割區鏡像（例如 boot、init_boot），不需要電腦。
 * 只支援完整包（REPLACE／REPLACE_XZ／REPLACE_BZ／REPLACE_ZSTD／ZERO），增量包需要舊版資料，無法提取。
 */
class Payload private constructor(private val ch: FileChannel, private val base: Long, val length: Long) {

    class Op(val type: Int, val dataOffset: Long, val dataLength: Long, val dst: List<LongArray>,
             val src: List<LongArray> = emptyList(), val srcLength: Long = 0)
    class Part(val name: String, val size: Long, val ops: List<Op>, val hash: ByteArray? = null,
               val oldSize: Long = 0, val oldHash: ByteArray? = null) {
        val isFull get() = ops.all { it.type in FULL_TYPES }
        /** 增量更新：需要舊版鏡像 */
        val isIncremental get() = ops.any { it.type in SOURCE_TYPES }
        /** 用到目前不支援的操作（例如 PUFFDIFF、ZUCCHINI） */
        val unsupported get() = ops.map { it.type }.filter { it !in FULL_TYPES && it !in SOURCE_TYPES }.distinct()
            .map { OP_NAMES[it] ?: it.toString() }
        val canExtract get() = unsupported.isEmpty()
    }

    var blockSize = 4096L
        private set
    val partitions = mutableListOf<Part>()
    private var dataStart = 0L

    init {
        val head = ByteBuffer.allocate(24)
        ch.read(head, base)
        head.flip()
        if (head.limit() < 20) throw IOException("payload.bin 太小")
        val magic = ByteArray(4).also { head.get(it) }
        if (String(magic, Charsets.US_ASCII) != "CrAU") throw IOException("不是 payload.bin（開頭不是 CrAU）")
        val version = head.long
        val manifestSize = head.long
        val sigSize = if (version >= 2) head.int.toLong() and 0xffffffffL else 0
        val headerSize = if (version >= 2) 24L else 20L
        if (manifestSize <= 0 || manifestSize > 64L shl 20 || headerSize + manifestSize > length) throw IOException("payload.bin 的 manifest 大小不正確，檔案可能損壞")
        val mb = ByteBuffer.allocate(manifestSize.toInt())
        while (mb.hasRemaining()) { if (ch.read(mb, base + headerSize + mb.position()) <= 0) throw IOException("payload.bin 不完整") }
        dataStart = headerSize + manifestSize + sigSize
        parseManifest(Proto(mb.array()))
    }

    private fun parseManifest(m: Proto) {
        while (m.hasMore()) {
            val (f, t) = m.tag()
            when {
                f == 3 && t == 0 -> blockSize = m.varint()
                f == 13 && t == 2 -> partitions += parsePartition(m.bytes())
                else -> m.skip(t)
            }
        }
    }

    private fun parseInfo(info: Proto): Pair<Long, ByteArray?> {
        var size = 0L; var hash: ByteArray? = null
        while (info.hasMore()) {
            val (g, u) = info.tag()
            when {
                g == 1 && u == 0 -> size = info.varint()
                g == 2 && u == 2 -> hash = info.rawBytes()
                else -> info.skip(u)
            }
        }
        return size to hash
    }

    private fun parsePartition(p: Proto): Part {
        var name = ""; var size = 0L; var hash: ByteArray? = null; var oldSize = 0L; var oldHash: ByteArray? = null
        val ops = mutableListOf<Op>()
        while (p.hasMore()) {
            val (f, t) = p.tag()
            when {
                f == 1 && t == 2 -> name = p.string()
                f == 6 && t == 2 -> parseInfo(p.bytes()).let { oldSize = it.first; oldHash = it.second }
                f == 7 && t == 2 -> parseInfo(p.bytes()).let { size = it.first; hash = it.second }
                f == 8 && t == 2 -> ops += parseOp(p.bytes())
                else -> p.skip(t)
            }
        }
        if (size == 0L) size = ops.flatMap { it.dst }.maxOfOrNull { (it[0] + it[1]) * blockSize } ?: 0L
        return Part(name, size, ops, hash, oldSize, oldHash)
    }

    private fun extent(e: Proto): LongArray {
        var s = 0L; var n = 0L
        while (e.hasMore()) { val (g, u) = e.tag(); when { g == 1 && u == 0 -> s = e.varint(); g == 2 && u == 0 -> n = e.varint(); else -> e.skip(u) } }
        return longArrayOf(s, n)
    }

    private fun parseOp(o: Proto): Op {
        var type = 0; var off = 0L; var len = 0L; var srcLen = 0L
        val dst = mutableListOf<LongArray>()
        val src = mutableListOf<LongArray>()
        while (o.hasMore()) {
            val (f, t) = o.tag()
            when {
                f == 1 && t == 0 -> type = o.varint().toInt()
                f == 2 && t == 0 -> off = o.varint()
                f == 3 && t == 0 -> len = o.varint()
                f == 4 && t == 2 -> src += extent(o.bytes())
                f == 5 && t == 0 -> srcLen = o.varint()
                f == 6 && t == 2 -> dst += extent(o.bytes())
                else -> o.skip(t)
            }
        }
        return Op(type, off, len, dst, src, srcLen)
    }

    private fun readExtents(old: FileChannel, ext: List<LongArray>, limit: Long = 0): ByteArray {
        val total = ext.sumOf { it[1] } * blockSize
        val n = if (limit in 1 until total) limit else total
        if (n > Int.MAX_VALUE - 16) throw IOException("區塊太大")
        val out = ByteArray(n.toInt())
        var pos = 0
        for (e in ext) {
            var p = e[0] * blockSize
            var left = minOf(e[1] * blockSize, n - pos)
            while (left > 0) {
                val r = old.read(ByteBuffer.wrap(out, pos, left.toInt()), p)
                if (r <= 0) throw IOException("舊版鏡像太小，跟這個增量包不符")
                pos += r; p += r; left -= r
            }
            if (pos >= n) break
        }
        return out
    }

    private fun writeExtents(out: FileChannel, ext: List<LongArray>, data: ByteArray) {
        var pos = 0
        for (e in ext) {
            if (pos >= data.size) break
            val n = minOf(e[1] * blockSize, (data.size - pos).toLong()).toInt()
            var w = 0
            while (w < n) w += out.write(ByteBuffer.wrap(data, pos + w, n - w), e[0] * blockSize + w)
            pos += n
        }
    }

    /** 把分割區寫到 out（可隨機寫入的檔案），progress(已寫, 總大小) */
    fun extract(part: Part, out: FileChannel, old: FileChannel? = null, progress: (Long, Long) -> Unit = { _, _ -> }) {
        if (!part.canExtract) throw IOException("${part.name} 用到目前不支援的增量格式：${part.unsupported.joinToString("、")}")
        if (part.isIncremental) {
            if (old == null) throw IOException("${part.name} 是增量更新，需要目前手機上的舊版 ${part.name}.img")
            part.oldHash?.let { want ->
                val md = java.security.MessageDigest.getInstance("SHA-256")
                val buf = ByteBuffer.allocate(1 shl 20)
                var p = 0L
                val end = if (part.oldSize > 0) part.oldSize else old.size()
                while (p < end) {
                    buf.clear(); buf.limit(minOf(buf.capacity().toLong(), end - p).toInt())
                    val r = old.read(buf, p); if (r <= 0) break
                    md.update(buf.array(), 0, r); p += r
                }
                if (!md.digest().contentEquals(want)) throw IOException("舊版 ${part.name}.img 跟這個增量包要求的版本不同（SHA-256 不符），請改用更新前手機上的 ${part.name}")
            }
        }
        val total = part.size
        var written = 0L
        val buf = ByteArray(1 shl 20)
        for (op in part.ops) {
            val dstBytes = op.dst.sumOf { it[1] } * blockSize
            if (op.type == SOURCE_COPY || op.type == SOURCE_BSDIFF || op.type == BROTLI_BSDIFF) {
                val src = readExtents(old!!, op.src, if (op.type == SOURCE_COPY) 0 else op.srcLength)
                val data = if (op.type == SOURCE_COPY) src else {
                    if (dataStart + op.dataOffset + op.dataLength > length) throw IOException("payload.bin 不完整")
                    val patch = ByteArray(op.dataLength.toInt())
                    ChannelRangeStream(ch, base + dataStart + op.dataOffset, op.dataLength).use { var o = 0; while (o < patch.size) { val r = it.read(patch, o, patch.size - o); if (r < 0) break; o += r } }
                    BsPatch.apply(src, patch)
                }
                writeExtents(out, op.dst, data)
                written += dstBytes
                progress(minOf(written, total), total)
                continue
            }
            if (op.type == ZERO || op.type == DISCARD) {
                val zero = ByteBuffer.allocate(minOf(dstBytes, buf.size.toLong()).toInt().coerceAtLeast(1))
                for (e in op.dst) {
                    var pos = e[0] * blockSize; val end = pos + e[1] * blockSize
                    while (pos < end) { zero.clear(); zero.limit(minOf(zero.capacity().toLong(), end - pos).toInt()); pos += out.write(zero, pos) }
                }
                written += dstBytes
                progress(minOf(written, total), total)
                continue
            }
            if (dataStart + op.dataOffset + op.dataLength > length) throw IOException("payload.bin 不完整（${part.name} 的資料超出檔案）")
            val raw = ChannelRangeStream(ch, base + dataStart + op.dataOffset, op.dataLength)
            val input: InputStream = when (op.type) {
                REPLACE -> raw
                REPLACE_XZ -> org.tukaani.xz.XZInputStream(raw.buffered(1 shl 16))
                REPLACE_BZ -> org.apache.commons.compress.compressors.bzip2.BZip2CompressorInputStream(raw.buffered(1 shl 16))
                REPLACE_ZSTD -> com.github.luben.zstd.ZstdInputStream(raw.buffered(1 shl 16))
                else -> throw IOException("不支援的操作 ${op.type}")
            }
            input.use { inp ->
                for (e in op.dst) {
                    var pos = e[0] * blockSize; val end = pos + e[1] * blockSize
                    while (pos < end) {
                        val n = inp.read(buf, 0, minOf(buf.size.toLong(), end - pos).toInt())
                        if (n < 0) break   // 最後一個區塊可能不滿
                        var w = 0
                        while (w < n) w += out.write(ByteBuffer.wrap(buf, w, n - w), pos + w)
                        pos += n; written += n
                        progress(minOf(written, total), total)
                    }
                }
            }
        }
        if (total > 0 && out.size() < total) out.write(ByteBuffer.wrap(ByteArray(1)), total - 1)
        if (total > 0 && out.size() > total) out.truncate(total)
        progress(total, total)
    }

    /** 用 manifest 記載的 SHA-256 驗證提取結果（readable 是可讀取的輸出檔）；manifest 沒有雜湊就回傳 null */
    fun verify(part: Part, readable: FileChannel): Boolean? {
        val want = part.hash ?: return null
        val md = java.security.MessageDigest.getInstance("SHA-256")
        val buf = ByteBuffer.allocate(1 shl 20)
        var p = 0L
        while (p < part.size) {
            buf.clear(); buf.limit(minOf(buf.capacity().toLong(), part.size - p).toInt())
            val r = readable.read(buf, p); if (r <= 0) break
            md.update(buf.array(), 0, r); p += r
        }
        return md.digest().contentEquals(want)
    }

    companion object {
        const val REPLACE = 0; const val REPLACE_BZ = 1; const val ZERO = 6; const val DISCARD = 7
        const val REPLACE_XZ = 8; const val REPLACE_ZSTD = 14
        const val SOURCE_COPY = 4; const val SOURCE_BSDIFF = 5; const val BROTLI_BSDIFF = 10
        val FULL_TYPES = setOf(REPLACE, REPLACE_BZ, ZERO, DISCARD, REPLACE_XZ, REPLACE_ZSTD)
        val SOURCE_TYPES = setOf(SOURCE_COPY, SOURCE_BSDIFF, BROTLI_BSDIFF)
        val OP_NAMES = mapOf(2 to "MOVE", 3 to "BSDIFF", 9 to "PUFFDIFF", 11 to "ZUCCHINI", 12 to "LZ4DIFF_BSDIFF", 13 to "LZ4DIFF_PUFFDIFF")

        /** 打開 ROM zip（內含 payload.bin）或直接是 payload.bin */
        fun open(ch: FileChannel, length: Long = ch.size()): Payload {
            val m = ByteBuffer.allocate(4); ch.read(m, 0); m.flip()
            if (m.limit() == 4 && String(m.array(), Charsets.US_ASCII) == "CrAU") return Payload(ch, 0, length)
            val zip = try { ChannelZip(ch, length) } catch (e: ZipFormatException) { throw IOException("不是 ROM zip 也不是 payload.bin：${e.message}") }
            val e = zip["payload.bin"] ?: throw IOException("這個 zip 裡沒有 payload.bin（不是 A/B 機型的完整 OTA 包）")
            if (e.method != 0) throw IOException("payload.bin 被壓縮過，無法直接讀取")
            return Payload(ch, zip.dataStart(e), e.size)
        }
    }
}


/** bsdiff 修補（BSDIFF40 用 bzip2；Android 的 BSDF2 每段可以是不壓縮／bzip2／brotli） */
object BsPatch {
    private fun offtin(b: ByteArray, o: Int): Long {
        var x = 0L
        for (i in 7 downTo 0) x = (x shl 8) or (b[o + i].toLong() and 0xff)
        return if (x < 0) -(x and Long.MAX_VALUE) else x
    }

    private fun stream(kind: Int, data: ByteArray, off: Int, len: Int): java.io.InputStream {
        val raw = java.io.ByteArrayInputStream(data, off, len)
        return when (kind) {
            0 -> raw
            1 -> org.apache.commons.compress.compressors.bzip2.BZip2CompressorInputStream(raw)
            2 -> org.brotli.dec.BrotliInputStream(raw)
            else -> throw IOException("不支援的 bsdiff 壓縮方式 $kind")
        }
    }

    private fun java.io.InputStream.readFully(buf: ByteArray, off: Int, len: Int) {
        var o = 0
        while (o < len) { val r = read(buf, off + o, len - o); if (r < 0) throw IOException("bsdiff 修補檔損壞"); o += r }
    }

    fun apply(old: ByteArray, patch: ByteArray): ByteArray {
        val kinds: IntArray
        val hdr: Int
        when {
            String(patch, 0, 8, Charsets.US_ASCII) == "BSDIFF40" -> { kinds = intArrayOf(1, 1, 1); hdr = 8 }
            String(patch, 0, 5, Charsets.US_ASCII) == "BSDF2" -> { kinds = intArrayOf(patch[5].toInt(), patch[6].toInt(), patch[7].toInt()); hdr = 8 }
            else -> throw IOException("不是 bsdiff 修補檔")
        }
        val clen = offtin(patch, hdr).toInt(); val dlen = offtin(patch, hdr + 8).toInt(); val nsize = offtin(patch, hdr + 16)
        if (nsize < 0 || nsize > Int.MAX_VALUE - 16) throw IOException("bsdiff 修補檔損壞")
        val p = hdr + 24
        val ctrl = stream(kinds[0], patch, p, clen)
        val diff = stream(kinds[1], patch, p + clen, dlen)
        val extra = stream(kinds[2], patch, p + clen + dlen, patch.size - p - clen - dlen)
        val out = ByteArray(nsize.toInt())
        val c = ByteArray(24)
        var newPos = 0; var oldPos = 0L
        while (newPos < out.size) {
            ctrl.readFully(c, 0, 24)
            val x = offtin(c, 0); val y = offtin(c, 8); val z = offtin(c, 16)
            if (x < 0 || y < 0 || newPos + x + y > out.size) throw IOException("bsdiff 修補檔損壞")
            diff.readFully(out, newPos, x.toInt())
            for (i in 0 until x.toInt()) {
                val op = oldPos + i
                if (op >= 0 && op < old.size) out[newPos + i] = (out[newPos + i] + old[op.toInt()]).toByte()
            }
            newPos += x.toInt(); oldPos += x
            extra.readFully(out, newPos, y.toInt())
            newPos += y.toInt(); oldPos += z
        }
        return out
    }
}
