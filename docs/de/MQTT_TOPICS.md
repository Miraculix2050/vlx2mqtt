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

# MQTT Topics

Diese Datei beschreibt die wichtigsten MQTT-Topics von VLX2MQTT.

## Platzhalter

```text
<root_topic>   Standard: vlx2mqtt
<node>         Gerätename oder node_id, abhängig von topic_identifier
```

## Status- und Diagnose-Topics

```text
<root_topic>/status
<root_topic>/status_code
<root_topic>/status_detail
<root_topic>/status_detail_code
<root_topic>/status_live
<root_topic>/status_live_code
<root_topic>/service_status
<root_topic>/service_status_code
<root_topic>/service_detail
<root_topic>/error_text
<root_topic>/health
```

## Node-Topics

```text
<root_topic>/<node>/position
<root_topic>/<node>/moving
<root_topic>/<node>/set
<root_topic>/<node>/rain
<root_topic>/<node>/rain_code
<root_topic>/<node>/rain_raw_limit
```

## Node-Metadaten und Rückmeldungen

```text
<root_topic>/<node_id>/name              retained
<root_topic>/<node_id>/node_id           retained
<root_topic>/name_map/<sanitized_name>   retained, nur wenn der bereinigte Name eindeutig ist
<root_topic>/<node>/set/ack              nur im Fehlerfall, nicht retained
```

Fehler-Rückmeldungen sehen so aus: `ERROR:<Wert>`.

## Steuerung per MQTT

```text
<root_topic>/<node>/set = UP
<root_topic>/<node>/set = DOWN
<root_topic>/<node>/set = OPEN
<root_topic>/<node>/set = CLOSE
<root_topic>/<node>/set = STOP
<root_topic>/<node>/set = 0..100
```

Beispiele:

```text
vlx2mqtt/Fenster_links/set = DOWN
vlx2mqtt/Fenster_links/set = STOP
vlx2mqtt/Fenster_links/set = 65
```

Numerische Werte müssen zwischen `0` und `100` liegen und keine Nachkommastelle haben (`65.0` zählt als `65`). Ungültige Werte werden ignoriert (und geloggt), ohne den Gerätezustand zu ändern.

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

Hinweis: Das `powercycle_required`-Paar folgt dem konfigurierten `external_recovery_topic` (Standard oben gezeigt); sein `_code`-Topic ist dasselbe Topic mit `_code`-Suffix. `reason`, `state` und `failure_count` liegen immer unter `<root_topic>/recovery/`.

## Numerische Codes

Die `*_code` Topics liefern numerische Werte für Loxone und andere Visualisierungen. Die zugehörigen Text-Topics bleiben zusätzlich erhalten.

### `status_code`

Gehört zu:

```text
<root_topic>/status
<root_topic>/status_code
```

```text
ok=1
error=0
stopped=0
```

### `status_detail_code`

Gehört zu:

```text
<root_topic>/status_detail
<root_topic>/status_detail_code
```

```text
klf_connected=1
klf_connecting=2
klf_disconnected=3
klf_unreachable=4
klf_connection_refused=5
klf_auth_failed=6
klf_error=7
starting=8
service_running=1
service_starting=2
service_stopped=0
service_stopping=0
service_lost=0
service_error=0
unknown=99
```

### `status_live_code`

Gehört zu:

```text
<root_topic>/status_live
<root_topic>/status_live_code
```

```text
klf_connected=1
klf_connecting=2
klf_disconnected=3
klf_unreachable=4
klf_connection_refused=5
klf_auth_failed=6
klf_error=7
starting=8
unknown=99
```

### `service_status_code`

Gehört zu:

```text
<root_topic>/service_status
<root_topic>/service_status_code
```

```text
running=1
starting=2
stopped=0
stopping=0
lost=0
error=0
unknown=99
```

### `<node>/rain_code`

Gehört zu:

```text
<root_topic>/<node>/rain
<root_topic>/<node>/rain_code
```

```text
false=0
true=1
```

Bedeutung:

```text
0 = kein Regen
1 = Regen erkannt
```

### `recovery/powercycle_required_code`

Gehört zu:

```text
<root_topic>/recovery/powercycle_required
<root_topic>/recovery/powercycle_required_code
```

```text
false=0
true=1
```

Bedeutung:

```text
0 = kein Power-Cycle erforderlich
1 = Power-Cycle erforderlich
```

### `recovery/state_code`

Gehört zu:

```text
<root_topic>/recovery/state
<root_topic>/recovery/state_code
```

```text
idle=0
requested=1
waiting=2
```

### `recovery/reason_code`

Gehört zu:

```text
<root_topic>/recovery/reason
<root_topic>/recovery/reason_code
```

```text
none=0
klf_connected=1
klf_connecting=2
klf_disconnected=3
klf_unreachable=4
klf_connection_refused=5
klf_auth_failed=6
klf_error=7
preventive_recovery=10
preventive_interval=10
unknown=99
```

`preventive_interval` ist der aktuell publizierte Recovery-Grund, wenn die präventive Recovery durch `preventive_recovery_hours` ausgelöst wurde. `preventive_recovery` bleibt als kompatibler Alias mit demselben Code dokumentiert.

## Health JSON

`<root_topic>/health` enthält eine JSON-Zusammenfassung mit `status`, `status_detail` und `status_live` (jeweils mit `*_code`), `service_state`, `klf_state`, `last_klf_error`, `last_klf_ok_ts`, `klf_reconnect_in`, den Recovery-Feldern (`recovery_requested`, `recovery_waiting`, `recovery_reason`, …), `failure_count`, `pyvlx_patch_failed` und `ts` (Publish-Zeitstempel in UTC). Sie wird jede Minute erneut veröffentlicht — ihr `ts` zeigt also auch, wie frisch der retained Status ist.

## Shutdown-Diagnose

`<root_topic>/shutdown/<suffix>`: QoS 1, retained. Fehlende Angaben sind `none`.

| Suffix | Werte / Bedeutung |
| --- | --- |
| `state` | `stopping`, `monitor_disable`, `reboot_requested`, `completed` |
| `result` | `pending`, `not_connected`, `reboot_confirmed`, `monitor_confirmed`, `closed`, `unconfirmed`, `timeout`, `cancelled` |
| `monitor` | `pending`, `not_requested`, `not_connected`, `not_authenticated`, `confirmed`, `unconfirmed` |
| `api_reboot` | `pending`, `disabled`, `skipped_not_connected`, `skipped_not_authenticated`, `skipped_pending_recovery`, `not_requested`, `unconfirmed`, `confirmed` |
| `started_at`, `finished_at` | UTC-Zeitstempel in ISO-8601 |
| `api_reboot_requested_at` | UTC-Zeitpunkt des Neustartversuchs |
| `boot_wait_until` | UTC-Ende der ausstehenden Bootfrist von 30 Sekunden |

Retained-Werte beschreiben das letzte Beenden und belegen keine aktuelle Verbindung. `confirmed` bestätigt die API-Antwort, keine erfolgreiche Anmeldung nach dem nächsten Start. `unconfirmed` beweist nicht, dass der Neustart unterblieben ist.

## Optionale API-Recovery

Die standardmäßig deaktivierte Option `api_powercycle_enabled` veröffentlicht Status und Historie unter `<root_topic>/recovery/api_powercycle/`. Alle Topics verwenden QoS 1 und retained. `completed` bestätigt den API-Neustart und die anschließende Anmeldung; `recovered` bedeutet Wiederanmeldung nach einem unbestätigten Neustartversuch. Ohne erreichbare API ist kein API-Neustart möglich.

| Topic-Ende | Wert |
| --- | --- |
| `enabled` | `true` / `false` |
| `active` / `active_code` | `true` / `false`, `1` / `0` |
| `state` / `state_code` | `idle=0`, `rebooting=1`, `waiting=2`, `reconnecting=3`, `completed=4`, `failed=5`, `interrupted=6`, `recovered=7`, `disabled=8` |
| `detail` | Diagnosetext |
| `last_request_at` | UTC-Zeitstempel in ISO 8601 oder `none` |
| `last_completed_at` | UTC-Zeitstempel in ISO 8601 oder `none` |
| `last_result` | Letztes Ergebnis oder `none` |
| `completed_count` | Bestätigte Neustarts mit erfolgreicher Wiederanmeldung |

---

<p align="center">
  <a href="README.md">Zurück zum Inhalt</a><br><br>
  <img src="../../icons/icon.svg" alt="VLX2MQTT logo small" width="42"><br>
  <strong>VLX2MQTT</strong><br>
  LoxBerry · MQTT · VELUX KLF200
</p>
