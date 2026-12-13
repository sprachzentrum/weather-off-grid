# Ecowitt-Historie und Mikroklima – 6. September 2026

## Ergebnis und Datenbasis

Der vorhandene Ecowitt-Export enthält 1.390 Tagesdatensätze vom 1. Juni 2022
bis 17. Juni 2026, also mehr als drei Jahre. Alle konnten mit plausiblen
Temperaturminima und -maxima gelesen werden. Fehlende Kalendertage werden nicht
aufgefüllt. Hinzu kommen die laufenden Stationsmessungen ab Juni 2026.

Der bisherige Importer erkannte die zweizeiligen, gruppierten Excel-Überschriften
nicht korrekt. Unter anderem fehlten deshalb historische Temperatur- und
Regenwerte im Mikroklima-Abgleich. Der Parser erkennt jetzt Gruppen,
Unterüberschriften und Einheiten; Solarstrahlung wird nicht mehr als UV gelesen.
Die Tabellenprüfung folgte dem Spreadsheets-Skill: Originaldatei unverändert
lassen und Werte, Überschriften und Zeitbereich vor der Übernahme prüfen.

## Änderungen

- Historische Tageswerte werden versioniert in `station_daily_v2` gespeichert.
- Geprüfte Vergleichsvorhersagen liegen getrennt in `forecast_daily_v2`.
- Der neue Import ist bei Wiederholung idempotent. Rohdaten bleiben erhalten.
- Fehlerhafte Altimporte werden beim Modelltraining ausgeschlossen.
- Tatsächliche Tagesminima und -maxima ersetzen keine Tagesmittelwerte.
- Historische Windmittel werden nicht als Windmaxima verwendet.
- Live-Werte haben bei Überschneidungen pro Messfeld Vorrang.
- Der laufende Tag wird nicht trainiert.
- Das Suchfenster umfasst bis zu 1.827 Tage; verwendet werden nur echte Paare.
- Korrekturstärken werden separat für Temperatur, Regen, Wind und Böen
  berechnet. Viele Temperaturtage machen wenige Regentage nicht zuverlässiger.

Die historischen Vergleichswerte verwenden Open-Meteo Previous Runs mit
`_previous_day1`, also 24 Stunden Vorlauf je gültiger Stunde. Das ist nicht
gleichbedeutend mit einem einzelnen, am Vortag veröffentlichten Tagesbulletin.
Die bisher verwendete Historical Forecast API kombiniert dagegen frühe
Vorhersagestunden verschiedener Läufe und ist kein fester 24-Stunden-Vorlauf.
Quellen: [Previous Runs](https://open-meteo.com/en/docs/previous-runs-api),
[Historical Forecast](https://open-meteo.com/en/docs/historical-forecast-api).

Für den abgefragten Standort und die gewählte Modellkombination liefern die
Antworten 961 Tage mit Temperatur und Böen ab dem 20. Januar 2024. Mit den Stationsdaten
überschneiden sich 897 vollständige Temperatur-Vergleichstage. Ältere Messdaten
bleiben archiviert, werden ohne passende Vorhersage aber nicht als Trainingspaare
gezählt. Historische Regenwahrscheinlichkeiten fehlen in den Antworten;
hier stehen weiterhin nur 79 Tage aus dem Live-Archiv zur Verfügung; der
abschließende Modellaufbau verwendet davon 78 gültige Regenpaare.

## Zeitlich getrennte Prüfung

Trainiert wurde ausschließlich vor dem 8. Juli 2026. Die folgenden Fehler
beziehen sich auf 60 zurückgehaltene Tage vom 8. Juli bis 5. September 2026.
MAE bedeutet mittlerer absoluter Fehler; kleiner ist besser.

| Trainingsfenster | Tatsächliche Trainingstage | Tmax-MAE °C | Tmin-MAE °C | Böen-MAE km/h |
|---|---:|---:|---:|---:|
| Ohne lokale Korrektur | – | 3,11 | 3,13 | 8,16 |
| 120 Kalendertage | 109 | 1,43 | 1,78 | 5,20 |
| 400 Kalendertage | 382 | 1,50 | 1,58 | 5,75 |
| 1.096 Kalendertage | 837 | 1,56 | 1,54 | 4,44 |
| 1.827 Kalendertage | 837 | 1,56 | 1,54 | 4,44 |

Längere Historie ist nicht automatisch überall genauer: Im Test hilft sie
besonders bei Nachttemperatur und Böen, während Tmax mit 120 Tagen etwas besser
abschneidet. Das lange Fenster bleibt als saisonale Grundlage aktiv; es wurde
kein je Kennzahl auf diesen Test optimierter Fenstermix eingebaut.

Diese Prüfung betrifft nur einen 60-Tage-Zeitraum, keine unabhängige
Ganzjahresvalidierung. Der Vergleich mehrerer Fenster ist explorativ und kein
Nachweis zukünftiger Genauigkeit. Tagesgrenzen des Exports werden gemäß
Stationszeitzone interpretiert; eine mögliche abweichende Ecowitt-Exportkonvention
müsste mit Original-Tageskurven geprüft werden. Standort- oder Sensorwechsel
sind bislang nicht automatisch erkannt. Regen wurde mangels langfristiger
Wahrscheinlichkeitsreferenz nicht historisch validiert.

## Betrieb und Sicherung

Vor dem Import wurden InfluxDB, die betroffenen Quelldateien und das bisherige
Backend-Image gesichert:

- Serververzeichnis: `/root/weather-backup-history-20260906`
- Datenbanksicherung: Unterverzeichnis `influx`
- Quellcode: `source.tar`
- Image: `weather-off-grid-backend:backup-history-20260906`
- Importbericht im Container: `/app/data/history-backfill-20260906/audit.json`
- Wiederholbarer Import: `backend/historical_backfill.py` (ohne `--write` nur Prüfung)

Ein Typkonflikt mit dem alten Vorhersagearchiv wurde durch die getrennte
versionierte Messreihe behoben. Die partiellen Schreibvorgänge dieses Versuchs
wurden gezielt entfernt; bestehende Archiv- und Live-Daten wurden nicht gelöscht.

Die bereits umgesetzten UX-Änderungen sind in
[ANALYSIS_UX_2026-09-06.md](ANALYSIS_UX_2026-09-06.md) dokumentiert.
Die dortigen Zahlen mit 79 Trainingstagen beschreiben den Stand vor diesem Import.

## Verifikation

Elf lokale Regressionstests bestanden, einschließlich Excel-Spaltenzuordnung,
fehlender Vorhersagewerte, vollständiger Stundenaggregate und separater
Korrekturstärken für unterschiedlich große Stichproben.

Der Datenbank-Rücklesetest bestätigt 1.470 Messtage einschließlich des laufenden
Tages, 961 Vorhersagetage und 897 verwendete Vergleichstage. Große Abfragen
werden vor dem Pivot gebündelt; Vorhersagefelder bleiben dabei nach Feldtyp
getrennt, um Schema-Konflikte und Tausende einzelne Tabellen zu vermeiden.

Die Aktualisierung ist auf dem Server aktiv. Healthcheck, aktuelle Messungen,
Mikroklima, Forecast, Historie, Frost, Pflanzhinweise, Saison, Energienächte,
Feuergefahr und Warnungen antworteten erfolgreich. Die ausgelieferte
Dashboard-Seite enthält weiterhin die neuen Bedienelemente und vorhandenen
Funktionen. Wetter- und Energie-Collectors lieferten nach dem Neustart neue Werte.
Eine visuelle Browserprüfung wurde in diesem Schritt nicht durchgeführt.

## Korrektur 13.12.2026

Der Import vom 06.09. hatte zwei Fehler in `station_daily_v2`:

- **Tag um eins zu früh.** Ecowitt schneidet die Tage im Tagesexport um 00:00 UTC
  und stempelt jede Zeile mit 21:00 Ortszeit des Vortags. Der Import nahm das
  Ortsdatum des Stempels. Richtig ist das UTC-Datum (Tmax-Korrelation mit
  Open-Meteo 0,95 statt 0,76).
- **Regen doppelt.** Die Spalte „Daily“ wiederholt Regen um die Tagesgrenze in
  zwei aufeinanderfolgenden Zeilen (Jahressummen 1.600–2.100 statt 940–1.300 mm).
  Tagessummen kommen jetzt aus den Differenzen der Spalte „Yearly“.

Die 1.390 Tage wurden am 13.12.2026 gelöscht und korrigiert neu geschrieben
(02.06.2022–18.06.2026). Sicherung davor: `/root/weather-backup-v2fix-20261213/`.
`historical_backfill.py` rechnet seitdem so; ein neuer Lauf ergibt genau diesen Stand.
