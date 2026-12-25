# playbridge

A virtual **UniFi PowerAmp** in software. The UniFi Play app adopts it like a real amplifier, and
AirPlay audio sent to it plays on an **AirPlay speaker you already own**: a HomePod, a HomePod stereo
pair, an AirPort Express, an Apple TV, or any other AirPlay receiver. The Play app's volume slider
controls that speaker.

```
 iPhone ──AirPlay──▶  playbridge  ──AirPlay──▶  HomePod / AirPlay speaker
 UniFi Play app ◀──MQTT/TLS──▶  (virtual PowerAmp)
```

Runs on **Windows, macOS and Linux** (including a Raspberry Pi), with a local web dashboard.

> **Not affiliated with or endorsed by Ubiquiti Inc. or Apple Inc.** UniFi is a trademark of
> Ubiquiti Inc.; AirPlay and HomePod are trademarks of Apple Inc. playbridge uses no Ubiquiti
> firmware, certificates or keys: it generates its own self-signed certificate on first run.

## What works, and what doesn't

- ✅ The iPhone sees it in the AirPlay menu and plays to it (classic AirPlay, via
  [shairport-sync](https://github.com/mikebrady/shairport-sync)).
- ✅ Audio is re-sent to one AirPlay speaker or stereo pair (via [pyatv](https://pyatv.dev)).
- ✅ The UniFi Play app discovers it, completes setup, keeps it adopted across restarts, and its
  volume slider sets the speaker volume.
- ⚠️ Latency: about 2 s from play to sound, 2–3 s for pause and volume. Audio goes through two
  AirPlay hops, and a HomePod stereo pair will not accept less than about 1.5 s on the second.
- ⚠️ Setup in the Play app works by reporting firmware **1.0.40** (the app's legacy adoption path).
  Newer firmware versions require Ubiquiti's own certificates, which playbridge does not use.
- ❌ No AirPlay 2 multi-room, Spotify Connect, zones, EQ, line-in or amplifier hardware.

The full side-by-side list is in [docs/feature-comparison.md](docs/feature-comparison.md).

## Install

Python 3.10 or newer, on an always-on computer on the same network (and VLAN) as your iPhone and
speaker.

### Windows

The Windows wheel bundles a build of shairport-sync, so nothing else is needed. Download
`playbridge-<version>-py3-none-win_amd64.whl` from the
[releases page](https://github.com/dmang-dev/playbridge/releases), then:

```powershell
py -m pip install .\playbridge-0.1.0-py3-none-win_amd64.whl
playbridge
```

The first time, Windows Firewall asks whether to allow `shairport-sync.exe` and Python on private
networks: allow both. To add the rules ahead of time (from an administrator PowerShell), run
`playbridge firewall` and paste what it prints.

### macOS

```sh
brew install shairport-sync
python3 -m pip install playbridge-0.1.0-py3-none-any.whl
playbridge
```

macOS's own **AirPlay Receiver** uses port 5000; playbridge then picks the next free port from 5100
automatically. Turning it off (System Settings > General > AirDrop & Handoff) is not required.

### Linux / Raspberry Pi

```sh
sudo apt install shairport-sync        # or dnf / pacman
sudo systemctl disable --now shairport-sync   # the distribution's own receiver, if it started
python3 -m pip install playbridge-0.1.0-py3-none-any.whl
playbridge --no-browser --host 0.0.0.0
```

playbridge runs shairport-sync itself, as your user. Builds with the `stdout` audio backend are
used directly; builds with only the `pipe` backend work through a named pipe. AirPlay 2 builds of
shairport-sync also work, but need the `nqptp` service running.

## Use

```sh
playbridge                 # start, and open the dashboard at http://127.0.0.1:8790/
playbridge scan            # list AirPlay speakers on the network
playbridge --target "Living Room"   # choose the speaker (name or IP), remembered
playbridge doctor          # check the setup and print fixes
playbridge config --set volume=50 # change a setting from the command line
playbridge emulator        # only the UniFi Play side, without audio
```

1. Start playbridge and choose your speaker in the dashboard (**Scan**, then pick it).
2. On the iPhone, open Control Center > AirPlay and choose **PowerAmp** (the name is a setting).
3. Optional: open the UniFi Play app, let it find the new PowerAmp, and run through setup. Check
   that Settings > Privacy & Security > Local Network allows UniFi Play.

After 30 seconds without audio, playbridge lets go of the speaker so other devices can use it; the
next song reconnects on its own, which adds about a second.

### Settings

Settings are saved in `config.json` in the playbridge folder: `%LOCALAPPDATA%\playbridge` on
Windows, `~/Library/Application Support/playbridge` on macOS, `~/.config/playbridge` on Linux
(override with `PLAYBRIDGE_HOME`). The dashboard edits the same file. The latency defaults were
tuned on a HomePod mini stereo pair:

| Setting | Default | Notes |
|---|---|---|
| `sps_latency_offset` | -1.0 s | shairport-sync's receive latency is 2.0 s + offset − buffer. It must stay above 0.2 s or shairport plays nothing. |
| `sps_buffer` | 0.3 s | shairport's output buffer |
| `raop_latency_ms` | 1500 | send-side latency. A HomePod stereo pair goes silent below about 1.2 s; a single speaker may accept less. |
| `buffer_cap_ms` | 250 | audio older than this is dropped between receiver and sender, so pause and volume stay responsive |
| `idle_disconnect_s` | 30 | release the speaker after this long without audio; 0 keeps it |

## Ports

| Port | Used by |
|---|---|
| TCP 5000 (or 5100+), UDP 6001–6011 | AirPlay receiver (shairport-sync) |
| UDP 5353 | mDNS (the AirPlay name) |
| UDP 10001, TCP 8883 | UniFi Play discovery and control |
| TCP 8790 | dashboard, on 127.0.0.1 only unless you change `web_host` |

The dashboard has no login. Keep it on 127.0.0.1, or only open it to a network you trust.

## How it works

- **AirPlay in:** shairport-sync decodes AirPlay and writes raw PCM, which playbridge reads.
- **AirPlay out:** pyatv streams that PCM to the speaker. playbridge patches two pyatv 0.18
  internals to feed it a live stream, so pyatv is pinned to 0.18.x.
- **UniFi Play:** answers Ubiquiti discovery on UDP 10001 and runs a small MQTT-over-TLS broker on
  TCP 8883 that speaks the Play app's message format. See [docs/protocol.md](docs/protocol.md).
- **Windows:** the bundled shairport-sync is a patched MSYS2 build; see
  [docs/windows-build.md](docs/windows-build.md). It doesn't announce itself, so playbridge
  announces the AirPlay service from Python.

## Development

```sh
python -m pip install -e ".[test]"
python -m pytest
```

Building wheels: `python -m pip wheel . --no-deps -w dist` makes the universal wheel. The Windows
wheel is made by `scripts/vendor_windows.py --build`; see [docs/windows-build.md](docs/windows-build.md).

Tested so far on Windows 11 with an iPhone, the UniFi Play app 2.0.3 and a HomePod mini stereo
pair. macOS and Linux run the unit tests in CI, but have not yet been tried with real speakers.
Reports are welcome.

## Licence

MIT, see [LICENSE](LICENSE). The Windows wheel also contains third-party binaries under their own
licences, listed in its `playbridge/_vendor/shairport/NOTICE.txt`.
