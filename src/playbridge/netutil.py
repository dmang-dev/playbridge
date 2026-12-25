"""Small network helpers."""

from __future__ import annotations

import ipaddress
import socket


def local_ip_towards(peer: str) -> str:
    """The local address the OS would use to reach peer. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((peer, 9))
        return s.getsockname()[0]


def default_ip() -> str:
    """The address of the default route, or 127.0.0.1 without one."""
    try:
        return local_ip_towards("192.0.2.1")  # TEST-NET-1: never routed, nothing is sent
    except OSError:
        return "127.0.0.1"


def is_ip(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
        return True
    except ValueError:
        return False


def lan_addresses() -> list[dict]:
    """IPv4 addresses of this machine's adapters, private LAN ones first."""
    out = []
    try:
        import ifaddr

        for adapter in ifaddr.get_adapters():
            for ip in adapter.ips:
                if isinstance(ip.ip, str) and not ip.ip.startswith(("127.", "169.254.")):
                    out.append({"ip": ip.ip, "adapter": adapter.nice_name})
    except Exception:  # ifaddr missing or failing: fall back to name resolution
        try:
            for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
                if not ip.startswith("127."):
                    out.append({"ip": ip, "adapter": ""})
        except OSError:
            pass
    out.sort(key=lambda a: (not ipaddress.ip_address(a["ip"]).is_private, a["ip"]))
    return out


def best_lan_ip() -> str:
    """A guess at the home-LAN address when nothing better is known. 192.168/16 is preferred,
    then 10/8, then 172.16/12, which Docker, WSL and Hyper-V commonly use for internal networks."""
    def rank(ip: str) -> int:
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if ipaddress.ip_address(ip) in ipaddress.ip_network("172.16.0.0/12"):
            return 2
        return 3
    candidates = [a["ip"] for a in lan_addresses() if ":" not in a["ip"]]
    if not candidates:
        return default_ip()
    return min(candidates, key=lambda ip: (rank(ip), ip != default_ip()))


def port_free(port: int, kind: int = socket.SOCK_STREAM, host: str = "0.0.0.0") -> bool:
    with socket.socket(socket.AF_INET, kind) as s:
        if kind == socket.SOCK_STREAM and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            s.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)  # Windows: be strict
        try:
            s.bind((host, port))
            return True
        except OSError:
            return False


def pick_port(preferred: int, fallback_start: int = 5100, tries: int = 100) -> int:
    """preferred if it is free, else the first free TCP port from fallback_start."""
    if port_free(preferred):
        return preferred
    for port in range(fallback_start, fallback_start + tries):
        if port != preferred and port_free(port):
            return port
    raise OSError(f"no free TCP port near {preferred} or {fallback_start}")
