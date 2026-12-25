# fs2ff-Brücke für Android

Kleine App, die die Daten aus dem Microsoft Flight Simulator für die X-Section-App
im Browser bereitstellt.

## Warum es diese App gibt

fs2ff schickt Position und Lage per UDP-Broadcast auf Port 49002. Ein Browser kann
kein UDP empfangen, deshalb braucht es etwas dazwischen. Das Python-Skript
`web/fs2ff-bridge.py` tut dasselbe, taugt auf dem Handy aber nicht: Android friert
Apps im Hintergrund ein, und Editor-Apps beenden lange laufende Skripte nach einer
festen Zeit. Diese App läuft als Vordergrunddienst mit Benachrichtigung und wird
deshalb nicht angehalten, wenn der Browser nach vorn kommt.

## Was sie macht

- hört auf UDP 49002 und liest die `XGPS`- und `XATT`-Sätze von fs2ff
- stellt sie unter `http://localhost:49003/events` als Server-Sent-Events bereit
- hält CPU und WLAN-Empfang wach, solange sie läuft

Die Werte werden unverändert weitergereicht. Umgerechnet wird in der App.

## Benutzen

1. MSFS starten und einen Flug laden.
2. fs2ff auf dem PC starten. Position und Attitude an, GDL90 aus.
   Bei **DEVICE IP** die Broadcast-Adresse des Netzes eintragen, zum Beispiel
   `192.168.178.255`. Die Adresse des Handys allein reicht oft nicht.
3. In dieser App auf **Starten** tippen.
4. Im Browser die X-Section-App öffnen und **Simulation (fs2ff)** einschalten.

Nach dem Flug **Beenden** tippen, sonst läuft der Dienst weiter.

## APK

Die APK wird von GitHub Actions gebaut (`.github/workflows/android-apk.yml`) und
hängt am Release `android-latest`. Sie ist mit dem Debug-Schlüssel signiert, nicht
mit einem eigenen: Android zeigt beim Installieren aus unbekannter Quelle eine
Warnung, die bestätigt werden muss.

## Selbst bauen

Es gibt bewusst keinen Gradle-Wrapper im Repository. Mit installiertem Gradle 8.7
und Android SDK 34:

    cd android
    gradle assembleDebug

Die App kommt ohne AndroidX und ohne weitere Bibliotheken aus.
