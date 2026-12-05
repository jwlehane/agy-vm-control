#!/usr/bin/env python3
"""scripts/agy-wall-hook.py — AGY SessionStart & PreInvocation wall-alert hook.

Reads lightweight /proc + statvfs + cgroup telemetry in <15ms (zero subprocesses).
When RAM, swap, PSI, root disk, or headless cgroup pressure approaches configured
thresholds, injects a prominent inline wall-style warning banner into the active
AGY session (including remote-control web/mobile sessions) along with exact
`agy-vm-clean` commands that the user or agent can execute immediately.

Always fails open (exits 0 with `{}`) so a hook error never blocks a session.

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T14:42:00Z
- Origin Host: jlc-googlebook
- Conversation ID: 13e35b56-9387-47aa-9667-0e5660418a18
"""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "app"))

try:
    from system_probe import collect_disk_usage, probe_system, read_meminfo, read_text
except Exception:
    # Fail open if imports ever fail
    print("{}")
    sys.exit(0)


def get_state_dir() -> Path:
    real_home = Path(os.environ.get("AGY_CONTROL_USER_HOME") or Path.home())
    legacy = real_home / ".local/state/gb-agy-control"
    xdg = Path(os.environ.get("XDG_STATE_HOME") or (real_home / ".local/state")) / "agy-vm-control"
    return Path(os.environ.get("AGY_CONTROL_STATE_DIR") or (legacy if legacy.is_dir() else xdg))


def evaluate_constraints(state_dir: Path) -> Dict[str, Any]:
    mem = read_meminfo()
    total_kb = max(1, mem.get("MemTotal", 1))
    avail_kb = mem.get("MemAvailable", 0)
    used_kb = max(0, total_kb - avail_kb)
    ram_pct = round((used_kb / total_kb) * 100.0, 1)
    ram_avail_gib = round(avail_kb / 1048576.0, 2)
    ram_total_gib = round(total_kb / 1048576.0, 2)

    swap_total_kb = mem.get("SwapTotal", 0)
    swap_free_kb = mem.get("SwapFree", 0)
    swap_used_kb = max(0, swap_total_kb - swap_free_kb)
    swap_pct = round((swap_used_kb / max(1, swap_total_kb)) * 100.0, 1) if swap_total_kb else 0.0

    psi_avg10 = 0.0
    for line in read_text(Path("/proc/pressure/memory")).splitlines():
        if line.startswith("some "):
            for tok in line.split():
                if tok.startswith("avg10="):
                    try:
                        psi_avg10 = float(tok.split("=", 1)[1])
                    except ValueError:
                        psi_avg10 = 0.0

    disk = collect_disk_usage("/")

    # Load saved thresholds from system_profile.json if available, else compute
    profile_path = state_dir / "system_profile.json"
    rec: Dict[str, Any] = {}
    if profile_path.is_file():
        try:
            rec = json.loads(profile_path.read_text(encoding="utf-8")).get("recommended", {})
        except Exception:
            rec = {}
    if not rec:
        rec = probe_system(state_dir).get("recommended", {})

    warn_ram = float(os.environ.get("AGY_WALL_RAM_WARN", rec.get("warn_ram_pct", 78.0)))
    danger_ram = float(os.environ.get("AGY_WALL_RAM_DANGER", rec.get("danger_ram_pct", 88.0)))
    warn_disk = float(os.environ.get("AGY_WALL_DISK_WARN", rec.get("warn_disk_pct", 85.0)))
    danger_disk = float(os.environ.get("AGY_WALL_DISK_DANGER", rec.get("danger_disk_pct", 92.0)))

    uid = os.getuid()
    daemon_unit = os.environ.get("AGY_DAEMON_UNIT", "antigravity-cli-daemon.service")
    cg_dir = Path(f"/sys/fs/cgroup/user.slice/user-{uid}.slice/user@{uid}.service/app.slice/{daemon_unit}")
    cg_cur = int(read_text(cg_dir / "memory.current", "0") or "0")
    cg_max_raw = read_text(cg_dir / "memory.max", "max")
    cg_max = int(cg_max_raw) if cg_max_raw.isdigit() else 0
    cg_pct = round((cg_cur / cg_max) * 100.0, 1) if cg_max > 0 else 0.0

    alerts: List[str] = []
    severity = "ok"

    def bump(level: str) -> None:
        nonlocal severity
        if level == "danger" or (level == "warn" and severity == "ok"):
            severity = level

    if ram_pct >= danger_ram or psi_avg10 >= 15.0:
        bump("danger")
        alerts.append(f"**RAM CRITICAL:** {ram_pct}% used ({ram_avail_gib} / {ram_total_gib} GiB free, PSI {psi_avg10:.1f}%)")
    elif ram_pct >= warn_ram or psi_avg10 >= 5.0:
        bump("warn")
        alerts.append(f"**RAM High:** {ram_pct}% used ({ram_avail_gib} / {ram_total_gib} GiB free, PSI {psi_avg10:.1f}%)")

    if swap_total_kb > 0 and swap_pct >= 80.0:
        bump("danger" if swap_pct >= 90.0 else "warn")
        alerts.append(f"**Swap High:** {swap_pct}% used ({round(swap_free_kb / 1048576.0, 2)} GiB free)")

    if disk["used_pct"] >= danger_disk:
        bump("danger")
        alerts.append(f"**Disk (`/`) CRITICAL:** {disk['used_pct']}% used ({disk['avail_gib']} GiB free of {disk['total_gib']} GiB)")
    elif disk["used_pct"] >= warn_disk:
        bump("warn")
        alerts.append(f"**Disk (`/`) High:** {disk['used_pct']}% used ({disk['avail_gib']} GiB free of {disk['total_gib']} GiB)")

    if cg_max > 0 and cg_pct >= 80.0:
        bump("danger" if cg_pct >= 92.0 else "warn")
        alerts.append(f"**Headless Cgroup:** {cg_pct}% of ceiling ({round(cg_cur / 1048576.0, 0):.0f} / {round(cg_max / 1048576.0, 0):.0f} MiB)")

    return {
        "hostname": socket.gethostname(),
        "severity": severity,
        "alerts": alerts,
        "ram_pct": ram_pct,
        "ram_avail_gib": ram_avail_gib,
        "ram_total_gib": ram_total_gib,
        "disk_pct": disk["used_pct"],
        "disk_avail_gib": disk["avail_gib"],
        "swap_pct": swap_pct,
        "cg_pct": cg_pct,
    }


def should_emit(state_dir: Path, conv_id: str, event_name: str, severity: str) -> bool:
    if severity == "ok":
        return False
    cooldown_path = state_dir / "wall_cooldown.json"
    now = time.time()
    cache: Dict[str, Any] = {}
    if cooldown_path.is_file():
        try:
            cache = json.loads(cooldown_path.read_text(encoding="utf-8"))
            if not isinstance(cache, dict):
                cache = {}
        except Exception:
            cache = {}

    # Prune old entries (>24h)
    cache = {k: v for k, v in cache.items() if isinstance(v, dict) and now - float(v.get("ts", 0)) < 86400}

    key = conv_id or "global"
    prev = cache.get(key)
    cooldown_s = 60 if severity == "danger" else 180

    emit = False
    if event_name == "SessionStart" or not prev:
        emit = True
    elif severity == "danger" and prev.get("severity") != "danger":
        emit = True
    elif now - float(prev.get("ts", 0)) >= cooldown_s:
        emit = True

    if emit:
        cache[key] = {"ts": now, "severity": severity}
        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            tmp = cooldown_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(cache), encoding="utf-8")
            os.replace(tmp, cooldown_path)
        except OSError:
            pass
    return emit


def build_wall_payload(ev: Dict[str, Any], is_test: bool = False) -> Dict[str, Any]:
    host = ev["hostname"]
    sev = ev["severity"]
    callout = "[!CAUTION]" if sev == "danger" else "[!WARNING]"
    header = (
        f"**SYSTEM WALL TEST (`{host}`)** — AGY wall notifications are active"
        if is_test
        else f"**SYSTEM WALL ALERT (`{host}`)** — Resource constraint approaching"
    )
    bullet_lines = ev["alerts"] or [
        f"**RAM:** {ev['ram_pct']}% used ({ev['ram_avail_gib']} / {ev['ram_total_gib']} GiB free)",
        f"**Disk (`/`):** {ev['disk_pct']}% used ({ev['disk_avail_gib']} GiB free)",
    ]
    bullets = "\n".join(f"> - {b}" for b in bullet_lines)

    user_md = (
        f"> {callout}\n"
        f"> {header}\n"
        f"{bullets}\n"
        "> - **Run from this session (or ask me to run):** "
        "`agy-vm-clean reap` • `agy-vm-clean disk` • `agy-vm-clean status` • `agy-vm-clean restart-rc`"
    )

    model_msg = (
        f"[AGY-VM-CONTROL WALL ALERT on {host} | severity={sev}] "
        + "; ".join(a.replace("**", "") for a in bullet_lines)
        + ". You can run `agy-vm-clean status`, `agy-vm-clean reap` (kills suspended/orphan MCPs), "
        "`agy-vm-clean disk` (clears npm/npx/pip caches), or `agy-vm-clean restart-rc` directly via run_command "
        "if the user asks to clean up or if memory/disk is critically constrained."
    )

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": model_msg,
                    "metadata": {
                        "user_markdown": user_md,
                    },
                }
            }
        ]
    }


def main() -> None:
    try:
        state_dir = get_state_dir()
        if "--test" in sys.argv:
            ev = evaluate_constraints(state_dir)
            print(json.dumps(build_wall_payload(ev, is_test=True), indent=2))
            return

        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        conv_id = str(payload.get("conversationId") or "")
        event_name = str(payload.get("hookEventName") or "PreInvocation")

        ev = evaluate_constraints(state_dir)
        if should_emit(state_dir, conv_id, event_name, ev["severity"]):
            print(json.dumps(build_wall_payload(ev)))
        else:
            print("{}")
    except Exception:
        print("{}")


if __name__ == "__main__":
    main()
