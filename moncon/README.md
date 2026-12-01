# moncon

PyQt6 desktop controller for the **Govee H2800 Smart Monitor Light Bar**, built by porting the LAN UDP, Platform OpenAPI v1, and BLE-over-LAN (`ptReal`) protocol layers from `govee2mqtt-revived`.

## Features
- **LAN-first control (UDP 4001–4003)** for instant, rate-limit-free power, brightness, white Kelvin (`2700–6500 K` clamped), and RGB color, with automatic fallback to the Govee Platform API.
- **Smooth debounced sliders** so dragging brightness or color temperature never floods the light bar.
- **Quick presets bar & system tray** (minimize-to-tray, middle-click tray icon to toggle power, right-click for presets).
- **Dynamic Zones & Segments tab**: auto-renders every toggle, mode, and range capability the H2800 reports over Platform API, plus an interactive RGBIC segment bar and a raw `ptReal` hex tester for hardware exploration.
- **Searchable Scenes tab**: Dynamic scenes, DIY scenes, Snapshots, and Govee scene library entries with ★ favorites.
- **Hardware probe CLI (`moncon probe`)**: inspects your live H2800 over LAN + Platform API + scene library and can save a redacted JSON report.

## Setup & Usage (`.venv`)

All commands run from `moncon/` using the local `.venv`:

```powershell
cd moncon

# 1. Inspect your actual H2800 first (optional but recommended)
.venv\Scripts\moncon.exe probe
# With a Govee Platform API key & redacted fixture dump:
.venv\Scripts\moncon.exe probe --api-key YOUR_KEY --save probe-h2800.json

# 2. Launch the desktop app
.venv\Scripts\moncon.exe
# Or without a console window:
.venv\Scripts\monconw.exe
```

### Enabling LAN Control on your H2800
1. Open the **Govee Home** app → select your H2800 → tap the **gear icon** → enable **LAN Control**.
2. Make sure UDP ports **4001–4003** are allowed on your local network and no other app on the same PC (such as Govee Desktop or `govee2mqtt`) is already bound to UDP port `4002`.

### Platform API Key (Optional)
For H2800 capabilities beyond basic LAN control (independent toggles, dynamic/DIY scenes, exact RGBIC segments), request a free API key in the Govee Home app (*Profile → Settings → Apply for API Key*) and enter it in **moncon Settings** (stored in Windows Credential Manager via `keyring`) or set `GOVEE_API_KEY`.

## Running Tests

```powershell
cd moncon
.venv\Scripts\python.exe -m pytest -v
```
