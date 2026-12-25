# A real UniFi PowerAmp vs. playbridge

A real **UniFi PowerAmp** (`UPL-AMP-B` / `UPL-AMP-W`) is a networked stereo amplifier: you wire passive
speakers to it, stream to it over AirPlay 2 or Spotify Connect, and control it from the UniFi Play app.
playbridge is a **software stand-in**: the UniFi Play app adopts it as a PowerAmp, and it receives
AirPlay audio and re-sends it to an AirPlay speaker you already own (for example, HomePods). No
amplifier hardware is involved.

Legend: ✅ works · ⚠️ partial or different · ❌ not supported · — not applicable

## Hardware

| Feature | Real PowerAmp | playbridge |
|---|---|---|
| Amplifier | 2.1-channel Class D, 130 W/ch at 8 Ω, 260 W/ch at 4 Ω | — (plays through an existing AirPlay speaker) |
| Speaker outputs | 2 pairs of banana-plug terminals | — |
| Subwoofer output | RCA sub out | ❌ |
| Wired inputs | RCA analog and HDMI eARC are listed for some SKUs | ❌ |
| Network | Gigabit Ethernet and Wi-Fi 5 | ✅ whatever network the host computer has |
| Bluetooth | No | No |
| Price | about US$599 | Free; needs an always-on computer and an AirPlay speaker |

## Audio in

| Feature | Real PowerAmp | playbridge |
|---|---|---|
| AirPlay | ✅ AirPlay 2 | ⚠️ Classic AirPlay (AirPlay 1) via shairport-sync; appears in the iOS AirPlay menu |
| Spotify Connect | ✅ | ❌ |
| Multi-room (AirPlay 2 groups) | ✅ | ❌ classic AirPlay receivers can't join AirPlay 2 groups |
| Line-in / HDMI | ✅ (SKU-dependent) | ❌ |
| Latency | Low (AirPlay 2) | ⚠️ about 2 s to start, 2–3 s for pause and volume: two AirPlay hops, and a HomePod stereo pair needs about 1.5 s on the second |

## Audio out

| Feature | Real PowerAmp | playbridge |
|---|---|---|
| Destination | Its own speaker terminals | ✅ One AirPlay speaker or stereo pair (tested: HomePod mini stereo pair) |
| Volume | Amplifier volume | ✅ The speaker's volume, from the Play app or the dashboard; the iPhone's AirPlay volume also works (applied to the audio itself) |
| Sharing the speaker | — | ✅ Released after 30 s without audio, so other devices can use it |

## UniFi Play app

| Feature | Real PowerAmp | playbridge |
|---|---|---|
| Discovery (UDP 10001) | ✅ | ✅ including the flag that keeps it shown as adopted |
| Control channel (MQTT over TLS, TCP 8883) | ✅ Ubiquiti certificates | ✅ self-signed certificate, made on first run |
| Setup in the app | ✅ any firmware | ⚠️ only by reporting firmware **1.0.40** (the legacy adoption path); 1.0.41 and later require Ubiquiti-issued certificates, which playbridge deliberately does not use |
| Device name and room | ✅ | ✅ remembered across restarts |
| Volume slider | ✅ | ✅ sets the speaker volume |
| Source, EQ, loudness, balance, channels, sub | ✅ | ❌ acknowledged, no effect |
| Zones / groups (up to 32 amps) | ✅ | ❌ acknowledged, no effect |
| Alarms, quiet hours, announcements, admin lock | ✅ | ❌ |
| Firmware updates, reboot, factory reset | ✅ | ❌ ("Forget adoption" in the dashboard instead) |
| Wi-Fi setup over Bluetooth | ✅ | — the host is already on the network |
| Apple Home | ✅ | ❌ (the HomePods themselves are in Home) |

## One important difference

On a real PowerAmp, the Play app and the audio are the same device. In playbridge they are two
halves side by side: the Play app controls the virtual PowerAmp (and its volume reaches the speaker),
while the audio arrives through the iOS AirPlay menu. Playing music from inside the Play app is not
supported.

## Sources

- Ubiquiti tech specs: <https://techspecs.ui.com/unifi/integrations/upl-amp>
- Ubiquiti product page: <https://ui.com/integrations/premium-audio>
- Retailer specs (B&H): <https://www.bhphotovideo.com/c/product/1856559-REG/ubiquiti_upl_amp_b_us_upl_amp_b_poweramp.html>
- Getting started with UniFi Play: <https://help.ui.com/hc/en-us/articles/29946699826199-Getting-Started-with-UniFi-Play>
- Control protocol: [docs/protocol.md](protocol.md) and [ha-unifiplay](https://github.com/willbeeching/ha-unifiplay/blob/HEAD/docs/api.md)
