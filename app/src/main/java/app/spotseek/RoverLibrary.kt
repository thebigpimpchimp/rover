package app.spotseek

import org.json.JSONArray
import org.json.JSONObject
import java.net.HttpURLConnection
import java.net.URL
import java.net.URLEncoder

/**
 * Your downloaded music, read from Rover's engine on the phone, grouped the way Android Auto
 * browses it: playlists, albums, artists and songs.
 */
object RoverLibrary {

    const val BASE = "http://127.0.0.1:8766"

    data class Playlist(val name: String, val count: Int, val cover: Boolean)
    data class Album(val name: String, val artist: String, val songs: List<NativePlayer.Song>)

    @Volatile private var songs: List<NativePlayer.Song> = emptyList()
    @Volatile private var playlists: List<Playlist> = emptyList()
    @Volatile private var at = 0L

    fun bytes(path: String): ByteArray? = try {
        val c = URL(BASE + path).openConnection() as HttpURLConnection
        c.connectTimeout = 4000; c.readTimeout = 10000
        if (c.responseCode != 200) null else c.inputStream.use { it.readBytes() }.also { c.disconnect() }
    } catch (_: Exception) { null }

    private fun get(path: String, timeoutMs: Int = 4000): String? = try {
        val c = URL(BASE + path).openConnection() as HttpURLConnection
        c.connectTimeout = timeoutMs; c.readTimeout = timeoutMs * 3
        c.inputStream.bufferedReader().use { it.readText() }.also { c.disconnect() }
    } catch (_: Exception) { null }

    private fun post(path: String, body: String): Boolean = try {
        val c = URL(BASE + path).openConnection() as HttpURLConnection
        c.requestMethod = "POST"; c.doOutput = true; c.connectTimeout = 4000; c.readTimeout = 8000
        c.setRequestProperty("Content-Type", "application/json")
        c.outputStream.use { it.write(body.toByteArray()) }
        (c.responseCode in 200..299).also { c.disconnect() }
    } catch (_: Exception) { false }

    /** Waits (up to a few seconds) for the engine when Rover was started from the car. */
    fun ready(waitMs: Long = 12000): Boolean {
        val end = System.currentTimeMillis() + waitMs
        while (true) {
            if (get("/api/ping", 1500) != null) return true
            if (System.currentTimeMillis() > end) return false
            Thread.sleep(400)
        }
    }

    @Synchronized fun refresh(force: Boolean = false) {
        if (!force && System.currentTimeMillis() - at < 30_000 && songs.isNotEmpty()) return
        val raw = get("/api/library") ?: return
        val o = try { JSONObject(raw) } catch (_: Exception) { return }
        songs = o.optJSONArray("songs").toSongs()
        val pls = o.optJSONArray("playlists") ?: JSONArray()
        playlists = (0 until pls.length()).map { pls.getJSONObject(it) }
            .map { Playlist(it.optString("name"), it.optInt("count"), it.optInt("cover") > 0) }
            .filter { it.name != FAVOURITES }   // Favourites is a way of sorting songs, not a playlist
            .sortedWith(compareBy({ it.name != "Liked Songs" }, { it.name.lowercase() }))
        at = System.currentTimeMillis()
    }

    private fun JSONArray?.toSongs(): List<NativePlayer.Song> {
        this ?: return emptyList()
        return (0 until length()).map { getJSONObject(it) }.map {
            val a = it.optJSONArray("artists")
            NativePlayer.Song(it.optString("file"), it.optString("title"), it.optString("artist"), it.optString("album"),
                if (a == null) emptyList() else (0 until a.length()).map { i -> a.optString(i) }.filter { n -> n.isNotBlank() })
        }
    }

    fun songs(): List<NativePlayer.Song> { refresh(); return songs }
    fun playlists(): List<Playlist> { refresh(); return playlists }

    fun playlistSongs(name: String): List<NativePlayer.Song> {
        val raw = get("/api/playlist?name=" + enc(name)) ?: return emptyList()
        val files = try { JSONObject(raw).optJSONArray("files") } catch (_: Exception) { null } ?: return emptyList()
        val byFile = songs().associateBy { it.file }
        return (0 until files.length()).mapNotNull { i ->
            val f = files.optString(i)
            byFile[f] ?: run {   // a song not in the main list: name it from the file
                val stem = f.substringAfterLast('/').substringBeforeLast('.')
                val k = stem.indexOf(" - ")
                if (f.isBlank()) null else NativePlayer.Song(f, if (k > 0) stem.substring(k + 3) else stem, if (k > 0) stem.substring(0, k) else "", "")
            }
        }
    }

    // the song's main artist: Spotify's first artist when known (so bands with commas in their name stay whole),
    // otherwise the artist text up to "feat."
    private fun mainArtist(s: NativePlayer.Song) = s.artists.firstOrNull()?.ifBlank { null }
        ?: s.artist.split(Regex("\\s*(?:\\bfeat\\.?|\\bft\\.?|\\bfeaturing\\b)\\s*", RegexOption.IGNORE_CASE))
            .firstOrNull()?.trim().orEmpty().ifBlank { "Unknown artist" }

    fun albums(): List<Album> = songs().filter { it.album.isNotBlank() }
        .groupBy { it.album.lowercase() + "\u0000" + mainArtist(it).lowercase() }
        .map { (_, list) -> Album(list.first().album, mainArtist(list.first()), list) }
        .sortedBy { it.name.lowercase() }

    fun artists(): List<Pair<String, List<NativePlayer.Song>>> = songs().groupBy { mainArtist(it) }
        .toList().sortedBy { it.first.lowercase() }

    fun search(q: String): List<NativePlayer.Song> {
        val k = q.trim().lowercase()
        if (k.isEmpty()) return emptyList()
        return songs().filter { it.title.lowercase().contains(k) || it.artist.lowercase().contains(k) || it.album.lowercase().contains(k) }
    }

    // ---- Favourites (the star): a playlist called "Favourites" in your library, shared with the app ----
    @Volatile private var favs: Set<String> = emptySet()
    @Volatile private var favAt = 0L
    const val FAVOURITES = "Favourites"

    fun isFavourite(file: String): Boolean {
        if (System.currentTimeMillis() - favAt > 15_000) {
            val raw = get("/api/playlist?name=" + enc(FAVOURITES))
            val arr = try { raw?.let { JSONObject(it).optJSONArray("files") } } catch (_: Exception) { null }
            favs = if (arr == null) emptySet() else (0 until arr.length()).map { arr.optString(it) }.toSet()
            favAt = System.currentTimeMillis()
        }
        return file in favs
    }

    /** Star or unstar a song. */
    fun setFavourite(file: String, on: Boolean): Boolean {
        val body = JSONObject().put("name", FAVOURITES).put("files", JSONArray().put(file)).toString()
        val ok = post(if (on) "/api/playlist/add" else "/api/playlist/remove", body)
        if (ok) { favs = if (on) favs + file else favs - file; at = 0 }
        return ok
    }

    /** The heart button: add a song to Liked Songs. */
    fun like(file: String): Boolean =
        post("/api/playlist/add", JSONObject().put("name", "Liked Songs").put("files", JSONArray().put(file)).toString())

    // the file's time is part of the address, so a cover you change shows in the car too (not the old one from its memory)
    fun artUri(file: String): android.net.Uri {
        val v = try { java.io.File(file).lastModified() / 1000 } catch (_: Exception) { 0L }
        return android.net.Uri.parse("content://${ArtProvider.AUTHORITY}/song/" + enc(file) + (if (v > 0) "?v=$v" else ""))
    }
    fun playlistArtUri(name: String): android.net.Uri = android.net.Uri.parse("content://${ArtProvider.AUTHORITY}/playlist/" + enc(name))

    fun enc(s: String): String = URLEncoder.encode(s, "UTF-8")
}
