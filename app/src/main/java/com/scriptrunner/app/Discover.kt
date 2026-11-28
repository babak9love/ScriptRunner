package com.scriptrunner.app

import java.net.Inet4Address
import java.net.HttpURLConnection
import java.net.NetworkInterface
import java.net.URL
import java.util.concurrent.Callable
import java.util.concurrent.ExecutorCompletionService
import java.util.concurrent.Executors

/** Finds the PC that runs the script on the phone's own network (hotspot or Wi-Fi). */
object Discover {

    /**
     * Probes every address of the local /24 network(s) on [port] and returns the first host
     * that answers [health] with 200..399, or null. Blocking: call off the main thread.
     */
    fun findHost(port: Int, health: String): String? {
        val own = HashSet<String>()
        val hosts = LinkedHashSet<String>()
        try {
            for (ni in NetworkInterface.getNetworkInterfaces()) {
                if (!ni.isUp || ni.isLoopback) continue
                val n = ni.name.lowercase()
                // mobile data / VPN / virtual interfaces are not the local network
                if (n.startsWith("rmnet") || n.startsWith("ccmni") || n.startsWith("tun") ||
                    n.startsWith("dummy") || n.startsWith("v4-")
                ) continue
                for (ia in ni.interfaceAddresses) {
                    val a = ia.address
                    if (a !is Inet4Address || !a.isSiteLocalAddress) continue
                    own.add(a.hostAddress ?: "")
                    val b = a.address
                    val prefix = "${b[0].toInt() and 255}.${b[1].toInt() and 255}.${b[2].toInt() and 255}."
                    for (i in 1..254) hosts.add(prefix + i)
                }
            }
        } catch (_: Exception) {
        }
        hosts.removeAll(own)
        if (hosts.isEmpty()) return null

        val pool = Executors.newFixedThreadPool(64)
        val ecs = ExecutorCompletionService<String?>(pool)
        try {
            for (h in hosts) ecs.submit(Callable<String?> { if (probe(h, port, health)) h else null })
            for (i in 0 until hosts.size) {
                val r = ecs.take().get()
                if (r != null) return r
            }
        } catch (_: Exception) {
        } finally {
            pool.shutdownNow()
        }
        return null
    }

    private fun probe(host: String, port: Int, health: String): Boolean {
        return try {
            val c = URL("http://$host:$port$health").openConnection() as HttpURLConnection
            c.connectTimeout = 400
            c.readTimeout = 800
            val ok = c.responseCode in 200..399
            c.disconnect()
            ok
        } catch (_: Exception) {
            false
        }
    }
}
