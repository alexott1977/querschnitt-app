@echo off
chcp 65001 >nul
title fs2ff-Bruecke pruefen
cd /d "%~dp0"

set PY=
if exist "python\python.exe" set PY="%~dp0python\python.exe"
if "%PY%"=="" ( where py >nul 2>&1 && set PY=py -3 )
if "%PY%"=="" ( where python >nul 2>&1 && set PY=python )
if "%PY%"=="" (
  echo.
  echo   Kein Python gefunden. Nimm das Paket mit mitgelieferter Laufzeit.
  echo.
  pause
  exit /b 1
)

rem Denselben Port wie die Bruecke verwenden
set FS2FF_HTTP_PORT=49003

%PY% -X utf8 pruefen.py
