package io.github.alexott1977.fs2ffbridge

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.Service
import android.content.Intent
import android.content.pm.ServiceInfo
import android.net.wifi.WifiManager
import android.os.Build
import android.os.IBinder
import android.os.PowerManager
import java.io.BufferedReader
import java.io.InputStreamReader
import java.io.OutputStream
import java.net.DatagramPacket
import java.net.DatagramSocket
import java.net.InetSocketAddress
import java.net.ServerSocket
import java.net.Socket
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicLong
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.thread
import kotlin.concurrent.withLock

/**
 * Bruecke zwischen fs2ff (Microsoft Flight Simulator) und der X-Section-App im Browser.
 *
 * fs2ff schickt Position und Lage per UDP-Broadcast auf Port 49002 im X-Plane-Textformat
 * (XGPS.../XATT...). Ein Browser kann kein UDP empfangen. Dieser Dienst hoert auf dem
 * UDP-Port mit und gibt die Werte als Server-Sent-Events unter http://localhost:49003/events
 * weiter - das kann die Seite direkt abonnieren.
 *
 * Als Vordergrunddienst mit Benachrichtigung, weil Android Apps im Hintergrund einfriert:
 * ein Python-Skript in einer Editor-App wird angehalten, sobald der Browser nach vorn kommt.
 */
class BridgeService : Service() {

    companion object {
        const val UDP_PORT = 49002
        const val HTTP_PORT = 49003
        const val ACTION_STOP = "io.github.alexott1977.fs2ffbridge.STOP"
        private const val CHANNEL_ID = "bruecke"
        private const val NOTE_ID = 1

        /** Zustand fuer die Oberflaeche. */
        @Volatile
        var laeuft = false
        val pakete = AtomicLong(0)

        @Volatile
        var letztesPaketMs = 0L

        @Volatile
        var fehler: String? = null

        // Zuletzt empfangene Werte, schon als JSON. Der Zaehler weckt wartende Browser.
        private val sperre = ReentrantLock()
        private val neueDaten = sperre.newCondition()

        @Volatile
        private var gpsJson: String? = null

        @Volatile
        private var attJson: String? = null

        // Je ein Zaehler: vorher teilten Lage und Position sich einen, dadurch
        // schleppte die haeufige Lage immer die seltene Position mit.
        @Volatile
        private var seqGps = 0L

        @Volatile
        private var seqAtt = 0L

        // Datagramme, die beim Lesen Aerger machten. Frueher beendete schon eines
        // davon den Empfang endgueltig.
        val verworfen = AtomicLong(0)
    }

    private val aktiv = AtomicBoolean(false)
    private var udpSocket: DatagramSocket? = null
    private var serverSocket: ServerSocket? = null
    private var wakeLock: PowerManager.WakeLock? = null
    private var multicastLock: WifiManager.MulticastLock? = null

    override fun onBind(intent: Intent?): IBinder? = null

    override fun onStartCommand(intent: Intent?, flags: Int, startId: Int): Int {
        if (intent?.action == ACTION_STOP) {
            stopSelf()
            return START_NOT_STICKY
        }
        if (aktiv.getAndSet(true)) return START_STICKY   // laeuft schon

        fehler = null
        pakete.set(0)
        letztesPaketMs = 0L
        verworfen.set(0)
        starteVordergrund()
        halteGeraetWach()
        thread(name = "udp", isDaemon = true) { udpSchleife() }
        thread(name = "http", isDaemon = true) { httpSchleife() }
        thread(name = "status", isDaemon = true) { statusSchleife() }
        laeuft = true
        return START_STICKY
    }

    override fun onDestroy() {
        aktiv.set(false)
        laeuft = false
        try { udpSocket?.close() } catch (_: Exception) {}
        try { serverSocket?.close() } catch (_: Exception) {}
        sperre.withLock { neueDaten.signalAll() }   // wartende Verbindungen beenden
        try { if (wakeLock?.isHeld == true) wakeLock?.release() } catch (_: Exception) {}
        try { if (multicastLock?.isHeld == true) multicastLock?.release() } catch (_: Exception) {}
        super.onDestroy()
    }

    // ---------------------------------------------------------------- Vordergrund

    private fun starteVordergrund() {
        val nm = getSystemService(NotificationManager::class.java)
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            val ch = NotificationChannel(CHANNEL_ID, getString(R.string.kanal_name), NotificationManager.IMPORTANCE_LOW)
            ch.description = getString(R.string.kanal_beschreibung)
            nm.createNotificationChannel(ch)
        }
        val note = baueNotification(getString(R.string.warte_auf_daten))
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTE_ID, note, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
        } else {
            startForeground(NOTE_ID, note)
        }
    }

    private fun baueNotification(text: String): Notification {
        val oeffnen = PendingIntent.getActivity(
            this, 0, Intent(this, MainActivity::class.java),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val stoppen = PendingIntent.getService(
            this, 1, Intent(this, BridgeService::class.java).setAction(ACTION_STOP),
            PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE
        )
        val b = if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O)
            Notification.Builder(this, CHANNEL_ID) else @Suppress("DEPRECATION") Notification.Builder(this)
        return b.setContentTitle(getString(R.string.app_name))
            .setContentText(text)
            .setSmallIcon(android.R.drawable.stat_sys_upload)
            .setContentIntent(oeffnen)
            .setOngoing(true)
            .addAction(Notification.Action.Builder(null, getString(R.string.beenden), stoppen).build())
            .build()
    }

    private fun zeigeStatus(text: String) {
        try {
            getSystemService(NotificationManager::class.java).notify(NOTE_ID, baueNotification(text))
        } catch (_: Exception) {
        }
    }

    private fun halteGeraetWach() {
        try {
            val pm = getSystemService(PowerManager::class.java)
            wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "fs2ff:bruecke").also { it.acquire() }
        } catch (_: Exception) {
        }
        try {
            // Ohne diese Sperre verwirft das WLAN-Stromsparen auf manchen Geraeten Broadcast-Pakete
            val wm = applicationContext.getSystemService(WifiManager::class.java)
            multicastLock = wm.createMulticastLock("fs2ff:broadcast").also {
                it.setReferenceCounted(false)
                it.acquire()
            }
        } catch (_: Exception) {
        }
    }

    // ---------------------------------------------------------------- UDP von fs2ff

    private fun udpSchleife() {
        try {
            val s = DatagramSocket(null)
            s.reuseAddress = true
            s.broadcast = true
            s.bind(InetSocketAddress(UDP_PORT))
            udpSocket = s
            // Grosszuegiger Puffer: 2048 Byte schnitten lange Saetze ab.
            val puffer = ByteArray(65535)
            var folge = 0
            while (aktiv.get()) {
                // Das Auffangnetz sitzt jetzt INNERHALB der Schleife. Vorher stand es
                // aussen, und ein einziges krummes Datagramm beendete den Empfang fuer
                // immer: der HTTP-Teil lief weiter und lieferte eingefrorene Werte,
                // ohne dass etwas darauf hingewiesen haette.
                try {
                    val p = DatagramPacket(puffer, puffer.size)
                    s.receive(p)
                    verarbeite(String(p.data, 0, p.length, Charsets.US_ASCII).trim())
                    folge = 0
                } catch (e: Exception) {
                    if (!aktiv.get()) break
                    verworfen.incrementAndGet()
                    folge++
                    if (folge >= 50) throw e   // nicht das Datagramm, der Sockel selbst ist hin
                }
            }
        } catch (e: Exception) {
            if (aktiv.get()) {
                fehler = getString(R.string.fehler_udp, UDP_PORT, e.message ?: e.javaClass.simpleName)
                zeigeStatus(fehler!!)
            }
        }
    }

    /** XGPS/XATT lesen und als JSON ablegen. Werte bleiben unveraendert - umgerechnet wird in der App. */
    private fun verarbeite(text: String) {
        val f = text.split(",")
        if (f.isEmpty()) return
        val kopf = f[0]
        val json: String = when {
            // XGPS<SimId>,<Longitude>,<Latitude>,<Altitude_m>,<GroundTrack_deg>,<GroundSpeed_mps>
            kopf.startsWith("XGPS") && f.size >= 6 -> {
                val z = (1..5).map { f[it].trim().toDoubleOrNull() ?: return }
                """{"lon":${z[0]},"lat":${z[1]},"alt_m":${z[2]},"track_deg":${z[3]},"gs_mps":${z[4]}}"""
            }
            // XATT<SimId>,<TrueHeading>,<-Pitch>,<-Bank>,...
            kopf.startsWith("XATT") && f.size >= 4 -> {
                val z = (1..3).map { f[it].trim().toDoubleOrNull() ?: return }
                """{"heading_deg":${z[0]},"pitch_deg":${z[1]},"bank_deg":${z[2]}}"""
            }
            else -> return   // XTRAFFIC (andere Flugzeuge) und alles Uebrige ignorieren
        }
        sperre.withLock {
            if (kopf.startsWith("XGPS")) { gpsJson = json; seqGps++ } else { attJson = json; seqAtt++ }
            neueDaten.signalAll()
        }
        pakete.incrementAndGet()
        letztesPaketMs = System.currentTimeMillis()
    }

    // ---------------------------------------------------------------- HTTP zur Seite

    private fun httpSchleife() {
        try {
            val srv = ServerSocket()
            srv.reuseAddress = true
            srv.bind(InetSocketAddress(HTTP_PORT))
            serverSocket = srv
            while (aktiv.get()) {
                val sock = srv.accept()
                thread(isDaemon = true) { bediene(sock) }
            }
        } catch (e: Exception) {
            if (aktiv.get()) {
                fehler = getString(R.string.fehler_http, HTTP_PORT, e.message ?: e.javaClass.simpleName)
                zeigeStatus(fehler!!)
            }
        }
    }

    private fun bediene(sock: Socket) {
        try {
            sock.use {
                it.tcpNoDelay = true
                val ein = BufferedReader(InputStreamReader(it.getInputStream(), Charsets.US_ASCII))
                val zeile = ein.readLine() ?: return
                while (true) { val l = ein.readLine(); if (l.isNullOrEmpty()) break }   // Kopfzeilen ueberlesen
                val pfad = zeile.split(" ").getOrNull(1)?.substringBefore("?") ?: "/"
                if (pfad == "/events") sendeEvents(it.getOutputStream()) else sendeStatusSeite(it.getOutputStream())
            }
        } catch (_: Exception) {
            // Verbindung weg: nichts zu tun
        }
    }

    private fun sendeEvents(out: OutputStream) {
        out.write(
            ("HTTP/1.1 200 OK\r\n" +
                "Content-Type: text/event-stream\r\n" +
                "Cache-Control: no-cache\r\n" +
                "Connection: close\r\n" +
                "Access-Control-Allow-Origin: *\r\n\r\n").toByteArray()
        )
        out.flush()
        var zuletztG = -1L
        var zuletztA = -1L
        while (aktiv.get()) {
            var sg: Long
            var sa: Long
            var g: String?
            var a: String?
            sperre.withLock {
                if (seqGps == zuletztG && seqAtt == zuletztA) {
                    neueDaten.await(2, TimeUnit.SECONDS)   // auf das naechste Paket warten
                }
                sg = seqGps; sa = seqAtt; g = gpsJson; a = attJson
            }
            val neuA = sa != zuletztA && a != null
            val neuG = sg != zuletztG && g != null
            zuletztG = sg; zuletztA = sa
            // Die Lage zuerst: sie kommt haeufiger und bestimmt, wie ruhig das Bild laeuft
            val text = if (neuA || neuG) buildString {
                if (neuA) append("event: att\ndata: ").append(a).append("\n\n")
                if (neuG) append("event: gps\ndata: ").append(g).append("\n\n")
            } else ": ping\n\n"   // Herzschlag, damit der Browser die Verbindung haelt
            out.write(text.toByteArray())
            out.flush()
        }
    }

    private fun sendeStatusSeite(out: OutputStream) {
        val n = pakete.get()
        val alter = if (letztesPaketMs == 0L) "-" else "${(System.currentTimeMillis() - letztesPaketMs) / 1000} s"
        val html = "<!DOCTYPE html><html lang=\"de\"><meta charset=\"utf-8\">" +
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">" +
            "<title>fs2ff-Bruecke</title><body style=\"font-family:system-ui;padding:16px\">" +
            "<h1>fs2ff-Br\u00fccke l\u00e4uft</h1><p>Pakete von fs2ff: <b>$n</b><br>Letztes Paket vor: $alter</p>" +
            "<p>Daten f\u00fcr die App: <code>http://localhost:$HTTP_PORT/events</code></p></body></html>"
        val b = html.toByteArray(Charsets.UTF_8)
        out.write(
            ("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n" +
                "Content-Length: ${b.size}\r\nConnection: close\r\n\r\n").toByteArray()
        )
        out.write(b)
        out.flush()
    }

    // ---------------------------------------------------------------- Anzeige

    private fun statusSchleife() {
        var gesehen = -1L
        while (aktiv.get()) {
            try { Thread.sleep(5000) } catch (_: InterruptedException) { return }
            if (!aktiv.get()) return
            val n = pakete.get()
            val text = when {
                fehler != null -> fehler!!
                n == 0L -> getString(R.string.warte_auf_daten)
                n != gesehen -> getString(R.string.empfangen, n)
                else -> getString(R.string.keine_neuen, (System.currentTimeMillis() - letztesPaketMs) / 1000)
            }
            gesehen = n
            zeigeStatus(text)
        }
    }
}
