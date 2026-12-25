"""Ties the pieces together: emulator + receiver (+ advertiser) + forwarder, and their settings."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from pathlib import Path

from playbridge.config import Config
from playbridge.netutil import best_lan_ip, is_ip, local_ip_towards

log = logging.getLogger("playbridge")

RECEIVER_KEYS = {"name", "airplay_port", "sps_latency_offset", "sps_buffer", "shairport_path",
                 "advertise", "interface_ip"}
EMULATOR_KEYS = {"emulator", "emulator_firmware", "emulator_mac"}


class RingLog(logging.Handler):
    """Keeps recent log records for the dashboard."""

    def __init__(self, size: int = 500) -> None:
        super().__init__(logging.INFO)
        self.records: deque[dict] = deque(maxlen=size)
        self.counter = 0

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.counter += 1
            self.records.append({"n": self.counter, "t": record.created, "level": record.levelname,
                                 "src": record.name.removeprefix("playbridge.") or "playbridge",
                                 "msg": record.getMessage()})
        except Exception:
            self.handleError(record)

    def since(self, n: int) -> list[dict]:
        return [r for r in list(self.records) if r["n"] > n]


class Bridge:
    def __init__(self, cfg: Config, home: Path, config_path: Path, ring: RingLog | None = None) -> None:
        self.cfg, self.home, self.config_path = cfg, home, config_path
        self.ring = ring
        self.loop: asyncio.AbstractEventLoop | None = None
        self.emulator = None
        self.emulator_error = ""
        self.receiver = None
        self.receiver_error = ""
        self.advertiser = None
        self.forwarder = None
        self.buffer = None
        self.audio_running = False
        self.target_ip = ""          # the speaker's address, once known
        self.started = time.time()
        self._lock = asyncio.Lock()

    # --- lifecycle ---

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        from playbridge.receiver import PcmBuffer

        self.buffer = PcmBuffer(self.cfg.buffer_cap_ms)
        if self.cfg.emulator:
            self._start_emulator()
        if self.cfg.autostart:
            await self.start_audio()

    async def stop(self) -> None:
        await self.stop_audio()
        self._stop_emulator()

    async def start_audio(self) -> None:
        async with self._lock:
            if self.audio_running:
                return
            from playbridge.forwarder import Forwarder
            from playbridge.receiver import Receiver, ReceiverError

            assert self.buffer is not None
            self.receiver_error = ""
            try:
                self.receiver = await asyncio.to_thread(Receiver, self.cfg, self.home, self.buffer)
                self.receiver.start()
            except (ReceiverError, OSError) as err:
                self.receiver_error = str(err)
                self.receiver = None
                log.error("receiver: %s", err)
                return
            if self.receiver.needs_python_advertiser:
                await self._start_advertiser()
            self.forwarder = Forwarder(self.buffer, self.cfg.target, self.cfg.volume,
                                       self.cfg.raop_latency_ms, self.cfg.idle_disconnect_s,
                                       cached_ip=self.target_ip if is_ip(self.target_ip or "") else None)
            self.forwarder.start()
            self.audio_running = True
            log.info("AirPlay receiver %r is up on port %d%s", self.cfg.name, self.receiver.port,
                     f"; forwarding to {self.cfg.target!r}" if self.cfg.target
                     else "; choose a speaker in the dashboard")

    async def stop_audio(self) -> None:
        async with self._lock:
            if self.forwarder:
                await self.forwarder.stop()
                self.forwarder = None
            if self.advertiser:
                await asyncio.to_thread(self.advertiser.stop)
                self.advertiser = None
            if self.receiver:
                await asyncio.to_thread(self.receiver.stop)
                self.receiver = None
            self.audio_running = False

    async def _resolve_target_ip(self) -> None:
        """Look up the speaker's address, so the AirPlay name is announced on the adapter that
        faces it (machines with VMs, WSL or Docker have several)."""
        target = self.cfg.target
        if not target or is_ip(target):
            self.target_ip = target
            return
        from playbridge.forwarder import resolve

        try:
            conf = await resolve(target, timeout=4)
            self.target_ip = str(conf.address)
        except Exception as err:
            log.info("could not look up %r yet (%s); announcing on %s", target, err, self.announce_ip())

    async def _start_advertiser(self) -> None:
        from playbridge.advertiser import Advertiser

        assert self.receiver is not None
        await self._resolve_target_ip()
        ip = self.announce_ip()
        try:
            self.advertiser = Advertiser(self.cfg.name, ip, self.receiver.port)
            await asyncio.to_thread(self.advertiser.start)
        except Exception as err:
            self.advertiser = None
            self.receiver_error = f"could not announce the AirPlay service on {ip}: {err}"
            log.error("%s", self.receiver_error)

    def announce_ip(self) -> str:
        if self.cfg.interface_ip:
            return self.cfg.interface_ip
        for ip in (self.cfg.target if is_ip(self.cfg.target) else "", self.target_ip):
            if ip:
                try:
                    return local_ip_towards(ip)
                except OSError:
                    pass
        return best_lan_ip()

    def _start_emulator(self) -> None:
        from playbridge.emulator import VirtualPowerAmp

        self.emulator_error = ""
        try:
            self.emulator = VirtualPowerAmp(
                self.home, name=self.cfg.name, mac=self.cfg.emulator_mac,
                firmware=self.cfg.emulator_firmware, on_action=self._on_app_action)
            self.emulator.device.info["volume"] = self.cfg.volume  # one volume, wherever it is set
            self.emulator.start()
        except OSError as err:
            self.emulator = None
            self.emulator_error = (f"UniFi Play emulator could not start ({err}). Is a real "
                                   "PowerAmp tool or another playbridge using UDP 10001 / TCP 8883?")
            log.error("%s", self.emulator_error)

    def _stop_emulator(self) -> None:
        if self.emulator:
            self.emulator.stop()
            self.emulator = None

    # --- volume, from any side ---

    def _on_app_action(self, action: str, body: dict, changed: dict) -> None:
        """Called on an emulator thread when the UniFi Play app changes something."""
        if "volume" in changed and self.loop:
            volume = int(changed["volume"])
            asyncio.run_coroutine_threadsafe(self._apply_volume(volume, from_app=True), self.loop)
        if action in ("stop",) and self.buffer is not None:
            self.buffer.clear()

    async def _apply_volume(self, volume: int, from_app: bool = False) -> None:
        volume = max(0, min(100, int(volume)))
        log.info("volume %d%%%s", volume, " (from the UniFi Play app)" if from_app else "")
        self.cfg = self.cfg.updated({"volume": volume})
        await asyncio.to_thread(self.cfg.save, self.config_path)
        if self.forwarder:
            await self.forwarder.set_volume(volume)
        if self.emulator and not from_app:
            await asyncio.to_thread(self.emulator.set_volume, volume)

    async def set_volume(self, volume: int) -> None:
        await self._apply_volume(volume)

    # --- settings ---

    async def update_settings(self, changes: dict) -> Config:
        new = self.cfg.updated(changes)  # raises ValueError
        changed = {k for k, v in new.to_dict().items() if self.cfg.to_dict()[k] != v}
        self.cfg = new
        await asyncio.to_thread(new.save, self.config_path)
        if not changed:
            return new
        log.info("settings changed: %s", ", ".join(sorted(changed)))
        if "volume" in changed:
            await self._apply_volume(new.volume)
        if self.buffer and "buffer_cap_ms" in changed:
            self.buffer.set_cap(new.buffer_cap_ms)
        if changed & EMULATOR_KEYS:
            self._stop_emulator()
            if new.emulator:
                self._start_emulator()
        if self.audio_running and changed & (RECEIVER_KEYS | {"raop_latency_ms"}):
            await self.stop_audio()
            await self.start_audio()
        elif self.forwarder:
            if "target" in changed:
                self.forwarder.retarget(new.target)
                if self.advertiser:
                    before = self.announce_ip()
                    self.target_ip = ""
                    await self._resolve_target_ip()
                    if self.announce_ip() != before:
                        await asyncio.to_thread(self.advertiser.stop)
                        self.advertiser = None
                        await self._start_advertiser()
            if "idle_disconnect_s" in changed:
                self.forwarder.idle_disconnect_s = new.idle_disconnect_s
        elif not self.audio_running and "target" in changed and new.target and new.autostart:
            await self.start_audio()
        return new

    # --- status ---

    def status(self) -> dict:
        return {
            "uptime_s": round(time.time() - self.started),
            "audio_running": self.audio_running,
            "announce_ip": self.announce_ip(),
            "receiver": self.receiver.status() if self.receiver else None,
            "receiver_error": self.receiver_error,
            "advertiser": bool(self.advertiser),
            "forwarder": self.forwarder.status() if self.forwarder else None,
            "emulator": self.emulator.status() if self.emulator else None,
            "emulator_error": self.emulator_error,
            "config": self.cfg.to_dict(),
        }
