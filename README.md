# Water Guard

**Water Guard** turns an **ESP32-C6** running MicroPython and a simple water-contact probe into a reliable, set-and-forget water-leak alarm for basements, laundry rooms, and under-sink cabinets. When water is detected, it sends an instant notification to your phone via **Telegram**, **WhatsApp**, **Home Assistant**, or any HTTP/HTTPS webhook—and optionally lets you know once everything is dry again.

It is engineered from the ground up for **months of unattended operation** without memory leaks, hung network sockets, or stuck Wi-Fi connections.

---

## Features

- **Chat & Webhook Alerts**: Triggers any HTTP or HTTPS `GET` URL—ideal for Telegram bots, CallMeBot (WhatsApp / Signal), Home Assistant webhooks, or custom endpoints.
- **False-Alarm Protection**: Polls the sensor every 5 seconds and waits for **3 consecutive wet readings (15 seconds)** before raising an alarm, filtering out brief splashes or electrical noise. Clearing an alarm likewise requires 3 consecutive dry readings.
- **Reliable Alert Delivery**:
  - Sends **3 alarm messages** spaced 60 seconds apart so an important leak alert isn't missed.
  - If Wi-Fi or internet connectivity is still recovering after a power outage, pending alerts are retained and retried every 20 seconds once online (while respecting a 60-second rate-limit gap between deliveries).
  - If the water clears before all 3 alerts are sent, remaining alarm repetitions are cancelled immediately so you never receive a delayed "leak detected" message after the floor is already dry.
- **Browser-Based Configuration**: Automatically writes a JSON Schema (`/config.schema.json`) to the ESP32 on first boot, allowing you to configure Wi-Fi and webhook URLs over USB directly in Chrome or Edge—no code edits required.
- **Self-Healing & Watchdog Protected**:
  - Non-blocking Wi-Fi supervisor with stepped backoff and automatic radio power-cycling if disconnected for over 2 minutes.
  - Strict 15-second socket and request deadlines with automatic garbage collection around every network call.
  - Optional 60-second hardware watchdog timer (`machine.WDT`) with a 5-second startup grace window so you can always connect over USB for maintenance.

---

## Hardware & Wiring

### Requirements
- **Board**: `ESP32-C6-WROOM-1` development board running **MicroPython v1.24+** ([download firmware](https://micropython.org/download/ESP32_GENERIC_C6/))
- **Sensor**: Active-low open-collector water-leak sensor module (pulls the signal pin to `GND` when wet; open/high when dry)

### Pinout

| Function | ESP32-C6 Pin | Configuration | Signal Logic |
| --- | --- | --- | --- |
| Water Leak Sensor | `GPIO 21` | `Pin.IN, Pin.PULL_UP` | `LOW` (`0`) = water detected, `HIGH` (`1`) = dry |
| Sensor Ground | `GND` | Ground | Connect to sensor `GND` |
| Sensor Power | `3V3` | Power | Connect to sensor `VCC` (check that your sensor module supports 3.3 V logic) |
| Status LED *(optional)* | Disabled (`None`) | `Pin.OUT` *(if set)* | Set `STATUS_LED_PIN` in `main.py` to a free GPIO (`0..23`) if wiring an external single-color LED |

> **Note on ESP32-C6 GPIOs**: User GPIOs on the `ESP32-C6-WROOM-1` are `GPIO 0` through `GPIO 23` (`12`/`13` are native USB, `16`/`17` are `UART0`, and `8` is the onboard addressable RGB LED). `GPIOs 24..30` are used internally for SPI flash and must not be wired.

---

## Quick Start

### 1. Install Firmware on the ESP32-C6

Flash MicroPython v1.24+ onto your ESP32-C6 if it isn't installed yet, then upload `main.py` using [Thonny](https://thonny.org/) or `mpremote`:

```bash
python -m mpremote connect COM11 fs cp main.py :main.py
python -m mpremote connect COM11 reset
```

*(Replace `COM11` with your serial port, e.g. `/dev/ttyACM0` or `/dev/ttyUSB0` on Linux.)*

On its first boot, Water Guard creates `/config.schema.json` on the device and waits safely in diagnostic mode until `/config.json` is configured.

### 2. Configure Wi-Fi and Notification Webhooks

#### Option A: Browser Configuration Editor (Recommended)

1. Open the **[ESP32 MicroPython Config Editor](https://markusthieme.github.io/ESP32-MicroPython-Config-Editor/)** in a browser that supports Web Serial / WebUSB (**Google Chrome** or **Microsoft Edge**).
2. Connect your ESP32-C6 to your computer via USB and click **"Connect ESP32"**.
3. Enter your 2.4 GHz Wi-Fi credentials, choose a device hostname, and paste the webhook URLs to invoke when water is detected (`API_ALARM_1`) and when the sensor is dry again (`API_ALARM_END_1`).
4. Save the configuration to the device and reboot the ESP32.

#### Option B: Manual `config.json` Upload

Copy `config.example.json` to `config.json` (which is git-ignored so your credentials stay private), fill in your details, and upload it with `mpremote`:

```json
{
  "WIFI_SSID": "MyHomeWiFi",
  "WIFI_PASSWORD": "MyWiFiPassword",
  "HOSTNAME": "water-sensor-1",
  "API_ALARM_1": "https://api.telegram.org/bot<BOT_TOKEN>/sendMessage?chat_id=<CHAT_ID>&text=Water+leak+detected!",
  "API_ALARM_END_1": "https://api.telegram.org/bot<BOT_TOKEN>/sendMessage?chat_id=<CHAT_ID>&text=Water+leak+cleared.",
  "ENABLE_WDT": true
}
```

```bash
python -m mpremote connect COM11 fs cp config.json :config.json
python -m mpremote connect COM11 reset
```

---

## Notification Webhook Examples

Water Guard works with any service that accepts an HTTP or HTTPS `GET` request and returns a `2xx` status code:

- **Telegram Bot**: Follow the [Telegram Bot Tutorial](https://core.telegram.org/bots/tutorial) to create a bot with `@BotFather` and obtain your bot token and chat ID, then use:
  ```text
  https://api.telegram.org/bot<BOT_TOKEN>/sendMessage?chat_id=<CHAT_ID>&text=WATER+LEAK+DETECTED
  ```
- **WhatsApp (via CallMeBot)**:
  ```text
  https://api.callmebot.com/whatsapp.php?phone=<PHONE>&text=WATER+LEAK+DETECTED&apikey=<API_KEY>
  ```

### Configuration Reference

| Field | Required | Default | Description |
| --- | --- | --- | --- |
| `WIFI_SSID` | Yes | — | 2.4 GHz Wi-Fi network name |
| `WIFI_PASSWORD` | Yes | — | Wi-Fi password (use `""` for open networks) |
| `HOSTNAME` | Yes | `"water-sensor-1"` | DHCP hostname advertised on your local network |
| `API_ALARM_1` | Yes | — | `http://` or `https://` URL called when a leak is confirmed (sent 3 times, 60 s apart) |
| `API_ALARM_END_1` | Yes | — | `http://` or `https://` URL called once when dry again, or `""` to disable all-clear alerts |
| `ENABLE_WDT` | No | `true` | Arms a 60-second hardware watchdog timer after a 5-second boot grace period |

---

## Maintenance & Troubleshooting

- **Updating `main.py` Without Losing Settings**: Your credentials live on the device in `/config.json`. When updating firmware later, only copy `main.py` (`mpremote fs cp main.py :main.py`) so you don't overwrite your existing `/config.json`.
- **Connecting When the Watchdog Is Enabled**: When `ENABLE_WDT` is `true`, Water Guard pauses for **5 seconds** at startup before arming the hardware watchdog. Press the `RST` button (or run `mpremote reset`) and connect within those 5 seconds to interrupt execution cleanly with `Ctrl+C`.
- **Diagnostic Safe Mode**: If `/config.json` is missing, malformed, or still contains template placeholders (such as `YOUR_WIFI_SSID`), Water Guard will not attempt to connect with dummy settings. Instead, it logs a `CRITICAL` message over serial every 10 seconds (and rapid-blinks `STATUS_LED_PIN` if configured) until valid settings are saved.
- **Testing Outbound Connectivity**: An optional helper script, `querydatetime.py`, is included to verify Wi-Fi and outbound HTTP connectivity by fetching and printing the current UTC date and time from `google.com`:
  ```bash
  python -m mpremote connect COM11 exec "import querydatetime; querydatetime.main()"
  ```

---

## Running Unit Tests

A host-side test suite covers configuration validation, debounce behavior, webhook retries and rate limiting, 30-bit timer wrap-around across multi-week uptimes, Wi-Fi recovery, and HTTPS socket cleanup:

```bash
python -m unittest discover -s tests -v
```
