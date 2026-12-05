#!/usr/bin/env bash
# uninstall.sh — Clean user-space uninstaller for AGY & VM Memory Control.
#
# Stops and disables agy-vm-dashboard.service, removes CLI symlinks, desktop
# launcher, systemd cgroup drop-in, AGY wall hook entry, and the managed block
# in ~/.bash_aliases.
#
# Pass --purge-state to also remove ~/.local/state/agy-vm-control and
# ~/.local/share/agy-headless-home.
#
# Provenance:
# - Assistant Involvement: Created with Google Antigravity Assistant
# - Timestamp: 2026-12-05T17:42:00Z
# - Origin Host: jlc-googlebook
# - Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612
set -euo pipefail

PURGE_STATE=0
DAEMON_UNIT="${AGY_DAEMON_UNIT:-antigravity-cli-daemon.service}"
for arg in "$@"; do
    case "$arg" in
        --purge-state) PURGE_STATE=1 ;;
    esac
done

# 1. Stop and remove dashboard systemd user service
if command -v systemctl >/dev/null 2>&1; then
    systemctl --user disable --now agy-vm-dashboard.service 2>/dev/null || true
fi
rm -f "$HOME/.config/systemd/user/agy-vm-dashboard.service"

# 2. Remove headless daemon cgroup drop-in installed by agy-vm-control
DROPIN_FILE="$HOME/.config/systemd/user/${DAEMON_UNIT}.d/10-agy-memory-safe.conf"
if [[ -f "$DROPIN_FILE" ]]; then
    rm -f "$DROPIN_FILE"
    rmdir "$HOME/.config/systemd/user/${DAEMON_UNIT}.d" 2>/dev/null || true
fi

if command -v systemctl >/dev/null 2>&1; then
    systemctl --user daemon-reload 2>/dev/null || true
fi

# 3. Remove CLI symlinks, desktop shortcut, and icon
rm -f "$HOME/.local/bin/agy-control" \
      "$HOME/.local/bin/agy-headless" \
      "$HOME/.local/bin/agy-vm-clean" \
      "$HOME/.local/share/applications/agy-vm-control.desktop" \
      "$HOME/.local/share/icons/hicolor/scalable/apps/agy-vm-control.svg"

# 4. Remove agy-vm-control-wall entry from ~/.gemini/config/hooks.json (preserving other hooks)
HOOKS_FILE="$HOME/.gemini/config/hooks.json"
if [[ -f "$HOOKS_FILE" ]]; then
    /usr/bin/python3 - "$HOOKS_FILE" << 'PYEOF'
import json, os, sys
from pathlib import Path

p = Path(sys.argv[1])
try:
    data = json.loads(p.read_text(encoding="utf-8"))
except Exception:
    sys.exit(0)

if isinstance(data, dict) and "agy-vm-control-wall" in data:
    del data["agy-vm-control-wall"]
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
PYEOF
fi

# 5. Remove managed block from ~/.bash_aliases
ALIASES_FILE="$HOME/.bash_aliases"
if [[ -f "$ALIASES_FILE" ]]; then
    /usr/bin/python3 - "$ALIASES_FILE" << 'PYEOF'
import os, sys
from pathlib import Path

p = Path(sys.argv[1])
lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
out = []
skipping = False
for ln in lines:
    if ln.strip() == "# >>> agy-vm-control >>>":
        skipping = True
        continue
    if ln.strip() == "# <<< agy-vm-control <<<":
        skipping = False
        continue
    if not skipping:
        out.append(ln)
tmp = p.with_suffix(".tmp")
tmp.write_text(("\n".join(out).rstrip() + "\n") if out else "", encoding="utf-8")
os.replace(tmp, p)
PYEOF
fi

# 6. Optional state purge
if [[ "$PURGE_STATE" -eq 1 ]]; then
    XDG_STATE="${XDG_STATE_HOME:-$HOME/.local/state}/agy-vm-control"
    rm -rf "$XDG_STATE" "$HOME/.local/share/agy-headless-home"
    echo "Purged state directory ($XDG_STATE) and isolated headless profile."
fi

echo "AGY & VM Memory Control has been uninstalled."
