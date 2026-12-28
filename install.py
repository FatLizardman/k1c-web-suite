#!/usr/bin/env python3
"""
k1c-web-suite installer — KIAUH-style menu for the Creality K1C 2025 web stack.

  1  [Install] Printer access   root SSH + dropbear SFTP :2222 + boot persistence
  2  [Install] SFTP bridge      OrcaSlicer / Cyberduck uploads -> host:7199
  3  [Install] Web UI           Mainsail + K1C shim -> host:8086
  4  [Install] All modules      run 1 -> 2 -> 3, then self-test
  5  [Self-test]                end-to-end verification

Settings come from config.env (see config.env.example), command-line flags,
then interactive prompts — in that order of precedence.

Requires: python3.8+ and paramiko     (pip install -r requirements.txt)
First-time rooting additionally needs k1c-2025-exploit.py from
https://github.com/C0DEbrained/Creality-K1C-Tools placed in this directory.
"""

import argparse
import base64
import getpass
import io
import os
import re
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:
    import paramiko
except ImportError:  # pragma: no cover
    sys.exit("paramiko is required — run:  pip install -r requirements.txt")

# docker BuildKit output carries box-drawing chars the legacy console chokes on
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

BASE = os.path.dirname(os.path.abspath(__file__))
DEFAULTS = {
    "PRINTER_IP": "",
    "HOST_IP": "",
    "HOST_USER": "",
    "HOST_PASS": "",
    "HOST_KEY": "",                       # optional: key auth to the host instead of a password
    "PRINTER_USER": "root",
    "PRINTER_KEY": os.path.expanduser("~/.ssh/id_ecdsa_k1c"),
    "PRINTER_PORT": "22",
    "SFTP_PORT": "2222",
    "BRIDGE_PORT": "7199",
    "MAINSAIL_PORT": "8086",
    "SHIM_PORT": "8087",
    "FRIGATE_PORT": "5400",
}
MODULE_IDS = ["printer", "bridge", "webui"]
MODULE_TITLES = {
    "printer": "Printer access  (root SSH + SFTP :2222 + boot persistence)",
    "bridge": "SFTP bridge     (OrcaSlicer / Cyberduck uploads -> host:7199)",
    "webui": "Web UI          (Mainsail + K1C shim -> host:8086)",
}


# --------------------------------------------------------------------------- #
# configuration
# --------------------------------------------------------------------------- #

def load_config_file(path):
    vals = {}
    if not os.path.isfile(path):
        return vals
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, val = line.partition("=")
            vals[key.strip()] = val.strip().strip('"').strip("'")
    return vals


def ask(prompt, default=""):
    """input() that behaves sanely when stdin is not a terminal."""
    if not sys.stdin.isatty():
        sys.exit("input needed but stdin is not a terminal: %s" % prompt)
    suffix = " [%s]" % default if default else ""
    try:
        answer = input("%s%s: " % (prompt, suffix)).strip()
    except (EOFError, KeyboardInterrupt):
        print()
        sys.exit(130)
    return answer or default


def confirm(prompt, yes=False, default_no=True):
    if yes:
        return True
    if not sys.stdin.isatty():
        return False
    tag = "[y/N]" if default_no else "[Y/n]"
    try:
        answer = input("%s %s: " % (prompt, tag)).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return answer == "y" if default_no else answer != "n"


def build_config(args):
    cfg = dict(DEFAULTS)
    cfg.update(load_config_file(args.config))
    for arg_name, key in (("printer_ip", "PRINTER_IP"), ("host_ip", "HOST_IP"),
                          ("host_user", "HOST_USER"), ("host_pass", "HOST_PASS")):
        value = getattr(args, arg_name, None)
        if value:
            cfg[key] = value
    for key in ("PRINTER_KEY", "HOST_KEY"):
        if cfg.get(key):
            cfg[key] = os.path.expanduser(cfg[key])
    # IPs are needed for every mode — ask until we have them
    prompted = False
    for key, label in (("PRINTER_IP", "Printer IP"), ("HOST_IP", "Docker host IP")):
        while not cfg.get(key):
            if args.yes:
                sys.exit("%s is required — set it in config.env or pass --%s"
                         % (key, key.lower().replace("_", "-")))
            cfg[key] = ask(label)
            prompted = True
    if prompted and sys.stdin.isatty() and not args.yes:
        if confirm("Save these settings to %s?" % args.config, default_no=False):
            save_config(cfg, args.config)
    return cfg


def ensure_host_creds(cfg, yes=False):
    """User + password/key for the Docker host, prompted only when a module needs them."""
    if not cfg.get("HOST_USER"):
        if yes:
            sys.exit("HOST_USER is required for this module — set it in config.env")
        cfg["HOST_USER"] = ask("SSH user on the Docker host")
    if cfg.get("HOST_KEY") or cfg.get("HOST_PASS"):
        return
    if yes:
        sys.exit("HOST_PASS (or HOST_KEY) is required for this module — set it in config.env")
    if not sys.stdin.isatty():
        sys.exit("HOST_PASS is required but stdin is not a terminal")
    cfg["HOST_PASS"] = getpass.getpass("Password for %s@%s: " % (cfg["HOST_USER"], cfg["HOST_IP"]))


def save_config(cfg, path):
    keys = ["PRINTER_IP", "HOST_IP", "HOST_USER", "HOST_PASS", "HOST_KEY",
            "PRINTER_USER", "PRINTER_KEY", "PRINTER_PORT", "SFTP_PORT",
            "BRIDGE_PORT", "MAINSAIL_PORT", "SHIM_PORT", "FRIGATE_PORT"]
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("# k1c-web-suite configuration (gitignored — contains credentials)\n")
        for key in keys:
            fh.write("%s=%s\n" % (key, cfg.get(key, "")))
    print("saved -> %s" % path)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def load_pkey(path):
    for cls in (paramiko.ECDSAKey, paramiko.Ed25519Key, paramiko.RSAKey):
        try:
            return cls.from_private_key_file(path)
        except Exception:  # noqa: BLE001
            continue
    raise IOError("cannot load private key %s (ECDSA/Ed25519/RSA)" % path)


def generate_keypair(priv_path):
    directory = os.path.dirname(priv_path) or "."
    os.makedirs(directory, exist_ok=True)
    try:  # ssh-keygen gives the same ECDSA layout the stack was tested with
        rc = subprocess.call(["ssh-keygen", "-t", "ecdsa", "-b", "256", "-q",
                              "-N", "", "-f", priv_path])
        if rc == 0 and os.path.isfile(priv_path):
            print("generated keypair %s (.pub)" % priv_path)
            return
    except OSError:
        pass
    key = paramiko.RSAKey.generate(2048)
    key.write_private_key_file(priv_path)
    write_pubfile(key, priv_path + ".pub")
    print("generated keypair %s (.pub, RSA via paramiko)" % priv_path)


def write_pubfile(key, path):
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("%s %s k1c-web-suite\n" % (key.get_name(), key.get_base64()))


def ensure_pubkey(priv_path):
    pub_path = priv_path + ".pub"
    if not os.path.isfile(pub_path):
        write_pubfile(load_pkey(priv_path), pub_path)
    return pub_path


def banner(host, port, timeout=2.5):
    """Read the SSH banner line (or an error tag) — no authentication involved."""
    try:
        with socket.create_connection((host, int(port)), timeout=timeout) as sock:
            sock.settimeout(timeout)
            data = sock.recv(128)
        # dropbear appends its binary KEXINIT packet in the same read — keep line 1 only
        return data.split(b"\r\n")[0].split(b"\n")[0].decode(errors="replace").strip()
    except ConnectionResetError:
        return "!RESET"
    except Exception as exc:  # noqa: BLE001
        return "!%s" % type(exc).__name__


def http_get(url, timeout=4):
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return resp.status, resp.read(8192), resp.headers
    except urllib.error.HTTPError as exc:
        try:
            body = exc.read(8192)
        except Exception:  # noqa: BLE001
            body = b""
        return exc.code, body, exc.headers
    except Exception:  # noqa: BLE001
        return None, b"", None


def wait_http(url, want_status=200, contains=None, tries=15, delay=2):
    for _ in range(tries):
        status, body, _ = http_get(url)
        if status == want_status and (contains is None or contains in body):
            return True
        time.sleep(delay)
    return False


def template_ips(text, printer_ip, host_ip, frigate_port="5400"):
    """Replace this deployment's literal IPs/ports (digit-guarded) with the configured ones."""
    text = re.sub(r"10\.8\.3\.44(?!\d)", host_ip, text)
    text = re.sub(r"10\.8\.3\.7(?!\d)", printer_ip, text)
    text = re.sub(r":5400(?=/)", ":%s" % (frigate_port or "5400"), text)
    return text


def read_local(*parts):
    with open(os.path.join(BASE, *parts), encoding="utf-8") as fh:
        return fh.read()


def detect_operator_ip(printer_ip):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.connect((printer_ip, 7125))
        return sock.getsockname()[0]
    except Exception:  # noqa: BLE001
        return None
    finally:
        sock.close()


# --------------------------------------------------------------------------- #
# SSH wrappers
# --------------------------------------------------------------------------- #

class HostSSH:
    """paramiko session to the Docker host, with sudo-wrapped docker access."""

    def __init__(self, cfg):
        ensure_host_creds(cfg)
        self.cfg = cfg
        self.client = paramiko.SSHClient()
        self.client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs = dict(hostname=cfg["HOST_IP"], username=cfg["HOST_USER"], timeout=15,
                      allow_agent=False, look_for_keys=False)
        if cfg.get("HOST_KEY"):
            kwargs["key_filename"] = cfg["HOST_KEY"]
        else:
            kwargs["password"] = cfg["HOST_PASS"]
        self.client.connect(**kwargs)
        rc, out, _ = self.run("docker info >/dev/null 2>&1 && echo OK || echo NEED-SUDO")
        self.sudo = "OK" not in out
        if self.sudo:
            print("note: docker needs sudo on this host")

    def run(self, cmd, timeout=120):
        _, stdout, stderr = self.client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err

    def docker(self, cmd, timeout=120):
        """Run a docker command, prefixing sudo with the configured password when needed."""
        if self.sudo:
            password = self.cfg["HOST_PASS"].replace("'", "'\\''")
            cmd = "echo '%s' | sudo -S %s" % (password, cmd)
        return self.run(cmd, timeout=timeout)

    def put(self, local_path, remote_path):
        sftp = self.client.open_sftp()
        try:
            sftp.put(local_path, remote_path)
        finally:
            sftp.close()

    def put_text(self, text, remote_path):
        sftp = self.client.open_sftp()
        try:
            sftp.putfo(io.BytesIO(text.encode("utf-8")), remote_path)
        finally:
            sftp.close()

    def close(self):
        try:
            self.client.close()
        except Exception:  # noqa: BLE001
            pass


def printer_session(cfg, port=None):
    """Authenticated paramiko client to the printer (root + configured key)."""
    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    client.connect(cfg["PRINTER_IP"], port=int(port or cfg["PRINTER_PORT"]),
                   username=cfg["PRINTER_USER"], pkey=load_pkey(cfg["PRINTER_KEY"]),
                   timeout=10, allow_agent=False, look_for_keys=False)
    return client


def printer_exec(cfg, cmd, port=None, timeout=60):
    client = printer_session(cfg, port)
    try:
        _, stdout, stderr = client.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        rc = stdout.channel.recv_exit_status()
        return rc, out, err
    finally:
        client.close()


def sftp_count(cfg):
    """Entries in the printer's root dir over dropbear SFTP — proves key+port+sftp-server."""
    transport = paramiko.Transport((cfg["PRINTER_IP"], int(cfg["SFTP_PORT"])))
    try:
        transport.connect(username=cfg["PRINTER_USER"], pkey=load_pkey(cfg["PRINTER_KEY"]))
        sftp = paramiko.SFTPClient.from_transport(transport)
        try:
            return len(sftp.listdir("/"))
        finally:
            sftp.close()
    finally:
        transport.close()


def sftp_status(cfg):
    try:
        return True, "%d entries via :%s" % (sftp_count(cfg), cfg["SFTP_PORT"])
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:80]


def root_auth_status(cfg):
    try:
        rc, out, _ = printer_exec(cfg, "echo AUTH-OK")
        if rc == 0 and "AUTH-OK" in out:
            return True, "root key accepted on :%s" % cfg["PRINTER_PORT"]
        return False, "unexpected reply (rc=%s)" % rc
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)[:80]


# --------------------------------------------------------------------------- #
# status probing (menu)
# --------------------------------------------------------------------------- #

def probe_status(cfg):
    def probe(name):
        if name in ("ssh22", "sftp2222"):
            port = cfg["PRINTER_PORT"] if name == "ssh22" else cfg["SFTP_PORT"]
            return banner(cfg["PRINTER_IP"], port)   # banner text; bool derived below
        if name == "nexusp":
            status, _, _ = http_get("http://%s:7125/server/info" % cfg["PRINTER_IP"], timeout=3)
            return status == 200
        if name == "bridge":
            status, body, _ = http_get("http://%s:%s/bridge/health" % (cfg["HOST_IP"], cfg["BRIDGE_PORT"]))
            return status == 200 and b'"ok": true' in body
        if name == "mainsail":
            status, _, _ = http_get("http://%s:%s/" % (cfg["HOST_IP"], cfg["MAINSAIL_PORT"]))
            return status == 200
        if name == "shim":
            status, _, _ = http_get("http://%s:%s/health" % (cfg["HOST_IP"], cfg["SHIM_PORT"]))
            return status == 200
        raise KeyError(name)

    names = ["ssh22", "sftp2222", "nexusp", "bridge", "mainsail", "shim"]
    with ThreadPoolExecutor(max_workers=6) as pool:
        results = dict(zip(names, pool.map(probe, names)))
    sftp_banner = results["sftp2222"]
    results["ssh22"] = str(results["ssh22"]).startswith("SSH-")
    results["sftp2222"] = sftp_banner.startswith("SSH-")
    # RST on :2222 is a known transient (stale half-open sessions pin dropbear)
    results["sftp2222_reset"] = sftp_banner == "!RESET"
    results["m1"] = results["ssh22"] and results["sftp2222"]
    results["m2"] = results["bridge"]
    results["m3"] = results["mainsail"] and results["shim"]
    return results


def badge(ok):
    return "[ok]" if ok else "[--]"


def print_status(cfg, st):
    print(" printer %-14s : root-ssh %s  sftp:%s %s  nexusp %s"
          % (cfg["PRINTER_IP"], badge(st["ssh22"]), cfg["SFTP_PORT"],
             badge(st["sftp2222"]), badge(st["nexusp"])))
    print(" host    %-14s : bridge %s  mainsail %s  shim %s"
          % (cfg["HOST_IP"], badge(st["bridge"]), badge(st["mainsail"]), badge(st["shim"])))
    if st.get("sftp2222_reset"):
        print(" ! :%s answered with RST — stale half-open sessions are probably pinning"
              % cfg["SFTP_PORT"])
        print("   dropbear; wait for TCP timeout (10-45 min) or see README > troubleshooting")


# --------------------------------------------------------------------------- #
# module 1 — printer access
# --------------------------------------------------------------------------- #

def module_printer(cfg, force=False, yes=False):
    print("\n-- Module: %s" % MODULE_TITLES["printer"])
    key_path = cfg["PRINTER_KEY"]
    if not os.path.isfile(key_path):
        generate_keypair(key_path)
    pub_path = ensure_pubkey(key_path)

    sftp_ok, sftp_detail = sftp_status(cfg)
    auth_ok, auth_detail = root_auth_status(cfg)
    print("   sftp  : %s (%s)" % (badge(sftp_ok), sftp_detail))
    print("   root  : %s (%s)" % (badge(auth_ok), auth_detail))

    if sftp_ok and not force:
        print("   already installed — nothing to do (use --force to redo)")
        return True

    # fresh system: no root yet -> run the upstream exploit to install our pubkey
    if not auth_ok:
        exploit = os.path.join(BASE, "k1c-2025-exploit.py")
        if not os.path.isfile(exploit):
            print("   rooting is needed but k1c-2025-exploit.py is not in this directory.")
            print("   Download it from https://github.com/C0DEbrained/Creality-K1C-Tools")
            print("   and place it next to install.py, then re-run this module.")
            return False
        operator_ip = detect_operator_ip(cfg["PRINTER_IP"])
        if not operator_ip:
            operator_ip = ask("IP of this machine (hosts the exploit payloads)")
        cmd = [sys.executable, exploit,
               "--host-ip", operator_ip,
               "--printer-ip", cfg["PRINTER_IP"],
               "--public-key", pub_path,
               "--mode", "persistence"]
        print("\n   running the upstream exploit (follow its on-screen instructions):")
        print("   $ %s" % " ".join(cmd))
        rc = subprocess.call(cmd)   # inherits stdio: the exploit may prompt
        if rc != 0:
            print("   exploit exited with rc=%s" % rc)
            return False
        auth_ok, auth_detail = root_auth_status(cfg)
        print("   root  : %s (%s)" % (badge(auth_ok), auth_detail))
        if not auth_ok:
            print("   exploit finished but root key auth still fails — see its output above")
            return False

    # install the second-dropbear boot script (persistent /usr/apps volume)
    script = read_local("printer", "S51dropbear2")
    remote_script = "/usr/apps/etc/init.d/S51dropbear2"
    client = printer_session(cfg)
    try:
        sftp = client.open_sftp()
        try:
            sftp.putfo(io.BytesIO(script.encode("utf-8")), remote_script)
        finally:
            sftp.close()
    finally:
        client.close()

    rc, out, err = printer_exec(cfg, "chmod 755 %s && %s" % (remote_script, remote_script))
    if rc != 0:
        print("   S51dropbear2 failed to run: %s%s" % (out, err))
        return False

    for _ in range(6):
        if banner(cfg["PRINTER_IP"], cfg["SFTP_PORT"]).startswith("SSH-"):
            break
        time.sleep(1)
    sftp_ok, sftp_detail = sftp_status(cfg)
    print("   sftp  : %s (%s)" % (badge(sftp_ok), sftp_detail))
    if not sftp_ok:
        print("   dropbear did not come up — check the script output above")
        return False
    print("   boot persistence: %s will run at every printer start" % remote_script)
    return True


# --------------------------------------------------------------------------- #
# module 2 — SFTP bridge
# --------------------------------------------------------------------------- #

def module_bridge(cfg, force=False, yes=False):
    print("\n-- Module: %s" % MODULE_TITLES["bridge"])
    status, body, _ = http_get("http://%s:%s/bridge/health" % (cfg["HOST_IP"], cfg["BRIDGE_PORT"]))
    if status == 200 and b'"ok": true' in body and not force:
        print("   already installed and healthy — nothing to do (use --force to redo)")
        return True

    if not os.path.isfile(cfg["PRINTER_KEY"]):
        print("   %s missing — run module 1 first (it owns the printer keypair)" % cfg["PRINTER_KEY"])
        return False

    host = HostSSH(cfg)
    try:
        rc, out, err = host.docker("docker info >/dev/null 2>&1 && echo DOCKER-OK")
        if "DOCKER-OK" not in out:
            print("   docker not available on the host: %s" % (err or out).strip()[:200])
            return False

        remote_dir = "/home/%s/k1c-bridge" % cfg["HOST_USER"]
        print("   uploading bridge.py + Dockerfile -> %s" % remote_dir)
        host.run("mkdir -p %s" % remote_dir)
        host.put(os.path.join(BASE, "bridge", "bridge.py"), remote_dir + "/bridge.py")
        host.put(os.path.join(BASE, "bridge", "Dockerfile"), remote_dir + "/Dockerfile")
        host.put(cfg["PRINTER_KEY"], remote_dir + "/sftp_key")

        print("   building image k1c-bridge ...")
        rc, out, err = host.docker("docker build -t k1c-bridge %s" % remote_dir, timeout=420)
        if rc != 0:
            print("   build failed:\n%s" % (err or out)[-1500:])
            return False

        print("   starting container k1c-bridge on :%s" % cfg["BRIDGE_PORT"])
        host.docker("docker rm -f k1c-bridge >/dev/null 2>&1 || true")
        cmd = ("docker run -d --name k1c-bridge --restart unless-stopped "
               "-p {port}:7199 "
               "-v {dir}/sftp_key:/etc/k1c-bridge/sftp_key:ro "
               "-e PRINTER_HOST={printer} -e SFTP_PORT={sftp} "
               "-e SFTP_KEY=/etc/k1c-bridge/sftp_key "
               "k1c-bridge"
               ).format(port=cfg["BRIDGE_PORT"], dir=remote_dir,
                        printer=cfg["PRINTER_IP"], sftp=cfg["SFTP_PORT"])
        rc, out, err = host.docker(cmd)
        if rc != 0:
            print("   docker run failed: %s" % (err or out).strip()[:300])
            return False
    finally:
        host.close()

    health_url = "http://%s:%s/bridge/health" % (cfg["HOST_IP"], cfg["BRIDGE_PORT"])
    if not wait_http(health_url, contains=b'"ok": true'):
        print("   health check never went green — docker logs k1c-bridge")
        return False
    relay_url = ("http://%s:%s/server/files/list?root=gcodes"
                 % (cfg["HOST_IP"], cfg["BRIDGE_PORT"]))
    status, body, _ = http_get(relay_url)
    if status == 200 and b"result" in body:
        print("   health OK, moonraker relay OK")
        print("   -> point OrcaSlicer's printer at  %s:%s" % (cfg["HOST_IP"], cfg["BRIDGE_PORT"]))
        return True
    print("   health OK but relay failed (rc=%s) — docker logs k1c-bridge" % status)
    return False


# --------------------------------------------------------------------------- #
# module 3 — Mainsail + shim
# --------------------------------------------------------------------------- #

def module_webui(cfg, force=False, yes=False):
    print("\n-- Module: %s" % MODULE_TITLES["webui"])
    m_status, _, _ = http_get("http://%s:%s/" % (cfg["HOST_IP"], cfg["MAINSAIL_PORT"]))
    s_status, _, _ = http_get("http://%s:%s/health" % (cfg["HOST_IP"], cfg["SHIM_PORT"]))
    if m_status == 200 and s_status == 200 and not force:
        print("   already installed and answering — nothing to do (use --force to redo)")
        return True

    host = HostSSH(cfg)
    try:
        remote_dir = "/home/%s/k1c-webui" % cfg["HOST_USER"]
        print("   uploading nginx.conf + shim.py (IPs templated to this LAN) -> %s" % remote_dir)
        host.run("mkdir -p %s" % remote_dir)
        nginx = template_ips(read_local("mainsail", "nginx.conf"),
                             cfg["PRINTER_IP"], cfg["HOST_IP"], cfg["FRIGATE_PORT"])
        shim = template_ips(read_local("mainsail", "shim.py"),
                            cfg["PRINTER_IP"], cfg["HOST_IP"], cfg["FRIGATE_PORT"])
        host.put(os.path.join(BASE, "mainsail", "Dockerfile"), remote_dir + "/Dockerfile")
        host.put(os.path.join(BASE, "mainsail", "Dockerfile.shim"), remote_dir + "/Dockerfile.shim")
        host.put_text(nginx, remote_dir + "/nginx.conf")
        host.put_text(shim, remote_dir + "/shim.py")

        print("   building k1c-mainsail (downloads the Mainsail release) ...")
        rc, out, err = host.docker("docker build -t k1c-mainsail -f %s/Dockerfile %s"
                                   % (remote_dir, remote_dir), timeout=600)
        if rc != 0:
            print("   mainsail build failed:\n%s" % (err or out)[-1500:])
            return False
        print("   building k1c-shim ...")
        rc, out, err = host.docker("docker build -t k1c-shim -f %s/Dockerfile.shim %s"
                                   % (remote_dir, remote_dir), timeout=300)
        if rc != 0:
            print("   shim build failed:\n%s" % (err or out)[-1500:])
            return False

        print("   starting k1c-mainsail :%s and k1c-shim :%s" % (cfg["MAINSAIL_PORT"], cfg["SHIM_PORT"]))
        host.docker("docker rm -f k1c-mainsail k1c-shim >/dev/null 2>&1 || true")
        rc, out, err = host.docker(
            "docker run -d --name k1c-mainsail --restart unless-stopped "
            "-p {port}:8086 k1c-mainsail".format(port=cfg["MAINSAIL_PORT"]))
        if rc != 0:
            print("   mainsail run failed: %s" % (err or out).strip()[:300])
            return False
        rc, out, err = host.docker(
            "docker run -d --name k1c-shim --restart unless-stopped "
            "-p {port}:8087 k1c-shim".format(port=cfg["SHIM_PORT"]))
        if rc != 0:
            print("   shim run failed: %s" % (err or out).strip()[:300])
            return False
    finally:
        host.close()

    mainsail_url = "http://%s:%s/" % (cfg["HOST_IP"], cfg["MAINSAIL_PORT"])
    shim_url = "http://%s:%s/health" % (cfg["HOST_IP"], cfg["SHIM_PORT"])
    ok_m = wait_http(mainsail_url)
    ok_s = wait_http(shim_url, contains=b"webcams")
    if ok_m and ok_s:
        print("   Mainsail answering, shim healthy")
        print("   -> open http://%s:%s" % (cfg["HOST_IP"], cfg["MAINSAIL_PORT"]))
        return True
    print("   containers started but not answering (mainsail=%s shim=%s) — check docker logs"
          % (ok_m, ok_s))
    return False


MODULE_FUNCS = {"printer": module_printer, "bridge": module_bridge, "webui": module_webui}


# --------------------------------------------------------------------------- #
# module 4 — self-test
# --------------------------------------------------------------------------- #

def ws_roundtrip(host, port, path, payload, timeout=6):
    """Minimal websocket client: handshake, send one masked text frame, read one reply."""
    with socket.create_connection((host, int(port)), timeout=timeout) as sock:
        sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        request = ("GET %s HTTP/1.1\r\nHost: %s:%s\r\nUpgrade: websocket\r\n"
                   "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
                   "Sec-WebSocket-Version: 13\r\n\r\n" % (path, host, port, key))
        sock.sendall(request.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                raise IOError("connection closed during handshake")
            buf += chunk
        head, data = buf.split(b"\r\n\r\n", 1)
        status_line = head.split(b"\r\n")[0]
        if b"101" not in status_line:
            raise IOError("handshake rejected: %s" % status_line.decode(errors="replace"))
        message = payload.encode()
        mask = os.urandom(4)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(message))
        sock.sendall(bytes([0x81, 0x80 | len(message)]) + mask + masked)
        while True:
            while len(data) >= 2:
                opcode = data[0] & 0x0F
                length = data[1] & 0x7F
                if len(data) < 2 + length:
                    break
                frame, data = data[2:2 + length], data[2 + length:]
                if opcode == 0x9:            # ping -> pong and keep reading
                    mask = os.urandom(4)
                    sock.sendall(bytes([0x8A, 0x80 | len(frame)]) + mask +
                                 bytes(b ^ mask[i % 4] for i, b in enumerate(frame)))
                    continue
                if opcode in (0x8, 0xA):     # close / pong
                    continue
                if opcode == 0x1:
                    return frame.decode(errors="replace")
                raise IOError("unexpected frame opcode 0x%X" % opcode)
            chunk = sock.recv(4096)
            if not chunk:
                raise IOError("connection closed waiting for a reply")
            data += chunk


def self_test(cfg, yes=False):
    print("\n==== Self-test — %s <-> %s ====" % (cfg["HOST_IP"], cfg["PRINTER_IP"]))
    checks = []   # (label, callable -> (ok|None, detail))

    def add(label, fn):
        checks.append((label, fn))

    def chk_printer_ssh():
        text = banner(cfg["PRINTER_IP"], cfg["PRINTER_PORT"])
        return (text.startswith("SSH-"), text)

    def chk_sftp_banner():
        text = banner(cfg["PRINTER_IP"], cfg["SFTP_PORT"])
        if text == "!RESET":
            return False, "RST at connect — stale half-open sessions (wait or see README)"
        return (text.startswith("SSH-"), text)

    def chk_nexusp():
        status, _, _ = http_get("http://%s:7125/server/info" % cfg["PRINTER_IP"], timeout=4)
        return (status == 200, "HTTP %s" % status)

    def chk_sftp():
        try:
            return True, "%d entries in /" % sftp_count(cfg)
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)[:90]

    def chk_root_auth():
        if not os.path.isfile(cfg["PRINTER_KEY"]):
            return None, "no key configured"
        ok, detail = root_auth_status(cfg)
        return (ok, detail)

    def chk_bridge_health():
        status, body, _ = http_get("http://%s:%s/bridge/health" % (cfg["HOST_IP"], cfg["BRIDGE_PORT"]))
        return (status == 200 and b'"ok": true' in body, "HTTP %s" % status)

    def chk_bridge_relay():
        status, body, _ = http_get("http://%s:%s/server/files/list?root=gcodes"
                                   % (cfg["HOST_IP"], cfg["BRIDGE_PORT"]))
        return (status == 200 and b"result" in body, "HTTP %s" % status)

    def chk_mainsail():
        status, _, _ = http_get("http://%s:%s/" % (cfg["HOST_IP"], cfg["MAINSAIL_PORT"]))
        return (status == 200, "HTTP %s" % status)

    def chk_shim():
        status, body, _ = http_get("http://%s:%s/health" % (cfg["HOST_IP"], cfg["SHIM_PORT"]))
        return (status == 200, "HTTP %s %s" % (status, body[:60].decode(errors="replace")))

    def chk_mjpeg():
        status, _, headers = http_get("http://%s:%s/stream/k1c" % (cfg["HOST_IP"], cfg["MAINSAIL_PORT"]),
                                      timeout=6)
        ctype = (headers.get("Content-Type") if headers else "") or ""
        return (status == 200 and "multipart" in ctype, "%s %s" % (status, ctype[:50]))

    def chk_ws():
        try:
            reply = ws_roundtrip(cfg["HOST_IP"], cfg["MAINSAIL_PORT"], "/websocket",
                                 '{"id":1,"method":"server.files.list","params":{"root":"gcodes"}}')
            return True, "reply %d bytes: %s" % (len(reply), reply[:70])
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)[:90]

    def chk_containers():
        if not (cfg.get("HOST_PASS") or cfg.get("HOST_KEY")):
            return None, "skipped (no host credentials in config)"
        try:
            host = HostSSH(cfg)
        except Exception as exc:  # noqa: BLE001
            return None, "skipped (%s)" % str(exc)[:60]
        try:
            rc, out, _ = host.docker(
                "docker ps --filter name=k1c- --format '{{.Names}}|{{.Status}}'")
            names = dict(line.split("|", 1) for line in out.splitlines() if "|" in line)
        finally:
            host.close()
        missing = [n for n in ("k1c-bridge", "k1c-mainsail", "k1c-shim") if n not in names]
        if missing:
            return False, "not running: %s" % ", ".join(missing)
        return True, ", ".join("%s %s" % (n, names[n]) for n in sorted(names))

    add("printer root SSH  :%s" % cfg["PRINTER_PORT"], chk_printer_ssh)
    add("dropbear SFTP     :%s" % cfg["SFTP_PORT"], chk_sftp_banner)
    add("nexusp REST       :7125", chk_nexusp)
    add("SFTP listdir (key)", chk_sftp)
    add("root key auth     :%s" % cfg["PRINTER_PORT"], chk_root_auth)
    add("bridge /bridge/health", chk_bridge_health)
    add("bridge moonraker relay", chk_bridge_relay)
    add("mainsail UI       :%s" % cfg["MAINSAIL_PORT"], chk_mainsail)
    add("shim /health      :%s" % cfg["SHIM_PORT"], chk_shim)
    add("MJPEG /stream/k1c", chk_mjpeg)
    add("websocket round-trip /websocket", chk_ws)
    add("containers on host", chk_containers)

    failures = []
    for label, fn in checks:
        try:
            ok, detail = fn()
        except Exception as exc:  # noqa: BLE001
            ok, detail = False, "%s: %s" % (type(exc).__name__, exc)
        mark = {True: "PASS", False: "FAIL", None: "SKIP"}[ok]
        print("  [%s] %-34s %s" % (mark, label, detail))
        if ok is False:
            failures.append(label)

    print()
    if not failures:
        print("  all checks passed")
        return True
    print("  %d check(s) failed: %s" % (len(failures), ", ".join(failures)))
    print("  hints:")
    print("   - SFTP RST / connection refused -> stale half-open sessions after a host")
    print("     reboot: wait for TCP timeout, or as root kill the stuck dropbear children")
    print("   - bridge/shim/mainsail down     -> docker logs <name>  (containers live on the host)")
    print("   - host key warnings on ssh CLI  -> host keys live in RAM and regenerate each boot")
    print("   - REST 403/404 noise in logs    -> normal nexusp behaviour, see README")
    return False


# --------------------------------------------------------------------------- #
# orchestration
# --------------------------------------------------------------------------- #

def run_module(cfg, name, force=False, yes=False):
    print("\n==== %s ====" % MODULE_TITLES[name])
    try:
        ok = MODULE_FUNCS[name](cfg, force=force, yes=yes)
    except Exception as exc:  # noqa: BLE001
        print("   FAILED: %s: %s" % (type(exc).__name__, exc))
        ok = False
    print("   => %s" % ("OK" if ok else "FAILED"))
    return ok


def run_sequence(cfg, names, force=False, yes=False):
    results = {}
    for name in names:
        results[name] = run_module(cfg, name, force=force, yes=yes)
    ok = all(results.values())
    print("\n==== sequence summary ====")
    for name in names:
        print("  %-8s %s" % (name, "OK" if results[name] else "FAILED"))
    return ok


def run_all(cfg, force=False, yes=False):
    if not confirm("Run all modules in order (printer -> bridge -> webui)?", yes=yes):
        print("aborted")
        return False
    ok = run_sequence(cfg, MODULE_IDS, force=force, yes=yes)
    if confirm("Run the self-test now?", yes=yes, default_no=False):
        self_test(cfg, yes=yes)
    return ok


# --------------------------------------------------------------------------- #
# menu
# --------------------------------------------------------------------------- #

def print_menu(cfg, st):
    print()
    print("=" * 64)
    print(" k1c-web-suite installer — Creality K1C 2025")
    print("=" * 64)
    print_status(cfg, st)
    print("-" * 64)
    for index, name in enumerate(MODULE_IDS, start=1):
        state = st["m%d" % (MODULE_IDS.index(name) + 1)]
        print(" %d) [Install] %-56s %s" % (index, MODULE_TITLES[name], badge(state)))
    print(" 4) [Install] All modules (1 -> 2 -> 3)")
    print(" 5) [Self-test] End-to-end verification")
    print(" r) Refresh status")
    print(" q) Quit")
    print("=" * 64)


def main_menu(cfg, args):
    while True:
        st = probe_status(cfg)
        print_menu(cfg, st)
        try:
            choice = input("Select: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return 0
        if choice in ("q", "quit", "exit"):
            return 0
        if choice in ("r", "refresh", ""):
            continue
        if choice == "5":
            self_test(cfg, yes=args.yes)
            continue
        if choice == "4":
            run_all(cfg, force=args.force, yes=args.yes)
            continue
        if choice in ("1", "2", "3"):
            name = MODULE_IDS[int(choice) - 1]
            if st["m%s" % choice] and not args.force:
                if not confirm("%s looks installed — redo it?" % MODULE_TITLES[name].split("(")[0].strip(),
                               yes=args.yes):
                    print("skipped")
                    continue
            run_module(cfg, name, force=True if st["m%s" % choice] else args.force, yes=args.yes)
            continue
        print("unknown selection %r" % choice)


# --------------------------------------------------------------------------- #
# entry point
# --------------------------------------------------------------------------- #

def main():
    parser = argparse.ArgumentParser(
        description="k1c-web-suite — KIAUH-style installer for the K1C 2025 web stack")
    parser.add_argument("--printer-ip", help="printer IP (root SSH :22, nexusp :7125)")
    parser.add_argument("--host-ip", help="Docker host IP (bridge/mainsail/shim)")
    parser.add_argument("--host-user", help="SSH user on the Docker host")
    parser.add_argument("--host-pass", help="SSH/sudo password for the Docker host")
    parser.add_argument("--config", default=os.path.join(BASE, "config.env"),
                        help="config file (default: config.env next to install.py)")
    parser.add_argument("--only", choices=MODULE_IDS, help="run one module and exit")
    parser.add_argument("--all", action="store_true", help="run every module, then self-test")
    parser.add_argument("--test", action="store_true", help="run the self-test and exit")
    parser.add_argument("--status", action="store_true", help="print status and exit")
    parser.add_argument("--yes", action="store_true", help="non-interactive: accept prompts")
    parser.add_argument("--force", action="store_true", help="redo modules even if installed")
    args = parser.parse_args()

    cfg = build_config(args)

    if args.status:
        print_status(cfg, probe_status(cfg))
        return 0
    if args.test:
        return 0 if self_test(cfg, yes=args.yes) else 1
    if args.all:
        ok = run_all(cfg, force=args.force, yes=args.yes)
        return 0 if ok else 1
    if args.only:
        ok = run_module(cfg, args.only, force=args.force, yes=args.yes)
        return 0 if ok else 1
    return main_menu(cfg, args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\ninterrupted")
        sys.exit(130)
