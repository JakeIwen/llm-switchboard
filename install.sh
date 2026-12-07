#!/bin/bash
# Installs the user service (started at boot via linger) and the CLI link.
set -eu -o pipefail
repo=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
if ! command -v uv >/dev/null 2>&1; then
  echo "uv is required; install it from https://docs.astral.sh/uv/getting-started/installation/ and rerun install.sh" >&2
  exit 1
fi
# Serialize installs of this user's units, even from different checkouts.
# The lock stays on the shell's descriptor for the entire install, not just
# in the Python process that takes it. Never replace or unlink the lock file.
install_state="$HOME/.local/state/llm-switchboard"
(umask 077; mkdir -p "$install_state")
exec 9>>"$install_state/install.lock"
if ! python3 -I -c 'import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)'; then
  echo "install: could not take the install lock; if another install is running, let it finish" >&2
  exit 1
fi
# Do not consult units or TLS before settling any earlier command handoff.
(cd "$repo" && python3 -B -m llm_switchboard desk install-drain)
(cd "$repo" && UV_PYTHON_PREFERENCE=only-system UV_PYTHON_DOWNLOADS=never uv sync --frozen)
unit_dir="$HOME/.config/systemd/user"
mkdir -p "$unit_dir" "$HOME/.local/bin"
sed "s|@REPO@|$repo|g" "$repo/systemd/llm-switchboard.service" > "$unit_dir/llm-switchboard.service"
ln -sfn "$repo/bin/llm-switchboard" "$HOME/.local/bin/llm-switchboard"
systemctl --user daemon-reload
systemctl --user enable --now llm-switchboard.service
systemctl --user restart llm-switchboard.service
# Voice desk: the pinned MCP config, then its units reconciled with the TLS leaf and DESK_ADB_SERIAL.
"$repo/bin/llm-switchboard" desk install-config
"$repo/scripts/desk-units.sh" "$repo" "$repo/local.env" --install-commands
if [ "$(loginctl show-user "$USER" -p Linger --value)" != "yes" ]; then
  echo "Linger is off, so the service won't start until you log in. Fix: loginctl enable-linger $USER" >&2
fi
echo "Picker: http://$(tailscale ip -4 2>/dev/null || echo '<tailscale address>'):8777 (Tailscale and localhost only)"
