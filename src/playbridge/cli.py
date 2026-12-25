"""Command line: `playbridge` (run), `playbridge scan`, `playbridge doctor`, ..."""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
import time
import webbrowser

from playbridge import __version__
from playbridge.config import Config
from playbridge.paths import ensure_home

DISCLAIMER = ("playbridge is not affiliated with or endorsed by Ubiquiti Inc. or Apple Inc. "
              "UniFi is a trademark of Ubiquiti Inc.; AirPlay and HomePod are trademarks of Apple Inc.")


def setup_logging(home, verbose: bool, ring=None) -> str:
    logs = home / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    path = logs / time.strftime("playbridge-%Y%m%d-%H%M%S.log")
    fmt = logging.Formatter("%(asctime)s %(levelname)-7s %(name)s: %(message)s", "%H:%M:%S")
    root = logging.getLogger()
    root.setLevel(logging.DEBUG)
    console = logging.StreamHandler(sys.stdout)
    console.setLevel(logging.DEBUG if verbose else logging.INFO)
    console.setFormatter(fmt)
    file = logging.FileHandler(path, encoding="utf-8")
    file.setLevel(logging.DEBUG)
    file.setFormatter(fmt)
    for handler in (console, file) + ((ring,) if ring else ()):
        root.addHandler(handler)
    for noisy in ("pyatv", "zeroconf", "aiohttp.access", "asyncio"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _prune_logs(logs)
    return str(path)


def _prune_logs(folder, keep: int = 20) -> None:
    old = sorted(folder.glob("*.log"))[:-keep]
    for path in old:
        try:
            path.unlink()
        except OSError:
            pass


def _load(home):
    path = home / "config.json"
    return Config.load(path), path


# --- commands --------------------------------------------------------------------------------


def cmd_run(args) -> int:
    from playbridge.bridge import Bridge, RingLog

    home = ensure_home()
    ring = RingLog()
    log_path = setup_logging(home, args.verbose, ring)
    cfg, cfg_path = _load(home)
    overrides = {k: v for k, v in (("target", args.target), ("name", args.name),
                                   ("web_host", args.host), ("web_port", args.port)) if v}
    if args.no_emulator:
        overrides["emulator"] = False
    if overrides:
        cfg = cfg.updated(overrides)
    cfg.save(cfg_path)
    log = logging.getLogger("playbridge")
    log.info("playbridge %s; settings %s; log %s", __version__, cfg_path, log_path)
    log.info("%s", DISCLAIMER)
    if sys.platform == "win32" and hasattr(signal, "SIGBREAK"):
        # Ctrl+Break (and service managers) should stop cleanly, like Ctrl+C.
        signal.signal(signal.SIGBREAK, signal.default_int_handler)
    try:
        asyncio.run(_serve(Bridge(cfg, home, cfg_path, ring), open_browser=not args.no_browser))
    except KeyboardInterrupt:
        pass
    return 0


async def _serve(bridge, open_browser: bool) -> None:
    from aiohttp import web

    from playbridge.web import make_app

    log = logging.getLogger("playbridge")
    cfg = bridge.cfg
    runner = web.AppRunner(make_app(bridge), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, cfg.web_host, cfg.web_port)
    try:
        await site.start()
    except OSError as err:
        log.error("dashboard could not listen on %s:%d (%s); is playbridge already running?",
                  cfg.web_host, cfg.web_port, err)
        await runner.cleanup()
        return
    shown_host = "127.0.0.1" if cfg.web_host in ("0.0.0.0", "") else cfg.web_host
    url = f"http://{shown_host}:{cfg.web_port}/"
    log.info("dashboard: %s", url)
    if cfg.web_host not in ("127.0.0.1", "localhost", "::1"):
        log.warning("the dashboard has no login and is reachable from %s", cfg.web_host)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass  # Windows: Ctrl+C arrives as KeyboardInterrupt instead
    try:
        await bridge.start()
        if open_browser:
            loop.call_later(1.0, webbrowser.open, url)
        if sys.platform == "win32":
            while not stop.is_set():  # wake regularly so Ctrl+C is noticed on Windows
                await asyncio.sleep(0.5)
        else:
            await stop.wait()
    finally:
        log.info("stopping")
        await bridge.stop()
        await runner.cleanup()


def cmd_scan(args) -> int:
    from playbridge.forwarder import scan_speakers

    speakers = asyncio.run(scan_speakers(timeout=args.timeout))
    if not speakers:
        print("No AirPlay speakers found.")
        return 1
    width = max(len(s["name"]) for s in speakers)
    for s in speakers:
        print(f"{s['name']:<{width}}  {s['address']:<15}  {s['model'] or '-'}")
    print('\nUse one with:  playbridge --target "<name or address>"')
    return 0


def cmd_doctor(args) -> int:
    from playbridge.doctor import format_checks, run_checks

    home = ensure_home()
    cfg, _ = _load(home)
    checks = run_checks(cfg, home)
    print(format_checks(checks))
    return 1 if any(c["state"] == "fail" for c in checks) else 0


def cmd_firewall(args) -> int:
    from playbridge.doctor import firewall_commands

    home = ensure_home()
    cfg, _ = _load(home)
    print(firewall_commands(cfg, home))
    return 0


def cmd_config(args) -> int:
    home = ensure_home()
    cfg, path = _load(home)
    if args.set:
        changes = {}
        for item in args.set:
            key, sep, value = item.partition("=")
            if not sep:
                print(f"expected key=value, got {item!r}", file=sys.stderr)
                return 2
            changes[key.strip()] = value
        try:
            cfg = cfg.updated(changes)
        except ValueError as err:
            print(err, file=sys.stderr)
            return 2
        cfg.save(path)
    print(f"# {path}")
    for key, value in cfg.to_dict().items():
        print(f"{key} = {value!r}")
    return 0


def cmd_emulator(args) -> int:
    """Only the UniFi Play side, for testing adoption without audio."""
    from playbridge.emulator import VirtualPowerAmp

    home = ensure_home()
    setup_logging(home, args.verbose)
    cfg, _ = _load(home)
    amp = VirtualPowerAmp(home, name=cfg.name, mac=cfg.emulator_mac,
                          firmware=args.firmware or cfg.emulator_firmware)
    if args.reset:
        amp.reset()
    amp.start()
    print("Emulator running; open the UniFi Play app. Ctrl+C to stop.")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    amp.stop()
    print(amp.progress.summary())
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="playbridge",
        description="A virtual UniFi PowerAmp that plays AirPlay audio through speakers you "
                    "already own. Run without a command to start it and open the dashboard.",
        epilog=DISCLAIMER)
    parser.add_argument("--version", action="version", version=f"playbridge {__version__}")
    sub = parser.add_subparsers(dest="command")

    def run_options(p):
        p.add_argument("--target", help="AirPlay speaker to play on (name or IP); saved")
        p.add_argument("--name", help="AirPlay name the iPhone shows; saved")
        p.add_argument("--host", help="dashboard address (default 127.0.0.1); saved")
        p.add_argument("--port", type=int, help="dashboard port (default 8790); saved")
        p.add_argument("--no-emulator", action="store_true", help="AirPlay bridge only; saved")
        p.add_argument("--no-browser", action="store_true", help="don't open the dashboard")
        p.add_argument("-v", "--verbose", action="store_true", help="debug output")

    run_options(parser)
    run_options(sub.add_parser("run", help="start playbridge (the default)"))
    p = sub.add_parser("scan", help="list AirPlay speakers on the network")
    p.add_argument("--timeout", type=int, default=5)
    sub.add_parser("doctor", help="check the setup and print fixes")
    sub.add_parser("firewall", help="print the firewall commands for this system")
    p = sub.add_parser("config", help="show settings, or change them with --set key=value")
    p.add_argument("--set", action="append", metavar="KEY=VALUE")
    p = sub.add_parser("emulator", help="run only the UniFi Play emulator (no audio)")
    p.add_argument("--firmware", help="firmware version to report")
    p.add_argument("--reset", action="store_true", help="forget the adoption first")
    p.add_argument("-v", "--verbose", action="store_true")

    args = parser.parse_args(argv)
    commands = {None: cmd_run, "run": cmd_run, "scan": cmd_scan, "doctor": cmd_doctor,
                "firewall": cmd_firewall, "config": cmd_config, "emulator": cmd_emulator}
    try:
        sys.exit(commands[args.command](args))
    except ValueError as err:
        parser.error(str(err))
