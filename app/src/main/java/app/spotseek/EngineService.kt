package app.spotseek

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import com.chaquo.python.Python
import com.chaquo.python.android.AndroidPlatform
import kotlin.concurrent.thread

/**
 * Runs spotseek's engine (Python: Soulseek, downloads, the app's screens) in the
 * background with a notification, so downloads keep going with the screen off.
 */
class EngineService : Service() {

    companion object {
        @Volatile var player: BitPerfectPlayer? = null
        @Volatile var startupError: String? = null
        val media: MediaControls? get() = MediaControls.existing()
        @Volatile var net: NetworkWatch? = null
        @Volatile private var engineStarted = false
        private const val CHANNEL = "engine"

        /** Starts the engine (your library, downloads, the app's screens) once, in this process. */
        fun startEngineOnly(ctx: android.content.Context) {
            synchronized(this) { if (engineStarted) return; engineStarted = true }
            val app = ctx.applicationContext
            thread(name = "spotseek-engine") {
                try {
                    if (!Python.isStarted()) Python.start(AndroidPlatform(app))
                    Python.getInstance().getModule("android_main")
                        .callAttr("start", app.filesDir.absolutePath)
                } catch (t: Throwable) {
                    val file = java.io.File(app.filesDir, "spotseek/startup-error.txt")
                    startupError = (if (file.exists()) file.readText() else "") + "\n" + t.toString()
                    android.util.Log.e("spotseek", "engine failed", t)
                }
            }
        }
    }

    private var wakeLock: PowerManager.WakeLock? = null
    private var wifiLock: WifiManager.WifiLock? = null
    private var multicastLock: WifiManager.MulticastLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onCreate() {
        super.onCreate()
        val nm = getSystemService(NotificationManager::class.java)
        nm.createNotificationChannel(
            NotificationChannel(CHANNEL, "Rover running", NotificationManager.IMPORTANCE_LOW).apply {
                description = "Shown while Rover can download in the background"
                setShowBadge(false)
            })
        val open = PendingIntent.getActivity(this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)
        val notification = Notification.Builder(this, CHANNEL)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
            .setContentTitle("Rover")
            .setContentText("Ready. Downloads keep going with the screen off.")
            .setContentIntent(open)
            .setOngoing(true)
            .build()
        if (Build.VERSION.SDK_INT >= 34) {
            startForeground(1, notification, ServiceInfo.FOREGROUND_SERVICE_TYPE_SPECIAL_USE)
        } else {
            startForeground(1, notification)
        }

        // keep the CPU and Wi-Fi awake while Rover downloads
        wakeLock = getSystemService(PowerManager::class.java)
            .newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "spotseek:engine").apply { acquire() }
        val wifi = applicationContext.getSystemService(WifiManager::class.java)
        @Suppress("DEPRECATION")
        wifiLock = wifi.createWifiLock(WifiManager.WIFI_MODE_FULL_HIGH_PERF, "spotseek:wifi").apply { acquire() }
        multicastLock = wifi.createMulticastLock("spotseek:upnp").apply { setReferenceCounted(false); acquire() }

        if (player == null) player = BitPerfectPlayer(applicationContext)
        MediaControls.get(this)
        if (net == null) net = NetworkWatch(this, 8766).also { it.start() }

        startEngineOnly(this)
    }

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        // play / pause / next / previous pressed in the notification or on the lock screen
        intent?.action?.takeIf { it.startsWith("media:") }?.let { MediaControls.get(this).command(it.removePrefix("media:")) }
        return START_STICKY
    }

    override fun onDestroy() {
        player?.stop()
        media?.release()
        net?.stop(); net = null
        try { wakeLock?.release() } catch (_: Exception) { }
        try { wifiLock?.release() } catch (_: Exception) { }
        try { multicastLock?.release() } catch (_: Exception) { }
        super.onDestroy()
    }
}
