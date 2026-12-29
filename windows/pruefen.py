# -*- coding: utf-8 -*-
"""Prueft die ganze Kette und schreibt einen Bericht zum Weiterschicken.

Statt einzelne Werte abzulesen und zu deuten, misst dieses Programm alles auf
einmal: ob die Bruecke antwortet, ob die Seite heil ist, auf welche Adresse sie
die Daten holt, und ob ueber die Verbindung wirklich Lagewerte eintreffen.

Es veraendert nichts. Die Bruecke muss dabei laufen.
"""
import json
import os
import socket
import sys
import time
import urllib.request

HTTP_PORT = int(os.environ.get("FS2FF_HTTP_PORT", "49003"))
BASIS = "http://127.0.0.1:%d" % HTTP_PORT


def zeile(name, wert):
    print("  %-34s %s" % (name + ":", wert))


def holen(pfad, zeit=20):
    req = urllib.request.Request(BASIS + pfad, headers={"User-Agent": "pruefen/1.0"})
    with urllib.request.urlopen(req, timeout=zeit) as r:
        return r.status, r.read()


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    print("")
    print("  ==== Pruefbericht fs2ff-Bruecke ====")
    print("")

    # 1. Antwortet die Bruecke ueberhaupt?
    try:
        code, roh = holen("/cross-section/index.html", 30)
    except Exception as e:
        zeile("Bruecke erreichbar", "NEIN - %r" % (e,))
        print("")
        print("  Die Bruecke antwortet nicht auf Port %d." % HTTP_PORT)
        print("  Laeuft 'Bruecke starten.bat'? Steht dort derselbe Port?")
        return
    zeile("Bruecke erreichbar", "ja, HTTP %s" % code)

    # 2. Ist die Seite heil?
    text = roh.decode("utf-8", "replace")
    zeile("Seite Groesse", "%d Byte (%d kB)" % (len(roh), len(roh) // 1024))
    heil = "</html>" in text[-800:].lower()
    zeile("Seite vollstaendig", "ja" if heil else "NEIN - das Ende fehlt!")

    import re
    try:
        _, roh_i = holen("/index.html", 30)
        # Nur die Fassungszeile der App, nicht irgendeine Bibliotheksversion:
        # sie hat die Form "v4.1 \u00b7 29.12.2026" mit dem Mittelpunkt dazwischen.
        v = re.search(r"v\d+\.\d+\s*\u00b7\s*[\d.]+", roh_i.decode("utf-8", "replace"))
        zeile("Fassung der App", v.group(0).strip() if v else "nicht gefunden")
    except Exception:
        zeile("Fassung der App", "Startseite nicht erreichbar")

    m = re.search(r"FS2FF_BRIDGE_URL\s*=\s*'([^']*)'", text)
    adr = m.group(1) if m else "nicht gefunden"
    zeile("Adresse fuer die Daten", adr)
    if adr != "/events":
        print("    ACHTUNG: Sollte '/events' sein. Die Bruecke hat die Seite nicht")
        print("    umgeschrieben - vermutlich liegt eine alte Fassung im Zwischenspeicher.")

    # 3. Liegt etwas im Zwischenspeicher, und wie alt ist es?
    hier = os.path.dirname(os.path.abspath(__file__))
    sp = ""
    for kandidat in (os.path.join(hier, "seite-zwischenspeicher"),
                     os.path.join(hier, "..", "web", "seite-zwischenspeicher")):
        if os.path.isdir(kandidat):
            sp = kandidat
            break
    if sp:
        n, summe, aeltest = 0, 0, None
        for w, _, dateien in os.walk(sp):
            for d in dateien:
                p = os.path.join(w, d)
                n += 1
                summe += os.path.getsize(p)
                mt = os.path.getmtime(p)
                aeltest = mt if aeltest is None else min(aeltest, mt)
        alter = (time.time() - aeltest) / 3600 if aeltest else 0
        zeile("Zwischenspeicher", "%d Dateien, %d kB, aelteste vor %.1f h"
              % (n, summe // 1024, alter))
    else:
        zeile("Zwischenspeicher", "leer (wird neu geholt)")

    # 4. Kommen ueber die Verbindung wirklich Lagewerte?
    print("")
    print("  Lausche 10 s an der Datenverbindung ...")
    att = gps = 0
    letzte = ""
    try:
        req = urllib.request.Request(BASIS + "/events", headers={"Accept": "text/event-stream"})
        with urllib.request.urlopen(req, timeout=12) as r:
            ende = time.time() + 10
            art = ""
            while time.time() < ende:
                roh_z = r.readline()
                if not roh_z:
                    break
                z = roh_z.decode("utf-8", "replace").strip()
                if z.startswith("event:"):
                    art = z[6:].strip()
                elif z.startswith("data:"):
                    if art == "att":
                        att += 1
                        letzte = z[5:].strip()[:70]
                    elif art == "gps":
                        gps += 1
    except socket.timeout:
        pass          # nichts gekommen - das ist keine Stoerung, sondern das Ergebnis
    except Exception as e:
        if "timed out" in str(e).lower():
            pass
        else:
            zeile("Datenverbindung", "FEHLER - %r" % (e,))
    zeile("Datenverbindung", "steht" if att or gps else "steht, aber still")
    zeile("Lagewerte in 10 s", "%d  (%.1f je Sekunde)" % (att, att / 10.0))
    zeile("Positionswerte in 10 s", "%d" % gps)
    if letzte:
        zeile("zuletzt", letzte)

    # 5. Urteil
    print("")
    print("  ==== Ergebnis ====")
    if not heil:
        print("  Die abgelegte Seite ist unvollstaendig. Ordner")
        print("  'seite-zwischenspeicher' loeschen und die Bruecke neu starten.")
    elif att == 0:
        print("  Die Seite ist in Ordnung, aber es kommen keine Lagewerte an.")
        print("  Die Bruecke bekommt also nichts von FS2EFB/fs2ff - im")
        print("  Brueckenfenster steht, woran es liegt.")
    else:
        print("  Kette in Ordnung: Seite heil, %0.1f Lagewerte je Sekunde." % (att / 10.0))
        print("  Zeigt die App trotzdem nichts, liegt es am Browser oder an")
        print("  der Einstellung in der App selbst (Route gesetzt? Haken gesetzt?).")
    print("")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
    print("  Fenster schliessen oder Eingabetaste druecken.")
    try:
        input()
    except Exception:
        pass
