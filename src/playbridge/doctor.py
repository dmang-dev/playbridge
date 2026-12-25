"""`playbridge doctor`: checks the things that commonly stop the bridge from working."""

from __future__ import annotations

import platform
import shutil
import socket
import subprocess
import sys
from pathlib import Path

from playbridge.config import Config
from playbridge.netutil import lan_addresses, port_free

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"


def _check(name: str, state: str, detail: str, fix: str = "") -> dict:
    return {"name": name, "state": state, "detail": detail, "fix": fix}


def run_checks(cfg: Config, home: Path, bridge=None) -> list[dict]:
    out = [_check("Platform", INFO, f"{platform.system()} {platform.release()}, "
                                    f"Python {platform.python_version()}")]
    out.append(_pyatv())
    out += _shairport(cfg, home)
    out += _ports(cfg, bridge)
    out.append(_network())
    out += _platform_specific(cfg, home)
    return out


def _pyatv() -> dict:
    try:
        from importlib.metadata import version

        v = version("pyatv")
    except Exception:
        return _check("pyatv", FAIL, "not installed", "pip install 'pyatv>=0.18,<0.19'")
    ok = v.startswith("0.18.")
    return _check("pyatv", OK if ok else WARN, v,
                  "" if ok else "playbridge patches pyatv 0.18 internals; other versions may break")


def _shairport(cfg: Config, home: Path) -> list[dict]:
    from playbridge.receiver import ReceiverError, find_shairport

    try:
        info = find_shairport(cfg, home)
    except ReceiverError as err:
        return [_check("shairport-sync", FAIL, str(err))]
    out = [_check("shairport-sync", OK, f"{info.version} at {info.path}"
                  + (" (bundled)" if info.bundled else ""), "")]
    if not info.outputs:
        out.append(_check("Audio output", FAIL, "build has neither stdout nor pipe backend",
                          "rebuild shairport-sync with --with-stdout"))
    else:
        out.append(_check("Audio output", OK, ", ".join(info.outputs)))
    if info.airplay2:
        running = _process_running("nqptp")
        out.append(_check("AirPlay 2 build", OK if running else WARN,
                          "this is an AirPlay 2 build; it needs the nqptp service"
                          + (" (running)" if running else " (not seen running)"),
                          "" if running else "install and start nqptp, or use a classic build"))
    return out


def _ports(cfg: Config, bridge) -> list[dict]:
    out = []
    ours = set()
    if bridge is not None:
        if bridge.receiver:
            ours.add(("tcp", bridge.receiver.port))
        if bridge.emulator:
            ours |= {("udp", 10001), ("tcp", 8883)}
        ours.add(("tcp", cfg.web_port))
    for proto, port, what in (("tcp", cfg.airplay_port, "AirPlay (RTSP)"),
                              ("udp", 10001, "UniFi discovery"), ("tcp", 8883, "UniFi MQTT")):
        if (proto, port) in ours:
            out.append(_check(f"{proto.upper()} {port}", OK, f"{what}: in use by playbridge"))
            continue
        kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
        free = port_free(port, kind)
        fix = ""
        if not free and port == cfg.airplay_port:
            fix = "another AirPlay receiver holds it; playbridge will use the next free port from 5100"
            if sys.platform == "darwin":
                fix += " (macOS: System Settings > General > AirDrop & Handoff > AirPlay Receiver)"
            elif sys.platform.startswith("linux"):
                fix += " (a system shairport-sync service? sudo systemctl disable --now shairport-sync)"
        elif not free:
            fix = "something else uses it; the UniFi Play emulator cannot start"
        out.append(_check(f"{proto.upper()} {port}", OK if free else WARN,
                          f"{what}: {'free' if free else 'in use'}", fix))
    return out


def _network() -> dict:
    addresses = lan_addresses()
    if not addresses:
        return _check("Network", FAIL, "no LAN address found")
    text = ", ".join(f"{a['ip']} ({a['adapter']})" if a["adapter"] else a["ip"] for a in addresses)
    state = WARN if len(addresses) > 1 else OK
    return _check("Network", state, text,
                  "several adapters: if the iPhone can't see the AirPlay name, set interface_ip"
                  if len(addresses) > 1 else "")


def _platform_specific(cfg: Config, home: Path) -> list[dict]:
    out = []
    if sys.platform == "win32":
        out.append(_check("Windows Firewall", INFO,
                          "the AirPlay receiver and the emulator need inbound access on the LAN",
                          firewall_commands(cfg, home)))
    elif sys.platform == "darwin":
        out.append(_check("macOS firewall", INFO,
                          "if the firewall is on, allow incoming connections for python and "
                          "shairport-sync when macOS asks"))
    else:
        if shutil.which("systemctl"):
            try:
                active = subprocess.run(["systemctl", "is-active", "shairport-sync"],
                                        capture_output=True, text=True, timeout=5).stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                active = ""
            if active == "active":
                out.append(_check("System shairport-sync", WARN,
                                  "the distribution's shairport-sync service is running and "
                                  "announces its own AirPlay receiver",
                                  "sudo systemctl disable --now shairport-sync"))
        if shutil.which("ufw"):
            out.append(_check("Firewall (ufw)", INFO, "if ufw is enabled, open the ports",
                              firewall_commands(cfg, home)))
    return out


def firewall_commands(cfg: Config, home: Path) -> str:
    if sys.platform == "win32":
        exe = home / "shairport" / "shairport-sync.exe"
        py = Path(sys.executable)
        return ("From an elevated PowerShell (run as administrator):\n"
                f'New-NetFirewallRule -DisplayName "playbridge shairport-sync" -Direction Inbound '
                f'-Program "{exe}" -Action Allow -Profile Private\n'
                f'New-NetFirewallRule -DisplayName "playbridge python" -Direction Inbound '
                f'-Program "{py}" -Action Allow -Profile Private')
    return (f"sudo ufw allow {cfg.airplay_port}:{cfg.airplay_port + 100}/tcp\n"
            "sudo ufw allow 6001:6011/udp   # AirPlay audio/timing\n"
            "sudo ufw allow 5353/udp        # mDNS\n"
            "sudo ufw allow 10001/udp\nsudo ufw allow 8883/tcp")


def _process_running(name: str) -> bool:
    try:
        if sys.platform == "win32":
            out = subprocess.run(["tasklist"], capture_output=True, text=True, timeout=10).stdout
        else:
            out = subprocess.run(["ps", "-A", "-o", "comm="], capture_output=True, text=True,
                                 timeout=10).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False
    return name.lower() in out.lower()


def format_checks(checks: list[dict]) -> str:
    marks = {OK: "[ ok ]", WARN: "[warn]", FAIL: "[FAIL]", INFO: "[info]"}
    lines = []
    for c in checks:
        lines.append(f"{marks[c['state']]} {c['name']}: {c['detail']}")
        for fix_line in c["fix"].splitlines():
            lines.append(f"         {fix_line}")
    return "\n".join(lines)
