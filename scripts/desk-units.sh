#!/bin/bash
# Installs and reconciles the voice desk's user units; install.sh calls it
# after the picker unit. Usage: desk-units.sh <repo> <local.env path> [--install-commands|--remove-qualification -- <checkout command>].
# Reconciling matters because `enable --now` leaves an active unit running on
# its old process: a rotated TLS leaf, a changed unit file or a new adb serial
# only takes effect after a restart. Every action is printed.
set -eu -o pipefail
repo=$1
env_file=$2
unit_dir="$HOME/.config/systemd/user"
# Same root as DeskConfig.config_dir: an empty XDG_CONFIG_HOME counts as unset.
desk_dir="${XDG_CONFIG_HOME:-$HOME/.config}/llm-switchboard/desk"
tls_dir="$desk_dir/tls"
applied_file="$desk_dir/adb-link.applied"  # line 1 serial, line 2 checksum of bin/desk-adb-link
mkdir -p "$unit_dir" "$desk_dir"

# Renders a unit template into place. Sets unit_changed=1 when the installed
# file differs. Every step is checked explicitly: this runs under `if !`, where
# errexit is off, so a failed sed or mv must not read as "unchanged".
unit_changed=0
render_unit() {
  local name=$1 target="$unit_dir/$1" tmp
  unit_changed=0
  tmp=$(mktemp "$unit_dir/.$name.XXXXXX") || return 1
  if ! sed "s|@REPO@|$repo|g" "$repo/systemd/$name" > "$tmp" || ! [ -s "$tmp" ]; then
    rm -f "$tmp"
    return 1
  fi
  if [ -f "$target" ] && cmp -s "$tmp" "$target"; then
    rm -f "$tmp"
    return 0
  fi
  if ! mv "$tmp" "$target"; then
    rm -f "$tmp"
    return 1
  fi
  unit_changed=1
}

hub=llm-switchboard-desk.service
adb=llm-switchboard-desk-adb.service
qualify_service=llm-switchboard-desk-qualify.service
qualify_timer=llm-switchboard-desk-qualify.timer

remove_qualification() {
  local unit active scopes
  # Stop the timer first so no new qualifier can start, then wait for the
  # oneshot's stop job (which tears down its cgroup) before removing files.
  systemctl --user disable --now "$qualify_timer" || return 1
  systemctl --user stop "$qualify_service" || return 1
  for unit in "$qualify_timer" "$qualify_service"; do
    if ! active=$(systemctl --user show --property=ActiveState --value "$unit") || [ "$active" != inactive ]; then
      echo "desk-units: $unit is not confirmed inactive; leaving the qualification units in place" >&2
      return 1
    fi
  done
  # The controller creates transient scopes outside its service cgroup.
  # A service stop alone does not prove its probe stopped with it.
  if ! scopes=$(systemctl --user list-units --type=scope --all --plain --no-legend --no-pager 'llm-switchboard-qualify-*.scope') ||
     [ -n "$scopes" ]; then
    echo "desk-units: qualification scope teardown is not confirmed; leaving the qualification units in place" >&2
    return 1
  fi
  rm -f "$unit_dir/$qualify_timer" "$unit_dir/$qualify_service" || return 1
  systemctl --user daemon-reload || return 1
  echo "Desk qualification timer and service: stopped and removed."
}

if [ "${3:-}" = --remove-qualification ]; then
  if [ "${4:-}" != -- ] || [ "$#" -lt 5 ]; then
    echo "desk-units: supply -- followed by the checkout command; it must run under the qualification lock" >&2
    exit 1
  fi
  shift 4
  # The exec'd shell inherits the locked descriptor; it holds the lock even
  # after the checkout replaces this script and its Python modules.
  export -f remove_qualification
  export qualify_timer qualify_service unit_dir
  cd "$repo"
  PYTHONPATH="$PWD" exec python3 -B -P -c 'import sys; from llm_switchboard.desk.qualify_cli import run_downgrade; sys.exit(run_downgrade(sys.argv[1:]))' "$@"
fi

if ! render_unit "$hub"; then
  echo "desk-units: could not install $hub; nothing reloaded or restarted" >&2
  exit 1
fi
if ! render_unit "$adb"; then
  echo "desk-units: could not install $adb; nothing reloaded or restarted" >&2
  exit 1
fi
adb_unit_changed=$unit_changed
qualify_timer_changed=0
desk_tls=0
if [ -f "$tls_dir/leaf.pem" ] && [ -f "$tls_dir/leaf.key" ]; then
  desk_tls=1
  for unit in "$qualify_service" "$qualify_timer"; do
    if ! render_unit "$unit"; then
      echo "desk-units: could not install $unit; nothing reloaded or restarted" >&2
      exit 1
    fi
  done
  qualify_timer_changed=$unit_changed
fi
systemctl --user daemon-reload

unit_active() { systemctl --user is-active --quiet "$1"; }
unit_enabled() { systemctl --user is-enabled --quiet "$1"; }

# Brings a unit to enabled and running on its current files: a running unit is
# restarted (it keeps its old process, credential and script otherwise) and an
# active-but-disabled one is enabled so it survives a reboot.
ensure_running() {  # ensure_running <unit> <restart message> <start message>
  if unit_active "$1"; then
    unit_enabled "$1" || systemctl --user enable "$1"
    systemctl --user restart "$1"
    echo "$2"
  else
    systemctl --user enable --now "$1"
    echo "$3"
  fi
}

if [ "$desk_tls" = 1 ]; then
  ensure_running "$hub" "Voice desk hub: restarted (picks up the current TLS leaf and unit)." \
    "Voice desk hub: enabled and started."
  if unit_active "$qualify_timer" && [ "$qualify_timer_changed" = 0 ]; then
    unit_enabled "$qualify_timer" || systemctl --user enable "$qualify_timer"
  else
    ensure_running "$qualify_timer" "Desk qualification timer: restarted." "Desk qualification timer: enabled and started."
  fi
else
  if [ -f "$unit_dir/$qualify_timer" ] || [ -f "$unit_dir/$qualify_service" ] ||
     unit_enabled "$qualify_timer" || unit_active "$qualify_timer" || unit_active "$qualify_service"; then
    remove_qualification
  fi
  if unit_active "$hub" || unit_enabled "$hub"; then
    systemctl --user disable --now "$hub"
    echo "Voice desk hub: stopped and disabled (its TLS leaf or key is missing)." >&2
  fi
  echo "Voice desk hub not enabled: copy leaf.pem and leaf.key from scripts/desk-ca.sh's output into $tls_dir (mode 0600), then rerun install.sh." >&2
fi

serial=$(sed -n 's/^DESK_ADB_SERIAL=//p' "$env_file" 2>/dev/null | tail -n 1 | tr -d "\"' " || true)
script_sum=$(cksum < "$repo/bin/desk-adb-link" | cut -d' ' -f1,2)
applied=$(cat "$applied_file" 2>/dev/null || true)
wanted=$(printf '%s\n%s' "$serial" "$script_sum")
if [ -n "$serial" ]; then
  if unit_active "$adb" && [ "$wanted" = "$applied" ] && [ "$adb_unit_changed" = 0 ]; then
    unit_enabled "$adb" || systemctl --user enable "$adb"
    echo "Tablet link: already running with this serial and script; left alone."
  else
    ensure_running "$adb" "Tablet link: restarted (serial, script or unit changed)." \
      "Tablet link: enabled and started."
  fi
  printf '%s\n' "$wanted" > "$applied_file"
else
  if unit_enabled "$adb" || unit_active "$adb"; then
    systemctl --user disable --now "$adb"
    echo "Tablet link: disabled and stopped (DESK_ADB_SERIAL is empty)."
  else
    echo "Tablet link not enabled: set DESK_ADB_SERIAL=<adb serial> in $env_file (adb devices lists it), then rerun install.sh."
  fi
  rm -f "$applied_file"
fi

# Use the same TLS decision that actually started the hub, not a second file check.
if [ "$desk_tls" = 1 ] && [ "${3:-}" = --install-commands ]; then
  "$repo/bin/llm-switchboard" desk install-commands
fi
