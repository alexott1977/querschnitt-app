@echo off
rem Gibt die zwei Ports frei, die die Bruecke braucht - einmalig noetig, damit
rem Handy oder Tablet den PC erreichen. Mit der rechten Maustaste anklicken und
rem "Als Administrator ausfuehren" waehlen.
rem
rem Freigegeben wird nur fuer private Netze und Domaenennetze, NICHT fuer
rem oeffentliche WLANs. Rueckgaengig machen: die beiden Regeln in der
rem Windows-Firewall unter "Eingehende Regeln" loeschen, sie heissen
rem "fs2ff-Bruecke UDP 49002" und "fs2ff-Bruecke TCP 49003".
title Firewall fuer die fs2ff-Bruecke

set UDP=49002
set TCP=49003

net session >nul 2>&1
if errorlevel 1 (
  echo.
  echo   Dazu werden Administratorrechte gebraucht.
  echo   Bitte diese Datei mit der rechten Maustaste anklicken und
  echo   "Als Administrator ausfuehren" waehlen.
  echo.
  pause
  exit /b 1
)

echo.
echo   Gebe UDP %UDP% und TCP %TCP% fuer private Netze frei ...
echo.
netsh advfirewall firewall delete rule name="fs2ff-Bruecke UDP %UDP%" >nul 2>&1
netsh advfirewall firewall add rule name="fs2ff-Bruecke UDP %UDP%" dir=in action=allow protocol=UDP localport=%UDP% profile=private,domain
netsh advfirewall firewall delete rule name="fs2ff-Bruecke TCP %TCP%" >nul 2>&1
netsh advfirewall firewall add rule name="fs2ff-Bruecke TCP %TCP%" dir=in action=allow protocol=TCP localport=%TCP% profile=private,domain
echo.
echo   Fertig. Dieses Fenster kann geschlossen werden.
pause
