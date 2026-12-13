#!/usr/bin/env python3
"""app/server.py — AGY & VM Memory Control

Portable, zero-dependency (Python 3 stdlib) local telemetry server, stateful
issue/resolution ledger, and CSRF-protected maintenance runner for Linux VMs
running Google Antigravity CLI (`agy`) on memory-constrained devices (Android 16
AVF, ChromeOS Crostini, WSL2, or lightweight cloud devboxes).

Provenance:
- Assistant Involvement: Created & generalized with Google Antigravity Assistant
- Timestamp: 2026-12-02T03:10:00Z
- Origin Host: jlc-googlebook
- Conversation ID: 678e3208-1fda-4046-b959-7e63daab5374
"""

from __future__ import annotations

import hmac
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

APP_DIR = Path(__file__).resolve().parent
REPO_DIR = APP_DIR.parent
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from system_probe import (  # noqa: E402
    apply_recommended_guardrails,
    collect_disk_usage,
    detect_cgroup_version,
    probe_system,
)
REAL_HOME = Path(os.environ.get("AGY_CONTROL_USER_HOME") or Path.home())
UID = os.getuid()

_xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (REAL_HOME / ".local/state")) / "agy-vm-control"
STATE_DIR = Path(os.environ.get("AGY_CONTROL_STATE_DIR") or _xdg_state)
LEDGER_PATH = STATE_DIR / "issues_ledger.json"

HOST = os.environ.get("AGY_CONTROL_HOST", "127.0.0.1")
PORT = int(os.environ.get("AGY_CONTROL_PORT", "8765"))
DAEMON_UNIT = os.environ.get("AGY_DAEMON_UNIT", "antigravity-cli-daemon.service")
WORKER_TIMER_UNIT = os.environ.get("AGY_WORKER_TIMER_UNIT", "agent-board-worker.timer")
SYSTEM_PROFILE: Dict[str, Any] = probe_system(STATE_DIR)
EXPECTED_HEAP_MB = os.environ.get("AGY_HEAP_CAP_MB") or str(SYSTEM_PROFILE["effective"]["heap_cap_mb"])
CSRF_TOKEN = secrets.token_hex(24)
SERVER_BOOT_ID = secrets.token_hex(8)
MAX_RESOLVED_HISTORY = 25
LEDGER_LOCK = threading.Lock()
WALL_WATCHDOG_INTERVAL_S = int(os.environ.get("AGY_WALL_INTERVAL_S", "20"))

CGROUP_DIR = Path(
    f"/sys/fs/cgroup/user.slice/user-{UID}.slice/user@{UID}.service/app.slice/{DAEMON_UNIT}"
)


def resolve_optimizer_script() -> Path:
    custom = os.environ.get("AGY_OPTIMIZER_SCRIPT")
    if custom and Path(custom).is_file():
        return Path(custom)
    return REPO_DIR / "scripts/agy-vm-optimizer.sh"


def detect_capabilities() -> Dict[str, bool]:
    agy_sync_bin = shutil.which("agy-sync") or (REAL_HOME / ".local/bin/agy-sync")
    has_agy_sync = bool(
        (isinstance(agy_sync_bin, str) and Path(agy_sync_bin).exists())
        or (isinstance(agy_sync_bin, Path) and agy_sync_bin.exists())
    )
    return {
        "agy_sync": has_agy_sync,
    }


def build_allowed_actions() -> Dict[str, List[str]]:
    opt_script = str(resolve_optimizer_script())
    probe_script = str(APP_DIR / "system_probe.py")
    clean_cli = str(REPO_DIR / "scripts/agy-vm-clean")
    agy_bin = shutil.which("agy") or str(REAL_HOME / ".local/bin/agy")
    actions: Dict[str, List[str]] = {
        "reap": ["/bin/bash", opt_script, "reap"],
        "reap-sidecars": ["/bin/bash", opt_script, "reap-sidecars"],
        "clean-disk": ["/bin/bash", opt_script, "clean-disk"],
        "deep-clean": ["/bin/bash", opt_script, "deep-clean"],
        "apply-recommended": [sys.executable, probe_script, "--apply"],
        "wall-test": ["/bin/bash", clean_cli, "wall-test"],
        "audit": ["/bin/bash", opt_script, "audit"],
        "prune-check": ["/bin/bash", opt_script, "prune-agy"],
        "restart-rc": [
            "/bin/bash",
            "-c",
            'systemctl --user restart "$1" && sleep 3 && '
            'systemctl --user status "$1" --no-pager -l && '
            '("$2" remote-control status || true)',
            "_",
            DAEMON_UNIT,
            agy_bin,
        ],
        "daemon-logs": [
            "/bin/bash",
            "-c",
            'systemctl --user status "$1" --no-pager -l && echo "" && '
            'journalctl --user -u "$1" -n 35 --no-pager',
            "_",
            DAEMON_UNIT,
        ],
    }

    caps = detect_capabilities()
    if caps["agy_sync"]:
        sync_exe = shutil.which("agy-sync") or str(REAL_HOME / ".local/bin/agy-sync")
        actions["agy-sync-dry"] = [sync_exe, "--dry-run"]

    return actions


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default


def load_ledger() -> Dict[str, Any]:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if not LEDGER_PATH.is_file():
        empty = {"items": [], "dismissed_fingerprints": []}
        save_ledger(empty)
        return empty
    try:
        data = json.loads(LEDGER_PATH.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            data.setdefault("dismissed_fingerprints", [])
            return data
    except Exception:
        pass
    empty = {"items": [], "dismissed_fingerprints": []}
    save_ledger(empty)
    return empty


def save_ledger(data: Dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = LEDGER_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, LEDGER_PATH)


def collect_mem_and_swap() -> Dict[str, Any]:
    mem: Dict[str, int] = {}
    for line in read_text(Path("/proc/meminfo")).splitlines():
        parts = line.split()
        if len(parts) >= 2:
            mem[parts[0].rstrip(":")] = int(parts[1])

    total_kb = max(1, mem.get("MemTotal", 1))
    avail_kb = mem.get("MemAvailable", 0)
    used_kb = max(0, total_kb - avail_kb)
    committed_kb = mem.get("Committed_AS", 0)

    psi_avg10 = "0.00"
    for line in read_text(Path("/proc/pressure/memory")).splitlines():
        if line.startswith("some "):
            for tok in line.split():
                if tok.startswith("avg10="):
                    psi_avg10 = tok.split("=", 1)[1]

    swap_total_kb = mem.get("SwapTotal", 0)
    swap_free_kb = mem.get("SwapFree", 0)
    swap_used_kb = max(0, swap_total_kb - swap_free_kb)

    disk_swap_summary = "none"
    zram_summary = "none"
    disk_swap_active = False
    for line in read_text(Path("/proc/swaps")).splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 4:
            dev, _kind, sz_kb, us_kb = cols[0], cols[1], int(cols[2]), int(cols[3])
            summary = f"{us_kb / 1048576:.2f} / {sz_kb / 1048576:.1f}G"
            if "zram" in dev:
                zram_summary = summary
            else:
                disk_swap_summary = summary
                disk_swap_active = True

    return {
        "ram": {
            "total_gib": round(total_kb / 1048576, 2),
            "used_gib": round(used_kb / 1048576, 2),
            "avail_gib": round(avail_kb / 1048576, 2),
            "committed_gib": round(committed_kb / 1048576, 2),
            "used_pct": round((used_kb / total_kb) * 100, 1),
            "psi_some_avg10": psi_avg10,
        },
        "swap": {
            "total_gib": round(swap_total_kb / 1048576, 2),
            "used_gib": round(swap_used_kb / 1048576, 2),
            "free_gib": round(swap_free_kb / 1048576, 2),
            "used_pct": round((swap_used_kb / max(1, swap_total_kb)) * 100, 1) if swap_total_kb else 0.0,
            "nvme_summary": disk_swap_summary,
            "nvme_active": disk_swap_active,
            "zram_summary": zram_summary,
            "swappiness": read_text(Path("/proc/sys/vm/swappiness"), "60"),
        },
    }


_TOKEN_ASSIGN_RE = re.compile(
    r"""(['"]?(?:[A-Za-z0-9_]*_)?(?:TOKEN|API_KEY|SECRET_KEY|ACCESS_KEY|SECRET|PASSWORD|PASSWD)['"]?=)(?:'(?:[^']|'\\'')*'|"(?:\\.|[^"\\])*"|[^\s;'"]+)""",
    re.IGNORECASE,
)
_TOKEN_FLAG_RE = re.compile(
    r"""(--[A-Za-z0-9_-]*(?:token|api-key|api_key|secret|password)(?:=|\s+))(?:'(?:[^']|'\\'')*'|"(?:\\.|[^"\\])*"|[^\s;'"]+)""",
    re.IGNORECASE,
)
_BEARER_RE = re.compile(
    r"""(\bBearer\s+)(?:'(?:[^']|'\\'')*'|"(?:\\.|[^"\\])*"|[^\s;'"]+)""",
    re.IGNORECASE,
)


def sanitize_cmd(cmd: str) -> str:
    """Redact sensitive *_TOKEN / credential env assignments, --*token flags, and Bearer tokens."""
    if not cmd:
        return ""
    out = _TOKEN_ASSIGN_RE.sub(r"\1[REDACTED]", cmd)
    out = _TOKEN_FLAG_RE.sub(r"\1[REDACTED]", out)
    out = _BEARER_RE.sub(r"\1[REDACTED]", out)
    return out


def collect_listening_ports(proc_net_dir: Path = Path("/proc/net")) -> set[int]:
    """Read /proc/net/tcp and /proc/net/tcp6 for TCP_LISTEN (0A) ports without subprocesses."""
    ports: set[int] = set()
    for net_name in ("tcp", "tcp6"):
        raw = read_text(proc_net_dir / net_name)
        if not raw:
            continue
        for line in raw.splitlines()[1:]:
            cols = line.split()
            if len(cols) >= 4 and cols[3].upper() == "0A":
                local_addr = cols[1]
                if ":" in local_addr:
                    try:
                        port = int(local_addr.rsplit(":", 1)[1], 16)
                        if 1 <= port <= 65535:
                            ports.add(port)
                    except ValueError:
                        pass
    return ports


def _read_proc_environ_map(pid: int) -> Dict[str, str]:
    try:
        raw = Path(f"/proc/{pid}/environ").read_bytes()
    except OSError:
        return {}
    env_map: Dict[str, str] = {}
    for entry in raw.split(b"\x00"):
        if b"=" in entry:
            k, v = entry.split(b"=", 1)
            env_map[k.decode("utf-8", errors="replace")] = v.decode("utf-8", errors="replace")
    return env_map


def _extract_env_val(cmd: str, env_map: Dict[str, str], key: str) -> str:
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


def _is_sidecar_metadata(meta_raw: str) -> bool:
    if not meta_raw:
        return False
    try:
        data = json.loads(meta_raw)
        return isinstance(data, dict) and isinstance(data.get("sidecar"), dict)
    except Exception:
        return bool(re.search(r'"sidecar"\s*:\s*\{', meta_raw)) and '"sidecarId"' in meta_raw


def _parse_sidecar_meta(meta_raw: str) -> tuple[str, str]:
    sidecar_id = ""
    display_name = ""
    if meta_raw:
        try:
            data = json.loads(meta_raw)
            if isinstance(data, dict):
                sc = data.get("sidecar") if isinstance(data.get("sidecar"), dict) else {}
                sidecar_id = str(sc.get("sidecarId") or "")
                cfg = sc.get("config") if isinstance(sc.get("config"), dict) else {}
                ui_cfg = cfg.get("uiConfig") if isinstance(cfg.get("uiConfig"), dict) else {}
                display_name = str(cfg.get("displayName") or ui_cfg.get("displayName") or "")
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
    if not display_name:
        display_name = sidecar_id.rsplit("/", 1)[-1] if sidecar_id else "GUI Sidecar"
    return sidecar_id, display_name


def _parse_ls_port(ls_addr: str) -> int | None:
    if not ls_addr or ":" not in ls_addr:
        return None
    port_str = ls_addr.rsplit(":", 1)[1].split("/", 1)[0].strip()
    if not port_str.isdigit():
        return None
    port = int(port_str)
    return port if 1 <= port <= 65535 else None


def _fmt_age(elapsed_s: int | None) -> str:
    if elapsed_s is None or elapsed_s < 0:
        return ""
    if elapsed_s < 60:
        return f"{elapsed_s}s"
    mins = elapsed_s // 60
    if mins < 60:
        return f"{mins}m"
    hrs = mins // 60
    if hrs < 24:
        return f"{hrs}h {mins % 60}m"
    days = hrs // 24
    return f"{days}d {hrs % 24}h"


def _fmt_started(elapsed_s: int | None) -> str:
    if elapsed_s is None or elapsed_s < 0:
        return ""
    ts = datetime.fromtimestamp(max(0.0, time.time() - elapsed_s), tz=timezone.utc)
    return ts.strftime("%b %d %H:%M UTC")


def collect_cgroup_and_processes() -> Dict[str, Any]:
    cur_b = int(read_text(CGROUP_DIR / "memory.current", "0") or "0")
    high_raw = read_text(CGROUP_DIR / "memory.high", "max")
    max_raw = read_text(CGROUP_DIR / "memory.max", "max")
    high_b = int(high_raw) if high_raw.isdigit() else 0
    max_b = int(max_raw) if max_raw.isdigit() else 0

    cg_procs = set(read_text(CGROUP_DIR / "cgroup.procs").split())

    ps_res = subprocess.run(
        ["ps", "-eo", "pid,ppid,tty,stat,rss,pmem,etimes,args", "--sort=-rss"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    listening_ports = collect_listening_ports()

    ps_rows: List[Dict[str, Any]] = []
    procs_by_pid: Dict[int, Dict[str, Any]] = {}
    children_by_ppid: Dict[int, List[int]] = {}

    ps_lines = ps_res.stdout.splitlines()
    has_etimes = bool(ps_lines and "ELAPSED" in ps_lines[0].upper())

    for line in ps_lines[1:]:
        if has_etimes:
            parts = line.strip().split(None, 7)
            if len(parts) < 8:
                continue
            pid_s, ppid_s, tty, stat, rss_kb_s, pmem, etimes_s, cmd = parts
            elapsed_s = int(etimes_s) if etimes_s.isdigit() else None
        else:
            parts = line.strip().split(None, 6)
            if len(parts) < 7:
                continue
            pid_s, ppid_s, tty, stat, rss_kb_s, pmem, cmd = parts
            elapsed_s = None
        try:
            pid_i = int(pid_s)
            ppid_i = int(ppid_s)
            rss_kb_i = int(rss_kb_s)
        except ValueError:
            continue
        row = {
            "pid": pid_i,
            "pid_str": pid_s,
            "ppid": ppid_i,
            "ppid_str": ppid_s,
            "tty": tty,
            "stat": stat,
            "rss_kb": rss_kb_i,
            "rss_mib": round(rss_kb_i / 1024, 1),
            "pmem": pmem,
            "elapsed_s": elapsed_s,
            "age": _fmt_age(elapsed_s),
            "started": _fmt_started(elapsed_s),
            "cmd": cmd,
        }
        ps_rows.append(row)
        procs_by_pid[pid_i] = row
        children_by_ppid.setdefault(ppid_i, []).append(pid_i)

    def _collect_subtree(root_pid: int) -> tuple[List[int], float]:
        visited: set[int] = set()
        stack = [root_pid]
        tree_pids: List[int] = []
        total_kb = 0
        while stack:
            cur = stack.pop()
            if cur in visited:
                continue
            visited.add(cur)
            tree_pids.append(cur)
            proc = procs_by_pid.get(cur)
            if proc:
                total_kb += proc["rss_kb"]
            for child in children_by_ppid.get(cur, ()):
                if child not in visited:
                    stack.append(child)
        return tree_pids, round(total_kb / 1024, 1)

    # Identify GUI sidecar candidates (check cmd first, fallback to /proc/<pid>/environ)
    # Only match processes whose ANTIGRAVITY_SOURCE_METADATA has a "sidecar" payload
    # (ignore regular run_command tool processes which carry {"tool": ...}).
    sidecar_candidates: Dict[int, tuple[str, str]] = {}
    for row in ps_rows:
        pid_i = row["pid"]
        cmd = row["cmd"]
        meta_raw = ""
        ls_addr = ""
        if "ANTIGRAVITY_SOURCE_METADATA" in cmd or "ANTIGRAVITY_LS_ADDRESS" in cmd:
            meta_raw = _extract_env_val(cmd, {}, "ANTIGRAVITY_SOURCE_METADATA")
            ls_addr = _extract_env_val(cmd, {}, "ANTIGRAVITY_LS_ADDRESS")
        if not meta_raw or not ls_addr:
            env_map = _read_proc_environ_map(pid_i)
            if not meta_raw:
                meta_raw = env_map.get("ANTIGRAVITY_SOURCE_METADATA", "")
            if not ls_addr:
                ls_addr = env_map.get("ANTIGRAVITY_LS_ADDRESS", "")
        if _is_sidecar_metadata(meta_raw) and ls_addr:
            sidecar_candidates[pid_i] = (meta_raw, ls_addr)

    # Keep only top-level sidecar roots (skip descendants whose ancestor is already a sidecar)
    sidecar_roots: Dict[int, tuple[str, str]] = {}
    for pid_i, meta_pair in sidecar_candidates.items():
        anc = procs_by_pid[pid_i]["ppid"]
        seen_anc: set[int] = {pid_i}
        has_sidecar_ancestor = False
        while anc in procs_by_pid and anc not in seen_anc:
            if anc in sidecar_candidates:
                has_sidecar_ancestor = True
                break
            seen_anc.add(anc)
            anc = procs_by_pid[anc]["ppid"]
        if not has_sidecar_ancestor:
            sidecar_roots[pid_i] = meta_pair

    top_processes: List[Dict[str, Any]] = []
    agy_trees: List[Dict[str, Any]] = []
    gui_sidecars: List[Dict[str, Any]] = []
    stale_sidecars: List[Dict[str, Any]] = []
    claude_sessions: List[Dict[str, Any]] = []
    suspended_claude: List[Dict[str, Any]] = []
    headless_mcp_count = 0
    headless_agy_count = 0
    suspended_agy: List[Dict[str, Any]] = []
    orphan_mcps: List[Dict[str, Any]] = []
    uncapped_agy: List[str] = []
    uncapped_agy_details: List[Dict[str, str]] = []

    for row in ps_rows:
        pid_i = row["pid"]
        pid = row["pid_str"]
        ppid = row["ppid_str"]
        tty = row["tty"]
        stat = row["stat"]
        rss_mib = row["rss_mib"]
        pmem = row["pmem"]
        age = row["age"]
        started = row["started"]
        cmd = row["cmd"]
        clean_cmd = sanitize_cmd(cmd)

        if len(top_processes) < 10:
            top_processes.append(
                {
                    "pid": pid_i,
                    "tty": tty,
                    "stat": stat,
                    "rss_mib": rss_mib,
                    "mem_pct": pmem,
                    "cmd": clean_cmd[:140],
                }
            )

        if pid in cg_procs and any(k in cmd for k in ("mcp", "chrome-devtools", "npm exec")):
            headless_mcp_count += 1

        exe_tok = cmd.split()[0] if cmd.split() else ""
        exe_base = os.path.basename(exe_tok)

        if "/agy remote-control serve" in cmd or exe_base == "agy":
            env_raw = read_text(Path(f"/proc/{pid}/environ"))
            has_cap = "--max-old-space-size=" in env_raw
            try:
                cwd_full = os.readlink(f"/proc/{pid}/cwd")
                cwd_name = Path(cwd_full).name or cwd_full
            except OSError:
                cwd_full = ""
                cwd_name = ""
            if not has_cap:
                uncapped_agy.append(pid)
                uncapped_agy_details.append({"pid": pid, "tty": tty, "cwd": cwd_name, "age": age, "started": started})
            if "remote-control serve" in cmd:
                headless_agy_count += 1
                kind = "Headless Remote-Control Daemon"
            elif stat.startswith("T"):
                kind = "Suspended (Ctrl+Z) CLI Session"
            else:
                kind = "Interactive CLI Session"
            if stat.startswith("T"):
                suspended_agy.append(
                    {"pid": pid, "tty": tty, "cwd": cwd_name, "age": age, "started": started, "rss_mib": rss_mib, "cmd": clean_cmd[:60]}
                )
            agy_trees.append(
                {
                    "pid": pid_i,
                    "tty": tty,
                    "cwd": cwd_name,
                    "age": age,
                    "started": started,
                    "rss_mib": rss_mib,
                    "kind": kind,
                    "cmd": clean_cmd[:100],
                    "heap_cap": "Suspended (T)" if stat.startswith("T") else (f"Heap Cap {EXPECTED_HEAP_MB}M" if has_cap else "Uncapped"),
                    "tone": "warn" if (stat.startswith("T") or not has_cap) else "ok",
                }
            )
        elif pid_i in sidecar_roots:
            meta_raw, ls_addr = sidecar_roots[pid_i]
            sidecar_id, display_name = _parse_sidecar_meta(meta_raw)
            ls_port = _parse_ls_port(ls_addr)
            is_stale = bool(ls_port and ls_port not in listening_ports)
            tree_pids, tree_rss_mib = _collect_subtree(pid_i)
            sc_entry = {
                "pid": pid_i,
                "tty": tty,
                "age": age,
                "started": started,
                "rss_mib": tree_rss_mib,
                "tree_rss_mib": tree_rss_mib,
                "tree_pids": tree_pids,
                "sidecar_id": sidecar_id,
                "display_name": display_name,
                "ls_port": ls_port,
                "is_stale": is_stale,
                "kind": f"GUI Sidecar: {display_name}",
                "cmd": sanitize_cmd(
                    f"{sidecar_id or display_name} • Language Server :{ls_port if ls_port else '?'} • {len(tree_pids)} proc(s)"
                )[:100],
                "heap_cap": (
                    f"Stale (Port {ls_port} Closed)"
                    if is_stale
                    else (f"Active (Port {ls_port})" if ls_port else "Active")
                ),
                "tone": "warn" if is_stale else "ok",
            }
            gui_sidecars.append(sc_entry)
            if is_stale:
                stale_sidecars.append(sc_entry)
            agy_trees.append(sc_entry)
        else:
            if exe_base.startswith("language_server_linux") or exe_base.startswith("language_server_shim"):
                agy_trees.append(
                    {
                        "pid": pid_i,
                        "tty": tty,
                        "rss_mib": rss_mib,
                        "kind": "Antigravity Language Server",
                        "cmd": clean_cmd[:100],
                        "heap_cap": "Suspended (T)" if stat.startswith("T") else "GUI Language Server",
                        "tone": "warn" if stat.startswith("T") else "ok",
                    }
                )
            elif exe_base == "antigravity" and "--type=" not in cmd:
                agy_trees.append(
                    {
                        "pid": pid_i,
                        "tty": tty,
                        "rss_mib": rss_mib,
                        "kind": "Antigravity GUI (Electron)",
                        "cmd": clean_cmd[:100],
                        "heap_cap": "Suspended (T)" if stat.startswith("T") else "GUI Main",
                        "tone": "warn" if stat.startswith("T") else "ok",
                    }
                )
            elif (
                exe_base == "claude"
                or (
                    exe_base in ("node", "nodejs")
                    and ("@anthropic-ai/claude-code" in cmd or "/claude-code/cli.js" in cmd)
                )
            ):
                env_raw = read_text(Path(f"/proc/{pid}/environ"))
                has_cap = "--max-old-space-size=" in env_raw
                try:
                    cwd_full = os.readlink(f"/proc/{pid}/cwd")
                    cwd_name = Path(cwd_full).name or cwd_full
                except OSError:
                    cwd_name = ""
                cmd_tokens = cmd.split()
                is_rc = any(tok in ("remote-control", "-rc", "--remote-control") for tok in cmd_tokens)
                is_print = any(tok in ("-p", "--print") for tok in cmd_tokens)
                if stat.startswith("T"):
                    c_kind = "Suspended (Ctrl+Z) Claude Session"
                elif is_rc:
                    c_kind = "Claude Remote Control"
                elif is_print:
                    c_kind = "Claude Headless Worker"
                else:
                    c_kind = "Claude Code CLI Session"
                tree_pids, tree_rss_mib = _collect_subtree(pid_i)
                c_entry = {
                    "pid": pid_i,
                    "tty": tty,
                    "cwd": cwd_name,
                    "age": age,
                    "started": started,
                    "rss_mib": tree_rss_mib,
                    "tree_pids": tree_pids,
                    "is_remote_control": is_rc,
                    "is_suspended": stat.startswith("T"),
                    "kind": c_kind,
                    "cmd": clean_cmd[:100],
                    "heap_cap": (
                        "Suspended (T)"
                        if stat.startswith("T")
                        else (f"Heap Cap {EXPECTED_HEAP_MB}M" if has_cap else "Uncapped")
                    ),
                    "tone": "warn" if (stat.startswith("T") or not has_cap) else "ok",
                }
                claude_sessions.append(c_entry)
                if stat.startswith("T"):
                    suspended_claude.append(
                        {"pid": pid, "tty": tty, "cwd": cwd_name, "age": age, "started": started, "rss_mib": tree_rss_mib, "cmd": clean_cmd[:60]}
                    )
                agy_trees.append(c_entry)

        if (
            ppid == "1"
            and tty == "?"
            and pid not in cg_procs
            and any(
                k in cmd
                for k in (
                    "chrome-devtools-mcp",
                    "code-assist-mcp",
                    "stitch-mcp",
                    "firebase mcp",
                    "google-drive-mcp",
                    "telemetry/watchdog/main.js",
                    "mcp-server",
                )
            )
        ):
            short_name = next(
                (
                    k
                    for k in (
                        "chrome-devtools-mcp",
                        "code-assist-mcp",
                        "stitch-mcp",
                        "firebase mcp",
                        "google-drive-mcp",
                        "watchdog",
                    )
                    if k in cmd
                ),
                "mcp",
            )
            orphan_mcps.append({"pid": pid, "rss_mib": rss_mib, "name": short_name, "stat": stat})

    return {
        "cgroup": {
            "unit": DAEMON_UNIT,
            "current_mib": round(cur_b / 1048576, 1),
            "high_gib": round(high_b / (1024**3), 2) if high_b else "unbounded",
            "max_gib": round(max_b / (1024**3), 2) if max_b else "unbounded",
            "caps_enforced": bool(high_b > 0 and max_b > 0),
            "pct_of_max": round((cur_b / max_b) * 100, 1) if max_b else 0.0,
            "headless_mcp_count": headless_mcp_count,
            "headless_agy_count": headless_agy_count,
        },
        "top_processes": top_processes,
        "agy_trees": agy_trees,
        "suspended_agy": suspended_agy,
        "orphan_mcps": orphan_mcps,
        "uncapped_agy": uncapped_agy,
        "uncapped_agy_details": uncapped_agy_details,
        "stale_sidecars": stale_sidecars,
        "gui_sidecars": {
            "total": len(gui_sidecars),
            "stale": len(stale_sidecars),
        },
        "suspended_claude": suspended_claude,
        "claude_sessions": {
            "total": len(claude_sessions),
            "remote_control": sum(1 for x in claude_sessions if x["is_remote_control"]),
            "suspended": len(suspended_claude),
        },
    }


def is_user_unit_installed(unit_name: str) -> bool:
    """Return True if a systemd --user unit file is installed on this host."""
    if shutil.which("systemctl"):
        try:
            res = subprocess.run(
                ["systemctl", "--user", "list-unit-files", unit_name],
                capture_output=True,
                text=True,
                timeout=4,
                check=False,
            )
            if res.returncode == 0:
                return any(
                    line.strip().split()[:1] == [unit_name]
                    for line in (res.stdout or "").splitlines()
                )
        except Exception:
            pass
    candidate_paths = (
        REAL_HOME / ".config/systemd/user" / unit_name,
        Path("/etc/systemd/user") / unit_name,
        Path("/usr/lib/systemd/user") / unit_name,
        Path("/lib/systemd/user") / unit_name,
    )
    return any(p.is_file() or p.is_symlink() for p in candidate_paths)


def is_user_unit_active(unit_name: str) -> bool:
    """Return True if a systemd --user unit is currently active."""
    if not shutil.which("systemctl"):
        return False
    try:
        res = subprocess.run(
            ["systemctl", "--user", "is-active", unit_name],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        )
        return res.stdout.strip() == "active"
    except Exception:
        return False


def is_wall_hook_installed() -> bool:
    hooks_path = REAL_HOME / ".gemini/config/hooks.json"
    if not hooks_path.is_file():
        return False
    try:
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        entry = data.get("agy-vm-control-wall")
        return isinstance(entry, dict) and entry.get("enabled", True) is not False
    except Exception:
        return False


def broadcast_terminal_wall(message: str) -> None:
    """Send a wall-style notice to local/SSH terminals without blocking."""
    try:
        if shutil.which("wall"):
            subprocess.run(
                ["wall", "-n"],
                input=message + "\n",
                text=True,
                capture_output=True,
                timeout=3,
                check=False,
            )
    except Exception:
        pass


def start_wall_watchdog() -> None:
    """Background monitor that broadcasts terminal wall alerts when thresholds are crossed."""
    state: Dict[str, Any] = {"last_sev": "ok", "last_ts": 0.0}

    def _loop() -> None:
        while True:
            time.sleep(max(10, WALL_WATCHDOG_INTERVAL_S))
            try:
                ms = collect_mem_and_swap()
                disk = collect_disk_usage("/")
                rec = SYSTEM_PROFILE["recommended"]
                psi_val = float(ms["ram"]["psi_some_avg10"] or 0.0)
                alerts: List[str] = []
                sev = "ok"

                if ms["ram"]["used_pct"] >= rec["danger_ram_pct"] or psi_val >= 15.0:
                    sev = "danger"
                    alerts.append(f"RAM {ms['ram']['used_pct']}% ({ms['ram']['avail_gib']} GiB free)")
                elif ms["ram"]["used_pct"] >= rec["warn_ram_pct"] or psi_val >= 5.0:
                    sev = "warn"
                    alerts.append(f"RAM {ms['ram']['used_pct']}% ({ms['ram']['avail_gib']} GiB free)")

                if disk["used_pct"] >= rec["danger_disk_pct"]:
                    sev = "danger"
                    alerts.append(f"Disk / {disk['used_pct']}% ({disk['avail_gib']} GiB free)")
                elif disk["used_pct"] >= rec["warn_disk_pct"]:
                    if sev == "ok":
                        sev = "warn"
                    alerts.append(f"Disk / {disk['used_pct']}% ({disk['avail_gib']} GiB free)")

                now = time.time()
                cooldown = 90 if sev == "danger" else 300
                should_send = (
                    sev != "ok"
                    and (
                        state["last_sev"] == "ok"
                        or (sev == "danger" and state["last_sev"] != "danger")
                        or (now - state["last_ts"] >= cooldown)
                    )
                )
                if should_send:
                    host = socket.gethostname()
                    msg = (
                        f"[AGY-VM-CONTROL {sev.upper()} on {host}] "
                        + " | ".join(alerts)
                        + " — Run: agy-vm-clean reap | agy-vm-clean disk | agy-vm-clean status"
                    )
                    broadcast_terminal_wall(msg)
                    state["last_ts"] = now
                state["last_sev"] = sev
            except Exception:
                pass

    t = threading.Thread(target=_loop, name="wall-watchdog", daemon=True)
    t.start()


def sync_issues_and_guardrails(
    ms: Dict[str, Any],
    disk: Dict[str, Any],
    profile: Dict[str, Any],
    cp: Dict[str, Any],
    active_rc: bool,
    bashrc_clean: bool,
    heap_alias_ok: bool,
    wall_hook_ok: bool,
    daemon_installed: bool = True,
    worker_timer_active: bool = False,
    worker_timer_installed: bool = False,
    cgroup_version: int | None = None,
) -> Dict[str, Any]:
    """Evaluate live machine issues, reconcile open->resolved transitions, and persist ledger."""
    active_detectors: Dict[str, Dict[str, Any]] = {}
    rec = profile["recommended"]
    warn_ram = float(rec.get("warn_ram_pct", 80.0))
    danger_ram = float(rec.get("danger_ram_pct", 90.0))
    warn_disk = float(rec.get("warn_disk_pct", 85.0))
    danger_disk = float(rec.get("danger_disk_pct", 92.0))
    swap_low_gib = float(rec.get("swap_low_gib", 4.0))
    rec_heap_mb = int(profile.get("effective", rec).get("heap_cap_mb", 3072))
    if cgroup_version is None:
        cgroup_version = int(profile.get("cgroup_version", cp.get("cgroup", {}).get("cgroup_version", 2)))

    if cp["suspended_agy"]:
        pids = ",".join(sorted(x["pid"] for x in cp["suspended_agy"]))
        total_mib = round(sum(x["rss_mib"] for x in cp["suspended_agy"]), 1)
        bullets = [
            f"{x.get('tty', '?')}{' • ' + x['cwd'] if x.get('cwd') else ''} • PID {x['pid']}"
            f"{' • started ' + x['started'] + ' (' + x['age'] + ' ago)' if x.get('started') else ''}"
            f" • {x['rss_mib']} MiB • {x['cmd']}"
            for x in cp["suspended_agy"]
        ]
        fp = f"suspended_agy:{pids}"
        active_detectors[fp] = {
            "severity": "warn",
            "title": f"{len(cp['suspended_agy'])} suspended (Ctrl+Z) AGY session(s) holding {total_mib} MiB RAM",
            "detail": "Process state is Linux T (Stopped via Ctrl+Z). It is frozen in the background and not making progress while holding RAM.",
            "bullets": bullets,
            "why_safe": "If you still need this session, switch to its terminal tab and run 'fg' to resume it. Otherwise, Reap closes it cleanly and frees its RAM.",
            "copy_cmd": "fg",
            "fix_action": "reap",
            "fix_label": "Reap Suspended Sessions",
            "auto_resolution": f"Suspended AGY PID(s) {pids} reaped (~{total_mib} MiB freed).",
        }

    if cp.get("suspended_claude"):
        pids = ",".join(sorted(x["pid"] for x in cp["suspended_claude"]))
        total_mib = round(sum(x["rss_mib"] for x in cp["suspended_claude"]), 1)
        bullets = [
            f"{x.get('tty', '?')}{' • ' + x['cwd'] if x.get('cwd') else ''} • PID {x['pid']}"
            f"{' • started ' + x['started'] + ' (' + x['age'] + ' ago)' if x.get('started') else ''}"
            f" • {x['rss_mib']} MiB • {x['cmd']}"
            for x in cp["suspended_claude"]
        ]
        fp = f"suspended_claude:{pids}"
        active_detectors[fp] = {
            "severity": "warn",
            "title": f"{len(cp['suspended_claude'])} suspended (Ctrl+Z) Claude session(s) holding {total_mib} MiB RAM",
            "detail": "Linux reports state T (Stopped via Ctrl+Z) — the session is frozen in the background and cannot respond until resumed or closed.",
            "bullets": bullets,
            "why_safe": "Want to keep it? Switch to its terminal tab and type 'fg' to resume. Don't need it anymore? Click Reap to close it and free RAM.",
            "copy_cmd": "fg",
            "fix_action": "reap",
            "fix_label": "Reap Suspended Sessions",
            "auto_resolution": f"Suspended Claude PID(s) {pids} reaped (~{total_mib} MiB freed).",
        }

    if cp["orphan_mcps"]:
        pids = ",".join(sorted(x["pid"] for x in cp["orphan_mcps"]))
        names = ", ".join(f"{x['name']}({x['pid']})" for x in cp["orphan_mcps"])
        total_mib = round(sum(x["rss_mib"] for x in cp["orphan_mcps"]), 1)
        bullets = [f"{x['name']} • PID {x['pid']} • {x['rss_mib']} MiB • orphaned (PPID 1, no TTY)" for x in cp["orphan_mcps"]]
        fp = f"orphan_mcps:{pids}"
        active_detectors[fp] = {
            "severity": "warn",
            "title": f"{len(cp['orphan_mcps'])} detached orphan MCP server(s) holding {total_mib} MiB",
            "detail": "Parent CLI session exited abruptly and left background MCP servers attached to PID 1 with no controlling terminal.",
            "bullets": bullets,
            "why_safe": "Safe to reap: these MCP servers have no parent agent session (PPID=1, TTY=?) and cannot be reached by any active session.",
            "fix_action": "reap",
            "fix_label": "Reap Orphan MCPs",
            "auto_resolution": f"Reaped {len(cp['orphan_mcps'])} orphan MCP process(es) ({names}, ~{total_mib} MiB freed).",
        }

    if cp.get("stale_sidecars"):
        pids = ",".join(sorted(str(x["pid"]) for x in cp["stale_sidecars"]))
        total_mib = round(sum(x["tree_rss_mib"] for x in cp["stale_sidecars"]), 1)
        bullets = [
            f"{x['display_name']} • PID {x['pid']}"
            f"{' • started ' + x['started'] + ' (' + x['age'] + ' ago)' if x.get('started') else ''}"
            f" • {x['tree_rss_mib']} MiB • Language Server port {x['ls_port']} closed"
            for x in cp["stale_sidecars"]
        ]
        fp = f"stale_sidecars:{pids}"
        active_detectors[fp] = {
            "severity": "warn",
            "title": f"{len(cp['stale_sidecars'])} stale Antigravity GUI sidecar(s) holding {total_mib} MiB",
            "detail": "Each sidecar was launched for an older Antigravity GUI Language Server whose local TCP port is no longer listening.",
            "bullets": bullets,
            "why_safe": "Safe to reap: nothing is listening on those Language Server ports, so the GUI can never reach these sidecars again. Active GUI sidecars on live ports are untouched.",
            "fix_action": "reap-sidecars",
            "fix_label": "Reap Stale Sidecars",
            "auto_resolution": f"Reaped {len(cp['stale_sidecars'])} stale Antigravity GUI sidecar(s) (~{total_mib} MiB freed).",
        }

    psi_val = float(ms["ram"]["psi_some_avg10"] or 0.0)
    if ms["ram"]["used_pct"] >= warn_ram or psi_val >= 5.0:
        sev = "danger" if (ms["ram"]["used_pct"] >= danger_ram or psi_val >= 15.0) else "warn"
        active_detectors["live:ram_pressure"] = {
            "severity": sev,
            "title": f"Elevated VM RAM pressure ({ms['ram']['used_pct']}% used, {ms['ram']['avail_gib']} GiB free)",
            "detail": f"Used {ms['ram']['used_gib']}/{ms['ram']['total_gib']} GiB, PSI avg10={psi_val:.2f}% (warn>={warn_ram:.0f}%).",
            "fix_action": "reap",
            "fix_label": "Reap Stopped & Orphan Processes",
            "auto_resolution": "VM RAM pressure returned to safe operating headroom.",
        }

    if disk["used_pct"] >= warn_disk:
        sev = "danger" if disk["used_pct"] >= danger_disk else "warn"
        active_detectors["live:disk_pressure"] = {
            "severity": sev,
            "title": f"Root disk (/) running low ({disk['used_pct']}% used, {disk['avail_gib']} GiB free)",
            "detail": f"Used {disk['used_gib']}/{disk['total_gib']} GiB on /. Deep clean clears npm/npx/pip/nvm caches, stale agy.*.old backups, apt & journal.",
            "fix_action": "deep-clean",
            "fix_label": "Deep Clean Disk",
            "auto_resolution": f"Root disk pressure cleared ({disk['avail_gib']} GiB free).",
        }

    if not wall_hook_ok:
        active_detectors["live:wall_hook_missing"] = {
            "severity": "warn",
            "title": "AGY session wall-notification hook not installed",
            "detail": "Install ~/.gemini/config/hooks.json hook to get inline resource warnings inside local & remote AGY sessions.",
            "fix_action": "apply-recommended",
            "fix_label": "Apply Guardrails & Hook",
            "auto_resolution": "AGY wall-notification hook installed and active.",
        }

    if daemon_installed and (not active_rc or cp["cgroup"]["headless_agy_count"] != 1):
        active_detectors["live:headless_rc"] = {
            "severity": "danger",
            "title": f"Headless daemon ({DAEMON_UNIT}) not running cleanly",
            "detail": f"active={active_rc}, headless_agy_instances={cp['cgroup']['headless_agy_count']}.",
            "fix_action": "restart-rc",
            "fix_label": "Restart Headless Service",
            "auto_resolution": f"{DAEMON_UNIT} restored to single active headless instance.",
        }

    if cgroup_version >= 2 and daemon_installed and active_rc and not cp["cgroup"]["caps_enforced"]:
        active_detectors["live:cgroup_caps"] = {
            "severity": "danger",
            "title": "Cgroup v2 MemoryHigh/MemoryMax guardrails missing on headless service",
            "detail": f"high={cp['cgroup']['high_gib']}, max={cp['cgroup']['max_gib']} (recommended {rec['memory_high_mb']}M / {rec['memory_max_mb']}M).",
            "fix_action": "apply-recommended",
            "fix_label": "Apply Recommended Limits",
            "auto_resolution": "Cgroup v2 MemoryHigh and MemoryMax verified active.",
        }

    if cp["cgroup"]["headless_mcp_count"] > 0:
        active_detectors["live:headless_mcp_leak"] = {
            "severity": "warn",
            "title": f"Headless daemon spawned {cp['cgroup']['headless_mcp_count']} unexpected MCP/Chrome process(es)",
            "detail": "Headless service should use the isolated lightweight profile with 0 stdio MCPs.",
            "fix_action": "restart-rc",
            "fix_label": "Restart Headless Service",
            "auto_resolution": "Headless service restarted cleanly with 0 MCP/Chrome child processes.",
        }

    if ms["swap"]["total_gib"] < swap_low_gib:
        active_detectors["live:swap_low"] = {
            "severity": "danger" if ms["swap"]["total_gib"] == 0 else "warn",
            "title": f"Low anti-OOM swap buffer ({ms['swap']['total_gib']} GiB total)",
            "detail": f"Recommend >= {rec['swap_target_gb']} GB swap on this {profile['ram_total_gib']} GiB VM to absorb Node/MCP bursts.",
            "fix_action": "audit",
            "fix_label": "Run Diagnostic Audit",
            "auto_resolution": f"Swap buffer expanded ({ms['swap']['total_gib']} GiB active).",
        }

    if not bashrc_clean:
        active_detectors["live:dup_hooks"] = {
            "severity": "warn",
            "title": "Shell autostart hook for agy remote-control detected in .bashrc",
            "detail": "Remove 'agy remote-control start' from ~/.bashrc and rely on systemd --user instead to prevent duplicate daemons.",
            "fix_action": "audit",
            "fix_label": "Inspect Startup Hooks",
            "auto_resolution": "Duplicate .bashrc startup hook cleared.",
        }

    ts = now_iso()
    with LEDGER_LOCK:
        ledger = load_ledger()
        items: List[Dict[str, Any]] = ledger.get("items", [])
        dismissed_fps = set(ledger.get("dismissed_fingerprints", []))
        changed = False

        open_by_fp = {it["fingerprint"]: it for it in items if it.get("status") == "open"}

        for fp, it in list(open_by_fp.items()):
            if fp not in active_detectors:
                it["status"] = "resolved"
                it["resolved_at"] = ts
                it["resolution"] = it.pop("pending_resolution", None) or (
                    f"Verified resolved at {ts} ({ms['ram']['avail_gib']} GiB RAM available)."
                )
                changed = True

        for fp, det in active_detectors.items():
            if fp in open_by_fp:
                it = open_by_fp[fp]
                if (
                    it.get("title") != det["title"]
                    or it.get("detail") != det["detail"]
                    or it.get("severity") != det["severity"]
                    or it.get("fix_action") != det["fix_action"]
                    or it.get("fix_label") != det["fix_label"]
                    or it.get("bullets") != det.get("bullets")
                    or it.get("why_safe") != det.get("why_safe")
                    or it.get("copy_cmd") != det.get("copy_cmd")
                    or it.get("pending_resolution") != det["auto_resolution"]
                ):
                    it["title"] = det["title"]
                    it["detail"] = det["detail"]
                    it["severity"] = det["severity"]
                    it["fix_action"] = det["fix_action"]
                    it["fix_label"] = det["fix_label"]
                    it["bullets"] = det.get("bullets") or []
                    it["why_safe"] = det.get("why_safe") or ""
                    it["copy_cmd"] = det.get("copy_cmd") or ""
                    it["pending_resolution"] = det["auto_resolution"]
                    changed = True
            else:
                dismissed_fps.discard(fp)
                new_item = {
                    "id": f"iss-{int(time.time() * 1000)}-{secrets.token_hex(3)}",
                    "fingerprint": fp,
                    "status": "open",
                    "severity": det["severity"],
                    "title": det["title"],
                    "detail": det["detail"],
                    "bullets": det.get("bullets") or [],
                    "why_safe": det.get("why_safe") or "",
                    "copy_cmd": det.get("copy_cmd") or "",
                    "resolution": None,
                    "pending_resolution": det["auto_resolution"],
                    "opened_at": ts,
                    "resolved_at": None,
                    "fix_action": det["fix_action"],
                    "fix_label": det["fix_label"],
                }
                items.insert(0, new_item)
                changed = True

        open_items = [it for it in items if it.get("status") == "open"]
        resolved_items = [
            it
            for it in items
            if it.get("status") == "resolved" and it.get("fingerprint") not in dismissed_fps
        ]
        resolved_items.sort(key=lambda x: x.get("resolved_at") or "", reverse=True)
        if len(resolved_items) > MAX_RESOLVED_HISTORY:
            resolved_items = resolved_items[:MAX_RESOLVED_HISTORY]
            changed = True

        open_items.sort(
            key=lambda x: (
                0 if x.get("severity") == "danger" else 1,
                -(int(x.get("id", "0").split("-")[1]) if "-" in x.get("id", "") and x.get("id", "").split("-")[1].isdigit() else 0),
            )
        )

        merged = open_items + resolved_items
        if changed or len(merged) != len(items):
            ledger["items"] = merged
            ledger["dismissed_fingerprints"] = sorted(dismissed_fps)
            save_ledger(ledger)

    eff_limits = profile.get("effective", rec)
    eff_high_mb = int(eff_limits.get("memory_high_mb", rec["memory_high_mb"]))
    eff_max_mb = int(eff_limits.get("memory_max_mb", rec["memory_max_mb"]))
    uncapped_pids = cp["uncapped_agy"]
    headless_cnt = cp["cgroup"]["headless_agy_count"]
    mcp_cnt = cp["cgroup"]["headless_mcp_count"]

    heap_bullets: List[str] = []
    heap_copy_cmd = ""
    if heap_alias_ok and not uncapped_pids:
        heap_detail = f"Shell exports --max-old-space-size={rec_heap_mb} and all active agy sessions have a heap cap."
        heap_remediation = ""
        heap_fix_action = None
        heap_fix_label = None
    elif not heap_alias_ok:
        heap_detail = "NODE_OPTIONS=--max-old-space-size is not configured in ~/.bash_aliases or ~/.bashrc."
        heap_remediation = "Click Apply Recommended Limits to write the shell heap cap, then open a new terminal."
        heap_fix_action = "apply-recommended"
        heap_fix_label = "Apply Recommended Limits"
    else:
        details = cp.get("uncapped_agy_details") or [{"pid": p, "tty": "?", "cwd": "", "age": "", "started": ""} for p in uncapped_pids]
        heap_bullets = [
            f"{item.get('tty', '?')}{' • ' + item['cwd'] if item.get('cwd') else ''} • PID {item['pid']}"
            f"{' • started ' + item['started'] + ' (' + item['age'] + ' ago)' if item.get('started') else ''}"
            for item in details
        ]
        heap_detail = (
            f"Shell config is set, but {len(uncapped_pids)} running agy session(s) started before "
            f"NODE_OPTIONS was exported:"
        )
        heap_remediation = (
            "In each terminal tab listed above, press Ctrl+D twice to exit agy, then paste the command below "
            "(live interactive tabs cannot be respawned from a background daemon; new tabs inherit NODE_OPTIONS automatically)."
        )
        heap_copy_cmd = "source ~/.bash_aliases && agy --continue"
        heap_fix_action = None
        heap_fix_label = None

    if not daemon_installed:
        worker_note = ""
        if worker_timer_active:
            worker_note = f" ({WORKER_TIMER_UNIT} is active)"
        elif worker_timer_installed:
            worker_note = f" ({WORKER_TIMER_UNIT} installed, inactive)"
        headless_guardrail = {
            "name": "Single Headless Service",
            "ok": True,
            "advisory": True,
            "description": "Ensures exactly one remote-control daemon is running with no duplicate instances.",
            "status_detail": (
                f"Remote Control daemon not enabled (interactive/worker-only mode{worker_note}). "
                "Run `agy remote-control start` if you want remote mobile/web control."
            ),
            "remediation": "",
            "fix_action": None,
            "fix_label": None,
        }
    else:
        headless_guardrail = {
            "name": "Single Headless Service",
            "ok": active_rc and headless_cnt == 1,
            "description": "Ensures exactly one remote-control daemon is running with no duplicate instances.",
            "status_detail": (
                f"{DAEMON_UNIT} is active with 1 headless instance."
                if (active_rc and headless_cnt == 1)
                else f"{DAEMON_UNIT} active={active_rc}, running instances={headless_cnt}."
            ),
            "remediation": f"Restart {DAEMON_UNIT} to restore a single clean headless instance.",
            "fix_action": "restart-rc",
            "fix_label": "Restart Headless Service",
        }

    if cgroup_version == 1:
        cgroup_guardrail = {
            "name": "Cgroup Memory Caps",
            "ok": True,
            "advisory": True,
            "description": "Enforces systemd cgroup v2 MemoryHigh and MemoryMax ceilings on the headless daemon.",
            "status_detail": (
                "Host uses legacy cgroups v1 — systemd MemoryHigh/MemoryMax ceilings are unavailable; "
                "relying on NODE_OPTIONS + swap. Upgrading to Baguette Linux enables cgroups v2."
            ),
            "remediation": "",
            "fix_action": None,
            "fix_label": None,
        }
    elif not daemon_installed and not cp["cgroup"]["caps_enforced"]:
        cgroup_guardrail = {
            "name": "Cgroup Memory Caps",
            "ok": True,
            "advisory": True,
            "description": "Enforces systemd cgroup v2 MemoryHigh and MemoryMax ceilings on the headless daemon.",
            "status_detail": (
                f"Cgroups v2 available (target: {eff_high_mb}M / {eff_max_mb}M); "
                f"ceilings will enforce once {DAEMON_UNIT} is enabled."
            ),
            "remediation": "",
            "fix_action": None,
            "fix_label": None,
        }
    else:
        cgroup_guardrail = {
            "name": "Cgroup Memory Caps",
            "ok": cp["cgroup"]["caps_enforced"],
            "description": "Enforces systemd cgroup v2 MemoryHigh and MemoryMax ceilings on the headless daemon.",
            "status_detail": (
                f"Active ceiling: {cp['cgroup']['high_gib']} GiB soft / {cp['cgroup']['max_gib']} GiB hard."
                if cp["cgroup"]["caps_enforced"]
                else f"No cgroup memory limit enforced (target: {eff_high_mb}M / {eff_max_mb}M)."
            ),
            "remediation": "Apply Recommended Limits to install the systemd cgroup drop-in and restart the daemon.",
            "fix_action": "apply-recommended",
            "fix_label": "Apply Recommended Limits",
        }

    guardrails = [
        headless_guardrail,
        cgroup_guardrail,
        {
            "name": "Zero Headless Chrome/MCPs",
            "ok": mcp_cnt == 0,
            "description": "Verifies the background daemon is not spawning heavy browser or stdio MCP child trees.",
            "status_detail": (
                "0 MCP or automation Chrome processes inside the headless cgroup."
                if mcp_cnt == 0
                else f"Detected {mcp_cnt} unexpected MCP/Chrome process(es) inside the headless cgroup."
            ),
            "remediation": "Restart the headless service so it relaunches under the isolated zero-MCP profile.",
            "fix_action": "restart-rc",
            "fix_label": "Restart Headless Service",
        },
        {
            "name": f"V8 Heap Cap ({rec_heap_mb} MiB)",
            "ok": heap_alias_ok and not uncapped_pids,
            "description": "Caps Node/V8 heap size via NODE_OPTIONS so MCP servers garbage-collect before exhausting RAM.",
            "status_detail": heap_detail,
            "bullets": heap_bullets,
            "remediation": heap_remediation,
            "copy_cmd": heap_copy_cmd,
            "fix_action": heap_fix_action,
            "fix_label": heap_fix_label,
        },
        {
            "name": "Swap Capacity",
            "ok": ms["swap"]["total_gib"] >= swap_low_gib,
            "description": "Confirms sufficient swap space is available to absorb short memory spikes without OOM kills.",
            "status_detail": f"{ms['swap']['total_gib']} GiB swap configured (minimum recommended: {swap_low_gib} GiB).",
            "remediation": f"Run a diagnostic audit or configure at least {rec['swap_target_gb']} GB of swap via agy-vm-optimizer.sh optimize.",
            "fix_action": "audit",
            "fix_label": "Run Diagnostic Audit",
        },
        {
            "name": "Root Disk Headroom",
            "ok": disk["used_pct"] < warn_disk,
            "description": "Keeps root filesystem usage below warning levels so updates, logs, and swap stay healthy.",
            "status_detail": f"Root disk (/) is {disk['used_pct']}% used ({disk['avail_gib']} GiB free; warn >= {warn_disk:.0f}%).",
            "remediation": "Run Deep Clean Disk to clear regenerable npm, npx, pip, apt, and journal caches.",
            "fix_action": "deep-clean",
            "fix_label": "Deep Clean Disk",
        },
        {
            "name": "AGY Wall Alert Hook",
            "ok": wall_hook_ok,
            "description": "Registers SessionStart/PreInvocation hooks to warn inside active AGY sessions when resources run low.",
            "status_detail": (
                "Active in ~/.gemini/config/hooks.json."
                if wall_hook_ok
                else "Hook entry missing or disabled in ~/.gemini/config/hooks.json."
            ),
            "remediation": "Apply Recommended Limits to register the AGY wall-notification hook.",
            "fix_action": "apply-recommended",
            "fix_label": "Apply Guardrails & Hook",
        },
        {
            "name": "No Duplicate Hooks",
            "ok": bashrc_clean,
            "description": "Ensures ~/.bashrc does not auto-launch duplicate remote-control daemons alongside systemd.",
            "status_detail": (
                "No conflicting autostart snippet found in ~/.bashrc."
                if bashrc_clean
                else "Found 'agy remote-control start' in ~/.bashrc alongside systemd user service."
            ),
            "remediation": "Remove the 'agy remote-control start' line from ~/.bashrc and rely on systemd.",
            "fix_action": "audit",
            "fix_label": "Inspect Startup Hooks",
        },
    ]

    public_items = [{k: v for k, v in it.items() if k != "pending_resolution"} for it in merged]
    danger_open = sum(1 for it in open_items if it.get("severity") == "danger")

    return {
        "issues": public_items,
        "issues_summary": {
            "open_count": len(open_items),
            "danger_count": danger_open,
            "warn_count": len(open_items) - danger_open,
            "resolved_count": len(resolved_items),
        },
        "guardrails": {
            "healthy_count": sum(1 for g in guardrails if g["ok"]),
            "total_count": len(guardrails),
            "items": guardrails,
        },
    }


def dismiss_issues(issue_id: str | None = None, all_resolved: bool = False) -> Dict[str, Any]:
    with LEDGER_LOCK:
        ledger = load_ledger()
        items = ledger.get("items", [])
        dismissed_fps = set(ledger.get("dismissed_fingerprints", []))
        kept = []
        removed = 0
        for it in items:
            if it.get("status") == "resolved" and (all_resolved or it.get("id") == issue_id):
                if it.get("fingerprint"):
                    dismissed_fps.add(it["fingerprint"])
                removed += 1
            else:
                kept.append(it)
        ledger["items"] = kept
        ledger["dismissed_fingerprints"] = sorted(dismissed_fps)
        save_ledger(ledger)
    return {"ok": True, "dismissed": removed}


def collect_status() -> Dict[str, Any]:
    ms = collect_mem_and_swap()
    disk = collect_disk_usage("/")
    cp = collect_cgroup_and_processes()
    caps = detect_capabilities()
    profile = probe_system(STATE_DIR)
    wall_hook_ok = is_wall_hook_installed()

    daemon_installed = is_user_unit_installed(DAEMON_UNIT)
    active_rc = is_user_unit_active(DAEMON_UNIT)
    worker_timer_installed = is_user_unit_installed(WORKER_TIMER_UNIT)
    worker_timer_active = is_user_unit_active(WORKER_TIMER_UNIT)
    cgroup_version = int(profile.get("cgroup_version") or detect_cgroup_version())
    bashrc_clean = "agy remote-control start" not in read_text(REAL_HOME / ".bashrc")
    aliases_txt = read_text(REAL_HOME / ".bash_aliases") + "\n" + read_text(REAL_HOME / ".bashrc")
    heap_alias_ok = "--max-old-space-size=" in aliases_txt

    uptime_sec = float((read_text(Path("/proc/uptime"), "0 0").split() or ["0"])[0])
    mins = int(uptime_sec // 60)
    uptime_str = f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins}m"
    load_avg = " ".join(read_text(Path("/proc/loadavg")).split()[:3])

    issue_bundle = sync_issues_and_guardrails(
        ms=ms,
        disk=disk,
        profile=profile,
        cp=cp,
        active_rc=active_rc,
        bashrc_clean=bashrc_clean,
        heap_alias_ok=heap_alias_ok,
        wall_hook_ok=wall_hook_ok,
        daemon_installed=daemon_installed,
        worker_timer_active=worker_timer_active,
        worker_timer_installed=worker_timer_installed,
        cgroup_version=cgroup_version,
    )

    return {
        "hostname": socket.gethostname(),
        "server_boot_id": SERVER_BOOT_ID,
        "uptime": uptime_str,
        "kernel": os.uname().release,
        "load_avg": load_avg,
        "capabilities": caps,
        "ram": ms["ram"],
        "swap": ms["swap"],
        "disk": disk,
        "system_profile": profile,
        "wall_hook_installed": wall_hook_ok,
        "cgroup": {
            **cp["cgroup"],
            "service_active": active_rc,
            "daemon_installed": daemon_installed,
            "worker_timer_installed": worker_timer_installed,
            "worker_timer_active": worker_timer_active,
            "cgroup_version": cgroup_version,
        },
        "issues": issue_bundle["issues"],
        "issues_summary": issue_bundle["issues_summary"],
        "guardrails": issue_bundle["guardrails"],
        "agy_trees": cp["agy_trees"],
        "gui_sidecars": cp["gui_sidecars"],
        "claude_sessions": cp["claude_sessions"],
        "top_processes": cp["top_processes"],
    }


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_bytes(self, status: int, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _check_host(self) -> bool:
        host_hdr = (self.headers.get("Host") or "").strip().lower()
        return bool(re.fullmatch(r"(?:127\.0\.0\.1|localhost)(?::\d{1,5})?", host_hdr))

    def _check_same_origin(self) -> bool:
        sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sec_fetch_site and sec_fetch_site not in ("same-origin", "none"):
            return False
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin:
            m = re.fullmatch(r"https?://((?:127\.0\.0\.1|localhost)(?::\d{1,5})?)", origin)
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            if not m or m.group(1) != host_hdr:
                return False
        return True

    def do_GET(self) -> None:
        if not self._check_host():
            self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"Forbidden host")
            return

        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            html = (
                (APP_DIR / "index.html")
                .read_text(encoding="utf-8")
                .replace("__CSRF_TOKEN__", CSRF_TOKEN)
                .replace("__SERVER_BOOT_ID__", SERVER_BOOT_ID)
            )
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", html.encode("utf-8"))
        elif path == "/icon.svg":
            self._send_bytes(HTTPStatus.OK, "image/svg+xml", (APP_DIR / "icon.svg").read_bytes())
        elif path == "/manifest.webmanifest":
            self._send_bytes(
                HTTPStatus.OK,
                "application/manifest+json; charset=utf-8",
                (APP_DIR / "manifest.webmanifest").read_bytes(),
            )
        elif path == "/api/status":
            payload = json.dumps(collect_status()).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", payload)
        elif path == "/api/csrf":
            if not self._check_same_origin():
                self._send_bytes(
                    HTTPStatus.FORBIDDEN,
                    "application/json; charset=utf-8",
                    b'{"ok":false,"output":"Cross-origin request forbidden"}',
                )
                return
            payload = json.dumps({"csrf_token": CSRF_TOKEN, "server_boot_id": SERVER_BOOT_ID}).encode("utf-8")
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", payload)
        else:
            self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not found")

    def do_POST(self) -> None:
        global SYSTEM_PROFILE, EXPECTED_HEAP_MB
        if not self._check_host():
            self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"Forbidden host")
            return
        if not self._check_same_origin():
            self._send_bytes(
                HTTPStatus.FORBIDDEN,
                "application/json; charset=utf-8",
                b'{"ok":false,"output":"Cross-origin request forbidden"}',
            )
            return
        token = self.headers.get("X-AGY-Token") or ""
        if not hmac.compare_digest(token, CSRF_TOKEN):
            err_body = json.dumps(
                {
                    "ok": False,
                    "code": "csrf_invalid",
                    "output": "Invalid CSRF token — dashboard service restarted; reload the page or retry.",
                }
            ).encode("utf-8")
            self._send_bytes(HTTPStatus.FORBIDDEN, "application/json; charset=utf-8", err_body)
            return

        try:
            raw_len = int(self.headers.get("Content-Length", "0") or "0")
        except ValueError:
            raw_len = 0
        length = max(0, min(4096, raw_len))
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            req = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            req = {}
        if not isinstance(req, dict):
            req = {}

        if self.path == "/api/issues/dismiss":
            res = dismiss_issues(
                issue_id=str(req.get("id")) if req.get("id") else None,
                all_resolved=bool(req.get("all_resolved", False)),
            )
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"))
            return

        if self.path == "/api/headroom":
            t0 = time.monotonic()
            reset = bool(req.get("reset", False))
            if reset:
                res = apply_recommended_guardrails(
                    REAL_HOME,
                    REPO_DIR,
                    STATE_DIR,
                    daemon_unit=DAEMON_UNIT,
                    restart_daemon=True,
                    reset_overrides=True,
                )
            else:
                try:
                    overrides = {
                        "heap_cap_mb": int(req["heap_cap_mb"]),
                        "memory_high_mb": int(req["memory_high_mb"]),
                        "memory_max_mb": int(req["memory_max_mb"]),
                    }
                except (KeyError, TypeError, ValueError):
                    self._send_bytes(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        json.dumps({"ok": False, "output": "Provide integer values for heap_cap_mb, memory_high_mb, and memory_max_mb."}).encode(),
                    )
                    return
                res = apply_recommended_guardrails(
                    REAL_HOME,
                    REPO_DIR,
                    STATE_DIR,
                    daemon_unit=DAEMON_UNIT,
                    restart_daemon=True,
                    overrides=overrides,
                )
            if not res.get("ok"):
                self._send_bytes(
                    HTTPStatus.BAD_REQUEST,
                    "application/json; charset=utf-8",
                    json.dumps({"ok": False, "output": res.get("output") or res.get("error", "Invalid limits")}).encode(),
                )
                return
            SYSTEM_PROFILE = res["profile"]
            EXPECTED_HEAP_MB = str(SYSTEM_PROFILE["effective"]["heap_cap_mb"])
            res["duration_s"] = round(time.monotonic() - t0, 2)
            self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps(res).encode("utf-8"))
            return

        if self.path != "/api/action":
            self._send_bytes(HTTPStatus.NOT_FOUND, "application/json", b'{"ok":false,"output":"Not found"}')
            return

        action = str(req.get("action", ""))
        allowed = build_allowed_actions()
        cmd = allowed.get(action)
        if not cmd:
            self._send_bytes(
                HTTPStatus.BAD_REQUEST,
                "application/json; charset=utf-8",
                json.dumps({"ok": False, "exit_code": 2, "duration_s": 0, "output": f"Unknown action: {action}"}).encode(),
            )
            return

        t0 = time.monotonic()
        env = os.environ.copy()
        env["HOME"] = str(REAL_HOME)
        env["PATH"] = f"{REAL_HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env, check=False)
            out = sanitize_cmd((proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else ""))
            if action == "apply-recommended" and proc.returncode == 0:
                SYSTEM_PROFILE = probe_system(STATE_DIR)
                EXPECTED_HEAP_MB = str(SYSTEM_PROFILE["effective"]["heap_cap_mb"])
            resp = {
                "ok": proc.returncode == 0,
                "exit_code": proc.returncode,
                "duration_s": round(time.monotonic() - t0, 2),
                "output": out.strip() or "(completed with no stdout)",
            }
        except subprocess.TimeoutExpired:
            resp = {
                "ok": False,
                "exit_code": 124,
                "duration_s": round(time.monotonic() - t0, 2),
                "output": "Timed out after 60s.",
            }

        self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", json.dumps(resp).encode("utf-8"))


def main() -> None:
    start_wall_watchdog()
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    rec = SYSTEM_PROFILE["recommended"]
    print(
        f"AGY VM Control listening on http://{HOST}:{PORT} "
        f"(probed {SYSTEM_PROFILE['ram_total_gib']}G RAM, tier={rec['tier']}, "
        f"rec heap={rec['heap_cap_mb']}M, cg={rec['memory_high_mb']}M/{rec['memory_max_mb']}M)",
        flush=True,
    )
    srv.serve_forever()


if __name__ == "__main__":
    main()
