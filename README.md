# k1c-web-suite

A **KIAUH-style installer** and helper suite that puts a web UI, file uploads,
and a webcam in front of a rooted **Creality K1C (2025)** — host-side only, with
the stock `nexusp` backend left completely untouched.

- **OrcaSlicer "Send Print"** and **Cyberduck SFTP** through a bridging
  container (upload → SFTP → printer, Moonraker-shaped REST in between)
- **Mainsail** with a working websocket and webcam, backed by a thin shim that
  answers the API gaps `nexusp` leaves open
- Everything runs as Docker containers on a home server (tested on CasaOS)
  with `--restart unless-stopped`
- One menu: install each module on its own, or pick **install all**, then run
  the self-test

```text
================================================================
 k1c-web-suite installer — Creality K1C 2025
================================================================
 printer [printer ip address]    : root-ssh [ok]  sftp:2222 [ok]  nexusp [ok]
 host    [host ip address]       : bridge [ok]  mainsail [ok]  shim [ok]
----------------------------------------------------------------
 1) [Install] Printer access  (root SSH + SFTP :2222 + boot persistence)
 2) [Install] SFTP bridge     (OrcaSlicer / Cyberduck uploads -> host:7199)
 3) [Install] Web UI          (Mainsail + K1C shim -> host:8086)
 4) [Install] All modules (1 -> 2 -> 3)
 5) [Self-test] End-to-end verification
 r) Refresh status
 q) Quit
================================================================
```

## Warnings — read first

- ⚠ **The K1C has no firmware recovery.** Rooting and boot-script changes
  carry brick risk. This suite only writes what each module prints (a boot
  script under `/usr/apps/etc/init.d/`, containers on your host), but nothing
  here is risk-free — read the modules before running them.
- This project **complements**, it does not replace, community tooling. If you
  want to retire `nexusp` entirely in favour of real Moonraker, use
  Helper-Script-2025's *"Retire Nexusp Backend"* option. k1c-web-suite keeps
  stock `nexusp` on purpose: zero printer-backend changes, everything else
  happens on your Docker host (the only printer-side piece is an optional
  second dropbear for SFTP).
- First-time rooting is **not** implemented here — module 1 drives the
  upstream exploit from
  [Creality-K1C-Tools](https://github.com/C0DEbrained/Creality-K1C-Tools)
  (which welcomes tool PRs). Download `k1c-2025-exploit.py` into this
  directory when you need it; it is not vendored.

## Requirements

- A rooted K1C on the same LAN (module 1 can perform the rooting via the
  upstream exploit)
- A Docker host on that LAN (tested: CasaOS, Docker 27.x, Debian-ish userland)
- Python 3.8+ with `paramiko` on the machine running the installer
  (Windows / macOS / Linux)

## Quick start

```bash
git clone https://github.com/<FatLizardman>/k1c-web-suite.git
cd k1c-web-suite
pip install -r requirements.txt
cp config.env.example config.env      # edit IPs + credentials
python install.py                     # the menu
```

Every module can also be driven non-interactively:

```bash
python install.py --printer-ip [printer ip address] --host-ip [docker host ip address] \
                  --host-user [username] --all --yes        # everything, unattended
python install.py --only bridge                        # one module
python install.py --test                               # self-test only
python install.py --status                             # one-line status
```

`--force` redoes a module that is already installed; without it, installed
modules are detected and skipped (the menu asks before redoing one).

## Modules

| # | Module | What it does | Touches |
|---|--------|--------------|---------|
| 1 | **Printer access** | Ensures a root keypair (generated if missing), runs the upstream exploit for first-time rooting, installs `S51dropbear2` (second dropbear on `:2222` with a genuine ECDSA host key), verifies SFTP | printer: `/usr/apps/etc/init.d/S51dropbear2` (persistent volume, runs at every boot) |
| 2 | **SFTP bridge** | Builds and runs `k1c-bridge` on the host: Moonraker-shaped REST (`/server/files/...`) relays to `nexusp :7125`, uploads go over SFTP to the printer | host: container `k1c-bridge`, port `7199` |
| 3 | **Web UI** | Builds and runs Mainsail (nginx) + the K1C shim (websocket relay, `server.database.list` stub, Frigate-backed webcam); IPs in `nginx.conf`/`shim.py` are templated to your LAN at install time | host: containers `k1c-mainsail` (`8086`) + `k1c-shim` (`8087`) |
| 4 | **All** | Runs 1 → 2 → 3 in order, then offers the self-test | as above |
| 5 | **Self-test** | 12 end-to-end checks: banners, nexusp, SFTP listdir, key auth, bridge health + relay, Mainsail, shim, MJPEG, websocket round-trip, container states | read-only |

Re-running any module is safe: each probes its own state first and skips when
healthy (unless `--force`).

## After install — the clients

| Client | Address | Notes |
|--------|---------|-------|
| **OrcaSlicer** (Physical printer → *Send Print*) | `HOST_IP:7199` | bridge speaks Moonraker REST on that port |
| **Cyberduck** (SFTP) | `PRINTER_IP:2222` | user `root`, key = `PRINTER_KEY` from `config.env` |
| **Browser** (Mainsail) | `http://HOST_IP:8086` | websocket + webcam proxied through the shim |

## How it fits together

```text
OrcaSlicer ──REST upload──► k1c-bridge :7199 ──SFTP :2222──► printer /usr/data
      │                          └──────REST WS relay──────► nexusp :7125
Cyberduck ──────────SFTP───────────────────────────────────► dropbear :2222

Browser ──► k1c-mainsail :8086 ──/websocket,/stream──► k1c-shim :8087 ──► nexusp :7125
                                      └──────────────► Frigate :5400 (webcam)
         ──/frigate/──────────────────────────────────► Frigate :5400
```

## Troubleshooting

| Symptom | Cause | Fix |
|---------|-------|-----|
| `Connection reset by ... port 2222` right after a **host** reboot | Stale half-open TCP sessions from before the reboot pin dropbear's client slots; new connections get RST at key exchange | Wait 10–45 min for TCP timeout to reap them, or as printer root kill the stuck dropbear children. Self-test detects this case and prints the hint. Hardening: `transport.set_keepalive(30)` in `bridge.py` |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` on every `ssh` | Printer host keys live in RAM and regenerate on each boot (expected on the stock rootfs) | Use a separate `known_hosts` per alias, or ignore the warning — paramiko-based parts (installer, bridge) auto-accept and never show it |
| Frigate slow / CPU pegged after a reboot | Frigate's model warm-up takes a few minutes | Normal; wait for it to report healthy |
| `REST 403` / `404` noise in logs | nexusp's REST API doesn't implement every Moonraker route; the bridge relays what exists | Harmless. Methods nexusp leaves unimplemented (`server.database.list`) are answered by the shim |
| Webcam card empty | No Frigate (or its snapshot route) reachable from the host | Frigate is optional; install/configure it separately, ports come from `FRIGATE_PORT` |
| Websocket drops during long prints | Proxies default to short idle timeouts | Already handled: nginx `proxy_read_timeout 3600s` + shim ping-safe pumps |
| `k1c-2025-exploit.py: No module named ...` | The exploit has its own dependencies | Install them (`pip install ...`) or run the exploit once manually to see what it wants |

## Repo layout

```text
install.py            the KIAUH-style menu + all module logic
config.env.example    settings template (copy to config.env, gitignored)
requirements.txt      installer dependencies (paramiko)
bridge/               SFTP bridge container (bridge.py + Dockerfile)
mainsail/             Mainsail nginx container + shim (shim.py, nginx.conf, Dockerfiles)
printer/S51dropbear2  second-dropbear boot script for the printer
```

## Credits

- Rooting: [C0DEbrained/Creality-K1C-Tools](https://github.com/C0DEbrained/Creality-K1C-Tools)
- Mainsail: [mainsail-crew/mainsail](https://github.com/mainsail-crew/mainsail)
- Menu layout inspired by [KIAUH](https://github.com/dw-0/kiauh)

## License

MIT — see [LICENSE](LICENSE).
