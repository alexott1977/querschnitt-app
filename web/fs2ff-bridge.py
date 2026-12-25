#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fs2ff-Bruecke fuer die X-Section-App (Synthetic Vision / Simulation).

Browser koennen aus Sicherheitsgruenden kein UDP empfangen. fs2ff
(https://github.com/jeffdamp-wave/fs2ff) sendet die GPS-/Lage-Daten aus dem
Microsoft Flight Simulator (MSFS 2020/2024) aber ausschliesslich per
UDP-Broadcast auf Port 49002, im "X-Plane"-Textformat (XGPS.../XATT...).

Diese Bruecke liest die UDP-Pakete und stellt sie als Server-Sent-Events
unter /events bereit. Jedes Paket geht sofort raus (kein festes Zeitraster),
damit die 3D-Sicht fluessig bleibt.

EMPFOHLEN: Bruecke auf dem PC laufen lassen, auf dem auch MSFS laeuft.
  1. fs2ff einrichten, DEVICE IP auf die Broadcast-Adresse des Netzes
     (z. B. 192.168.178.255), Position und Attitude an, GDL90 aus.
  2. python fs2ff-bridge.py
  3. Am PC:     http://localhost:49003/
     Am Handy:  http://<IP-des-PC>:49003/   (gleiches WLAN)
  Liegt die Datei neben der index.html der App, liefert die Bruecke die App
  gleich mit aus. Seite und Simulationsdaten kommen dann aus derselben Quelle -
  der Browser blockiert nichts, und auf dem Handy wird kein Python gebraucht.

Auf dem Handy selbst laufen zu lassen ist moeglich, aber unzuverlaessig:
Android friert Apps im Hintergrund ein, und manche Editor-Apps beenden lange
laufende Skripte nach einer festen Zeit.

Beenden: Strg+C

Datenformat (Quelle: DataSender.cs in fs2ff):
  XATT<SimId>,<TrueHeading>,<-Pitch>,<-Bank>,,,,,,,,,     (Grad)
  XGPS<SimId>,<Longitude>,<Latitude>,<Altitude_m>,<GroundTrack_deg>,<GroundSpeed_mps>
  (XTRAFFIC-Saetze werden ignoriert, nur das eigene Flugzeug zaehlt.)

Wichtig: Die Bruecke reicht die Werte unveraendert weiter (keine
Einheitenumrechnung, kein Vorzeichenwechsel) - das macht bewusst die App.
"""

import errno
import functools
import json
import os
import socket
import threading
import time
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer

UDP_PORT = 49002   # von fs2ff vorgegeben (DataSender.cs: private const int Port = 49002)
HTTP_PORT = 49003  # frei gewaehlt fuer diese Bruecke, im Browser unter /events abonnieren

# Liegt die Bruecke neben der App (index.html), liefert sie die App gleich mit aus.
_HIER = os.path.dirname(os.path.abspath(__file__))
WEB_DIR = _HIER if os.path.isfile(os.path.join(_HIER, "index.html")) else None

# Eine Condition statt eines einfachen Locks: die SSE-Schleife wartet damit auf das naechste
# Paket, statt in einem festen Takt nachzusehen. Jeder Satz aus fs2ff geht dadurch ohne
# Verzoegerung an den Browser - die Grundlage fuer eine fluessige 3D-Sicht.
_cv = threading.Condition()
_latest_gps = None   # dict mit lon, lat, alt_m, track_deg, gs_mps
_latest_att = None   # dict mit heading_deg, pitch_deg, bank_deg
_seq = 0             # zaehlt jede neue Nachricht, damit SSE-Clients Aenderungen bemerken
_pakete = 0          # empfangene XGPS/XATT-Saetze, nur fuer die Anzeige in der Konsole
_letztes = 0.0       # Zeitpunkt des letzten Pakets (time.monotonic)


def _parse_xgps(fields):
    # XGPS<SimId>,<Longitude>,<Latitude>,<Altitude_m>,<GroundTrack_deg>,<GroundSpeed_mps>
    if len(fields) < 6:
        return None
    try:
        return {
            "lon": float(fields[1]),
            "lat": float(fields[2]),
            "alt_m": float(fields[3]),
            "track_deg": float(fields[4]),
            "gs_mps": float(fields[5]),
        }
    except ValueError:
        return None


def _parse_xatt(fields):
    # XATT<SimId>,<TrueHeading>,<-Pitch>,<-Bank>,,,,,,,,,
    if len(fields) < 4:
        return None
    try:
        return {
            "heading_deg": float(fields[1]),
            "pitch_deg": float(fields[2]),
            "bank_deg": float(fields[3]),
        }
    except ValueError:
        return None


PORT_BELEGT = (errno.EADDRINUSE, 98, 10048, 10013)  # 98 = Linux/Android, 10048/10013 = Windows


def _port_belegt(e):
    # Windows meldet im errno oft einen anderen Wert (z. B. 13); der echte Code steht in winerror.
    return e.errno in PORT_BELEGT or getattr(e, "winerror", None) in PORT_BELEGT


def _port_belegt_hinweis(port, wofuer):
    print(f"[fs2ff-bridge] FEHLER: Port {port} ({wofuer}) ist schon belegt.")
    print("[fs2ff-bridge] Meist laeuft noch eine fruehere Ausfuehrung der Bruecke.")
    print("[fs2ff-bridge] Abhilfe: die laufende Ausfuehrung beenden oder das Geraet neu starten.")
    if port == UDP_PORT:
        print("[fs2ff-bridge] Andere Programme, die Port 49002 nutzen (z. B. SkyDemon), schliessen.")


def _warte_auf_enter():
    try:
        input("\nEnter druecken zum Schliessen ...")
    except (EOFError, KeyboardInterrupt):
        pass


def udp_listener():
    global _latest_gps, _latest_att, _seq, _pakete, _letztes
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        sock.bind(("0.0.0.0", UDP_PORT))
    except OSError as e:
        if _port_belegt(e):
            _port_belegt_hinweis(UDP_PORT, "UDP, Daten von fs2ff")
        else:
            print(f"[fs2ff-bridge] UDP-Fehler: {e}")
        print("[fs2ff-bridge] Ohne UDP kommen keine Daten an, die Seite zeigt dann keine Position.")
        return
    print(f"[fs2ff-bridge] hoere auf UDP {UDP_PORT} ...")
    while True:
        data, _addr = sock.recvfrom(2048)
        text = data.decode("ascii", errors="ignore").strip()
        parts = text.split(",")
        if not parts or not parts[0]:
            continue
        head = parts[0]
        if head.startswith("XGPS"):
            wert, feld = _parse_xgps(parts), "gps"
        elif head.startswith("XATT"):
            wert, feld = _parse_xatt(parts), "att"
        else:
            continue   # XTRAFFIC (andere Flugzeuge) und alles Uebrige ignorieren
        if not wert:
            continue
        with _cv:
            if feld == "gps":
                _latest_gps = wert
            else:
                _latest_att = wert
            _seq += 1
            _pakete += 1
            _letztes = time.monotonic()
            _cv.notify_all()


def status_schleife():
    """Alle 5 s in die Konsole schreiben, ob Daten ankommen - hilft beim Einrichten."""
    gesehen = -1
    while True:
        time.sleep(5)
        with _cv:
            n, t = _pakete, _letztes
        if n != gesehen:
            print(f"[fs2ff-bridge] Pakete von fs2ff: {n}")
        elif n == 0:
            print("[fs2ff-bridge] noch nichts von fs2ff - DEVICE IP in fs2ff pruefen (Broadcast-Adresse).")
        else:
            print(f"[fs2ff-bridge] seit {int(time.monotonic() - t)} s keine neuen Pakete (fs2ff verbunden?).")
        gesehen = n


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass   # ruhige Konsole; fuer die Fehlersuche diese Zeile auskommentieren

    def do_GET(self):
        if self.path.split("?")[0] == "/events":
            self.sse()
            return
        if WEB_DIR is None:
            self.send_response(404)
            self.end_headers()
            return
        super().do_GET()

    def sse(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        last_seq = -1
        try:
            while True:
                # Auf das naechste Paket warten, statt in einem Takt nachzusehen. Nach 2 s ohne
                # Daten geht ein Herzschlag raus, damit der Browser die Verbindung haelt.
                with _cv:
                    if _seq == last_seq:
                        _cv.wait(timeout=2.0)
                    seq, gps, att = _seq, _latest_gps, _latest_att
                if seq != last_seq:
                    last_seq = seq
                    teile = []
                    if gps:
                        teile.append("event: gps\ndata: %s\n\n" % json.dumps(gps))
                    if att:
                        teile.append("event: att\ndata: %s\n\n" % json.dumps(att))
                    self.wfile.write("".join(teile).encode("utf-8"))
                else:
                    self.wfile.write(b": ping\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass   # Browser hat die Seite geschlossen


def eigene_adressen():
    """IPv4-Adressen dieses Rechners, damit die Konsole die Adresse fuers Handy nennt."""
    adressen = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))   # nur zum Nachsehen, es wird nichts gesendet
        adressen.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return adressen


def main():
    threading.Thread(target=udp_listener, daemon=True).start()
    threading.Thread(target=status_schleife, daemon=True).start()
    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), functools.partial(Handler, directory=WEB_DIR or _HIER))
    except OSError as e:
        if _port_belegt(e):
            _port_belegt_hinweis(HTTP_PORT, "HTTP fuer die Seite")
        else:
            print(f"[fs2ff-bridge] Start fehlgeschlagen: {e}")
        _warte_auf_enter()
        return
    print(f"[fs2ff-bridge] Bereit auf Port {HTTP_PORT}.")
    if WEB_DIR:
        print(f"[fs2ff-bridge] Die App wird mit ausgeliefert: http://localhost:{HTTP_PORT}/")
        for a in eigene_adressen():
            print(f"[fs2ff-bridge] Vom Handy im gleichen WLAN: http://{a}:{HTTP_PORT}/")
    else:
        print("[fs2ff-bridge] Nur Daten (keine index.html daneben gefunden):")
        print(f"[fs2ff-bridge] in der App 'Simulation' einschalten, Daten unter /events auf Port {HTTP_PORT}.")
    print("[fs2ff-bridge] Strg+C zum Beenden.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
