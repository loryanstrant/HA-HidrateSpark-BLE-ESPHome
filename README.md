# HidrateSpark — Home Assistant integration

[![HACS](https://img.shields.io/badge/HACS-Custom-41BDF5?style=flat-square)](https://github.com/hacs/integration)
[![Release](https://img.shields.io/github/v/release/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy?style=flat-square)](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/releases)
[![Release date](https://img.shields.io/github/release-date/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy?style=flat-square)](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/releases)
[![Downloads](https://img.shields.io/github/downloads/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/total?style=flat-square)](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/releases)
[![License](https://img.shields.io/github/license/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy?style=flat-square)](LICENSE)
[![Last commit](https://img.shields.io/github/last-commit/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy?style=flat-square)](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/commits)
[![Stars](https://img.shields.io/github/stars/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy?style=flat-square)](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/stargazers)

[![Open in HACS](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=loryanstrant&repository=HA-HidrateSpark-Bluetooth-Proxy&category=integration)

A native Home Assistant integration for HidrateSpark smart water bottles.
Connects via Bluetooth — local adapter **or an ESPHome Bluetooth proxy** — and
exposes the bottle as a Home Assistant device. No MQTT broker, no Docker
container, no Linux box near the bottle.

This is a port of [HidrateSpark-MQTT-bridge][bridge] re-architected onto Home
Assistant's own Bluetooth stack.

[bridge]: https://github.com/loryanstrant/HidrateSpark-MQTT-bridge

## Why this exists

The MQTT bridge needs a Linux host with a working Bluetooth adapter near the
bottle. That's fine for a Raspberry Pi on the kitchen counter, less fine if
your Home Assistant install is in a closet on the other side of the house.

This integration uses HA's `bluetooth` integration for transport, which means
**any ESPHome Bluetooth proxy** in range of the bottle is enough — the proxy
relays GATT operations back to HA, and this integration subscribes, decodes
and commands the bottle end-to-end over that link. The same code path also
works with a directly-attached USB or onboard adapter.

## Features

- 🔋 Battery percentage
- 💧 Per-sip events, measured against the bottle's own calibrated empty and full
  marks (about 0.65 mL on a 621 mL bottle), de-duplicated on the frame's own
  identity and on a 5 s / 0.5 mL window
- 📊 Daily total (rolls at local midnight) and lifetime total
- 🚰 Auto-refill detection (cap-open/close + weight delta ≥ 25 mL), plus
  refills spotted from the sip frames themselves when the cap event was missed
- ⚖️ Live fill level from the on-bottle weight sensor, correct from the first
  sip, with the learned per-bottle scale kept as a fallback
- 🔦 **Find bottle** — make it light up when you have mislaid it
- 🎨 **Glow colour** — eight colours, written and verified
- ⏰ **Drink reminders you control** — your daily target, your interval, your
  hours. Off by default
- 📐 **Set empty / full marks** — hidden until you enable them
- 🔀 Follows bottles that rotate their Bluetooth address (PRO 2) without
  creating duplicate devices
- 🔁 State persists across HA restarts via the Store API
- 📥 Buffered sips replay on reconnect, dated when they actually happened

## Supported bottles

| Bottle | Status |
|---|---|
| HidrateSpark PRO (v1) 21oz / 621 mL | Tested by the maintainer |
| HidrateSpark Steel / PRO 32oz (legacy firmware) | Tested by contributors |
| HidrateSpark PRO 2 | **◐ Experimental in v0.3.0.** Address-rotation handling, characteristic auto-detection and connection recovery are covered by simulated tests, not verified on PRO 2 hardware. Please report your model, firmware and results |

If your bottle connects but no sips arrive, enable debug logging for
`custom_components.hidratespark_bluetooth_proxy` and attach the `GATT service`
lines and the `bottle reports {...}` line to an issue. They show exactly which
characteristics and firmware your bottle has.

## Requirements

- Home Assistant 2024.12 or later
- The `bluetooth` integration set up (it's the default on HAOS)
- Either a local Bluetooth adapter on the HA host **or** an ESPHome
  Bluetooth proxy within range of the bottle
- The bottle paired once with the official HidrateSpark phone app — this puts
  it into "remembered" mode and registers its MAC

## Install

### HACS (recommended)

1. HACS → ⋮ → **Custom repositories**
2. Add `https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy` as an
   **Integration**
3. Install **HidrateSpark Bluetooth Proxy**, restart HA
4. **Settings → Devices & Services → Add Integration → HidrateSpark Bluetooth Proxy**

### Manual

Copy `custom_components/hidratespark_bluetooth_proxy/` into your HA `config/custom_components/`
folder, restart HA, then add the integration from **Devices & Services**.

## Setup

If your bottle is already advertising in range of HA (or a proxy), it appears
as a Bluetooth discovery and you only need to confirm the capacity. Otherwise
**+ Add Integration → HidrateSpark** lets you pick the bottle from a list of
discovered devices, or type its MAC address directly.

You can change the bottle's capacity later via the integration's **Configure**
button.

## Coexisting with the phone app

The bottle accepts only one BLE central at a time. If the official app is
actively connected, this integration won't be able to read the bottle until
the app disconnects. Recommended setups:

- **Best:** uninstall the phone app once you're set up
- **Acceptable:** force-quit it, or revoke its Bluetooth permission, when
  you're at home
- **Occasional firmware updates:** open the phone app briefly, then close it

## Entities

### Readings

| Entity | Type |
|---|---|
| Battery | sensor (%, `battery`) |
| Water today | sensor (mL, `total_increasing`) |
| Water lifetime | sensor (mL, `total_increasing`) |
| Current fill | sensor (mL) |
| Current fill percent | sensor (%) |
| Last sip volume | sensor (mL) |
| Last sip time | sensor (timestamp) |
| Sips today | sensor |
| Refills today | sensor |
| Bottle weight (raw) | diagnostic, disabled by default |
| Connected | binary_sensor (connectivity) |

### Controls

| Entity | Type | Needs the bottle in range? |
|---|---|---|
| Find bottle | button | ● Yes |
| Glow colour | select | ● Yes |
| Glow style | select | ○ No — used by the reminders |
| Daily target | number (mL) | ○ No — sent on the next sync |
| Remind me every | number (minutes) | ○ No |
| Reminders from / Reminders until | time | ○ No |
| Drink reminders | switch | ○ No |
| Remind even when on track | switch | ○ No |
| Set empty mark | button, **disabled by default** | ● Yes |
| Set full mark | button, **disabled by default** | ● Yes |

Everything except **Find bottle** is grouped under *Configuration* on the
device page. The controls that only store a preference stay usable while the
bottle is away; the ones that must reach it show as unavailable instead of
silently doing nothing.

## Drink reminders

The bottle holds twelve reminder slots and no clock of its own. Switch **Drink
reminders** on and the integration fills those slots from your daily target,
your interval and your hours, and sets the bottle's clock — on connect, on any
change you make, and once a day.

**Switching it on replaces whatever schedule the bottle was holding**,
including one set with the official phone app. Until v0.4.0 this integration
wrote a schedule inherited from another project onto every bottle on every
connect; that is gone, and the leftovers are cleared once on upgrade. See
[ADR-0002](docs/decisions/0002-correct-the-sip-frame-decode.md).

Glow colour and calibration depend on the bottle's firmware family. A bottle
that cannot do one of them shows the control as unavailable, with the reason in
the log.

## What survives a disconnect

| Data | Buffered on bottle? | Recovered on reconnect? |
|---|---|---|
| Sips (volume) | ● Yes | ● Replayed, and dated when the sip actually happened — the frame carries how long ago it was |
| Daily / lifetime totals | derived | ✅ Recomputed from replayed sips |
| Battery | ✅ | ✅ Re-read on connect |
| Current fill | ✅ | ✅ Snaps to true value within ~2 s |
| Cap open/close events | ❌ notify-only | ❌ Lost while away |
| Refill events while away | ◐ Weight changes in sip records on supported firmware | ◐ Inferred between consecutive usable sip records; refills without such records are not recovered |

## Acknowledgements

- Big thanks to **[kbaker827](https://github.com/kbaker827)** for
  [pull request #12](https://github.com/loryanstrant/HA-HidrateSpark-Bluetooth-Proxy/pull/12):
  experimental PRO 2 support, address-rotation recovery, options-flow fixes,
  sip-frame refill detection and the accompanying regression tests. The original
  contribution and commit authorship are preserved in the canonical project.
- Sip-frame layout, command bytes, glow colours and schedule rows documented by
  **[tech2urdoor/ha-hidrate-spark](https://github.com/tech2urdoor/ha-hidrate-spark)**
  (MIT), worked out from a bottle and the Android app. Re-implemented here
  against the same facts, with attribution; see
  [docs/PROTOCOL.md](docs/PROTOCOL.md).
- Earlier releases adapted their frame parser and a 13-step connect sequence
  from [HydroSync](https://github.com/maxperron/HydroSync) (GPL-3.0). Both have
  been replaced — the sequence was not a handshake, and the parser read three
  fields wrongly
  ([ADR-0002](docs/decisions/0002-correct-the-sip-frame-decode.md)).
- Cap-state and weight-sensor characteristics reverse-engineered against
  HidrateSpark Steel/PRO firmware 80.18 on the nRF52832, documented in the
  upstream MQTT bridge.

## License

MIT
