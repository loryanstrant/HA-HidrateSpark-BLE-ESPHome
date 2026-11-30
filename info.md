# HidrateSpark for Home Assistant

A native Home Assistant integration for HidrateSpark smart water bottles.

Connects via Bluetooth — local adapter **or ESPHome Bluetooth proxy** — and
exposes the bottle as a Home Assistant device with sips, totals, current fill,
battery, refill detection, and controls for finding it, its glow colour and
your drink reminders. No MQTT broker, no cloud, no Docker container.

This is a port of [HidrateSpark-MQTT-bridge][bridge] re-architected to use HA's
own Bluetooth stack.

[bridge]: https://github.com/loryanstrant/HidrateSpark-MQTT-bridge

## Features

- 🔋 Battery percentage
- 💧 Per-sip events, measured against the bottle's own empty and full marks
- 📊 Daily total (rolls at midnight) and lifetime total
- 🚰 Auto-refill detection (cap-state + weight delta)
- ⚖️ Live fill level from the bottle's weight sensor, right from the first sip
- 🔦 Find bottle, 🎨 glow colour, ⏰ your own drink reminders, 📐 empty/full marks
- 📡 Works through ESPHome Bluetooth proxies — no Linux box near the bottle
- 🔁 State persists across restarts via HA's Store API

> **Upgrading to v0.4.0:** the first connect clears any reminder schedule the
> bottle was holding — earlier releases wrote one inherited from another
> project on every connect. Drink reminders start off; switch them on to set
> your own.
