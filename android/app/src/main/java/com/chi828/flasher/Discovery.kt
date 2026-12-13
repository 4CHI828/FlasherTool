package com.chi828.flasher

import android.content.Context
import android.net.nsd.NsdManager
import android.net.nsd.NsdServiceInfo
import android.net.wifi.WifiManager
import java.net.Inet4Address
import java.net.InetSocketAddress
import java.net.NetworkInterface
import java.net.Socket
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.Executors
import java.util.concurrent.LinkedBlockingQueue
import java.util.concurrent.TimeUnit

/** 找到的一個可連線位址 */
data class Found(val host: String, val port: Int, val desc: String, val needPair: Boolean) {
    val addr get() = "$host:$port"
}

/**
 * 搜尋區網內可無線連線的手機：
 * 1. mDNS（NsdManager）找「無線偵錯」公告的 _adb-tls-connect／_adb-tls-pairing 服務
 * 2. 掃描同一個 /24 網段開著 5555 埠（adb tcpip）的位址
 */
object Discovery {

    fun localIpv4(): String? {
        try {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback) continue
                val name = ni.name ?: ""
                if (!(name.startsWith("wlan") || name.startsWith("eth") || name.startsWith("ap"))) continue
                for (a in ni.inetAddresses) {
                    if (a is Inet4Address && !a.isLoopbackAddress) return a.hostAddress
                }
            }
        } catch (err: Exception) {
            ErrorLog.d(err)
        }
        return null
    }

    fun search(context: Context, seconds: Int = 6): List<Found> {
        val results = ConcurrentHashMap<String, Found>()
        val wifi = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        val lock = wifi.createMulticastLock("flasher-mdns").apply { setReferenceCounted(false) }
        val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager
        val listeners = mutableListOf<NsdManager.DiscoveryListener>()
        // NsdManager 舊版本同時只能 resolve 一個服務，所以排隊一個一個來
        val queue = LinkedBlockingQueue<NsdServiceInfo>()
        try {
            lock.acquire()
            for (type in listOf("_adb-tls-connect._tcp", "_adb-tls-pairing._tcp", "_adb._tcp")) {
                val l = object : NsdManager.DiscoveryListener {
                    override fun onDiscoveryStarted(t: String) {}
                    override fun onDiscoveryStopped(t: String) {}
                    override fun onStartDiscoveryFailed(t: String, e: Int) {}
                    override fun onStopDiscoveryFailed(t: String, e: Int) {}
                    override fun onServiceLost(info: NsdServiceInfo) {}
                    override fun onServiceFound(info: NsdServiceInfo) { queue.offer(info) }
                }
                try {
                    nsd.discoverServices(type, NsdManager.PROTOCOL_DNS_SD, l)
                    listeners += l
                } catch (err: Exception) {
                    ErrorLog.d(err)
                }
            }
            val scanExec = Executors.newSingleThreadExecutor()
            val scan = try { scanExec.submit<List<String>> { scan5555() } } finally { scanExec.shutdown() }
            val end = System.currentTimeMillis() + seconds * 1000L
            while (System.currentTimeMillis() < end) {
                val info = queue.poll(300, TimeUnit.MILLISECONDS) ?: continue
                val resolved = resolve(nsd, info) ?: continue
                val host = ipv4(resolved) ?: continue
                val type = resolved.serviceType ?: info.serviceType ?: ""
                val needPair = type.contains("pairing")
                val desc = (if (needPair) "等待配對" else "無線偵錯") + "（${info.serviceName}）"
                val key = "$host:${resolved.port}"
                if (needPair) results.putIfAbsent(key, Found(host, resolved.port, desc, true))
                else results[key] = Found(host, resolved.port, desc, false)
            }
            for (ip in scan.get(5, TimeUnit.SECONDS)) {
                results.putIfAbsent("$ip:5555", Found(ip, 5555, "已開啟 5555 埠", false))
            }
        } catch (err: Exception) {
            ErrorLog.d(err)
        } finally {
            for (l in listeners) try { nsd.stopServiceDiscovery(l) } catch (err: Exception) { ErrorLog.d(err) }
            try { lock.release() } catch (err: Exception) { ErrorLog.d(err) }
        }
        return results.values.sortedBy { it.addr }
    }

    /** 取出服務的 IPv4 位址（Android 14+ 用 hostAddresses，舊版用已棄用的 host） */
    @Suppress("DEPRECATION")
    private fun ipv4(info: NsdServiceInfo): String? {
        val addrs: List<java.net.InetAddress> =
            if (android.os.Build.VERSION.SDK_INT >= 34) info.hostAddresses else listOfNotNull(info.host)
        return addrs.firstOrNull { it is Inet4Address }?.hostAddress
    }

    /**
     * QR Code 配對：對方掃描後會公告名稱為 serviceName 的 _adb-tls-pairing 服務，找到就回傳它的位址。
     * cancelled() 回傳 true 時提早結束。
     */
    fun waitPairing(context: Context, serviceName: String, seconds: Int, cancelled: () -> Boolean): Found? {
        val wifi = context.applicationContext.getSystemService(Context.WIFI_SERVICE) as WifiManager
        val lock = wifi.createMulticastLock("flasher-qr").apply { setReferenceCounted(false) }
        val nsd = context.getSystemService(Context.NSD_SERVICE) as NsdManager
        val queue = LinkedBlockingQueue<NsdServiceInfo>()
        val l = object : NsdManager.DiscoveryListener {
            override fun onDiscoveryStarted(t: String) {}
            override fun onDiscoveryStopped(t: String) {}
            override fun onStartDiscoveryFailed(t: String, e: Int) {}
            override fun onStopDiscoveryFailed(t: String, e: Int) {}
            override fun onServiceLost(info: NsdServiceInfo) {}
            override fun onServiceFound(info: NsdServiceInfo) { if (info.serviceName == serviceName) queue.offer(info) }
        }
        try {
            lock.acquire()
            nsd.discoverServices("_adb-tls-pairing._tcp", NsdManager.PROTOCOL_DNS_SD, l)
            val end = System.currentTimeMillis() + seconds * 1000L
            while (System.currentTimeMillis() < end && !cancelled()) {
                val info = queue.poll(500, TimeUnit.MILLISECONDS) ?: continue
                val r = resolve(nsd, info) ?: continue
                val host = ipv4(r) ?: continue
                return Found(host, r.port, "QR 配對（$serviceName）", true)
            }
        } catch (err: Exception) {
            ErrorLog.d(err)
        } finally {
            try { nsd.stopServiceDiscovery(l) } catch (err: Exception) { ErrorLog.d(err) }
            try { lock.release() } catch (err: Exception) { ErrorLog.d(err) }
        }
        return null
    }

    @Suppress("DEPRECATION")
    private fun resolve(nsd: NsdManager, info: NsdServiceInfo): NsdServiceInfo? {
        val box = LinkedBlockingQueue<Any>()
        try {
            nsd.resolveService(info, object : NsdManager.ResolveListener {
                override fun onResolveFailed(i: NsdServiceInfo, e: Int) { box.offer(e) }
                override fun onServiceResolved(i: NsdServiceInfo) { box.offer(i) }
            })
        } catch (err: Exception) {
            ErrorLog.d(err)
            return null
        }
        return box.poll(3, TimeUnit.SECONDS) as? NsdServiceInfo
    }

    private fun scan5555(): List<String> {
        val me = localIpv4() ?: return emptyList()
        val base = me.substringBeforeLast(".")
        val pool = Executors.newFixedThreadPool(48)
        val futures = (1..254).map { i ->
            pool.submit<String?> {
                val ip = "$base.$i"
                if (ip == me) return@submit null
                try {
                    Socket().use { it.connect(InetSocketAddress(ip, 5555), 350) }
                    ip
                } catch (_: Exception) {
                    null
                }
            }
        }
        val out = futures.mapNotNull { try { it.get() } catch (err: Exception) { ErrorLog.d(err); null } }
        pool.shutdownNow()
        return out
    }
}
