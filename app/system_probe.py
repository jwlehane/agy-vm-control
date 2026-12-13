#!/usr/bin/env python3
"""app/system_probe.py — Hardware probe, adaptive guardrail sizing, and hook installer.

Probes RAM, swap, root disk, and CPU count on first launch (or on demand),
computes safe recommended limits for Node V8 heap (`NODE_OPTIONS`), systemd
cgroup v2 (`MemoryHigh`/`MemoryMax`), and alert thresholds, and can apply them
cleanly on any Linux VM (ChromeOS Crostini, Android AVF, WSL2, cloud devbox).

Provenance:
- Assistant Involvement: Created with Google Antigravity Assistant
- Timestamp: 2026-12-05T14:40:00Z
- Origin Host: jlc-googlebook
- Conversation ID: 13e35b56-9387-47aa-9667-0e5660418a18
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Tuple


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def read_text(path: Path, default: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return default


def _round_128(val_mb: float) -> int:
    return max(256, int(round(val_mb / 128.0) * 128))


def read_meminfo() -> Dict[str, int]:
    mem: Dict[str, int] = {}
    for line in read_text(Path("/proc/meminfo")).splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[1].isdigit():
            mem[parts[0].rstrip(":")] = int(parts[1])
    return mem


def detect_cgroup_version(cgroup_root: Path = Path("/sys/fs/cgroup")) -> int:
    """Detect whether the host uses unified cgroups v2 (2) or legacy cgroups v1 (1)."""
    return 2 if (cgroup_root / "cgroup.controllers").is_file() else 1


def collect_disk_usage(mount_path: str = "/") -> Dict[str, Any]:
    try:
        st = os.statvfs(mount_path)
        total_b = st.f_blocks * st.f_frsize
        avail_b = st.f_bavail * st.f_frsize
        free_b = st.f_bfree * st.f_frsize
        used_b = max(0, total_b - free_b)
        # Match `df` percentage semantics: used / (used + avail)
        denom = max(1, used_b + avail_b)
        used_pct = round((used_b / denom) * 100.0, 1)
        return {
            "mount": mount_path,
            "total_gib": round(total_b / (1024**3), 2),
            "used_gib": round(used_b / (1024**3), 2),
            "avail_gib": round(avail_b / (1024**3), 2),
            "used_pct": used_pct,
        }
    except OSError:
        return {
            "mount": mount_path,
            "total_gib": 0.0,
            "used_gib": 0.0,
            "avail_gib": 0.0,
            "used_pct": 0.0,
        }


def compute_recommendations(total_ram_mib: int, swap_total_mib: int, disk_total_gib: float) -> Dict[str, Any]:
    """Compute hardware-proportional guardrails, alert thresholds, and sizing rationale."""
    total_ram_gib = total_ram_mib / 1024.0

    if total_ram_gib <= 3.5:
        tier = "constrained"
        tier_label = "Constrained VM (<= 3.5 GiB RAM)"
        heap_cap_mb = min(1024, _round_128(total_ram_mib * 0.35))
        mem_high_mb = _round_128(total_ram_mib * 0.55)
        mem_max_mb = _round_128(total_ram_mib * 0.72)
        swap_target_gb = 4 if disk_total_gib >= 20 else 2
        warn_ram_pct = 75.0
        danger_ram_pct = 86.0
        formula_heap = f"min(1024, 35% of {total_ram_mib} MiB rounded to 128 MiB) = {heap_cap_mb} MiB"
        formula_high = f"55% of {total_ram_mib} MiB rounded to 128 MiB = {mem_high_mb} MiB"
        formula_max = f"72% of {total_ram_mib} MiB rounded to 128 MiB = {mem_max_mb} MiB"
        notes = [
            "Constrained memory tier: keep the headless daemon free of local stdio MCP servers.",
            f"Recommended limits: {heap_cap_mb} MiB V8 heap cap, {mem_high_mb} MiB soft / {mem_max_mb} MiB hard cgroup ceiling.",
            "Keep root disk usage below 85% by periodically clearing npm, npx, and pip caches.",
        ]
    elif total_ram_gib <= 6.5:
        tier = "compact"
        tier_label = "Compact VM (4–6.5 GiB RAM)"
        heap_cap_mb = min(2048, _round_128(total_ram_mib * 0.36))
        mem_high_mb = _round_128(total_ram_mib * 0.52)
        mem_max_mb = _round_128(total_ram_mib * 0.70)
        swap_target_gb = 8 if disk_total_gib >= 24 else 4
        warn_ram_pct = 78.0
        danger_ram_pct = 88.0
        formula_heap = f"min(2048, 36% of {total_ram_mib} MiB rounded to 128 MiB) = {heap_cap_mb} MiB"
        formula_high = f"52% of {total_ram_mib} MiB rounded to 128 MiB = {mem_high_mb} MiB"
        formula_max = f"70% of {total_ram_mib} MiB rounded to 128 MiB = {mem_max_mb} MiB"
        notes = [
            f"Compact memory tier: {heap_cap_mb} MiB V8 heap cap with {mem_high_mb} MiB soft / {mem_max_mb} MiB hard cgroup ceiling.",
        ]
    elif total_ram_gib <= 12.5:
        tier = "standard"
        tier_label = "Standard VM (7–12.5 GiB RAM)"
        heap_cap_mb = 3072
        mem_high_mb = 4096
        mem_max_mb = 5500
        swap_target_gb = 12 if disk_total_gib >= 30 else 6
        warn_ram_pct = 80.0
        danger_ram_pct = 90.0
        formula_heap = "Standard tier baseline = 3072 MiB"
        formula_high = "Standard tier baseline = 4096 MiB (4.0 GiB)"
        formula_max = "Standard tier baseline = 5500 MiB (5.37 GiB)"
        notes = [
            "Standard memory tier: 3072 MiB V8 heap cap with 4096 MiB soft / 5500 MiB hard cgroup ceiling.",
            "At least 8 GiB of swap is recommended to absorb transient Node/MCP allocations.",
        ]
    else:
        tier = "generous"
        tier_label = "Workstation (16+ GiB RAM)"
        heap_cap_mb = 4096
        mem_high_mb = _round_128(min(10240, total_ram_mib * 0.45))
        mem_max_mb = _round_128(min(14336, total_ram_mib * 0.62))
        swap_target_gb = 8
        warn_ram_pct = 82.0
        danger_ram_pct = 92.0
        formula_heap = "Workstation tier baseline = 4096 MiB"
        formula_high = f"min(10240, 45% of {total_ram_mib} MiB rounded to 128 MiB) = {mem_high_mb} MiB"
        formula_max = f"min(14336, 62% of {total_ram_mib} MiB rounded to 128 MiB) = {mem_max_mb} MiB"
        notes = [
            f"Workstation memory tier: {heap_cap_mb} MiB V8 heap cap with {mem_high_mb} MiB soft / {mem_max_mb} MiB hard cgroup ceiling.",
        ]

    warn_disk_pct = 85.0 if disk_total_gib < 25 else 88.0
    danger_disk_pct = 92.0 if disk_total_gib < 25 else 95.0

    # Safe upper bounds if the user chooses to raise headroom manually:
    # keep at least 384 MiB (or 12% of RAM, whichever is larger) for kernel + OS + interactive shells.
    min_os_reserve_mb = max(384, int(total_ram_mib * 0.12))
    max_safe_ceiling_mb = max(mem_max_mb, _round_128(max(512, total_ram_mib - min_os_reserve_mb)))
    max_safe_heap_mb = max(heap_cap_mb, min(8192, _round_128(total_ram_mib * 0.70)))
    os_reserve_mb = max(0, total_ram_mib - mem_max_mb)

    return {
        "tier": tier,
        "tier_label": tier_label,
        "heap_cap_mb": int(heap_cap_mb),
        "memory_high_mb": int(mem_high_mb),
        "memory_max_mb": int(mem_max_mb),
        "swap_target_gb": int(swap_target_gb),
        "warn_ram_pct": warn_ram_pct,
        "danger_ram_pct": danger_ram_pct,
        "warn_disk_pct": warn_disk_pct,
        "danger_disk_pct": danger_disk_pct,
        "notes": notes,
        "swap_low_gib": 1.5 if total_ram_gib <= 3.5 else 4.0,
        "swap_present_gib": round(swap_total_mib / 1024.0, 2),
        "rationale": {
            "formula_heap": formula_heap,
            "formula_high": formula_high,
            "formula_max": formula_max,
            "os_reserve_mb": int(os_reserve_mb),
            "min_os_reserve_mb": int(min_os_reserve_mb),
            "max_safe_ceiling_mb": int(max_safe_ceiling_mb),
            "max_safe_heap_mb": int(max_safe_heap_mb),
            "can_raise_ceiling": int(max_safe_ceiling_mb) > int(mem_max_mb),
            "can_raise_heap": int(max_safe_heap_mb) > int(heap_cap_mb),
        },
    }


def load_headroom_overrides(state_dir: Path | None) -> Dict[str, int] | None:
    if state_dir is None:
        return None
    override_path = state_dir / "headroom_overrides.json"
    if not override_path.is_file():
        return None
    try:
        data = json.loads(override_path.read_text(encoding="utf-8"))
        if (
            isinstance(data, dict)
            and isinstance(data.get("heap_cap_mb"), int)
            and isinstance(data.get("memory_high_mb"), int)
            and isinstance(data.get("memory_max_mb"), int)
        ):
            return {
                "heap_cap_mb": data["heap_cap_mb"],
                "memory_high_mb": data["memory_high_mb"],
                "memory_max_mb": data["memory_max_mb"],
            }
    except Exception:
        pass
    return None


def validate_headroom_overrides(
    profile: Dict[str, Any],
    heap_cap_mb: int,
    memory_high_mb: int,
    memory_max_mb: int,
) -> Tuple[bool, str]:
    rat = profile["recommended"]["rationale"]
    max_ceiling = int(rat["max_safe_ceiling_mb"])
    max_heap = int(rat["max_safe_heap_mb"])
    if heap_cap_mb < 256 or heap_cap_mb > max_heap:
        return False, f"V8 heap cap must be between 256 and {max_heap} MiB on this VM."
    if memory_high_mb < 256 or memory_high_mb >= memory_max_mb:
        return False, "MemoryHigh must be at least 256 MiB and strictly less than MemoryMax."
    if memory_max_mb > max_ceiling:
        return (
            False,
            f"MemoryMax cannot exceed {max_ceiling} MiB (at least {rat['min_os_reserve_mb']} MiB must remain reserved for the kernel and OS).",
        )
    return True, "ok"


def probe_system(state_dir: Path | None = None) -> Dict[str, Any]:
    """Probe hardware and persist first-launch profile if not yet saved."""
    mem = read_meminfo()
    total_ram_mib = max(256, mem.get("MemTotal", 262144) // 1024)
    swap_total_mib = mem.get("SwapTotal", 0) // 1024
    disk = collect_disk_usage("/")
    cpu_count = os.cpu_count() or 1
    cgroup_version = detect_cgroup_version()
    recs = compute_recommendations(total_ram_mib, swap_total_mib, disk["total_gib"])

    overrides = load_headroom_overrides(state_dir)
    effective = {
        "heap_cap_mb": overrides["heap_cap_mb"] if overrides else recs["heap_cap_mb"],
        "memory_high_mb": overrides["memory_high_mb"] if overrides else recs["memory_high_mb"],
        "memory_max_mb": overrides["memory_max_mb"] if overrides else recs["memory_max_mb"],
        "mode": "custom" if overrides else "auto",
    }

    profile: Dict[str, Any] = {
        "hostname": socket.gethostname(),
        "probed_at": now_iso(),
        "cpu_count": cpu_count,
        "cgroup_version": cgroup_version,
        "ram_total_mib": total_ram_mib,
        "ram_total_gib": round(total_ram_mib / 1024.0, 2),
        "swap_total_mib": swap_total_mib,
        "swap_total_gib": round(swap_total_mib / 1024.0, 2),
        "disk_total_gib": disk["total_gib"],
        "recommended": recs,
        "effective": effective,
        "first_launch": True,
    }

    if state_dir is not None:
        profile_path = state_dir / "system_profile.json"
        if profile_path.is_file():
            try:
                existing = json.loads(profile_path.read_text(encoding="utf-8"))
                if isinstance(existing, dict) and existing.get("probed_at"):
                    profile["first_probed_at"] = existing.get("first_probed_at", existing["probed_at"])
                    profile["applied_at"] = existing.get("applied_at")
                    profile["first_launch"] = False
            except Exception:
                pass
        else:
            profile["first_probed_at"] = profile["probed_at"]
            profile["applied_at"] = None

        try:
            state_dir.mkdir(parents=True, exist_ok=True)
            tmp = profile_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(profile, indent=2), encoding="utf-8")
            os.replace(tmp, profile_path)
        except OSError:
            pass

    return profile


def install_agy_wall_hook(real_home: Path, repo_dir: Path) -> Tuple[bool, str]:
    """Merge agy-vm-control PreInvocation & SessionStart wall hook into ~/.gemini/config/hooks.json."""
    hooks_dir = real_home / ".gemini/config"
    hooks_path = hooks_dir / "hooks.json"
    hook_cmd = f"/usr/bin/python3 {repo_dir}/scripts/agy-wall-hook.py"

    hooks_dir.mkdir(parents=True, exist_ok=True)
    data: Dict[str, Any] = {}
    if hooks_path.is_file():
        try:
            loaded = json.loads(hooks_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except Exception:
            data = {}

    data["agy-vm-control-wall"] = {
        "enabled": True,
        "SessionStart": [
            {
                "type": "command",
                "command": hook_cmd,
                "timeout": 5,
            }
        ],
        "PreInvocation": [
            {
                "type": "command",
                "command": hook_cmd,
                "timeout": 5,
            }
        ],
    }

    tmp = hooks_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, hooks_path)
    return True, f"Installed AGY wall hook in {hooks_path}"


def apply_recommended_guardrails(
    real_home: Path,
    repo_dir: Path,
    state_dir: Path,
    daemon_unit: str = "antigravity-cli-daemon.service",
    restart_daemon: bool = True,
    overrides: Dict[str, int] | None = None,
    reset_overrides: bool = False,
) -> Dict[str, Any]:
    """Apply recommended or custom-validated heap cap, systemd cgroup drop-in, CLI shims, and AGY wall hook."""
    override_path = state_dir / "headroom_overrides.json"
    if reset_overrides and override_path.is_file():
        try:
            override_path.unlink()
        except OSError:
            pass

    profile = probe_system(state_dir)
    rec = profile["recommended"]

    if overrides is not None:
        h_mb = int(overrides["heap_cap_mb"])
        hi_mb = int(overrides["memory_high_mb"])
        mx_mb = int(overrides["memory_max_mb"])
        valid, err_msg = validate_headroom_overrides(profile, h_mb, hi_mb, mx_mb)
        if not valid:
            return {"ok": False, "error": err_msg, "output": f"Validation error: {err_msg}"}
        state_dir.mkdir(parents=True, exist_ok=True)
        tmp = override_path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "heap_cap_mb": h_mb,
                    "memory_high_mb": hi_mb,
                    "memory_max_mb": mx_mb,
                    "updated_at": now_iso(),
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        os.replace(tmp, override_path)
        profile = probe_system(state_dir)

    eff = profile["effective"]
    heap_mb = eff["heap_cap_mb"]
    mem_high = f"{eff['memory_high_mb']}M"
    mem_max = f"{eff['memory_max_mb']}M"
    mode_label = "Custom Override" if eff["mode"] == "custom" else "Auto-Recommended"
    lines = [
        f"System Profile: {profile['hostname']} ({profile['ram_total_gib']} GiB RAM, "
        f"{profile['swap_total_gib']} GiB Swap, {profile['disk_total_gib']} GiB Disk, {profile['cpu_count']} vCPU)",
        f"Tier: {rec['tier_label']} ({mode_label})",
        f"Applying: NODE_OPTIONS=--max-old-space-size={heap_mb}, MemoryHigh={mem_high}, MemoryMax={mem_max}",
    ]

    local_bin = real_home / ".local/bin"
    local_bin.mkdir(parents=True, exist_ok=True)

    # Ensure CLI shims exist
    for src_rel, dst_name in (
        ("scripts/agy-control", "agy-control"),
        ("scripts/agy-headless", "agy-headless"),
        ("scripts/agy-vm-clean", "agy-vm-clean"),
    ):
        src = repo_dir / src_rel
        dst = local_bin / dst_name
        if src.is_file():
            os.chmod(src, 0o755)
            if dst.is_symlink() or dst.exists():
                dst.unlink()
            dst.symlink_to(src)
    lines.append(f"Linked CLI tools in {local_bin} (agy-control, agy-headless, agy-vm-clean)")

    # Write systemd drop-in for headless daemon
    dropin_dir = real_home / f".config/systemd/user/{daemon_unit}.d"
    dropin_dir.mkdir(parents=True, exist_ok=True)
    dropin_path = dropin_dir / "10-agy-memory-safe.conf"
    dropin_content = (
        "[Service]\n"
        f'Environment="AGY_HEAP_CAP_MB={heap_mb}"\n'
        f'Environment="NODE_OPTIONS=--max-old-space-size={heap_mb}"\n'
        "ExecStart=\n"
        f"ExecStart={local_bin}/agy-headless remote-control serve\n"
        f"MemoryHigh={mem_high}\n"
        f"MemoryMax={mem_max}\n"
        "OOMPolicy=kill\n"
        "KillMode=control-group\n"
    )
    dropin_path.write_text(dropin_content, encoding="utf-8")
    lines.append(f"Wrote cgroup drop-in: {dropin_path}")

    # Update ~/.bash_aliases managed block
    aliases_path = real_home / ".bash_aliases"
    existing_aliases = read_text(aliases_path)
    out_lines = []
    skipping = False
    for ln in existing_aliases.splitlines():
        if ln.strip() == "# >>> agy-vm-control >>>":
            skipping = True
            continue
        if ln.strip() == "# <<< agy-vm-control <<<":
            skipping = False
            continue
        if not skipping:
            out_lines.append(ln)
    block = [
        "# >>> agy-vm-control >>>",
        f"export AGY_HEAP_CAP_MB={heap_mb}",
        f'export NODE_OPTIONS="--max-old-space-size={heap_mb}"',
        f"alias agy-lean='NODE_OPTIONS=\"--max-old-space-size={heap_mb}\" agy'",
        "alias agy-mem='agy-vm-clean status'",
        "alias agy-reap='agy-vm-clean reap'",
        f"alias agy-ui='{local_bin}/agy-control'",
        "# <<< agy-vm-control <<<",
    ]
    new_aliases = ("\n".join(out_lines).rstrip() + "\n\n" + "\n".join(block) + "\n").lstrip("\n")
    aliases_path.write_text(new_aliases, encoding="utf-8")
    lines.append(f"Updated shell heap cap & aliases in {aliases_path}")

    # Install AGY wall-notification hook
    _, hook_msg = install_agy_wall_hook(real_home, repo_dir)
    lines.append(hook_msg)

    # Update dashboard service env if installed
    dash_unit = real_home / ".config/systemd/user/agy-vm-dashboard.service"
    if dash_unit.is_file():
        txt = read_text(dash_unit)
        updated = []
        replaced_heap = False
        for ln in txt.splitlines():
            if ln.startswith('Environment="AGY_HEAP_CAP_MB='):
                updated.append(f'Environment="AGY_HEAP_CAP_MB={heap_mb}"')
                replaced_heap = True
            else:
                updated.append(ln)
        if replaced_heap:
            dash_unit.write_text("\n".join(updated) + "\n", encoding="utf-8")

    # Reload systemd --user & restart daemon if active/installed
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, text=True, timeout=10, check=False)
        if restart_daemon:
            chk = subprocess.run(
                ["systemctl", "--user", "list-unit-files", daemon_unit],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if daemon_unit in (chk.stdout or ""):
                res = subprocess.run(
                    ["systemctl", "--user", "restart", daemon_unit],
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                )
                if res.returncode == 0:
                    lines.append(f"Restarted {daemon_unit} with new cgroup limits ({mem_high}/{mem_max}).")
                else:
                    lines.append(f"Warning: could not restart {daemon_unit}: {res.stderr.strip()}")

    # Record applied_at timestamp
    profile["applied_at"] = now_iso()
    profile["first_launch"] = False
    try:
        profile_path = state_dir / "system_profile.json"
        profile_path.write_text(json.dumps(profile, indent=2), encoding="utf-8")
    except OSError:
        pass

    return {"ok": True, "profile": profile, "output": "\n".join(lines)}


if __name__ == "__main__":
    import argparse
    import sys

    real_home = Path(os.environ.get("AGY_CONTROL_USER_HOME") or Path.home())
    repo_dir = Path(__file__).resolve().parent.parent
    xdg_state = Path(os.environ.get("XDG_STATE_HOME") or (real_home / ".local/state")) / "agy-vm-control"
    state_dir = Path(os.environ.get("AGY_CONTROL_STATE_DIR") or xdg_state)

    parser = argparse.ArgumentParser(description="AGY & VM hardware probe and headroom manager")
    parser.add_argument("--apply", action="store_true", help="Apply effective guardrails and wall hook")
    parser.add_argument("--no-restart", action="store_true", help="Skip restarting the headless daemon")
    parser.add_argument("--env", action="store_true", help="Print shell KEY=VALUE exports for effective limits")
    parser.add_argument("--set-headroom", action="store_true", help="Validate and apply custom memory headroom limits")
    parser.add_argument("--reset-headroom", action="store_true", help="Reset custom headroom overrides to auto-recommended")
    parser.add_argument("--heap", type=int, default=None, help="Custom Node V8 heap cap in MiB")
    parser.add_argument("--high", type=int, default=None, help="Custom cgroup MemoryHigh in MiB")
    parser.add_argument("--max", dest="max_mb", type=int, default=None, help="Custom cgroup MemoryMax in MiB")
    args = parser.parse_args()

    if args.reset_headroom:
        res = apply_recommended_guardrails(
            real_home, repo_dir, state_dir, restart_daemon=(not args.no_restart), reset_overrides=True
        )
        print(res["output"])
        sys.exit(0 if res.get("ok") else 1)
    elif args.set_headroom:
        p = probe_system(state_dir)
        eff = p["effective"]
        overrides = {
            "heap_cap_mb": args.heap if args.heap is not None else eff["heap_cap_mb"],
            "memory_high_mb": args.high if args.high is not None else eff["memory_high_mb"],
            "memory_max_mb": args.max_mb if args.max_mb is not None else eff["memory_max_mb"],
        }
        res = apply_recommended_guardrails(
            real_home, repo_dir, state_dir, restart_daemon=(not args.no_restart), overrides=overrides
        )
        print(res["output"])
        sys.exit(0 if res.get("ok") else 1)
    elif args.apply:
        res = apply_recommended_guardrails(real_home, repo_dir, state_dir, restart_daemon=(not args.no_restart))
        print(res["output"])
        sys.exit(0 if res.get("ok") else 1)
    elif args.env:
        p = probe_system(state_dir)
        e = p["effective"]
        print(f"AGY_HEAP_CAP_MB={e['heap_cap_mb']}")
        print(f"AGY_MEM_HIGH_MB={e['memory_high_mb']}")
        print(f"AGY_MEM_MAX_MB={e['memory_max_mb']}")
        print(f"AGY_TIER={p['recommended']['tier']}")
    else:
        print(json.dumps(probe_system(state_dir), indent=2))
