package app.spotseek

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.drawable.Icon
import android.media.MediaMetadata
import android.media.session.MediaSession
import android.media.session.PlaybackState
import android.os.Bundle
import org.json.JSONArray
import org.json.JSONObject
import java.net.URL
import kotlin.concurrent.thread

/**
 * Lock-screen / notification media controls and Android Auto all talk to this one media session.
 * What's playing comes from the app's player when Rover is open, or from NativePlayer when music
 * was started from the car without the app. Buttons go to whichever is playing.
 */
class MediaControls private constructor(private val ctx: Context) {

    companion object {
        private const val CHANNEL = "media"; private const val ID = 2
        const val ACTION_SHUFFLE = "rover.shuffle"; const val ACTION_LIKE = "rover.like"; const val ACTION_STAR = "rover.star"
        const val ACTION_BACK = "rover.skipb"; const val ACTION_FWD = "rover.skipf"   // podcasts: back / forward by seconds
        @Volatile private var inst: MediaControls? = null
        fun get(c: Context): MediaControls = inst ?: synchronized(this) { inst ?: MediaControls(c.applicationContext).also { inst = it } }
        fun existing(): MediaControls? = inst
    }

    private val nm = ctx.getSystemService(NotificationManager::class.java)
    val session = MediaSession(ctx, "rover")

    @Volatile private var title = ""
    @Volatile private var artist = ""
    @Volatile private var album = ""
    @Volatile private var file = ""
    @Volatile private var playing = false
    @Volatile private var shuffled = false
    @Volatile private var posMs = 0L
    @Volatile private var durMs = 0L
    @Volatile private var artKey: String? = null
    @Volatile private var art: Bitmap? = null
    @Volatile private var liked = false
    @Volatile private var starred = false
    @Volatile private var pod = false        // a podcast episode: back/forward by seconds instead of previous/next
    @Volatile private var backSec = 15
    @Volatile private var fwdSec = 30

    init {
        nm.createNotificationChannel(NotificationChannel(CHANNEL, "Now playing", NotificationManager.IMPORTANCE_LOW).apply {
            description = "Playback controls on the lock screen and in notifications"
            setShowBadge(false)
        })
        session.setCallback(object : MediaSession.Callback() {
            override fun onPlay() = command("play")
            override fun onPause() = command("pause")
            override fun onSkipToNext() = command("next")
            override fun onSkipToPrevious() = command("prev")
            override fun onSeekTo(pos: Long) = command("seek:${pos / 1000.0}")
            override fun onStop() = command("pause")
            override fun onCustomAction(action: String, extras: Bundle?) {
                when (action) { ACTION_SHUFFLE -> command("shuffle"); ACTION_LIKE -> command("like"); ACTION_STAR -> command("star")
                    ACTION_BACK -> command("skipb"); ACTION_FWD -> command("skipf") }
            }
            // Android Auto / the media controls picked something to play
            override fun onPlayFromMediaId(mediaId: String, extras: Bundle?) = playFromId(mediaId)
            override fun onPlayFromSearch(query: String?, extras: Bundle?) {
                thread {
                    val found = if (query.isNullOrBlank()) RoverLibrary.songs() else RoverLibrary.search(query)
                    if (found.isNotEmpty()) startQueue(found, 0, if (query.isNullOrBlank()) "Your library" else "Search", query.isNullOrBlank())
                }
            }
            override fun onPrepare() { }
        }, android.os.Handler(android.os.Looper.getMainLooper()))   // buttons always arrive on the main thread
        session.setSessionActivity(openApp())
        session.isActive = true
        androidx.core.content.ContextCompat.registerReceiver(ctx, object : android.content.BroadcastReceiver() {
            override fun onReceive(c: Context?, i: Intent?) { NativePlayer.becomingNoisy() }
        }, android.content.IntentFilter(android.media.AudioManager.ACTION_AUDIO_BECOMING_NOISY), androidx.core.content.ContextCompat.RECEIVER_NOT_EXPORTED)
    }

    // ---- where button presses go ----
    private val pageAlive get() = MainActivity.alive()

    fun command(c: String) {
        if (NativePlayer.active || !pageAlive) {
            when {
                c == "play" -> if (NativePlayer.active) NativePlayer.play() else resumeRecent()
                c == "pause" -> NativePlayer.pause()
                c == "toggle" -> NativePlayer.toggle()
                c == "next" -> NativePlayer.next()
                c == "prev" -> NativePlayer.prev()
                c == "shuffle" -> NativePlayer.toggleShuffle()
                c == "like" -> like()
                c == "star" -> star()
                c == "skipb" || c == "skipf" -> { }   // only the app plays podcasts
                c.startsWith("seek:") -> NativePlayer.seekTo(((c.removePrefix("seek:").toDoubleOrNull() ?: 0.0) * 1000).toLong())
            }
        } else {
            MainActivity.sendCommand(c)
            if (c == "like") { liked = true; publish() }
            if (c == "star") { starred = !starred; publish() }   // the page stars it and reports back
        }
    }

    private fun like() {
        val f = NativePlayer.current?.file ?: file
        if (f.isBlank()) return
        thread { if (RoverLibrary.like(f)) { liked = true; publish() } }
    }

    /** The star: favourite (or unfavourite) the song that's playing. */
    private fun star() {
        val f = NativePlayer.current?.file ?: file
        if (f.isBlank()) return
        val on = !starred
        thread { if (RoverLibrary.setFavourite(f, on)) { starred = on; publish() } }
    }

    private fun refreshStar(f: String) {
        if (f.isBlank()) { starred = false; return }
        thread { val v = RoverLibrary.isFavourite(f); if (f == file && v != starred) { starred = v; publish() } }
    }

    private fun resumeRecent() {
        val (s, from) = Recent.load(ctx) ?: return
        thread { startQueue(listOf(s), 0, from) }
    }

    /** media ids from RoverMediaService: "play|<list>|<index>" or "shuffle|<list>". */
    fun playFromId(id: String) {
        thread {
            val kind = id.substringBefore("|")
            var rest = id.substringAfter("|", "")
            var index = 0
            if (kind == "play") { index = rest.substringAfterLast("|").toIntOrNull() ?: 0; rest = rest.substringBeforeLast("|") }
            if (rest == "recent") { resumeRecent(); return@thread }
            val songs = RoverMediaService.songsFor(rest)
            if (songs.isEmpty()) return@thread
            val name = RoverMediaService.titleFor(rest)
            if (kind == "shuffle") startQueue(songs, -1, name, true) else startQueue(songs, index, name, false)
        }
    }

    private fun startQueue(songs: List<NativePlayer.Song>, start: Int, from: String, shuffle: Boolean = false) {
        if (pageAlive && !NativePlayer.active) {
            // Rover is open: its own player plays it, so the app and the car show the same thing
            val o = JSONObject().put("files", JSONArray(songs.map { it.file })).put("i", start.coerceAtLeast(0))
                .put("from", from).put("shuffle", shuffle)
            MainActivity.sendCommand("playq:$o")
        } else {
            android.os.Handler(android.os.Looper.getMainLooper()).post {
                NativePlayer.playQueue(ctx, songs, if (shuffle && start < 0) (songs.indices).random() else start, from, shuffle)
            }
        }
    }

    // ---- what's playing ----
    private fun openApp(): PendingIntent = PendingIntent.getActivity(
        ctx, 10, Intent(ctx, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    private fun button(cmd: String, code: Int): PendingIntent = PendingIntent.getService(
        ctx, code, Intent(ctx, EngineService::class.java).setAction("media:$cmd"),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    /** Called by the page (JSON: title, artist, album, art, playing, pos, dur, file, shuffled). */
    fun update(json: String) {
        val o = try { JSONObject(json) } catch (_: Exception) { return }
        if (o.optBoolean("playing") && NativePlayer.active) NativePlayer.stop()   // the app's player took over
        if (NativePlayer.active) return
        val f = o.optString("file")
        if (f != file) liked = false
        if (o.has("starred")) starred = o.optBoolean("starred")
        title = o.optString("title"); artist = o.optString("artist"); album = o.optString("album"); file = f
        playing = o.optBoolean("playing"); shuffled = o.optBoolean("shuffled")
        pod = o.optBoolean("pod"); backSec = o.optInt("back", 15); fwdSec = o.optInt("fwd", 30)
        posMs = (o.optDouble("pos", 0.0) * 1000).toLong(); durMs = (o.optDouble("dur", 0.0) * 1000).toLong()
        loadArt(f.ifBlank { o.optString("art") }, o.optString("art").ifBlank { null })
        if (f.isNotBlank()) Recent.save(ctx, NativePlayer.Song(f, title, artist, ""), album)
        publish()
    }

    /** Called by NativePlayer. */
    fun showNative(s: NativePlayer.Song, isPlaying: Boolean, pos: Long, dur: Long, from: String, isShuffled: Boolean) {
        val changed = s.file != file
        if (changed) liked = false
        title = s.title; artist = s.artist; album = from; file = s.file; pod = false
        if (changed) refreshStar(s.file)
        playing = isPlaying; posMs = pos; durMs = dur; shuffled = isShuffled
        loadArt(s.file, null)
        publish()
    }

    private fun loadArt(key: String, url: String?) {
        if (key == artKey) return
        artKey = key; art = null
        if (key.isBlank()) return
        thread {
            try {
                val bytes = if (url != null) URL(url).openStream().use { it.readBytes() }
                            else RoverLibrary.bytes("/art?f=" + RoverLibrary.enc(key))
                val bmp = bytes?.let { BitmapFactory.decodeByteArray(it, 0, it.size) }
                if (artKey == key && bmp != null) { art = Bitmap.createScaledBitmap(bmp, 512, 512, true); publish() }
            } catch (_: Exception) { }
        }
    }

    @Synchronized private fun publish(showNotification: Boolean = true) {
        try { publishNow(showNotification) } catch (_: Throwable) { }
    }

    private fun publishNow(showNotification: Boolean) {
        val meta = MediaMetadata.Builder()
            .putString(MediaMetadata.METADATA_KEY_TITLE, title)
            .putString(MediaMetadata.METADATA_KEY_ARTIST, artist)
            .putString(MediaMetadata.METADATA_KEY_ALBUM, album)
            .putString(MediaMetadata.METADATA_KEY_DISPLAY_TITLE, title)
            .putString(MediaMetadata.METADATA_KEY_DISPLAY_SUBTITLE, artist)
            .putLong(MediaMetadata.METADATA_KEY_DURATION, durMs)
        if (file.isNotBlank()) meta.putString(MediaMetadata.METADATA_KEY_ALBUM_ART_URI, RoverLibrary.artUri(file).toString())
        art?.let { meta.putBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART, it) }
        session.setMetadata(meta.build())
        val stB = PlaybackState.Builder()
        if (pod) {
            // no previous/next: the lock screen and quick settings fill those places with these two, in this order
            stB.setActions(PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or PlaybackState.ACTION_PLAY_PAUSE or
                    PlaybackState.ACTION_SEEK_TO or PlaybackState.ACTION_STOP or PlaybackState.ACTION_PLAY_FROM_MEDIA_ID or PlaybackState.ACTION_PLAY_FROM_SEARCH)
                .setState(if (playing) PlaybackState.STATE_PLAYING else PlaybackState.STATE_PAUSED, posMs, if (playing) 1f else 0f)
                .addCustomAction(PlaybackState.CustomAction.Builder(ACTION_BACK, "Back $backSec seconds", backIcon()).build())
                .addCustomAction(PlaybackState.CustomAction.Builder(ACTION_FWD, "Forward $fwdSec seconds", fwdIcon()).build())
            session.setPlaybackState(stB.build())
        }
        val st = if (pod) null else stB
            .setActions(PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or PlaybackState.ACTION_PLAY_PAUSE or
                    PlaybackState.ACTION_SKIP_TO_NEXT or PlaybackState.ACTION_SKIP_TO_PREVIOUS or
                    PlaybackState.ACTION_SEEK_TO or PlaybackState.ACTION_STOP or
                    PlaybackState.ACTION_PLAY_FROM_MEDIA_ID or PlaybackState.ACTION_PLAY_FROM_SEARCH)
            .setState(if (playing) PlaybackState.STATE_PLAYING else PlaybackState.STATE_PAUSED,
                posMs, if (playing) 1f else 0f)
            // extra buttons on the car's screen
            .addCustomAction(PlaybackState.CustomAction.Builder(ACTION_SHUFFLE, if (shuffled) "Shuffle on" else "Shuffle",
                if (shuffled) R.drawable.ic_shuffle_on else R.drawable.ic_shuffle).build())
            .addCustomAction(PlaybackState.CustomAction.Builder(ACTION_LIKE, if (liked) "In Liked Songs" else "Add to Liked Songs",
                if (liked) R.drawable.ic_heart_on else R.drawable.ic_heart).build())
            .build()
        if (st != null) session.setPlaybackState(st)
        if (!showNotification || title.isBlank()) return

        val prev = if (pod) Notification.Action.Builder(Icon.createWithResource(ctx, backIcon()), "Back $backSec seconds", button("skipb", 15)).build()
            else Notification.Action.Builder(Icon.createWithResource(ctx, android.R.drawable.ic_media_previous), "Previous", button("prev", 11)).build()
        val toggle = if (playing)
            Notification.Action.Builder(Icon.createWithResource(ctx, android.R.drawable.ic_media_pause), "Pause", button("pause", 12)).build()
        else
            Notification.Action.Builder(Icon.createWithResource(ctx, android.R.drawable.ic_media_play), "Play", button("play", 13)).build()
        val next = if (pod) Notification.Action.Builder(Icon.createWithResource(ctx, fwdIcon()), "Forward $fwdSec seconds", button("skipf", 16)).build()
            else Notification.Action.Builder(Icon.createWithResource(ctx, android.R.drawable.ic_media_next), "Next", button("next", 14)).build()

        val n = Notification.Builder(ctx, CHANNEL)
            .setSmallIcon(R.drawable.ic_stat_rover)
            .setContentTitle(title)
            .setContentText(artist)
            .setSubText(album.ifBlank { null })
            .setContentIntent(openApp())
            .setVisibility(Notification.VISIBILITY_PUBLIC)   // full controls on the lock screen
            .setOngoing(playing)
            .setShowWhen(false)
            .addAction(prev).addAction(toggle).addAction(next)
            .setStyle(Notification.MediaStyle().setMediaSession(session.sessionToken).setShowActionsInCompactView(0, 1, 2))
        art?.let { n.setLargeIcon(it) }
        try {
            nm.notify(ID, n.build())
        } catch (_: Throwable) { }
    }

    private fun backIcon() = when { backSec <= 5 -> R.drawable.ic_back_5; backSec <= 10 -> R.drawable.ic_back_10; backSec <= 15 -> R.drawable.ic_back_15; else -> R.drawable.ic_back_30 }
    private fun fwdIcon() = when { fwdSec <= 5 -> R.drawable.ic_fwd_5; fwdSec <= 10 -> R.drawable.ic_fwd_10; fwdSec <= 15 -> R.drawable.ic_fwd_15; else -> R.drawable.ic_fwd_30 }

    fun release() {
        NativePlayer.stop()
        try { nm.cancel(ID) } catch (_: Exception) { }
        session.release()
        inst = null
    }
}
