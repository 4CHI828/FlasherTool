package com.chi828.flasher

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.IBinder
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat

/**
 * 刷機、Sideload、備份等長時間工作進行中時的前景服務：
 * 讓系統不會在切到別的 App 或關螢幕時把連線砍掉，通知列同時顯示進度。
 */
class FlashService : Service() {

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        val n = build(this, intent?.getStringExtra("title") ?: "刷機小幫手", intent?.getStringExtra("text") ?: "", intent?.getIntExtra("pct", -1) ?: -1)
        try {
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q)
                startForeground(ID_PROGRESS, n, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
            else startForeground(ID_PROGRESS, n)
        } catch (err: Exception) {
            ErrorLog.d(err)
            stopSelf()
        }
        return START_NOT_STICKY
    }

    override fun onTimeout(startId: Int, fgsType: Int) {
        stopSelf()
    }

    companion object {
        private const val CH_PROGRESS = "progress"
        private const val CH_DONE = "done"
        private const val ID_PROGRESS = 1
        private const val ID_DONE = 2
        @Volatile private var running = false
        @Volatile private var lastUpdate = 0L

        private fun channels(ctx: Context) {
            val nm = ctx.getSystemService(NotificationManager::class.java)
            if (nm.getNotificationChannel(CH_PROGRESS) == null)
                nm.createNotificationChannel(NotificationChannel(CH_PROGRESS, "刷機進度", NotificationManager.IMPORTANCE_LOW))
            if (nm.getNotificationChannel(CH_DONE) == null)
                nm.createNotificationChannel(NotificationChannel(CH_DONE, "完成通知", NotificationManager.IMPORTANCE_HIGH).apply {
                    enableVibration(true)
                })
        }

        private fun openApp(ctx: Context) = PendingIntent.getActivity(ctx, 0,
            Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

        private fun build(ctx: Context, title: String, text: String, pct: Int): Notification {
            channels(ctx)
            return NotificationCompat.Builder(ctx, CH_PROGRESS)
                .setSmallIcon(android.R.drawable.stat_sys_download)
                .setContentTitle(title)
                .setContentText(text)
                .setStyle(NotificationCompat.BigTextStyle().bigText(text))
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setContentIntent(openApp(ctx))
                .setProgress(100, pct.coerceIn(0, 100), pct < 0)
                .build()
        }

        private fun canNotify(ctx: Context) = Build.VERSION.SDK_INT < 33 ||
                ContextCompat.checkSelfPermission(ctx, android.Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED

        /** 開始或更新進度（每秒最多更新一次通知） */
        fun update(ctx: Context, title: String, text: String, pct: Int) {
            val now = System.currentTimeMillis()
            if (running) {
                if (now - lastUpdate < 1000) return
                lastUpdate = now
                if (canNotify(ctx)) try {
                    ctx.getSystemService(NotificationManager::class.java).notify(ID_PROGRESS, build(ctx, title, text, pct))
                } catch (err: Exception) { ErrorLog.d(err) }
                return
            }
            running = true
            lastUpdate = now
            try {
                ContextCompat.startForegroundService(ctx, Intent(ctx, FlashService::class.java)
                    .putExtra("title", title).putExtra("text", text).putExtra("pct", pct))
            } catch (err: Exception) {
                ErrorLog.d(err)
                running = false
            }
        }

        fun stop(ctx: Context) {
            if (!running) return
            running = false
            try { ctx.stopService(Intent(ctx, FlashService::class.java)) } catch (err: Exception) { ErrorLog.d(err) }
        }

        /** 完成／失敗時跳出通知（App 不在前景時才需要） */
        fun done(ctx: Context, title: String, text: String) {
            if (!canNotify(ctx)) return
            channels(ctx)
            try {
                ctx.getSystemService(NotificationManager::class.java).notify(ID_DONE,
                    NotificationCompat.Builder(ctx, CH_DONE)
                        .setSmallIcon(android.R.drawable.stat_sys_download_done)
                        .setContentTitle(title)
                        .setContentText(text)
                        .setAutoCancel(true)
                        .setPriority(NotificationCompat.PRIORITY_HIGH)
                        .setContentIntent(openApp(ctx))
                        .build())
            } catch (err: Exception) { ErrorLog.d(err) }
        }
    }
}
