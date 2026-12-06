# Contributing to AGY & VM Memory Control

Thank you for contributing to `agy-vm-control`. This project is designed to stay ultra-lightweight, portable across Linux VMs (Android 16 AVF, ChromeOS Crostini, WSL2, and cloud devboxes), and completely free of third-party runtime dependencies.

---

## Local Development Workflow

1. Fork and clone the repository:

```bash
git clone https://github.com/jwlehane/agy-vm-control.git
cd agy-vm-control
```

2. Run the dashboard server directly from your working tree on a non-default port with an isolated temporary state directory so you do not disturb your live service:

```bash
AGY_CONTROL_PORT=8766 AGY_CONTROL_STATE_DIR=/tmp/agy-vm-control-dev python3 app/server.py
```

3. Open `http://127.0.0.1:8766` in your host browser to test UI and API changes.

---

## Running the Test Suite

All tests use Python's built-in `unittest` framework with zero external dependencies:

```bash
python3 -m unittest discover -s tests -v
```

Syntax-check shell scripts before submitting changes:

```bash
bash -n install.sh uninstall.sh scripts/agy-control scripts/agy-headless scripts/agy-vm-clean scripts/agy-vm-optimizer.sh
```

---

## Code Hygiene & Design Rules

- **Python 3.10+ Stdlib Only:** Do not introduce external PyPI packages (`requests`, `psutil`, `flask`, etc.). Keep the resident server footprint within `~15–25 MB` RAM by reading `/proc`, `/sys/fs/cgroup`, and stdlib modules directly.
- **Strict Bash Safety:** Every shell script must start with `#!/usr/bin/env bash` and `set -euo pipefail`, quote all path expansions, and avoid destructive defaults.
- **Modern, Dependency-Free Frontend:** Keep `app/index.html` self-contained with semantic HTML, modern CSS custom properties / container-friendly responsive layout, and vanilla ES modules/JS without build pipelines or CDN dependencies.
- **No Personal or Host-Specific Leakage:** Never hardcode personal usernames, private hostnames, local IP addresses, API keys, or machine-specific paths in code, tests, or documentation. Always resolve paths dynamically via `HOME`, `XDG_STATE_HOME`, or environment overrides.
- **Security Boundaries:** Never weaken localhost-only binding, `Host` header validation, per-boot CSRF token enforcement (`X-AGY-Token`), command allowlisting, or process token redaction. See [SECURITY.md](SECURITY.md) for details.
- **Fail-Open Hooks:** Any changes to `scripts/agy-wall-hook.py` must execute in `<15ms` and exit cleanly on error so active `agy` sessions are never blocked.

---

## Pull Request Checklist

- [ ] `python3 -m unittest discover -s tests -v` passes with zero errors.
- [ ] All modified shell scripts pass `bash -n`.
- [ ] New behaviors (probe tiers, sidecar detectors, API endpoints, CLI subcommands) include unit tests under `tests/`.
- [ ] Zero third-party Python or frontend dependencies were introduced.
- [ ] Diff has been audited for accidental secrets, tokens, or personal host references.
- [ ] Documentation (`README.md`, `SECURITY.md`, inline comments) is updated to reflect user-visible changes.

<!-- Provenance: Authored with Google Antigravity Assistant • Origin host: jlc-googlebook • Timestamp: 2026-12-06T06:05:00Z • Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612 -->
