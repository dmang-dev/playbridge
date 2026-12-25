# UniFi Play: what the emulator speaks

Notes on the parts of the UniFi Play LAN protocol that playbridge implements, for interoperability.
The message format follows the community documentation in
[ha-unifiplay](https://github.com/willbeeching/ha-unifiplay/blob/HEAD/docs/api.md); the adoption
details below were found by testing with the UniFi Play iPhone app 2.0.3 and reading how the app
behaves. playbridge contains no Ubiquiti code, certificates or keys.

## Discovery (UDP 10001)

The app broadcasts the 4-byte Ubiquiti v1 probe `01 00 00 00` (also to multicast 233.89.188.1).
The reply is `01 00 <length:2>` followed by TLV fields `<type:1> <length:2> <value>`:

| Type | Value |
|---|---|
| 0x01 | MAC (6 bytes) |
| 0x02 | MAC + IPv4 address |
| 0x03 | firmware build string, e.g. `UPL-AMP.qcs405.v1.0.40.<hash>.<date>` |
| 0x0A | uptime, seconds (big-endian u32) |
| 0x0B | device name |
| 0x0C | platform, `UPL-AMP` |
| 0x10 | system ID 0xAA03 |
| 0x15 | model, `UPL-Amp-B` |
| 0x17 | factory default (1) / set up (0); read by the app but **not** used for the decision below |
| 0x2B | stable unique ID (16 bytes) |
| 0x38 | **1 = adopted, 0 = new**. The app classifies a LAN device as adopted or "New Device" from this byte alone. Without it, a device that finished setup reverts to "New Device" on the next discovery sweep. |

playbridge uses the locally administered MAC `02:55:50:4C:00:01` by default, which can't clash
with real hardware.

## Control (MQTT 3.1.1/5 over TLS, TCP 8883)

- The app connects, subscribes to `UPL-AMP/<MAC>/status` and `UPL-DEVICE/<MAC>/status` (MAC in
  upper-case hex, no separators), and publishes requests to `UPL-MOB/<id>/action`.
- Payloads use the "Binme" framing: a header part and a body part, each
  `<type:1 (1 header, 2 body)> <format:1 (1 JSON)> <compressed:1> <reserved:1> <length:4> <data>`.
- Requests carry `{"type": "request", "action": "...", "id": "..."}` in the header. The device
  answers with `{"type": "response", "action": ..., "id": <same>, "request_id": <same>}` and
  publishes state as `{"type": "event", "name": "info"}` with the full `info` body.
- On first subscribe the device sends a retained `online` event and an `info` event.

### Adoption

1. The app asks for `info` and gets a typed response plus an `info` event.
2. On **Next** in setup it sends `set_info` with `{"deviceName": ..., "space": ...}`. The device
   applies it, answers, publishes `info`, and on first adoption a `setup` event with
   `{"state": "completed"}` on both status topics.
3. Discovery replies switch TLV 0x38 to 1.

Which path the app takes after `set_info` depends on the **firmware version** in discovery:

- **1.0.40 and earlier (legacy path):** `set_info` alone completes setup. This works over the
  device's self-signed connection, and is what playbridge reports.
- **1.0.41 and later:** the app reconnects with mutual TLS and checks the device's certificate
  against Ubiquiti's own CA. A device without a Ubiquiti-issued certificate stalls at
  "Setting Up…". playbridge does not attempt this path.

After setup the app sends `set_groups`, `force_update`, `metadata` and others; playbridge answers
each with a typed response echoing the request id.

### Volume

`set_volume` with body `{"volume": 0-100, "info_sync": true}`. playbridge clamps it to
`vol_limit`, applies it to the AirPlay speaker, answers, and publishes an `info` event with the
new volume. A volume change from the dashboard is pushed to the app the same way.

### Other actions seen

`set_audio_src`, `set_player`, `set_balance`, `set_loudness`, `set_equalizer`, `set_channels`,
`set_sub_audio`, `set_vol_limit`, `set_cred`, `set_ap`, `admin_lock`, `check_update`, `announce`,
`set_alarm`, `set_quiet_hour`, `user_fw_upgrade`, `factory_reset`, `reboot`, `stop`. playbridge
stores the `info` fields these change and acknowledges them, but they have no effect on audio.

## Limits

- Real devices ask the app for a TLS client certificate. playbridge doesn't: Python's `ssl` module
  can't request one without also verifying it.
- The app's Bluetooth setup (Wi-Fi provisioning) and the UniFi console adoption path are not
  implemented.
