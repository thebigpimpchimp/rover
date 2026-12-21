package app.spotseek

import android.media.AudioFormat
import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import org.json.JSONArray
import org.json.JSONObject
import java.nio.ByteOrder
import java.util.concurrent.Executors

/**
 * How loud a song is, 20 times a second, from start to end: the rover's dots follow this.
 *
 * The page can't listen to its own audio inside Android's WebView, so the app reads the
 * song file itself (on a background thread, a second or two per song) and hands the page
 * the loudness over time. The page then lines it up with the playback position.
 */
object Envelope {
    const val PER_SEC = 20
    private val pool = Executors.newSingleThreadExecutor { r -> Thread(r, "spotseek-envelope").apply { priority = Thread.MIN_PRIORITY } }
    private val cache = object : LinkedHashMap<String, String>(16, 0.75f, true) {
        override fun removeEldestEntry(e: MutableMap.MutableEntry<String, String>?) = size > 12
    }
    private val busy = HashSet<String>()

    /** Starts working out a song's loudness; the page gets an "envelope" event when it's ready. */
    fun request(path: String) {
        synchronized(this) {
            cache[path]?.let { send(it); return }
            if (!busy.add(path)) return
        }
        pool.execute {
            val json = try { compute(path) } catch (e: Exception) { null }
            synchronized(this) {
                busy.remove(path)
                if (json != null) cache[path] = json
            }
            if (json != null) send(json)
        }
    }

    private fun send(json: String) = MainActivity.sendToPage("envelope", json)

    /** Integrated loudness from 100 ms pieces: 400 ms blocks, absolute and relative gates. */
    private fun lufs(sub: List<Double>): Double? {
        if (sub.size < 4) return null
        val blocks = (0..sub.size - 4).map { (sub[it] + sub[it + 1] + sub[it + 2] + sub[it + 3]) / 4 }
        val l = { ms: Double -> -0.691 + 10 * Math.log10(ms) }
        val abs = blocks.filter { it > 0 && l(it) > -70 }
        if (abs.isEmpty()) return null
        val rel = l(abs.average()) - 10
        val gated = abs.filter { l(it) > rel }
        return if (gated.isEmpty()) null else l(gated.average())
    }

    /** The two K-weighting filters (a high shelf around 1.5 kHz and a 38 Hz high-pass), for any sample rate. */
    private class KWeight(fs: Int) {
        private val f1: DoubleArray
        private val f2: DoubleArray
        private var x1 = 0.0; private var x2 = 0.0; private var y1 = 0.0; private var y2 = 0.0
        private var u1 = 0.0; private var u2 = 0.0; private var z1 = 0.0; private var z2 = 0.0
        init {
            var w0 = 2 * Math.PI * 1681.974450955533 / fs
            val a = Math.pow(10.0, 3.999843853973347 / 40); var al = Math.sin(w0) / (2 * 0.7071752369554196); var c = Math.cos(w0)
            val sa = 2 * Math.sqrt(a) * al
            var a0 = (a + 1) - (a - 1) * c + sa
            f1 = doubleArrayOf(a * ((a + 1) + (a - 1) * c + sa) / a0, -2 * a * ((a - 1) + (a + 1) * c) / a0,
                a * ((a + 1) + (a - 1) * c - sa) / a0, 2 * ((a - 1) - (a + 1) * c) / a0, ((a + 1) - (a - 1) * c - sa) / a0)
            w0 = 2 * Math.PI * 38.13547087602444 / fs; al = Math.sin(w0) / (2 * 0.5003270373238773); c = Math.cos(w0)
            a0 = 1 + al
            f2 = doubleArrayOf(1.0 / a0, -2.0 / a0, 1.0 / a0, -2 * c / a0, (1 - al) / a0)
        }
        fun run(x: Double): Double {
            val y = f1[0] * x + f1[1] * x1 + f1[2] * x2 - f1[3] * y1 - f1[4] * y2
            x2 = x1; x1 = x; y2 = y1; y1 = y
            val z = f2[0] * y + f2[1] * u1 + f2[2] * u2 - f2[3] * z1 - f2[4] * z2
            u2 = u1; u1 = y; z2 = z1; z1 = z
            return z
        }
    }

    private fun compute(path: String): String {
        val ex = MediaExtractor()
        var codec: MediaCodec? = null
        try {
            ex.setDataSource(path)
            val ti = (0 until ex.trackCount).first { ex.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith("audio/") == true }
            ex.selectTrack(ti)
            val fmt = ex.getTrackFormat(ti)
            val mime = fmt.getString(MediaFormat.KEY_MIME)!!
            val rate = fmt.getInteger(MediaFormat.KEY_SAMPLE_RATE)
            val ch = fmt.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
            val mi = if (fmt.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) fmt.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE) else 0
            fmt.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, maxOf(mi, 1 shl 20))
            val raw = mime == MediaFormat.MIMETYPE_AUDIO_RAW
            var enc = if (fmt.containsKey(MediaFormat.KEY_PCM_ENCODING)) fmt.getInteger(MediaFormat.KEY_PCM_ENCODING) else AudioFormat.ENCODING_PCM_16BIT
            val c = MediaCodec.createDecoderByType(mime).also { codec = it }
            c.configure(fmt, null, null, 0)
            c.start()
            if (!raw) enc = AudioFormat.ENCODING_PCM_16BIT

            val win = maxOf(1, rate / PER_SEC) * ch   // samples per value
            val out = ArrayList<Int>()
            var sum = 0.0
            var n = 0
            // loudness the way streaming services measure it (ITU-R BS.1770 / EBU R128, in LUFS):
            // K-weighting filters per channel, 400 ms blocks every 100 ms, gated at -70 LUFS and -10 LU
            val kw = Array(ch) { KWeight(rate) }
            val sub = ArrayList<Double>()          // mean square of each 100 ms, all channels summed
            val subLen = maxOf(1, rate / 10)
            var subSum = 0.0; var subN = 0; var chan = 0
            var peak = 0.0
            val info = MediaCodec.BufferInfo()
            var inDone = false
            var outDone = false
            val started = System.currentTimeMillis()
            while (!outDone) {
                if (System.currentTimeMillis() - started > 20000) break   // never hog the phone
                if (!inDone) {
                    val ii = c.dequeueInputBuffer(5000)
                    if (ii >= 0) {
                        val b = c.getInputBuffer(ii)!!
                        val sz = ex.readSampleData(b, 0)
                        if (sz < 0) { c.queueInputBuffer(ii, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM); inDone = true }
                        else { c.queueInputBuffer(ii, 0, sz, ex.sampleTime, 0); ex.advance() }
                    }
                }
                val oi = c.dequeueOutputBuffer(info, 5000)
                if (oi == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                    val of = c.outputFormat
                    if (!raw && of.containsKey(MediaFormat.KEY_PCM_ENCODING)) enc = of.getInteger(MediaFormat.KEY_PCM_ENCODING)
                } else if (oi >= 0) {
                    val ob = c.getOutputBuffer(oi)!!.order(ByteOrder.LITTLE_ENDIAN)
                    ob.position(info.offset); ob.limit(info.offset + info.size)
                    val bps = when (enc) { AudioFormat.ENCODING_PCM_16BIT -> 2; AudioFormat.ENCODING_PCM_24BIT_PACKED -> 3; else -> 4 }
                    while (ob.remaining() >= bps) {
                        val v: Double = when (enc) {
                            AudioFormat.ENCODING_PCM_16BIT -> ob.short / 32768.0
                            AudioFormat.ENCODING_PCM_FLOAT -> ob.float.toDouble()
                            AudioFormat.ENCODING_PCM_24BIT_PACKED -> {
                                val b0 = ob.get().toInt() and 0xff; val b1 = ob.get().toInt() and 0xff; val b2 = ob.get().toInt()
                                ((b2 shl 16) or (b1 shl 8) or b0) / 8388608.0
                            }
                            else -> ob.int / 2147483648.0
                        }
                        if (!v.isNaN()) {
                            sum += v * v
                            val a = Math.abs(v); if (a > peak) peak = a
                            val k = kw[chan].run(v); subSum += k * k
                        }
                        if (++chan == ch) { chan = 0; if (++subN >= subLen) { sub.add(subSum / subN); subSum = 0.0; subN = 0 } }
                        if (++n >= win) { out.add((Math.sqrt(sum / n) * 1000).toInt().coerceIn(0, 1000)); sum = 0.0; n = 0 }
                    }
                    c.releaseOutputBuffer(oi, false)
                    if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) outDone = true
                }
            }
            val o = JSONObject().put("path", path).put("per", PER_SEC).put("v", JSONArray(out)).put("peak", peak)
            lufs(sub)?.let { o.put("lufs", Math.round(it * 10) / 10.0) }
            return o.toString()
        } finally {
            try { codec?.stop() } catch (_: Exception) { }
            try { codec?.release() } catch (_: Exception) { }
            try { ex.release() } catch (_: Exception) { }
        }
    }
}
