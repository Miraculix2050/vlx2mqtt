#!/bin/bash
# preupgrade.sh - Executed as the first step when updating an already-installed plugin.
# Runs as user "loxberry" BEFORE preinstall.sh, only during updates (not on fresh install).
# Purpose: Preserve existing user configuration before update files overwrite defaults.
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

# Validate the plugin folder name before using it in paths / rm -rf.
case "$PDIR" in
    ""|*/*|*..*)
        echo "<ERROR> Invalid plugin folder (PDIR): '$PDIR'"
        exit 2
        ;;
esac

# Credential-bearing config backup, 0700, at TWO locations that survive the
# plugin file replacement during an update (the plugin data dir does NOT -
# a backup stored only there is gone when postupgrade runs):
#   primary:  plugin log dir (loxberry-only, logs survive updates)
#   fallback: /tmp/vlx2mqtt-upgrade (created 0700, symlink-refused)
LOGBACKUPROOT="${LBPLOG_SAFE}/${PDIR}/.upgrade-backup"
TMPBACKUPROOT="/tmp/vlx2mqtt-upgrade"

mkdir -p "${LOGBACKUPROOT}/config" || {
    echo "<ERROR> Could not create backup folder ${LOGBACKUPROOT}/config"
    exit 2
}
chmod 700 "$LOGBACKUPROOT" "${LOGBACKUPROOT}/config" 2>/dev/null || true

TMPBACKUP_OK=""
if [ ! -L "$TMPBACKUPROOT" ] && { [ ! -e "$TMPBACKUPROOT" ] || [ -d "$TMPBACKUPROOT" ]; }; then
    # Only trust the fallback dir if we own it and can lock it to 0700 -
    # a pre-planted foreign-owned dir in shared /tmp must not receive credentials.
    if mkdir -p "${TMPBACKUPROOT}/config" 2>/dev/null \
        && chmod 700 "$TMPBACKUPROOT" "${TMPBACKUPROOT}/config" 2>/dev/null \
        && [ -O "$TMPBACKUPROOT" ] && [ -O "${TMPBACKUPROOT}/config" ]; then
        TMPBACKUP_OK=1
    fi
fi

echo "<INFO> Command is: $COMMAND"
echo "<INFO> Temporary folder is: $PTEMPDIR"
echo "<INFO> Temporary full path is: $PTEMPPATH"
echo "<INFO> Plugin short name is: $PSHNAME"
echo "<INFO> Installation folder is: $PDIR"
echo "<INFO> Plugin version is: $PVERSION"
echo "<INFO> Plugin CONFIG folder is: $PCONFIG"
echo "<INFO> Primary backup root is: $LOGBACKUPROOT (tmp fallback: $TMPBACKUP_OK)"

backup_config_to() {
    local destroot="$1"
    rm -rf "${destroot}/config/${PDIR}"
    cp -a "$PCONFIG" "${destroot}/config/"
    if [ $? -ne 0 ]; then
        return 1
    fi
    chmod 600 "${destroot}/config/${PDIR}/vlx2mqtt.cfg" 2>/dev/null || true
    return 0
}

# Stop even an inactive service with a scheduled automatic restart before
# capturing recovery state. State cannot change after this point.
if ! service_load_state=$(systemctl show -p LoadState --value vlx2mqtt.service 2>/dev/null); then
    echo "<ERROR> Could not query vlx2mqtt.service"
    exit 2
fi
if [ -z "$service_load_state" ]; then
    echo "<ERROR> Unknown vlx2mqtt.service state"
    exit 2
fi
if [ "$service_load_state" != "not-found" ]; then
    sudo -n /bin/systemctl stop vlx2mqtt.service || {
        echo "<ERROR> Could not stop vlx2mqtt.service before upgrade backup"
        exit 2
    }
fi

# Preserve the full plugin config folder before update files overwrite defaults.
if [ -d "$PCONFIG" ]; then
    echo "<INFO> Backing up existing config folder"
    backup_config_to "$LOGBACKUPROOT" || {
        echo "<ERROR> Failed to back up config folder from $PCONFIG to $LOGBACKUPROOT"
        exit 2
    }
    echo "<OK> Config backup created at ${LOGBACKUPROOT}/config/${PDIR}"
    if [ -n "$TMPBACKUP_OK" ]; then
        backup_config_to "$TMPBACKUPROOT" && \
            echo "<OK> Config backup created at ${TMPBACKUPROOT}/config/${PDIR}" || \
            echo "<WARNING> Fallback backup to $TMPBACKUPROOT failed (primary backup exists)"
    fi
else
    echo "<INFO> No existing config folder found at $PCONFIG - nothing to back up"
fi

# The installer replaces the plugin data directory. Keep only recovery state,
# never its disposable virtual environment.
PDATA="${LBPDATA:-/opt/loxberry/data/plugins}/${PDIR}"
for backup_root in "$LOGBACKUPROOT" ${TMPBACKUP_OK:+"$TMPBACKUPROOT"}; do
    rm -rf "$backup_root/recovery"
    mkdir -p "$backup_root/recovery" || exit 2
    chmod 700 "$backup_root/recovery" || exit 2
    for state_file in api_powercycle.json recovery_notifications.json; do
        if [ -f "$PDATA/$state_file" ]; then
            cp -a "$PDATA/$state_file" "$backup_root/recovery/$state_file" || exit 2
            chmod 600 "$backup_root/recovery/$state_file" || exit 2
        fi
    done
done

exit 0
