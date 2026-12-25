package io.github.alexott1977.fs2ffbridge

import android.Manifest
import android.app.Activity
import android.content.Intent
import android.content.pm.PackageManager
import android.net.wifi.WifiManager
import android.os.Build
import android.os.Bundle
import android.os.Handler
import android.os.Looper
import android.widget.Button
import android.widget.TextView

/**
 * Kleine Oberflaeche: Dienst starten und beenden, und sehen, ob Daten von fs2ff ankommen.
 * Die eigentliche Arbeit macht BridgeService, damit sie weiterlaeuft, wenn der Browser vorn ist.
 */
class MainActivity : Activity() {

    private lateinit var status: TextView
    private lateinit var adresse: TextView
    private lateinit var start: Button
    private lateinit var stopp: Button
    private val handler = Handler(Looper.getMainLooper())
    private val takt = object : Runnable {
        override fun run() {
            zeigeStand()
            handler.postDelayed(this, 1000)
        }
    }

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        setContentView(R.layout.activity_main)
        status = findViewById(R.id.status)
        adresse = findViewById(R.id.adresse)
        start = findViewById(R.id.start)
        stopp = findViewById(R.id.stopp)

        start.setOnClickListener {
            frageBenachrichtigung()
            val i = Intent(this, BridgeService::class.java)
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) startForegroundService(i) else startService(i)
            zeigeStand()
        }
        stopp.setOnClickListener {
            stopService(Intent(this, BridgeService::class.java))
            zeigeStand()
        }
        adresse.text = getString(R.string.adresse_hinweis, BridgeService.HTTP_PORT, eigeneIp() ?: "?")
    }

    override fun onResume() {
        super.onResume()
        handler.post(takt)
    }

    override fun onPause() {
        super.onPause()
        handler.removeCallbacks(takt)
    }

    private fun zeigeStand() {
        val laeuft = BridgeService.laeuft
        start.isEnabled = !laeuft
        stopp.isEnabled = laeuft
        val n = BridgeService.pakete.get()
        status.text = when {
            !laeuft -> getString(R.string.nicht_gestartet)
            BridgeService.fehler != null -> BridgeService.fehler
            n == 0L -> getString(R.string.warte_auf_daten)
            else -> {
                val alter = (System.currentTimeMillis() - BridgeService.letztesPaketMs) / 1000
                if (alter > 5) getString(R.string.keine_neuen, alter) else getString(R.string.empfangen, n)
            }
        }
    }

    /** Ab Android 13 muss der Nutzer der Benachrichtigung des Dienstes zustimmen. */
    private fun frageBenachrichtigung() {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.TIRAMISU) return
        if (checkSelfPermission(Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) return
        requestPermissions(arrayOf(Manifest.permission.POST_NOTIFICATIONS), 1)
    }

    /** IPv4 im WLAN, nur zur Anzeige - damit man sie in fs2ff eintragen kann. */
    private fun eigeneIp(): String? = try {
        @Suppress("DEPRECATION")
        val ip = applicationContext.getSystemService(WifiManager::class.java).connectionInfo.ipAddress
        if (ip == 0) null else "${ip and 0xff}.${ip shr 8 and 0xff}.${ip shr 16 and 0xff}.${ip shr 24 and 0xff}"
    } catch (e: Exception) {
        null
    }
}
