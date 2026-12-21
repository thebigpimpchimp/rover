package app.spotseek

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.drawable.Icon
import android.media.MediaMetadata
import android.media.session.MediaSession
import android.media.session.PlaybackState
import org.json.JSONObject
import java.net.URL
import kotlin.concurrent.thread

/**
 * Lock-screen and notification controls, like any music player: a media session (what
 * Android's lock screen, quick settings and headphone buttons talk to) plus a media
 * notification. The page tells us what's playing; button presses go back to the page.
 */
class MediaControls(private val svc: Service) {

    companion object { private const val CHANNEL = "media"; private const val ID = 2 }

    private val nm = svc.getSystemService(NotificationManager::class.java)
    private val session = MediaSession(svc, "spotseek")

    @Volatile private var title = ""
    @Volatile private var artist = ""
    @Volatile private var album = ""
    @Volatile private var playing = false
    @Volatile private var posMs = 0L
    @Volatile private var durMs = 0L
    @Volatile private var artUrl: String? = null
    @Volatile private var art: Bitmap? = null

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
        })
        session.setSessionActivity(openApp())
        session.isActive = true
    }

    private fun command(c: String) = MainActivity.sendCommand(c)

    private fun openApp(): PendingIntent = PendingIntent.getActivity(
        svc, 10, Intent(svc, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    private fun button(cmd: String, code: Int): PendingIntent = PendingIntent.getService(
        svc, code, Intent(svc, EngineService::class.java).setAction("media:$cmd"),
        PendingIntent.FLAG_IMMUTABLE or PendingIntent.FLAG_UPDATE_CURRENT)

    /** Called by the page (JSON: title, artist, album, art, playing, pos, dur). */
    fun update(json: String) {
        val o = try { JSONObject(json) } catch (_: Exception) { return }
        title = o.optString("title"); artist = o.optString("artist"); album = o.optString("album")
        playing = o.optBoolean("playing"); posMs = (o.optDouble("pos", 0.0) * 1000).toLong()
        durMs = (o.optDouble("dur", 0.0) * 1000).toLong()
        val url = o.optString("art").ifBlank { null }
        if (url != artUrl) {
            artUrl = url; art = null
            if (url != null) thread {
                try {
                    val bmp = URL(url).openStream().use { BitmapFactory.decodeStream(it) }
                    if (artUrl == url && bmp != null) { art = Bitmap.createScaledBitmap(bmp, 512, 512, true); publish() }
                } catch (_: Exception) { }
            }
        }
        publish()
    }

    @Synchronized private fun publish() {
        val meta = MediaMetadata.Builder()
            .putString(MediaMetadata.METADATA_KEY_TITLE, title)
            .putString(MediaMetadata.METADATA_KEY_ARTIST, artist)
            .putString(MediaMetadata.METADATA_KEY_ALBUM, album)
            .putLong(MediaMetadata.METADATA_KEY_DURATION, durMs)
        art?.let { meta.putBitmap(MediaMetadata.METADATA_KEY_ALBUM_ART, it) }
        session.setMetadata(meta.build())
        session.setPlaybackState(PlaybackState.Builder()
            .setActions(PlaybackState.ACTION_PLAY or PlaybackState.ACTION_PAUSE or PlaybackState.ACTION_PLAY_PAUSE or
                    PlaybackState.ACTION_SKIP_TO_NEXT or PlaybackState.ACTION_SKIP_TO_PREVIOUS or
                    PlaybackState.ACTION_SEEK_TO or PlaybackState.ACTION_STOP)
            .setState(if (playing) PlaybackState.STATE_PLAYING else PlaybackState.STATE_PAUSED,
                posMs, if (playing) 1f else 0f)
            .build())

        val prev = Notification.Action.Builder(Icon.createWithResource(svc, android.R.drawable.ic_media_previous), "Previous", button("prev", 11)).build()
        val toggle = if (playing)
            Notification.Action.Builder(Icon.createWithResource(svc, android.R.drawable.ic_media_pause), "Pause", button("pause", 12)).build()
        else
            Notification.Action.Builder(Icon.createWithResource(svc, android.R.drawable.ic_media_play), "Play", button("play", 13)).build()
        val next = Notification.Action.Builder(Icon.createWithResource(svc, android.R.drawable.ic_media_next), "Next", button("next", 14)).build()

        val n = Notification.Builder(svc, CHANNEL)
            .setSmallIcon(R.drawable.ic_launcher_foreground)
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
        try { nm.notify(ID, n.build()) } catch (_: Exception) { }
    }

    fun release() {
        try { nm.cancel(ID) } catch (_: Exception) { }
        session.release()
    }
}
