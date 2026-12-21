package app.spotseek

import android.content.Context
import android.media.AudioAttributes
import android.media.AudioDeviceCallback
import android.media.AudioDeviceInfo
import android.media.AudioFormat
import android.media.AudioManager
import android.media.AudioMixerAttributes
import android.media.AudioTrack
import android.media.MediaCodec
import android.media.MediaExtractor
import android.media.MediaFormat
import android.os.Build
import android.os.Handler
import android.os.Looper
import org.json.JSONArray
import org.json.JSONObject
import java.nio.ByteBuffer
import java.nio.ByteOrder
import kotlin.math.roundToInt

/**
 * Bit-perfect playback to a USB DAC (Android 14+).
 *
 * Android normally mixes every app's sound and resamples it to one rate. In
 * BIT_PERFECT mode the system sends the samples untouched to the USB DAC, at the
 * file's own sample rate. We decode the file ourselves (to 32-bit float, which holds
 * 16- and 24-bit samples exactly), turn the samples back into the exact integers the
 * file contains, and write them to an AudioTrack opened in that exact format.
 */
class BitPerfectPlayer(context: Context) {

    private val am = context.getSystemService(AudioManager::class.java)
    private val attrs = AudioAttributes.Builder()
        .setUsage(AudioAttributes.USAGE_MEDIA)
        .setContentType(AudioAttributes.CONTENT_TYPE_MUSIC)
        .build()

    @Volatile private var worker: Worker? = null

    // When the USB DAC is unplugged: stop sending to it at once and tell the page, which pauses
    // (like any music app when headphones come out) and stops showing BIT-PERFECT.
    init {
        try {
            am.registerAudioDeviceCallback(object : AudioDeviceCallback() {
                override fun onAudioDevicesRemoved(removed: Array<out AudioDeviceInfo>) {
                    if (removed.none { it.type == AudioDeviceInfo.TYPE_USB_HEADSET || it.type == AudioDeviceInfo.TYPE_USB_DEVICE }) return
                    if (usbDevice() != null) return   // another USB DAC is still there
                    worker?.unplug()
                    send("unplugged", JSONObject().put("pos", worker?.position() ?: -1.0))
                }
            }, Handler(Looper.getMainLooper()))
        } catch (_: Exception) { }
    }

    companion object {
        /** The last time bit-perfect didn't work, in full (shown in Settings so it can be screenshotted). */
        @Volatile var lastError: String = ""
        @Volatile var lastDetail: String = ""   // formats used for the song now playing, for reports

        /** Something the page noticed (e.g. a song that stopped early), written up like the player's own errors. */
        fun report(what: String) {
            lastError = java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US).format(java.util.Date()) + " · " + what +
                "\nPhone: " + Build.MANUFACTURER + " " + Build.MODEL + " · Android " + Build.VERSION.RELEASE +
                " (API " + Build.VERSION.SDK_INT + ")" + (if (lastDetail.isNotEmpty()) "\n" + lastDetail else "")
        }
    }

    // ---------------- what the DAC can do ----------------

    fun usbDevice(): AudioDeviceInfo? =
        am.getDevices(AudioManager.GET_DEVICES_OUTPUTS).firstOrNull {
            it.type == AudioDeviceInfo.TYPE_USB_HEADSET || it.type == AudioDeviceInfo.TYPE_USB_DEVICE
        }

    private fun bitPerfectModes(dev: AudioDeviceInfo): List<AudioMixerAttributes> {
        if (Build.VERSION.SDK_INT < 34) return emptyList()
        return try {
            am.getSupportedMixerAttributes(dev).filter {
                it.mixerBehavior == AudioMixerAttributes.MIXER_BEHAVIOR_BIT_PERFECT
            }
        } catch (_: Exception) { emptyList() }
    }

    /** For Settings: Android version OK? DAC connected? Which sample rates work bit-perfect? */
    fun info(): String {
        val o = JSONObject()
        o.put("api", Build.VERSION.SDK_INT >= 34)
        val dev = usbDevice()
        o.put("usb", dev != null)
        if (dev != null) {
            o.put("name", dev.productName?.toString()?.ifBlank { null } ?: "USB DAC")
            val modes = bitPerfectModes(dev)
            o.put("rates", JSONArray(modes.map { it.format.sampleRate }.distinct().sorted()))
            o.put("encodings", JSONArray(modes.map { encName(it.format.encoding) }.distinct()))
        }
        return o.toString()
    }

    // ---------------- controls (called from the page) ----------------

    // Controls come from the page; they run one after another on this thread so the page never waits
    // for the DAC (waiting made the app slow to respond to touches).
    private val ctl = java.util.concurrent.Executors.newSingleThreadExecutor { r -> Thread(r, "spotseek-bitperfect-ctl") }

    fun play(path: String, startSec: Double, bits: Int) = ctl.execute {
        stopNow()
        val w = Worker(path, startSec, bits)
        worker = w
        w.start()
    }

    fun pause() = ctl.execute { worker?.setPaused(true) }
    fun resume() = ctl.execute { worker?.setPaused(false) }
    fun seek(sec: Double) = ctl.execute { worker?.requestSeek(sec) }

    /** Gapless: the song to carry straight on into when this one ends (null = none). */
    /** How loud the music is right now (0..1, RMS of what the DAC is playing), or -1 when not playing.
     *  The rover's dots in the app move with this. */
    fun level(): Float = worker?.levelNow() ?: -1f

    fun queueNext(path: String?, bits: Int) = ctl.execute { worker?.nextUp = path?.let { Pair(it, bits) } }

    fun stop() = ctl.execute { stopNow() }

    private fun stopNow() {
        val w = worker ?: return
        worker = null
        w.finish()
    }

    private fun send(type: String, data: JSONObject = JSONObject()) =
        MainActivity.sendToPage(type, data.toString())

    // ---------------- the playback thread ----------------

    private inner class Worker(
        private val path: String,
        private val startSec: Double,
        private val bitsHint: Int,
    ) : Thread("spotseek-bitperfect") {

        @Volatile private var stopped = false
        @Volatile private var unplugged = false
        @Volatile private var posNow = -1.0

        fun position() = posNow
        fun unplug() {
            unplugged = true
            try { track?.pause(); track?.flush() } catch (_: Exception) { }   // frees a blocked write()
        }
        @Volatile private var paused = false
        @Volatile private var seekReq = -1.0
        @Volatile private var track: AudioTrack? = null
        @Volatile var nextUp: Pair<String, Int>? = null

        // loudness of each ~20 ms block written to the DAC, by the frame it starts at
        private val LV = 512
        private val lvAt = LongArray(LV) { -1 }
        private val lvVal = FloatArray(LV)
        @Volatile private var lvN = 0
        @Volatile private var lvBlock = 1024

        fun levelNow(): Float {
            val t = track ?: return -1f
            if (paused) return 0f
            val head = try { t.playbackHeadPosition.toLong() } catch (_: Exception) { return -1f }
            val n = lvN
            for (k in 1..minOf(n, LV)) {   // newest first: find the block the DAC is playing now
                val i = (n - k) % LV
                val at = lvAt[i]
                if (at in 0..head) return if (head - at < lvBlock * 2) lvVal[i] else 0f
            }
            return 0f
        }

        private fun addLevels(pcm: ByteArray, fl: FloatArray?, enc: Int, channels: Int, startFrame: Long) {
            val bps = when (enc) { AudioFormat.ENCODING_PCM_16BIT -> 2; AudioFormat.ENCODING_PCM_24BIT_PACKED -> 3; else -> 4 }
            val samples = fl?.size ?: (pcm.size / bps)
            val block = lvBlock * channels
            var s0 = 0
            while (s0 < samples) {
                val s1 = minOf(samples, s0 + block)
                var sum = 0.0
                for (i in s0 until s1) {
                    val v: Double = if (fl != null) fl[i].toDouble() else {
                        val o = i * bps
                        when (enc) {
                            AudioFormat.ENCODING_PCM_16BIT -> ((pcm[o].toInt() and 0xff) or (pcm[o + 1].toInt() shl 8)).toShort() / 32768.0
                            AudioFormat.ENCODING_PCM_24BIT_PACKED -> ((pcm[o].toInt() and 0xff) or ((pcm[o + 1].toInt() and 0xff) shl 8) or (pcm[o + 2].toInt() shl 16)) / 8388608.0
                            else -> ((pcm[o].toInt() and 0xff) or ((pcm[o + 1].toInt() and 0xff) shl 8) or ((pcm[o + 2].toInt() and 0xff) shl 16) or (pcm[o + 3].toInt() shl 24)) / 2147483648.0
                        }
                    }
                    if (!v.isNaN()) sum += v * v
                }
                val i = lvN % LV
                lvAt[i] = startFrame + s0 / channels
                lvVal[i] = Math.sqrt(sum / maxOf(1, s1 - s0)).toFloat()
                lvN = lvN + 1
                s0 = s1
            }
        }
        private fun clearLevels() { java.util.Arrays.fill(lvAt, -1L) }

        fun setPaused(p: Boolean) {
            paused = p
            val t = track ?: return
            try { if (p) t.pause() else t.play() } catch (_: Exception) { }
        }

        fun requestSeek(sec: Double) {
            seekReq = sec
            val t = track ?: return
            try { t.pause(); t.flush() } catch (_: Exception) { }   // frees a blocked write()
        }

        fun finish() {
            stopped = true
            try { track?.pause(); track?.flush() } catch (_: Exception) { }
            try { join(1500) } catch (_: Exception) { }
        }

        private fun fallback(reason: String) {
            record(reason, null)
            // make sure no bit-perfect setting is left behind from an earlier song
            if (Build.VERSION.SDK_INT >= 34) usbDevice()?.let { try { am.clearPreferredMixerAttributes(attrs, it) } catch (_: Exception) { } }
            if (!stopped) send("fallback", JSONObject().put("reason", reason))
        }

        private var step = "starting"
        private var detail = ""   // file and DAC formats, for the error report

        private fun record(what: String, e: Throwable?) {
            val sb = StringBuilder()
            sb.append(java.text.SimpleDateFormat("HH:mm:ss", java.util.Locale.US).format(java.util.Date()))
                .append(" · ").append(what).append('\n')
                .append("Phone: ").append(Build.MANUFACTURER).append(' ').append(Build.MODEL)
                .append(" · Android ").append(Build.VERSION.RELEASE).append(" (API ").append(Build.VERSION.SDK_INT).append(")\n")
            if (detail.isNotEmpty()) sb.append(detail).append('\n')
            if (e != null) {
                sb.append(e.javaClass.name).append(": ").append(e.message ?: "").append('\n')
                e.stackTrace.take(8).forEach { sb.append("  at ").append(it.toString()).append('\n') }
                e.cause?.let { sb.append("caused by ").append(it.javaClass.name).append(": ").append(it.message ?: "").append('\n') }
            }
            lastError = sb.toString().trim()
        }

        /**
         * Ask Android for bit-perfect output in this format, then wait until it has actually reopened the
         * USB output that way. Connecting to it before then can leave the song stuck at its first frame.
         */
        private fun setMixerAndWait(dev: AudioDeviceInfo, c: AudioMixerAttributes): Boolean {
            if (Build.VERSION.SDK_INT < 34) return false
            val already = try { am.getPreferredMixerAttributes(attrs, dev) == c } catch (_: Exception) { false }
            if (already) return true
            val done = java.util.concurrent.CountDownLatch(1)
            val l = AudioManager.OnPreferredMixerAttributesChangedListener { a, d, m ->
                if (d.id == dev.id && m == c) done.countDown()
            }
            try { am.addOnPreferredMixerAttributesChangedListener({ it.run() }, l) } catch (_: Exception) { }
            val ok = try { am.setPreferredMixerAttributes(attrs, dev, c) } catch (_: Exception) { false }
            if (ok) {
                val heard = try { done.await(1500, java.util.concurrent.TimeUnit.MILLISECONDS) } catch (_: Exception) { false }
                Thread.sleep(if (heard) 150 else 400)   // a moment for the output stream itself to settle
            }
            try { am.removeOnPreferredMixerAttributesChangedListener(l) } catch (_: Exception) { }
            return ok
        }

        private fun releaseDac(dev: AudioDeviceInfo?, set: Boolean) {
            try { track?.pause(); track?.flush(); track?.release() } catch (_: Exception) { }
            track = null
            if (set && dev != null && Build.VERSION.SDK_INT >= 34 && (worker == null || worker === this)) {
                try { am.clearPreferredMixerAttributes(attrs, dev) } catch (_: Exception) { }
            }
        }

        override fun run() {
            var extractor: MediaExtractor? = null
            var codec: MediaCodec? = null
            var dev: AudioDeviceInfo? = null
            var mixerSet = false
            try {
                if (Build.VERSION.SDK_INT < 34) return fallback("Bit-perfect needs Android 14 or newer, playing normally")
                dev = usbDevice() ?: return fallback("No USB DAC connected, playing normally")

                var ex = MediaExtractor().also { extractor = it }
                ex.setDataSource(path)
                val ti = (0 until ex.trackCount).firstOrNull {
                    ex.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith("audio/") == true
                } ?: return fallback("Couldn't read that file, playing normally")
                ex.selectTrack(ti)
                val fmt = ex.getTrackFormat(ti)
                val mime = fmt.getString(MediaFormat.KEY_MIME)!!
                val rate = fmt.getInteger(MediaFormat.KEY_SAMPLE_RATE)
                val channels = fmt.getInteger(MediaFormat.KEY_CHANNEL_COUNT)
                var durSec = if (fmt.containsKey(MediaFormat.KEY_DURATION)) fmt.getLong(MediaFormat.KEY_DURATION) / 1e6 else 0.0
                var fileBits = when {
                    bitsHint > 0 -> bitsHint
                    fmt.containsKey("bits-per-sample") -> fmt.getInteger("bits-per-sample")
                    else -> 16
                }

                // pick a bit-perfect mode with the file's exact sample rate and channels
                val modes = bitPerfectModes(dev)
                detail = "File: $mime · ${rate} Hz · ${channels} ch · ${fileBits}-bit\nDAC: ${dev.productName} · bit-perfect modes: " +
                    modes.joinToString { "${it.format.sampleRate}/${encName(it.format.encoding)}/${it.format.channelCount}ch(mask ${it.format.channelMask})" }
                if (modes.isEmpty()) return fallback("Your phone doesn't offer bit-perfect output for this DAC, playing normally")
                val sameRate = modes.filter { it.format.sampleRate == rate && it.format.channelCount == channels }
                if (sameRate.isEmpty()) {
                    val khz = if (rate % 1000 == 0) "${rate / 1000}" else "%.1f".format(rate / 1000.0)
                    return fallback("Your DAC can't take $khz kHz bit-perfect, playing normally")
                }
                val prefer = if (fileBits > 16)
                    listOf(AudioFormat.ENCODING_PCM_24BIT_PACKED, AudioFormat.ENCODING_PCM_32BIT, AudioFormat.ENCODING_PCM_FLOAT)
                else
                    listOf(AudioFormat.ENCODING_PCM_16BIT, AudioFormat.ENCODING_PCM_24BIT_PACKED,
                        AudioFormat.ENCODING_PCM_32BIT, AudioFormat.ENCODING_PCM_FLOAT)
                val candidates = prefer.flatMap { enc -> sameRate.filter { it.format.encoding == enc } }
                if (candidates.isEmpty()) return fallback("Your DAC's bit-perfect formats don't fit this file, playing normally")

                // ask Android to switch the DAC to bit-perfect; if it refuses one format, clear any
                // leftover setting (e.g. from the previous song) and try the others
                var chosen: AudioMixerAttributes? = null
                for (attempt in 0..1) {
                    for (c in candidates) {
                        val ok = setMixerAndWait(dev, c)
                        if (ok) { chosen = c; break }
                    }
                    if (chosen != null || stopped) break
                    try { am.clearPreferredMixerAttributes(attrs, dev) } catch (_: Exception) { }
                    Thread.sleep(400)
                }
                if (chosen == null) return fallback("Android didn't allow bit-perfect for this DAC, playing normally")
                mixerSet = true

                step = "opening the DAC output"
                val firstChoice = chosen!!
                var outFmt = firstChoice.format
                var outEnc = outFmt.encoding
                var frame = bytesPer(outEnc) * channels
                // buffer: ~200 ms, and always a whole number of frames (Android rejects anything else)
                var buf = AudioTrack.getMinBufferSize(rate, outFmt.channelMask, outEnc)
                buf = maxOf(buf, rate * frame / 5) * 4
                buf -= buf % frame
                fun build(f: AudioFormat) = AudioTrack.Builder()
                    .setAudioAttributes(attrs)
                    .setAudioFormat(f)
                    .setBufferSizeInBytes(buf)
                    .setTransferMode(AudioTrack.MODE_STREAM)
                    .build()
                var t = try { build(outFmt) } catch (e: IllegalArgumentException) {
                    // some phones report the DAC format with a channel layout AudioTrack won't take:
                    // describe the same format again with a plain stereo/mono layout
                    outFmt = AudioFormat.Builder().setSampleRate(rate).setEncoding(outEnc)
                        .setChannelMask(if (channels == 1) AudioFormat.CHANNEL_OUT_MONO else AudioFormat.CHANNEL_OUT_STEREO).build()
                    build(outFmt)
                }
                t.setPreferredDevice(dev)
                track = t

                step = "starting the decoder"
                // hi-res FLAC frames can be bigger than the decoder's default input buffer, which makes
                // reading the file throw IllegalArgumentException: ask for room for 1 MB per frame
                val maxIn = if (fmt.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) fmt.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE) else 0
                fmt.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, maxOf(maxIn, 1 shl 20))
                detail += "\nUsing: ${outFmt.sampleRate} Hz · ${encName(outEnc)} · mask ${outFmt.channelMask} · buffer $buf"
                var c = MediaCodec.createDecoderByType(mime).also { codec = it }
                // Some phones decode FLAC inside the file reader and hand over plain PCM ("audio/raw").
                // Then the "decoder" only passes the samples through, in the reader's own format —
                // asking it for float doesn't convert anything, so read that format as it is.
                var raw = mime == MediaFormat.MIMETYPE_AUDIO_RAW
                var inPcm = if (fmt.containsKey(MediaFormat.KEY_PCM_ENCODING)) fmt.getInteger(MediaFormat.KEY_PCM_ENCODING) else AudioFormat.ENCODING_PCM_16BIT
                var askedFloat = false
                if (raw) {
                    c.configure(fmt, null, null, 0)
                } else try {
                    val f2 = MediaFormat(fmt); f2.setInteger(MediaFormat.KEY_PCM_ENCODING, AudioFormat.ENCODING_PCM_FLOAT)
                    c.configure(f2, null, null, 0); askedFloat = true
                } catch (e: Exception) {
                    c.reset(); c.configure(fmt, null, null, 0)   // decoder can't give float: take its normal output
                }
                c.start()
                step = "playing"
                var decEnc = if (raw) inPcm else if (askedFloat) AudioFormat.ENCODING_PCM_FLOAT else AudioFormat.ENCODING_PCM_16BIT
                detail += "\nDecoder: ${c.name} · input ${encName(inPcm)} · output ${encName(decEnc)}"

                lastDetail = detail
                send("format", JSONObject()
                    .put("rate", rate)
                    .put("bits", if (outEnc == AudioFormat.ENCODING_PCM_16BIT) 16 else fileBits.coerceAtMost(24))
                    .put("enc", encName(outEnc))
                    .put("dac", dev.productName?.toString() ?: "USB DAC")
                    // exact = every sample reaches the DAC unchanged (same rate, no bits dropped)
                    .put("exact", fileBits <= 24 && (outEnc != AudioFormat.ENCODING_PCM_16BIT || fileBits <= 16)))

                if (startSec > 0) ex.seekTo((startSec * 1e6).toLong(), MediaExtractor.SEEK_TO_PREVIOUS_SYNC)
                var baseSec = startSec
                var headBase = 0L
                var framesWritten = 0L      // frames handed to the DAC output so far
                var pendingAt = -1L         // gapless: frame where the next song starts (not heard yet)
                var pendingDur = 0.0
                var pendingPath = ""
                var pendingFormat: JSONObject? = null
                if (!paused) t.play()
                lvBlock = maxOf(256, rate / 50)   // ~20 ms

                val info = MediaCodec.BufferInfo()
                var inputDone = false
                var outputDone = false
                var lastReport = 0L

                // watchdog: if the DAC takes our audio but doesn't play it, say so instead of racing
                // through the file in silence (which looked like songs skipping by themselves)
                var lastHead = -1L
                var headMoved = System.currentTimeMillis()
                var restarts = 0
                fun report() {
                    val hNow = t.playbackHeadPosition.toLong()
                    val tNow = System.currentTimeMillis()
                    if (hNow != lastHead || paused || seekReq >= 0 || unplugged) { lastHead = hNow; headMoved = tNow }
                    else if (hNow == 0L && restarts < candidates.size && tNow - headMoved > 1200 && framesWritten > rate / 5) {
                        // the DAC output never started. First reconnect in the same format (Android may still
                        // have been reopening the USB output); after that, try the DAC's other bit-perfect
                        // formats, since some phones list formats the DAC path can't actually play
                        restarts++
                        val pref = try { am.getPreferredMixerAttributes(attrs, dev)?.format?.let { "${it.sampleRate}/${encName(it.encoding)}" } } catch (_: Exception) { null }
                        detail += "\nOutput didn't start with ${encName(outEnc)} (state ${t.playState}, routed to ${t.routedDevice?.productName ?: "nothing"}, Android's setting ${pref ?: "none"})"
                        try { t.pause(); t.flush(); t.release() } catch (_: Exception) { }
                        try { am.clearPreferredMixerAttributes(attrs, dev) } catch (_: Exception) { }
                        Thread.sleep(300)
                        val next = if (restarts == 1) firstChoice else candidates.filter { it != firstChoice }.getOrNull(restarts - 2) ?: firstChoice
                        if (!setMixerAndWait(dev, next)) throw IllegalStateException("Android stopped allowing bit-perfect for this DAC")
                        chosen = next
                        outFmt = next.format; outEnc = outFmt.encoding; frame = bytesPer(outEnc) * channels
                        buf = maxOf(AudioTrack.getMinBufferSize(rate, outFmt.channelMask, outEnc), rate * frame / 5) * 4
                        buf -= buf % frame
                        t = try { build(outFmt) } catch (e: IllegalArgumentException) {
                            outFmt = AudioFormat.Builder().setSampleRate(rate).setEncoding(outEnc)
                                .setChannelMask(if (channels == 1) AudioFormat.CHANNEL_OUT_MONO else AudioFormat.CHANNEL_OUT_STEREO).build()
                            build(outFmt)
                        }
                        t.setPreferredDevice(dev); track = t
                        detail += " → trying ${encName(outEnc)}"
                        if (!paused) t.play()
                        seekReq = baseSec   // the seek below lines everything up with the new output
                        lastHead = -1L; headMoved = System.currentTimeMillis()
                        return
                    }
                    else if (tNow - headMoved > 3000 && framesWritten > hNow + rate / 5)
                        throw IllegalStateException("the DAC isn't playing what Rover sends it (stuck at frame $hNow, state ${t.playState}, routed to ${t.routedDevice?.productName ?: "nothing"}, after ${restarts + 1} tries in ${candidates.size} format(s))")
                    if (pendingAt >= 0 && t.playbackHeadPosition.toLong() >= pendingAt) {
                        // the next song is now actually playing: tell the page
                        headBase = pendingAt; baseSec = 0.0; durSec = pendingDur; pendingAt = -1
                        send("advance", (pendingFormat ?: JSONObject()).put("path", pendingPath))
                        lastReport = 0
                    }
                    val now = System.currentTimeMillis()
                    if (now - lastReport < 400) return
                    lastReport = now
                    val pos = baseSec + (t.playbackHeadPosition.toLong() - headBase).coerceAtLeast(0) / rate.toDouble()
                    posNow = pos
                    send("time", JSONObject().put("pos", pos).put("dur", durSec))
                }

                while (!stopped && !outputDone && !unplugged) {
                    if (seekReq >= 0) {
                        val s = seekReq
                        seekReq = -1.0
                        ex.seekTo((s * 1e6).toLong(), MediaExtractor.SEEK_TO_PREVIOUS_SYNC)
                        c.flush()
                        try { t.pause(); t.flush() } catch (_: Exception) { }
                        headBase = t.playbackHeadPosition.toLong()
                        framesWritten = headBase   // keeps the loudness blocks lined up with the DAC
                        clearLevels()
                        baseSec = s
                        inputDone = false
                        if (!paused) t.play()
                    }
                    if (paused) { Thread.sleep(50); continue }

                    if (!inputDone) {
                        val ii = c.dequeueInputBuffer(5000)
                        if (ii >= 0) {
                            val buf = c.getInputBuffer(ii)!!
                            val n = ex.readSampleData(buf, 0)
                            if (n < 0) {
                                c.queueInputBuffer(ii, 0, 0, 0, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                                inputDone = true
                            } else {
                                c.queueInputBuffer(ii, 0, n, ex.sampleTime, 0)
                                ex.advance()
                            }
                        }
                    }

                    val oi = c.dequeueOutputBuffer(info, 5000)
                    if (oi == MediaCodec.INFO_OUTPUT_FORMAT_CHANGED) {
                        val of = c.outputFormat
                        decEnc = if (raw) inPcm else if (of.containsKey(MediaFormat.KEY_PCM_ENCODING))
                            of.getInteger(MediaFormat.KEY_PCM_ENCODING) else AudioFormat.ENCODING_PCM_16BIT
                        detail += " → ${encName(decEnc)}"
                    } else if (oi >= 0) {
                        val ob = c.getOutputBuffer(oi)!!
                        ob.position(info.offset)
                        ob.limit(info.offset + info.size)
                        val pcm = convert(ob.slice().order(ByteOrder.LITTLE_ENDIAN), decEnc, outEnc)
                        c.releaseOutputBuffer(oi, false)
                        var off = 0
                        val fl: FloatArray? = if (outEnc == AudioFormat.ENCODING_PCM_FLOAT) {
                            val fb = ByteBuffer.wrap(pcm).order(ByteOrder.LITTLE_ENDIAN).asFloatBuffer()
                            FloatArray(fb.remaining()).also { fb.get(it) }
                        } else null
                        val total = fl?.size ?: pcm.size
                        try { addLevels(pcm, fl, outEnc, channels, framesWritten) } catch (_: Exception) { }
                        var zeroSince = 0L
                        while (off < total && !stopped && seekReq < 0 && !unplugged) {
                            val w = if (fl != null) t.write(fl, off, total - off, AudioTrack.WRITE_NON_BLOCKING)
                                    else t.write(pcm, off, total - off, AudioTrack.WRITE_NON_BLOCKING)
                            if (w < 0) {
                                if (stopped || unplugged || seekReq >= 0) break
                                throw IllegalStateException("the DAC output stopped taking audio (AudioTrack error $w)")
                            } else if (w == 0) {
                                // nothing taken: wait and try again (dropping it would skip through the song)
                                val now = System.currentTimeMillis()
                                if (paused) zeroSince = 0L
                                else if (zeroSince == 0L) zeroSince = now
                                else if (now - zeroSince > 4000) throw IllegalStateException("the DAC output isn't taking any audio")
                                Thread.sleep(8)   // the output is full: give it a moment
                            } else { zeroSince = 0L; off += w; framesWritten += if (fl != null) (w / channels).toLong() else (w / frame).toLong() }
                            report()
                        }
                        if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) {
                            val nx = nextUp; nextUp = null
                            var carried = false
                            if (nx != null) try {
                                val ex2 = MediaExtractor(); ex2.setDataSource(nx.first)
                                val ti2 = (0 until ex2.trackCount).firstOrNull {
                                    ex2.getTrackFormat(it).getString(MediaFormat.KEY_MIME)?.startsWith("audio/") == true }
                                val f2 = ti2?.let { ex2.selectTrack(it); ex2.getTrackFormat(it) }
                                val b2 = when { f2 == null -> 0; nx.second > 0 -> nx.second; f2.containsKey("bits-per-sample") -> f2.getInteger("bits-per-sample"); else -> 16 }
                                val fits = f2 != null && f2.getInteger(MediaFormat.KEY_SAMPLE_RATE) == rate &&
                                    f2.getInteger(MediaFormat.KEY_CHANNEL_COUNT) == channels &&
                                    b2 <= (if (outEnc == AudioFormat.ENCODING_PCM_16BIT) 16 else 24)
                                if (!fits) ex2.release() else {
                                    val m2 = f2!!.getString(MediaFormat.KEY_MIME)!!
                                    val mi = if (f2.containsKey(MediaFormat.KEY_MAX_INPUT_SIZE)) f2.getInteger(MediaFormat.KEY_MAX_INPUT_SIZE) else 0
                                    f2.setInteger(MediaFormat.KEY_MAX_INPUT_SIZE, maxOf(mi, 1 shl 20))
                                    val c2 = MediaCodec.createDecoderByType(m2)
                                    val raw2 = m2 == MediaFormat.MIMETYPE_AUDIO_RAW
                                    val in2 = if (f2.containsKey(MediaFormat.KEY_PCM_ENCODING)) f2.getInteger(MediaFormat.KEY_PCM_ENCODING) else AudioFormat.ENCODING_PCM_16BIT
                                    var float2 = false
                                    if (raw2) c2.configure(f2, null, null, 0) else try {
                                        val ff = MediaFormat(f2); ff.setInteger(MediaFormat.KEY_PCM_ENCODING, AudioFormat.ENCODING_PCM_FLOAT)
                                        c2.configure(ff, null, null, 0); float2 = true
                                    } catch (_: Exception) { c2.reset(); c2.configure(f2, null, null, 0) }
                                    c2.start()
                                    try { c.stop(); c.release() } catch (_: Exception) { }
                                    try { ex.release() } catch (_: Exception) { }
                                    c = c2; codec = c2; ex = ex2; extractor = ex2
                                    raw = raw2; inPcm = in2; fileBits = b2
                                    decEnc = if (raw2) in2 else if (float2) AudioFormat.ENCODING_PCM_FLOAT else AudioFormat.ENCODING_PCM_16BIT
                                    pendingAt = framesWritten
                                    pendingDur = if (f2.containsKey(MediaFormat.KEY_DURATION)) f2.getLong(MediaFormat.KEY_DURATION) / 1e6 else 0.0
                                    pendingPath = nx.first
                                    pendingFormat = JSONObject().put("rate", rate)
                                        .put("bits", if (outEnc == AudioFormat.ENCODING_PCM_16BIT) 16 else b2.coerceAtMost(24))
                                        .put("enc", encName(outEnc)).put("dac", dev.productName?.toString() ?: "USB DAC")
                                        .put("exact", b2 <= 24 && (outEnc != AudioFormat.ENCODING_PCM_16BIT || b2 <= 16))
                                    inputDone = false
                                    carried = true
                                }
                            } catch (e: Exception) { carried = false }
                            if (!carried) outputDone = true
                        }
                    }
                    report()
                }

                if (unplugged) {
                    releaseDac(dev, mixerSet); mixerSet = false
                } else if (outputDone && !stopped) {
                    // let the last samples play out, then tell the page the song ended
                    t.stop()
                    var last = -1
                    while (!stopped) {
                        val h = t.playbackHeadPosition
                        if (h == last) break
                        last = h
                        Thread.sleep(150)
                    }
                    if (!stopped) send("ended")
                }
            } catch (e: Exception) {
                android.util.Log.e("spotseek", "bit-perfect failed while $step", e)
                record("Failed while $step", e)
                releaseDac(dev, mixerSet); mixerSet = false
                if (!stopped) send("error", JSONObject().put("reason",
                    "Bit-perfect stopped while $step (${e.javaClass.simpleName}${e.message?.let { ": " + it.take(120) } ?: ""}), playing normally"))
            } finally {
                try { codec?.stop() } catch (_: Exception) { }
                try { codec?.release() } catch (_: Exception) { }
                try { extractor?.release() } catch (_: Exception) { }
                try { track?.release() } catch (_: Exception) { }
                track = null
                if (mixerSet && dev != null && Build.VERSION.SDK_INT >= 34 && (worker == null || worker === this)) {
                    try { am.clearPreferredMixerAttributes(attrs, dev) } catch (_: Exception) { }
                }
            }
        }
    }

    // ---------------- exact sample conversion ----------------

    private fun bytesPer(enc: Int) = when (enc) {
        AudioFormat.ENCODING_PCM_16BIT -> 2
        AudioFormat.ENCODING_PCM_24BIT_PACKED -> 3
        else -> 4
    }

    private fun encName(enc: Int) = when (enc) {
        AudioFormat.ENCODING_PCM_16BIT -> "16-bit"
        AudioFormat.ENCODING_PCM_24BIT_PACKED -> "24-bit"
        AudioFormat.ENCODING_PCM_32BIT -> "32-bit"
        AudioFormat.ENCODING_PCM_FLOAT -> "32-bit float"
        else -> "other"
    }

    /**
     * Decoded samples → the DAC's format, without changing any sample. Every sample is
     * carried as a 24-bit integer (16-bit samples are exactly ×256 of it), which float
     * holds exactly, so 16- and 24-bit files reach the DAC bit for bit.
     */
    private fun convert(src: ByteBuffer, inEnc: Int, outEnc: Int): ByteArray {
        if (inEnc == outEnc) {
            val b = ByteArray(src.remaining()); src.get(b); return b
        }
        val n = src.remaining() / bytesPer(inEnc)
        val out = ByteArray(n * bytesPer(outEnc))
        var o = 0
        repeat(n) {
            val v24: Int = when (inEnc) {
                AudioFormat.ENCODING_PCM_FLOAT ->
                    src.getFloat().let { f -> if (f.isNaN()) 0 else (f.coerceIn(-1f, 1f) * 8388608f).roundToInt().coerceIn(-8388608, 8388607) }
                AudioFormat.ENCODING_PCM_16BIT -> src.getShort().toInt() shl 8
                AudioFormat.ENCODING_PCM_32BIT -> src.getInt() shr 8
                AudioFormat.ENCODING_PCM_24BIT_PACKED -> {
                    val b0 = src.get().toInt() and 0xff
                    val b1 = src.get().toInt() and 0xff
                    val b2 = src.get().toInt()
                    (b2 shl 16) or (b1 shl 8) or b0
                }
                else -> 0
            }
            when (outEnc) {
                AudioFormat.ENCODING_PCM_16BIT -> {
                    val s = v24 shr 8
                    out[o++] = s.toByte(); out[o++] = (s shr 8).toByte()
                }
                AudioFormat.ENCODING_PCM_24BIT_PACKED -> {
                    out[o++] = v24.toByte(); out[o++] = (v24 shr 8).toByte(); out[o++] = (v24 shr 16).toByte()
                }
                AudioFormat.ENCODING_PCM_32BIT -> {
                    val s = v24 shl 8
                    out[o++] = s.toByte(); out[o++] = (s shr 8).toByte()
                    out[o++] = (s shr 16).toByte(); out[o++] = (s shr 24).toByte()
                }
                AudioFormat.ENCODING_PCM_FLOAT -> {
                    val bits = java.lang.Float.floatToRawIntBits(v24 / 8388608f)
                    out[o++] = bits.toByte(); out[o++] = (bits shr 8).toByte()
                    out[o++] = (bits shr 16).toByte(); out[o++] = (bits shr 24).toByte()
                }
            }
        }
        return out
    }
}
