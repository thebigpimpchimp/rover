package app.spotseek

import android.content.Intent
import android.os.Process
import android.webkit.JavascriptInterface

/** What the page can ask the app to do (window.SpotseekAndroid in the page). */
class Bridge(private val act: MainActivity) {

    private val player get() = EngineService.player

    @JavascriptInterface fun isApp(): Boolean = true

    @JavascriptInterface fun lastBitPerfectError(): String = BitPerfectPlayer.lastError
    @JavascriptInterface fun reportBitPerfect(what: String) { BitPerfectPlayer.report(what) }

    @JavascriptInterface fun bitPerfectInfo(): String = player?.info() ?: "{}"

    @JavascriptInterface fun play(path: String, startSec: Double, bits: Int) { player?.play(path, startSec, bits) }
    /** Gapless: the next song to carry straight on into ("" = none). */
    @JavascriptInterface fun queueNext(path: String, bits: Int) { player?.queueNext(path.ifEmpty { null }, bits) }
    @JavascriptInterface fun pause() { player?.pause() }
    @JavascriptInterface fun resume() { player?.resume() }
    @JavascriptInterface fun seek(sec: Double) { player?.seek(sec) }
    @JavascriptInterface fun stop() { player?.stop() }
    /** How loud the bit-perfect output is right now (0..1), -1 when it isn't playing: drives the rover's dots. */
    @JavascriptInterface fun audioLevel(): Float = player?.level() ?: -1f
    /** Works out how loud a song is over time (for the rover's dots); answers with an "envelope" event. */
    @JavascriptInterface fun requestEnvelope(path: String) { Envelope.request(path) }

    /** Status bar / navigation bar sizes in CSS px, so menus stay clear of them. */
    @JavascriptInterface fun insets(): String = "{\"top\":${MainActivity.insetTop},\"bottom\":${MainActivity.insetBottom}}"

    /** What's playing, for the lock screen and notification controls. */
    @JavascriptInterface fun mediaUpdate(json: String) { MediaControls.get(act).update(json) }

    @JavascriptInterface fun openFilesAccess() { act.runOnUiThread { act.openFilesAccess() } }

    /** A menu or the full-screen player covers the page: Android's own scroll bar would still appear when you
     *  swipe (the page behind is long, though it can't move), so it's switched off until it's uncovered. */
    @JavascriptInterface fun scrollLock(on: Boolean) { act.runOnUiThread { act.web.isVerticalScrollBarEnabled = !on } }

    /** Spotify login opens in your browser; it comes back via spotseek://login. */
    @JavascriptInterface fun openExternal(url: String) {
        act.runOnUiThread {
            act.startActivity(android.content.Intent(android.content.Intent.ACTION_VIEW, android.net.Uri.parse(url)))
        }
    }

    /** Settings → Quit spotseek: stop downloads and close the app. */
    /** Why the engine stopped, if it did (empty if it didn't say). */
    @JavascriptInterface fun engineError(): String = EngineService.startupError ?: ""

    /** The public download: bit-perfect is greyed out there for now. */
    @JavascriptInterface fun isPublicBuild(): Boolean = BuildConfig.PUBLIC_BUILD

    /** End Rover completely and open it again, which starts the engine fresh. */
    @JavascriptInterface fun restart() {
        act.runOnUiThread {
            player?.stop()
            act.stopService(Intent(act, EngineService::class.java))
            act.startActivity(Intent(act, RestartActivity::class.java).putExtra("pid", Process.myPid())
                .addFlags(Intent.FLAG_ACTIVITY_NEW_TASK))
            act.finishAndRemoveTask()
        }
    }

    @JavascriptInterface fun quit() {
        act.runOnUiThread {
            player?.stop()
            act.stopService(Intent(act, EngineService::class.java))
            act.finishAndRemoveTask()
            Process.killProcess(Process.myPid())
        }
    }
}
