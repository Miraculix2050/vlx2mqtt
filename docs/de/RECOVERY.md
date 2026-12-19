<p align="center">
  <img src="../../icons/icon.svg" alt="VLX2MQTT logo" width="100">
</p>

<h1 align="center">VLX2MQTT</h1>

<p align="center">
  <strong>LoxBerry · MQTT · VELUX KLF200 · Loxone Config Export</strong>
</p>

<p align="center">
  <img alt="Deutsch" src="https://img.shields.io/badge/Sprache-Deutsch-66AA00?style=flat-square">
  <img alt="LoxBerry" src="https://img.shields.io/badge/LoxBerry-Plugin-66AA00?style=flat-square">
  <img alt="MQTT" src="https://img.shields.io/badge/MQTT-Bridge-blue?style=flat-square">
  <img alt="Loxone" src="https://img.shields.io/badge/Loxone-Export-orange?style=flat-square">
</p>

# Recovery / Power-Cycle

VLX2MQTT kann bei wiederholten KLF-Verbindungsproblemen eine externe Recovery bzw. einen Power-Cycle anfordern.

## Recovery-Topics

```text
<root_topic>/recovery/powercycle_required
<root_topic>/recovery/powercycle_required_code
<root_topic>/recovery/reason
<root_topic>/recovery/reason_code
<root_topic>/recovery/failure_count
<root_topic>/recovery/state
<root_topic>/recovery/state_code
```

Hinweis: Das `powercycle_required`-Paar folgt dem konfigurierten `external_recovery_topic` (Standard `<root_topic>/recovery/powercycle_required`); sein `_code`-Topic ist dasselbe Topic mit `_code`-Suffix. Die übrigen Recovery-Topics liegen immer unter `<root_topic>/recovery/`.

## Power-Cycle Anforderung

```text
<root_topic>/recovery/powercycle_required = true / false
<root_topic>/recovery/powercycle_required_code = 1 / 0
```

```text
0 = kein Power-Cycle erforderlich
1 = Power-Cycle erforderlich
```

Für Loxone-Logik wird `powercycle_required_code` empfohlen.

## Recovery-Zustände

```text
state=idle       state_code=0
state=requested  state_code=1
state=waiting    state_code=2
```

## Waiting bei aktivem Cooldown

Wenn der Schwellwert erreicht ist, aber `external_recovery_cooldown` noch aktiv ist, wird kein sofortiger Power-Cycle ausgelöst. VLX2MQTT veröffentlicht dann:

```text
<root_topic>/recovery/powercycle_required = false
<root_topic>/recovery/powercycle_required_code = 0
<root_topic>/recovery/state = waiting
<root_topic>/recovery/state_code = 2
```

Nach Ablauf des Cooldowns wird automatisch `powercycle_required=true` und `powercycle_required_code=1` gesetzt, wenn die KLF weiterhin nicht verbunden ist.

## Nach einer angeforderten Power-Cycle

Nach Ablauf der Grace-Zeit (`external_recovery_grace`) geht VLX2MQTT nicht davon aus, dass die alte Verbindung den Power-Cycle überlebt hat: Die KLF-Session wird abgebaut und automatisch neu verbunden (inkl. neuem Laden der Node-Liste). Derselbe interne Reconnect erfolgt, wenn der Fehlerschwellwert bei deaktivierter externer Recovery erreicht wird — nur die Power-Cycle-Anforderung selbst entfällt dann.

## Runtime-Recovery

VLX2MQTT erkennt Recovery-Probleme auf zwei Wegen:

- beim Start oder Reconnect zur KLF200
- im laufenden Betrieb, wenn Fahrbefehle oder Regen-/Limitation-Abfragen fehlschlagen

Gewichtung im laufenden Betrieb:

```ini
runtime_recovery_command_weight = 2
runtime_recovery_rain_weight = 1
external_recovery_threshold = 4
```

Ein fehlgeschlagener Fahr-/Positionsbefehl zählt standardmäßig `+2`, eine fehlgeschlagene Regen-/Limitation-Abfrage nach Retry `+1`. Authentifizierungsfehler (`klf_auth_failed`, z. B. ein falsches KLF-Passwort) zählen bewusst nicht mit: Ein Power-Cycle kann Zugangsdaten nicht reparieren — stattdessen die Konfiguration korrigieren.

## Präventive Recovery

Mit `preventive_recovery_hours > 0` (und `external_recovery_enabled = true`) fordert VLX2MQTT in diesem Intervall einen präventiven externen Power-Cycle an — aber nur, solange die KLF verbunden ist und kein Gerät fährt. Der veröffentlichte Grund ist `preventive_interval` (Code `10`); `preventive_recovery` bleibt als kompatibler Alias mit demselben Code erhalten. Nach Ablauf der Grace-Zeit verbindet der Daemon wie oben beschrieben neu, auch wenn die externe Automatisierung das Gateway gar nicht wirklich neu gestartet hat.

## Rain-Poll während Recovery

Wenn `rain_skip_during_recovery = true` gesetzt ist, wird Rain-Polling während `requested` oder `waiting` pausiert. Dadurch werden unnötige KLF-Zugriffe während einer bekannten Störung reduziert.

## Verbindungsaufbau und Beenden

Verbindungsaufbau und API-Aufrufe werden einer konkreten Sitzung zugeordnet. Verspätete Transport- und Heartbeat-Ergebnisse können eine neue Verbindung nicht beeinflussen. Beim regulären Beenden werden wartende API-/MQTT-Aufgaben beendet und der Statusmonitor mit begrenzter Wartezeit abgeschaltet. Der Verbindungsabbau fordert keinen KLF-Neustart an.

## Optionaler API Power-Cycle

Die Checkbox **API Power-Cycle aktivieren** im Abschnitt **Recovery / Power-Cycle** ist standardmäßig ausgeschaltet. Nach dem Speichern und einem Neustart des Plugin-Dienstes gilt `api_powercycle_enabled = true`. Die Option ist unabhängig von **Externe Recovery aktivieren**.

Beide Checkboxen sind optional und können gemeinsam eingeschaltet werden. Dann bilden sie zwei Eskalationsstufen: zuerst Wiederanmeldung und API-Neustart, danach bei erfolgloser Wiederherstellung die externe Anforderung entsprechend der vorhandenen Fehlerschwelle und dem Cooldown. Ist keine Anmeldung möglich, kann die API-Stufe übersprungen werden. Es gibt keine zusätzlichen Parameter.

Eine wartende externe Anforderung (`recovery/state=waiting`) bleibt während des API-Wiederverbindungsversuchs und der API-Bootphase pausiert, auch wenn ihr Cooldown bereits abgelaufen ist. Bei erfolgreicher Wiederherstellung wird sie verworfen. Nach einem Fehlschlag wird sie unter Beachtung des Cooldowns freigegeben. Eine unbestätigte API-Anforderung erhält zunächst ihre Bootwartezeit, damit nicht gleichzeitig ein externer Neustart ausgelöst wird.

Hat eine externe Anforderung bereits ausgelöst (`requested`), gibt es keinen zusätzlichen API-Neustart. Verbindungsversuche pausieren bis zum Ende von `external_recovery_grace`; danach versucht das Plugin nur die Wiederanmeldung. Ein durch externe Recovery übernommener API-Versuch wird nicht nachträglich als erfolgreicher API-Neustart gezählt. Der optionale präventive externe Power-Cycle wird ebenfalls während einer API-Recovery pausiert.

Der API Power-Cycle ist ein Software-Neustart des KLF200. Nach einer verlorenen Verbindung meldet sich das Plugin zunächst erneut an, fordert einmal einen API-Neustart an, wartet 30 Sekunden und verbindet anschließend wieder. Beim normalen Plugin-Start erfolgt kein API-Neustart. Während des Ablaufs werden neue Fahrbefehle abgelehnt und nicht für eine spätere Ausführung gespeichert.

Nimmt das KLF überhaupt keine Verbindung mehr an, ist auch der API-Neustart nicht möglich. Die externe Power-Cycle-Anforderung bleibt die letzte Eskalationsmöglichkeit. Fehlt die Bestätigung des API-Aufrufs, wird dieser nicht automatisch wiederholt: Das Plugin wartet die Bootphase ab und versucht nur die Anmeldung erneut.

Alle Phasen erscheinen auch bei ausgeschaltetem Verbose-Logging als `KLF API power-cycle: state=...` im Log.

Die MQTT-Topics unter `<root_topic>/recovery/api_powercycle/` zeigen den aktuellen Ablauf und das letzte Ergebnis. Zeitpunkte, letztes Ergebnis und Zähler werden in `/opt/loxberry/data/plugins/vlx2mqtt/api_powercycle.json` gespeichert und nach einem Plugin-Neustart oder Upgrade erneut publiziert. Der aktuelle Zustand beginnt dann mit `idle` beziehungsweise `disabled`. Bei abruptem Prozessverlust ist zusätzlich `service_status=lost` zu beachten. Der Loxone-Export enthält Aktiv-Anzeige, Statuscode, letzten Abschlusszeitpunkt und Zähler.

## Optionale LoxBerry-Benachrichtigungen

Aktiviere unter **Recovery / Power-Cycle** die Option **Recovery-Ergebnisse als LoxBerry-Benachrichtigung** (`recovery_notifications_enabled = true`). Sie ist standardmäßig ausgeschaltet. Die Meldungen erscheinen unter `/admin/system/tools/showallnotifications.cgi` beim Plugin VLX2MQTT unter **Recovery**.

- **Erfolg** nennt den Weg zur Wiederherstellung. Das kann eine normale Wiederverbindung, ein bestätigter API-Neustart oder eine Wiederverbindung nach einem unbestätigten API-Versuch oder einer externen Anforderung sein. Ob der Strom tatsächlich unterbrochen wurde, kann das Plugin nicht feststellen.
- **Fehlschlag** wird ohne externe Recovery beim Erreichen der Fehlerschwelle gemeldet. Bei externer Recovery muss nach der Anforderung und der Wartezeit ein weiterer Zugriff fehlschlagen. Während eines API-Neustarts oder der Bootwartezeit wartet das Plugin mit der Bewertung.

Ein normaler Start, einzelne Eskalationsstufen und wiederholte Fehlversuche erzeugen keine Meldungen. Wird die Verbindung nach einem gemeldeten Fehlschlag wiederhergestellt, folgt einmalig eine Erfolgsmeldung.

Ausstehende Meldungen überstehen Neustarts und Updates. Bei Übergabefehlern protokolliert das Plugin den Fehler und versucht es nach 60 Sekunden erneut. Das Ausschalten der Option pausiert den Versand. Die Weiterleitung richtet sich nach den globalen LoxBerry-Einstellungen.

---

<p align="center">
  <a href="README.md">Zurück zum Inhalt</a><br><br>
  <img src="../../icons/icon.svg" alt="VLX2MQTT logo small" width="42"><br>
  <strong>VLX2MQTT</strong><br>
  LoxBerry · MQTT · VELUX KLF200
</p>
