"""Tests for settings, the PCM buffer, the receiver's shairport handling and the advertiser."""

import hashlib
import json
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from playbridge import receiver
from playbridge.advertiser import RAOP_TXT, device_id, service_info
from playbridge.config import Config
from playbridge.forwarder import le_to_be
from playbridge.netutil import is_ip, pick_port, port_free
from playbridge.paths import home_dir
from playbridge.receiver import FRAME, PcmBuffer, ShairportInfo, write_config

# --- settings ---


def test_defaults_are_valid_and_match_the_tuned_values():
    cfg = Config()
    cfg.validate()
    assert (cfg.sps_latency_offset, cfg.sps_buffer, cfg.raop_latency_ms, cfg.buffer_cap_ms) == (
        -1.0, 0.3, 1500, 250)
    assert cfg.latency_budget == pytest.approx(0.7)


@pytest.mark.parametrize("changes", [
    {"sps_latency_offset": -1.9},          # budget 2.0 - 1.9 - 0.3 < 0.2: shairport goes silent
    {"volume": 101},
    {"name": "  "},
    {"advertise": "carrier-pigeon"},
    {"emulator_mac": "nothex"},
    {"airplay_port": 0},
    {"bogus": 1},
])
def test_invalid_settings_are_refused(changes):
    with pytest.raises(ValueError):
        Config().updated(changes)


def test_values_from_forms_are_coerced():
    cfg = Config().updated({"volume": "42", "autostart": "false", "sps_buffer": "0.25"})
    assert (cfg.volume, cfg.autostart, cfg.sps_buffer) == (42, False, 0.25)


def test_save_and_load(tmp_path):
    path = tmp_path / "config.json"
    Config().updated({"target": "Den", "volume": 33}).save(path)
    loaded = Config.load(path)
    assert (loaded.target, loaded.volume) == ("Den", 33)


def test_bad_or_unknown_saved_settings_fall_back(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"volume": 20, "from_the_future": True}))
    assert Config.load(path).volume == 20
    path.write_text(json.dumps({"volume": 500}))
    assert Config.load(path).volume == Config().volume
    path.write_text("{not json")
    assert Config.load(path) == Config()


def test_home_override(monkeypatch, tmp_path):
    monkeypatch.setenv("PLAYBRIDGE_HOME", str(tmp_path / "x"))
    assert home_dir() == tmp_path / "x"


# --- PCM buffer and sample format ---


def test_buffer_keeps_only_the_newest_audio():
    buf = PcmBuffer(cap_ms=10)               # 441 frames
    assert buf.cap == 441 * FRAME
    buf.write(bytes(range(256)) * 10)        # 2560 bytes = 640 frames
    assert buf.dropped == 2560 - buf.cap
    data = buf.read(10_000)
    assert len(data) == buf.cap
    assert data == (bytes(range(256)) * 10)[-buf.cap:]


def test_buffer_reads_whole_frames_only():
    buf = PcmBuffer()
    buf.write(b"\x01\x02\x03\x04\x05\x06")
    assert buf.read(5) == b"\x01\x02\x03\x04"
    assert buf.read(100) == b""              # the half frame waits for the rest
    buf.write(b"\x07\x08")
    assert buf.read(100) == b"\x05\x06\x07\x08"


def test_buffer_cap_drops_whole_frames():
    buf = PcmBuffer(cap_ms=10)
    buf.write(bytes(buf.cap + 2))
    assert buf.dropped % FRAME == 0


def test_little_to_big_endian():
    assert le_to_be(b"\x01\x02\x03\x04") == b"\x02\x01\x04\x03"


# --- shairport-sync handling ---


def test_probe_parses_version_and_features(monkeypatch):
    def fake_run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, "3.3.9-OpenSSL-tinysvcmdns-stdout-sysconfdir:/etc\n", "")
    monkeypatch.setattr(receiver.subprocess, "run", fake_run)
    info = receiver.probe(Path("shairport-sync"))
    assert info.version == "3.3.9"
    assert info.outputs == ["stdout"] and info.mdns == ["tinysvcmdns"] and not info.airplay2


def test_probe_recognises_airplay2_pipe_builds(monkeypatch):
    line = "4.3.4-AirPlay2-smi10-OpenSSL-Avahi-ALSA-pipe-soxr-metadata-sysconfdir:/etc\n"
    monkeypatch.setattr(receiver.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 0, line, ""))
    info = receiver.probe(Path("shairport-sync"))
    assert info.airplay2 and info.outputs == ["pipe"] and info.mdns == ["avahi"]


def test_probe_rejects_garbage(monkeypatch):
    monkeypatch.setattr(receiver.subprocess, "run",
                        lambda cmd, **kw: subprocess.CompletedProcess(cmd, 1, "", "oops"))
    with pytest.raises(receiver.ReceiverError):
        receiver.probe(Path("shairport-sync"))


def test_shairport_config(tmp_path):
    path = tmp_path / "s.conf"
    write_config(path, Config().updated({"name": 'Den "Amp"'}), "pipe", tmp_path / "a.pcm")
    text = path.read_text()
    assert 'name = "Den \\"Amp\\"";' in text
    assert "audio_backend_latency_offset_in_seconds = -1.000;" in text
    assert "audio_backend_buffer_desired_length_in_seconds = 0.300;" in text
    assert 'output_backend = "pipe";' in text and "pipe = {" in text


def test_receiver_needs_an_audio_backend(tmp_path):
    info = ShairportInfo(path=Path("x"), version="3.3.9", features=["OpenSSL", "ALSA"])
    with pytest.raises(receiver.ReceiverError, match="stdout"):
        receiver.Receiver(Config(), tmp_path, PcmBuffer(), info=info, port=5999)


def test_receiver_command_and_advertiser_choice(tmp_path):
    info = ShairportInfo(path=Path("/bin/shairport-sync"), version="4.3", features=["Avahi", "stdout"])
    rx = receiver.Receiver(Config().updated({"name": "Den"}), tmp_path, PcmBuffer(), info=info, port=5123)
    cmd = rx.command()
    assert cmd[cmd.index("-o") + 1] == "stdout"
    assert cmd[cmd.index("-a") + 1] == "Den" and cmd[cmd.index("-p") + 1] == "5123"
    assert rx.needs_python_advertiser is (sys.platform == "win32")
    rx.cfg = rx.cfg.updated({"advertise": "shairport"})
    assert rx.needs_python_advertiser is False


def test_find_shairport_explains_how_to_install(monkeypatch, tmp_path):
    monkeypatch.setattr(receiver, "COMMON_LOCATIONS", ())
    monkeypatch.setattr(receiver.shutil, "which", lambda name: None)
    monkeypatch.setattr(receiver, "install_bundled", lambda home: None)
    with pytest.raises(receiver.ReceiverError, match="shairport-sync was not found"):
        receiver.find_shairport(Config(), tmp_path)


# --- advertiser ---


def test_device_id_matches_shairport_windows_build():
    # Verified against the bundled build: service name "PowerAmp" -> hw_addr 58:79:75:65:67:32.
    assert device_id("PowerAmp") == "587975656732"
    assert device_id("Den") == hashlib.md5(b"Den").hexdigest()[:12].upper()


def test_service_info():
    info = service_info("PowerAmp", "192.0.2.10", 5000)
    assert info.name == "587975656732@PowerAmp._raop._tcp.local."
    assert info.port == 5000 and info.server == "587975656732.local."
    assert info.properties[b"am"] == b"ShairportSync" and len(info.properties) == len(RAOP_TXT)


# --- network helpers ---


def test_pick_port_skips_a_busy_port():
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))
        s.listen()
        busy = s.getsockname()[1]
        assert not port_free(busy)
        assert pick_port(busy, fallback_start=busy + 1) != busy


def test_is_ip():
    assert is_ip("192.0.2.5") and is_ip("::1") and not is_ip("Den")


def test_best_lan_ip_prefers_the_home_network(monkeypatch):
    from playbridge import netutil

    monkeypatch.setattr(netutil, "default_ip", lambda: "172.20.0.10")
    monkeypatch.setattr(netutil, "lan_addresses", lambda: [
        {"ip": "172.20.0.10", "adapter": "vEthernet"}, {"ip": "192.0.2.7", "adapter": "x"},
        {"ip": "192.168.50.2", "adapter": "Ethernet"}, {"ip": "10.0.0.4", "adapter": "Wi-Fi"}])
    assert netutil.best_lan_ip() == "192.168.50.2"
    monkeypatch.setattr(netutil, "lan_addresses", lambda: [])
    assert netutil.best_lan_ip() == "172.20.0.10"


# --- forwarder: connecting and finding the speaker -------------------------------------------


def test_audio_only_disables_everything_but_raop():
    from types import SimpleNamespace

    from pyatv.const import Protocol

    from playbridge.forwarder import audio_only

    services = [SimpleNamespace(protocol=p, enabled=True)
                for p in (Protocol.Companion, Protocol.AirPlay, Protocol.RAOP)]
    conf = SimpleNamespace(services=services)
    assert audio_only(conf) is conf
    assert {s.protocol: s.enabled for s in services} == {
        Protocol.Companion: False, Protocol.AirPlay: False, Protocol.RAOP: True}


def _forwarder(target="Den", cached_ip=None):
    from playbridge.forwarder import Forwarder

    return Forwarder(PcmBuffer(cap_ms=250), target, 50, 1500, 30, cached_ip=cached_ip)


def test_warm_up_caches_the_speaker_address(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from playbridge import forwarder

    calls = []

    async def fake_resolve(target, cached_ip=None, timeout=5):
        calls.append(target)
        return SimpleNamespace(name=target, address="192.0.2.9")

    monkeypatch.setattr(forwarder, "resolve", fake_resolve)

    async def run():
        fwd = _forwarder()
        fwd._warm_up()
        await fwd._warm_task
        fwd._warm_up()              # already known: no second lookup
        assert fwd._warm_task.done()
        return fwd

    fwd = asyncio.run(run())
    assert fwd._cached_ip == "192.0.2.9" and calls == ["Den"]

    fwd.retarget("Office")          # a new speaker forgets the old address
    assert fwd._cached_ip is None and fwd._warmed_for is None


def test_warm_up_skipped_when_address_given(monkeypatch):
    import asyncio

    from playbridge import forwarder

    async def fail(*a, **k):
        raise AssertionError("should not scan")

    monkeypatch.setattr(forwarder, "resolve", fail)

    async def run():
        fwd = _forwarder(cached_ip="192.0.2.9")
        fwd._warm_up()
        return fwd

    fwd = asyncio.run(run())
    assert fwd._warm_task is None and fwd._cached_ip == "192.0.2.9"


def test_srptools_is_pinned_below_2():
    text = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert '"srptools>=1.0,<2"' in text
