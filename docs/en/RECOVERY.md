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

# Recovery / Power-Cycle

VLX2MQTT can request external recovery or a power-cycle when repeated KLF connection problems are detected.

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

Note: the `powercycle_required` pair follows the configured `external_recovery_topic` (default `<root_topic>/recovery/powercycle_required`); its `_code` topic is the same topic with a `_code` suffix. The other recovery topics always live under `<root_topic>/recovery/`.

## Power-cycle request

```text
<root_topic>/recovery/powercycle_required = true / false
<root_topic>/recovery/powercycle_required_code = 1 / 0
```

```text
0 = no power-cycle required
1 = power-cycle required
```

For Loxone logic, `powercycle_required_code` is recommended.

## Recovery states

```text
state=idle       state_code=0
state=requested  state_code=1
state=waiting    state_code=2
```

## Waiting while cooldown is active

If the threshold is reached while `external_recovery_cooldown` is still active, no immediate power-cycle is requested. VLX2MQTT publishes:

```text
<root_topic>/recovery/powercycle_required = false
<root_topic>/recovery/powercycle_required_code = 0
<root_topic>/recovery/state = waiting
<root_topic>/recovery/state_code = 2
```

After the cooldown expires, `powercycle_required=true` and `powercycle_required_code=1` are published automatically if the KLF is still not connected.

## After a requested power-cycle

Once the grace time (`external_recovery_grace`) has elapsed, VLX2MQTT does not assume the old connection survived the power-cycle: it tears down the KLF session and reconnects automatically (reloading the node list). The same internal reconnect happens when the failure threshold is reached while external recovery is disabled — only the power-cycle request itself is skipped then.

## Runtime recovery

VLX2MQTT detects recovery problems in two ways:

- during startup or reconnect to the KLF200
- during runtime when movement commands or rain / limitation reads fail

Runtime weighting:

```ini
runtime_recovery_command_weight = 2
runtime_recovery_rain_weight = 1
external_recovery_threshold = 4
```

A failed movement / position command counts as `+2` by default. A failed rain / limitation read after retry counts as `+1`. Authentication failures (`klf_auth_failed`, e.g. a wrong KLF password) deliberately do not count: a power-cycle cannot fix credentials — correct the configuration instead.

## Preventive recovery

With `preventive_recovery_hours > 0` (and `external_recovery_enabled = true`), VLX2MQTT requests a preventive external power-cycle at that interval — but only while the KLF is connected and no device is moving. The published reason is `preventive_interval` (code `10`); `preventive_recovery` is kept as a compatible alias with the same code. After the grace time, the daemon reconnects as described above, even if the external automation did not actually power-cycle the gateway.

## Rain polling during recovery

If `rain_skip_during_recovery = true` is set, rain polling is paused while recovery is `requested` or `waiting`. This reduces unnecessary KLF access during a known fault.

## Connection setup and shutdown

Connection setup and API operations belong to a specific session. Late transport and heartbeat results cannot affect its replacement. Regular shutdown cancels queued API/MQTT operations and disables the house status monitor with bounded waits. Cleanup never requests a gateway reboot.

## Optional API power-cycle

**Enable API power-cycle** in **Recovery / Power-Cycle** is unchecked by default. Save the checkbox and restart the plugin service to enable `api_powercycle_enabled = true`, independently of external recovery.

Both options may be enabled together as successive escalation stages: first reconnect and API reboot, then external recovery if restoration fails, using the existing failure threshold and cooldown. If login is impossible, the API stage can be skipped. No additional parameters are required.

A waiting external request stays paused throughout API connection setup and the API boot phase, even after its cooldown expires. Successful restoration clears it; failure releases it subject to the cooldown. An unconfirmed API request first receives its boot wait, preventing an overlapping external power cycle.

Once an external request has been issued, no additional API reboot is sent. Connection attempts pause for `external_recovery_grace`, then retry login only. An API attempt superseded by external recovery is not subsequently counted as API success. Optional preventive external recovery is also paused during API recovery.

This is a software reboot. After a lost connection, the plugin first logs in again, requests one API reboot, waits 30 seconds, and reconnects. Normal plugin startup does not trigger a reboot. New movement commands during recovery are rejected, not queued for later execution. If the gateway cannot accept any connection, an API reboot is impossible; external power cycling remains the final fallback.

An unconfirmed reboot request is not automatically repeated. The plugin waits for boot and retries login only. All phases are logged as `KLF API power-cycle: state=...`, including with verbose logging disabled.

MQTT topics under `<root_topic>/recovery/api_powercycle/` report progress and the last result. Timestamps, last result, and completed count persist in `/opt/loxberry/data/plugins/vlx2mqtt/api_powercycle.json` and are republished after plugin restart or upgrade. The current phase resets to `idle` or `disabled`. After abrupt process loss, also check `service_status=lost`. The Loxone export includes activity, state code, last completion timestamp, and count.

## Optional LoxBerry notifications

Enable **Notify recovery outcomes through LoxBerry** under **Recovery / Power-Cycle** (`recovery_notifications_enabled = true`). This option is off by default. Messages appear in German at `/admin/system/tools/showallnotifications.cgi` under VLX2MQTT, **Recovery**.

- **Success** identifies how connectivity returned. The plugin distinguishes a normal reconnection, a confirmed API reboot, and reconnection after either an unconfirmed API attempt or an external request. It cannot verify whether power was actually interrupted.
- **Failure** is reported at the failure threshold when external recovery is disabled. With external recovery enabled, another access must fail after the request and grace period. The plugin defers reporting during an API reboot or boot wait.

Normal startup, individual escalation stages and repeated failed attempts generate no notifications. If connectivity returns after a reported failure, the plugin reports success once.

Pending notifications survive restarts and upgrades. The plugin logs submission errors and retries after 60 seconds. Disabling the option pauses delivery. Global LoxBerry forwarding settings apply.

---

<p align="center">
  <a href="README.md">Back to contents</a><br><br>
  <img src="../../icons/icon.svg" alt="VLX2MQTT logo small" width="42"><br>
  <strong>VLX2MQTT</strong><br>
  LoxBerry · MQTT · VELUX KLF200
</p>
