"""Virtual UniFi PowerAmp: the side of playbridge that the UniFi Play app talks to.

It answers Ubiquiti discovery on UDP 10001 as a UPL-AMP and runs a small MQTT-over-TLS broker
on TCP 8883 with a self-signed certificate. Reporting firmware 1.0.40 takes the Play app's
legacy adoption path, so setup completes without any Ubiquiti certificate or key. Actions the
app sends (volume and so on) are handed to an optional callback.

Protocol source: https://github.com/willbeeching/ha-unifiplay/blob/HEAD/docs/api.md
"""

from __future__ import annotations

import datetime
import json
import logging
import socket
import ssl
import struct
import threading
import time
import uuid
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

PLATFORM = "UPL-AMP"
MODEL = "UPL-Amp-B"
SYSTEM_ID = 0xAA03  # what a UniFi console lists for a real PowerAmp
DISCOVERY_PORT = 10001
DISCOVERY_GROUP = "233.89.188.1"  # multicast group some Ubiquiti tools probe as well as broadcast
MQTT_PORT = 8883

log = logging.getLogger("playbridge.emulator")


# --- Device ---------------------------------------------------------------------------------

# Build strings reported by real hardware. Other versions get a made-up suffix, whose hash must
# start with a letter: clients otherwise read it as part of the version number.
KNOWN_BUILDS = {
    "1.0.38": "UPL-AMP.qcs405.v1.0.38.37ed30f.260312.07:19:19",
    "1.0.41": "UPL-AMP.qcs405.v1.0.41.aa8b53c.260803.07:20:10",
}


@dataclass
class Device:
    name: str = "Virtual PowerAmp"
    mac: str = "0255504C0001"  # locally administered, so it can't clash with real hardware
    firmware: str = "1.0.40"
    ip: str | None = None  # None: use whichever local address faces the client
    info: dict = field(default_factory=dict)
    is_default: bool = True  # factory state: nobody has set it up yet

    def __post_init__(self) -> None:
        self.mac = self.mac.replace(":", "").replace("-", "").upper()
        if len(bytes.fromhex(self.mac)) != 6:
            raise ValueError(f"not a MAC address: {self.mac}")
        self.info = {
            "locating": False, "volume": 25, "source": "streaming", "deviceName": self.name,
            "space": "UniFi Play", "stream_playing": False, "muted": False,
            "upgrade_status": "latest", "balance": 0, "loudness": False,
            "screen_brightness": 100, "led_brightness": 100, "tz": "America/New_York",
            "screen_color": "0000FF", "led_color": "0000FF", "persistent_dashboard": False,
            "eq_enable": False, "vol_limit": 100, "channels": 0, "locked": False,
            "subwoofer": False, "soundtrack_paired": "unpair",
        }

    def set_info(self, changes: dict) -> None:
        """Apply the app's setup step, which sends deviceName and space."""
        self.info.update({k: v for k, v in changes.items() if k in self.info})
        self.name = self.info["deviceName"]  # also what discovery replies report
        self.is_default = False

    # Fields worth keeping across restarts (a real device remembers its setup).
    PERSISTED = ("deviceName", "space", "volume", "muted")

    def state(self) -> dict:
        return {"is_default": self.is_default,
                "info": {k: self.info[k] for k in self.PERSISTED if k in self.info}}

    def restore(self, state: dict) -> None:
        info = state.get("info") or {}
        self.info.update({k: v for k, v in info.items() if k in self.PERSISTED})
        self.name = self.info["deviceName"]
        self.is_default = bool(state.get("is_default", True))

    @property
    def build(self) -> str:
        return KNOWN_BUILDS.get(
            self.firmware, f"UPL-AMP.qcs405.v{self.firmware}.a000000.260101.00:00:00"
        )

    @property
    def mac_text(self) -> str:
        return ":".join(self.mac[i:i + 2] for i in range(0, 12, 2)).lower()

    @property
    def status_topic(self) -> str:
        return f"{PLATFORM}/{self.mac}/status"

    @property
    def device_topic(self) -> str:
        # The app also subscribes to this; a real amp normally publishes on status_topic, but the
        # setup-completed event is tried here too in case the app watches it on this topic.
        return f"UPL-DEVICE/{self.mac}/status"


# --- Progress summary -----------------------------------------------------------------------

STAGES = (
    "sent a discovery probe",
    "opened a connection to TCP 8883",
    "started TLS",
    "finished TLS (accepted our certificate, or did not check it)",
    "sent MQTT CONNECT",
    "subscribed to our status topic",
    "requested info",
    "sent set_info and got the setup-completed event",
)
(PROBED, TCP_OPEN, TLS_STARTED, TLS_DONE, MQTT_CONNECT, SUBSCRIBED, INFO_REQUESTED,
 SETUP_DONE) = range(8)


class Progress:
    """Which stages each client address reached, and how each connection ended."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.reached: dict[str, set[int]] = {}
        self.endings: dict[str, list[str]] = {}

    def mark(self, ip: str, stage: int) -> None:
        with self._lock:
            self.reached.setdefault(ip, set()).add(stage)

    def ended(self, ip: str, how: str) -> None:
        with self._lock:
            self.endings.setdefault(ip, []).append(how)

    def summary(self) -> str:
        with self._lock:
            if not self.reached:
                return "Summary: no client probed or connected."
            lines = ["Summary, by client address:"]
            for ip, reached in sorted(self.reached.items()):
                lines.append(f"  {ip}")
                lines += [
                    f"    [{'x' if n in reached else ' '}] {text}" for n, text in enumerate(STAGES)
                ]
                endings = self.endings.get(ip, [])
                for how in dict.fromkeys(endings):
                    lines.append(f"    ended {endings.count(how)}x: {how}")
            return "\n".join(lines)


# --- Discovery (UDP 10001) ------------------------------------------------------------------


def local_ip_towards(peer: str) -> str:
    """The local address the OS would use to reach peer. Sends nothing."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.connect((peer, 9))
        return s.getsockname()[0]


def discovery_reply(device: Device, ip: str, uptime: int) -> bytes:
    mac = bytes.fromhex(device.mac)
    fields = (
        (0x01, mac),
        (0x02, mac + socket.inet_aton(ip)),
        (0x03, device.build.encode()),
        (0x0A, struct.pack(">I", uptime)),
        (0x0B, device.name.encode()),
        (0x0C, PLATFORM.encode()),
        # Little-endian according to unifi-discovery. Not confirmed for Play hardware.
        (0x10, struct.pack("<H", SYSTEM_ID)),
        (0x15, MODEL.encode()),
        # 1 = factory default, 0 = set up, as read by Nmap's ubiquiti-discovery script and by
        # github.com/bdraco/unifi-discovery. Not confirmed for Play hardware; the Play app parses
        # it (TLV 23 -> dt9) but ignores it when deciding adopted-vs-new.
        (0x17, bytes([device.is_default])),
        # The flag the Play app actually uses to classify a LAN device as adopted. Its discovery
        # parser maps TLV type 56 to a one-byte "UbiquitiIsStandalone" boolean (==1); when true the
        # device is shown as CONNECTED/adopted, when false/absent as READY_TO_ADD ("New Device /
        # Set Up"). Reporting 1 once we are set up is what stops the app reverting a finished device
        # back to "New Device" after it reconnects. (Found by decompiling Play 2.0.3:
        # DiscoveryLanPacketKt -> ct9/gt9.P, registered against type 56 in b62.)
        (0x38, bytes([0 if device.is_default else 1])),
        # A stable unique ID. Consoles list one for real PowerAmps; this encoding is a guess.
        (0x2B, uuid.uuid5(uuid.NAMESPACE_OID, device.mac).bytes),
    )
    body = b"".join(struct.pack(">BH", kind, len(value)) + value for kind, value in fields)
    return struct.pack(">BBH", 1, 0, len(body)) + body


class DiscoveryServer(threading.Thread):
    def __init__(
        self, device: Device, progress: Progress, host: str = "0.0.0.0", port: int = DISCOVERY_PORT
    ) -> None:
        super().__init__(daemon=True, name="discovery")
        self.device, self.progress = device, progress
        self.started = time.monotonic()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind((host, port))
        self.port = self.sock.getsockname()[1]
        self._join_multicast(host)

    def _join_multicast(self, host: str) -> None:
        """Join on every adapter: the default one may not be the one facing the phone."""
        addresses = {host}
        if host == "0.0.0.0":
            try:
                addresses.update(socket.gethostbyname_ex(socket.gethostname())[2])
            except OSError:
                pass  # the default adapter still gets joined
        joined = []
        for address in sorted(addresses):
            member = socket.inet_aton(DISCOVERY_GROUP) + socket.inet_aton(address)
            try:
                self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP, member)
                joined.append(address)
            except OSError as err:  # includes "already joined", when 0.0.0.0 meant this one
                log.debug("UDP: multicast join on %s: %s", address, err)
        if not joined:
            log.warning("UDP: could not join multicast %s; broadcast still works", DISCOVERY_GROUP)

    def run(self) -> None:
        while True:
            try:
                data, addr = self.sock.recvfrom(65535)
            except ConnectionResetError:
                continue  # Windows reports an earlier reply's "port unreachable" here
            except OSError:
                return  # closed
            try:
                self._answer(data, addr)
            except OSError as err:
                log.warning("UDP %s:%d: could not reply: %s", *addr, err)

    def _answer(self, data: bytes, addr: tuple[str, int]) -> None:
        if data != b"\x01\x00\x00\x00":
            # Includes replies from other Ubiquiti devices; answering those could cause loops.
            log.info("UDP %s:%d: %d bytes, not a v1 probe, not answered: %s",
                     *addr, len(data), data[:200].hex(" "))
            return
        self.progress.mark(addr[0], PROBED)
        ip = self.device.ip or local_ip_towards(addr[0])
        self.sock.sendto(
            discovery_reply(self.device, ip, int(time.monotonic() - self.started)), addr
        )
        log.info("UDP %s:%d: v1 discovery probe; replied as %s %s at %s, %s, firmware %s",
                 *addr, PLATFORM, self.device.mac, ip,
                 "factory default" if self.device.is_default else "set up", self.device.build)

    def close(self) -> None:
        self.sock.close()


# --- Bonjour / mDNS (UDP 5353), experimental ------------------------------------------------

MDNS_GROUP, MDNS_PORT = "224.0.0.251", 5353
BONJOUR_SERVICE = "_uiconnect._tcp.local"  # an iPhone was seen searching for this during setup
PTR, TXT, SRV, A = 12, 16, 33, 1


def dns_name(name: str) -> bytes:
    labels = [label.encode() for label in name.split(".")]
    return b"".join(bytes([len(label)]) + label for label in labels) + b"\0"


def dns_questions(data: bytes) -> list[tuple[str, int, bool]]:
    """Questions in a DNS query, as (name, type, unicast reply wanted). Empty for a response."""
    flags, count = struct.unpack(">HH", data[2:6])
    if flags & 0x8000:
        return []
    out, pos = [], 12
    for _ in range(count):
        labels, at, end, jumps = [], pos, None, 0
        while length := data[at]:
            if length & 0xC0 == 0xC0:  # pointer to an earlier name
                end = end or at + 2
                at = (length & 0x3F) << 8 | data[at + 1]
                jumps += 1
                if jumps > 20:
                    raise ValueError("looping DNS name")
            else:
                labels.append(data[at + 1:at + 1 + length].decode("utf-8", "replace"))
                at += 1 + length
        pos = end or at + 1
        kind, cls = struct.unpack(">HH", data[pos:pos + 4])
        pos += 4
        out.append((".".join(labels), kind, bool(cls & 0x8000)))
    return out


class BonjourServer(threading.Thread):
    """Advertises the device as BONJOUR_SERVICE. The TXT contents are a guess."""

    def __init__(self, device: Device, ip: str, port: int = MDNS_PORT) -> None:
        super().__init__(daemon=True, name="bonjour")
        self.device, self.ip, self.port = device, ip, port
        self.host = f"virtual-poweramp-{device.mac[-6:].lower()}.local"
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        # Windows and other Bonjour software already use this port, so it has to be shared.
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("0.0.0.0", port))
        me = socket.inet_aton(ip)
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_ADD_MEMBERSHIP,
                             socket.inet_aton(MDNS_GROUP) + me)
        self.sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, me)

    def response(self) -> bytes:
        device = self.device
        instance = dns_name(f"{PLATFORM}-{device.mac}.{BONJOUR_SERVICE}")
        fields = {"mac": device.mac_text, "id": device.mac, "name": device.name,
                  "platform": PLATFORM, "model": MODEL, "version": device.firmware, "ip": self.ip}
        txt = b"".join(bytes([len(t)]) + t for t in (f"{k}={v}".encode() for k, v in fields.items()))
        records = (
            (dns_name(BONJOUR_SERVICE), PTR, 1, instance),
            (instance, SRV, 0x8001, struct.pack(">HHH", 0, 0, MQTT_PORT) + dns_name(self.host)),
            (instance, TXT, 0x8001, txt),
            (dns_name(self.host), A, 0x8001, socket.inet_aton(self.ip)),
        )
        out = struct.pack(">HHHHHH", 0, 0x8400, 0, len(records), 0, 0)
        for name, kind, cls, value in records:
            out += name + struct.pack(">HHIH", kind, cls, 120, len(value)) + value
        return out

    def run(self) -> None:
        self.sock.sendto(self.response(), (MDNS_GROUP, self.port))
        while True:
            try:
                data, addr = self.sock.recvfrom(9000)
            except ConnectionResetError:
                continue
            except OSError:
                return  # closed
            try:
                questions = dns_questions(data)
            except (IndexError, ValueError, struct.error):
                continue
            ours = [q for q in questions
                    if q[0].lower().endswith(BONJOUR_SERVICE) or q[0].lower() == self.host]
            if not ours:
                continue
            try:
                self.sock.sendto(self.response(), (MDNS_GROUP, self.port))
                if any(unicast for _, _, unicast in ours):
                    self.sock.sendto(self.response(), addr)
            except OSError as err:
                log.warning("BONJOUR %s: could not reply: %s", addr[0], err)
                continue
            log.info("BONJOUR %s:%d: asked for %s; answered", *addr,
                     ", ".join(sorted({f"{name} (type {kind})" for name, kind, _ in ours})))

    def close(self) -> None:
        self.sock.close()


# --- TLS ------------------------------------------------------------------------------------


def ensure_certificate(directory: Path) -> tuple[Path, Path]:
    """Return (certificate, key), creating a self-signed RSA-2048 pair on first use.

    Generated locally per install; no Ubiquiti certificate or key is involved."""
    cert, key = directory / "device.crt", directory / "device.key"
    if cert.is_file() and key.is_file():
        return cert, key
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    directory.mkdir(parents=True, exist_ok=True)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "virtual-poweramp")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name).issuer_name(name)
        .public_key(private.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=825))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName("virtual-poweramp.local")]),
                       critical=False)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .sign(private, hashes.SHA256())
    )
    key.write_bytes(private.private_bytes(serialization.Encoding.PEM,
                                          serialization.PrivateFormat.TraditionalOpenSSL,
                                          serialization.NoEncryption()))
    try:
        key.chmod(0o600)
    except OSError:
        pass
    cert.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    return cert, key


def describe_client_hello(record: bytes) -> str:
    """Summarise a ClientHello held in one TLS record (header included)."""
    versions = {0x0301: "1.0", 0x0302: "1.1", 0x0303: "1.2", 0x0304: "1.3"}
    body = memoryview(record)[9:]  # 5-byte record header, 4-byte handshake header
    pos = 34  # legacy version, random
    offered = [int.from_bytes(body[:2], "big")]
    pos += 1 + body[pos]  # session id
    ciphers = int.from_bytes(body[pos:pos + 2], "big") // 2
    pos += 2 + ciphers * 2
    pos += 1 + body[pos]  # compression methods
    sni, alpn = "none", []
    end = pos + 2 + int.from_bytes(body[pos:pos + 2], "big")
    pos += 2
    while pos + 4 <= end:
        kind, length = struct.unpack(">HH", body[pos:pos + 4])
        value = bytes(body[pos + 4:pos + 4 + length])
        pos += 4 + length
        if kind == 0:
            sni = value[5:].decode("ascii", "replace")
        elif kind == 16:
            at = 2
            while at < len(value):
                alpn.append(value[at + 1:at + 1 + value[at]].decode("ascii", "replace"))
                at += 1 + value[at]
        elif kind == 43:
            offered = [int.from_bytes(value[i:i + 2], "big") for i in range(1, len(value), 2)]
    names = [versions[v] for v in offered if v in versions]
    return (f"TLS versions {'/'.join(names) or offered}, server name {sni}, "
            f"ALPN {','.join(alpn) or 'none'}, {ciphers} cipher suites")


class ConnectionEnded(Exception):
    """The connection is over; the message says how, for the log and the summary."""


class TlsConnection:
    """Server side of one TLS connection.

    Uses memory BIOs rather than a wrapped socket so the raw ClientHello and record types can
    be logged, which is what shows where a client gave up.
    """

    RECORDS = {20: "change-cipher-spec", 21: "alert", 22: "handshake", 23: "encrypted"}

    def __init__(self, sock: socket.socket, context: ssl.SSLContext, tag: str) -> None:
        self.sock, self.tag = sock, tag
        self._in, self._out = ssl.MemoryBIO(), ssl.MemoryBIO()
        self._tls = context.wrap_bio(self._in, self._out, server_side=True)
        self._lock = threading.Lock()  # other clients' threads also send here
        self._raw = b""
        self.records: list[str] | None = []  # None once the handshake is over
        self.saw_hello = False
        self.sent_certificate = False

    def handshake(self, on_hello) -> None:
        self._on_hello = on_hello
        try:
            self._run(self._tls.do_handshake)
        except ssl.SSLError as err:
            raise ConnectionEnded(self._explain(err)) from err
        except ConnectionEnded as err:
            raise ConnectionEnded(f"{err} {self._where()}") from None
        self.records = None
        log.info("%s TLS finished: %s, %s. The client accepted our certificate or did not "
                 "check it.", self.tag, self._tls.version(), self._tls.cipher()[0])

    def _explain(self, err: ssl.SSLError) -> str:
        reason = (err.reason or str(err)).replace("_", " ").lower()
        if "alert" in reason:
            return f"client sent a TLS alert: {reason} {self._where()}"
        return f"TLS failed on our side: {reason} {self._where()}"

    def _where(self) -> str:
        if not self.saw_hello:
            return "before any ClientHello"
        if not self.sent_certificate:
            return "before we sent our certificate"
        return f"after we sent our certificate (client records: {', '.join(self.records or [])})"

    def _sniff(self, data: bytes) -> None:
        """Note each raw record the client sends during the handshake."""
        if self.records is None:
            return
        self._raw += data
        if not self.saw_hello and self._raw[0] != 22:
            raise ConnectionEnded(f"client did not speak TLS; first bytes {data[:32].hex(' ')}")
        while len(self._raw) >= 5:
            size = 5 + int.from_bytes(self._raw[3:5], "big")
            if len(self._raw) < size:
                return
            record, self._raw = self._raw[:size], self._raw[size:]
            self.records.append(self.RECORDS.get(record[0], f"type {record[0]}"))
            if not self.saw_hello:
                self.saw_hello = True
                try:
                    detail = describe_client_hello(record)
                except (IndexError, struct.error):
                    detail = f"could not parse: {record.hex()}"
                log.info("%s TLS ClientHello: %s", self.tag, detail)
                self._on_hello()

    def _run(self, operation, *args):
        """Run a TLS operation, moving bytes to and from the socket as it needs them."""
        while True:
            with self._lock:
                try:
                    return operation(*args)
                except ssl.SSLWantReadError:
                    pass
                finally:
                    pending = self._out.read()
                    if pending:
                        # Our first handshake records carry the certificate; a failure is an alert.
                        self.sent_certificate |= pending[0] == 22
                        try:
                            self.sock.sendall(pending)
                        except OSError as err:
                            raise ConnectionEnded(f"connection lost while sending ({err})") from err
            try:
                data = self.sock.recv(65536)
            except TimeoutError:
                raise ConnectionEnded("client went silent") from None
            except OSError as err:
                raise ConnectionEnded(f"client reset the connection ({err})") from err
            if not data:
                raise ConnectionEnded("client closed the connection")
            self._sniff(data)
            self._in.write(data)

    def recv(self) -> bytes:
        try:
            data = self._run(self._tls.read, 65536)
        except ssl.SSLZeroReturnError:
            data = b""
        except ssl.SSLError as err:
            reason = (err.reason or str(err)).replace("_", " ").lower()
            raise ConnectionEnded(f"TLS error after the handshake: {reason}") from err
        if not data:
            raise ConnectionEnded("client closed TLS cleanly")
        return data

    def send(self, data: bytes) -> None:
        self._run(self._tls.write, data)


# --- Binme payloads -------------------------------------------------------------------------


def encode_binme(header: dict, body: dict) -> bytes:
    out = b""
    for kind, part in ((1, header), (2, body)):
        data = json.dumps(part).encode()
        out += struct.pack(">BBBBI", kind, 1, 0, 0, len(data)) + data
    return out


def decode_binme(payload: bytes) -> dict:
    """Return {"header": ..., "body": ...}. Raises ValueError if this is not Binme."""
    parts, pos = {}, 0
    while pos < len(payload):
        if pos + 8 > len(payload):
            raise ValueError("truncated part header")
        kind, fmt, compressed, _, length = struct.unpack(">BBBBI", payload[pos:pos + 8])
        data = payload[pos + 8:pos + 8 + length]
        if kind not in (1, 2) or len(data) != length:
            raise ValueError("not a Binme payload")
        pos += 8 + length
        if compressed:
            try:
                data = zlib.decompress(data)
            except zlib.error as err:
                raise ValueError(f"bad compressed part: {err}") from err
        if fmt == 1:
            value = json.loads(data)
        elif fmt == 2:
            value = data.decode("utf-8", "replace")
        else:
            value = data
        parts["header" if kind == 1 else "body"] = value
    return parts


# --- MQTT broker ----------------------------------------------------------------------------


def topic_matches(pattern: str, topic: str) -> bool:
    want, have = pattern.split("/"), topic.split("/")
    for n, level in enumerate(want):
        if level == "#":
            return True
        if n >= len(have) or level not in ("+", have[n]):
            return False
    return len(want) == len(have)


def encode_varint(value: int) -> bytes:
    out = bytearray()
    while True:
        value, low = divmod(value, 128)
        out.append(low | (0x80 if value else 0))
        if not value:
            return bytes(out)


def packet(first: int, body: bytes = b"") -> bytes:
    return bytes([first]) + encode_varint(len(body)) + body


class Reader:
    """Reads MQTT fields from one packet body."""

    def __init__(self, data: bytes) -> None:
        self.data, self.pos = data, 0

    def take(self, count: int) -> bytes:
        chunk = self.data[self.pos:self.pos + count]
        if len(chunk) != count:
            raise ValueError("truncated MQTT packet")
        self.pos += count
        return chunk

    def number(self, size: int) -> int:
        return int.from_bytes(self.take(size), "big")

    def binary(self) -> bytes:
        return self.take(self.number(2))

    def text(self) -> str:
        return self.binary().decode("utf-8", "replace")

    def varint(self) -> int:
        value = shift = 0
        while True:
            byte = self.number(1)
            value |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return value
            shift += 7

    def rest(self) -> bytes:
        return self.take(len(self.data) - self.pos)


class Session:
    """One client connection, from TCP accept to close."""

    HANDSHAKE_TIMEOUT = 30

    def __init__(self, broker: Broker, sock: socket.socket, addr: tuple[str, int]) -> None:
        self.broker, self.sock, self.ip = broker, sock, addr[0]
        self.tag = f"TCP {addr[0]}:{addr[1]}:"
        self.filters: list[str] = []
        self.version = 4  # MQTT protocol level; 5 adds properties to most packets
        self._buffer = b""

    def mark(self, stage: int) -> None:
        self.broker.progress.mark(self.ip, stage)

    def run(self) -> None:
        self.mark(TCP_OPEN)
        log.info("%s connected", self.tag)
        self.sock.settimeout(self.HANDSHAKE_TIMEOUT)
        stage = "during TLS"
        try:
            self.tls = TlsConnection(self.sock, self.broker.context, self.tag)
            self.tls.handshake(lambda: self.mark(TLS_STARTED))
            self.mark(TLS_DONE)
            stage = "after TLS, before MQTT CONNECT"
            self._connect(*self._read_packet())
            stage = "during the MQTT session"
            while True:
                self._dispatch(*self._read_packet())
        except ConnectionEnded as err:
            how = f"{stage}: {err}"
        except ValueError as err:
            how = f"{stage}: unexpected data: {err}"
        except Exception as err:  # a bug here must not look like the client giving up
            log.exception("%s internal error", self.tag)
            how = f"{stage}: internal error in this program: {err!r}"
        finally:
            self.broker.sessions.discard(self)
            self.sock.close()
        log.info("%s ENDED %s", self.tag, how)
        self.broker.progress.ended(self.ip, how)

    def _need(self, count: int) -> None:
        while len(self._buffer) < count:
            self._buffer += self.tls.recv()

    def _read_packet(self) -> tuple[int, Reader]:
        size = 2
        while True:
            self._need(size)
            if not self._buffer[size - 1] & 0x80:
                break
            size += 1
            if size > 5:
                raise ValueError(f"not MQTT; first bytes {self._buffer[:32].hex(' ')}")
        length = Reader(self._buffer[1:size]).varint()
        self._need(size + length)
        first, body = self._buffer[0], self._buffer[size:size + length]
        self._buffer = self._buffer[size + length:]
        return first, Reader(body)

    def _skip_properties(self, reader: Reader) -> None:
        if self.version == 5:
            reader.take(reader.varint())

    def _connect(self, first: int, reader: Reader) -> None:
        if first >> 4 != 1:
            raise ValueError(f"expected MQTT CONNECT, got packet type {first >> 4}")
        protocol, self.version = reader.text(), reader.number(1)
        flags, keepalive = reader.number(1), reader.number(2)
        self._skip_properties(reader)
        client_id = reader.text()
        will = ""
        if flags & 0x04:
            self._skip_properties(reader)
            will = f", will topic {reader.text()}"
            reader.binary()
        user = reader.text() if flags & 0x80 else None
        self.mark(MQTT_CONNECT)
        log.info("%s MQTT CONNECT: %s level %d, client id %r, username %r, password %s, "
                 "keepalive %ds%s", self.tag, protocol, self.version, client_id, user,
                 "given (not logged)" if flags & 0x40 else "none", keepalive, will)
        self.sock.settimeout(keepalive * 1.5 or None)
        self.tls.send(packet(0x20, b"\x00\x00" + self._no_properties()))
        self.broker.sessions.add(self)

    def _no_properties(self) -> bytes:
        return b"\x00" if self.version == 5 else b""

    def _dispatch(self, first: int, reader: Reader) -> None:
        kind = first >> 4
        if kind == 3:
            self._publish(first, reader)
        elif kind == 6:  # PUBREL, the second half of QoS 2
            self.tls.send(packet(0x70, reader.take(2)))
        elif kind == 8:
            self._subscribe(reader)
        elif kind == 10:
            self._unsubscribe(reader)
        elif kind == 12:
            log.debug("%s MQTT ping", self.tag)
            self.tls.send(packet(0xD0))
        elif kind == 14:
            raise ConnectionEnded("client sent MQTT DISCONNECT")
        else:
            log.warning("%s MQTT packet type %d ignored", self.tag, kind)

    def _subscribe(self, reader: Reader) -> None:
        packet_id = reader.take(2)
        self._skip_properties(reader)
        added = []
        while reader.pos < len(reader.data):
            added.append(reader.text())
            reader.take(1)
        self.filters += added
        # Granting QoS 0 for everything: that is all we send.
        self.tls.send(packet(0x90, packet_id + self._no_properties() + bytes(len(added))))
        log.info("%s MQTT SUBSCRIBE: %s", self.tag, ", ".join(added))
        topic = self.broker.device.status_topic
        if any(topic_matches(f, topic) for f in added):
            self.mark(SUBSCRIBED)
            # Real devices keep a retained status message, which clients use to identify them.
            self.deliver(topic, self.broker.event("online", {"status": 1}), retain=True)
            self.deliver(topic, self.broker.event("info", self.broker.device.info))
            log.info("%s sent online and info on %s", self.tag, topic)

    def _unsubscribe(self, reader: Reader) -> None:
        packet_id = reader.take(2)
        self._skip_properties(reader)
        removed = []
        while reader.pos < len(reader.data):
            removed.append(reader.text())
        self.filters = [f for f in self.filters if f not in removed]
        codes = bytes(len(removed)) if self.version == 5 else b""
        self.tls.send(packet(0xB0, packet_id + self._no_properties() + codes))
        log.info("%s MQTT UNSUBSCRIBE: %s", self.tag, ", ".join(removed))

    def _publish(self, first: int, reader: Reader) -> None:
        topic = reader.text()
        qos = first >> 1 & 3
        if qos:
            self.tls.send(packet(0x40 if qos == 1 else 0x50, reader.take(2)))
        self._skip_properties(reader)
        self.broker.received(self, topic, reader.rest())

    def deliver(self, topic: str, payload: bytes, retain: bool = False) -> None:
        name = topic.encode()
        body = struct.pack(">H", len(name)) + name + self._no_properties() + payload
        self.tls.send(packet(0x31 if retain else 0x30, body))


SETUP_COMPLETED = ("setup", {"state": "completed"})
"""The setup-completion event name and body. Firmware 1.0.45 publishes a `setup` event with body
`{"state": "completed"}` when a device is first adopted, to "tell UI just adopted" (seen in the
connect_mqtt on-connect handler, gated by a /tmp/first-adopt flag). This is sent as core behavior
after set_info; the trials below are only alternate forms for --try-replies if that is not enough."""


def setup_reply_trials(device: Device, request_id: str) -> list[tuple[str, bytes]]:
    """Alternate forms of the setup-completion reply, for --try-replies.

    The core path already sends `setup {"state": "completed"}`. These vary it the way the firmware
    hints at: a `remote` field (the firmware also carries `{"remote": "console"}`), and a typed
    response to the set_info request echoing its id.
    """
    return [
        ("setup completed, remote standalone",
         Broker.event("setup", {"state": "completed", "remote": "standalone"})),
        ("setup completed, remote console",
         Broker.event("setup", {"state": "completed", "remote": "console"})),
        ("set_info response, type response echoing the id",
         Broker.response("set_info", request_id, device.info)),
        ("info again", Broker.event("info", device.info)),
    ]


class Broker(threading.Thread):
    def __init__(
        self, device: Device, progress: Progress, cert: Path, key: Path,
        host: str = "0.0.0.0", port: int = MQTT_PORT, trial_gap: float | None = None,
    ) -> None:
        super().__init__(daemon=True, name="broker")
        self.trial_gap = trial_gap  # seconds between --try-replies answers; None turns it off
        # Called as on_action(action, body, changed_info_fields) for every action after setup.
        self.on_action: Callable[[str, dict, dict], None] | None = None
        self.device, self.progress = device, progress
        self.sessions: set[Session] = set()
        # Real devices require a client certificate. Python can't ask for one without also
        # verifying it, so none is requested and clients that would offer one just don't.
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        self.listener = socket.create_server((host, port))
        self.port = self.listener.getsockname()[1]

    def run(self) -> None:
        while True:
            try:
                sock, addr = self.listener.accept()
            except OSError:
                return  # closed
            threading.Thread(target=Session(self, sock, addr).run, daemon=True).start()

    @staticmethod
    def event(name: str, body: dict) -> bytes:
        header = {"id": str(uuid.uuid4()), "type": "event",
                  "timestamp": int(time.time() * 1000), "name": name}
        return encode_binme(header, body)

    @staticmethod
    def response(action: str, request_id: str, body: dict) -> bytes:
        """A reply with type "response", echoing the request's action and id (the firmware logs
        "Sending rsp of action %s w/ type response"; the wire header carries id and request_id)."""
        header = {"id": request_id, "request_id": request_id, "type": "response",
                  "timestamp": int(time.time() * 1000), "action": action}
        return encode_binme(header, body)

    def publish(self, topic: str, payload: bytes) -> None:
        for session in list(self.sessions):
            if any(topic_matches(f, topic) for f in session.filters):
                try:
                    session.deliver(topic, payload)
                except (ConnectionEnded, ssl.SSLError) as err:
                    log.debug("%s could not deliver: %s", session.tag, err)

    def received(self, session: Session, topic: str, payload: bytes) -> None:
        try:
            message = decode_binme(payload)
            header = message["header"]
            action = header.get("action") if isinstance(header, dict) else None
        except (ValueError, KeyError) as err:
            log.warning("%s MQTT PUBLISH %s: could not decode (%s): %s",
                        session.tag, topic, err, payload.hex())
            return
        finally:
            self.publish(topic, payload)  # real devices echo other clients' publishes
        log.info("%s MQTT PUBLISH %s: %s", session.tag, topic, message)
        req_id = (header.get("id") if isinstance(header, dict) else None) or str(uuid.uuid4())
        if action in ("info", "get_info"):
            session.mark(INFO_REQUESTED)
            # The firmware answers an action with a typed response echoing the request id;
            # also keep the info event, which already got the app to list the device.
            self.publish(self.device.status_topic, self.response(action, req_id, self.device.info))
            self.publish(self.device.status_topic, self.event("info", self.device.info))
            log.info("%s answered %s (response + info event)", session.tag, action)
        elif action == "set_info" and isinstance(message.get("body"), dict):
            was_default = self.device.is_default
            self.device.set_info(message["body"])
            # Answer with a typed response echoing the request id (the app waits on this to know
            # set_info succeeded), plus the new info as an event.
            self.publish(self.device.status_topic, self.response("set_info", req_id, self.device.info))
            self.publish(self.device.status_topic, self.event("info", self.device.info))
            log.info("%s answered set_info (response + info event): now %r in %r", session.tag,
                     self.device.name, self.device.info["space"])
            if was_default:
                # First adoption: firmware 1.0.45 publishes this when a device is just adopted.
                # Sent on both status topics the app subscribed to, in case it watches UPL-DEVICE.
                name, body = SETUP_COMPLETED
                for setup_topic in (self.device.status_topic, self.device.device_topic):
                    self.publish(setup_topic, self.event(name, body))
                session.mark(SETUP_DONE)
                log.info("%s sent setup-completed event on both topics: %s %s",
                         session.tag, name, body)
            if self.trial_gap is not None:
                threading.Thread(target=self._try_replies, args=(session, req_id),
                                 daemon=True).start()
            self._notify("set_info", message["body"], {})
        elif action:
            # Any other post-adoption action (set_groups, set_volume, set_player, set_balance,
            # set_channels, ...): apply the keys we recognise, then answer with a typed response
            # echoing the request id, so the app's post-setup configuration proceeds instead of
            # stalling. On firmware 1.0.40 (the legacy path) the app sends these after set_info.
            body = message.get("body")
            body = body if isinstance(body, dict) else {}
            if action == "set_volume" and "volume" in body:
                try:
                    body = {**body, "volume": max(0, min(int(body["volume"]),
                                                         int(self.device.info["vol_limit"])))}
                except (TypeError, ValueError):
                    body = {k: v for k, v in body.items() if k != "volume"}
            changed = {k: v for k, v in body.items()
                       if k in self.device.info and self.device.info[k] != v}
            self.device.info.update({k: v for k, v in body.items() if k in self.device.info})
            self.publish(self.device.status_topic, self.response(action, req_id, body))
            if changed:
                # Documented clients send set_volume with "info_sync": true and read the new
                # state from the info event, so publish it whenever something changed.
                self.publish(self.device.status_topic, self.event("info", self.device.info))
            log.info("%s answered %s (response%s)", session.tag, action,
                     " + info event" if changed else "")
            self._notify(action, body, changed)
        else:
            log.info("%s NOT ANSWERED: no action in the message header", session.tag)

    def _notify(self, action: str, body: dict, changed: dict) -> None:
        if self.on_action is None:
            return
        try:
            self.on_action(action, body, changed)
        except Exception:  # a bug in the hook must not drop the app's connection
            log.exception("action hook failed for %s", action)

    def push_info(self) -> None:
        """Tell connected apps about a state change made on our side (e.g. the dashboard)."""
        self.publish(self.device.status_topic, self.event("info", self.device.info))

    def _try_replies(self, session: Session, request_id: str | None = None) -> None:
        trials = setup_reply_trials(self.device, request_id or str(uuid.uuid4()))
        for number, (description, payload) in enumerate(trials, 1):
            time.sleep(self.trial_gap)
            if session not in self.sessions:
                log.info("%s TRIALS STOPPED: the client has gone", session.tag)
                return
            log.info("%s TRIAL %d/%d: %s", session.tag, number, len(trials), description)
            session.deliver(self.device.status_topic, payload)
        log.info("%s TRIALS FINISHED", session.tag)

    def close(self) -> None:
        self.listener.close()


# --- Everything together --------------------------------------------------------------------


class VirtualPowerAmp:
    """Discovery responder + MQTT broker, with setup state kept in a JSON file."""

    def __init__(self, home: Path, *, name: str = "Virtual PowerAmp", mac: str = Device.mac,
                 firmware: str = Device.firmware, ip: str | None = None,
                 on_action: Callable[[str, dict, dict], None] | None = None,
                 discovery_port: int = DISCOVERY_PORT, mqtt_port: int = MQTT_PORT,
                 host: str = "0.0.0.0") -> None:
        self.home = home
        self.state_path = home / "emulator-state.json"
        self.device = Device(name=name, mac=mac, firmware=firmware, ip=ip)
        self._load_state()
        self.progress = Progress()
        self._user_hook = on_action
        cert, key = ensure_certificate(home / "certs")
        self.discovery = DiscoveryServer(self.device, self.progress, host=host, port=discovery_port)
        try:
            self.broker = Broker(self.device, self.progress, cert, key, host=host, port=mqtt_port)
        except OSError:
            self.discovery.close()
            raise
        self.broker.on_action = self._on_action

    def _load_state(self) -> None:
        try:
            self.device.restore(json.loads(self.state_path.read_text(encoding="utf-8")))
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as err:
            log.warning("could not read %s (%s); starting unadopted", self.state_path, err)

    def save_state(self) -> None:
        try:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(json.dumps(self.device.state(), indent=2), encoding="utf-8")
        except OSError as err:
            log.warning("could not save %s: %s", self.state_path, err)

    def _on_action(self, action: str, body: dict, changed: dict) -> None:
        if action == "set_info" or set(changed) & set(Device.PERSISTED):
            self.save_state()
        if self._user_hook:
            self._user_hook(action, body, changed)

    def start(self) -> None:
        self.discovery.start()
        self.broker.start()
        log.info("emulator: %s %s (%s), firmware %s, %s; UDP %d, TCP %d", PLATFORM,
                 self.device.mac, self.device.name, self.device.firmware,
                 "waiting for setup" if self.device.is_default else "adopted",
                 self.discovery.port, self.broker.port)

    def stop(self) -> None:
        self.discovery.close()
        self.broker.close()
        for session in list(self.broker.sessions):
            try:
                session.sock.close()
            except OSError:
                pass

    def set_volume(self, volume: int) -> None:
        """A volume change made outside the app; the app is told through an info event."""
        self.device.info["volume"] = max(0, min(100, int(volume)))
        self.save_state()
        self.broker.push_info()

    def reset(self) -> None:
        """Forget the adoption, so the app offers to set the device up again."""
        name = Device().name
        self.device.info.update({"deviceName": name, "space": "UniFi Play"})
        self.device.name, self.device.is_default = name, True
        self.save_state()

    def status(self) -> dict:
        return {
            "name": self.device.name, "space": self.device.info.get("space"),
            "mac": self.device.mac_text, "firmware": self.device.firmware,
            "adopted": not self.device.is_default, "volume": self.device.info.get("volume"),
            "app_connections": len(self.broker.sessions),
            "clients": sorted(self.progress.reached),
        }
