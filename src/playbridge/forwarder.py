"""The sender: streams the received PCM to an AirPlay speaker (HomePod, AirPort, Apple TV, ...).

pyatv does the AirPlay sending. Its stream_file() normally decodes a file through miniaudio,
which cannot read a live raw stream, so two small pyatv internals are patched (pyatv 0.18):

* raop.open_source is wrapped so a PcmSource is handed straight to the sender;
* StreamContext.reset is wrapped so the send-side latency can be set (pyatv's fixed default
  of about 1.5 s is also the floor a HomePod stereo pair accepts, so it stays the default).

The speaker is held only while audio flows: after idle_disconnect_s without audio the stream
ends and the speaker is free for other use; the next audio reconnects (about a second).
"""

from __future__ import annotations

import array
import asyncio
import logging
import sys
import time

from playbridge.netutil import is_ip
from playbridge.receiver import FRAME, RATE, PcmBuffer

log = logging.getLogger("playbridge.forwarder")

_patched = False
_latency_frames: int | None = None


def set_send_latency(ms: int) -> None:
    global _latency_frames
    _latency_frames = int(ms / 1000 * RATE)


def install_pyatv_patches() -> None:
    global _patched
    if _patched:
        return
    import pyatv.protocols.raop as raop
    from pyatv.protocols.raop.protocols import StreamContext

    original_open = raop.open_source

    async def open_source(source, *args, **kwargs):
        if isinstance(source, PcmSource):
            return source
        return await original_open(source, *args, **kwargs)

    original_reset = StreamContext.reset

    def reset(self):
        original_reset(self)
        if _latency_frames is not None:
            self.latency = _latency_frames

    raop.open_source = open_source
    StreamContext.reset = reset
    _patched = True


def _source_base():
    from pyatv.protocols.raop.audio_source import AudioSource

    return AudioSource


def le_to_be(data: bytes) -> bytes:
    """AirPlay carries big-endian 16-bit samples; shairport writes little-endian."""
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder == "little":
        samples.byteswap()
    return samples.tobytes()


def make_pcm_source(buffer: PcmBuffer, idle_limit_s: float, stopping: asyncio.Event):
    """An AudioSource that reads the PcmBuffer, filling gaps with silence. It ends (returns
    b"") once no audio has arrived for idle_limit_s (0 = never) or when stopping is set."""
    AudioSource = _source_base()
    from pyatv.support.metadata import EMPTY_METADATA

    class _PcmSource(PcmSource, AudioSource):
        @property
        def sample_rate(self) -> int:
            return RATE

        @property
        def channels(self) -> int:
            return 2

        @property
        def sample_size(self) -> int:
            return 2

        @property
        def duration(self) -> int:
            return 0

        async def get_metadata(self):
            return EMPTY_METADATA

        async def readframes(self, nframes: int) -> bytes:
            if stopping.is_set() or (idle_limit_s and buffer.idle_for() > idle_limit_s):
                return b""
            want = nframes * FRAME
            data = buffer.read(want)
            if len(data) < want:
                data += bytes(want - len(data))
            return le_to_be(data)

        async def close(self) -> None:
            pass

    return _PcmSource()


class PcmSource:
    """Marker base so the open_source patch can recognise our sources."""


# --- finding speakers ------------------------------------------------------------------------


def _describe(conf) -> dict:
    from pyatv.const import Protocol

    services = sorted(s.protocol.name for s in conf.services)
    try:
        model = conf.device_info.model_str
    except Exception:
        model = ""
    return {
        "name": conf.name, "address": str(conf.address), "identifier": conf.identifier,
        "model": model, "services": services,
        "airplay": any(s.protocol in (Protocol.RAOP, Protocol.AirPlay) for s in conf.services),
    }


async def scan_speakers(timeout: float = 5, hosts: list[str] | None = None) -> list[dict]:
    import pyatv

    loop = asyncio.get_running_loop()
    found = await pyatv.scan(loop, timeout=int(timeout), hosts=hosts)
    speakers = [_describe(c) for c in found]
    return sorted((s for s in speakers if s["airplay"]), key=lambda s: s["name"].lower())


async def resolve(target: str, cached_ip: str | None = None, timeout: float = 5):
    """Find the pyatv config for target (an IP, a device name or a pyatv identifier)."""
    import pyatv
    from pyatv.const import Protocol

    loop = asyncio.get_running_loop()
    if not target:
        raise LookupError("no speaker chosen yet; pick one in the dashboard or set 'target'")

    def usable(conf) -> bool:
        return conf.get_service(Protocol.RAOP) is not None

    for host in [h for h in (target if is_ip(target) else None, cached_ip) if h]:
        confs = [c for c in await pyatv.scan(loop, hosts=[host], timeout=int(min(timeout, 4)))
                 if usable(c)]
        if confs:
            return confs[0]
    if is_ip(target):
        raise LookupError(f"no AirPlay speaker answered at {target}")
    wanted = target.strip().lower()
    for conf in await pyatv.scan(loop, timeout=int(timeout)):
        if not usable(conf):
            continue
        ids = {i.lower() for i in conf.all_identifiers}
        if conf.name.strip().lower() == wanted or wanted in ids:
            return conf
    raise LookupError(f"no AirPlay speaker named {target!r} found on the network")


def audio_only(conf):
    """Disable every service but RAOP on a pyatv config.

    pyatv.connect sets up every service a device advertises, whatever protocol is asked for.
    On a HomePod that includes Companion and the AirPlay remote-control tunnel, which playbridge
    doesn't use; when the HomePod refuses one of them the whole connection fails.
    """
    from pyatv.const import Protocol

    for service in conf.services:
        if service.protocol != Protocol.RAOP:
            service.enabled = False
    return conf


# --- the forwarding loop ---------------------------------------------------------------------


class Forwarder:
    def __init__(self, buffer: PcmBuffer, target: str, volume: int, raop_latency_ms: int,
                 idle_disconnect_s: int, cached_ip: str | None = None) -> None:
        self.buffer = buffer
        self.target = target
        self.volume = volume
        self.idle_disconnect_s = idle_disconnect_s
        set_send_latency(raop_latency_ms)
        self.state = "idle"           # idle | waiting | connecting | streaming | error
        self.speaker = ""             # name of the connected speaker
        self.last_error = ""
        self.streaming_since = 0.0
        self._cached_ip: str | None = cached_ip or None
        self._warm_task: asyncio.Task | None = None
        self._warmed_for: str | None = None
        self._atv = None
        self._stopping = asyncio.Event()
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        install_pyatv_patches()
        self._stopping.clear()
        self._task = asyncio.get_running_loop().create_task(self._run(), name="forwarder")

    async def stop(self) -> None:
        self._stopping.set()
        if self._warm_task and not self._warm_task.done():
            self._warm_task.cancel()
        if self._task:
            try:
                await asyncio.wait_for(self._task, 10)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                self._task.cancel()
            except Exception:
                pass
        self.state = "idle"

    def retarget(self, target: str) -> None:
        if target != self.target:
            self.target, self._cached_ip, self._warmed_for = target, None, None

    async def set_volume(self, volume: int) -> None:
        self.volume = max(0, min(100, int(volume)))
        atv = self._atv
        if atv is not None:
            try:
                await atv.audio.set_volume(float(self.volume))
            except Exception as err:
                log.warning("could not set speaker volume: %s", err)

    def _warm_up(self) -> None:
        """Look the speaker up in the background while there's no audio, so the first play
        doesn't wait for a network scan (a scan by name takes the full scan timeout)."""
        target = self.target
        if not target or self._cached_ip or self._warmed_for == target:
            return
        if self._warm_task and not self._warm_task.done():
            return
        self._warmed_for = target

        async def warm() -> None:
            try:
                conf = await resolve(target)
            except Exception as err:
                log.debug("could not look up %r ahead of time: %s", target, err)
                return
            if self.target == target:
                self._cached_ip = str(conf.address)
                log.info("found %s at %s", conf.name, conf.address)

        self._warm_task = asyncio.get_running_loop().create_task(warm(), name="forwarder-warm")

    async def _wait_for_audio(self) -> bool:
        self.state = "waiting"
        self._warm_up()
        while not self._stopping.is_set():
            if self.buffer.idle_for() < 0.5:
                return True
            try:
                await asyncio.wait_for(self._stopping.wait(), 0.2)
            except asyncio.TimeoutError:
                pass
        return False

    async def _run(self) -> None:
        import pyatv
        from pyatv.interface import MediaMetadata

        backoff = 1.0
        while await self._wait_for_audio():
            loop = asyncio.get_running_loop()
            self.state = "connecting"
            try:
                if self._warm_task and not self._warm_task.done():
                    await asyncio.shield(self._warm_task)  # a lookup is already under way
                conf = await resolve(self.target, self._cached_ip)
                self._cached_ip = str(conf.address)
                atv = await pyatv.connect(audio_only(conf), loop)
            except Exception as err:
                self._fail(f"could not reach speaker: {err}")
                if await self._sleep(backoff):
                    return
                backoff = min(backoff * 2, 30)
                continue
            self._atv, self.speaker = atv, conf.name
            try:
                try:
                    await atv.audio.set_volume(float(self.volume))
                except Exception as err:
                    log.debug("volume before streaming failed (%s); pyatv retries later", err)
                self.buffer.clear()  # start from "now", not from audio queued while connecting
                self.state, self.streaming_since, self.last_error = "streaming", time.time(), ""
                log.info("streaming to %s (%s)", conf.name, conf.address)
                source = make_pcm_source(self.buffer, self.idle_disconnect_s, self._stopping)
                await atv.stream.stream_file(
                    source, metadata=MediaMetadata(title="AirPlay", artist="playbridge"))
                log.info("released %s after %ss without audio", conf.name, self.idle_disconnect_s)
                backoff = 1.0
            except Exception as err:
                self._fail(f"stream to {conf.name} failed: {err}")
                if await self._sleep(backoff):
                    return
                backoff = min(backoff * 2, 30)
            finally:
                self._atv = None
                self.streaming_since = 0.0
                closing = atv.close()
                if closing:
                    await asyncio.gather(*closing, return_exceptions=True)
        self.state = "idle"

    def _fail(self, message: str) -> None:
        self.state, self.last_error = "error", message
        log.warning("%s", message)

    async def _sleep(self, seconds: float) -> bool:
        """Wait, returning True if stop was requested meanwhile."""
        try:
            await asyncio.wait_for(self._stopping.wait(), seconds)
            return True
        except asyncio.TimeoutError:
            return False

    def status(self) -> dict:
        return {
            "state": self.state, "target": self.target, "speaker": self.speaker,
            "volume": self.volume, "last_error": self.last_error,
            "streaming_for_s": round(time.time() - self.streaming_since) if self.streaming_since else 0,
            "buffer_ms": round(self.buffer.depth_ms), "dropped_s": round(self.buffer.dropped / RATE / FRAME, 1),
        }
