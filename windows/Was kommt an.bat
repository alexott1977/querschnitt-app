@echo off
rem Zeigt, auf welchem Port Datenpakete vom Simulator ankommen.
rem
rem Dafuer muss die Bruecke BEENDET sein - sie belegt sonst Port 49002.
rem Dieses Fenster sendet nichts und veraendert nichts, es hoert nur zu.
title Was kommt an?
cd /d "%~dp0"

set PY=
if exist "python\python.exe" set PY="%~dp0python\python.exe"
if "%PY%"=="" ( where py >nul 2>&1 && set PY=py -3 )
if "%PY%"=="" ( where python >nul 2>&1 && set PY=python )

if "%PY%"=="" (
  echo.
  echo   Python wurde nicht gefunden.
  echo.
  pause
  exit /b 1
)

if not exist "horchen.py" (
  echo.
  echo   horchen.py fehlt. Die Datei muss im selben Ordner liegen.
  echo.
  pause
  exit /b 1
)

echo.
echo   Pruefe, wohin der Simulator sendet.
echo   Wichtig: Die Bruecke muss beendet sein, sonst ist Port 49002 belegt.
echo.
%PY% -X utf8 horchen.py
echo.
pause
