"""Tests for the dashboard API, with the audio parts left stopped."""

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from playbridge.bridge import Bridge, RingLog
from playbridge.config import Config
from playbridge.web import make_app

HDR = {"X-Playbridge": "1"}


def run(coro):
    return asyncio.run(coro)


async def _client(tmp_path):
    cfg = Config().updated({"emulator": False, "autostart": False})
    bridge = Bridge(cfg, tmp_path, tmp_path / "config.json", RingLog())
    await bridge.start()
    client = TestClient(TestServer(make_app(bridge)))
    await client.start_server()
    return client, bridge


def test_status_and_page(tmp_path):
    async def go():
        client, bridge = await _client(tmp_path)
        try:
            r = await client.get("/api/status")
            data = await r.json()
            assert r.status == 200 and data["audio_running"] is False
            assert data["config"]["name"] == "PowerAmp"
            page = await client.get("/")
            assert "playbridge" in await page.text()
            assert page.headers["X-Frame-Options"] == "DENY"
        finally:
            await client.close()
            await bridge.stop()
    run(go())


def test_posts_need_the_custom_header(tmp_path):
    async def go():
        client, bridge = await _client(tmp_path)
        try:
            r = await client.post("/api/settings", json={"volume": 10})
            assert r.status == 403
            r = await client.post("/api/settings", json={"volume": 10}, headers=HDR)
            assert r.status == 200 and (await r.json())["config"]["volume"] == 10
            assert Config.load(tmp_path / "config.json").volume == 10
        finally:
            await client.close()
            await bridge.stop()
    run(go())


def test_bad_settings_are_reported(tmp_path):
    async def go():
        client, bridge = await _client(tmp_path)
        try:
            r = await client.post("/api/settings", json={"sps_latency_offset": -5}, headers=HDR)
            assert r.status == 400 and "latency budget" in (await r.json())["error"]
            r = await client.post("/api/volume", json={"volume": "loud"}, headers=HDR)
            assert r.status == 400
        finally:
            await client.close()
            await bridge.stop()
    run(go())


def test_dns_rebinding_host_is_refused(tmp_path):
    async def go():
        client, bridge = await _client(tmp_path)
        try:
            r = await client.get("/api/status", headers={"Host": "evil.example:8790"})
            assert r.status == 403
        finally:
            await client.close()
            await bridge.stop()
    run(go())


def test_ring_log_since():
    import logging

    ring = RingLog(size=3)
    logger = logging.getLogger("playbridge.test")
    logger.addHandler(ring)
    logger.setLevel(logging.INFO)
    try:
        for n in range(5):
            logger.info("m%d", n)
    finally:
        logger.removeHandler(ring)
    assert [r["msg"] for r in ring.since(0)] == ["m2", "m3", "m4"]
    assert [r["msg"] for r in ring.since(4)] == ["m4"]
