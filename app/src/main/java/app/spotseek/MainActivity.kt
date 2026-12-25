package app.spotseek

import android.Manifest
import android.annotation.SuppressLint
import android.app.AlertDialog
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Color
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.Environment
import android.provider.Settings
import android.webkit.ValueCallback
import android.widget.FrameLayout
import androidx.core.view.ViewCompat
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import android.webkit.WebChromeClient
import android.webkit.WebResourceRequest
import android.webkit.WebView
import android.webkit.WebViewClient
import androidx.activity.ComponentActivity
import androidx.activity.OnBackPressedCallback
import androidx.activity.result.contract.ActivityResultContracts
import java.lang.ref.WeakReference
import java.net.HttpURLConnection
import java.net.URL
import kotlin.concurrent.thread

/** Shows spotseek's own screens (served by the engine running on the phone) full screen. */
class MainActivity : ComponentActivity() {

    companion object {
        const val APP_URL = "http://127.0.0.1:8766/"
        private var current: WeakReference<MainActivity>? = null

        /** Send an event from the bit-perfect player to the page. */
        fun sendToPage(type: String, json: String) {
            val act = current?.get() ?: return
            val js = "window.nativeAudioEvent && nativeAudioEvent(${quote(type)}, ${quote(json)})"
            act.runOnUiThread { act.web.evaluateJavascript(js, null) }
        }

        @Volatile var insetTop = 0f
        @Volatile var insetBottom = 0f

        /** Lock screen / notification button → the page's player. */
        fun sendCommand(cmd: String) {
            val act = current?.get() ?: return
            act.runOnUiThread { act.web.evaluateJavascript("window.mediaCommand && mediaCommand(${quote(cmd)})", null) }
        }

        /** Rover's screen (and its player) is there to take commands. */
        fun alive(): Boolean = current?.get()?.let { !it.isFinishing && !it.isDestroyed } == true

        private fun quote(s: String): String =
            "\"" + s.replace("\\", "\\\\").replace("\"", "\\\"").replace("\n", "\\n") + "\""
    }

    lateinit var web: WebView
    private var fileCallback: ValueCallback<Array<Uri>>? = null

    private val pickImage = registerForActivityResult(ActivityResultContracts.GetContent()) { uri ->
        fileCallback?.onReceiveValue(if (uri != null) arrayOf(uri) else null)
        fileCallback = null
    }

    private val askNotifications =
        registerForActivityResult(ActivityResultContracts.RequestPermission()) { }

    @SuppressLint("SetJavaScriptEnabled")
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        current = WeakReference(this)

        web = WebView(this)
        web.setBackgroundColor(Color.parseColor("#0D0E11"))
        // no edge stretch: Android stretches the whole view (menus and buttons too) at the ends of a page
        web.overScrollMode = android.view.View.OVER_SCROLL_NEVER
        // Android 15 draws apps behind the status and navigation bars; pad the screen so the
        // header isn't cut off at the top and the tabs aren't hidden at the bottom
        val root = FrameLayout(this)
        root.setBackgroundColor(Color.parseColor("#0D0E11"))
        root.addView(web, FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT, FrameLayout.LayoutParams.MATCH_PARENT))
        setContentView(root)
        WindowCompat.setDecorFitsSystemWindows(window, false)
        ViewCompat.setOnApplyWindowInsetsListener(root) { v, insets ->
            val bars = insets.getInsets(WindowInsetsCompat.Type.systemBars() or WindowInsetsCompat.Type.displayCutout())
            val ime = insets.getInsets(WindowInsetsCompat.Type.ime())
            // draw behind the status and navigation bars (so the full-screen player reaches the edges);
            // the page moves its menus and buttons clear of them using these sizes
            v.setPadding(bars.left, 0, bars.right, ime.bottom)
            val d = resources.displayMetrics.density
            insetTop = bars.top / d
            insetBottom = if (ime.bottom > 0) 0f else bars.bottom / d
            web.evaluateJavascript("window.setInsets && setInsets($insetTop, $insetBottom)", null)
            WindowInsetsCompat.CONSUMED
        }
        WindowCompat.getInsetsController(window, root).apply {
            isAppearanceLightStatusBars = false
            isAppearanceLightNavigationBars = false
        }

        with(web.settings) {
            javaScriptEnabled = true
            domStorageEnabled = true
            mediaPlaybackRequiresUserGesture = false
            loadWithOverviewMode = true
            useWideViewPort = true
        }
        web.addJavascriptInterface(Bridge(this), "SpotseekAndroid")

        web.webViewClient = object : WebViewClient() {
            override fun shouldOverrideUrlLoading(view: WebView, req: WebResourceRequest): Boolean {
                val host = req.url.host ?: return false
                // the app itself and the Spotify login stay inside the app
                if (host == "127.0.0.1" || host == "localhost" || host == "accounts.spotify.com" ||
                    host.endsWith(".spotify.com") && req.url.path?.startsWith("/login") == true ||
                    host.endsWith("spotifycdn.com")) return false
                // everything else (e.g. the Spotify developer dashboard) opens in your browser
                startActivity(Intent(Intent.ACTION_VIEW, req.url))
                return true
            }
        }
        web.webChromeClient = object : WebChromeClient() {
            override fun onShowFileChooser(
                view: WebView, callback: ValueCallback<Array<Uri>>, params: FileChooserParams
            ): Boolean {
                fileCallback?.onReceiveValue(null)
                fileCallback = callback
                pickImage.launch("image/*")
                return true
            }
        }

        onBackPressedDispatcher.addCallback(this, object : OnBackPressedCallback(true) {
            override fun handleOnBackPressed() {
                web.evaluateJavascript("window.androidBack ? androidBack() : false") { handled ->
                    if (handled != "true") moveTaskToBack(true)   // keep running in the background
                }
            }
        })

        showStarting()
        askPermissions()
        startForegroundService(Intent(this, EngineService::class.java))
        waitForEngineThenLoad()
    }

    private fun page(body: String) =
        "<html><head><meta name='viewport' content='width=device-width,initial-scale=1'></head>" +
        "<body style='margin:0;background:#0d0e11;color:#f2f3f5;font:16px sans-serif'>$body</body></html>"

    private fun showStarting(extra: String = "") {
        val html = page("""
            <div style="display:flex;align-items:center;justify-content:center;height:100vh;flex-direction:column;gap:16px;padding:24px;text-align:center">
            <div style="width:72px;height:72px;border-radius:18px;background:#e5583a"></div>
            <div style="font-size:20px;font-weight:600">Starting Rover…</div>
            <div style="color:#8b919c;font-size:15px">$extra</div></div>""")
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null)
    }

    private fun showError(text: String) {
        val safe = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
        val html = page("""
            <div style="padding:24px">
            <h2 style="margin:0 0 8px">Rover couldn't start</h2>
            <p style="color:#8b919c">Please take a screenshot of this screen (scroll down for all of it) and send it to Claude.</p>
            <pre style="white-space:pre-wrap;word-break:break-word;font-size:12px;background:#16181d;padding:12px;border-radius:10px;user-select:text">$safe</pre>
            </div>""")
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null)
    }

    private fun waitForEngineThenLoad() {
        thread {
            val started = System.currentTimeMillis()
            var shownHint = false
            while (true) {
                EngineService.startupError?.let { err -> runOnUiThread { showError(err) }; return@thread }
                try {
                    val c = URL(APP_URL + "api/ping").openConnection() as HttpURLConnection
                    c.connectTimeout = 1000; c.readTimeout = 1000
                    if (c.responseCode == 200) {
                        runOnUiThread { web.loadUrl(APP_URL) }
                        return@thread
                    }
                } catch (_: Exception) { }
                val waited = (System.currentTimeMillis() - started) / 1000
                if (waited >= 8 && !shownHint) {
                    shownHint = true
                    runOnUiThread { showStarting("The first start after installing or updating can take up to a minute while Rover unpacks itself.") }
                }
                if (waited >= 180) {
                    runOnUiThread { showError("Rover's engine didn't start within 3 minutes and reported no error.") }
                    return@thread
                }
                Thread.sleep(500)
            }
        }
    }

    private fun askPermissions() {
        if (Build.VERSION.SDK_INT >= 33 &&
            checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            askNotifications.launch(Manifest.permission.POST_NOTIFICATIONS)
        }
        if (Build.VERSION.SDK_INT >= 30 && !Environment.isExternalStorageManager()) {
            AlertDialog.Builder(this)
                .setTitle("Allow access to your music folder")
                .setMessage("Rover saves songs into your phone's Music folder and lets you pick folders in Settings. " +
                        "On the next screen, turn on \"Allow access to manage all files\" for Rover.")
                .setPositiveButton("Continue") { _, _ -> openFilesAccess() }
                .setNegativeButton("Not now", null)
                .show()
        }
    }

    fun openFilesAccess() {
        try {
            startActivity(Intent(Settings.ACTION_MANAGE_APP_ALL_FILES_ACCESS_PERMISSION,
                Uri.parse("package:$packageName")))
        } catch (_: Exception) {
            startActivity(Intent(Settings.ACTION_MANAGE_ALL_FILES_ACCESS_PERMISSION))
        }
    }

    /** The browser sends you back here (spotseek://login) after logging in to Spotify. */
    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        setIntent(intent)
        if (intent.data?.scheme == "spotseek") {
            web.evaluateJavascript("window.afterLogin && afterLogin()", null)
        }
    }

    override fun onResume() {
        super.onResume()
        // coming back from the browser by any route: check the login again
        if (::web.isInitialized) web.evaluateJavascript("window.afterLogin && afterLogin()", null)
    }

    override fun onDestroy() {
        if (current?.get() === this) current = null
        super.onDestroy()
    }
}
