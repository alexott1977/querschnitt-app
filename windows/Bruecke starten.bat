@echo off
rem Startet die fs2ff-Bruecke. Alles, was dieses Fenster tut, steht hier lesbar
rem drin - es gibt kein gepacktes Programm, das ein Pruefprogramm beanstanden
rem koennte. Zum Beenden einfach dieses Fenster schliessen.
title fs2ff-Bruecke
cd /d "%~dp0"

rem Ports. Muessen zu fs2ff bzw. FS2EFB passen. Herein ist der NMEA-Port, auf
rem dem der Simulator sendet; hinaus ist der Port, den du am Handy oeffnest.
set FS2FF_UDP_PORT=49002
set FS2FF_HTTP_PORT=49003

rem Python suchen. Erst der offizielle Starter "py", dann "python".
set PY=
where py >nul 2>&1 && set PY=py -3
if "%PY%"=="" ( where python >nul 2>&1 && set PY=python )

if "%PY%"=="" (
  echo.
  echo   Python wurde nicht gefunden.
  echo.
  echo   Hole es kostenlos von https://www.python.org/downloads/
  echo   Beim Installieren unbedingt "Add python.exe to PATH" anhaken,
  echo   danach dieses Fenster schliessen und neu starten.
  echo.
  pause
  exit /b 1
)

if not exist "fs2ff-bridge.py" (
  echo.
  echo   fs2ff-bridge.py fehlt. Die Datei muss im selben Ordner liegen
  echo   wie diese Startdatei.
  echo.
  pause
  exit /b 1
)

rem Nur im privaten Netz ins Netz gehen. Stuft Windows auch nur eine aktive
rem Verbindung als oeffentlich ein, lauscht die Bruecke ausschliesslich auf
rem diesem Rechner - dann erreicht sie kein fremdes Geraet. Das wirkt
rem zusaetzlich zur Firewall, nicht an ihrer Stelle.
set NETZ=UNBEKANNT
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command ^
  "try { if (Get-NetConnectionProfile | Where-Object { $_.NetworkCategory -eq 'Public' }) { 'OEFFENTLICH' } else { 'PRIVAT' } } catch { 'UNBEKANNT' }"`) do set NETZ=%%P

if not "%NETZ%"=="PRIVAT" (
  set HOST=127.0.0.1
  echo.
  if "%NETZ%"=="OEFFENTLICH" (
    echo   ACHTUNG: Windows stuft dieses Netz als OEFFENTLICH ein.
  ) else (
    echo   ACHTUNG: Die Netzwerkart liess sich nicht feststellen.
  )
  echo   Die Bruecke laeuft deshalb nur auf diesem Rechner. Handy und
  echo   Tablet erreichen sie nicht.
  echo.
  echo   Soll sie im Netz erreichbar sein, muss dieses Netz in den
  echo   Windows-Einstellungen unter Netzwerk als "Privat" gelten.
  echo   Das gehoert nur ins eigene Heimnetz, nie ins Hotel- oder
  echo   Flughafen-WLAN.
  echo.
) else (
  echo.
  echo   Netz ist privat - die Bruecke ist im Heimnetz erreichbar.
  echo.
)

echo   Daten herein auf UDP %FS2FF_UDP_PORT%, Seite und Daten hinaus auf
echo   TCP %FS2FF_HTTP_PORT%. Zum Beenden dieses Fenster schliessen.
echo.
%PY% -X utf8 fs2ff-bridge.py
echo.
echo   Die Bruecke wurde beendet.
pause
