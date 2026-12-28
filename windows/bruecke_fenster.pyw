#!/usr/bin/env python3
"""Bedienfenster fuer die fs2ff-Bruecke auf dem PC.

Startet und stoppt die Bruecke, zeigt die Adresse, unter der Handy oder Tablet die
Seite oeffnen, und richtet beim ersten Mal die Firewall-Freigaben ein. Die Bruecke
selbst liegt in fs2ff-bridge.py und laeuft als eigener Vorgang - so laesst sie sich
sauber beenden, auch wenn sie haengt.

Ohne Zusatzpakete: nur Tkinter, das zu Python gehoert.
"""
import os
import queue
import socket
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext

UDP_PORT = 49002
HTTP_PORT = 49003
REGEL_UDP = "fs2ff-Bruecke UDP %d" % UDP_PORT
REGEL_TCP = "fs2ff-Bruecke TCP %d" % HTTP_PORT

# Als fertiges Programm (PyInstaller) liegen die Dateien in einem Auspackordner, und
# sys.executable ist das Programm selbst - es gibt kein python.exe, das die Bruecke
# starten koennte. Darum ruft sich das Programm dann mit "--bruecke" selbst auf und
# fuehrt in diesem Zweig die Bruecke statt des Fensters aus.
GEBUENDELT = getattr(sys, "frozen", False)
HIER = os.path.dirname(os.path.abspath(sys.executable if GEBUENDELT else __file__))
BASIS = getattr(sys, "_MEIPASS", HIER)
BRUECKE = (os.path.join(BASIS, "fs2ff-bridge.py") if GEBUENDELT
           else os.path.normpath(os.path.join(HIER, "..", "web", "fs2ff-bridge.py")))


def bruecke_starten_als_vorgang():
    """Den Startbefehl fuer die Bruecke liefern - gebuendelt anders als im Quelltext."""
    if GEBUENDELT:
        return [sys.executable, "--bruecke"]
    return [sys.executable, "-X", "utf8", BRUECKE]


def eigene_adresse():
    """Die Adresse, unter der andere Geraete diesen PC erreichen. Ueber einen
    UDP-Socket ans Netz - der verschickt nichts, verraet aber die Schnittstelle,
    die Windows fuer den Weg nach draussen nehmen wuerde."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        try:
            return socket.gethostbyname(socket.gethostname())
        except Exception:
            return "127.0.0.1"


def regel_da(name):
    try:
        r = subprocess.run(["netsh", "advfirewall", "firewall", "show", "rule", "name=" + name],
                           capture_output=True, text=True, timeout=15,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return r.returncode == 0 and "---" in r.stdout
    except Exception:
        return False


def regeln_anlegen():
    """Beide Freigaben anlegen. Das braucht Verwalterrechte, darum ueber ShellExecute
    mit 'runas' - Windows fragt dann selbst nach. Wir legen nur diese zwei Regeln an
    und fassen sonst nichts an."""
    befehl = (
        'netsh advfirewall firewall delete rule name="%s" >nul 2>&1 & '
        'netsh advfirewall firewall add rule name="%s" dir=in action=allow '
        'protocol=UDP localport=%d profile=private,domain & '
        'netsh advfirewall firewall delete rule name="%s" >nul 2>&1 & '
        'netsh advfirewall firewall add rule name="%s" dir=in action=allow '
        'protocol=TCP localport=%d profile=private,domain'
        % (REGEL_UDP, REGEL_UDP, UDP_PORT, REGEL_TCP, REGEL_TCP, HTTP_PORT))
    import ctypes
    r = ctypes.windll.shell32.ShellExecuteW(None, "runas", "cmd.exe", "/c " + befehl, None, 0)
    return int(r) > 32          # <=32 heisst: abgelehnt oder fehlgeschlagen


class Fenster:
    def __init__(self, wurzel):
        self.wurzel = wurzel
        self.vorgang = None
        self.zeilen = queue.Queue()
        wurzel.title("fs2ff-Brücke")
        wurzel.geometry("640x460")
        wurzel.minsize(560, 400)

        kopf = tk.Frame(wurzel, padx=12, pady=10)
        kopf.pack(fill="x")
        self.lampe = tk.Label(kopf, text="●", font=("Segoe UI", 16), fg="#999")
        self.lampe.pack(side="left")
        self.stand = tk.Label(kopf, text="Gestoppt", font=("Segoe UI", 11, "bold"))
        self.stand.pack(side="left", padx=(6, 0))
        self.knopf = tk.Button(kopf, text="Starten", width=12, command=self.umschalten)
        self.knopf.pack(side="right")

        adr = tk.LabelFrame(wurzel, text="  Am Handy oder Tablet diese Adresse öffnen  ",
                            padx=12, pady=10)
        adr.pack(fill="x", padx=12)
        self.adresse = tk.Entry(adr, font=("Consolas", 12), readonlybackground="#f4f4f4",
                                relief="flat", state="readonly")
        self.adresse.pack(side="left", fill="x", expand=True)
        tk.Button(adr, text="Kopieren", command=self.kopieren).pack(side="left", padx=(8, 0))

        tk.Label(wurzel, justify="left", fg="#555", padx=12, pady=6, anchor="w",
                 text="Das Gerät muss im selben WLAN sein. Beim ersten Start braucht die "
                      "Brücke einmal\nInternet, um die Seite zu holen; danach läuft sie "
                      "auch ohne.").pack(fill="x")

        self.log = scrolledtext.ScrolledText(wurzel, height=12, font=("Consolas", 9),
                                             bg="#101418", fg="#d8e2ec", relief="flat")
        self.log.pack(fill="both", expand=True, padx=12, pady=(0, 12))

        self.adresse_setzen()
        wurzel.protocol("WM_DELETE_WINDOW", self.schliessen)
        self.wurzel.after(150, self.leeren)
        self.wurzel.after(400, self.firewall_pruefen)

    def adresse_setzen(self):
        self.adresse.config(state="normal")
        self.adresse.delete(0, "end")
        self.adresse.insert(0, "http://%s:%d/" % (eigene_adresse(), HTTP_PORT))
        self.adresse.config(state="readonly")

    def kopieren(self):
        self.wurzel.clipboard_clear()
        self.wurzel.clipboard_append(self.adresse.get())
        self.sagen("Adresse in die Zwischenablage gelegt.")

    def sagen(self, text):
        self.log.insert("end", text.rstrip() + "\n")
        self.log.see("end")

    def firewall_pruefen(self):
        fehlt = [n for n in (REGEL_UDP, REGEL_TCP) if not regel_da(n)]
        if not fehlt:
            self.sagen("Firewall-Freigaben sind vorhanden.")
            return
        self.sagen("Firewall-Freigaben fehlen: " + ", ".join(fehlt))
        if not messagebox.askyesno(
                "Firewall freigeben",
                "Damit Handy und Tablet die Brücke erreichen, müssen zwei Ports "
                "eingehend offen sein:\n\n"
                "  UDP %d  – die Daten von fs2ff oder FS2EFB\n"
                "  TCP %d  – Seite und Daten für das Gerät\n\n"
                "Freigegeben wird nur für private Netze und Domänennetze, nicht für "
                "öffentliche WLANs.\n\nWindows fragt gleich nach Administratorrechten. "
                "Jetzt einrichten?" % (UDP_PORT, HTTP_PORT)):
            self.sagen("Übersprungen. Ohne Freigabe erreicht nur dieser PC die Brücke.")
            return
        if regeln_anlegen():
            self.wurzel.after(2500, self.firewall_nachsehen)
        else:
            self.sagen("Abgelehnt oder fehlgeschlagen - die Freigaben wurden nicht angelegt.")

    def firewall_nachsehen(self):
        fehlt = [n for n in (REGEL_UDP, REGEL_TCP) if not regel_da(n)]
        self.sagen("Freigaben angelegt." if not fehlt else "Fehlt weiterhin: " + ", ".join(fehlt))

    def umschalten(self):
        self.stoppen() if self.vorgang else self.starten()

    def starten(self):
        if not os.path.isfile(BRUECKE):
            messagebox.showerror("Brücke fehlt", "Nicht gefunden:\n" + BRUECKE)
            return
        self.log.delete("1.0", "end")
        try:
            self.vorgang = subprocess.Popen(
                bruecke_starten_als_vorgang(),
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", bufsize=1,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        except Exception as e:
            messagebox.showerror("Start fehlgeschlagen", str(e))
            return
        threading.Thread(target=self.mitlesen, daemon=True).start()
        self.lampe.config(fg="#2ecc71")
        self.stand.config(text="Läuft")
        self.knopf.config(text="Stoppen")
        self.adresse_setzen()

    def mitlesen(self):
        p = self.vorgang
        try:
            for zeile in p.stdout:
                self.zeilen.put(zeile)
        except Exception:
            pass
        self.zeilen.put("__ENDE__")

    def leeren(self):
        while True:
            try:
                z = self.zeilen.get_nowait()
            except queue.Empty:
                break
            if z == "__ENDE__":
                if self.vorgang:
                    self.sagen("Brücke beendet.")
                    self.vorgang = None
                    self.lampe.config(fg="#999")
                    self.stand.config(text="Gestoppt")
                    self.knopf.config(text="Starten")
            else:
                self.sagen(z)
        self.wurzel.after(150, self.leeren)

    def stoppen(self):
        p, self.vorgang = self.vorgang, None
        if not p:
            return
        try:
            p.terminate()
            p.wait(timeout=5)
        except Exception:
            try:
                p.kill()
            except Exception:
                pass
        self.lampe.config(fg="#999")
        self.stand.config(text="Gestoppt")
        self.knopf.config(text="Starten")
        self.sagen("Brücke gestoppt.")

    def schliessen(self):
        self.stoppen()
        self.wurzel.destroy()


def bruecke_ausfuehren():
    """Die Bruecke in diesem Vorgang laufen lassen (Zweig --bruecke im fertigen
    Programm). Geladen wird die mitgelieferte fs2ff-bridge.py ueber ihren Pfad.

    Zwei Fallstricke des fertigen Programms sind hier abgefangen: Ohne Konsolenfenster
    kann sys.stdout leer sein - dann bringt schon das erste print die Bruecke um.
    Und stirbt sie, sieht man ohne Fenster nicht, woran. Darum ein Ersatzausgabekanal
    und eine Fehlerdatei neben dem Programm."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = sys.stdout
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location("fs2ff_bridge", BRUECKE)
        modul = importlib.util.module_from_spec(spec)
        sys.modules["fs2ff_bridge"] = modul
        spec.loader.exec_module(modul)
        modul.main()
    except BaseException:
        import traceback
        try:
            with open(os.path.join(HIER, "bruecke-fehler.txt"), "w", encoding="utf-8") as f:
                traceback.print_exc(file=f)
        except Exception:
            pass
        raise


if __name__ == "__main__":
    if "--bruecke" in sys.argv:
        bruecke_ausfuehren()
    else:
        w = tk.Tk()
        Fenster(w)
        w.mainloop()
