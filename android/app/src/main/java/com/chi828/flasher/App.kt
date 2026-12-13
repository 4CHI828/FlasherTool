package com.chi828.flasher

import android.app.Application

class App : Application() {
    override fun onCreate() {
        super.onCreate()
        // 錯誤日誌：被略過的錯誤、沒被抓到的錯誤都記到 files/logs/error.log
        ErrorLog.init(this, BuildConfigCompat.versionName(this))
    }
}
