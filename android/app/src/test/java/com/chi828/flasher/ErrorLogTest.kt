package com.chi828.flasher

import org.junit.After
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

/** 錯誤日誌：被略過的錯誤要記下來、同一處重複時不洗版、檔案太大會換檔、沒初始化時什麼都不做 */
class ErrorLogTest {
    private val dir: File = Files.createTempDirectory("errlog").toFile()
    private val log = File(dir, "error.log")

    @After fun cleanup() {
        ErrorLog.useFileForTest(null)
        dir.deleteRecursively()
    }

    private fun failAt(msg: String) {
        try { throw IllegalStateException(msg) } catch (e: Exception) { ErrorLog.w(e) }
    }

    @Test fun warningHasTraceAndPlace() {
        ErrorLog.useFileForTest(log)
        failAt("boom 123")
        val text = log.readText()
        assertTrue(text, text.contains(" W [ErrorLogTest.kt:"))
        assertTrue(text, text.contains("IllegalStateException: boom 123"))
        assertTrue(text, text.contains("\tat "))
    }

    @Test fun debugIsOneLine() {
        ErrorLog.useFileForTest(log)
        try { "x".toInt() } catch (err: Exception) { ErrorLog.d(err) }
        val lines = log.readLines().filter { it.isNotBlank() }
        assertEquals(1, lines.size)
        assertTrue(lines[0], lines[0].contains(" D [") && lines[0].contains("NumberFormatException"))
    }

    @Test fun repeatsInLoopAreNotFlooded() {
        ErrorLog.useFileForTest(log)
        repeat(50) { failAt("same place") }
        assertEquals(1, log.readLines().count { it.contains(" W [") })
    }

    @Test fun rotatesWhenTooBig() {
        ErrorLog.useFileForTest(log)
        log.writeText("x".repeat((ErrorLog.MAX_BYTES + 10).toInt()))
        failAt("after rotate")
        assertTrue(File(dir, "error.log.1").isFile)
        assertTrue(log.length() < ErrorLog.MAX_BYTES)
        assertTrue(ErrorLog.read().contains("after rotate"))
        ErrorLog.clear()
        assertFalse(log.exists())
    }

    @Test fun withoutInitDoesNothing() {
        ErrorLog.useFileForTest(null)
        failAt("nothing")
        assertEquals("", ErrorLog.read())
    }
}
