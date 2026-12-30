# Water Guard

Production-grade, unattended MicroPython water-leak alarm firmware for **ESP32-C6-WROOM-1** (MicroPython v1.24+) that sends a chat message to users if water is detected.

## Hardware Pinout (ESP32-C6-WROOM-1)

| Function | ESP32-C6 GPIO | Mode | Logic |
| --- | --- | --- | --- |
| Water Leak Sensor | `GPIO 21` | `Pin.IN, Pin.PULL_UP` | Active-low open-collector (`LOW` = water present, `HIGH` = dry) |
| Discrete Status LED *(optional)* | `STATUS_LED_PIN = None` | `Pin.OUT` *(if enabled)* | Disabled by default (ESP32-C6-WROOM-1 DevKits have no discrete mono GPIO LED; set `STATUS_LED_PIN` to a free GPIO `0..23` if wiring an external mono LED) |

> **ESP32-C6-WROOM-1 Pin Safety**: Valid user GPIOs are `0..23` (`12/13` are native USB `D-/D+`, `16/17` are `UART0`, `8` is onboard WS2812 RGB). `GPIOs 24..30` are reserved for internal SPI flash and are explicitly guarded in firmware.

## Reliability Architecture

- **Non-Blocking Rollover-Safe Superloop**: Synchronous 250 ms tick driven exclusively by `time.ticks_ms()`, `time.ticks_add()`, and `time.ticks_diff()`. Internal timers expire to `None` once elapsed to prevent 30-bit `ticks_diff` half-period (~6.21-day) wrap issues across months of continuous uptime.
- **Symmetric 15-Second Sensor Debounce**: Samples `GPIO 21` every `5000 ms`. Starts in `DRY` at boot so pre-existing flooding after a power outage triggers an alarm at `+15 s`, while booting dry never triggers a false all-clear. Both `DRY -> WET` and `WET -> DRY` require 3 consecutive matching samples (15 s window) and reset immediately on any opposing sample.
- **Resilient Webhook Notifications**:
  - **`DRY -> WET`**: Cancels any pending `API_ALARM_END_1` retry and schedules 3 HTTP/HTTPS `GET` deliveries to `API_ALARM_1` (`0 s`, `+60 s`, `+120 s`). Non-2xx responses or network errors retry every `20 s` once Wi-Fi is connected while enforcing a strict `>= 60 s` gap between successful deliveries.
  - **`WET -> DRY`**: Immediately cancels any unsent `API_ALARM_1` repetitions. If `API_ALARM_END_1` is non-empty and an alarm was delivered or attempted during the wet episode, sends 1 `GET` request to `API_ALARM_END_1` (retrying every `30 s` up to 5 attempts on failure).
- **Wi-Fi STA Supervisor**: Sets `network.hostname(HOSTNAME)` prior to `wlan.active(True)`, keeps default ESP32-C6 modem power-saving active, never calls `wlan.connect()` while `STAT_CONNECTING` is active (25 s attempt window), applies stepped backoff (`5 s -> 10 s -> 20 s -> 40 s -> 60 s`), and cycles `wlan.active(False)` -> 1 s non-blocking delay -> `wlan.active(True)` after `> 120 s` of continuous disconnection.
- **Memory-Safe HTTPS Client**: Runs `gc.collect()` before and after every request, enforces a 15-second socket timeout and 15-second overall wall-clock deadline, uses `ssl.CERT_NONE` (immune to missing CA bundles or unsynced RTC after power loss), bounds response reads, and closes sockets unconditionally in `finally` blocks.
- **Hardware Watchdog (`machine.WDT`)**: Logs `machine.reset_cause()` on boot. When `ENABLE_WDT` is `true`, provides a **5-second startup grace period** for `mpremote` / REPL `Ctrl-C` maintenance before arming `machine.WDT(timeout=60000)`.

## Configuration (`/config.json`)

On boot, `ensure_config_schema()` writes `/config.schema.json` to LittleFS **only** when missing or changed (preventing flash wear). `load_config()` strictly validates `/config.json`; if missing, malformed, or still containing placeholder values, the device enters a safe diagnostic loop logging a `CRITICAL` error every 10 seconds (and rapid-blinking `STATUS_LED_PIN` if enabled).

Invoke https://markusthieme.github.io/ESP32-MicroPython-Config-Editor/ on a browser supporting the WebUSB API (Edge, Chrome), connect the ESP32 NodeMCU with a USB cable and click "Connect ESP32". Configure the WiFi, enter a hostname, and configure the API by entering a URL that will be invoked when an alarm (water) is detected and when the alarm is no longer actrive (dry again). For example, configure a Telegram bot as explained here: https://core.telegram.org/bots/tutorial.

Copy `config.example.json` to a local `config.json` (gitignored) and fill in real values:

```json
{
  "WIFI_SSID": "MyHomeWiFi",
  "WIFI_PASSWORD": "MyWiFiPassword",
  "HOSTNAME": "water-sensor-1",
  "API_ALARM_1": "https://api.callmebot.com/whatsapp.php?phone=491510000000&text=WATER+LEAK+DETECTED&apikey=123456",
  "API_ALARM_END_1": "https://api.callmebot.com/whatsapp.php?phone=491510000000&text=WATER+LEAK+CLEARED&apikey=123456",
  "ENABLE_WDT": true
}
```

Set `"API_ALARM_END_1": ""` to disable all-clear notifications.

## Safe Deployment with `mpremote`

> **CRITICAL**: Always inspect the ESP32-C6 filesystem with `mpremote fs ls` before uploading. **Never** overwrite an existing `/config.json` on the device.

```powershell
# 1. Check connected devices and existing files on the ESP32-C6
python -m mpremote devs
python -m mpremote connect COM11 fs ls

# 2. Upload config.json ONLY during initial provisioning when /config.json does not exist
python -m mpremote connect COM11 fs cp config.json :config.json

# 3. Upload firmware and reset
python -m mpremote connect COM11 fs cp main.py :main.py
python -m mpremote connect COM11 reset
```

### Maintenance When Hardware WDT Is Enabled

Reset the board and connect within the 5-second startup grace window before `machine.WDT` arms:

```powershell
python -m mpremote connect COM11 reset
python -m mpremote connect COM11 fs cp main.py :main.py
```

## Running Host Unit Tests

```powershell
python -m unittest discover -s tests -v
```
