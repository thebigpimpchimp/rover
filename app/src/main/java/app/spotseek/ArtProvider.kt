package app.spotseek

import android.content.ContentProvider
import android.content.ContentValues
import android.database.Cursor
import android.net.Uri
import android.os.ParcelFileDescriptor
import java.net.URLDecoder
import kotlin.concurrent.thread

/**
 * Covers for Android Auto. It needs pictures as content://
 * addresses, so this passes covers through from Rover's engine (song covers, playlist covers).
 */
class ArtProvider : ContentProvider() {

    companion object { const val AUTHORITY = "app.spotseek.art" }

    override fun onCreate() = true

    override fun getType(uri: Uri) = "image/jpeg"

    override fun openFile(uri: Uri, mode: String): ParcelFileDescriptor? {
        val seg = uri.pathSegments
        if (seg.size < 2) return null
        val key = URLDecoder.decode(seg[1], "UTF-8")
        val data = when (seg[0]) {
            "song" -> RoverLibrary.bytes("/art?f=" + RoverLibrary.enc(key))
            "playlist" -> RoverLibrary.bytes("/playlist-cover?name=" + RoverLibrary.enc(key))
                ?: RoverLibrary.playlistSongs(key).firstOrNull()?.let { RoverLibrary.bytes("/art?f=" + RoverLibrary.enc(it.file)) }
            else -> null
        } ?: return null
        val (read, write) = ParcelFileDescriptor.createPipe()
        thread {
            try { ParcelFileDescriptor.AutoCloseOutputStream(write).use { it.write(data) } } catch (_: Exception) { }
        }
        return read
    }

    override fun query(uri: Uri, p: Array<out String>?, s: String?, a: Array<out String>?, o: String?): Cursor? = null
    override fun insert(uri: Uri, values: ContentValues?): Uri? = null
    override fun delete(uri: Uri, s: String?, a: Array<out String>?) = 0
    override fun update(uri: Uri, v: ContentValues?, s: String?, a: Array<out String>?) = 0
}
