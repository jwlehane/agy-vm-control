#!/usr/bin/env python3
"""app/server.py — AGY & VM Memory Control

Portable, zero-dependency (Python 3 stdlib) local telemetry server, stateful
issue/resolution ledger, and CSRF-protected script runner for Linux VMs running
Google Antigravity CLI (`agy`) on memory-constrained devices (Android 16 AVF /
Googlebook, ChromeOS Crostini, WSL2, or lightweight cloud devboxes).

Provenance:
- Assistant Involvement: Created & generalized with Google Antigravity Assistant
- Timestamp: 2026-12-02T03:10:00Z
- Origin Host: jlc-googlebook
- Conversation ID: 678e3208-1fda-4046-b959-7e63daab5374
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import socket
import subprocess
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List

APP_DIR = Path(__file__).resolve().parent
REPO_DIR = APP_DIR.parent
REAL_HOME = Path(os.environ.get("AGY_CONTROL_USER_HOME") or Path.home())
UID = os.getuid()

# Preserve existing state dir on jlc-googlebook; default to XDG_STATE_HOME elsewhere
_legacy_state = REAL_HOME / ".local/state/gb-agy-control"
_xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (REAL_HOME / ".local/state")) / "agy-vm-control"
STATE_DIR = Path(os.environ.get("AGY_CONTROL_STATE_DIR") or (_legacy_state if _legacy_state.is_dir() else _xdg_state))
LEDGER_PATH = STATE_DIR / "issues_ledger.json"

HOST = os.environ.get("GB_CONTROL_HOST", os.environ.get("AGY_CONTROL_HOST", "127.0.0.1"))
PORT = int(os.environ.get("GB_CONTROL_PORT", os.environ.get("AGY_CONTROL_PORT", "8765")))
DAEMON_UNIT = os.environ.get("AGY_DAEMON_UNIT", "antigravity-cli-daemon.service")
EXPECTED_HEAP_MB = os.environ.get("AGY_HEAP_CAP_MB", "3072")
CSRF_TOKEN = secrets.token_hex(24)
MAX_RESOLVED_HISTORY = 25
LEDGER_LOCK = threading.Lock()

CGROUP_DIR = Path(
    f"/sys/fs/cgroup/user.slice/user-{UID}.slice/user@{UID}.service/app.slice/{DAEMON_UNIT}"
)


def resolve_optimizer_script() -> Path:
    host_script = REAL_HOME / "gb-hp14-optimizer.sh"
    if host_script.is_file():
        return host_script
    return REPO_DIR / "scripts/agy-vm-optimizer.sh"


def detect_capabilities() -> Dict[str, bool]:
    board_bin = REAL_HOME / ".local/bin/board"
    kanban_state = REAL_HOME / ".local/state/jlc-board/status.json"
    agy_sync_bin = shutil.which("agy-sync") or (REAL_HOME / ".local/bin/agy-sync")
    has_agy_sync = bool(
        (isinstance(agy_sync_bin, str) and Path(agy_sync_bin).exists())
        or (isinstance(agy_sync_bin, Path) and agy_sync_bin.exists())
    )
    return {
        "kanban": board_bin.is_file() or kanban_state.is_file(),
        "agy_sync": has_agy_sync,
    }


def build_allowed_actions() -> Dict[str, List[str]]:
    opt_script = str(resolve_optimizer_script())
    agy_bin = shutil.which("agy") or str(REAL_HOME / ".local/bin/agy")
    actions: Dict[str, List[str]] = {
        "reap": ["/bin/bash", opt_script, "reap"],
        "audit": ["/bin/bash", opt_script, "audit"],
        "prune-check": ["/bin/bash", opt_script, "prune-agy"],
        "restart-rc": [
            "/bin/bash",
            "-c",
            f"systemctl --user restart {DAEMON_UNIT} && sleep 3 && "
            f"systemctl --user status {DAEMON_UNIT} --no-pager -l && "
            f"({agy_bin} remote-control status || true)",
        ],
        "daemon-logs": [
            "/bin/bash",
            "-c",
            f"systemctl --user status {DAEMON_UNIT} --no-pager -l && echo '' && "
            f"journalctl --user -u {DAEMON_UNIT} -n 35 --no-pager",
        ],
    }

    caps = detect_capabilities()
    if caps["kanban"]:
        sync_part = (
            f"{REAL_HOME}/.local/bin/jlc-node-sync.sh && echo '' && "
            if (REAL_HOME / ".local/bin/jlc-node-sync.sh").is_file()
            else ""
        )
        actions["board-check"] = [
            "/bin/bash",
            "-c",
            sync_part
            + f"echo '=== BOARD WHOAMI ===' && {REAL_HOME}/.local/bin/board whoami && echo '' && "
            + f"echo '=== READY CARDS ===' && {REAL_HOME}/.local/bin/board list --status ready | head -n 20",
        ]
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


def collect_cgroup_and_processes() -> Dict[str, Any]:
    cur_b = int(read_text(CGROUP_DIR / "memory.current", "0") or "0")
    high_raw = read_text(CGROUP_DIR / "memory.high", "max")
    max_raw = read_text(CGROUP_DIR / "memory.max", "max")
    high_b = int(high_raw) if high_raw.isdigit() else 0
    max_b = int(max_raw) if max_raw.isdigit() else 0

    cg_procs = set(read_text(CGROUP_DIR / "cgroup.procs").split())

    ps_res = subprocess.run(
        ["ps", "-eo", "pid,ppid,tty,stat,rss,pmem,args", "--sort=-rss"],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )

    top_processes: List[Dict[str, Any]] = []
    agy_trees: List[Dict[str, Any]] = []
    headless_mcp_count = 0
    headless_agy_count = 0
    suspended_agy: List[Dict[str, Any]] = []
    orphan_mcps: List[Dict[str, Any]] = []
    uncapped_agy: List[str] = []

    for line in ps_res.stdout.splitlines()[1:]:
        parts = line.strip().split(None, 6)
        if len(parts) < 7:
            continue
        pid, ppid, tty, stat, rss_kb, pmem, cmd = parts
        rss_mib = round(int(rss_kb) / 1024, 1)

        if len(top_processes) < 10:
            top_processes.append(
                {
                    "pid": int(pid),
                    "tty": tty,
                    "stat": stat,
                    "rss_mib": rss_mib,
                    "mem_pct": pmem,
                    "cmd": cmd[:140],
                }
            )

        if pid in cg_procs and any(k in cmd for k in ("mcp", "chrome-devtools", "npm exec")):
            headless_mcp_count += 1

        if "/agy remote-control serve" in cmd or cmd == "agy" or cmd.startswith("agy "):
            env_raw = read_text(Path(f"/proc/{pid}/environ"))
            has_cap = "--max-old-space-size=" in env_raw
            if not has_cap:
                uncapped_agy.append(pid)
            if "remote-control serve" in cmd:
                headless_agy_count += 1
                kind = "Headless Remote-Control Daemon"
            elif stat.startswith("T"):
                kind = "Suspended (Ctrl+Z) CLI Session"
            else:
                kind = "Interactive CLI Session"
            if stat.startswith("T"):
                suspended_agy.append({"pid": pid, "rss_mib": rss_mib, "cmd": cmd[:60]})
            agy_trees.append(
                {
                    "pid": int(pid),
                    "tty": tty,
                    "rss_mib": rss_mib,
                    "kind": kind,
                    "cmd": cmd[:100],
                    "heap_cap": "Suspended (T)" if stat.startswith("T") else (f"Heap Cap {EXPECTED_HEAP_MB}M" if has_cap else "Uncapped"),
                    "tone": "warn" if (stat.startswith("T") or not has_cap) else "ok",
                }
            )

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
    }


def sync_issues_and_guardrails(
    ms: Dict[str, Any],
    cp: Dict[str, Any],
    active_rc: bool,
    dup_units: List[str],
    bashrc_clean: bool,
    heap_alias_ok: bool,
    has_kanban: bool,
    poll_age_s: int,
) -> Dict[str, Any]:
    """Evaluate live machine issues, reconcile open->resolved transitions, and persist ledger."""
    active_detectors: Dict[str, Dict[str, Any]] = {}

    if cp["suspended_agy"]:
        pids = ",".join(sorted(x["pid"] for x in cp["suspended_agy"]))
        total_mib = round(sum(x["rss_mib"] for x in cp["suspended_agy"]), 1)
        fp = f"suspended_agy:{pids}"
        active_detectors[fp] = {
            "severity": "warn",
            "title": f"Suspended (Ctrl+Z) AGY session holding {total_mib} MiB RAM",
            "detail": f"Stopped T-state PID(s): {pids}. Suspended sessions hold V8/Go heap + child MCPs without progressing.",
            "fix_action": "reap",
            "fix_label": "🧹 Reap Suspended AGY",
            "auto_resolution": f"Suspended AGY PID(s) {pids} reaped (~{total_mib} MiB freed).",
        }

    if cp["orphan_mcps"]:
        pids = ",".join(sorted(x["pid"] for x in cp["orphan_mcps"]))
        names = ", ".join(f"{x['name']}({x['pid']})" for x in cp["orphan_mcps"])
        total_mib = round(sum(x["rss_mib"] for x in cp["orphan_mcps"]), 1)
        fp = f"orphan_mcps:{pids}"
        active_detectors[fp] = {
            "severity": "warn",
            "title": f"{len(cp['orphan_mcps'])} detached orphan MCP server(s) leaking {total_mib} MiB",
            "detail": f"Orphaned to PID 1 (TTY=?): {names}. Left behind when a prior terminal closed abruptly.",
            "fix_action": "reap",
            "fix_label": "🧹 Reap Orphan MCPs",
            "auto_resolution": f"Reaped {len(cp['orphan_mcps'])} orphan MCP process(es) ({names}, ~{total_mib} MiB freed).",
        }

    psi_val = float(ms["ram"]["psi_some_avg10"] or 0.0)
    if ms["ram"]["used_pct"] >= 85.0 or psi_val >= 5.0:
        sev = "danger" if (ms["ram"]["used_pct"] >= 91.0 or psi_val >= 15.0) else "warn"
        active_detectors["live:ram_pressure"] = {
            "severity": sev,
            "title": f"Elevated VM RAM pressure ({ms['ram']['used_pct']}% used, {ms['ram']['avail_gib']} GiB free)",
            "detail": f"Used {ms['ram']['used_gib']}/{ms['ram']['total_gib']} GiB, PSI avg10={psi_val:.2f}%.",
            "fix_action": "reap",
            "fix_label": "🧹 Reap RAM Hogs",
            "auto_resolution": "VM RAM pressure returned to safe operating headroom.",
        }

    if not active_rc or cp["cgroup"]["headless_agy_count"] != 1:
        active_detectors["live:headless_rc"] = {
            "severity": "danger",
            "title": f"Headless daemon ({DAEMON_UNIT}) not running cleanly",
            "detail": f"active={active_rc}, headless_agy_instances={cp['cgroup']['headless_agy_count']}.",
            "fix_action": "restart-rc",
            "fix_label": "🔄 Restart Headless RC",
            "auto_resolution": f"{DAEMON_UNIT} restored to single active headless instance.",
        }

    if active_rc and not cp["cgroup"]["caps_enforced"]:
        active_detectors["live:cgroup_caps"] = {
            "severity": "danger",
            "title": "Cgroup v2 MemoryHigh/MemoryMax guardrails missing on headless service",
            "detail": f"high={cp['cgroup']['high_gib']}, max={cp['cgroup']['max_gib']} (expected bounded cgroup v2 limits).",
            "fix_action": "restart-rc",
            "fix_label": "🔄 Re-apply Service Caps",
            "auto_resolution": "Cgroup v2 MemoryHigh and MemoryMax verified active.",
        }

    if cp["cgroup"]["headless_mcp_count"] > 0:
        active_detectors["live:headless_mcp_leak"] = {
            "severity": "warn",
            "title": f"Headless daemon spawned {cp['cgroup']['headless_mcp_count']} unexpected MCP/Chrome process(es)",
            "detail": "Headless service should use the isolated lightweight profile with 0 stdio MCPs.",
            "fix_action": "restart-rc",
            "fix_label": "🔄 Restart Clean Headless",
            "auto_resolution": "Headless service restarted cleanly with 0 MCP/Chrome child processes.",
        }

    if ms["swap"]["total_gib"] < 4.0:
        active_detectors["live:swap_low"] = {
            "severity": "danger" if ms["swap"]["total_gib"] == 0 else "warn",
            "title": f"Low anti-OOM swap buffer ({ms['swap']['total_gib']} GiB total)",
            "detail": "Recommend >= 8–12 GB swapfile on constrained 8 GB VMs to absorb Node/MCP bursts.",
            "fix_action": "audit",
            "fix_label": "🩺 Run Diagnostic Audit",
            "auto_resolution": f"Swap buffer expanded ({ms['swap']['total_gib']} GiB active).",
        }

    if dup_units or not bashrc_clean:
        active_detectors["live:dup_hooks"] = {
            "severity": "warn",
            "title": "Duplicate startup unit or .bashrc autostart hook detected",
            "detail": f"enabled_duplicates={dup_units}, bashrc_clean={bashrc_clean}.",
            "fix_action": "audit",
            "fix_label": "🩺 Inspect Hooks",
            "auto_resolution": "Duplicate startup hooks cleared.",
        }

    if has_kanban and (poll_age_s < 0 or poll_age_s > 600):
        age_lbl = "never" if poll_age_s < 0 else f"{poll_age_s}s ago"
        active_detectors["live:kanban_stale"] = {
            "severity": "warn",
            "title": f"Kanban board poll is stale (last poll: {age_lbl})",
            "detail": "Board host SSH/Tailscale may have been temporarily unreachable while asleep.",
            "fix_action": "board-check",
            "fix_label": "📋 Sync & Poll Board",
            "auto_resolution": f"Kanban board connectivity restored (latest poll {max(0, poll_age_s)}s ago).",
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
                ):
                    it["title"] = det["title"]
                    it["detail"] = det["detail"]
                    it["severity"] = det["severity"]
                    changed = True
                it["pending_resolution"] = det["auto_resolution"]
            else:
                dismissed_fps.discard(fp)
                new_item = {
                    "id": f"iss-{int(time.time() * 1000)}-{secrets.token_hex(3)}",
                    "fingerprint": fp,
                    "status": "open",
                    "severity": det["severity"],
                    "title": det["title"],
                    "detail": det["detail"],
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

    guardrails = [
        {"name": "Single Headless Service", "ok": active_rc and cp["cgroup"]["headless_agy_count"] == 1},
        {"name": "Cgroup Memory Caps", "ok": cp["cgroup"]["caps_enforced"]},
        {"name": "Zero Headless Chrome/MCPs", "ok": cp["cgroup"]["headless_mcp_count"] == 0},
        {"name": f"V8 {EXPECTED_HEAP_MB}M Heap Cap", "ok": heap_alias_ok and not cp["uncapped_agy"]},
        {"name": "Swap Anti-OOM Buffer", "ok": ms["swap"]["total_gib"] >= 4.0},
        {"name": "No Duplicate Hooks", "ok": not dup_units and bashrc_clean},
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
    cp = collect_cgroup_and_processes()
    caps = detect_capabilities()

    active_rc = (
        subprocess.run(
            ["systemctl", "--user", "is-active", DAEMON_UNIT],
            capture_output=True,
            text=True,
            timeout=4,
            check=False,
        ).stdout.strip()
        == "active"
    )
    dup_units = []
    for u in ("gb-board-listener.service", "jlc-board-listener.service", "jlc-board-worker.timer"):
        st = subprocess.run(
            ["systemctl", "--user", "is-enabled", u],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        ).stdout.strip()
        if st == "enabled":
            dup_units.append(u)

    bashrc_clean = "agy remote-control start" not in read_text(REAL_HOME / ".bashrc")
    aliases_txt = read_text(REAL_HOME / ".bash_aliases") + "\n" + read_text(REAL_HOME / ".bashrc")
    heap_alias_ok = "--max-old-space-size=" in aliases_txt

    kanban_status_path = REAL_HOME / ".local/state/jlc-board/status.json"
    kanban_ready = 0
    poll_age_s = -1
    if caps["kanban"] and kanban_status_path.is_file():
        try:
            kd = json.loads(kanban_status_path.read_text(encoding="utf-8"))
            kanban_ready = int(kd.get("ready_count", 0))
            poll_age_s = max(0, int(time.time() - float(kd.get("last_poll", 0))))
        except Exception:
            pass

    uptime_sec = float((read_text(Path("/proc/uptime"), "0 0").split() or ["0"])[0])
    mins = int(uptime_sec // 60)
    uptime_str = f"{mins // 60}h {mins % 60}m" if mins >= 60 else f"{mins}m"
    load_avg = " ".join(read_text(Path("/proc/loadavg")).split()[:3])

    issue_bundle = sync_issues_and_guardrails(
        ms=ms,
        cp=cp,
        active_rc=active_rc,
        dup_units=dup_units,
        bashrc_clean=bashrc_clean,
        heap_alias_ok=heap_alias_ok,
        has_kanban=caps["kanban"],
        poll_age_s=poll_age_s,
    )

    return {
        "hostname": socket.gethostname(),
        "uptime": uptime_str,
        "kernel": os.uname().release,
        "load_avg": load_avg,
        "capabilities": caps,
        "ram": ms["ram"],
        "swap": ms["swap"],
        "cgroup": {**cp["cgroup"], "service_active": active_rc},
        "kanban": {"enabled": caps["kanban"], "ready_count": kanban_ready, "poll_age_s": poll_age_s},
        "issues": issue_bundle["issues"],
        "issues_summary": issue_bundle["issues_summary"],
        "guardrails": issue_bundle["guardrails"],
        "agy_trees": cp["agy_trees"],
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
        host_hdr = (self.headers.get("Host") or "").split(":")[0].lower()
        return host_hdr in ("127.0.0.1", "localhost")

    def do_GET(self) -> None:
        if not self._check_host():
            self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"Forbidden host")
            return

        path = self.path.split("?", 1)[0]
        if path in ("/", "/index.html"):
            html = (APP_DIR / "index.html").read_text(encoding="utf-8").replace("__CSRF_TOKEN__", CSRF_TOKEN)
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
        else:
            self._send_bytes(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not found")

    def do_POST(self) -> None:
        if not self._check_host():
            self._send_bytes(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"Forbidden host")
            return
        if self.headers.get("X-GB-Token") != CSRF_TOKEN:
            self._send_bytes(HTTPStatus.FORBIDDEN, "application/json", b'{"ok":false,"output":"Invalid CSRF token"}')
            return

        length = min(4096, int(self.headers.get("Content-Length", "0") or "0"))
        raw = self.rfile.read(length)
        try:
            req = json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            req = {}

        if self.path == "/api/issues/dismiss":
            res = dismiss_issues(
                issue_id=str(req.get("id")) if req.get("id") else None,
                all_resolved=bool(req.get("all_resolved", False)),
            )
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
            out = (proc.stdout or "") + (("\n" + proc.stderr) if proc.stderr else "")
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
    ThreadingHTTPServer.allow_reuse_address = True
    srv = ThreadingHTTPServer((HOST, PORT), DashboardHandler)
    print(f"AGY VM Control listening on http://{HOST}:{PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
