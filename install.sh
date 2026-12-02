#!/usr/bin/env bash
# install.sh — Portable user-space installer for AGY & VM Memory Control.
#
# Installs:
#   - systemd --user dashboard service (`agy-vm-dashboard.service` on 127.0.0.1:8765)
#   - CLI shims (`~/.local/bin/agy-control` and `~/.local/bin/agy-headless`)
#   - Desktop shortcut (`~/.local/share/applications/agy-vm-control.desktop`)
#   - Optional (`--with-headless-guardrails`): systemd drop-in on `antigravity-cli-daemon.service`
#     enforcing NODE_OPTIONS=--max-old-space-size=3072, MemoryHigh=4G, MemoryMax=5500M, and agy-headless
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PORT="${AGY_CONTROL_PORT:-8765}"
HEAP_MB="${AGY_HEAP_CAP_MB:-3072}"
WITH_HEADLESS=0

for arg in "$@"; do
    case "$arg" in
        --with-headless-guardrails) WITH_HEADLESS=1 ;;
    esac
done

chmod +x "$REPO_DIR/app/server.py" \
         "$REPO_DIR/scripts/agy-control" \
         "$REPO_DIR/scripts/agy-headless" \
         "$REPO_DIR/scripts/agy-vm-optimizer.sh"

mkdir -p "$HOME/.local/bin" \
         "$HOME/.config/systemd/user" \
         "$HOME/.local/share/applications" \
         "$HOME/.local/share/icons/hicolor/scalable/apps"

ln -sf "$REPO_DIR/scripts/agy-control" "$HOME/.local/bin/agy-control"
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

if [[ "$WITH_HEADLESS" -eq 1 ]]; then
    ln -sf "$REPO_DIR/scripts/agy-headless" "$HOME/.local/bin/agy-headless"
    mkdir -p "$HOME/.config/systemd/user/antigravity-cli-daemon.service.d"
    cat > "$HOME/.config/systemd/user/antigravity-cli-daemon.service.d/10-agy-memory-safe.conf" << EOF
[Service]
Environment="NODE_OPTIONS=--max-old-space-size=${HEAP_MB}"
ExecStart=
ExecStart=${HOME}/.local/bin/agy-headless remote-control serve
MemoryHigh=4G
MemoryMax=5500M
OOMPolicy=kill
KillMode=control-group
EOF
    loginctl enable-linger "$USER" 2>/dev/null || true
fi

systemctl --user daemon-reload
systemctl --user enable --now agy-vm-dashboard.service

if [[ "$WITH_HEADLESS" -eq 1 ]] && systemctl --user list-unit-files antigravity-cli-daemon.service >/dev/null 2>&1; then
    systemctl --user restart antigravity-cli-daemon.service || true
fi

echo "✓ AGY & VM Memory Control installed and running at http://localhost:${PORT}"
echo "  Launch anytime with: agy-control"
