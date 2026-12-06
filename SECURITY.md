# Security Policy

## Security Model

`agy-vm-control` runs as a local, unprivileged user-space service inside a developer's Linux VM. Because it inspects process metadata and triggers local maintenance actions, it enforces defense-in-depth controls by default:

1. **Localhost-Only Binding (`127.0.0.1`):**
   - The HTTP server (`app/server.py`) binds exclusively to `127.0.0.1` (default port `8765`). It is never exposed to LAN or public network interfaces unless explicitly overridden via `AGY_CONTROL_HOST`, which is strongly discouraged.
2. **Host-Header DNS-Rebinding Protection:**
   - Every incoming HTTP request is checked against an allowlist of local `Host` header values (`127.0.0.1`, `localhost`, and their `:port` forms). Requests carrying external or mismatched `Host` headers are rejected with `403 Forbidden` to prevent browser-based DNS-rebinding attacks.
3. **Per-Boot CSRF Token (`X-AGY-Token`):**
   - On startup, the server generates a fresh 192-bit cryptographic random token (`secrets.token_hex(24)`) in memory and injects it into the rendered dashboard page.
   - All state-changing `POST` endpoints (`/api/action`, `/api/issues/dismiss`, `/api/headroom`) require a matching `X-AGY-Token` request header validated with constant-time comparison (`hmac.compare_digest`), blocking cross-site request forgery from other browser tabs.
4. **Strict Command Allowlist:**
   - `/api/action` accepts only predefined symbolic action keys mapped to fixed argument arrays (e.g., `reap`, `reap-sidecars`, `clean-disk`, `deep-clean`, `apply-recommended`, `restart-rc`, `audit`, `wall-test`).
   - No user-supplied strings are passed to a shell or interpolated into command invocations.
5. **Process Token & Secret Redaction:**
   - When inspecting `/proc/<pid>/cmdline` or environment metadata for CLI sessions, language servers, and GUI/IDE sidecars, sensitive flags and credential-like values (such as bearer tokens, API keys, and auth tokens) are redacted before being serialized to JSON or displayed in the UI.
6. **Hardware-Safe Headroom Bounds:**
   - `/api/headroom` validates all user-supplied V8 heap and cgroup limits server-side against hardware-derived ceilings, ensuring a minimum kernel/OS memory reserve (`>= 384 MiB` or `12%` of total RAM) is always preserved.
7. **Unprivileged User-Space Execution:**
   - All services (`agy-vm-dashboard.service`) and scripts operate strictly within the user's own session (`systemd --user`, `~/.local/bin`, `~/.local/state/agy-vm-control`). No root daemon is installed or required.

---

## Supported Versions

Security fixes are applied to the latest commit on the `main` branch.

| Version | Supported |
| :--- | :--- |
| `main` (latest) | Yes |
| Older commits / forks | No |

---

## Reporting a Vulnerability

If you discover a security vulnerability in `agy-vm-control` — such as a CSRF bypass, DNS-rebinding bypass, command injection vector, privilege escalation, or unredacted credential leak — please report it responsibly:

1. **Preferred:** Open a private security advisory via GitHub Security Advisories on the repository (`Security → Advisories → Report a vulnerability`).
2. **Do not** open a public GitHub issue with exploit details before a fix is available.
3. Include in your report:
   - Affected file(s) and endpoint or script name.
   - Clear reproduction steps or a minimal proof of concept.
   - Potential impact and any suggested remediation.

We aim to acknowledge reports within 72 hours and coordinate a fix and disclosure timeline promptly.

<!-- Provenance: Authored with Google Antigravity Assistant • Origin host: jlc-googlebook • Timestamp: 2026-12-06T06:05:00Z • Conversation ID: 8e542eca-25e2-4fe4-90ca-84ae01523612 -->
