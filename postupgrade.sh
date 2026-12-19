#!/bin/bash
# postupgrade.sh - Executed as the very last step when updating an already-installed plugin.
# Runs as user "loxberry" AFTER postinstall.sh, only during updates (not on fresh install).
# Purpose: Restore user configuration saved by preupgrade.sh and run light config migration.
# Exit codes: 0 = success, 1 = warning, 2 = error

# Load LoxBerry environment variables defensively.
if [ -f /etc/environment ]; then
    # shellcheck disable=SC1091
    . /etc/environment || true
fi

COMMAND=$0              # Path to this script
PTEMPDIR=${1:-}         # Temporary folder (short) during installation
PSHNAME=${2:-}          # Plugin short name for scripts/cron
PDIR=${3:-}             # Plugin installation folder
PVERSION=${4:-}         # Plugin version
PTEMPPATH=${6:-}        # Full temporary path during installation (if provided)

# Only use variables that are really needed here.
LBPCONFIG_SAFE=${LBPCONFIG:-/opt/loxberry/config/plugins}
LBPLOG_SAFE=${LBPLOG:-/opt/loxberry/log/plugins}
PCONFIG="${LBPCONFIG_SAFE}/${PDIR}"
CFGFILE="${PCONFIG}/vlx2mqtt.cfg"

case "$PDIR" in
    ""|*/*|*..*)
        echo "<ERROR> Invalid plugin folder (PDIR): '$PDIR'"
        exit 2
        ;;
esac

# Backup locations must match preupgrade.sh (primary: plugin log dir 0700,
# fallback: /tmp/vlx2mqtt-upgrade 0700, legacy pre-1.0.5: /tmp/<tmp>_upgrade).
LOGBACKUPROOT="${LBPLOG_SAFE}/${PDIR}/.upgrade-backup"
TMPBACKUPROOT="/tmp/vlx2mqtt-upgrade"

LEGACY_BACKUPROOT=""
case "$PTEMPDIR" in
    ""|*/*|*..*) ;;
    *) LEGACY_BACKUPROOT="/tmp/${PTEMPDIR}_upgrade" ;;
esac

# Legacy last-known-good config copy (pre-1.0.10; removed after use).
KNOWNGOOD_CFG="${LBPLOG_SAFE}/${PDIR}/.config-backup/vlx2mqtt.cfg"

# All upgrade backups contain credentials: remove them on every exit path.
# The legacy .config-backup dir (standing copy from <1.0.10) is removed here
# as well - after a possible one-time restore from it during this run.
cleanup_upgrade_backups() {
    local d
    for d in "$LOGBACKUPROOT" "$TMPBACKUPROOT" "$LEGACY_BACKUPROOT" "${LBPLOG_SAFE}/${PDIR}/.config-backup"; do
        if [ -n "$d" ] && [ -d "$d" ]; then
            rm -rf "$d"
        fi
    done
}
cleanup_on_exit() {
    local result=$?
    if [ "$result" -eq 0 ]; then
        cleanup_upgrade_backups
    else
        # Never leave credentials in shared temporary storage after failure.
        # Recovery-only backups contain no credentials and can be retried.
        for d in "$LOGBACKUPROOT" "$TMPBACKUPROOT" "$LEGACY_BACKUPROOT"; do
            [ -z "$d" ] || rm -rf "$d/config"
        done
        rm -rf "${LBPLOG_SAFE}/${PDIR}/.config-backup"
    fi
}
trap cleanup_on_exit EXIT

ensure_ini_key() {
    # Insert "key = value" at the end of the [vlx2mqtt] section (before the
    # next section or at EOF) if the key is not already present there.
    # Fails (return 1) if the file cannot be rewritten.
    local file="$1"
    local key="$2"
    local value="$3"
    local tmpfile
    tmpfile=$(mktemp "${file}.tmpXXXXXX" 2>/dev/null || echo "${file}.tmp.$$")

    awk -v key="$key" -v value="$value" '
        /^[[:space:]]*\[/ {
            if (insec && !found) { print key " = " value; found = 1 }
            insec = 0
        }
        /^[[:space:]]*\[vlx2mqtt\][[:space:]]*$/ { insec = 1; print; next }
        insec && $0 ~ ("^[[:space:]]*" key "[[:space:]]*=") { found = 1 }
        { print }
        END { if (insec && !found) print key " = " value }
    ' "$file" > "$tmpfile" || { rm -f "$tmpfile"; return 1; }

    if grep -Eq "^[[:space:]]*${key}[[:space:]]*=" "$tmpfile" 2>/dev/null && \
       awk -v key="$key" '/^[[:space:]]*\[vlx2mqtt\][[:space:]]*$/ {insec=1; next} /^[[:space:]]*\[/ {insec=0} insec && $0 ~ ("^[[:space:]]*" key "[[:space:]]*=") {f=1} END {exit !f}' "$tmpfile"; then
        # Atomic replace (never truncate the live config in place).
        chmod --reference="$file" "$tmpfile" 2>/dev/null || chmod 600 "$tmpfile" 2>/dev/null || true
        mv -f "$tmpfile" "$file" || { rm -f "$tmpfile"; return 1; }
        echo "<INFO> Added missing config key: ${key} = ${value}"
        return 0
    fi
    rm -f "$tmpfile"
    return 1
}

echo "<INFO> Command is: $COMMAND"
echo "<INFO> Temporary folder is: $PTEMPDIR"
echo "<INFO> Temporary full path is: $PTEMPPATH"
echo "<INFO> Plugin short name is: $PSHNAME"
echo "<INFO> Installation folder is: $PDIR"
echo "<INFO> Plugin version is: $PVERSION"
echo "<INFO> Plugin CONFIG folder is: $PCONFIG"
echo "<INFO> Log backup root is: $LOGBACKUPROOT"

# Restore preserved config folder from preupgrade. Candidate order:
# log-dir backup, /tmp fallback, legacy /tmp location from older versions.
RESTORE_SRC=""
if [ -d "${LOGBACKUPROOT}/config/${PDIR}" ]; then
    RESTORE_SRC="${LOGBACKUPROOT}/config/${PDIR}"
elif [ -d "${TMPBACKUPROOT}/config/${PDIR}" ]; then
    RESTORE_SRC="${TMPBACKUPROOT}/config/${PDIR}"
elif [ -n "$LEGACY_BACKUPROOT" ] && [ -d "${LEGACY_BACKUPROOT}/config/${PDIR}" ]; then
    RESTORE_SRC="${LEGACY_BACKUPROOT}/config/${PDIR}"
fi

RESTORED=0
if [ -n "$RESTORE_SRC" ]; then
    echo "<INFO> Restoring config folder from backup $RESTORE_SRC"
    mkdir -p "$PCONFIG"
    cp -a "$RESTORE_SRC/." "$PCONFIG/"
    if [ $? -ne 0 ]; then
        echo "<ERROR> Failed to restore config folder to $PCONFIG"
        # Preserve a 0600 copy next to the live config for manual recovery
        # instead of leaving credentials in a temp location.
        if [ -f "$RESTORE_SRC/vlx2mqtt.cfg" ]; then
            cp "$RESTORE_SRC/vlx2mqtt.cfg" "$PCONFIG/vlx2mqtt.cfg.upgrade-backup" 2>/dev/null || true
            chmod 600 "$PCONFIG/vlx2mqtt.cfg.upgrade-backup" 2>/dev/null || true
        fi
        exit 2
    fi
    chmod 600 "$PCONFIG/vlx2mqtt.cfg" 2>/dev/null || true
    echo "<OK> Config folder restored"
    RESTORED=1
fi

if [ "$RESTORED" -ne 1 ]; then
    # Last resort: legacy known-good copy (pre-1.0.10) - but only when the
    # live config is missing or still an untouched placeholder default,
    # never over real user settings.
    if [ -f "$KNOWNGOOD_CFG" ] && { [ ! -f "$CFGFILE" ] || grep -q "KLF_WiFi_PASSWORT" "$CFGFILE" 2>/dev/null; }; then
        mkdir -p "$PCONFIG"
        cp "$KNOWNGOOD_CFG" "$CFGFILE" && chmod 600 "$CFGFILE" && \
            echo "<OK> Config restored from known-good backup $KNOWNGOOD_CFG" || \
            echo "<WARNING> Could not restore config from known-good backup $KNOWNGOOD_CFG"
    else
        echo "<INFO> No upgrade backup found - keeping existing config (if any)"
    fi
fi

# Non-destructive migration for newer config keys introduced in later releases.
if [ -f "$CFGFILE" ]; then
    # Ensure the expected section exists. Only append if the file does not already contain it.
    if ! grep -Eq "^[[:space:]]*\[vlx2mqtt\][[:space:]]*$" "$CFGFILE"; then
        printf '
[vlx2mqtt]
' >> "$CFGFILE" || { echo "<ERROR> Could not add [vlx2mqtt] section to $CFGFILE"; exit 2; }
        echo "<INFO> Added missing [vlx2mqtt] section to $CFGFILE"
    fi

    ensure_ini_key "$CFGFILE" "api_powercycle_enabled" "false" || exit 2
    ensure_ini_key "$CFGFILE" "recovery_notifications_enabled" "false" || exit 2
    ensure_ini_key "$CFGFILE" "topic_identifier" "name" || { echo "<ERROR> Failed to migrate config key topic_identifier"; exit 2; }
    ensure_ini_key "$CFGFILE" "rain_poll_interval" "300" || { echo "<ERROR> Failed to migrate config key rain_poll_interval"; exit 2; }
    ensure_ini_key "$CFGFILE" "rain_read_timeout" "15.0" || { echo "<ERROR> Failed to migrate config key rain_read_timeout"; exit 2; }
    ensure_ini_key "$CFGFILE" "rain_skip_during_recovery" "true" || { echo "<ERROR> Failed to migrate config key rain_skip_during_recovery"; exit 2; }
    ensure_ini_key "$CFGFILE" "publish_rain_raw_limit" "false" || { echo "<ERROR> Failed to migrate config key publish_rain_raw_limit"; exit 2; }
    ensure_ini_key "$CFGFILE" "event_monitor_interval" "60" || { echo "<ERROR> Failed to migrate config key event_monitor_interval"; exit 2; }
    ensure_ini_key "$CFGFILE" "event_stale_warn_seconds" "900" || { echo "<ERROR> Failed to migrate config key event_stale_warn_seconds"; exit 2; }
    ensure_ini_key "$CFGFILE" "klf_reconnect_stale_seconds" "3600" || { echo "<ERROR> Failed to migrate config key klf_reconnect_stale_seconds"; exit 2; }
    ensure_ini_key "$CFGFILE" "status_refresh_interval" "300" || { echo "<ERROR> Failed to migrate config key status_refresh_interval"; exit 2; }
    ensure_ini_key "$CFGFILE" "runtime_recovery_command_weight" "2" || { echo "<ERROR> Failed to migrate config key runtime_recovery_command_weight"; exit 2; }
    ensure_ini_key "$CFGFILE" "runtime_recovery_rain_weight" "1" || { echo "<ERROR> Failed to migrate config key runtime_recovery_rain_weight"; exit 2; }
    ensure_ini_key "$CFGFILE" "external_recovery_enabled" "false" || { echo "<ERROR> Failed to migrate config key external_recovery_enabled"; exit 2; }
    ensure_ini_key "$CFGFILE" "external_recovery_threshold" "4" || { echo "<ERROR> Failed to migrate config key external_recovery_threshold"; exit 2; }
    ensure_ini_key "$CFGFILE" "external_recovery_cooldown" "1800" || { echo "<ERROR> Failed to migrate config key external_recovery_cooldown"; exit 2; }
    ensure_ini_key "$CFGFILE" "external_recovery_grace" "120" || { echo "<ERROR> Failed to migrate config key external_recovery_grace"; exit 2; }
    ensure_ini_key "$CFGFILE" "preventive_recovery_hours" "0" || { echo "<ERROR> Failed to migrate config key preventive_recovery_hours"; exit 2; }
    ensure_ini_key "$CFGFILE" "mqtt_tls" "false" || { echo "<ERROR> Failed to migrate config key mqtt_tls"; exit 2; }
    ensure_ini_key "$CFGFILE" "log_max_bytes" "5242880" || { echo "<ERROR> Failed to migrate config key log_max_bytes"; exit 2; }
    ensure_ini_key "$CFGFILE" "log_backup_count" "5" || { echo "<ERROR> Failed to migrate config key log_backup_count"; exit 2; }
else
    echo "<INFO> No config file found at $CFGFILE - skipping migration"
fi

# Restore the selected handover's API history and notification outbox before POSTROOT
# starts the daemon. Support both the secure v1.0.11 and legacy layouts.
PDATA="${LBPDATA:-/opt/loxberry/data/plugins}/${PDIR}"
if [ -n "$RESTORE_SRC" ]; then
    state_backup="${RESTORE_SRC%/config/${PDIR}}/recovery"
    if [ -d "$state_backup" ]; then
        mkdir -p "$PDATA" || exit 2
        for state_file in api_powercycle.json recovery_notifications.json; do
            if [ -f "$state_backup/$state_file" ]; then
                cp -a "$state_backup/$state_file" "$PDATA/$state_file" || exit 2
                chmod 600 "$PDATA/$state_file" || exit 2
            fi
        done
    fi
fi

# Cleanup upgrade backups (the EXIT trap also covers failure paths).
echo "<INFO> Removing upgrade backup folders"
cleanup_upgrade_backups

echo "<OK> Upgrade restore/migration finished"
exit 0
