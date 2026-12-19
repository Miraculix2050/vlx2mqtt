<p align="center">
  <img src="../../icons/icon.svg" alt="VLX2MQTT logo" width="100">
</p>

<h1 align="center">VLX2MQTT</h1>

<p align="center">
  <strong>LoxBerry · MQTT · VELUX KLF200 · Loxone Config Export</strong>
</p>

<p align="center">
  <img alt="English" src="https://img.shields.io/badge/Language-English-66AA00?style=flat-square">
  <img alt="LoxBerry" src="https://img.shields.io/badge/LoxBerry-Plugin-66AA00?style=flat-square">
  <img alt="MQTT" src="https://img.shields.io/badge/MQTT-Bridge-blue?style=flat-square">
  <img alt="Loxone" src="https://img.shields.io/badge/Loxone-Export-orange?style=flat-square">
</p>

# MQTT Topics

This file describes the most important MQTT topics of VLX2MQTT.

## Placeholders

```text
<root_topic>   default: vlx2mqtt
<node>         device name or node_id, depending on topic_identifier
```

## Status and diagnostic topics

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

## Node topics

```text
<root_topic>/<node>/position
<root_topic>/<node>/moving
<root_topic>/<node>/set
<root_topic>/<node>/rain
<root_topic>/<node>/rain_code
<root_topic>/<node>/rain_raw_limit
```

## Node metadata and acknowledgements

```text
<root_topic>/<node_id>/name              retained
<root_topic>/<node_id>/node_id           retained
<root_topic>/name_map/<sanitized_name>   retained, only if the sanitized name is unique
<root_topic>/<node>/set/ack              on error only, not retained
```

Error acknowledgements look like `ERROR:<value>`.

## Control via MQTT

```text
<root_topic>/<node>/set = UP
<root_topic>/<node>/set = DOWN
<root_topic>/<node>/set = OPEN
<root_topic>/<node>/set = CLOSE
<root_topic>/<node>/set = STOP
<root_topic>/<node>/set = 0..100
```

Examples:

```text
vlx2mqtt/Fenster_links/set = DOWN
vlx2mqtt/Fenster_links/set = STOP
vlx2mqtt/Fenster_links/set = 65
```

Numeric values must be within `0` and `100` without a fractional part (`65.0` counts as `65`). Invalid values are ignored (and logged) without changing the device state.

## Recovery topics

```text
<root_topic>/recovery/powercycle_required
<root_topic>/recovery/powercycle_required_code
<root_topic>/recovery/reason
<root_topic>/recovery/reason_code
<root_topic>/recovery/failure_count
<root_topic>/recovery/state
<root_topic>/recovery/state_code
```

Note: the `powercycle_required` pair follows the configured `external_recovery_topic` (default shown above); its `_code` topic is the same topic with a `_code` suffix. `reason`, `state` and `failure_count` always live under `<root_topic>/recovery/`.

## Numeric codes

The `*_code` topics provide numeric values for Loxone and other visualizations. The corresponding text topics remain available as well.

### `status_code`

Belongs to:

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

Belongs to:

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

Belongs to:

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

Belongs to:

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

Belongs to:

```text
<root_topic>/<node>/rain
<root_topic>/<node>/rain_code
```

```text
false=0
true=1
```

Meaning:

```text
0 = no rain
1 = rain detected
```

### `recovery/powercycle_required_code`

Belongs to:

```text
<root_topic>/recovery/powercycle_required
<root_topic>/recovery/powercycle_required_code
```

```text
false=0
true=1
```

Meaning:

```text
0 = no power-cycle required
1 = power-cycle required
```

### `recovery/state_code`

Belongs to:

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

Belongs to:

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

`preventive_interval` is the currently published recovery reason when preventive recovery is triggered by `preventive_recovery_hours`. `preventive_recovery` remains documented as a compatible alias with the same code.

## Health JSON

`<root_topic>/health` contains a JSON summary with `status`, `status_detail` and `status_live` (each with its `*_code`), `service_state`, `klf_state`, `last_klf_error`, `last_klf_ok_ts`, `klf_reconnect_in`, the recovery fields (`recovery_requested`, `recovery_waiting`, `recovery_reason`, …), `failure_count`, `pyvlx_patch_failed` and `ts` (publish timestamp in UTC). It is republished every minute, so its `ts` also shows how fresh the retained status is.

## Shutdown diagnostics

`<root_topic>/shutdown/<suffix>`: QoS 1, retained. Missing facts are `none`.

| Suffix | Values / meaning |
| --- | --- |
| `state` | `stopping`, `monitor_disable`, `reboot_requested`, `completed` |
| `result` | `pending`, `not_connected`, `reboot_confirmed`, `monitor_confirmed`, `closed`, `unconfirmed`, `timeout`, `cancelled` |
| `monitor` | `pending`, `not_requested`, `not_connected`, `not_authenticated`, `confirmed`, `unconfirmed` |
| `api_reboot` | `pending`, `disabled`, `skipped_not_connected`, `skipped_not_authenticated`, `skipped_pending_recovery`, `not_requested`, `unconfirmed`, `confirmed` |
| `started_at`, `finished_at` | UTC ISO-8601 timestamp |
| `api_reboot_requested_at` | UTC timestamp of the reboot attempt |
| `boot_wait_until` | UTC deadline of the outstanding 30-second boot interval |

Retained values describe the last shutdown; they do not prove current connectivity. `confirmed` confirms API acknowledgement, not successful login after the next startup. `unconfirmed` does not mean the reboot was not executed.

## Optional API recovery

The disabled-by-default `api_powercycle_enabled` option publishes state and history under `<root_topic>/recovery/api_powercycle/`. All topics use QoS 1 and retained. `completed` confirms the reboot and subsequent login; `recovered` means login succeeded after an unconfirmed reboot attempt. An unreachable API cannot perform a reboot.

| Topic | Value |
| --- | --- |
| `enabled` | `true` / `false` |
| `active` / `active_code` | `true` / `false`, `1` / `0` |
| `state` / `state_code` | `idle=0`, `rebooting=1`, `waiting=2`, `reconnecting=3`, `completed=4`, `failed=5`, `interrupted=6`, `recovered=7`, `disabled=8` |
| `detail` | Diagnostic text |
| `last_request_at` | UTC ISO-8601 timestamp or `none` |
| `last_completed_at` | UTC ISO-8601 timestamp or `none` |
| `last_result` | Last terminal result or `none` |
| `completed_count` | Number of confirmed reboots followed by successful login |

---

<p align="center">
  <a href="README.md">Back to contents</a><br><br>
  <img src="../../icons/icon.svg" alt="VLX2MQTT logo small" width="42"><br>
  <strong>VLX2MQTT</strong><br>
  LoxBerry · MQTT · VELUX KLF200
</p>
