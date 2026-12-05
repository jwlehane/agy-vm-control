#!/usr/bin/env bash
# install.sh — Portable user-space installer for AGY & VM Memory Control.
#
# Probes local RAM/swap/disk on install to compute safe hardware-proportional
# guardrails, and installs:
#   - systemd --user dashboard service (`agy-vm-dashboard.service` on 127.0.0.1:8765)
#   - CLI shims (`~/.local/bin/agy-control`, `agy-headless`, `agy-vm-clean`)
#   - Global AGY wall-notification hook (`~/.gemini/config/hooks.json`)
#   - Desktop shortcut (`~/.local/share/applications/agy-vm-control.desktop`)
#   - Optional (`--with-headless-guardrails`): systemd drop-in on `antigravity-cli-daemon.service`
#     enforcing probed NODE_OPTIONS heap cap, MemoryHigh, MemoryMax, and agy-headless
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${AGY_CONTROL_PORT:-8765}"
WITH_HEADLESS=0

for arg in "$@"; do
    case "$arg" in
        --with-headless-guardrails) WITH_HEADLESS=1 ;;
    esac
done

chmod +x "$REPO_DIR/app/server.py" \
         "$REPO_DIR/app/system_probe.py" \
         "$REPO_DIR/scripts/agy-control" \
         "$REPO_DIR/scripts/agy-headless" \
         "$REPO_DIR/scripts/agy-vm-clean" \
         "$REPO_DIR/scripts/agy-wall-hook.py" \
         "$REPO_DIR/scripts/agy-vm-optimizer.sh"

# Probe hardware to compute adaptive defaults (respecting explicit env overrides)
PROBED_HEAP="3072"
PROBED_HIGH="4096"
PROBED_MAX="5500"
PROBED_TIER="standard"
eval "$(/usr/bin/python3 "$REPO_DIR/app/system_probe.py" --env 2>/dev/null | sed 's/^AGY_/PROBED_/' || true)"

HEAP_MB="${AGY_HEAP_CAP_MB:-${PROBED_HEAP_CAP_MB:-$PROBED_HEAP}}"
MEM_HIGH_MB="${AGY_MEM_HIGH_MB:-${PROBED_MEM_HIGH_MB:-$PROBED_HIGH}}"
MEM_MAX_MB="${AGY_MEM_MAX_MB:-${PROBED_MEM_MAX_MB:-$PROBED_MAX}}"

mkdir -p "$HOME/.local/bin" \
         "$HOME/.config/systemd/user" \
         "$HOME/.local/share/applications" \
         "$HOME/.local/share/icons/hicolor/scalable/apps"

ln -sf "$REPO_DIR/scripts/agy-control" "$HOME/.local/bin/agy-control"
ln -sf "$REPO_DIR/scripts/agy-headless" "$HOME/.local/bin/agy-headless"
ln -sf "$REPO_DIR/scripts/agy-vm-clean" "$HOME/.local/bin/agy-vm-clean"
cp -f "$REPO_DIR/app/icon.svg" "$HOME/.local/share/icons/hicolor/scalable/apps/agy-vm-control.svg"

cat > "$HOME/.config/systemd/user/agy-vm-dashboard.service" << EOF
[Unit]
Description=AGY & VM Memory Control Visual Dashboard (127.0.0.1:${PORT})
After=network.target

[Service]
Type=simple
Environment="HOME=${HOME}"
Environment="PATH=${HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
Environment="AGY_CONTROL_HOST=127.0.0.1"
Environment="AGY_CONTROL_PORT=${PORT}"
Environment="AGY_HEAP_CAP_MB=${HEAP_MB}"
ExecStart=/usr/bin/python3 ${REPO_DIR}/app/server.py
MemoryHigh=48M
MemoryMax=96M
Restart=on-failure
RestartSec=3s
StandardOutput=journal
StandardError=journal

[Install]
WantedBy=default.target
EOF

cat > "$HOME/.local/share/applications/agy-vm-control.desktop" << EOF
[Desktop Entry]
Version=1.0
Type=Application
Name=AGY & VM Memory Control
Comment=Visual VM memory rings, OOM guardrails, stateful issue ledger & 1-click AGY script runner
Exec=${HOME}/.local/bin/agy-control
Icon=${HOME}/.local/share/icons/hicolor/scalable/apps/agy-vm-control.svg
Terminal=false
Categories=System;Monitor;Utility;
StartupNotify=false
EOF

# Always register the lightweight AGY wall-notification hook
/usr/bin/python3 - "$HOME" "$REPO_DIR" << 'PYEOF'
import sys
from pathlib import Path
sys.path.insert(0, str(Path(sys.argv[2]) / "app"))
from system_probe import install_agy_wall_hook
_, msg = install_agy_wall_hook(Path(sys.argv[1]), Path(sys.argv[2]))
print(f"✓ {msg}")
PYEOF

if [[ "$WITH_HEADLESS" -eq 1 ]]; then
    /usr/bin/python3 "$REPO_DIR/app/system_probe.py" --apply --no-restart
    loginctl enable-linger "$USER" 2>/dev/null || true
fi

systemctl --user daemon-reload
systemctl --user enable --now agy-vm-dashboard.service
systemctl --user restart agy-vm-dashboard.service

if [[ "$WITH_HEADLESS" -eq 1 ]] && systemctl --user list-unit-files antigravity-cli-daemon.service >/dev/null 2>&1; then
    systemctl --user restart antigravity-cli-daemon.service || true
fi

echo "✓ Probed hardware tier: ${PROBED_TIER:-standard} (Heap=${HEAP_MB}M, MemoryHigh=${MEM_HIGH_MB}M, MemoryMax=${MEM_MAX_MB}M)"
echo "✓ AGY & VM Memory Control installed and running at http://localhost:${PORT}"
echo "  Launch UI anytime with: agy-control"
echo "  Run cleanup from any session: agy-vm-clean {status|reap|disk|restart-rc|apply}"
