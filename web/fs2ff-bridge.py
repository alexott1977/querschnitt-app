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
     Seite im Browser direkt per EventSource abonnieren.

Start:  python fs2ff-bridge.py
Beenden: Strg+C
Mitschrift der Rohsaetze zur Fehlersuche:  python fs2ff-bridge.py --mitschrift

Datenformat (Quelle: DataSender.cs in astenlund/fs2ff, Branch master):
  XATT<SimId>,<TrueHeading>,<-Pitch>,<-Bank>,,,,,,,,,     (13 Felder, Grad)
  XGPS<SimId>,<Longitude>,<Latitude>,<Altitude_m>,<GroundTrack_deg>,<GroundSpeed_mps>
  (XTRAFFIC-Saetze werden hier ignoriert, nur das eigene Flugzeug zaehlt.)

Wichtig: Dieses Skript entnimmt und sendet die Werte genau so, wie fs2ff sie
schickt (keine Einheitenumrechnung, kein Vorzeichenwechsel) - die Umrechnung
und Interpretation macht bewusst die App selbst (an einer Stelle nachvollziehbar).

Diese Fassung behebt drei Fehler der ersten Version:
  * Der UDP-Puffer war mit 2048 Byte knapp. Unter Windows wirft ein groesseres
    Datagramm WinError 10040, was den Lese-Faden ohne Meldung beendete: der
    HTTP-Teil lief weiter und lieferte eingefrorene Werte. Jetzt 65535 Byte
    und ein Auffangnetz um jeden Durchlauf, damit der Faden nie stirbt.
  * Die Ereignisse wurden in einer Warteschleife mit 0,3 s Pause verschickt,
    also hoechstens gut 3-mal je Sekunde. Dadurch ruckelte das Bild sichtbar.
    Jetzt wird gesendet, sobald neue Daten da sind (Bedingungsvariable).
  * Lage und Position teilten sich einen Zaehler, deshalb schleppte die
    schnelle Lage immer die langsame Position mit. Jetzt zaehlt jedes fuer sich.
"""

import json
import socket
import sys
import threading
import time
import os
import shutil
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Ports. fs2ff schickt fest auf 49002 (DataSender.cs: private const int Port = 49002),
# FS2EFB laesst sich aber umstellen - darum ueber Umgebungsvariablen einstellbar, die
# das Bedienfenster setzt. 49003 ist fuer diese Bruecke frei gewaehlt: Darunter liegen
# die Seite und die Daten unter /events.
def _port(name, standard):
    try:
        p = int(os.environ.get(name, standard))
        return p if 1 <= p <= 65535 else standard
    except ValueError:
        return standard


UDP_PORT = _port("FS2FF_UDP_PORT", 49002)
HTTP_PORT = _port("FS2FF_HTTP_PORT", 49003)
MAX_DATAGRAMM = 65535   # groesstmoegliches UDP-Datagramm; kleiner wirft unter Windows 10040
HERZSCHLAG_S = 5.0      # Lebenszeichen, wenn laengere Zeit nichts Neues kommt

_cv = threading.Condition()
_latest_gps = None   # dict mit lon, lat, alt_m, track_deg, gs_mps
_latest_att = None   # dict mit heading_deg, pitch_deg, bank_deg
_seq_gps = 0         # eigener Zaehler je Art, damit die schnelle Lage nicht
_seq_att = 0         # auf die langsamere Position warten muss
_zaehler = {"xgps": 0, "xatt": 0, "xtraffic": 0, "unbekannt": 0, "fehler": 0}
# Eine Probe des zuletzt nicht verstandenen Pakets und des letzten Absenders. Ohne das
# meldet die Bruecke bei falschem Format dasselbe wie bei gar keinem Empfang - naemlich
# "0.0 Lage/s ... Fehler 0" -, und man sucht stundenlang an der falschen Stelle.
_probe_unbekannt = ""
_letzter_absender = ""
# Nebenher belauschte Ports: wo kommen Pakete an, wenn auf dem eigenen nichts liegt?
NEBENPORTS = [49002, 49004, 49005, 49006, 49007, 49008, 49010, 10110, 4353]
_neben = {}
_mitschrift = None   # offene Datei, wenn --mitschrift gesetzt ist
_mit_rest = 0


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


def udp_listener():
    global _latest_gps, _latest_att, _seq_gps, _seq_att, _mit_rest
    global _probe_unbekannt, _letzter_absender
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("0.0.0.0", UDP_PORT))
    print(f"[fs2ff-bridge] hoere auf UDP {UDP_PORT} ...")
    while True:
        # Auffangnetz um den ganzen Durchlauf: ein einzelnes krummes Datagramm
        # darf diesen Faden nie beenden, sonst friert die Anzeige stumm ein.
        try:
            data, _addr = sock.recvfrom(MAX_DATAGRAMM)
            _letzter_absender = _addr[0]
            text = data.decode("ascii", errors="ignore").strip()
            parts = text.split(",")
            if not parts or not parts[0]:
                continue
            head = parts[0]
            if head.startswith("XGPS"):
                g = _parse_xgps(parts)
                _zaehler["xgps"] += 1
                if g:
                    with _cv:
                        _latest_gps = g
                        _seq_gps += 1
                        _cv.notify_all()
            elif head.startswith("XATT"):
                a = _parse_xatt(parts)
                _zaehler["xatt"] += 1
                if a:
                    with _cv:
                        _latest_att = a
                        _seq_att += 1
                        _cv.notify_all()
            elif head.startswith("XTRAFFIC"):
                _zaehler["xtraffic"] += 1   # andere Flugzeuge, hier ohne Belang
                continue
            else:
                _zaehler["unbekannt"] += 1
                _probe_unbekannt = text[:60]
            if _mitschrift is not None and _mit_rest > 0 and not head.startswith("XTRAFFIC"):
                _mit_rest -= 1
                _mitschrift.write("%.3f %s\n" % (time.time(), text[:300]))
                _mitschrift.flush()
        except Exception as e:      # noqa: BLE001 - bewusst alles auffangen
            _zaehler["fehler"] += 1
            if _zaehler["fehler"] <= 5:
                print(f"[fs2ff-bridge] Datagramm uebersprungen: {e!r}")
            continue


# ---------------------------------------------------------------- Seite ausliefern
HERKUNFT = "https://alexott1977.github.io/vision3d"
# Ablageort fuer die geholte Seite. Als fertiges Programm liegt __file__ im
# Auspackordner, den Windows nach jedem Lauf loescht - der Zwischenspeicher waere
# dann jedes Mal leer und die Bruecke braeuchte immer wieder Internet. Darum in dem
# Fall neben das Programm legen.
if getattr(sys, "frozen", False):
    _ORT = os.path.dirname(os.path.abspath(sys.executable))
else:
    _ORT = os.path.dirname(os.path.abspath(__file__))
SPEICHER = os.path.join(_ORT, "seite-zwischenspeicher")
TYPEN = {".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
         ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
         ".png": "image/png", ".jpg": "image/jpeg", ".svg": "image/svg+xml",
         ".webmanifest": "application/manifest+json", ".ico": "image/x-icon",
         ".gz": "application/gzip", ".bin": "application/octet-stream"}


def _typ(pfad):
    for endung, t in TYPEN.items():
        if pfad.lower().endswith(endung):
            return t
    return "application/octet-stream"


def _anpassen(roh, pfad):
    """In der ausgelieferten Seite die fest eingetragene localhost-Adresse der Bruecke
    durch eine relative ersetzen. Die Seite kommt dann von derselben Adresse wie die
    Daten, und es ist gleich, ob sie auf dem PC, dem Handy oder einem Tablet geoeffnet
    wird. In der Fassung von GitHub bleibt alles, wie es ist - geaendert wird nur das,
    was diese Bruecke ausliefert."""
    if not pfad.endswith(".html") and not pfad.endswith(".js"):
        return roh
    try:
        text = roh.decode("utf-8")
    except UnicodeDecodeError:
        return roh
    vorher = text
    text = text.replace("'http://localhost:49003/events'", "'/events'")
    text = text.replace('"http://localhost:49003/events"', '"/events"')
    if text != vorher:
        print("[fs2ff-bridge] Bruecken-Adresse in der Seite auf diese Bruecke gesetzt.")
    return text.encode("utf-8")


def _vollstaendig(roh, pfad, erwartet):
    """Ist die geholte Datei ganz? Eine halbe Seite ist schlimmer als gar keine.

    Bricht die Leitung mitten im Laden ab, kam bisher die angefangene Datei in den
    Zwischenspeicher - und wurde von da an ausgeliefert, weil nur geprueft wurde, OB
    eine Datei da ist. Oben stand dann noch die Versionsnummer, aber das Ende des
    Skripts fehlte: Die Seite baute sich auf, und kein einziger Schalter tat etwas.
    Genau das ist am 29.12.2026 passiert, waehrend GitHub Pages gerade neu baute.
    """
    if erwartet and len(roh) != erwartet:
        return False, "%d von %d Byte angekommen" % (len(roh), erwartet)
    if pfad.endswith((".html", ".htm")):
        ende = roh[-600:].lower()
        if b"</html>" not in ende:
            return False, "die Seite hat kein Ende (</html> fehlt)"
    return True, ""


def hole_seite(pfad):
    """Seite aus dem Zwischenspeicher, sonst von GitHub holen und ablegen."""
    ziel = os.path.join(SPEICHER, pfad.lstrip("/").replace("/", os.sep))
    if os.path.isfile(ziel):
        with open(ziel, "rb") as f:
            return f.read(), _typ(pfad)
    req = urllib.request.Request(HERKUNFT + pfad, headers={"User-Agent": "fs2ff-bruecke/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        laenge = r.headers.get("Content-Length")
        erwartet = int(laenge) if laenge and laenge.isdigit() else 0
        roh = r.read()
    ganz, warum = _vollstaendig(roh, pfad, erwartet)
    if not ganz:
        # Nicht ablegen! Lieber beim naechsten Aufruf neu holen als dauerhaft
        # eine kaputte Seite ausliefern.
        print(f"[fs2ff-bridge] {pfad} kam unvollstaendig an ({warum}) - nicht abgelegt.")
        print("[fs2ff-bridge]   Seite im Browser neu laden, dann wird sie erneut geholt.")
        raise OSError(f"unvollstaendig geladen: {warum}")
    roh = _anpassen(roh, pfad)
    os.makedirs(os.path.dirname(ziel), exist_ok=True)
    with open(ziel, "wb") as f:
        f.write(roh)
    print(f"[fs2ff-bridge] {pfad} geholt und abgelegt ({len(roh) // 1024} kB).")
    return roh, _typ(pfad)


class SSEHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass  # ruhige Konsole; bei Bedarf fuer Fehlersuche auskommentieren

    def do_GET(self):
        pfad = self.path.split("?")[0]
        if pfad != "/events":
            self.seite_ausliefern(pfad)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        gesehen_gps, gesehen_att = -1, -1
        print("[fs2ff-bridge] Seite verbunden.")
        try:
            while True:
                with _cv:
                    # Warten, bis wirklich etwas Neues da ist - kein starres Raster
                    neu = _cv.wait_for(
                        lambda: _seq_gps != gesehen_gps or _seq_att != gesehen_att,
                        timeout=HERZSCHLAG_S)
                    gps, att = _latest_gps, _latest_att
                    g_seq, a_seq = _seq_gps, _seq_att
                if not neu:
                    self.wfile.write(b": ping\n\n")   # Lebenszeichen
                    self.wfile.flush()
                    continue
                teile = []
                if a_seq != gesehen_att and att:
                    teile.append("event: att\ndata: %s\n\n" % json.dumps(att))
                    gesehen_att = a_seq
                if g_seq != gesehen_gps and gps:
                    teile.append("event: gps\ndata: %s\n\n" % json.dumps(gps))
                    gesehen_gps = g_seq
                if teile:
                    self.wfile.write("".join(teile).encode("utf-8"))
                    self.wfile.flush()
        except OSError:
            # Der Browser hat die Verbindung geschlossen (Seite zu, Reiter im
            # Hintergrund, Neuverbindung). Das ist der Normalfall, kein Fehler.
            pass
        except Exception as e:      # noqa: BLE001
            print(f"[fs2ff-bridge] Verbindung beendet: {e!r}")
        finally:
            print("[fs2ff-bridge] Seite getrennt.")

    def finish(self):
        # Beim Trennen schrieb Python sonst eine Fehlerspur ins Fenster
        # (WinError 10053/10054). Das sieht wie ein Absturz aus, ist aber nur
        # der Browser, der die Verbindung beendet hat.
        try:
            super().finish()
        except OSError:
            pass

    def handle_one_request(self):
        try:
            super().handle_one_request()
        except OSError:
            self.close_connection = True

    def seite_ausliefern(self, pfad):
        """Die Webseite ueber dieselbe Adresse ausliefern wie die Daten.

        Der Grund ist nicht Bequemlichkeit, sondern eine Sperre im Browser: Eine Seite,
        die ueber https von GitHub kommt, darf keine Verbindung zu einer http-Adresse im
        Netz aufbauen (Mixed Content). Nur "localhost" ist davon ausgenommen - deshalb
        geht es auf dem Handy mit der APK, aber nicht auf einem Tablet nebenan. Kommen
        Seite UND Daten von dieser Bruecke, ist beides dieselbe Herkunft und die Sperre
        greift nicht.

        Geholt wird die Seite beim ersten Mal von GitHub und daneben abgelegt; danach
        geht es auch ohne Internet. Mit leerem Zwischenspeicher und ohne Internet kann
        nichts ausgeliefert werden - dann sagt die Bruecke das auch.
        """
        if pfad in ("/", ""):
            # Weiterleiten statt hier ausliefern: Die Seite verweist relativ auf
            # "vendor/leaflet/...". Unter "/" ausgeliefert suchte der Browser die Dateien
            # unter /vendor/... statt unter /cross-section/vendor/... - erst die
            # Weiterleitung setzt den richtigen Bezugspfad.
            self.send_response(302)
            self.send_header("Location", "/cross-section/index.html")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if pfad.endswith("/"):
            pfad += "index.html"
        if ".." in pfad or not pfad.startswith("/"):
            self.kurz(400, b"ungueltiger Pfad")
            return
        try:
            roh, typ = hole_seite(pfad)
        except Exception as e:
            self.kurz(502, ("Seite nicht verfuegbar: %s\n\nBeim ersten Start braucht die "
                            "Bruecke einmal Internet, um die Seite zu holen." % e).encode("utf-8"))
            return
        self.send_response(200)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(roh)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(roh)
        except OSError:
            pass

    def kurz(self, code, text):
        self.send_response(code)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(text)))
        self.end_headers()
        try:
            self.wfile.write(text)
        except OSError:
            pass

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "*")
        self.send_header("Content-Length", "0")
        self.end_headers()


def nebenhorcher():
    """Horcht nebenher auf den anderen ueblichen Ports.

    Sendet der Simulator auf einen Port, den die Bruecke nicht abhoert, meldete sie
    bisher nur "0.0 Lage/s" - dieselbe Zeile wie bei gar keinem Empfang. Hier wird
    mitgezaehlt, wo wirklich etwas ankommt, damit die Bruecke das selbst sagen kann.
    Sie sendet nichts und veraendert nichts.
    """
    lauscher = []
    for p in NEBENPORTS:
        if p == UDP_PORT:
            continue
        so = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        so.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            so.bind(("0.0.0.0", p))
            so.setblocking(False)
            lauscher.append((p, so))
        except OSError:
            so.close()   # belegt - dann eben nicht, das ist kein Fehler
    while lauscher:
        ruhig = True
        for p, so in lauscher:
            try:
                while True:
                    d, woher = so.recvfrom(2048)
                    ruhig = False
                    kopf = d[:60].decode("ascii", "replace").strip()
                    n, _, _ = _neben.get(p, (0, "", ""))
                    _neben[p] = (n + 1, woher[0], kopf)
            except (BlockingIOError, OSError):
                pass
        if ruhig:
            time.sleep(0.05)


def bericht():
    """Alle 10 s eine Zeile, damit man im Fenster sieht, dass Daten ankommen."""
    letzte = dict(_zaehler)
    while True:
        time.sleep(10)
        jetzt = dict(_zaehler)
        d_att = jetzt["xatt"] - letzte["xatt"]
        d_gps = jetzt["xgps"] - letzte["xgps"]
        with _cv:
            att = dict(_latest_att) if _latest_att else None
        lage = ""
        if att:
            lage = "  Lage: Kurs %.0f  Laengsneigung %.1f  Querneigung %.1f" % (
                att["heading_deg"], att["pitch_deg"], att["bank_deg"])
        print("[fs2ff-bridge] %4.1f Lage/s  %4.1f Pos/s  Fehler %d%s"
              % (d_att / 10.0, d_gps / 10.0, jetzt["fehler"], lage))

        # Solange Lagedaten fliessen, ist alles gut und es gibt nichts zu sagen.
        # Kommt nichts an, soll die Bruecke die Ursache nennen statt nur zu schweigen.
        if d_att == 0 and d_gps == 0:
            d_unb = jetzt["unbekannt"] - letzte["unbekannt"]
            if d_unb > 0:
                print("[fs2ff-bridge]   Es kommen %d Pakete auf %d an, aber nicht als "
                      "XGPS/XATT." % (d_unb, UDP_PORT))
                print("[fs2ff-bridge]   Zuletzt: %s" % (_probe_unbekannt or "(leer)"))
                print("[fs2ff-bridge]   In FS2EFB bei den Flugzeugdaten XGPS und XATT "
                      "anhaken - nur die enthalten die Fluglage.")
            elif _neben:
                for p, (n, woher, kopf) in sorted(_neben.items()):
                    art = ("XGPS/XATT - richtiges Format, falscher Port!"
                           if kopf[:4] in ("XATT", "XGPS") else "anderes Format")
                    print("[fs2ff-bridge]   Auf %d kommen %d Pakete von %s an [%s]"
                          % (p, n, woher, art))
                    print("[fs2ff-bridge]   Zuletzt: %s" % kopf)
                print("[fs2ff-bridge]   Entweder in FS2EFB auf Port %d senden, oder in "
                      "'Bruecke starten.bat'" % UDP_PORT)
                print("[fs2ff-bridge]   FS2FF_UDP_PORT auf den Port oben aendern.")
            else:
                print("[fs2ff-bridge]   Auf keinem der ueblichen Ports kommt etwas an. "
                      "Laeuft der FS2EFB-Client")
                print("[fs2ff-bridge]   auf dem Handy? Ohne ihn sendet FS2EFB gar nicht. "
                      "Zieladresse: Rundruf, etwa")
                print("[fs2ff-bridge]   192.168.x.255 auf Port %d - danach nicht 'Sync IP' "
                      "druecken." % UDP_PORT)
        letzte = jetzt


def speicher_leeren():
    """Beim Start den abgelegten Seitenstand wegwerfen, damit immer die neueste
    Fassung geholt wird.

    Nach einer Veroeffentlichung lieferte die Bruecke sonst weiter die alte Seite
    aus, und man suchte den Fehler in der App statt im Zwischenspeicher.

    Geloescht wird nur, wenn die Seite auch wirklich erreichbar ist. Sonst stuende
    man ohne Netz - im Hangar, im Flugzeug - mit gar keiner Seite da, und das waere
    schlimmer als eine Fassung zu alt.
    """
    if not os.path.isdir(SPEICHER):
        return
    try:
        req = urllib.request.Request(HERKUNFT + "/index.html", method="HEAD",
                                     headers={"User-Agent": "fs2ff-bruecke/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            if r.status != 200:
                raise OSError("HTTP %s" % r.status)
    except Exception as e:
        print("[fs2ff-bridge] Kein Zugriff auf %s (%s)." % (HERKUNFT, e))
        print("[fs2ff-bridge]   Der abgelegte Seitenstand bleibt - besser alt als gar keiner.")
        return
    try:
        shutil.rmtree(SPEICHER)
        print("[fs2ff-bridge] Zwischenspeicher geleert, die Seite wird neu geholt.")
    except Exception as e:
        print("[fs2ff-bridge] Zwischenspeicher liess sich nicht leeren: %r" % (e,))
        print("[fs2ff-bridge]   Ordner 'seite-zwischenspeicher' von Hand loeschen.")


def main():
    # Ausgaben sofort weiterreichen. Geht die Ausgabe nicht in ein Konsolenfenster,
    # sondern in eine Leitung - genau so startet das Bedienfenster die Bruecke -, dann
    # sammelt Python sie sonst blockweise, und das Protokollfenster bliebe minutenlang
    # leer. Man haelt das Programm dann fuer kaputt, obwohl es laeuft.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    global _mitschrift, _mit_rest
    if "--mitschrift" in sys.argv:
        _mitschrift = open("fs2ff-roh.txt", "w", encoding="utf-8")
        _mit_rest = 400
        print("[fs2ff-bridge] Mitschrift der ersten 400 Saetze nach fs2ff-roh.txt")
    speicher_leeren()
    threading.Thread(target=udp_listener, daemon=True).start()
    threading.Thread(target=nebenhorcher, daemon=True).start()
    threading.Thread(target=bericht, daemon=True).start()
    # An alle Schnittstellen binden, nicht nur an den eigenen Rechner: So kann auch ein
    # anderes Geraet im selben Netz die Seite nutzen - ein iPad etwa, auf dem sich die
    # Bruecken-APK nicht installieren laesst. Mit HOST=127.0.0.1 laesst es sich wieder
    # auf den eigenen Rechner beschraenken.
    host = os.environ.get("HOST", "0.0.0.0")
    httpd = ThreadingHTTPServer((host, HTTP_PORT), SSEHandler)
    httpd.daemon_threads = True
    print("[fs2ff-bridge] Bereit: X-Section mit 'Simulation' einschalten,")
    print("[fs2ff-bridge] waehrend MSFS mit fs2ff auf diesem Rechner laeuft.")
    print(f"[fs2ff-bridge] SSE unter http://localhost:{HTTP_PORT}/events - Strg+C zum Beenden.")
    if host == "0.0.0.0":
        try:
            eigene = socket.gethostbyname(socket.gethostname())
        except Exception:
            eigene = None
        if eigene:
            print(f"[fs2ff-bridge] Von anderen Geraeten im Netz: http://{eigene}:{HTTP_PORT}/events")
        print("[fs2ff-bridge] Hinweis: Der Port ist im ganzen Netz offen. Im fremden oder")
        print("[fs2ff-bridge] offenen WLAN besser mit HOST=127.0.0.1 starten.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
