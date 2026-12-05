#!/usr/bin/env bash
# scripts/agy-vm-optimizer.sh — Portable Linux VM diagnostic, orphan reaper,
# and swap/sysctl/heap-cap optimizer for Google Antigravity CLI (`agy`).
#
# Usage:
#   bash scripts/agy-vm-optimizer.sh audit            # Safe read-only diagnostic report
#   bash scripts/agy-vm-optimizer.sh reap             # Reap suspended Ctrl+Z agy & leaked MCPs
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
  systemctl --user status antigravity-cli-daemon.service --no-pager -n 5 2>/dev/null || echo "(headless daemon unit not active)"
}

run_reap() {
  banner "REAPING SUSPENDED AGY & DETACHED ORPHAN MCP PROCESSES"
  free -h
  echo ""

  SUSP_AGY=$(ps -eo pid=,stat=,comm= | awk '$2 ~ /^T/ && $3 ~ /agy/ {print $1}')
  if [[ -n "$SUSP_AGY" ]]; then
    echo "Killing suspended (Ctrl+Z / T-state) agy PIDs: $SUSP_AGY"
    echo "$SUSP_AGY" | xargs -r kill -9 2>/dev/null || true
  else
    echo "No suspended agy processes found."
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
  audit)      run_audit ;;
  reap)       run_reap ;;
  clean-disk) run_clean_disk ;;
  deep-clean) run_deep_clean ;;
  prune-agy)  run_prune_agy "$@" ;;
  optimize)   run_optimize ;;
  *)
    echo "Usage: bash $0 {audit|reap|clean-disk|deep-clean|prune-agy [--apply]|optimize}"
    exit 1
    ;;
esac
