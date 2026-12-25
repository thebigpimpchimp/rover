package app.spotseek

import android.content.Context
import android.content.Intent
import android.media.AudioAttributes
import android.media.AudioFocusRequest
import android.media.AudioManager
import android.media.MediaPlayer
import android.os.Handler
import android.os.Looper

/**
 * Plays songs without Rover's screen: used when music is started from Android Auto or the
 * phone's media controls while the app isn't open. When the app's own player starts,
 * this one stops, so only one plays at a time.
 */
object NativePlayer {

    data class Song(val file: String, val title: String, val artist: String, val album: String,
                    val artists: List<String> = emptyList())   // Spotify's artist list, when Rover has it

    private val main = Handler(Looper.getMainLooper())
    private var mp: MediaPlayer? = null
    private var ctx: Context? = null
    private var focus: AudioFocusRequest? = null

    @Volatile var active = false        // has a queue (playing or paused)
        private set
    var queue: List<Song> = emptyList(); private set
    private var original: List<Song> = emptyList()
    var index = 0; private set
    var from = ""; private set
    var shuffled = false; private set

    val current: Song? get() = queue.getOrNull(index)
    val playing: Boolean get() = try { mp?.isPlaying == true } catch (_: Exception) { false }
    val positionMs: Long get() = try { (mp?.currentPosition ?: 0).toLong() } catch (_: Exception) { 0L }
    val durationMs: Long get() = try { (mp?.duration ?: 0).toLong().coerceAtLeast(0) } catch (_: Exception) { 0L }

    private val ticker = object : Runnable {
        override fun run() { publish(); if (playing) main.postDelayed(this, 5000) }
    }

    fun playQueue(context: Context, songs: List<Song>, start: Int, fromName: String, shuffle: Boolean = false) {
        if (songs.isEmpty()) return
        ctx = context.applicationContext
        keepEngineRunning()
        original = songs; from = fromName
        if (shuffle) {
            val first = songs.getOrNull(start)?.takeIf { start >= 0 }
            val rest = songs.filterIndexed { i, _ -> i != start || first == null }.shuffled()
            queue = listOfNotNull(first) + rest; index = 0; shuffled = true
        } else {
            queue = songs; index = start.coerceIn(0, songs.size - 1); shuffled = false
        }
        active = true
        load(true)
    }

    private fun load(play: Boolean) {
        val song = current ?: return stop()
        release()
        val p = MediaPlayer()
        p.setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
            .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build())
        p.setOnCompletionListener { next() }
        p.setOnErrorListener { _, _, _ -> main.post { next() }; true }
        try {
            p.setDataSource(song.file)
            p.setOnPreparedListener { if (play && requestFocus()) it.start(); publish(); main.removeCallbacks(ticker); main.post(ticker) }
            p.prepareAsync()
            mp = p
        } catch (_: Exception) {
            p.release(); main.post { next() }
        }
        publish()
        Recent.save(ctx, song, from)
    }

    fun play() {
        val p = mp ?: return load(true)
        if (requestFocus()) try { p.start() } catch (_: Exception) { }
        publish(); main.removeCallbacks(ticker); main.post(ticker)
    }

    fun pause() { try { mp?.pause() } catch (_: Exception) { }; publish() }
    fun toggle() { if (playing) pause() else play() }
    fun seekTo(ms: Long) { try { mp?.seekTo(ms.toInt()) } catch (_: Exception) { }; publish() }

    fun next() {
        if (index + 1 < queue.size) { index++; load(true) } else { pause(); seekTo(0) }
    }

    fun prev() {
        if (positionMs > 3000 || index == 0) seekTo(0) else { index--; load(true) }
    }

    fun toggleShuffle() {
        val cur = current ?: return
        if (!shuffled) {
            original = queue
            queue = listOf(cur) + queue.filterIndexed { i, _ -> i != index }.shuffled(); index = 0; shuffled = true
        } else {
            queue = original; index = queue.indexOfFirst { it.file == cur.file }.coerceAtLeast(0); shuffled = false
        }
        publish()
    }

    /** The app's own player took over (or Rover is closing): stop and let go. */
    fun stop() {
        main.removeCallbacks(ticker)
        release()
        active = false
        abandonFocus()
    }

    private fun release() {
        try { mp?.release() } catch (_: Exception) { }
        mp = null
    }

    private fun publish() {
        val s = current ?: return
        val c = ctx ?: return
        MediaControls.get(c).showNative(s, playing, positionMs, durationMs, from, shuffled)
    }

    private fun keepEngineRunning() {
        val c = ctx ?: return
        // keeps the music going with the screen off (allowed here: playback was started from the media controls)
        try { c.startForegroundService(Intent(c, EngineService::class.java)) } catch (_: Exception) { }
    }

    private val focusListener = AudioManager.OnAudioFocusChangeListener { change ->
        when (change) {
            AudioManager.AUDIOFOCUS_LOSS -> main.post { pause() }
            AudioManager.AUDIOFOCUS_LOSS_TRANSIENT -> main.post { pause(); resumeAfterFocus = true }
            AudioManager.AUDIOFOCUS_GAIN -> main.post { if (resumeAfterFocus) { resumeAfterFocus = false; play() } }
        }
    }
    private var resumeAfterFocus = false

    private fun requestFocus(): Boolean {
        val am = ctx?.getSystemService(AudioManager::class.java) ?: return true
        val req = focus ?: AudioFocusRequest.Builder(AudioManager.AUDIOFOCUS_GAIN)
            .setAudioAttributes(AudioAttributes.Builder().setUsage(AudioAttributes.USAGE_MEDIA)
                .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC).build())
            .setOnAudioFocusChangeListener(focusListener).build().also { focus = it }
        return am.requestAudioFocus(req) != AudioManager.AUDIOFOCUS_REQUEST_FAILED
    }

    private fun abandonFocus() {
        val am = ctx?.getSystemService(AudioManager::class.java) ?: return
        focus?.let { am.abandonAudioFocusRequest(it) }
    }

    /** Headphones unplugged / Bluetooth disconnected: pause, like any music player. */
    fun becomingNoisy() { if (active && playing) pause() }
}

/** The last song played, so "play" in the car can pick up where you left off. */
object Recent {
    fun save(ctx: Context?, s: NativePlayer.Song, from: String) {
        ctx ?: return
        ctx.getSharedPreferences("recent", Context.MODE_PRIVATE).edit()
            .putString("file", s.file).putString("title", s.title).putString("artist", s.artist)
            .putString("album", s.album).putString("from", from).apply()
    }

    fun load(ctx: Context): Pair<NativePlayer.Song, String>? {
        val p = ctx.getSharedPreferences("recent", Context.MODE_PRIVATE)
        val f = p.getString("file", null) ?: return null
        return NativePlayer.Song(f, p.getString("title", "") ?: "", p.getString("artist", "") ?: "",
            p.getString("album", "") ?: "") to (p.getString("from", "") ?: "")
    }
}
