# AGY & VM Memory Control (`agy-vm-control`)

A lightweight (`~12 MB` RAM, zero-dependency Python 3 stdlib), dockable visual health dashboard, stateful issue/resolution ledger, and OOM guardrail toolkit for running **Google Antigravity CLI (`agy`)** safely inside memory-constrained Linux VMs (**Android 16 AVF / Googlebooks**, **ChromeOS Crostini**, **WSL2**, and **8 GB cloud devboxes**).

---

## Why This Exists: The Problem We Solved

Modern agentic CLI workflows don't run as a single small process. On an **8–9 GiB Linux VM**, a naive setup quickly hits kernel `global_oom` freezes and full-VM lockups due to five compounding failure modes:

1. **MCP Process Multiplication (`npx` Storm):** A single `agy` session configured with popular MCP plugins (`chrome-devtools-mcp`, `firebase`, `cloud-run`, `stitch`, `google-drive`, `google-workspace`, etc.) can spawn **20+ child Node/`npx` processes (~1.2–1.8 GiB RSS)**—even when sitting completely idle.
2. **Headless Browser Spikes:** Background daemons (`agy remote-control serve`) or autonomous workers inheriting `chrome-devtools-mcp` can trigger headless/GUI Chrome trees (`1.5+ TB` virtual address space, hundreds of MiB RSS) inside the guest VM.
3. **Overlapping Startup Hooks:** Mixing `.bashrc` background autostart snippets with `systemd --user` daemons, boot-sync units, and cron/timers causes duplicate `agy` trees on boot or wake-from-sleep—and `agy remote-control start` overwrites direct edits to `antigravity-cli-daemon.service`.
4. **Uncapped V8 Heaps & Missing Cgroup Ceilings:** Without `NODE_OPTIONS=--max-old-space-size` and cgroup v2 `MemoryHigh`/`MemoryMax` limits, Node MCP servers delay garbage collection until the Linux kernel OOM-kills critical guest services.
5. **Suspended (`Ctrl+Z`) & Orphaned (`PPID=1`) Leaks:** Suspending a CLI session with `Ctrl+Z` (`T`-state) or closing a terminal abruptly can leave `300–500+ MiB` of stopped `agy` and orphaned MCP servers pinned in RAM indefinitely.

---

## What `agy-vm-control` Provides

### 1. Three-Layer Anti-OOM Architecture
* **Layer 1 — Isolated Headless Profile (`scripts/agy-headless`):** Runs `agy remote-control serve` and headless `-p` jobs against `~/.local/share/agy-headless-home`, symlinking auth tokens, `.ssh`, `.gitconfig`, and workspaces while keeping **0 local stdio MCPs / 0 Chrome processes** (cutting idle headless daemon usage from `~1.2 GiB / 226 tasks` down to `~120–300 MiB / ~25 tasks`). Set `AGY_ENABLE_CHROME_MCP=1` whenever browser MCPs are explicitly needed.
* **Layer 2 — V8 Heap Cap (`NODE_OPTIONS=--max-old-space-size=3072`):** Exported for both headless units and interactive shells so Node processes garbage-collect well before exhausting guest RAM.
* **Layer 3 — Cgroup v2 Service Ceilings + NVMe Swap Cushion:** Persistent systemd drop-in (`MemoryHigh=4G`, `MemoryMax=5500M`, `KillMode=control-group`) ensures runaway headless workloads throttle and restart cleanly inside their cgroup instead of OOM-killing the VM, backed by `zram` + NVMe `/swapfile`.

### 2. Dockable "Long-and-Skinny" Visual App (`~12 MB` RSS, Zero Guest Chrome)
* **Host Browser Forwarding (`0 MB` VM Browser Overhead):** Listens strictly on `127.0.0.1:8765` and opens directly in the **host** OS browser (`url_forwarder_wrapper` on Android 16 AVF / Googlebooks, `garcon-url-handler` on Crostini, `wslview` on WSL2, or `xdg-open` on Linux desktops). Installable as a standalone **PWA shelf/desktop app**.
* **Designed for Docked / Long-and-Skinny Windows:**
  * Automatically compacts rings, typography, and spacing when resized into a **wide horizontal top/bottom strip** or a **narrow vertical side-dock** so all **3 core widgets** (*VM RAM Pressure*, *Swap Anti-OOM*, *Headless Cgroup*) stay crisp and readable with zero horizontal scrollbars.
  * Includes a 1-click **`◫ Strip` mode** (hotkey `s`) that hides below-the-fold panels so the window acts as a pure 3-gauge telemetry bar.
* **Dynamic Stateful Issues & Resolutions Ledger:**
  * Continuously detects real machine anomalies (*suspended `Ctrl+Z` sessions*, *detached `PPID=1` orphan MCPs*, *elevated RAM/PSI pressure*, *headless cgroup drift*, *unexpected headless MCP children*, and optional *stale Kanban polls*).
  * **Dynamic Top-Right Status Button:** Live counter (`N Issues Need Resolution` vs `0 Open • N Resolved`) that expands Strip Mode if needed and scrolls straight to open issues.
  * **1-Click Inline Fixes & Dismissible History:** Trigger `Reap` or `Restart` right on an open issue card; once cleared, the card flips to `RESOLVED` with timestamp + freed memory, and can be dismissed individually (`✕ Dismiss`) or in bulk (`Clear Resolved`).
* **Built-In `? Help` Menu & Safe 1-Click Script Runner:**
  * Press `?` or click **`? Help`** for an in-app guide to metrics, guardrails, CLI commands, and hotkeys.
  * Per-session CSRF-protected (`X-GB-Token`) + `Host`-validated runner for allowlisted maintenance scripts only (never arbitrary shell strings).

### 3. First-Launch System Probe, AGY Wall Alerts & Remote Session Cleanup
* **Adaptive Hardware Probe (`app/system_probe.py`):** Automatically probes RAM, swap, root disk (`/`), and vCPU count on install / first launch, selects the appropriate sizing tier (e.g., `2–3 GiB Ultra-Lean VM` vs `8–12 GiB Standard VM`), and computes safe `NODE_OPTIONS`, `MemoryHigh`, `MemoryMax`, and alert thresholds — all viewable and 1-click applicable from the UI (`⚡ Apply Recommended`).
* **Wall-Style Alerts Inside AGY Sessions (`scripts/agy-wall-hook.py`):** Installs a lightweight (`<15ms`, fail-open) `SessionStart` + `PreInvocation` hook in `~/.gemini/config/hooks.json` (and symlinks it into headless `agy remote-control` sessions). When RAM, swap, PSI, cgroup, or root disk approaches limits, it injects an inline **SYSTEM WALL ALERT** banner directly into the active AGY session (including remote-control web/mobile sessions) alongside local `wall` broadcasts.
* **In-Session Cleanup CLI (`agy-vm-clean`):** Run `agy-vm-clean status`, `agy-vm-clean reap`, `agy-vm-clean disk` (clears `~/.npm/_npx`, `~/.npm/_cacache`, `~/.cache/pip`), `agy-vm-clean restart-rc`, `agy-vm-clean probe`, `agy-vm-clean apply`, or `agy-vm-clean wall-test` from any local or remote `agy` session.

---

## Quickstart (Portable Install on Any Linux VM)

```bash
git clone https://github.com/jwlehane/agy-vm-control.git ~/projects/agy-vm-control
cd ~/projects/agy-vm-control

# Install dashboard service + CLI launcher + desktop shortcut:
bash install.sh

# Or also install the systemd drop-in + isolated profile for headless `agy remote-control serve`:
bash install.sh --with-headless-guardrails
```

Open the visual app anytime from your terminal or app launcher:

```bash
agy-control
```

To pin as a standalone shelf/desktop app in Chrome: click the **Install App** icon in the `http://localhost:8765` address bar (or **⋮ → Cast, save, and share → Install page as app...**) and **Pin to shelf**.

---

## Configuration (Environment Variables)

All paths and thresholds auto-detect the current user, UID, and host capabilities—no hardcoded usernames or hostnames:

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AGY_CONTROL_HOST` | `127.0.0.1` | Bind address (keep `127.0.0.1` for localhost-only security) |
| `AGY_CONTROL_PORT` | `8765` | Local TCP port (auto-forwarded to host `localhost:8765` on AVF/Crostini/WSL2) |
| `AGY_DAEMON_UNIT` | `antigravity-cli-daemon.service` | `systemd --user` headless daemon unit monitored for cgroup telemetry |
| `AGY_HEAP_CAP_MB` | `3072` | Node/V8 `--max-old-space-size` ceiling (MiB) |
| `AGY_ENABLE_CHROME_MCP` | `0` | Set to `1` on a `agy-headless` invocation to opt in to full browser MCPs |

*Optional Integrations:* If `~/.local/bin/board` (`jlc-machinery` Kanban CLI) or `agy-sync` are installed on the machine, the dashboard automatically enables live Kanban poll monitoring and sync buttons; on standard machines without them, it adapts cleanly to standard daemon log controls.

---

## Keyboard Shortcuts (In App)

* `?` — Open / close Help & Quick Reference modal
* `s` — Toggle compact **3-Widget Strip Mode**
* `r` — Refresh telemetry immediately
* `Esc` — Close active modal dialog

---

## Security Model

* **Strict Localhost Binding:** Binds exclusively to `127.0.0.1` and validates the HTTP `Host` header (`127.0.0.1` / `localhost`) to block DNS-rebinding attacks.
* **CSRF Protection:** Generates a cryptographic 192-bit random token per server boot and requires `X-GB-Token` on all `POST` endpoints (`/api/action`, `/api/issues/dismiss`).
* **Fixed Command Allowlist:** `/api/action` maps symbolic action keys (`reap`, `audit`, `prune-check`, `restart-rc`, `daemon-logs`) to fixed argument arrays—no user-supplied shell strings are ever executed.
* **Zero Credentials Stored:** Isolated headless configs never duplicate MCP bearer tokens (`mcpServers: {}`), and `.gitignore` blocks `.env`, keys, tokens, and runtime state ledgers.

---

<sub>Provenance: Authored & updated with Google Antigravity Assistant • Origin host: `jlc-googlebook` • Timestamp: `2026-12-05T14:46:00Z` • Conversation ID: `13e35b56-9387-47aa-9667-0e5660418a18`</sub>
