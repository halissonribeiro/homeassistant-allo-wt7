# Intelbras Allo wT7 — Home Assistant integration

> **Fork notice.** This repository is a copy of
> [fdaneluzzi/homeassistant-allo-wt7](https://github.com/fdaneluzzi/homeassistant-allo-wt7)
> by **Fabio Daneluzzi**, distributed under the [MIT License](LICENSE), with
> additional reliability and local-operation improvements (see
> [Changes in this fork](#changes-in-this-fork)). All credit for the reverse
> engineering of the Allo Plus protocol goes to the original author — please
> consider [supporting them](#support-the-original-author).

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-orange.svg)](https://github.com/hacs/integration)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

Open the doors of your **Intelbras Allo wT7** video intercom from Home Assistant — over the local network, without keeping the official Allo Plus app running.

> **Status: 0.7.0.** Door opening and doorbell ring detection are working and validated against a real device (model `IDS9478AW`). Live video is an **experimental** camera entity whose first end-to-end run still needs validation on the monitor. Two-way audio is out of scope for now.

## Features

- 🔔 **Doorbell ring detection** as a Home Assistant `event` entity — trigger any automation the moment someone rings the bell (typ. 2–3 s latency, pure LAN polling)
- 📹 **Experimental live video** as a Home Assistant `camera` entity — QUII over the LAN on TCP/34567, H.264 decoded to MJPEG by Home Assistant's FFmpeg component (needs a one-time TLS fingerprint; see [Live video](#live-video-experimental))
- 🔘 **Open door(s)** as Home Assistant `button` entities (one press → one open pulse)
- 🚪 **Dual-door support**: a wT7 typically controls a social door + a garage gate
- 🛠️ **Service action** `allo_wt7.open_door` for automations that need to pass `lock_number` dynamically
- 🌐 **Local-first**: the cloud is contacted only on startup and every 12 h to refresh credentials; all doorbell polls and door-opens are direct LAN
- 🔒 **Your password and PIN are stored encrypted by Home Assistant**, never transmitted in plaintext
- 📶 **LAN connection** diagnostic `binary_sensor`, plus the monitor's model and firmware read over the LAN (`get.system.info`, best effort) into the device page
- 🩺 **Download diagnostics** with credentials, e-mail, MAC and device IDs redacted

## Requirements

- Home Assistant 2024.6 or newer
- Intelbras Allo wT7 (or wT7 Lite) on your LAN, paired and working with the Allo Plus app
- Your Allo Plus account email and password
- The numeric unlock PIN that you set in the app the first time you opened a door
- FFmpeg on the Home Assistant host (bundled with Home Assistant OS and Container) — only needed for the experimental live video

## Unsupported models

The integration was reverse-engineered against the **`IDS9478AW`**. Some wT7
variants ship firmware that speaks a **different LAN protocol dialect** and are
**not currently supported**:

- **`IDS9478W`** — cloud login works, but the device rejects the door-open
  (`set.device.opendoor`) and doorbell (`get.record.session`) commands with LAN
  error `-1` ("command unknown"). The integration now reports a clean error and
  disables doorbell polling on such devices instead of retrying.

If your model returns `-1`/`-10` errors, supporting it requires capturing the
official Allo Plus app's LAN traffic (e.g. with mitmproxy) while opening a door,
so the real command names/format can be mapped. Contributions welcome — please
[open an issue](https://github.com/halissonribeiro/homeassistant-allo-wt7/issues)
with the capture (redact your PIN/OAC/credentials first).

## Install via HACS

1. In HACS → Integrations → ⋮ → Custom repositories
2. Add `https://github.com/halissonribeiro/homeassistant-allo-wt7` as an Integration
3. Install **Intelbras Allo wT7**
4. Restart Home Assistant
5. Settings → Devices & Services → Add Integration → search "Allo wT7"

## Manual install

```bash
cd /config/custom_components/
git clone https://github.com/halissonribeiro/homeassistant-allo-wt7.git tmp
mv tmp/custom_components/allo_wt7 .
rm -rf tmp
```

Restart Home Assistant, then add the integration via the UI.

## Configuration

The integration is fully configured through the UI:

| Field | What it is |
|---|---|
| Email | Your Allo Plus account email |
| Password | Your Allo Plus account password |
| Monitor IP | Local IP of the wT7 on your LAN (e.g. `192.168.1.42`) |
| Unlock PIN | The numeric PIN you set in the app the first time |
| Door 1 / Door 2 names | Friendly names; `locknumber=1` and `locknumber=2` map to your device's outputs |
| Door 2 enabled | Uncheck if your installation only has one door |

After save, you get:
- `event.campainha` — fires `ring` every time someone presses the doorbell
- `button.<door1_name>`
- `button.<door2_name>` (if enabled)

Each press fires one open-door pulse on the relay:
- **Social door** (`locknumber=1` by default): the relay momentarily unlocks the door; spring closes it back.
- **Garage gate** (`locknumber=2` by default): the relay sends a pulse to the gate motor. Most gate motors **toggle** — pressing once opens, pressing again closes.

### Using the service in automations

```yaml
service: allo_wt7.open_door
data:
  lock_number: 1        # or 2 for the garage gate
```

If you have multiple wT7 monitors configured, also pass `entry_id`.

The `allo_wt7_doorbell_ring` bus event carries `entry_id`, `filename` and
`starttime`. With several monitors, filter on `event_data.entry_id`; the
`event` entity and the device trigger already do this for you.

## Doorbell ring detection

The wT7 saves one JPEG snapshot to its internal flash every time someone presses the bell.  The integration polls the device every **2 seconds** over the LAN and fires a Home Assistant `event` when a new picture appears.

### The `event.campainha` entity

- **Entity type:** `event` (HA 2023.8+)
- **Event type:** `ring`
- **Typical latency:** 2–3 s from physical ring to HA trigger (median ~800 ms poll round-trip on LAN)

### Automation example

```yaml
automation:
  - alias: "Notify on doorbell ring"
    trigger:
      - platform: event
        event_type: allo_wt7_doorbell_ring
    action:
      - service: notify.mobile_app_my_phone
        data:
          title: "Campainha!"
          message: "Alguém tocou a campainha."
```

Or use the entity trigger in the UI: **Automations → + → Trigger → Event entity** → select `event.campainha` → Event type `ring`.

### Adaptive polling

To avoid spamming the device right after a ring (when the Allo Plus app also connects), the integration automatically throttles to **10 s intervals for 30 s** after each detected ring, then returns to 2 s.

### Configuring the poll interval

In Settings → Devices & Services → Allo wT7 → **Configure**, you can:
- Enable / disable doorbell detection entirely
- Adjust the poll interval (1–30 s)
- **Local-only mode** — stop refreshing the OAC from the cloud

Changes take effect after HA reloads the entry (done automatically when you save).

### Local-only mode (no cloud after setup)

The `out-auth-code` (OAC) that authenticates LAN requests is a per-device
code the cloud hands out at login. On the models tested it does not appear to
expire on a timer — it only changes if you change the verification code in the
Allo Plus app. If that holds for your device, you can tick **Local-only mode**
in Configure. The integration then uses the stored OAC indefinitely and only
talks to the cloud for the very first login, or if the monitor ever rejects
the code (answering `401`), in which case it fetches a fresh one automatically.
Leave it off if you are unsure; the default behaviour refreshes every 12 h.

### Live video (experimental)

The wT7 streams video with the proprietary **QUII** protocol (not RTSP/ONVIF),
so Home Assistant needs the per-device QUII stream key, which the monitor only
hands out over HTTPS. The monitor's certificate is self-signed, so the
integration pins it by **SHA-256 fingerprint** instead of normal CA validation
and checks that fingerprint *before* sending the OAC.

1. In **Settings → Devices & Services → Allo wT7 → Configure**, paste the
   monitor's TLS certificate SHA-256 fingerprint.
2. On a Mac (or any machine with OpenSSL), get it with — replacing `<IP>` with
   the monitor's current address:

   ```
   openssl s_client -connect <IP>:443 -showcerts </dev/null 2>/dev/null | openssl x509 -noout -sha256 -fingerprint
   ```

3. Copy the 64 hexadecimal characters after `SHA256 Fingerprint=` into the
   option (colons and spaces are accepted). Saving reloads the integration and
   enables the **Live video** camera entity; use it in a Picture Entity or
   Camera card.

The stream key is fetched on demand and held **only in memory**. It is never
written to `.storage`, logs, or diagnostics.

Since 0.9.0 the camera uses Home Assistant's **native streaming**. The
integration serves the monitor's H.264 on a private RTSP URL bound to
`127.0.0.1` (random port and path, not reachable from the network). Home
Assistant plays it through go2rtc (WebRTC, built into Home Assistant OS) or
HLS, without transcoding. One QUII session with the monitor is shared by all
players and snapshots. It opens when someone starts watching and closes a
couple of seconds after the last player leaves, so the camera state shows
**Streaming** only while the video is really open. With HLS (no go2rtc), Home
Assistant keeps the stream for about 30 s after the player closes.

Audio and other firmware variants have not been tested. If the monitor's
certificate changes after a firmware reset, update the fingerprint option.

## Why `button` and not `lock`?

The wT7 has no state sensor — it cannot tell HA whether a door is currently open or closed. Earlier versions exposed each door as a `lock` entity with fake "unlocked → re-locked after 5s" state, which was misleading (especially for the garage gate). A `button` is honest with the hardware: one press = one pulse. If you need state, build a template `binary_sensor` on top of an external sensor you trust.

## Migrating to 0.2.0

If you used 0.1.0, your dashboards/automations referenced `lock.<door_name>` with `unlock` actions. To migrate:

1. **Automations / scripts:** change `service: lock.unlock` + `entity_id: lock.<door>` to `service: button.press` + `entity_id: button.<door>`. The entity names are preserved (only the domain changes from `lock` to `button`).
2. **Lovelace cards:** replace any `entity: lock.<door>` with `entity: button.<door>`. Default `entities` cards render `button` correctly with a "Press" button.
3. **Voice assistants** (Alexa / Google): since `button` is not exposed to voice by default, create a HA script wrapping `allo_wt7.open_door` and expose the script instead.

After updating to 0.2.0 in HACS, **remove and re-add the integration** in Settings → Devices & Services to drop the old `lock.*` entities cleanly.

## How it works

```
┌────────────────────┐  1× every 12h  ┌─────────────────────────────┐
│ Home Assistant     │ ── HTTPS:443 ─▶│ intelbras-4.qvcloud.net     │
│ allo_wt7 component │                │ /auth/user;jus_duplex=up|dn │
└──────────┬─────────┘  (login → OAC) └─────────────────────────────┘
           │
           │  every 2 s: get.record.session + get.record.message (HTTPS)
           │  every door-open: set.device.opendoor (HTTPS)
           ▼
   ┌──────────────┐
   │ wT7 monitor  │ ─── saves JPEG snapshot on each ring ───▶ internal flash
   │ (your LAN)   │
   └──────────────┘
```

The cloud is contacted only to fetch the `out-auth-code` (OAC) — a per-device session credential that lasts ~12 h.  Once cached on disk, all doorbell polls and door-opens are pure LAN.

**Doorbell detection mechanism:** the wT7 records one JPEG snapshot per ring.  HA polls the picture list every 2 s; when a new filename appears, it fires the `allo_wt7_doorbell_ring` bus event.  No cloud, no push notifications, no network sniffer required.

## Privacy & safety

- Your password and PIN are stored in Home Assistant's encrypted store (`.storage/`).
- The integration **never sends** anything to anyone other than Intelbras' own cloud (the same servers the official app uses).
- A local rate-limit prevents runaway loops (default: max 12 unlocks/hour, 3s between).

## Acknowledgments

- [pablopr/homeassistant-golmar](https://github.com/pablopr/homeassistant-golmar) — companion integration for a sibling device.
- The Intelbras community forum, which has been asking for this integration since 2020.

## Roadmap

- [x] 0.1.0 — Open doors (as `lock` entities — deprecated)
- [x] 0.2.0 — Switch to `button` entities + service action
- [x] 0.3.0 — Doorbell ring detection via `event` entity
- [x] 0.4.0 — Pooled LAN connections, offline-tolerant OAC cache, per-device rings (this fork)
- [x] 0.5.0 — LAN connectivity sensor, firmware info, diagnostics, reverse-engineering notes (this fork)
- [x] 0.6.0 — Local-only mode (reuse a fixed OAC without cloud refresh) (this fork)
- [x] 0.7.0 — Experimental QUII live-video camera entity, hardware validation pending (this fork)
- [ ] Camera snapshot
- [ ] Two-way audio
- [ ] Push to HACS default repositories

## Reporting issues

Open an issue on [GitHub](https://github.com/halissonribeiro/homeassistant-allo-wt7/issues) with:
- Your wT7 model (visible in the device QR code, e.g. `IDS9478AW`, `IDS9478SW`, `IDS9478AW Lite`)
- Home Assistant version
- A copy of the entry's debug log (Settings → Logs, filter by `custom_components.allo_wt7`)
- **Never include** your PIN, password, OAC, or full UMID — redact them first.

## Changes in this fork

0.4.0, on top of upstream 0.3.0:

- **Works through cloud outages.** When the 12 h credential (OAC) expires and
  the Allo Plus cloud or your internet is down, the last OAC keeps being used
  on the LAN (the monitor still decides if it is valid) and the cloud is
  retried every 10 minutes instead of on every 2 s doorbell poll.
- **Fewer connections to the monitor.** Door-open and PIN checks reuse Home
  Assistant's pooled HTTP session instead of opening a new session (and a new
  TLS handshake) per request; a connection dropped while idle is retried at
  once instead of waiting 10 s.
- **Timeouts handled.** Units that silently drop port 80 used to surface a raw
  timeout (setup failed with "Unknown error"); they now count as "cannot
  connect" and fall back correctly.
- **One cloud login at a time.** A door press and the doorbell loop that both
  find the OAC expired share one cloud login.
- **Multiple monitors.** Doorbell rings are tagged with `entry_id`, so each
  `event` entity and device trigger only fires for its own monitor.
- **Readable errors.** Rate limit, wrong PIN and connection failures show a
  clear message in the UI instead of a traceback.
- **Modern HA APIs.** `entry.runtime_data`, service registered once in
  `async_setup`, shared base entity; minimum HA 2024.6 (as `hacs.json` already
  declared).
- **Tests and CI.** `pytest` suite (`pip install -r requirements_test.txt &&
  pytest`) plus hassfest and HACS validation on GitHub Actions.

### 0.5.0

- Static analysis of the Allo Plus 2.4.77.17 app (REA + JADX), with an
  evidence log, feasibility matrix and plan in
  [docs/reverse-engineering/](docs/reverse-engineering/README.md) (in
  Portuguese). Nothing there is hardware-verified yet.
- `binary_sensor` *LAN connection* (diagnostic): fed by the integration's own
  LAN calls, no extra traffic; goes off after 3 consecutive failures.
- Model and firmware from `get.system.info`, refreshed every 12 h; skipped
  for good if the monitor answers that it does not support it.
- Diagnostics download with secrets redacted.
- `tools/probe_readonly.py`: read-only LAN probe to check which app commands
  your monitor answers (never sends `set.*`).

### 0.6.0

- **Local-only mode** option: once the device's OAC is known to be fixed, the
  integration reuses the stored code indefinitely and contacts the cloud only
  for the first login or after a `401`. See
  [Local-only mode](#local-only-mode-no-cloud-after-setup).

### 0.7.0

- **Experimental live video** as a `camera` entity. The stream key is fetched
  on demand over HTTPS with the monitor's self-signed certificate pinned by
  SHA-256 fingerprint and held only in memory; QUII/H.264 on TCP/34567 is
  decoded to MJPEG by Home Assistant's FFmpeg component. Read-only: no door
  commands are touched. Not yet validated end to end on hardware. See
  [Live video](#live-video-experimental).

## Support the original author

If this integration saved you time or money, consider supporting the original author's work:

- **GitHub Sponsors:** [github.com/sponsors/fdaneluzzi](https://github.com/sponsors/fdaneluzzi)
- **PIX (Brasil):** `aae9a1b1-11e2-4282-a16d-7df8f48ae903`

## License

[MIT](LICENSE).
