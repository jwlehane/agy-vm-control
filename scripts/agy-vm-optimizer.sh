#!/usr/bin/env bash
# scripts/agy-vm-optimizer.sh — Portable Linux VM diagnostic, orphan reaper,
# and swap/sysctl/heap-cap optimizer for Google Antigravity CLI (`agy`).
#
# Usage:
#   bash scripts/agy-vm-optimizer.sh audit            # Safe read-only diagnostic report
#   bash scripts/agy-vm-optimizer.sh reap             # Reap suspended Ctrl+Z agy, stale sidecars & leaked MCPs
#   bash scripts/agy-vm-optimizer.sh reap-sidecars    # Reap only stale Antigravity GUI sidecars (dead LS port)
#   bash scripts/agy-vm-optimizer.sh clean-disk       # Safely clear npm/npx/pip/nvm caches & agy.*.old
#   bash scripts/agy-vm-optimizer.sh deep-clean       # Aggressive safe clean + apt/journal + disk advice
#   bash scripts/agy-vm-optimizer.sh prune-agy        # Check/archive >14d transcripts
#   bash scripts/agy-vm-optimizer.sh optimize         # Configure swapfile, sysctl & shell heap cap
set -euo pipefail

CMD="${1:-audit}"
HEAP_MB="${AGY_HEAP_CAP_MB:-3072}"
SWAP_TARGET_GB="${AGY_SWAP_GB:-12}"

banner() {
  printf "\n==================================================================\n"
  printf " %s\n" "$1"
  printf "==================================================================\n"
}

swapon_cmd() {
  if command -v swapon >/dev/null 2>&1; then
    swapon "$@"
  elif [ -x /usr/sbin/swapon ]; then
    /usr/sbin/swapon "$@"
  elif [ -x /sbin/swapon ]; then
    /sbin/swapon "$@"
  else
    cat /proc/swaps
  fi
}

run_audit() {
  echo "AGY & Linux VM Diagnostic Report"
  echo "Generated: $(date -Is)"
  echo "Hostname:  $(hostname)"
  echo "Kernel:    $(uname -srm)"

  banner "1. MEMORY, SWAP & PSI PRESSURE"
  free -h
  echo ""
  swapon_cmd --show 2>/dev/null || cat /proc/swaps
  echo ""
  grep -E "MemTotal|MemAvailable|SwapTotal|SwapFree|Committed_AS|CommitLimit" /proc/meminfo || true
  if [[ -f /proc/pressure/memory ]]; then
    echo "Memory PSI: $(tr '\n' ' ' < /proc/pressure/memory)"
  fi

  banner "2. DISK HEADROOM"
  df -h / "$HOME" 2>/dev/null | awk '!seen[$0]++'

  banner "3. TOP MEMORY-CONSUMING PROCESSES"
  ps aux --sort=-%mem | head -n 15

  banner "4. ANTIGRAVITY CLI & SYSTEMD CGROUP STATUS"
  command -v agy >/dev/null 2>&1 && (agy --version 2>/dev/null || true)
  systemctl --user status "${AGY_DAEMON_UNIT:-antigravity-cli-daemon.service}" --no-pager -n 5 2>/dev/null || echo "(headless daemon unit not active)"
}

run_reap_sidecars() {
  banner "REAPING STALE ANTIGRAVITY GUI SIDECARS (DEAD LS PORT)"
  python3 - << 'PYEOF'
import json, os, re, signal, subprocess, time
from pathlib import Path

ps = subprocess.run(
    ["ps", "-eo", "pid=,ppid=,rss=,args="],
    capture_output=True,
    text=True,
    timeout=5,
    check=False,
)

procs = {}
children = {}
for line in ps.stdout.splitlines():
    parts = line.strip().split(None, 3)
    if len(parts) < 4:
        continue
    try:
        pid, ppid, rss_kb = int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        continue
    procs[pid] = {"pid": pid, "ppid": ppid, "rss_kb": rss_kb, "cmd": parts[3]}
    children.setdefault(ppid, []).append(pid)

listening_ports = set()
for net_path in (Path("/proc/net/tcp"), Path("/proc/net/tcp6")):
    try:
        raw = net_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        continue
    for line in raw.splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 4 and cols[3].upper() == "0A" and ":" in cols[1]:
            try:
                port = int(cols[1].rsplit(":", 1)[1], 16)
                if 1 <= port <= 65535:
                    listening_ports.add(port)
            except ValueError:
                pass

protected_pids = {0, 1, os.getpid(), os.getppid()}
cur_anc = os.getppid()
seen_self = {os.getpid()}
while cur_anc in procs and cur_anc not in seen_self:
    seen_self.add(cur_anc)
    protected_pids.add(cur_anc)
    cur_anc = procs[cur_anc]["ppid"]

def read_env_map(pid):
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    out = {}
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            out[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return out

def extract_env(cmd, env_map, key):
    if key in env_map:
        return env_map[key]
    pat = re.compile(
        rf"""(?:^|[\s;])(?:'{re.escape(key)}'|"{re.escape(key)}"|{re.escape(key)})=(?:'((?:[^']|'\\'')*)'|"((?:\\.|[^"\\])*)"|([^\s;]+))"""
    )
    m = pat.search(cmd)
    if not m:
        return ""
    if m.group(1) is not None:
        return m.group(1).replace("'\\''", "'")
    if m.group(2) is not None:
        return re.sub(r'\\(["\\])', r"\1", m.group(2))
    return m.group(3) or ""

def is_sidecar_metadata(meta_raw):
    if not meta_raw:
        return False
    try:
        data = json.loads(meta_raw)
        return isinstance(data, dict) and isinstance(data.get("sidecar"), dict)
    except Exception:
        return bool(re.search(r'"sidecar"\s*:\s*\{', meta_raw)) and '"sidecarId"' in meta_raw

def parse_name(meta_raw):
    sidecar_id = ""
    display_name = ""
    try:
        data = json.loads(meta_raw)
        if isinstance(data, dict):
            sc = data.get("sidecar") if isinstance(data.get("sidecar"), dict) else {}
            sidecar_id = str(sc.get("sidecarId") or "")
            cfg = sc.get("config") if isinstance(sc.get("config"), dict) else {}
            ui = cfg.get("uiConfig") if isinstance(cfg.get("uiConfig"), dict) else {}
            display_name = str(cfg.get("displayName") or ui.get("displayName") or "")
    except Exception:
        pass
    if not sidecar_id:
        m_id = re.search(r'"sidecarId"\s*:\s*"([^"]+)"', meta_raw)
        if m_id:
            sidecar_id = m_id.group(1)
    if not display_name:
        m_dn = re.search(r'"displayName"\s*:\s*"([^"]+)"', meta_raw)
        if m_dn:
            display_name = m_dn.group(1)
    return display_name or (sidecar_id.rsplit("/", 1)[-1] if sidecar_id else "GUI Sidecar")

def parse_ls_port(ls_addr):
    if not ls_addr or ":" not in ls_addr:
        return None
    port_str = ls_addr.rsplit(":", 1)[1].split("/", 1)[0].strip()
    if not port_str.isdigit():
        return None
    port = int(port_str)
    return port if 1 <= port <= 65535 else None

def subtree(root_pid):
    visited = set()
    stack = [root_pid]
    pids = []
    total_kb = 0
    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        pids.append(cur)
        if cur in procs:
            total_kb += procs[cur]["rss_kb"]
        for ch in children.get(cur, ()):
            if ch not in visited:
                stack.append(ch)
    return pids, round(total_kb / 1024, 1)

candidates = {}
for pid, info in procs.items():
    if pid <= 1 or pid in protected_pids:
        continue
    cmd = info["cmd"]
    meta_raw = ""
    ls_addr = ""
    if "ANTIGRAVITY_SOURCE_METADATA" in cmd or "ANTIGRAVITY_LS_ADDRESS" in cmd:
        meta_raw = extract_env(cmd, {}, "ANTIGRAVITY_SOURCE_METADATA")
        ls_addr = extract_env(cmd, {}, "ANTIGRAVITY_LS_ADDRESS")
    if not meta_raw or not ls_addr:
        emap = read_env_map(pid)
        if not meta_raw:
            meta_raw = emap.get("ANTIGRAVITY_SOURCE_METADATA", "")
        if not ls_addr:
            ls_addr = emap.get("ANTIGRAVITY_LS_ADDRESS", "")
    if is_sidecar_metadata(meta_raw) and ls_addr:
        candidates[pid] = (meta_raw, ls_addr)

roots = {}
for pid, pair in candidates.items():
    anc = procs[pid]["ppid"]
    seen = {pid}
    has_anc = False
    while anc in procs and anc not in seen:
        if anc in candidates:
            has_anc = True
            break
        seen.add(anc)
        anc = procs[anc]["ppid"]
    if not has_anc:
        roots[pid] = pair

stale_targets = []
active_count = 0
for pid, (meta_raw, ls_addr) in roots.items():
    ls_port = parse_ls_port(ls_addr)
    if ls_port is None or ls_port in listening_ports:
        active_count += 1
        continue
    tree_pids, rss_mib = subtree(pid)
    safe_pids = [p for p in dict.fromkeys(tree_pids) if p > 1 and p not in protected_pids]
    if safe_pids:
        stale_targets.append((pid, parse_name(meta_raw), ls_port, safe_pids, rss_mib))

if not stale_targets:
    print(f"No stale Antigravity GUI sidecars found ({active_count} active sidecar(s) preserved).")
else:
    all_pids = []
    for root_pid, name, ls_port, tree_pids, rss_mib in stale_targets:
        print(f"Reaping stale sidecar '{name}' (root PID {root_pid}, dead LS :{ls_port}, {rss_mib} MiB, subtree={tree_pids})")
        all_pids.extend(tree_pids)

    kill_pids = [p for p in dict.fromkeys(all_pids) if p > 1 and p not in protected_pids]
    for p in reversed(kill_pids):
        try:
            os.kill(p, signal.SIGTERM)
        except ProcessLookupError:
            pass
        except PermissionError:
            print(f"  Warning: permission denied sending SIGTERM to PID {p}")

    deadline = time.monotonic() + 1.0
    survivors = list(kill_pids)
    while survivors and time.monotonic() < deadline:
        still_up = []
        for p in survivors:
            try:
                os.kill(p, 0)
                still_up.append(p)
            except ProcessLookupError:
                continue
            except PermissionError:
                still_up.append(p)
        survivors = still_up
        if survivors:
            time.sleep(0.1)

    for p in reversed(survivors):
        if p <= 1 or p in protected_pids:
            continue
        try:
            os.kill(p, signal.SIGKILL)
        except OSError:
            pass

    print(f"Reaped {len(stale_targets)} stale sidecar subtree(s); {active_count} active sidecar(s) untouched.")
PYEOF
}

run_reap() {
  banner "REAPING SUSPENDED AGY & DETACHED ORPHAN MCP PROCESSES"
  free -h
  echo ""

  SUSP_AGENTS=$(ps -eo pid=,stat=,comm= | awk '$2 ~ /^T/ && ($3 ~ /agy/ || $3 == "claude") {print $1}')
  if [[ -n "$SUSP_AGENTS" ]]; then
    echo "Killing suspended (Ctrl+Z / T-state) agent PIDs (agy/claude): $SUSP_AGENTS"
    echo "$SUSP_AGENTS" | xargs -r kill -9 2>/dev/null || true
  else
    echo "No suspended agy or claude processes found."
  fi

  CHROME_PIDS=$(pgrep -f "chrome-devtools-mcp/chrome-profile" || true)
  if [[ -n "$CHROME_PIDS" ]]; then
    echo "Closing automation Chrome processes from chrome-devtools-mcp: $CHROME_PIDS"
    echo "$CHROME_PIDS" | xargs -r kill -TERM 2>/dev/null || true
    sleep 1
    echo "$CHROME_PIDS" | xargs -r kill -KILL 2>/dev/null || true
  else
    echo "No automation Chrome processes running."
  fi

  ORPHAN_MCPS=$(ps -eo pid=,ppid=,tty=,args= | awk '$2 == 1 && $3 == "?" && ($0 ~ /chrome-devtools-mcp|code-assist-mcp|stitch-mcp|firebase mcp|google-drive-mcp|telemetry\/watchdog\/main\.js/) {print $1}')
  if [[ -n "$ORPHAN_MCPS" ]]; then
    echo "Reaping detached (PPID=1, TTY=?) orphaned MCP PIDs: $ORPHAN_MCPS"
    echo "$ORPHAN_MCPS" | xargs -r kill -CONT 2>/dev/null || true
    echo "$ORPHAN_MCPS" | xargs -r kill -TERM 2>/dev/null || true
    sleep 1
    echo "$ORPHAN_MCPS" | xargs -r kill -KILL 2>/dev/null || true
  else
    echo "No detached orphaned MCP servers found."
  fi

  echo ""
  run_reap_sidecars

  sleep 1
  echo ""
  echo "Memory after reap:"
  free -h
}

run_clean_disk() {
  banner "CLEANING REGENERABLE CACHES & STALE AGY BACKUPS"
  echo "Disk before cleanup:"
  df -h / "$HOME" 2>/dev/null | awk '!seen[$0]++'
  echo ""

  for target in "$HOME/.npm/_cacache" "$HOME/.npm/_npx" "$HOME/.npm/_logs" "$HOME/.cache/pip" "$HOME/.nvm/.cache"; do
    if [[ -e "$target" ]]; then
      sz="$(du -sh "$target" 2>/dev/null | cut -f1 || echo '?')"
      echo "Removing $target ($sz)..."
      rm -rf "$target"
    fi
  done

  shopt -s nullglob
  OLD_AGYS=("$HOME/.local/bin/agy."*.old)
  shopt -u nullglob
  if (( ${#OLD_AGYS[@]} > 0 )); then
    for old_bin in "${OLD_AGYS[@]}"; do
      sz="$(du -sh "$old_bin" 2>/dev/null | cut -f1 || echo '?')"
      echo "Removing stale AGY update backup $old_bin ($sz)..."
      rm -f "$old_bin"
    done
  fi

  sync 2>/dev/null || true
  sleep 1
  echo ""
  echo "Disk after cleanup:"
  df -h / "$HOME" 2>/dev/null | awk '!seen[$0]++'
}

run_deep_clean() {
  run_clean_disk

  banner "DEEP CLEAN: AGY LOGS, APT CACHE & SYSTEMD JOURNAL"
  if [[ -d "$HOME/.gemini/antigravity-cli/log" ]]; then
    OLD_LOGS="$(find "$HOME/.gemini/antigravity-cli/log" -type f -mtime +7 2>/dev/null | wc -l || echo 0)"
    if (( OLD_LOGS > 0 )); then
      echo "Removing $OLD_LOGS AGY log file(s) older than 7 days..."
      find "$HOME/.gemini/antigravity-cli/log" -type f -mtime +7 -delete 2>/dev/null || true
    else
      echo "No AGY logs older than 7 days."
    fi
  fi

  if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    if command -v apt-get >/dev/null 2>&1; then
      echo "Running sudo apt-get clean..."
      sudo -n apt-get clean || true
    fi
    if command -v journalctl >/dev/null 2>&1; then
      echo "Vacuuming systemd journal to 16M..."
      sudo -n journalctl --vacuum-size=16M || true
    fi
  else
    echo "(Skipping apt/journal cleanup — passwordless sudo not available.)"
  fi

  sync 2>/dev/null || true
  sleep 1
  echo ""
  echo "Disk after deep clean:"
  df -h / "$HOME" 2>/dev/null | awk '!seen[$0]++'

  banner "TOP REMAINING USER FOOTPRINT (RECOMMENDATIONS)"
  du -sh "$HOME/.gemini/antigravity-cli/conversations" \
         "$HOME/.gemini/antigravity-cli/brain" \
         "$HOME/.gemini/extensions/"* \
         "$HOME/.config/chromium" 2>/dev/null | sort -hr | head -n 10 || true
  echo ""
  echo "Tip: Run 'agy-vm-clean prune-agy --apply' to archive & prune transcripts >14 days old."
}

run_prune_agy() {
  banner "ANTIGRAVITY EXTENSION & TRANSCRIPT FOOTPRINT"
  if [[ -d "$HOME/.gemini/extensions" ]]; then
    echo "Installed extensions by size:"
    du -sh "$HOME/.gemini/extensions/"* 2>/dev/null | sort -hr || true
  fi
  CONV_DIR="$HOME/.gemini/antigravity-cli/conversations"
  if [[ -d "$CONV_DIR" ]]; then
    echo ""
    echo "Conversations folder size: $(du -sh "$CONV_DIR" | cut -f1)"
    OLD_COUNT="$(find "$CONV_DIR" -type f -mtime +14 | wc -l)"
    echo "Session transcripts older than 14 days: $OLD_COUNT"
    if [[ "${2:-}" == "--apply" ]]; then
      if (( OLD_COUNT == 0 )); then
        echo "No transcripts older than 14 days to archive."
        return 0
      fi
      TS="$(date +%Y%m%d-%H%M%S)"
      ARCHIVE_OUT="$HOME/agy-conversations-archive-$TS.tar.gz"
      if find "$CONV_DIR" -type f -mtime +14 -print0 | tar -czf "$ARCHIVE_OUT" --null -T - && [[ -s "$ARCHIVE_OUT" ]]; then
        find "$CONV_DIR" -type f -mtime +14 -delete
        echo "Archived $OLD_COUNT older transcript(s) to $ARCHIVE_OUT and pruned active folder."
      else
        rm -f "$ARCHIVE_OUT"
        echo "Error: archive creation failed; refusing to delete transcripts." >&2
        return 1
      fi
    fi
  fi
}

run_optimize() {
  banner "APPLYING SWAP, SYSCTL & SHELL HEAP GUARDRAILS"
  AVAIL_MB="$(df -Pm / | awk 'NR==2 {print $4}')"
  if [[ -f /swapfile ]] && grep -q "/swapfile" /proc/swaps; then
    echo "/swapfile already active."
  elif (( AVAIL_MB >= (SWAP_TARGET_GB + 4) * 1024 )); then
    echo "Creating ${SWAP_TARGET_GB}G /swapfile..."
    sudo fallocate -l "${SWAP_TARGET_GB}G" /swapfile || sudo dd if=/dev/zero of=/swapfile bs=1M count=$(( SWAP_TARGET_GB * 1024 )) status=progress
    sudo chmod 600 /swapfile
    sudo mkswap /swapfile
    sudo swapon -p 10 /swapfile
    grep -q "^/swapfile " /etc/fstab 2>/dev/null || echo "/swapfile none swap sw,pri=10 0 0" | sudo tee -a /etc/fstab >/dev/null
  fi

  TOUCH_FILE="$HOME/.bash_aliases"
  touch "$TOUCH_FILE"
  sed -i '/# >>> agy-vm-control >>>/,/# <<< agy-vm-control <<</d' "$TOUCH_FILE"
  cat >> "$TOUCH_FILE" << EOF
# >>> agy-vm-control >>>
export AGY_HEAP_CAP_MB=${HEAP_MB}
export NODE_OPTIONS="--max-old-space-size=${HEAP_MB}"
alias agy-lean='NODE_OPTIONS="--max-old-space-size=${HEAP_MB}" agy'
alias agy-mem='free -h && echo "---" && (/usr/sbin/swapon --show 2>/dev/null || cat /proc/swaps) && echo "---" && ps aux --sort=-%mem | head -n 10'
alias agy-reap='bash "$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/agy-vm-optimizer.sh" reap'
alias agy-ui='$HOME/.local/bin/agy-control'
# <<< agy-vm-control <<<
EOF
  free -h
}

case "$CMD" in
  audit)         run_audit ;;
  reap)          run_reap ;;
  reap-sidecars) run_reap_sidecars ;;
  clean-disk)    run_clean_disk ;;
  deep-clean)    run_deep_clean ;;
  prune-agy)     run_prune_agy "$@" ;;
  optimize)      run_optimize ;;
  *)
    echo "Usage: bash $0 {audit|reap|reap-sidecars|clean-disk|deep-clean|prune-agy [--apply]|optimize}"
    exit 1
    ;;
esac
