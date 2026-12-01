package io.github.tvlyricviz

import android.app.Activity
import android.content.Intent
import android.graphics.Color
import android.os.Bundle
import android.text.InputType
import android.view.Gravity
import android.view.ViewGroup.LayoutParams.MATCH_PARENT
import android.view.ViewGroup.LayoutParams.WRAP_CONTENT
import android.widget.Button
import android.widget.CheckBox
import android.widget.EditText
import android.widget.LinearLayout
import android.widget.TextView
import kotlin.concurrent.thread

/**
 * The launcher entry: hub address and room, a connection test, and Start.
 * Plain Android views so the TV's on-screen keyboard and D-pad work everywhere (API 25 and up).
 */
class SetupActivity : Activity() {
    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        val cfg = app.config
        val pad = (32 * resources.displayMetrics.density).toInt()
        val root = LinearLayout(this).apply {
            orientation = LinearLayout.VERTICAL
            gravity = Gravity.CENTER_VERTICAL
            setPadding(pad * 3, pad, pad * 3, pad)
            setBackgroundColor(Color.rgb(7, 7, 10))
        }
        fun label(text: String, size: Float = 18f) = TextView(this).apply {
            this.text = text
            textSize = size
            setTextColor(Color.rgb(247, 243, 236))
            setPadding(0, pad / 3, 0, pad / 6)
        }
        root.addView(label(getString(R.string.app_name), 30f))
        root.addView(label("Hub address (the machine running tv-lyric-visualizer)"))
        val hub = EditText(this).apply {
            setText(cfg.hubUrl ?: "http://")
            hint = "http://192.0.2.10:8787"
            inputType = InputType.TYPE_CLASS_TEXT or InputType.TYPE_TEXT_VARIATION_URI
            setSingleLine()
            setTextColor(Color.WHITE)
        }
        root.addView(hub, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        root.addView(label("Room id (as in the hub's config/rooms.json)"))
        val room = EditText(this).apply {
            setText(cfg.room)
            inputType = InputType.TYPE_CLASS_TEXT
            setSingleLine()
            setTextColor(Color.WHITE)
        }
        root.addView(room, LinearLayout.LayoutParams(MATCH_PARENT, WRAP_CONTENT))
        val stats = CheckBox(this).apply {
            text = "Show stream statistics"
            isChecked = cfg.showStats
            setTextColor(Color.rgb(247, 243, 236))
        }
        root.addView(stats)
        val status = label("", 16f)
        val buttons = LinearLayout(this).apply { orientation = LinearLayout.HORIZONTAL }
        val test = Button(this).apply { text = "Test" }
        val start = Button(this).apply { text = "Start" }
        buttons.addView(test)
        buttons.addView(start)
        root.addView(buttons)
        root.addView(status)
        setContentView(root)

        fun save(): Boolean {
            val url = httpUrl(hub.text.toString())
            if (url == null) {
                status.text = "That is not an http:// address."
                return false
            }
            ClientConfig.save(this, url, room.text.toString(), stats.isChecked)
            return true
        }
        test.setOnClickListener {
            if (!save()) return@setOnClickListener
            status.text = "Testing..."
            thread {
                val result = HubLocator(app).locate(app.config.hubUrl)
                runOnUiThread {
                    status.text = when (result) {
                        is LocateResult.Found -> "Found the hub at ${result.base}."
                        LocateResult.ProtocolTooNew -> "The hub is newer than this app. Update the app."
                        LocateResult.None -> "No hub answered. Check the address, the port and the hub's firewall."
                    }
                }
            }
        }
        start.setOnClickListener {
            if (!save()) return@setOnClickListener
            startActivity(
                Intent(this, VisualizerActivity::class.java)
                    .putExtra("hub", app.config.hubUrl)
                    .putExtra("from_user", true),
            )
        }
        (if (cfg.configured) start else hub).requestFocus()
    }
}
