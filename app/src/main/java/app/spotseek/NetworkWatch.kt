package app.spotseek

import android.content.Context
import android.net.ConnectivityManager
import android.net.Network
import android.net.NetworkCapabilities
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/**
 * Tells Rover's engine whether the phone is on mobile data, so "Wi-Fi only" can pause downloads.
 * Watches the network the phone is actually using and reports every change to the local server.
 */
class NetworkWatch(context: Context, private val port: Int) {

    private val cm = context.getSystemService(ConnectivityManager::class.java)
    @Volatile private var mobile = false
    @Volatile private var sent: Boolean? = null
    @Volatile private var running = true

    private val callback = object : ConnectivityManager.NetworkCallback() {
        override fun onCapabilitiesChanged(network: Network, caps: NetworkCapabilities) {
            // mobile data = the phone's cellular connection (Wi-Fi, ethernet and USB count as not mobile)
            mobile = caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR) &&
                    !caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)
            report()
        }
        override fun onLost(network: Network) { mobile = false; report() }
    }

    fun start() {
        try { cm.registerDefaultNetworkCallback(callback) } catch (_: Exception) { }
        // keep the engine in step: it may not be listening yet when the app starts, or may restart
        thread(isDaemon = true, name = "rover-net") {
            var ticks = 0
            while (running) {
                // report when the engine hasn't confirmed the current state, and every minute anyway
                // (in case the engine restarted and forgot)
                if (sent != mobile || ticks % 12 == 0) report()
                ticks++
                Thread.sleep(5000)
            }
        }
    }

    private fun report() {
        val value = mobile
        thread(isDaemon = true) {
            try {
                val c = URL("http://127.0.0.1:$port/api/network").openConnection() as HttpURLConnection
                c.requestMethod = "POST"; c.doOutput = true
                c.connectTimeout = 2000; c.readTimeout = 3000
                c.setRequestProperty("Content-Type", "application/json")
                c.outputStream.use { it.write("{\"mobile\": $value}".toByteArray()) }
                if (c.responseCode == 200) sent = value
                c.disconnect()
            } catch (_: Exception) { /* engine not up yet: the loop tries again */ }
        }
    }

    fun stop() {
        running = false
        try { cm.unregisterNetworkCallback(callback) } catch (_: Exception) { }
    }
}
