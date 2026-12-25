"""Announces the AirPlay (RAOP) service over mDNS from Python.

Used with the bundled Windows shairport-sync build, whose built-in tinysvcmdns responder is
disabled (on hosts with several network adapters it announced the wrong address). On macOS
and Linux shairport announces itself through Bonjour or Avahi, and this module is not used.
"""

from __future__ import annotations

import hashlib
import logging
import socket

log = logging.getLogger("playbridge.advertiser")

# TXT keys as shairport-sync 3.3.x announces for classic AirPlay (mdns.h,
# MDNS_RECORD_WITHOUT_METADATA).
RAOP_TXT = {
    "txtvers": "1", "ch": "2", "cn": "0,1", "ek": "1", "et": "0,1", "sv": "false",
    "da": "true", "sr": "44100", "ss": "16", "vn": "65537", "tp": "TCP,UDP",
    "am": "ShairportSync", "vs": "105.1", "fv": "76400.10", "sf": "0x4", "pw": "false",
}


def device_id(name: str) -> str:
    """The hardware address shairport-sync's Windows build uses: MD5(service name)[:6].

    shairport signs this address into its Apple-Challenge reply, and iOS compares it with the
    announced instance name, so the two must match or iOS refuses the receiver at once."""
    return hashlib.md5(name.encode("utf-8")).hexdigest()[:12].upper()


def service_info(name: str, ip: str, port: int):
    from zeroconf import ServiceInfo

    devid = device_id(name)
    return ServiceInfo(
        "_raop._tcp.local.",
        f"{devid}@{name}._raop._tcp.local.",
        addresses=[socket.inet_aton(ip)],
        port=port,
        properties=RAOP_TXT,
        server=f"{devid}.local.",
    )


class Advertiser:
    def __init__(self, name: str, ip: str, port: int) -> None:
        self.name, self.ip, self.port = name, ip, port
        self._zc = None
        self._info = None

    def start(self) -> None:
        from zeroconf import Zeroconf

        self._info = service_info(self.name, self.ip, self.port)
        self._zc = Zeroconf(interfaces=[self.ip])
        self._zc.register_service(self._info, allow_name_change=False)
        log.info("announcing %s on %s:%d", self._info.name, self.ip, self.port)

    def stop(self) -> None:
        if self._zc is None:
            return
        try:
            if self._info is not None:
                self._zc.unregister_service(self._info)
        finally:
            self._zc.close()
            self._zc = None
