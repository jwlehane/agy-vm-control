# AGY & VM Memory Control (`agy-vm-control`)

A lightweight (`~12–24 MB` RAM, zero-dependency Python 3 stdlib) local telemetry dashboard, stateful issue ledger, and OOM guardrail toolkit for running **Google Antigravity CLI (`agy`)** reliably inside memory-constrained Linux VMs (**ChromeOS Crostini**, **Android 16 AVF**, **WSL2**, and small cloud devboxes).

---

## Why This Exists

Running multiple `agy` sessions alongside Node-based MCP servers inside a 2–12 GiB Linux VM can quickly trigger kernel `global_oom` freezes due to:

1. **MCP Process Multiplication:** Interactive CLI sessions with stdio MCP plugins can spawn dozens of child Node/`npx` processes (`1+ GiB` RSS) even when idle.
2. **Headless Browser Overhead:** Background daemons (`agy remote-control serve`) inheriting browser MCP plugins can launch headless Chromium trees inside the guest VM.
3. **Uncapped V8 Heaps & Missing Cgroup Limits:** Without `NODE_OPTIONS=--max-old-space-size` and systemd cgroup v2 `MemoryHigh`/`MemoryMax` ceilings, Node processes delay garbage collection until the kernel OOM-kills critical guest services.
4. **Suspended (`Ctrl+Z`) & Orphaned (`PPID=1`) Processes:** Suspending a CLI session or closing a terminal abruptly can leave stopped `agy` sessions and orphaned MCP servers pinned in RAM indefinitely.

---

## Key Capabilities

### 1. Adaptive Memory Guardrails & Headroom Review
- **Automatic Hardware Probe (`app/system_probe.py`):** Probes VM RAM, swap, root disk (`/`), and vCPU count on install/startup, assigns a sizing tier (`Constrained <= 3.5 GiB`, `Compact 4–6.5 GiB`, `Standard 7–12.5 GiB`, `Workstation 16+ GiB`), and calculates proportional limits for:
  - Node V8 heap (`NODE_OPTIONS=--max-old-space-size`)
  - Systemd cgroup v2 soft throttle (`MemoryHigh`) and hard ceiling (`MemoryMax`)
  - RAM and disk alert thresholds
- **Transparent Headroom Review & Safe Override:** Open **Review Headroom** in the dashboard (or run `agy-vm-clean headroom`) to inspect the exact sizing formula, see how much RAM is reserved for the kernel and interactive terminals, and raise or reset limits within hardware-safe bounds.
- **Isolated Headless Profile (`scripts/agy-headless`):** Runs `agy remote-control serve` against `~/.local/share/agy-headless-home` with `mcpServers: {}`, keeping auth, SSH, Git, and core skills intact without spawning local stdio MCP trees. Opt in to full MCPs per invocation with `AGY_ENABLE_CHROME_MCP=1`.

### 2. Local Web Dashboard (`~12–24 MB` RSS, Zero Guest Browser)
- **Host Browser Forwarding:** Binds strictly to `127.0.0.1:8765` and opens in the **host** OS browser (`garcon-url-handler` on Crostini, `url_forwarder_wrapper` on Android 16 AVF, `wslview` on WSL2, or `xdg-open` on Linux desktops).
- **Compact & Responsive Layout:** Resizes cleanly into a narrow vertical sidebar or short horizontal bar; press `s` to toggle **Compact Mode** (three primary gauges only).
- **Stateful Issue & Resolution Ledger:** Detects suspended (`Ctrl+Z`) sessions, orphaned `PPID=1` MCP servers, elevated RAM/PSI pressure, low disk headroom, missing cgroup limits, and duplicate `.bashrc` startup hooks, with inline remediation and dismissible resolution history.

### 3. In-Session Wall Alerts & Cleanup CLI
- **AGY Session Hook (`scripts/agy-wall-hook.py`):** Registers a lightweight (`<15ms`, fail-open) `SessionStart` + `PreInvocation` hook in `~/.gemini/config/hooks.json` that surfaces resource warnings directly inside local and remote-control `agy` sessions.
- **Cleanup & Headroom CLI (`agy-vm-clean`):**
  ```bash
  agy-vm-clean status
  agy-vm-clean headroom
  agy-vm-clean headroom --heap 1536 --high 1792 --max 2304
  agy-vm-clean headroom --reset
  agy-vm-clean reap
  agy-vm-clean disk
  agy-vm-clean deep-clean
  agy-vm-clean restart-rc
  agy-vm-clean audit
  agy-vm-clean wall-test
  ```

---

## Installation & Removal

```bash
git clone https://github.com/jwlehane/agy-vm-control.git ~/projects/agy-vm-control
cd ~/projects/agy-vm-control

# Install dashboard service, CLI tools, desktop shortcut, and AGY wall hook:
bash install.sh

# Also install systemd cgroup v2 limits + isolated headless profile for `agy remote-control serve`:
bash install.sh --with-headless-guardrails
```

Launch the dashboard anytime from a terminal or the **Linux apps** menu:
```bash
agy-control
```

To uninstall cleanly (preserving state files by default, or pass `--purge-state` to remove them):
```bash
bash uninstall.sh
```

---

## Configuration (Environment Variables)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `AGY_CONTROL_HOST` | `127.0.0.1` | Bind address (keep `127.0.0.1` for localhost-only access) |
| `AGY_CONTROL_PORT` | `8765` | Local TCP port (auto-forwarded to host `localhost:8765` on Crostini/AVF/WSL2) |
| `AGY_DAEMON_UNIT` | `antigravity-cli-daemon.service` | `systemd --user` headless daemon unit monitored for cgroup telemetry |
| `AGY_HEAP_CAP_MB` | *(auto-probed)* | Override default Node/V8 `--max-old-space-size` ceiling (MiB) |
| `AGY_HEADLESS_KEEP_PLUGINS` | `conductor,google-antigravity-sdk,modern-web-guidance-plugin` | Comma-separated skill-only plugins kept enabled in `agy-headless` |
| `AGY_ENABLE_CHROME_MCP` | `0` | Set to `1` on an `agy-headless` invocation to opt in to full MCP plugins |

### Optional Companion Tools
- **`agy-sync`:** If you use `agy-sync` to synchronize AGY add-ons/skills across machines, `agy-vm-control` automatically detects it on `$PATH` and enables a read-only **Check Add-on Sync** (`agy-sync --dry-run`) action in the dashboard.

---

## Testing

Zero external dependencies are required to run the test suite:

```bash
python3 -m unittest discover -s tests -v
```

---

## Security Model

- **Localhost-Only Binding:** Binds exclusively to `127.0.0.1` and validates the HTTP `Host` header (`127.0.0.1` / `localhost`) to block DNS-rebinding attacks.
- **CSRF Protection:** Generates a cryptographic 192-bit random token per server boot and requires `X-AGY-Token` on all `POST` endpoints (`/api/action`, `/api/issues/dismiss`, `/api/headroom`).
- **Fixed Command Allowlist:** `/api/action` maps symbolic action keys to fixed argument arrays; no user-supplied shell strings are ever executed.
- **Server-Side Headroom Bounds:** `/api/headroom` validates all user-supplied limits against hardware-safe ceilings so the kernel and interactive terminals retain a minimum memory reserve.

---

<sub>Provenance: Authored & updated with Google Antigravity Assistant • Origin host: `jlc-googlebook` • Timestamp: `2026-12-05T17:42:00Z` • Conversation ID: `8e542eca-25e2-4fe4-90ca-84ae01523612`</sub>
