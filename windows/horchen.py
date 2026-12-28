# -*- coding: utf-8 -*-
"""Zeigt, auf welchem Port Datenpakete ankommen.

Wenn die Bruecke "0.0 Lage/s" meldet, kommt gar nichts an. Dann ist die Frage:
Sendet der Simulator ueberhaupt, und wohin? Dieses Programm lauscht auf allen
Ports, die fs2ff und FS2EFB ueblicherweise verwenden, und zeigt jedes Paket mit
Port, Absender und Inhalt. Es veraendert nichts und sendet nichts.

Die Bruecke muss dafuer beendet sein - sie belegt sonst Port 49002.
"""
import socket
import sys
import time

PORTS = [49002, 49004, 49005, 49006, 49007, 49008, 49010, 10110, 4353]


def main():
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass

    lauscher = []
    for p in PORTS:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            s.bind(("0.0.0.0", p))
            s.setblocking(False)
            lauscher.append((p, s))
        except OSError as e:
            print("  Port %-6d belegt oder gesperrt (%s)" % (p, e.strerror or e))

    if not lauscher:
        print("")
        print("  Kein einziger Port liess sich oeffnen. Laeuft die Bruecke noch?")
        print("  Bitte erst das Brueckenfenster schliessen, dann hier neu starten.")
        return

    print("")
    print("  Lausche auf: " + ", ".join(str(p) for p, _ in lauscher))
    print("  Jetzt im Simulator bewegen. Zum Beenden dieses Fenster schliessen.")
    print("")

    gezaehlt = {}
    zuletzt = {}   # je Absender der zuletzt gesehene Inhalt
    start = time.time()
    letzte = start
    while True:
        etwas = False
        for p, s in lauscher:
            try:
                while True:
                    daten, woher = s.recvfrom(4096)
                    etwas = True
                    schluessel = (p, woher[0])
                    neu = schluessel not in gezaehlt
                    gezaehlt[schluessel] = gezaehlt.get(schluessel, 0) + 1
                    text = daten[:60].decode("ascii", "replace").strip()
                    zuletzt[schluessel] = (text, len(daten))
                    if neu:
                        print("  TREFFER  Port %-6d von %-15s  %s" % (p, woher[0], text))
            except BlockingIOError:
                pass
            except OSError:
                pass
        jetzt = time.time()
        if jetzt - letzte >= 5:
            letzte = jetzt
            lauf = int(jetzt - start)
            if gezaehlt:
                # Den Inhalt bei jeder Zusammenfassung mitschreiben, nicht nur einmal beim
                # ersten Paket. Die TREFFER-Zeile scrollt sonst weg und man sieht hinterher
                # nur noch Zahlen - genau daran hing die Fehlersuche am 29.12.2026 fest.
                for k, n in sorted(gezaehlt.items()):
                    text, roh = zuletzt.get(k, ("", 0))
                    kennung = ("XATT/XGPS - die Bruecke versteht das"
                               if text[:4] in ("XATT", "XGPS")
                               else "kein XATT/XGPS - anderes Format")
                    print("  nach %3ds  Port %-6d von %-15s %6d Pakete, %3d Byte  [%s]"
                          % (lauf, k[0], k[1], n, roh, kennung))
                    print("             zuletzt: %s" % text)
            else:
                print("  nach %3ds  noch kein einziges Paket auf irgendeinem Port" % lauf)
        if not etwas:
            time.sleep(0.02)


if __name__ == "__main__":
    main()
