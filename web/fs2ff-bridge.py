#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
fs2ff-Bruecke fuer die X-Section-App (Synthetic Vision / Simulation).

Browser koennen aus Sicherheitsgruenden kein UDP empfangen. fs2ff
(https://github.com/astenlund/fs2ff) sendet die GPS-/Lage-Daten aus dem
Microsoft Flight Simulator (MSFS2020/2024) aber ausschliesslich per
UDP-Broadcast auf Port 49002, im "X-Plane"-Textformat (XGPS.../XATT...).

Dieses Skript laeuft auf DEMSELBEN Rechner wie MSFS/fs2ff:
  1. Es hoert auf UDP-Port 49002 (wie ForeFlight/SkyDemon es taeten) und
     liest die XGPS-/XATT-Saetze, die fs2ff verschickt.
  2. Es stellt die zuletzt empfangenen Werte als Server-Sent-Events (SSE)
     unter http://localhost:49003/events bereit - das kann die X-Section-
     Seite im Browser direkt per EventSource abonnieren (auch wenn die
     Seite von alexott1977.github.io kommt, lokal von 127.0.0.1 oder vom
     Testserver: der Ursprung der Seite spielt dabei keine Rolle, "Simulation"
     wird einfach in der App eingeschaltet).

Start:  python fs2ff-bridge.py
Beenden: Strg+C

Datenformat (Quelle: DataSender.cs in astenlund/fs2ff, Branch master):
  XATT<SimId>,<TrueHeading>,<-Pitch>,<-Bank>,,,,,,,,,     (13 Felder, Grad)
  XGPS<SimId>,<Longitude>,<Latitude>,<Altitude_m>,<GroundTrack_deg>,<GroundSpeed_mps>
  (XTRAFFIC-Saetze werden hier ignoriert, nur das eigene Flugzeug zaehlt.)

Wichtig: Dieses Skript entnimmt und sendet die Werte genau so, wie fs2ff sie
schickt (keine Einheitenumrechnung, kein Vorzeichenwechsel) - die Umrechnung
und Interpretation macht bewusst die App selbst (an einer Stelle nachvollziehbar).
"""

import errno
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UDP_PORT = 49002   # von fs2ff vorgegeben (DataSender.cs: private const int Port = 49002)
HTTP_PORT = 49003  # frei gewaehlt fuer diese Bruecke, im Browser unter /events abonnieren

_lock = threading.Lock()
_latest_gps = None   # dict mit lon, lat, alt_m, track_deg, gs_mps
_latest_att = None   # dict mit heading_deg, pitch_deg, bank_deg
_seq = 0             # zaehlt jede neue Nachricht, damit SSE-Clients Aenderungen bemerken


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


PORT_BELEGT = (errno.EADDRINUSE, 98, 10048, 10013)  # 98 = Linux/Android, 10048/10013 = Windows (belegt bzw. Zugriff verweigert)


def _port_belegt(e):
    # Windows meldet im errno oft einen anderen Wert (z. B. 13); der echte Code steht in winerror.
    return e.errno in PORT_BELEGT or getattr(e, "winerror", None) in PORT_BELEGT


def _port_belegt_hinweis(port, wofuer):
    print(f"[fs2ff-bridge] FEHLER: Port {port} ({wofuer}) ist schon belegt.")
    print("[fs2ff-bridge] Meist laeuft noch eine fruehere Ausfuehrung der Bruecke.")
    print("[fs2ff-bridge] Abhilfe: die laufende Ausfuehrung stoppen (Python Editor: Stopp-Knopf,")
    print("[fs2ff-bridge] oder Apps > Python Editor > Erzwungen beenden) oder das Geraet neu starten.")
    if port == UDP_PORT:
        print("[fs2ff-bridge] Andere Programme, die Port 49002 nutzen (z. B. SkyDemon), schliessen.")


def _warte_auf_enter():
    try:
        input("\nEnter druecken zum Schliessen ...")
    except (EOFError, KeyboardInterrupt):
        pass


def udp_listener():
    global _latest_gps, _latest_att, _seq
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
        data, addr = sock.recvfrom(2048)
        try:
            text = data.decode("ascii", errors="ignore").strip()
        except Exception:
            continue
        # Kein Komma-Trennzeichen nach dem Typ-Praefix+SimId (siehe DataSender.cs),
        # daher zuerst am ersten Komma in "Praefix+SimId" und Rest aufteilen.
        parts = text.split(",")
        if not parts or not parts[0]:
            continue
        head = parts[0]
        if head.startswith("XGPS"):
            g = _parse_xgps(parts)
            if g:
                with _lock:
                    _latest_gps = g
                    _seq += 1
        elif head.startswith("XATT"):
            a = _parse_xatt(parts)
            if a:
                with _lock:
                    _latest_att = a
                    _seq += 1
        # XTRAFFIC-Saetze (andere Flugzeuge) werden bewusst ignoriert.


class SSEHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # ruhige Konsole; bei Bedarf fuer Fehlersuche auskommentieren

    def do_GET(self):
        if self.path != "/events":
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        last_seq = -1
        try:
            while True:
                with _lock:
                    seq, gps, att = _seq, _latest_gps, _latest_att
                if seq != last_seq:
                    last_seq = seq
                    if gps:
                        self.wfile.write(f"event: gps\ndata: {json.dumps(gps)}\n\n".encode("utf-8"))
                    if att:
                        self.wfile.write(f"event: att\ndata: {json.dumps(att)}\n\n".encode("utf-8"))
                    self.wfile.flush()
                else:
                    # Herzschlag, damit der Browser die Verbindung nicht fuer tot haelt
                    self.wfile.write(b": ping\n\n")
                    self.wfile.flush()
                time.sleep(0.3)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


def main():
    t = threading.Thread(target=udp_listener, daemon=True)
    t.start()
    try:
        httpd = ThreadingHTTPServer(("0.0.0.0", HTTP_PORT), SSEHandler)
    except OSError as e:
        if _port_belegt(e):
            _port_belegt_hinweis(HTTP_PORT, "HTTP fuer die Seite")
        else:
            print(f"[fs2ff-bridge] Start fehlgeschlagen: {e}")
        _warte_auf_enter()
        return
    print(f"[fs2ff-bridge] Bereit: X-Section mit 'Simulation' einschalten,")
    print(f"[fs2ff-bridge] waehrend MSFS mit fs2ff auf diesem Rechner laeuft.")
    print(f"[fs2ff-bridge] SSE unter http://localhost:{HTTP_PORT}/events - Strg+C zum Beenden.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
