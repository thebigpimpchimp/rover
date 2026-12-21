package app.spotseek

import android.app.Activity
import android.content.Intent
import android.os.Bundle
import android.os.Process

/**
 * "Restart Rover": runs in its own small process, ends Rover's main process (and with it the
 * engine), then opens Rover again fresh.
 */
class RestartActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val pid = intent.getIntExtra("pid", -1)
        if (pid > 0) Process.killProcess(pid)
        Thread.sleep(300)
        startActivity(Intent(this, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK or Intent.FLAG_ACTIVITY_CLEAR_TASK))
        finish()
        Process.killProcess(Process.myPid())
    }
}
