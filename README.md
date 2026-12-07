# AGY & VM Memory Control (`agy-vm-control`)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![CI](https://github.com/jwlehane/agy-vm-control/actions/workflows/ci.yml/badge.svg)](https://github.com/jwlehane/agy-vm-control/actions/workflows/ci.yml)
[![Python 3.10+ stdlib](https://img.shields.io/badge/Python-3.10%2B%20stdlib-3776ab.svg)](https://docs.python.org/3/library/)
[![Dependencies: Zero](https://img.shields.io/badge/Dependencies-Zero-10b981.svg)](#architecture)

A lightweight (`~15–25 MB` RAM, zero-dependency Python 3 stdlib) local telemetry dashboard, stateful issue ledger, and OOM guardrail toolkit for running both **Google Antigravity CLI (`agy`)** and **Antigravity GUI/IDE** reliably inside memory-constrained Linux VMs — **Googlebooks (Android 16 AVF Linux Terminal)**, **ChromeOS Crostini (`penguin`)**, **WSL2**, and small cloud devboxes.

---

## Why This Exists

Running Antigravity CLI sessions and/or the Antigravity GUI/IDE inside a 3–9 GiB Linux VM can trigger sudden kernel `global_oom` freezes or sluggish swap thrashing for five recurring reasons:

1. **CLI MCP Process Multiplication:** Interactive `agy` sessions with stdio MCP plugins can spawn dozens of child Node/`npx` processes (`1+ GiB` RSS) that stay resident even while idle.
2. **Antigravity GUI/IDE Sidecar Accumulation:** The Antigravity desktop IDE runs a language server (`ANTIGRAVITY_LS_ADDRESS`) alongside helper sidecars. When IDE windows crash, reload, or disconnect inside a VM, stale sidecars can remain pinned in RAM long after their parent language-server port has died.
3. **Headless Daemon Browser Overhead:** Background `agy remote-control serve` daemons inheriting browser MCP plugins can launch headless Chromium trees inside the guest VM.
4. **Uncapped V8 Heaps & Missing Cgroup Ceilings:** Without `NODE_OPTIONS=--max-old-space-size` and systemd cgroup v2 `MemoryHigh`/`MemoryMax` bounds, Node processes defer garbage collection until the kernel OOM-kills critical guest services.
5. **Suspended (`Ctrl+Z`) & Orphaned (`PPID=1`) Processes:** Suspending a CLI session or closing a terminal abruptly leaves stopped `agy` sessions and orphaned MCP servers holding memory indefinitely.

`agy-vm-control` monitors both CLI and GUI/IDE footprints, surfaces plain-English OOM risks in a host-forwarded browser UI (0 MB guest Chrome overhead), alerts inline inside active `agy` sessions, and provides safe 1-click and CLI remediation.

---

## Architecture

```mermaid
flowchart LR
    subgraph VM["Linux Guest VM (AVF / Crostini / WSL2 / Cloud)"]
        Probe["system_probe.py (4-Tier Adaptive Sizing)"]
        Server["server.py (Python 3 stdlib, ~15-25 MB RAM, 127.0.0.1:8765)"]
        CLI["agy-vm-clean (Reap, Sidecars, Disk, Headroom)"]
        Hook["agy-wall-hook.py (SessionStart / PreInvocation <15ms)"]
        Daemon["agy-headless (systemd cgroup v2: MemoryHigh/Max)"]
        IDE["Antigravity CLI + GUI/IDE (Language Server & Sidecars)"]

        Probe --> Server
        Probe --> Daemon
        IDE -->|"/proc + cgroup + PSI"| Server
        Daemon -->|"/sys/fs/cgroup"| Server
        Server -->|"Allowlisted Actions"| CLI
        Hook -.->|"Inline Pressure Warnings"| IDE
    end

    subgraph Host["Host OS Browser (0 MB Guest Chrome)"]
        UI["Live Dashboard / Pinned PWA (http://127.0.0.1:8765)"]
    end

    Server <-->|"Localhost Port Forwarding + CSRF Token"| UI
```

---

## Key Capabilities

- **Adaptive Hardware Probe & Headroom Review (`app/system_probe.py`):** Automatically probes VM RAM, swap, root disk (`/`), and vCPU count, assigns one of four sizing tiers (**Constrained** `<=3.5 GiB`, **Compact** `4–6.5 GiB`, **Standard** `7–12.5 GiB`, **Workstation** `16+ GiB`), and computes proportional V8 heap and cgroup ceilings. Inspect the exact math and apply hardware-safe custom overrides via the **Review Headroom** modal or `agy-vm-clean headroom`.
- **Zero-Guest-Browser Dashboard (`http://127.0.0.1:8765`):** Binds strictly to `127.0.0.1` and opens in the host OS browser (`url_forwarder_wrapper` on Android 16 AVF, `garcon-url-handler` on Crostini, `wslview` on WSL2, or `xdg-open` on desktop Linux). Installable as a PWA / shelf app and includes a narrow 3-gauge **Compact Mode** (`s`).
- **OOM Prevention Baseline (8 Live Checks):** Continuously verifies Single Headless Service, Cgroup Memory Caps, Zero Headless Chrome/MCPs, V8 Heap Cap, Swap Capacity, Root Disk Headroom, AGY Wall Alert Hook, and No Duplicate Hooks — each with plain-English status and 1-click remediation.
- **CLI + GUI/IDE Sidecar Monitoring:** Tracks interactive CLI sessions, headless `agy remote-control serve`, GUI language servers, and GUI sidecars. Automatically flags and safely reaps stale sidecars whose parent `ANTIGRAVITY_LS_ADDRESS` port is no longer listening, while redacting sensitive tokens from process views.
- **Inline Session Wall Alerts:** Registers a `<15ms`, fail-open `SessionStart` / `PreInvocation` hook in `~/.gemini/config/hooks.json` so resource warnings appear directly inside local and remote-control `agy` sessions.
- **Isolated Headless Profile (`scripts/agy-headless`):** Runs `agy remote-control serve` against `~/.local/share/agy-headless-home` with `mcpServers: {}` so auth, SSH, Git, and core skills remain available without spawning local stdio MCP trees (opt in per invocation via `AGY_ENABLE_CHROME_MCP=1`).

---

## Quickstart & Platform Setup Guide

### Standard Linux / Cloud VM / WSL2

Clone the repository and run the user-space installer:

```bash
git clone https://github.com/jwlehane/agy-vm-control.git ~/projects/agy-vm-control
cd ~/projects/agy-vm-control
bash install.sh
```

To also install systemd cgroup v2 limits (`MemoryHigh`/`MemoryMax`) and the isolated zero-MCP headless profile for `agy remote-control serve`:

```bash
bash install.sh --with-headless-guardrails
```

Open the dashboard anytime from a terminal:

```bash
agy-control
```

### Googlebook (Android 16 Linux Terminal / AVF)

Inside the Android 16 Linux Terminal VM (`debian` / AVF):

```bash
git clone https://github.com/jwlehane/agy-vm-control.git ~/projects/agy-vm-control
cd ~/projects/agy-vm-control
bash install.sh --with-headless-guardrails
agy-control
```

- `agy-control` uses the host URL forwarder to open `http://127.0.0.1:8765` directly in the host Chrome browser with zero guest Chromium RAM overhead.
- **Using `agy remote-control` on a Googlebook:** To prevent Android from suspending the Linux Terminal VM while the lid is open or running unattended remote sessions, set the **Terminal** app battery usage to **Unrestricted** in Android Settings, and enable **Stay awake** (in Developer Options) when plugged in for long sessions.

### ChromeOS Crostini (`penguin`)

Inside the Crostini `penguin` terminal:

```bash
git clone https://github.com/jwlehane/agy-vm-control.git ~/projects/agy-vm-control
cd ~/projects/agy-vm-control
bash install.sh --with-headless-guardrails
```

- **Automatic Startup:** `install.sh` runs `loginctl enable-linger "$USER"` and enables `agy-vm-dashboard.service` under `systemd --user`. Whenever `penguin` boots, the telemetry server starts automatically in the background on `127.0.0.1:8765`.
- **Launching the UI:**
  - **Linux apps menu:** Open **Launcher → Linux apps → AGY & VM Memory Control** (installed at `~/.local/share/applications/agy-vm-control.desktop`), which opens the dashboard in the ChromeOS host browser via `garcon-url-handler`.
  - **Pinned PWA (recommended for always-on monitoring):** In ChromeOS Chrome, visit `http://localhost:8765`, click the **Install** icon in the address bar (or **More tools → Create shortcut → Open as window**), and pin the app to your ChromeOS shelf. Press `s` to shrink it into a compact 3-gauge sidebar strip alongside your terminal or IDE.

### Clean Uninstall

Uninstall removes the systemd user service, cgroup drop-in, CLI symlinks, desktop shortcut, `agy-vm-control-wall` hook entry (preserving all other hooks in `~/.gemini/config/hooks.json`), and the managed block in `~/.bash_aliases` (preserving all other aliases):

```bash
bash uninstall.sh
```

To also delete saved state (`~/.local/state/agy-vm-control`) and the isolated headless profile (`~/.local/share/agy-headless-home`):

```bash
bash uninstall.sh --purge-state
```

---

## "What to Watch" Operator Guide

| Signal / Control | What It Measures | Healthy Range | When & How to Act |
| :--- | :--- | :--- | :--- |
| **VM RAM Pressure + PSI (`some avg10`)** | Active guest memory usage plus Linux Pressure Stall Information (`some avg10`, % of wall time at least one task stalled waiting on RAM in the last 10s). | RAM `< 75–82%` (tier-dependent) and PSI `avg10 < 5%` | If RAM crosses warning or PSI `>= 5%` (danger `>= 15%`), click **Reap Stopped & Orphan Processes** or run `agy-vm-clean reap`. |
| **Swap Utilization** | Configured anti-OOM swap buffer and active swap usage. | Swap capacity `>= 1.5 GiB` (Constrained) or `>= 4 GiB` (Compact+); low steady-state usage | Zero or tiny swap causes abrupt OOM kills during Node bursts. Rising swap alongside high PSI indicates active thrashing — close idle sessions or run `agy-vm-clean reap`. |
| **Headless Cgroup** | Live memory usage (`memory.current`) of `antigravity-cli-daemon.service` against its cgroup v2 `MemoryHigh` (soft throttle) and `MemoryMax` (hard kill ceiling). | Well below `MemoryHigh`, `0` MCP/Chrome children | If the daemon creeps near `MemoryHigh` or leaks MCP children, run `agy-vm-clean restart-rc`. |
| **OOM Prevention Baseline** | 8 live checks verifying headless service health, cgroup caps, zero headless MCPs, V8 heap cap, swap capacity, root disk headroom, wall alert hook, and clean `.bashrc`. | `8 / 8` passing | Expand the drawer and click the inline remediation button on any failing check. |
| **Review Headroom** | Transparent breakdown of your VM's probed tier, exact V8 heap and cgroup formulas, and reserved OS/kernel memory floor (`>= 384 MiB` or `12%` of RAM). | Auto-recommended, or validated custom override | Open **Review Headroom** in the dashboard (or run `agy-vm-clean headroom`) when you need higher heap/cgroup ceilings for heavy builds, or reset to auto defaults anytime. |
| **Stale GUI Sidecars** | Antigravity GUI/IDE helper processes whose parent `ANTIGRAVITY_LS_ADDRESS` port is no longer listening. | `0` stale sidecars | Flagged automatically in the dashboard and issue ledger. Reap safely without touching live IDE sessions via the dashboard button or `agy-vm-clean reap-sidecars`. |

---

## CLI Reference (`agy-vm-clean`)

All maintenance operations can be run from any local terminal or remote `agy` session:

```bash
agy-vm-clean status
agy-vm-clean reap
agy-vm-clean reap-sidecars
agy-vm-clean disk
agy-vm-clean deep-clean
agy-vm-clean restart-rc
agy-vm-clean audit
agy-vm-clean prune-agy
agy-vm-clean prune-agy --apply
agy-vm-clean probe
agy-vm-clean apply
agy-vm-clean headroom
agy-vm-clean headroom --heap 2048 --high 3072 --max 4096
agy-vm-clean headroom --reset
agy-vm-clean wall-test
```

| Subcommand | Description |
| :--- | :--- |
| `status` | Prints `free -h`, disk usage, probed hardware tier, effective headroom limits, headless cgroup telemetry, and top 5 memory processes. |
| `reap` | Safely reaps suspended (`Ctrl+Z`) `agy` sessions, stale automation Chrome trees, orphaned (`PPID=1`) MCP servers, and stale GUI sidecars. |
| `reap-sidecars` | Detects and terminates stale Antigravity GUI/IDE sidecar processes whose parent `ANTIGRAVITY_LS_ADDRESS` port is dead. |
| `disk` | Clears regenerable `npm`, `npx`, `pip`, and `nvm` caches plus stale `agy.*.old` backups. |
| `deep-clean` | Runs `disk` cleanup plus old logs, `apt` cache, systemd journal vacuuming, and storage recommendations. |
| `restart-rc` | Cleanly restarts the configured headless remote-control systemd user service (`AGY_DAEMON_UNIT`). |
| `audit` | Produces a full diagnostic report covering memory, swap, cgroup caps, startup hooks, and process footprints. |
| `prune-agy [--apply]` | Dry-runs (or with `--apply`, removes) stale Antigravity binary backups and safe temporary artifacts. |
| `probe` | Outputs the full JSON hardware probe and tier recommendation from `app/system_probe.py`. |
| `apply` | Applies effective V8 heap caps, systemd cgroup drop-in, CLI shims, `~/.bash_aliases` block, and the AGY wall hook. |
| `headroom` | Displays current headroom math (`--show`), sets validated custom limits (`--heap`, `--high`, `--max`), or restores auto-probed defaults (`--reset`). |
| `wall-test` | Broadcasts a test terminal wall message and previews the `agy-wall-hook.py` JSON payload. |

---

## Configuration (Environment Variables)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AGY_CONTROL_HOST` | `127.0.0.1` | Bind address (keep `127.0.0.1` for localhost-only access). |
| `AGY_CONTROL_PORT` | `8765` | Local TCP port (auto-forwarded to host `localhost:8765` on AVF, Crostini, and WSL2). |
| `AGY_DAEMON_UNIT` | `antigravity-cli-daemon.service` | `systemd --user` headless daemon unit monitored for cgroup telemetry and restarts. |
| `AGY_HEAP_CAP_MB` | *(auto-probed)* | Override default Node/V8 `--max-old-space-size` ceiling in MiB. |
| `AGY_MEM_HIGH_MB` | *(auto-probed)* | Override default cgroup v2 `MemoryHigh` in MiB during install. |
| `AGY_MEM_MAX_MB` | *(auto-probed)* | Override default cgroup v2 `MemoryMax` in MiB during install. |
| `AGY_WALL_INTERVAL_S` | `20` | Polling interval (seconds) for the background wall-alert watchdog thread. |
| `AGY_HEADLESS_KEEP_PLUGINS` | `conductor,google-antigravity-sdk,modern-web-guidance-plugin` | Comma-separated skill-only plugins kept enabled inside `agy-headless`. |
| `AGY_ENABLE_CHROME_MCP` | `0` | Set to `1` on an `agy-headless` invocation to opt in to full MCP plugins. |
| `AGY_CONTROL_STATE_DIR` | `${XDG_STATE_HOME:-~/.local/state}/agy-vm-control` | Directory for persisted system profile, headroom overrides, and issue ledger. |

---

## Keyboard Shortcuts

| Key | Action |
| :--- | :--- |
| `?` | Toggle the built-in Help & Operator Guide modal. |
| `r` | Immediately refresh all telemetry, gauges, and issue detectors. |
| `s` | Toggle **Compact Mode** (shows only the three primary gauges for sidebar/strip pinning). |

---

## Security Model

- **Localhost-Only Binding & DNS-Rebinding Defense:** Binds exclusively to `127.0.0.1` and strictly validates the HTTP `Host` header (`127.0.0.1` / `localhost`) on every request.
- **Per-Boot CSRF Protection:** Generates a cryptographic 192-bit random token (`secrets.token_hex(24)`) on every server boot and requires `X-AGY-Token` on all mutating `POST` endpoints (`/api/action`, `/api/issues/dismiss`, `/api/headroom`).
- **Fixed Command Allowlist:** `/api/action` maps symbolic keys to fixed argument arrays; no user-supplied shell strings are ever interpolated or executed.
- **Process Token Redaction:** Redacts bearer tokens, API keys, and sensitive environment/flag values before exposing process metadata in telemetry or UI views.
- **Server-Side Headroom Bounds:** `/api/headroom` enforces minimum OS/kernel memory reserves (`>= 384 MiB` or `12%` of RAM) so custom overrides cannot starve the guest kernel.

See [SECURITY.md](SECURITY.md) for the full security architecture and vulnerability reporting policy.

---

## Running Tests

Zero external packages are required to run the full test suite:

```bash
python3 -m unittest discover -s tests -v
```

---

## Companion Tools

- **Multi-Agent Auto-Detection (Claude Code / Claude RC):** If Claude Code (`claude`, `claude -rc` / `claude remote-control`, or `claude -p`) is running on the same VM, it is automatically tracked in **Active Agent Sessions & GUI Sidecars** (with workspace folder, subtree RSS, `NODE_OPTIONS` heap cap status, and suspended `Ctrl+Z` reaping) and exposed in `/api/status` (`claude_sessions`) with zero clutter when Claude is not present.
- **External Orchestrator / Board Admission Gating:** External task boards or schedulers can query `GET http://127.0.0.1:8765/api/status` or run `agy-vm-clean status --json` to inspect live RAM, PSI, swap, disk, and open issue counts before dispatching new agent workers.
- **`agy-sync`** *(optional)*: A separate companion tool for synchronizing Antigravity configurations, skills, and add-ons across multiple machines. If `agy-sync` is detected on `$PATH` (or in `~/.local/bin/agy-sync`), `agy-vm-control` automatically enables a read-only **Check Add-on Sync** (`agy-sync --dry-run`) action in the dashboard.

---

## License

Licensed under the [MIT License](LICENSE). See [CONTRIBUTING.md](CONTRIBUTING.md) if you would like to contribute.

---

<sub>Provenance: Authored with Google Antigravity Assistant • Origin host: `jlc-googlebook` • Timestamp: `2026-12-06T06:05:00Z` • Conversation ID: `8e542eca-25e2-4fe4-90ca-84ae01523612`</sub>
