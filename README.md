# Querschnitt Offline (v0.5)

Offline-fähige PWA für vertikale Wetterquerschnitte entlang einer Route im Alpenraum.

- **Karte:** Route, Wegpunkte und Flugplätze. Basiskarte wählbar: topografisch (OpenTopoMap, Standard) oder Luftfahrtkarte (openAIP). Die Luftfahrtkarte braucht einen eigenen openAIP-Schlüssel, den du oben einträgst. Er wird nur im Browser gespeichert und steht nicht im Repo.
- **Route:** ICAO-Codes (z. B. `EDMG LIPB`) und Wegpunkte als Koordinaten (z. B. `47.52N,11.20E`, auch ohne Buchstaben als `47.52,11.20`). Ein Klick auf „Auf Karte tippen“ setzt einen Wegpunkt. Tippen auf eine Route-Pille entfernt den Punkt. Klick auf einen Flugplatz hängt ihn an.
- **Flugzeit:** TAS einstellbar. Die Bodengeschwindigkeit berücksichtigt den Wind auf der Plan-Höhe, pro Wegpunkt stehen Strecke und Flugzeit.
- **Flugkategorie:** farbige Leiste unter dem Profil (VFR, MVFR, IFR, LIFR). Das ist eine Schätzung aus der Modell-Wolkenbasis über Gelände, ohne Sichtweite.
- **Legende:** ein-/ausklappbar über dem Profil, passend zur gewählten Ebene.
- **Wetter:** DWD ICON-D2 (2,2 km), Pakete werden per GitHub Actions alle 6 h neu gebaut.
- **Offline:** Das Datenpaket wird im Browser gespeichert (IndexedDB). Die App-Oberfläche liegt im Service-Worker-Cache. Die Karte braucht Internet, die Kacheln werden nicht offline gespeichert.
- **GPS:** Position als Marker auf Karte und Profil, mit Abstand zur Route, Anteil der Strecke und Höhe über Gelände (wenn das Gerät eine Höhe liefert).
- **Plan-Höhe:** Gestrichelte Linie im Profil. Rote Punkte zeigen, wo das Gelände weniger als 1000 ft darunter liegt.
- **Wolken:** aus der relativen Feuchte auf den Druckflächen (ab 80 %) als weiches Wolkenfeld gezeichnet. Basis (gestrichelt) und Flugkategorie kommen aus derselben Rechnung. Zusätzlich zeigt die App die Konvektionswolken des Modells. Das Datenpaket hat nur acht Druckflächen, deshalb ist das Bild gröber als bei einem vollen Wolkenmodell.
- **Gipfelhöhen** stehen im Profil an den Gipfeln.
- **Motorflug-Ebenen:** Wind (mit Wind entlang der Strecke), Feuchte/Wolken, Vereisungs-Indikator, Windscherung.
- **Segelflug-Ebenen:** Vertikalwind in m/s (Steigen/Sinken, bis ca. 6,4 km MSL), Wind, Feuchte. Dazu Wolkenbasis und -obergrenze aus ICON-D2 sowie die Bewölkung an den Wegpunkten.
- **Gleitschirm-Ebenen:** Hangaufwind (Schätzung aus Wind und Hangneigung, nur bis 1000 m über Gelände), Thermik (wie Segelflug), Wind. Die Hangneigung kommt aus den ICON-D2-Geländehöhen auf einem feinen Gitter (0,025°, ca. 2,8 km).

## Aufbau

```
pipeline/build_pack.py     lädt ICON-D2 vom DWD, dekodiert GRIB2, schreibt das Paket
pipeline/requirements.txt  Python-Abhängigkeiten
web/index.html             die PWA: Oberfläche und App-Logik in einer Datei
web/sw.js                  Service Worker (Offline-Shell)
web/vendor/leaflet/        Kartenbibliothek Leaflet 1.9.4 (BSD-2-Clause, Lizenz liegt bei)
web/data/                  wird vom Build erzeugt (nicht im Repo)
.github/workflows/         Cron-Job: Paket bauen und auf GitHub Pages veröffentlichen
```

## Einrichtung auf GitHub (einmalig, von dir)

1. Ein **öffentliches** Repository anlegen. GitHub Pages ist im Gratis-Plan nur für öffentliche Repos verfügbar.
2. Den Code hochladen (siehe unten).
3. Im Repo unter **Settings → Pages → Build and deployment → Source** den Wert **GitHub Actions** wählen.
4. Im Tab **Actions** den Workflow „Datenpaket bauen und veröffentlichen“ einmal manuell starten (**Run workflow**).
5. Danach ist die App unter `https://<dein-name>.github.io/<repo>/` erreichbar. Auf dem Handy: im Browser öffnen und zum Home-Bildschirm hinzufügen.

Hochladen aus diesem Ordner, PowerShell:

```powershell
git init -b main
git add .
git commit -m "Erste Version Querschnitt Offline"
git remote add origin https://github.com/<dein-name>/<repo>.git
git push -u origin main
```

## Lokal testen

Voraussetzung: Python 3.12. Der Build braucht eine Internetverbindung zum DWD.

```powershell
cd pipeline
pip install -r requirements.txt
python build_pack.py --out ..\web\data
cd ..\web
python -m http.server 8000
```

Dann `http://localhost:8000` öffnen. Schnelltest mit weniger Daten: `--steps 0,3 --levels 85000,70000`.

## Bekannte Grenzen (v0.1)

- **Gitterauflösung:** 0,1° (ca. 11 km) statt 2,2 km. Das hält das Paket bei ca. 3,4 MB. Mit `--step-deg 0.05` ist es etwa viermal so groß. Feinere Auflösung ist der nächste Schritt, z. B. per Kacheln entlang der Route.
- **Höhen:** Druckflächen werden mit der Standardatmosphäre in Höhen umgerechnet, nicht mit dem Modell-Geopotential. Die Abweichung ist bei großen Druckabweichungen spürbar. Für Planung ausreichend, für Gipfel-nahe Werte nicht.
- **Ebenen sind Proxys:** Wolken aus relativer Feuchte, Vereisung aus Temperatur und Feuchte, Turbulenz aus Scherung. Keine validierten Vorhersagen.
- **Segelflug-Grenzen:** Der Vertikalwind liegt nur auf Modellebenen vor und wird auf Höhen über MSL umgerechnet. Über ca. 6,4 km MSL gibt es keine Werte. Thermik-Bläschen unter ca. 2 km Gitterweite sind im Modell nur angedeutet. Es gibt keine Thermikstärke-Prognose (w*) und keinen Hangaufwind-Layer.
- **Hangaufwind-Grenzen:** Hangneigung aus ICON-D2 (2,2 km Modell) glättet Gipfel und schmale Kämme. Die Schätzung beschreibt Hänge im Maßstab von einigen Kilometern, nicht einzelne Gipfel. Der Wind stammt aus den Druckflächen 850 hPa und 700 hPa. Bei Hängen unter ca. 1500 m MSL liefert das Modell eher den Wind über der Ebene.
- **Nicht enthalten:** Luftraum (Datenquelle und Lizenz noch zu klären), Startplätze.
- **Datenmenge:** Ein Paket ist ca. 5,9 MB, dazu kommen rund 450 DWD-Dateien pro Lauf im Build (ca. 4 Minuten).
- **Karte:** OpenTopoMap verlangt eine faire Nutzung. Bei sehr vielen Aufrufen sollte man auf eine eigene Kachelquelle wechseln. Die Kacheln werden nicht offline gespeichert.
- **Gelände-Lizenz:** Die Karte nennt OpenStreetMap und SRTM (CC-BY-SA). Diese Angabe muss in der App stehen bleiben.
- **openAIP:** Die Kachel-Adresse `https://api.tiles.openaip.net/api/data/openaip/{z}/{x}/{y}.png?apiKey=…` stammt aus Community-Quellen. Die offizielle Dokumentation war nicht lesbar. Die Adresse liefert mit einem gültigen Schlüssel Bilder (geprüft am Server, Stand v0.6). Die Ebene liegt über der Topo-Karte, weil die openAIP-Kacheln nur Symbole und Lufträume zeigen. Der Schlüssel steht in der Adresse, also sichtbar in den Browser-Anfragen. Die Daten sind CC BY-NC 4.0, also nicht kommerziell. Für eine kommerzielle Nutzung braucht es eine andere Lizenz.
- **Niederschlag:** nicht im Datenpaket. Der Build holt ihn bisher nicht.
- **Flugkategorie:** nur geschätzt aus Wolkenbasis und Bedeckung. Sicht und Nebel sind nicht berücksichtigt.
- **GPS im Test:** Die Anzeige wurde mit simulierten Positionen geprüft. Ein echter GPS-Test am Gerät steht noch aus.
- **Keine offizielle Quelle:** Die App ersetzt kein amtliches Briefing und keine NOTAM-Prüfung.
- **iOS:** GPS funktioniert nur bei geöffneter App. iOS kann Speicher von Web-Apps löschen, wenn er knapp wird.
