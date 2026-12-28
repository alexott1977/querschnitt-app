#!/usr/bin/env python3
"""Bedienfenster fuer die fs2ff-Bruecke auf dem PC.

Startet und stoppt die Bruecke, zeigt die Adresse, unter der Handy oder Tablet die
Seite oeffnen, und richtet beim ersten Mal die Firewall-Freigaben ein. Die Bruecke
selbst liegt in fs2ff-bridge.py und laeuft als eigener Vorgang - so laesst sie sich
sauber beenden, auch wenn sie haengt.

Ohne Zusatzpakete: nur Tkinter, das zu Python gehoert.
"""
import os
import json
import queue
import socket
import subprocess
import sys
import threading
import tkinter as tk
from tkinter import messagebox, scrolledtext

# Standardports. fs2ff schickt fest auf 49002, FS2EFB laesst sich umstellen - darum
# sind beide im Fenster aenderbar und werden neben dem Programm gemerkt.
STD_UDP = 49002
STD_HTTP = 49003


def regelname(art, port):
    return "fs2ff-Bruecke %s %d" % (art, port)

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


def einstellungen_datei():
    return os.path.join(HIER, "bruecke-einstellungen.json")


def einstellungen_lesen():
    try:
        with open(einstellungen_datei(), encoding="utf-8") as f:
            d = json.load(f)
        return int(d.get("udp", STD_UDP)), int(d.get("http", STD_HTTP))
    except Exception:
        return STD_UDP, STD_HTTP


def einstellungen_schreiben(udp, http):
    try:
        with open(einstellungen_datei(), "w", encoding="utf-8") as f:
            json.dump({"udp": udp, "http": http}, f)
    except Exception:
        pass


def regeln_anlegen(udp_port, http_port):
    """Beide Freigaben anlegen. Das braucht Verwalterrechte, darum ueber ShellExecute
    mit 'runas' - Windows fragt dann selbst nach. Wir legen nur diese zwei Regeln an
    und fassen sonst nichts an."""
    ru, rt = regelname("UDP", udp_port), regelname("TCP", http_port)
    befehl = (
        'netsh advfirewall firewall delete rule name="%s" >nul 2>&1 & '
        'netsh advfirewall firewall add rule name="%s" dir=in action=allow '
        'protocol=UDP localport=%d profile=private,domain & '
        'netsh advfirewall firewall delete rule name="%s" >nul 2>&1 & '
        'netsh advfirewall firewall add rule name="%s" dir=in action=allow '
        'protocol=TCP localport=%d profile=private,domain'
        % (ru, ru, udp_port, rt, rt, http_port))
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

        p_udp, p_http = einstellungen_lesen()
        self.v_udp, self.v_http = tk.StringVar(value=str(p_udp)), tk.StringVar(value=str(p_http))
        ports = tk.LabelFrame(wurzel, text="  Ports  ", padx=12, pady=8)
        ports.pack(fill="x", padx=12, pady=(0, 8))
        tk.Label(ports, text="Daten herein (UDP) – muss zu fs2ff bzw. FS2EFB passen:"
                 ).grid(row=0, column=0, sticky="w")
        self.f_udp = tk.Spinbox(ports, from_=1, to=65535, width=8, textvariable=self.v_udp)
        self.f_udp.grid(row=0, column=1, padx=(8, 0))
        tk.Label(ports, text="Seite und Daten hinaus (TCP) – diese Adresse öffnest du:"
                 ).grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.f_http = tk.Spinbox(ports, from_=1, to=65535, width=8, textvariable=self.v_http)
        self.f_http.grid(row=1, column=1, padx=(8, 0), pady=(4, 0))
        ports.columnconfigure(0, weight=1)
        for v in (self.v_udp, self.v_http):
            v.trace_add("write", lambda *_: self.adresse_setzen())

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
        self.adresse.insert(0, "http://%s:%s/" % (eigene_adresse(), self.v_http.get().strip() or STD_HTTP))
        self.adresse.config(state="readonly")

    def ports(self):
        """Die eingestellten Ports, auf Gueltigkeit geprueft. Unsinn faellt auf den
        Standard zurueck, damit ein Tippfehler nicht den Start verhindert."""
        werte = []
        for v, std in ((self.v_udp, STD_UDP), (self.v_http, STD_HTTP)):
            try:
                p = int(v.get().strip())
                werte.append(p if 1 <= p <= 65535 else std)
            except ValueError:
                werte.append(std)
        return werte[0], werte[1]

    def kopieren(self):
        self.wurzel.clipboard_clear()
        self.wurzel.clipboard_append(self.adresse.get())
        self.sagen("Adresse in die Zwischenablage gelegt.")

    def sagen(self, text):
        self.log.insert("end", text.rstrip() + "\n")
        self.log.see("end")

    def firewall_pruefen(self):
        udp, http = self.ports()
        namen = (regelname("UDP", udp), regelname("TCP", http))
        fehlt = [n for n in namen if not regel_da(n)]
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
                "Jetzt einrichten?" % (udp, http)):
            self.sagen("Übersprungen. Ohne Freigabe erreicht nur dieser PC die Brücke.")
            return
        if regeln_anlegen(udp, http):
            self.wurzel.after(2500, self.firewall_nachsehen)
        else:
            self.sagen("Abgelehnt oder fehlgeschlagen - die Freigaben wurden nicht angelegt.")

    def firewall_nachsehen(self):
        udp, http = self.ports()
        fehlt = [n for n in (regelname("UDP", udp), regelname("TCP", http)) if not regel_da(n)]
        self.sagen("Freigaben angelegt." if not fehlt else "Fehlt weiterhin: " + ", ".join(fehlt))

    def umschalten(self):
        self.stoppen() if self.vorgang else self.starten()

    def starten(self):
        if not os.path.isfile(BRUECKE):
            messagebox.showerror("Brücke fehlt", "Nicht gefunden:\n" + BRUECKE)
            return
        self.log.delete("1.0", "end")
        udp, http = self.ports()
        self.v_udp.set(str(udp))
        self.v_http.set(str(http))
        einstellungen_schreiben(udp, http)
        # Die Ports gehen als Umgebungsvariablen an die Bruecke - so bleibt sie ein
        # eigener Vorgang und laesst sich sauber beenden.
        umgebung = dict(os.environ, FS2FF_UDP_PORT=str(udp), FS2FF_HTTP_PORT=str(http))
        self.sagen("Starte: Daten herein auf UDP %d, Seite und Daten hinaus auf TCP %d."
                   % (udp, http))
        try:
            self.vorgang = subprocess.Popen(
                bruecke_starten_als_vorgang(), env=umgebung,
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
        self.felder_sperren(True)
        self.adresse_setzen()
        self.firewall_pruefen()

    def felder_sperren(self, zu):
        """Waehrend die Bruecke laeuft, duerfen die Ports nicht verstellt werden -
        sonst zeigte das Fenster eine Adresse an, unter der nichts antwortet."""
        for f in (self.f_udp, self.f_http):
            f.config(state="disabled" if zu else "normal")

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
                    self.felder_sperren(False)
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
        self.felder_sperren(False)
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
