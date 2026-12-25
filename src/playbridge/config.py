"""Settings, stored as JSON in the playbridge home directory."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict, dataclass, fields
from pathlib import Path

log = logging.getLogger(__name__)

# shairport's effective sync latency is 2.0 s (what iOS requests) + offset - backend buffer.
# At or below zero shairport disables sync and produces no audio at all, so keep a margin.
REQUESTED_LATENCY_S = 2.0
MIN_BUDGET_S = 0.2


@dataclass
class Config:
    # What the iPhone sees
    name: str = "PowerAmp"              # AirPlay name in the iOS AirPlay picker
    # Where the audio goes
    target: str = ""                    # AirPlay speaker: name, IP address, or pyatv identifier
    volume: int = 60                    # speaker volume, percent
    idle_disconnect_s: int = 30         # release the speaker after this long without audio; 0 = never
    autostart: bool = True              # start the audio bridge on launch (needs a target)
    # Receiver (shairport-sync)
    shairport_path: str = ""            # empty: bundled build, then PATH, then common locations
    airplay_port: int = 5000            # if busy, the next free port from 5100 up is used
    advertise: str = "auto"             # auto | shairport | python  (who announces the AirPlay name)
    interface_ip: str = ""              # LAN address to announce on; empty: the one facing the speaker
    # Latency (tuned on a HomePod mini stereo pair; see docs)
    sps_latency_offset: float = -1.0    # shairport audio_backend_latency_offset_in_seconds
    sps_buffer: float = 0.3             # shairport audio_backend_buffer_desired_length_in_seconds
    raop_latency_ms: int = 1500         # send-side latency; a HomePod stereo pair goes silent below ~1.2 s
    buffer_cap_ms: int = 250            # drop audio older than this between receiver and sender
    # UniFi Play emulator
    emulator: bool = True
    emulator_firmware: str = "1.0.40"   # 1.0.41+ needs Ubiquiti certificates and will not adopt
    emulator_mac: str = "0255504C0001"  # locally administered, cannot clash with real hardware
    # Dashboard
    web_host: str = "127.0.0.1"
    web_port: int = 8790

    @property
    def latency_budget(self) -> float:
        return REQUESTED_LATENCY_S + self.sps_latency_offset - self.sps_buffer

    def validate(self) -> None:
        """Raise ValueError if the settings cannot work."""
        if not self.name.strip():
            raise ValueError("name must not be empty")
        if len(self.name.encode()) > 60:
            raise ValueError("name is too long (60 bytes max)")
        if not 0 <= self.volume <= 100:
            raise ValueError("volume must be 0-100")
        if self.idle_disconnect_s < 0:
            raise ValueError("idle_disconnect_s must be 0 or more")
        if self.advertise not in ("auto", "shairport", "python"):
            raise ValueError("advertise must be auto, shairport or python")
        for port_name in ("airplay_port", "web_port"):
            if not 1 <= getattr(self, port_name) <= 65535:
                raise ValueError(f"{port_name} must be 1-65535")
        if not 0 <= self.sps_buffer <= 2:
            raise ValueError("sps_buffer must be 0-2 seconds")
        if self.latency_budget < MIN_BUDGET_S:
            raise ValueError(
                f"latency budget 2.0 + offset ({self.sps_latency_offset}) - buffer ({self.sps_buffer}) "
                f"= {self.latency_budget:.2f}s; it must stay above {MIN_BUDGET_S}s or shairport "
                "disables sync and plays nothing")
        if not 200 <= self.raop_latency_ms <= 5000:
            raise ValueError("raop_latency_ms must be 200-5000")
        if not 50 <= self.buffer_cap_ms <= 10000:
            raise ValueError("buffer_cap_ms must be 50-10000")
        mac = self.emulator_mac.replace(":", "").replace("-", "")
        if len(mac) != 12 or any(c not in "0123456789abcdefABCDEF" for c in mac):
            raise ValueError("emulator_mac must be 12 hex digits")

    def to_dict(self) -> dict:
        return asdict(self)

    def updated(self, changes: dict) -> "Config":
        """A validated copy with changes applied. Unknown keys raise ValueError."""
        known = {f.name: f for f in fields(self)}
        data = self.to_dict()
        for key, value in changes.items():
            if key not in known:
                raise ValueError(f"unknown setting: {key}")
            data[key] = _coerce(known[key].type, value, key)
        new = Config(**data)
        new.validate()
        return new

    # --- persistence ---

    @classmethod
    def load(cls, path: Path) -> "Config":
        if not path.is_file():
            return cls()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            log.warning("could not read %s (%s); using defaults", path, err)
            return cls()
        known = {f.name for f in fields(cls)}
        ignored = sorted(set(raw) - known)
        if ignored:
            log.info("ignoring unknown settings in %s: %s", path, ", ".join(ignored))
        try:
            return cls().updated({k: v for k, v in raw.items() if k in known})
        except ValueError as err:
            log.warning("invalid settings in %s (%s); using defaults", path, err)
            return cls()

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2) + "\n", encoding="utf-8")
        tmp.replace(path)


def _coerce(type_name, value, key):
    """Convert JSON/form values to the field's type ("int", "float", "bool", "str")."""
    kind = type_name if isinstance(type_name, str) else type_name.__name__
    try:
        if kind == "bool":
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "on")
            return bool(value)
        if kind == "int":
            if isinstance(value, bool):
                raise TypeError
            return int(value)
        if kind == "float":
            return float(value)
        return str(value).strip()
    except (TypeError, ValueError):
        raise ValueError(f"{key}: expected {kind}, got {value!r}") from None
