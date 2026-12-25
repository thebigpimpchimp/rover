package app.spotseek

import android.content.Intent
import android.os.Bundle
import android.support.v4.media.MediaBrowserCompat.MediaItem
import android.support.v4.media.MediaDescriptionCompat as MediaDescription
import android.support.v4.media.session.MediaSessionCompat
import androidx.media.MediaBrowserServiceCompat
import kotlin.concurrent.thread

/**
 * What Android Auto browses: your downloaded music only, as
 * Playlists, Albums, Artists and Songs. Rover is a fully offline player here: nothing to search
 * Spotify for and nothing to download, just what's already on your phone.
 */
class RoverMediaService : MediaBrowserServiceCompat() {

    companion object {
        private const val ROOT = "root"
        // Android Auto's layout hints: grids for covers, lists for songs
        private const val STYLE_BROWSABLE = "android.media.browse.CONTENT_STYLE_BROWSABLE_HINT"
        private const val STYLE_PLAYABLE = "android.media.browse.CONTENT_STYLE_PLAYABLE_HINT"
        private const val STYLE_SINGLE = "android.media.browse.CONTENT_STYLE_SINGLE_ITEM_HINT"
        private const val STYLE_LIST = 1
        private const val STYLE_GRID = 2
        private const val SEARCH_SUPPORTED = "android.media.browse.SEARCH_SUPPORTED"

        /** The songs behind a list id (used to play it). */
        fun songsFor(list: String): List<NativePlayer.Song> = when {
            list == "songs" -> RoverLibrary.songs()
            list.startsWith("pl:") -> RoverLibrary.playlistSongs(list.removePrefix("pl:"))
            list.startsWith("al:") -> RoverLibrary.albums().firstOrNull { albumKey(it) == list.removePrefix("al:") }?.songs ?: emptyList()
            list.startsWith("ar:") -> RoverLibrary.artists().firstOrNull { it.first == list.removePrefix("ar:") }?.second ?: emptyList()
            list.startsWith("q:") -> RoverLibrary.search(list.removePrefix("q:"))
            else -> emptyList()
        }

        fun titleFor(list: String): String = when {
            list == "songs" -> "Your library"
            list.startsWith("pl:") -> list.removePrefix("pl:")
            list.startsWith("al:") -> RoverLibrary.albums().firstOrNull { albumKey(it) == list.removePrefix("al:") }?.name ?: "Album"
            list.startsWith("ar:") -> list.removePrefix("ar:")
            list.startsWith("q:") -> "Search"
            else -> "Rover"
        }

        fun albumKey(a: RoverLibrary.Album) = (a.name + "\u0000" + a.artist).lowercase()
    }

    override fun onCreate() {
        super.onCreate()
        sessionToken = MediaSessionCompat.Token.fromToken(MediaControls.get(this).session.sessionToken)
        // Rover may have been started by the car: make sure its engine (which holds your library) is running
        try { startForegroundService(Intent(this, EngineService::class.java)) } catch (_: Exception) { EngineService.startEngineOnly(this) }
    }

    override fun onGetRoot(clientPackageName: String, clientUid: Int, rootHints: Bundle?): BrowserRoot {
        val extras = Bundle().apply {
            putBoolean(SEARCH_SUPPORTED, true)   // the search box in Android Auto
            putInt(STYLE_BROWSABLE, STYLE_GRID)
            putInt(STYLE_PLAYABLE, STYLE_LIST)
        }
        return BrowserRoot(ROOT, extras)
    }

    override fun onLoadChildren(parentId: String, result: MediaBrowserServiceCompat.Result<MutableList<MediaItem>>) {
        result.detach()
        thread {
            val items = try {
                RoverLibrary.ready()
                children(parentId)
            } catch (_: Exception) { mutableListOf() }
            result.sendResult(items)
        }
    }

    /** The search box in the car: your downloaded songs that match (offline, nothing from Spotify). */
    override fun onSearch(query: String, extras: Bundle?, result: MediaBrowserServiceCompat.Result<MutableList<MediaItem>>) {
        result.detach()
        thread {
            val found = try { RoverLibrary.ready(); RoverLibrary.search(query).take(100) } catch (_: Exception) { emptyList() }
            result.sendResult(found.mapIndexed { i, s -> song(s, "q:$query", i) }.toMutableList())
        }
    }

    private fun children(id: String): MutableList<MediaItem> = when {
        // four tabs across the top in the car
        id == ROOT -> mutableListOf(
            folder("pls", "Playlists", null, STYLE_GRID, STYLE_LIST),
            folder("albums", "Albums", null, STYLE_GRID, STYLE_LIST),
            folder("artists", "Artists", null, STYLE_LIST, STYLE_LIST),
            folder("songs", "Songs", null, STYLE_LIST, STYLE_LIST))
        id == "pls" -> RoverLibrary.playlists().map { p ->
            folder("pl:${p.name}", p.name, "${p.count} song${if (p.count == 1) "" else "s"}", STYLE_LIST, STYLE_LIST, RoverLibrary.playlistArtUri(p.name))
        }.toMutableList()
        id == "albums" -> RoverLibrary.albums().map { a ->
            folder("al:${albumKey(a)}", a.name, a.artist, STYLE_LIST, STYLE_LIST, RoverLibrary.artUri(a.songs.first().file))
        }.toMutableList()
        id == "artists" -> RoverLibrary.artists().map { (name, songs) ->
            folder("ar:$name", name, "${songs.size} song${if (songs.size == 1) "" else "s"}", STYLE_LIST, STYLE_LIST, RoverLibrary.artUri(songs.first().file))
        }.toMutableList()
        id == "songs" || id.startsWith("pl:") || id.startsWith("al:") || id.startsWith("ar:") -> {
            val list = songsFor(id)
            // a shuffle button first, then every song (tap one to play the list from there)
            val out = mutableListOf<MediaItem>()
            if (list.size > 1) out += MediaItem(MediaDescription.Builder().setMediaId("shuffle|$id").setTitle("Shuffle")
                .setSubtitle("${list.size} songs").setIconUri(android.net.Uri.parse("android.resource://$packageName/${R.drawable.ic_shuffle}")).build(),
                MediaItem.FLAG_PLAYABLE)
            list.take(500).forEachIndexed { i, s -> out += song(s, id, i) }
            out
        }
        else -> mutableListOf()
    }

    private fun folder(id: String, title: String, sub: String?, browsable: Int, playable: Int, icon: android.net.Uri? = null): MediaItem {
        val ex = Bundle().apply { putInt(STYLE_BROWSABLE, browsable); putInt(STYLE_PLAYABLE, playable) }
        val d = MediaDescription.Builder().setMediaId(id).setTitle(title).setExtras(ex)
        sub?.let { d.setSubtitle(it) }
        icon?.let { d.setIconUri(it) }
        return MediaItem(d.build(), MediaItem.FLAG_BROWSABLE)
    }

    private fun song(s: NativePlayer.Song, list: String, i: Int): MediaItem =
        MediaItem(MediaDescription.Builder().setMediaId("play|$list|$i").setTitle(s.title)
            .setSubtitle(s.artist.ifBlank { "Unknown artist" }).setIconUri(RoverLibrary.artUri(s.file)).build(), MediaItem.FLAG_PLAYABLE)
}
