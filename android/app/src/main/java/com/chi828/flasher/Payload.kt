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

    class Op(val type: Int, val dataOffset: Long, val dataLength: Long, val dst: List<LongArray>)
    class Part(val name: String, val size: Long, val ops: List<Op>) {
        val isFull get() = ops.all { it.type in FULL_TYPES }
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

    private fun parsePartition(p: Proto): Part {
        var name = ""; var size = 0L
        val ops = mutableListOf<Op>()
        while (p.hasMore()) {
            val (f, t) = p.tag()
            when {
                f == 1 && t == 2 -> name = p.string()
                f == 7 && t == 2 -> { val info = p.bytes(); while (info.hasMore()) { val (g, u) = info.tag(); if (g == 1 && u == 0) size = info.varint() else info.skip(u) } }
                f == 8 && t == 2 -> ops += parseOp(p.bytes())
                else -> p.skip(t)
            }
        }
        if (size == 0L) size = ops.flatMap { it.dst }.maxOfOrNull { (it[0] + it[1]) * blockSize } ?: 0L
        return Part(name, size, ops)
    }

    private fun parseOp(o: Proto): Op {
        var type = 0; var off = 0L; var len = 0L
        val dst = mutableListOf<LongArray>()
        while (o.hasMore()) {
            val (f, t) = o.tag()
            when {
                f == 1 && t == 0 -> type = o.varint().toInt()
                f == 2 && t == 0 -> off = o.varint()
                f == 3 && t == 0 -> len = o.varint()
                f == 6 && t == 2 -> {
                    val e = o.bytes(); var s = 0L; var n = 0L
                    while (e.hasMore()) { val (g, u) = e.tag(); when { g == 1 && u == 0 -> s = e.varint(); g == 2 && u == 0 -> n = e.varint(); else -> e.skip(u) } }
                    dst += longArrayOf(s, n)
                }
                else -> o.skip(t)
            }
        }
        return Op(type, off, len, dst)
    }

    /** 把分割區寫到 out（可隨機寫入的檔案），progress(已寫, 總大小) */
    fun extract(part: Part, out: FileChannel, progress: (Long, Long) -> Unit = { _, _ -> }) {
        if (!part.isFull) throw IOException("${part.name} 是增量更新（需要舊版資料），無法提取；請用完整 ROM 包")
        val total = part.size
        var written = 0L
        val buf = ByteArray(1 shl 20)
        for (op in part.ops) {
            val dstBytes = op.dst.sumOf { it[1] } * blockSize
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

    companion object {
        const val REPLACE = 0; const val REPLACE_BZ = 1; const val ZERO = 6; const val DISCARD = 7
        const val REPLACE_XZ = 8; const val REPLACE_ZSTD = 14
        val FULL_TYPES = setOf(REPLACE, REPLACE_BZ, ZERO, DISCARD, REPLACE_XZ, REPLACE_ZSTD)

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
