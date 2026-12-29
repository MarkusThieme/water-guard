"""Water Guard - Production MicroPython water-leak alarm firmware for ESP32-C6-WROOM-1.

Designed for months-long unattended operation on ESP32-C6 (RISC-V, 2.4 GHz Wi-Fi 6) with:
- Deterministic, rollover-safe non-blocking superloop (ticks_ms / ticks_diff)
- 3-sample x 5.0 s (15 s window) symmetric DRY <-> WET sensor debounce on GPIO 21
- Resilient HTTPS GET webhook delivery with rate-limit gap & cancellation on clear
- Non-blocking Wi-Fi STA supervisor with 25 s attempt window, stepped backoff & 120 s radio cycle
- Strict 15 s socket/wall-clock timeout, unverified TLS (CERT_NONE), finally cleanup & gc.collect()
- Flash-wear-safe JSON schema sync, strict fail-loud config validation & 60 s hardware WDT
"""

import gc
import json
import os
import socket
import ssl
import sys
import time

try:
    import machine
except ImportError:  # Host unit-testing fallback
    machine = None

try:
    import network
except ImportError:  # Host unit-testing fallback
    network = None


# ---------------------------------------------------------------------------
# Rollover-safe time helpers (MicroPython native with CPython test fallback)
# ---------------------------------------------------------------------------
if hasattr(time, "ticks_ms"):
    ticks_ms = time.ticks_ms
    ticks_add = time.ticks_add
    ticks_diff = time.ticks_diff
    sleep_ms = time.sleep_ms
else:
    _TICKS_PERIOD = 1 << 30
    _TICKS_MAX = _TICKS_PERIOD - 1
    _TICKS_HALFPERIOD = _TICKS_PERIOD >> 1

    def ticks_ms():
        return int(time.monotonic() * 1000) & _TICKS_MAX

    def ticks_add(ticks, delta):
        return (ticks + delta) & _TICKS_MAX

    def ticks_diff(ticks1, ticks2):
        return ((ticks1 - ticks2 + _TICKS_HALFPERIOD) & _TICKS_MAX) - _TICKS_HALFPERIOD

    def sleep_ms(ms):
        time.sleep(max(0, ms) / 1000.0)


# ---------------------------------------------------------------------------
# Hardware & Timing Constants (ESP32-C6-WROOM-1)
# ---------------------------------------------------------------------------
# ESP32-C6-WROOM-1 exposes user GPIOs 0..23 (GPIOs 24..30 are reserved for internal SPI flash;
# GPIOs 12..13 are native USB D-/D+; GPIOs 16..17 are UART0 TX/RX; GPIO 8 is onboard WS2812 RGB).
ESP32C6_MAX_USER_GPIO = 23
ESP32C6_SPI_FLASH_GPIOS = (24, 25, 26, 27, 28, 29, 30)

SENSOR_PIN = 21          # Active-low open-collector sensor on GPIO 21 (LOW=water, HIGH=dry)
STATUS_LED_PIN = None    # Optional discrete mono status LED GPIO (None on ESP32-C6-WROOM-1)

CONFIG_FILE = "/config.json"
CONFIG_SCHEMA_FILE = "/config.schema.json"

LOOP_TICK_MS = 250               # Superloop cadence (250-500 ms requirement)
SAMPLE_INTERVAL_MS = 5000        # Poll sensor every 5.0 s
DEBOUNCE_SAMPLES = 3             # 3 consecutive samples = 15.0 s window

ALARM_TARGET_DELIVERIES = 3      # 3 total successful API_ALARM_1 GET deliveries
ALARM_INTERVAL_MS = 60000        # 60 s between alarm deliveries & min rate-limit gap
ALARM_RETRY_INTERVAL_MS = 20000  # 20 s retry on failed API_ALARM_1 delivery
ALARM_END_RETRY_INTERVAL_MS = 30000  # 30 s retry on failed API_ALARM_END_1
ALARM_END_MAX_ATTEMPTS = 5       # Max total attempts for API_ALARM_END_1

WIFI_ATTEMPT_TIMEOUT_MS = 25000  # Allow >= 20 s per association/DHCP attempt
WIFI_BACKOFF_STEPS_MS = (5000, 10000, 20000, 40000, 60000)
WIFI_RADIO_RESET_MS = 120000     # Cycle radio if disconnected continuously > 120 s
WIFI_RADIO_OFF_DELAY_MS = 1000   # Non-blocking radio-off dwell time during cycle

HTTP_TIMEOUT_S = 15              # Socket timeout in seconds
HTTP_DEADLINE_MS = 15000         # Overall wall-clock budget per HTTP request

WDT_STARTUP_GRACE_MS = 5000      # 5 s REPL / mpremote maintenance grace period
WDT_TIMEOUT_MS = 60000           # 60 s hardware watchdog timeout

DIAG_LOG_INTERVAL_MS = 10000     # Fail-loud CRITICAL log interval (10 s)
DIAG_BLINK_INTERVAL_MS = 200     # Rapid blink interval on config error (200 ms)
IDLE_GC_INTERVAL_MS = 60000      # Periodic heap defragmentation interval (60 s)

STATE_DRY = "DRY"
STATE_WET = "WET"
TRANSITION_NONE = None
TRANSITION_DRY_TO_WET = "DRY_TO_WET"
TRANSITION_WET_TO_DRY = "WET_TO_DRY"


# ---------------------------------------------------------------------------
# Configuration Schema & Strict Fail-Loud Validation
# ---------------------------------------------------------------------------
CONFIG_SCHEMA_DICT = {
    "$schema": "http://json-schema.org/draft-07/schema#",
    "title": "Water Guard Configuration",
    "description": "Configuration schema for ESP32 Water Guard firmware (/config.json).",
    "type": "object",
    "additionalProperties": False,
    "required": [
        "WIFI_SSID",
        "WIFI_PASSWORD",
        "HOSTNAME",
        "API_ALARM_1",
        "API_ALARM_END_1",
    ],
    "properties": {
        "WIFI_SSID": {
            "type": "string",
            "minLength": 1,
            "description": "2.4 GHz Wi-Fi network SSID.",
        },
        "WIFI_PASSWORD": {
            "type": "string",
            "description": "Wi-Fi password (empty string for open networks).",
        },
        "HOSTNAME": {
            "type": "string",
            "minLength": 1,
            "maxLength": 63,
            "pattern": "^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$",
            "default": "water-sensor-1",
            "description": "Network DHCP hostname configured before activating WLAN.",
        },
        "API_ALARM_1": {
            "type": "string",
            "minLength": 8,
            "pattern": "^https?://\\S+$",
            "description": "HTTP/HTTPS GET webhook URL invoked on confirmed water leak.",
        },
        "API_ALARM_END_1": {
            "type": "string",
            "pattern": "^(|https?://\\S+)$",
            "description": "Optional HTTP/HTTPS GET webhook URL invoked on all-clear (empty string disables).",
        },
        "ENABLE_WDT": {
            "type": "boolean",
            "default": True,
            "description": "Enable 60 s hardware watchdog timer after 5 s startup grace period.",
        },
    },
}

CONFIG_SCHEMA_JSON = """{
  "$schema": "http://json-schema.org/draft-07/schema#",
  "title": "Water Guard Configuration",
  "description": "Configuration schema for ESP32 Water Guard firmware (/config.json).",
  "type": "object",
  "additionalProperties": false,
  "required": [
    "WIFI_SSID",
    "WIFI_PASSWORD",
    "HOSTNAME",
    "API_ALARM_1",
    "API_ALARM_END_1"
  ],
  "properties": {
    "WIFI_SSID": {
      "type": "string",
      "minLength": 1,
      "description": "2.4 GHz Wi-Fi network SSID."
    },
    "WIFI_PASSWORD": {
      "type": "string",
      "description": "Wi-Fi password (empty string for open networks)."
    },
    "HOSTNAME": {
      "type": "string",
      "minLength": 1,
      "maxLength": 63,
      "pattern": "^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$",
      "default": "water-sensor-1",
      "description": "Network DHCP hostname configured before activating WLAN."
    },
    "API_ALARM_1": {
      "type": "string",
      "minLength": 8,
      "pattern": "^https?://\\\\S+$",
      "description": "HTTP/HTTPS GET webhook URL invoked on confirmed water leak."
    },
    "API_ALARM_END_1": {
      "type": "string",
      "pattern": "^(|https?://\\\\S+)$",
      "description": "Optional HTTP/HTTPS GET webhook URL invoked on all-clear (empty string disables)."
    },
    "ENABLE_WDT": {
      "type": "boolean",
      "default": true,
      "description": "Enable 60 s hardware watchdog timer after 5 s startup grace period."
    }
  }
}
"""

_ALLOWED_CONFIG_KEYS = (
    "WIFI_SSID",
    "WIFI_PASSWORD",
    "HOSTNAME",
    "API_ALARM_1",
    "API_ALARM_END_1",
    "ENABLE_WDT",
)

_REQUIRED_CONFIG_KEYS = (
    "WIFI_SSID",
    "WIFI_PASSWORD",
    "HOSTNAME",
    "API_ALARM_1",
    "API_ALARM_END_1",
)

_DUMMY_SSID_EXACT = (
    "your_wifi_ssid",
    "your-wifi-ssid",
    "your_ssid",
    "your-ssid",
    "wifi_ssid",
    "my_wifi_ssid",
    "ssid",
    "changeme",
    "replace_me",
    "replaceme",
    "placeholder",
    "example",
    "example_ssid",
    "todo",
    "dummy",
)

_DUMMY_SSID_SUBSTRINGS = (
    "your_wifi",
    "your-wifi",
    "<wifi",
    "<ssid",
)

_DUMMY_URL_SUBSTRINGS = (
    "your_phone",
    "your-phone",
    "your_api_key",
    "your-api-key",
    "your_apikey",
    "your-apikey",
    "your_token",
    "your-token",
    "your_webhook",
    "your-webhook",
    "insert_api_key",
    "changeme",
    "replace_me",
    "replaceme",
    "<phone",
    "<api_key",
    "<apikey",
)

_DUMMY_URL_HOSTS = (
    "example.com",
    "www.example.com",
    "api.example.com",
    "example.org",
    "example.net",
    "your-server.com",
    "your_server",
)


class ConfigError(ValueError):
    """Raised when /config.json is missing, unreadable, malformed, or unconfigured."""


def log(level, component, msg):
    """Emit a deterministic, allocation-light timestamped log line."""
    print("[{:>10d} ms] [{}] [{}] {}".format(ticks_ms(), level, component, msg))


def feed_wdt(wdt):
    """Safely feed the hardware watchdog if enabled."""
    if wdt is not None:
        wdt.feed()


def format_reset_cause():
    """Return a clear human-readable description of machine.reset_cause()."""
    if machine is None or not hasattr(machine, "reset_cause"):
        return "UNKNOWN (host environment)"
    cause = machine.reset_cause()
    names = (
        "PWRON_RESET",
        "HARD_RESET",
        "WDT_RESET",
        "DEEPSLEEP_RESET",
        "SOFT_RESET",
        "BROWN_OUT_RESET",
    )
    for name in names:
        val = getattr(machine, name, None)
        if val is not None and cause == val:
            return "{} ({})".format(name, cause)
    return "RESET_CAUSE_{}".format(cause)


def ensure_config_schema(schema_path=CONFIG_SCHEMA_FILE):
    """Sync /config.schema.json to flash ONLY when missing or content differs."""
    existing = None
    try:
        with open(schema_path, "r") as f:
            existing = f.read()
    except OSError:
        existing = None

    if existing == CONFIG_SCHEMA_JSON:
        log("INFO", "CFG", "Schema {} is up to date (no flash write)".format(schema_path))
        return False

    try:
        with open(schema_path, "w") as f:
            f.write(CONFIG_SCHEMA_JSON)
        log("INFO", "CFG", "Updated schema file {}".format(schema_path))
        return True
    except OSError as exc:
        log("ERROR", "CFG", "Failed writing {}: {}".format(schema_path, exc))
        return False


def validate_field_type(key, value, expected_type):
    """Strictly check field type with isinstance, rejecting bool for numeric types."""
    if expected_type in (int, float) or expected_type == (int, float):
        if isinstance(value, bool) or not isinstance(value, expected_type):
            raise ConfigError(
                "Field '{}' must be numeric (got {})".format(key, type(value).__name__)
            )
        return
    if expected_type is bool:
        if not isinstance(value, bool):
            raise ConfigError(
                "Field '{}' must be boolean (got {})".format(key, type(value).__name__)
            )
        return
    if not isinstance(value, expected_type):
        raise ConfigError(
            "Field '{}' must be {} (got {})".format(
                key, expected_type.__name__, type(value).__name__
            )
        )


def is_valid_hostname(hostname):
    """Validate RFC 1123 single-label hostname (1..63 ASCII alnum/hyphen chars)."""
    if not isinstance(hostname, str):
        return False
    length = len(hostname)
    if length < 1 or length > 63:
        return False
    if hostname[0] == "-" or hostname[-1] == "-":
        return False
    for ch in hostname:
        code = ord(ch)
        is_alnum = (48 <= code <= 57) or (65 <= code <= 90) or (97 <= code <= 122)
        if not (is_alnum or ch == "-"):
            return False
    return True


def parse_http_url(url):
    """Parse an http:// or https:// URL into (scheme, host, port, path_and_query)."""
    if not isinstance(url, str) or not url:
        raise ValueError("URL must be a non-empty string")
    for ch in url:
        if ord(ch) <= 32:
            raise ValueError("URL must not contain whitespace or control characters")

    if url.startswith("https://"):
        scheme = "https"
        default_port = 443
        rest = url[8:]
    elif url.startswith("http://"):
        scheme = "http"
        default_port = 80
        rest = url[7:]
    else:
        raise ValueError("URL must start with 'https://' or 'http://'")

    slash_idx = rest.find("/")
    query_idx = rest.find("?")
    if slash_idx == -1 and query_idx == -1:
        authority = rest
        target = "/"
    elif slash_idx != -1 and (query_idx == -1 or slash_idx < query_idx):
        authority = rest[:slash_idx]
        target = rest[slash_idx:]
    else:
        authority = rest[:query_idx]
        target = "/" + rest[query_idx:]

    if not authority or "@" in authority:
        raise ValueError("URL authority/host is invalid")

    if ":" in authority:
        host_part, port_str = authority.rsplit(":", 1)
        if not host_part or not port_str:
            raise ValueError("URL host or port is empty")
        for ch in port_str:
            if not (48 <= ord(ch) <= 57):
                raise ValueError("URL port must be numeric")
        port = int(port_str)
        if port < 1 or port > 65535:
            raise ValueError("URL port out of range (1..65535)")
    else:
        host_part = authority
        port = default_port

    return scheme, host_part, port, target


def redact_url(url):
    """Return scheme://host[:port]/path with query parameters redacted for safe logging."""
    try:
        scheme, host, port, target = parse_http_url(url)
        default_port = 443 if scheme == "https" else 80
        port_suffix = "" if port == default_port else ":{}".format(port)
        q_idx = target.find("?")
        if q_idx != -1:
            clean_target = target[:q_idx] + "?<redacted>"
        else:
            clean_target = target
        return "{}://{}{}{}".format(scheme, host, port_suffix, clean_target)
    except Exception:
        return "<invalid-url>"


def _is_placeholder_ssid(ssid):
    lowered = ssid.strip().lower()
    if lowered in _DUMMY_SSID_EXACT:
        return True
    for token in _DUMMY_SSID_SUBSTRINGS:
        if token in lowered:
            return True
    return False


def _is_placeholder_url(url, host):
    lowered = url.lower()
    for token in _DUMMY_URL_SUBSTRINGS:
        if token in lowered:
            return True
    host_lower = host.lower()
    if host_lower in _DUMMY_URL_HOSTS:
        return True
    if host_lower.endswith(".example") or host_lower.endswith(".invalid"):
        return True
    return False


def load_config(config_path=CONFIG_FILE):
    """Read and strictly validate /config.json against the Water Guard schema contract."""
    try:
        with open(config_path, "r") as f:
            raw = f.read()
    except OSError as exc:
        raise ConfigError("Missing or unreadable {}: {}".format(config_path, exc))

    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise ConfigError("Malformed JSON in {}: {}".format(config_path, exc))

    if not isinstance(data, dict):
        raise ConfigError("{} root must be a JSON object".format(config_path))

    for key in data:
        if key not in _ALLOWED_CONFIG_KEYS:
            raise ConfigError("Unexpected property '{}' in {}".format(key, config_path))

    for req_key in _REQUIRED_CONFIG_KEYS:
        if req_key not in data:
            raise ConfigError("Missing required property '{}' in {}".format(req_key, config_path))

    ssid = data["WIFI_SSID"]
    validate_field_type("WIFI_SSID", ssid, str)
    if len(ssid.strip()) == 0:
        raise ConfigError("Field 'WIFI_SSID' must not be empty")
    if _is_placeholder_ssid(ssid):
        raise ConfigError(
            "Field 'WIFI_SSID' still contains dummy placeholder value '{}'".format(ssid)
        )

    password = data["WIFI_PASSWORD"]
    validate_field_type("WIFI_PASSWORD", password, str)

    hostname = data["HOSTNAME"]
    validate_field_type("HOSTNAME", hostname, str)
    if not is_valid_hostname(hostname):
        raise ConfigError(
            "Field 'HOSTNAME' must be a valid non-empty RFC 1123 hostname (got '{}')".format(
                hostname
            )
        )

    alarm_url = data["API_ALARM_1"]
    validate_field_type("API_ALARM_1", alarm_url, str)
    try:
        _, alarm_host, _, _ = parse_http_url(alarm_url)
    except ValueError as exc:
        raise ConfigError("Field 'API_ALARM_1' invalid: {}".format(exc))
    if _is_placeholder_url(alarm_url, alarm_host):
        raise ConfigError("Field 'API_ALARM_1' still contains dummy placeholder values")

    alarm_end_url = data["API_ALARM_END_1"]
    validate_field_type("API_ALARM_END_1", alarm_end_url, str)
    if alarm_end_url != "":
        try:
            _, end_host, _, _ = parse_http_url(alarm_end_url)
        except ValueError as exc:
            raise ConfigError("Field 'API_ALARM_END_1' invalid: {}".format(exc))
        if _is_placeholder_url(alarm_end_url, end_host):
            raise ConfigError(
                "Field 'API_ALARM_END_1' still contains dummy placeholder values"
            )

    enable_wdt = data.get("ENABLE_WDT", True)
    validate_field_type("ENABLE_WDT", enable_wdt, bool)

    return {
        "WIFI_SSID": ssid,
        "WIFI_PASSWORD": password,
        "HOSTNAME": hostname,
        "API_ALARM_1": alarm_url,
        "API_ALARM_END_1": alarm_end_url,
        "ENABLE_WDT": enable_wdt,
    }


def run_diagnostic_idle_loop(error_message, status_led=None, wdt=None, max_iterations=None):
    """Fail-loud safe idle loop: log CRITICAL every 10 s and rapid-blink STATUS_LED_PIN."""
    now_ms = ticks_ms()
    log(
        "CRITICAL",
        "CFG",
        "Configuration invalid ({}) - Provision {} (see {}) and reset device.".format(
            error_message, CONFIG_FILE, CONFIG_SCHEMA_FILE
        ),
    )
    last_log_ms = now_ms
    led_state = 0
    iterations = 0

    while True:
        feed_wdt(wdt)
        now_ms = ticks_ms()

        if status_led is not None:
            led_state ^= 1
            status_led.value(led_state)

        if ticks_diff(now_ms, last_log_ms) >= DIAG_LOG_INTERVAL_MS:
            log(
                "CRITICAL",
                "CFG",
                "Configuration invalid ({}) - Waiting in diagnostic safe mode.".format(
                    error_message
                ),
            )
            last_log_ms = now_ms

        iterations += 1
        if max_iterations is not None and iterations >= max_iterations:
            return

        sleep_ms(DIAG_BLINK_INTERVAL_MS)


# ---------------------------------------------------------------------------
# Sensor Sampling & Symmetric 3-Sample Debounce State Machine
# ---------------------------------------------------------------------------
class SensorDebouncer:
    """Symmetric 3-sample debounce state machine initialized to DRY at boot."""

    def __init__(self, required_samples=DEBOUNCE_SAMPLES):
        self.required_samples = required_samples
        self.confirmed_state = STATE_DRY
        self.consecutive_count = 0

    def process_sample(self, is_wet_sample):
        """Feed one sensor sample (True=LOW/water, False=HIGH/dry) and return transition."""
        sampled_state = STATE_WET if is_wet_sample else STATE_DRY

        if sampled_state == self.confirmed_state:
            if self.consecutive_count != 0:
                log(
                    "INFO",
                    "SENSOR",
                    "Debounce counter reset to 0 on {} sample (confirmed={})".format(
                        sampled_state, self.confirmed_state
                    ),
                )
            self.consecutive_count = 0
            return TRANSITION_NONE

        self.consecutive_count += 1
        log(
            "INFO",
            "SENSOR",
            "Opposite sample {} ({}/{}) while confirmed={}".format(
                sampled_state,
                self.consecutive_count,
                self.required_samples,
                self.confirmed_state,
            ),
        )

        if self.consecutive_count >= self.required_samples:
            prev_state = self.confirmed_state
            self.confirmed_state = sampled_state
            self.consecutive_count = 0
            transition = (
                TRANSITION_DRY_TO_WET
                if sampled_state == STATE_WET
                else TRANSITION_WET_TO_DRY
            )
            log(
                "WARN" if sampled_state == STATE_WET else "INFO",
                "SENSOR",
                "CONFIRMED STATE TRANSITION: {} -> {}".format(prev_state, sampled_state),
            )
            return transition

        return TRANSITION_NONE


# ---------------------------------------------------------------------------
# Memory-Safe HTTP/HTTPS GET Client (15 s timeout, CERT_NONE, finally cleanup)
# ---------------------------------------------------------------------------
def _is_ipv4_literal(host):
    parts = host.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part or len(part) > 3:
            return False
        for ch in part:
            if not (48 <= ord(ch) <= 57):
                return False
        if int(part) > 255:
            return False
    return True


def _wrap_tls_cert_none(raw_sock, host):
    sni_host = None if _is_ipv4_literal(host) else host
    if hasattr(ssl, "SSLContext") and hasattr(ssl, "PROTOCOL_TLS_CLIENT"):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.verify_mode = ssl.CERT_NONE
        return ctx.wrap_socket(raw_sock, server_hostname=sni_host)
    try:
        return ssl.wrap_socket(raw_sock, server_hostname=sni_host, cert_reqs=ssl.CERT_NONE)
    except TypeError:
        return ssl.wrap_socket(raw_sock, server_hostname=sni_host)


def _stream_write_all(stream, payload, start_ms):
    if hasattr(stream, "write"):
        mv = memoryview(payload)
        total = 0
        length = len(payload)
        while total < length:
            if ticks_diff(ticks_ms(), start_ms) >= HTTP_DEADLINE_MS:
                raise OSError("HTTP write exceeded 15s deadline")
            written = stream.write(mv[total:])
            if written is None or written <= 0:
                raise OSError("Socket write returned {}".format(written))
            total += written
    else:
        stream.sendall(payload)


def _stream_read_chunk(stream, max_bytes):
    if hasattr(stream, "read"):
        return stream.read(max_bytes)
    return stream.recv(max_bytes)


def http_get(url, wdt=None, timeout_s=HTTP_TIMEOUT_S):
    """Perform a zero-leak outbound HTTP/HTTPS GET request.

    Returns (is_2xx: bool, status_code: int | None, error: str | None).
    """
    raw_sock = None
    tls_sock = None
    status_code = None
    start_ms = ticks_ms()

    feed_wdt(wdt)
    gc.collect()

    try:
        scheme, host, port, target = parse_http_url(url)
        default_port = 443 if scheme == "https" else 80
        host_header = host if port == default_port else "{}:{}".format(host, port)

        addr_list = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        if not addr_list:
            raise OSError("DNS lookup returned empty result")

        af, socktype, proto, _, sockaddr = addr_list[0]
        raw_sock = socket.socket(af, socktype, proto)
        raw_sock.settimeout(timeout_s)

        feed_wdt(wdt)
        raw_sock.connect(sockaddr)

        active_stream = raw_sock
        if scheme == "https":
            if ticks_diff(ticks_ms(), start_ms) >= HTTP_DEADLINE_MS:
                raise OSError("HTTPS handshake deadline exceeded")
            feed_wdt(wdt)
            tls_sock = _wrap_tls_cert_none(raw_sock, host)
            active_stream = tls_sock

        request_bytes = (
            "GET {} HTTP/1.1\r\n"
            "Host: {}\r\n"
            "User-Agent: WaterGuard-ESP32C6/1.0\r\n"
            "Accept: */*\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).format(target, host_header).encode("utf-8")

        feed_wdt(wdt)
        _stream_write_all(active_stream, request_bytes, start_ms)

        # Read bounded response prefix (up to 1024 bytes) to extract HTTP status line
        # without risking unbounded readline() RAM growth or slow-loris WDT stalls.
        response_buf = bytearray()
        while len(response_buf) < 1024:
            if ticks_diff(ticks_ms(), start_ms) >= HTTP_DEADLINE_MS:
                raise OSError("HTTP response read exceeded 15s deadline")
            feed_wdt(wdt)
            chunk = _stream_read_chunk(active_stream, 256)
            if not chunk:
                break
            response_buf.extend(chunk)
            if b"\n" in response_buf:
                break

        if not response_buf:
            raise OSError("Empty HTTP response from server")

        line_end = response_buf.find(b"\n")
        first_line = (
            bytes(response_buf[:line_end]) if line_end != -1 else bytes(response_buf)
        ).strip()
        parts = first_line.split()
        if len(parts) < 2 or not parts[0].startswith(b"HTTP/"):
            raise OSError("Malformed HTTP status line: {}".format(repr(first_line[:64])))

        status_code = int(parts[1])
        if 200 <= status_code < 300:
            return True, status_code, None
        return False, status_code, "HTTP status {}".format(status_code)

    except Exception as exc:
        return False, status_code, "{}: {}".format(type(exc).__name__, exc)

    finally:
        if tls_sock is not None:
            try:
                tls_sock.close()
            except Exception:
                pass
        if raw_sock is not None:
            try:
                raw_sock.close()
            except Exception:
                pass
        tls_sock = None
        raw_sock = None
        gc.collect()
        feed_wdt(wdt)


# ---------------------------------------------------------------------------
# Alarm & All-Clear Webhook Notification Scheduler
# ---------------------------------------------------------------------------
class NotificationManager:
    """Manages resilient API_ALARM_1 and API_ALARM_END_1 webhook deliveries.

    All internal ticks_ms deadlines are cleared to None immediately once elapsed,
    preventing 30-bit ticks_diff half-period (~6.2 day) overflow over months of uptime.
    """

    def __init__(self, alarm_url, alarm_end_url, wdt=None):
        self.alarm_url = alarm_url
        self.alarm_end_url = alarm_end_url
        self.wdt = wdt

        # Alarm state (active only while confirmed state is WET and < 3 deliveries)
        self.alarm_active = False
        self.alarm_delivered_count = 0
        self.alarm_attempts_in_episode = 0
        self.alarm_next_due_ms = None      # None while alarm_active => due immediately
        self.alarm_cooldown_until_ms = None  # Enforces >= 60 s gap between 2xx deliveries

        # All-clear state (active after WET -> DRY if configured & alarm attempted/delivered)
        self.end_active = False
        self.end_attempts_made = 0
        self.end_next_due_ms = None        # None while end_active => due immediately

    def _refresh_timers(self, now_ms):
        """Expire elapsed deadlines to None so no timestamp ever ages past 60 seconds."""
        if (
            self.alarm_cooldown_until_ms is not None
            and ticks_diff(now_ms, self.alarm_cooldown_until_ms) >= 0
        ):
            self.alarm_cooldown_until_ms = None

        if (
            self.alarm_next_due_ms is not None
            and ticks_diff(now_ms, self.alarm_next_due_ms) >= 0
        ):
            self.alarm_next_due_ms = None

        if (
            self.end_next_due_ms is not None
            and ticks_diff(now_ms, self.end_next_due_ms) >= 0
        ):
            self.end_next_due_ms = None

    def on_wet_confirmed(self, now_ms):
        """Handle confirmed DRY -> WET transition."""
        self._refresh_timers(now_ms)

        if self.end_active:
            log("INFO", "NOTIFY", "Cancelled pending API_ALARM_END_1 retry on new WET state")
            self.end_active = False
            self.end_attempts_made = 0
            self.end_next_due_ms = None

        self.alarm_active = True
        self.alarm_delivered_count = 0
        self.alarm_attempts_in_episode = 0
        self.alarm_next_due_ms = None  # Attempt 1 due immediately (subject to 60 s rate limit)
        log(
            "WARN",
            "NOTIFY",
            "Scheduled {} API_ALARM_1 deliveries to {}".format(
                ALARM_TARGET_DELIVERIES, redact_url(self.alarm_url)
            ),
        )

    def on_dry_confirmed(self, now_ms):
        """Handle confirmed WET -> DRY transition."""
        self._refresh_timers(now_ms)

        had_alarm_activity = (
            self.alarm_delivered_count > 0 or self.alarm_attempts_in_episode > 0
        )

        if self.alarm_active:
            remaining = ALARM_TARGET_DELIVERIES - self.alarm_delivered_count
            log(
                "INFO",
                "NOTIFY",
                "Cancelled {} remaining API_ALARM_1 delivery(s) on WET -> DRY".format(
                    remaining
                ),
            )
        self.alarm_active = False
        self.alarm_delivered_count = 0
        self.alarm_attempts_in_episode = 0
        self.alarm_next_due_ms = None

        if not self.alarm_end_url:
            log("INFO", "NOTIFY", "API_ALARM_END_1 is empty; skipping all-clear webhook")
            return

        if not had_alarm_activity:
            log(
                "INFO",
                "NOTIFY",
                "No API_ALARM_1 delivery/attempt occurred during wet episode; skipping all-clear",
            )
            return

        self.end_active = True
        self.end_attempts_made = 0
        self.end_next_due_ms = None  # Attempt 1 due immediately once Wi-Fi is connected
        log(
            "INFO",
            "NOTIFY",
            "Scheduled API_ALARM_END_1 notification to {}".format(
                redact_url(self.alarm_end_url)
            ),
        )

    def step(self, now_ms, wifi_connected, http_get_fn=http_get):
        """Execute at most one due webhook HTTP GET per superloop tick."""
        self._refresh_timers(now_ms)

        if not wifi_connected:
            return

        # Priority 1: Active water-leak alarm deliveries while confirmed state is WET
        if self.alarm_active:
            if self.alarm_next_due_ms is None and self.alarm_cooldown_until_ms is None:
                self.alarm_attempts_in_episode += 1
                target_num = self.alarm_delivered_count + 1
                log(
                    "INFO",
                    "NOTIFY",
                    "Sending API_ALARM_1 ({}/{}, attempt #{}) -> {}".format(
                        target_num,
                        ALARM_TARGET_DELIVERIES,
                        self.alarm_attempts_in_episode,
                        redact_url(self.alarm_url),
                    ),
                )
                call_start_tick = ticks_ms()
                ok, status, err = http_get_fn(self.alarm_url, wdt=self.wdt)
                call_elapsed_ms = max(0, ticks_diff(ticks_ms(), call_start_tick))
                done_ms = ticks_add(now_ms, call_elapsed_ms)
                self._refresh_timers(done_ms)

                if ok:
                    self.alarm_delivered_count += 1
                    self.alarm_cooldown_until_ms = ticks_add(done_ms, ALARM_INTERVAL_MS)
                    log(
                        "INFO",
                        "NOTIFY",
                        "API_ALARM_1 delivery {}/{} succeeded (HTTP {})".format(
                            self.alarm_delivered_count,
                            ALARM_TARGET_DELIVERIES,
                            status,
                        ),
                    )
                    if self.alarm_delivered_count >= ALARM_TARGET_DELIVERIES:
                        self.alarm_active = False
                        self.alarm_next_due_ms = None
                        log("INFO", "NOTIFY", "Completed all 3 API_ALARM_1 deliveries")
                    else:
                        self.alarm_next_due_ms = ticks_add(done_ms, ALARM_INTERVAL_MS)
                else:
                    self.alarm_next_due_ms = ticks_add(done_ms, ALARM_RETRY_INTERVAL_MS)
                    log(
                        "WARN",
                        "NOTIFY",
                        "API_ALARM_1 delivery {}/{} failed ({}); retrying in {} s".format(
                            target_num,
                            ALARM_TARGET_DELIVERIES,
                            err,
                            ALARM_RETRY_INTERVAL_MS // 1000,
                        ),
                    )
            return

        # Priority 2: All-clear notification while confirmed state is DRY
        if self.end_active and self.end_next_due_ms is None:
            self.end_attempts_made += 1
            log(
                "INFO",
                "NOTIFY",
                "Sending API_ALARM_END_1 (attempt {}/{}) -> {}".format(
                    self.end_attempts_made,
                    ALARM_END_MAX_ATTEMPTS,
                    redact_url(self.alarm_end_url),
                ),
            )
            call_start_tick = ticks_ms()
            ok, status, err = http_get_fn(self.alarm_end_url, wdt=self.wdt)
            call_elapsed_ms = max(0, ticks_diff(ticks_ms(), call_start_tick))
            done_ms = ticks_add(now_ms, call_elapsed_ms)
            self._refresh_timers(done_ms)

            if ok:
                log(
                    "INFO",
                    "NOTIFY",
                    "API_ALARM_END_1 succeeded on attempt {}/{} (HTTP {})".format(
                        self.end_attempts_made, ALARM_END_MAX_ATTEMPTS, status
                    ),
                )
                self.end_active = False
                self.end_attempts_made = 0
                self.end_next_due_ms = None
            elif self.end_attempts_made >= ALARM_END_MAX_ATTEMPTS:
                log(
                    "ERROR",
                    "NOTIFY",
                    "API_ALARM_END_1 failed after {}/{} attempts ({}); giving up".format(
                        self.end_attempts_made, ALARM_END_MAX_ATTEMPTS, err
                    ),
                )
                self.end_active = False
                self.end_next_due_ms = None
            else:
                self.end_next_due_ms = ticks_add(done_ms, ALARM_END_RETRY_INTERVAL_MS)
                log(
                    "WARN",
                    "NOTIFY",
                    "API_ALARM_END_1 attempt {}/{} failed ({}); retrying in {} s".format(
                        self.end_attempts_made,
                        ALARM_END_MAX_ATTEMPTS,
                        err,
                        ALARM_END_RETRY_INTERVAL_MS // 1000,
                    ),
                )


# ---------------------------------------------------------------------------
# Non-Blocking Wi-Fi STA Supervisor
# ---------------------------------------------------------------------------
class WifiSupervisor:
    """Non-blocking ESP32 WLAN STA state machine for months-long uptime.

    - Configures network.hostname(HOSTNAME) BEFORE wlan.active(True)
    - Preserves default ESP32 modem power-saving (never sets PM_NONE)
    - Never invokes wlan.connect() while STAT_CONNECTING is in progress
    - Allows >= 20 s (25 s) per connection attempt, applies stepped backoff on failure
    - Power-cycles wlan.active(False) -> 1 s non-blocking delay -> wlan.active(True)
      when continuously disconnected for > 120 seconds
    """

    STATE_UNINIT = "UNINIT"
    STATE_IDLE = "IDLE"
    STATE_CONNECTING = "CONNECTING"
    STATE_BACKOFF = "BACKOFF"
    STATE_CYCLING_OFF = "CYCLING_OFF"
    STATE_CONNECTED = "CONNECTED"

    def __init__(self, ssid, password, hostname, wlan=None, net_mod=None):
        self.ssid = ssid
        self.password = password
        self.hostname = hostname
        self.net_mod = network if net_mod is None else net_mod
        self.wlan = wlan

        self.state = self.STATE_UNINIT
        self.failure_count = 0
        self.attempt_started_ms = None
        self.backoff_until_ms = None
        self.cycle_anchor_ms = None
        self.cycle_off_started_ms = None

        self._stat_connecting = getattr(self.net_mod, "STAT_CONNECTING", 1001)
        self._terminal_fail_statuses = self._collect_fail_statuses()

    def _collect_fail_statuses(self):
        if self.net_mod is None:
            return ()
        names = (
            "STAT_WRONG_PASSWORD",
            "STAT_NO_AP_FOUND",
            "STAT_CONNECT_FAIL",
            "STAT_ASSOC_FAIL",
            "STAT_BEACON_TIMEOUT",
            "STAT_HANDSHAKE_TIMEOUT",
            "STAT_NO_AP_FOUND_W_COMPATIBLE_SECURITY",
            "STAT_NO_AP_FOUND_IN_AUTHMODE_THRESHOLD",
            "STAT_NO_AP_FOUND_IN_RSSI_THRESHOLD",
        )
        codes = []
        for name in names:
            val = getattr(self.net_mod, name, None)
            if val is not None:
                codes.append(val)
        return tuple(codes)

    def _configure_hostname_and_activate(self):
        if self.net_mod is not None and hasattr(self.net_mod, "hostname"):
            self.net_mod.hostname(self.hostname)

        if self.wlan is None:
            wlan_cls = self.net_mod.WLAN
            # Ensure rogue AP interface is disabled if active on fresh flash
            if_ap = getattr(wlan_cls, "IF_AP", getattr(self.net_mod, "AP_IF", None))
            if if_ap is not None:
                try:
                    ap = wlan_cls(if_ap)
                    if ap.active():
                        ap.active(False)
                except Exception:
                    pass
            if_sta = getattr(wlan_cls, "IF_STA", getattr(self.net_mod, "STA_IF", 0))
            self.wlan = wlan_cls(if_sta)

        self.wlan.active(True)
        # Note: Default modem power-saving is intentionally left untouched (no PM_NONE).

    def is_connected(self):
        return self.wlan is not None and bool(self.wlan.isconnected())

    def _on_connected(self):
        if self.state != self.STATE_CONNECTED:
            ip_info = "unknown"
            try:
                ip_info = self.wlan.ifconfig()[0]
            except Exception:
                pass
            log(
                "INFO",
                "WIFI",
                "Connected to '{}' (hostname='{}', ip={})".format(
                    self.ssid, self.hostname, ip_info
                ),
            )
        self.state = self.STATE_CONNECTED
        self.failure_count = 0
        self.attempt_started_ms = None
        self.backoff_until_ms = None
        self.cycle_anchor_ms = None
        self.cycle_off_started_ms = None

    def _schedule_backoff(self, now_ms, reason):
        try:
            self.wlan.disconnect()
        except Exception:
            pass
        self.failure_count += 1
        idx = min(self.failure_count - 1, len(WIFI_BACKOFF_STEPS_MS) - 1)
        delay_ms = WIFI_BACKOFF_STEPS_MS[idx]
        self.attempt_started_ms = None
        self.backoff_until_ms = ticks_add(now_ms, delay_ms)
        self.state = self.STATE_BACKOFF
        log(
            "WARN",
            "WIFI",
            "Connection attempt #{} failed ({}); backing off for {} s".format(
                self.failure_count, reason, delay_ms // 1000
            ),
        )

    def _start_connect_attempt(self, now_ms):
        status = None
        try:
            status = self.wlan.status()
        except Exception:
            pass

        if status == self._stat_connecting:
            # Association already in progress; adopt attempt without re-calling connect()
            self.attempt_started_ms = now_ms
            self.state = self.STATE_CONNECTING
            return

        log(
            "INFO",
            "WIFI",
            "Connecting to SSID '{}' (attempt #{})...".format(
                self.ssid, self.failure_count + 1
            ),
        )
        try:
            self.wlan.connect(self.ssid, self.password)
            self.attempt_started_ms = now_ms
            self.state = self.STATE_CONNECTING
        except OSError as exc:
            self._schedule_backoff(now_ms, "connect OSError: {}".format(exc))

    def step(self, now_ms):
        """Advance the Wi-Fi STA state machine without blocking."""
        if self.state == self.STATE_UNINIT:
            self._configure_hostname_and_activate()
            if self.wlan.isconnected():
                self._on_connected()
                return
            self.cycle_anchor_ms = now_ms
            self.state = self.STATE_IDLE

        # Handle non-blocking radio power-cycle dwell period first
        if self.state == self.STATE_CYCLING_OFF:
            if ticks_diff(now_ms, self.cycle_off_started_ms) >= WIFI_RADIO_OFF_DELAY_MS:
                log("INFO", "WIFI", "Re-activating WLAN STA interface after radio reset")
                self._configure_hostname_and_activate()
                self.cycle_off_started_ms = None
                self.cycle_anchor_ms = now_ms
                self.failure_count = 0
                self.backoff_until_ms = None
                self.attempt_started_ms = None
                self.state = self.STATE_IDLE
                self._start_connect_attempt(now_ms)
            return

        # Fast-path check for active IP connection
        if self.wlan.isconnected():
            self._on_connected()
            return

        # Detect drop from previously connected state
        if self.state == self.STATE_CONNECTED:
            log("WARN", "WIFI", "Wi-Fi connection lost; entering recovery")
            self.cycle_anchor_ms = now_ms
            self.failure_count = 0
            self.attempt_started_ms = None
            self.backoff_until_ms = None
            self.state = self.STATE_IDLE

        if self.cycle_anchor_ms is None:
            self.cycle_anchor_ms = now_ms

        # Check > 120 s continuous disconnection threshold for full WLAN radio cycle.
        # Avoid aborting an in-progress STAT_CONNECTING attempt before its 20 s minimum window.
        in_protected_window = (
            self.state == self.STATE_CONNECTING
            and self.attempt_started_ms is not None
            and ticks_diff(now_ms, self.attempt_started_ms) < 20000
        )
        if (
            not in_protected_window
            and ticks_diff(now_ms, self.cycle_anchor_ms) > WIFI_RADIO_RESET_MS
        ):
            log(
                "WARN",
                "WIFI",
                "Disconnected > {} s continuously; cycling WLAN radio off/on".format(
                    WIFI_RADIO_RESET_MS // 1000
                ),
            )
            try:
                self.wlan.disconnect()
            except Exception:
                pass
            try:
                self.wlan.active(False)
            except Exception as exc:
                log("ERROR", "WIFI", "wlan.active(False) error: {}".format(exc))
            self.attempt_started_ms = None
            self.backoff_until_ms = None
            self.cycle_off_started_ms = now_ms
            self.state = self.STATE_CYCLING_OFF
            return

        if self.state == self.STATE_IDLE:
            self._start_connect_attempt(now_ms)
            return

        if self.state == self.STATE_CONNECTING:
            status = None
            try:
                status = self.wlan.status()
            except Exception:
                pass

            elapsed_ms = ticks_diff(now_ms, self.attempt_started_ms)
            if status != self._stat_connecting and status in self._terminal_fail_statuses:
                self._schedule_backoff(now_ms, "status={}".format(status))
            elif elapsed_ms >= WIFI_ATTEMPT_TIMEOUT_MS:
                self._schedule_backoff(
                    now_ms,
                    "timeout after {} s (status={})".format(elapsed_ms // 1000, status),
                )
            return

        if self.state == self.STATE_BACKOFF:
            if ticks_diff(now_ms, self.backoff_until_ms) >= 0:
                self.backoff_until_ms = None
                self.state = self.STATE_IDLE
                self._start_connect_attempt(now_ms)


# ---------------------------------------------------------------------------
# Application Superloop & Boot Entry Point
# ---------------------------------------------------------------------------
class WaterGuardApp:
    """Coordinates sensor polling, Wi-Fi supervision, webhooks, LED, GC, and WDT."""

    def __init__(
        self,
        sensor_pin,
        wifi,
        notifier,
        debouncer=None,
        status_led=None,
        wdt=None,
        start_ms=None,
    ):
        self.sensor_pin = sensor_pin
        self.wifi = wifi
        self.notifier = notifier
        self.debouncer = SensorDebouncer() if debouncer is None else debouncer
        self.status_led = status_led
        self.wdt = wdt

        init_ms = ticks_ms() if start_ms is None else start_ms
        self.last_sample_ms = init_ms
        self.last_gc_ms = init_ms

    def step(self, now_ms=None, http_get_fn=http_get):
        """Run one deterministic non-blocking superloop iteration."""
        feed_wdt(self.wdt)
        step_start_tick = ticks_ms()
        if now_ms is None:
            now_ms = step_start_tick

        # 1. Supervise Wi-Fi STA association & recovery
        self.wifi.step(now_ms)

        # 2. Sample GPIO 21 every 5.0 seconds (actual sample timestamp avoids catch-up bursts)
        if ticks_diff(now_ms, self.last_sample_ms) >= SAMPLE_INTERVAL_MS:
            raw_val = self.sensor_pin.value()
            self.last_sample_ms = now_ms
            transition = self.debouncer.process_sample(raw_val == 0)

            if self.status_led is not None:
                self.status_led.value(
                    1 if self.debouncer.confirmed_state == STATE_WET else 0
                )

            if transition == TRANSITION_DRY_TO_WET:
                self.notifier.on_wet_confirmed(now_ms)
            elif transition == TRANSITION_WET_TO_DRY:
                self.notifier.on_dry_confirmed(now_ms)

        # 3. Process due outbound webhook notifications / retries
        notify_elapsed = max(0, ticks_diff(ticks_ms(), step_start_tick))
        notify_now_ms = ticks_add(now_ms, notify_elapsed)
        self.notifier.step(
            notify_now_ms, self.wifi.is_connected(), http_get_fn=http_get_fn
        )

        # 4. Periodic background GC during long dry stretches to prevent heap fragmentation
        post_elapsed = max(0, ticks_diff(ticks_ms(), step_start_tick))
        post_ms = ticks_add(now_ms, post_elapsed)
        if ticks_diff(post_ms, self.last_gc_ms) >= IDLE_GC_INTERVAL_MS:
            gc.collect()
            self.last_gc_ms = post_ms

        feed_wdt(self.wdt)

    def run_forever(self):
        """Main synchronous non-blocking superloop ticking every 250 ms."""
        log(
            "INFO",
            "MAIN",
            "Entering superloop (tick={} ms, sample={} ms, initial_state={})".format(
                LOOP_TICK_MS, SAMPLE_INTERVAL_MS, self.debouncer.confirmed_state
            ),
        )
        while True:
            iter_start_ms = ticks_ms()
            try:
                self.step()
            except Exception as exc:
                log("ERROR", "MAIN", "Unhandled superloop exception: {}".format(exc))
                if hasattr(sys, "print_exception"):
                    sys.print_exception(exc)
                gc.collect()
                feed_wdt(self.wdt)

            elapsed_ms = ticks_diff(ticks_ms(), iter_start_ms)
            remaining_ms = LOOP_TICK_MS - elapsed_ms
            sleep_ms(remaining_ms if remaining_ms > 10 else 10)


def validate_esp32c6_gpio(pin_num, label):
    """Ensure a GPIO number is a safe user IO on ESP32-C6-WROOM-1 (0..23, non-flash)."""
    if isinstance(pin_num, bool) or not isinstance(pin_num, int):
        raise ValueError("{} must be an integer GPIO number".format(label))
    if pin_num in ESP32C6_SPI_FLASH_GPIOS or pin_num < 0 or pin_num > ESP32C6_MAX_USER_GPIO:
        raise ValueError(
            "{} GPIO {} is out of range or reserved for internal SPI flash on ESP32-C6-WROOM-1 (valid: 0..23)".format(
                label, pin_num
            )
        )


def _format_platform_info():
    if hasattr(os, "uname"):
        u = os.uname()
        return "{} (MicroPython {})".format(u.machine, u.release)
    return sys.platform


def _init_hardware_pins():
    validate_esp32c6_gpio(SENSOR_PIN, "SENSOR_PIN")
    sensor_pin = machine.Pin(SENSOR_PIN, machine.Pin.IN, machine.Pin.PULL_UP)
    status_led = None
    if STATUS_LED_PIN is not None:
        try:
            validate_esp32c6_gpio(STATUS_LED_PIN, "STATUS_LED_PIN")
            status_led = machine.Pin(STATUS_LED_PIN, machine.Pin.OUT)
            status_led.value(0)
        except ValueError as exc:
            log("WARN", "HW", "STATUS_LED_PIN {} unavailable: {}".format(STATUS_LED_PIN, exc))
            status_led = None
    return sensor_pin, status_led


def _arm_watchdog_with_grace(enable_wdt):
    if not enable_wdt:
        log("INFO", "WDT", "Hardware WDT disabled by configuration (ENABLE_WDT=false)")
        return None

    log(
        "WARN",
        "WDT",
        "ENABLE_WDT=true: Starting {} s maintenance grace period before arming {} s WDT "
        "(press Ctrl-C / connect mpremote now to interrupt)...".format(
            WDT_STARTUP_GRACE_MS // 1000, WDT_TIMEOUT_MS // 1000
        ),
    )
    grace_start_ms = ticks_ms()
    while ticks_diff(ticks_ms(), grace_start_ms) < WDT_STARTUP_GRACE_MS:
        sleep_ms(LOOP_TICK_MS)

    wdt = machine.WDT(timeout=WDT_TIMEOUT_MS)
    wdt.feed()
    log("INFO", "WDT", "Hardware WDT armed (timeout={} ms)".format(WDT_TIMEOUT_MS))
    return wdt


def main():
    gc.collect()
    log(
        "INFO",
        "BOOT",
        "Water Guard starting | platform={} | sensor_gpio={} | reset_cause={}".format(
            _format_platform_info(), SENSOR_PIN, format_reset_cause()
        ),
    )

    sensor_pin, status_led = _init_hardware_pins()
    ensure_config_schema()

    try:
        config = load_config()
    except ConfigError as exc:
        # Keep WDT disabled while unconfigured so mpremote provisioning cannot reboot mid-copy
        run_diagnostic_idle_loop(str(exc), status_led=status_led, wdt=None)
        return

    log(
        "INFO",
        "CFG",
        "Loaded valid config: SSID='{}', HOSTNAME='{}', ALARM={}, ALARM_END={}, WDT={}".format(
            config["WIFI_SSID"],
            config["HOSTNAME"],
            redact_url(config["API_ALARM_1"]),
            redact_url(config["API_ALARM_END_1"]) if config["API_ALARM_END_1"] else "<disabled>",
            config["ENABLE_WDT"],
        ),
    )

    wdt = _arm_watchdog_with_grace(config["ENABLE_WDT"])

    wifi = WifiSupervisor(
        ssid=config["WIFI_SSID"],
        password=config["WIFI_PASSWORD"],
        hostname=config["HOSTNAME"],
    )
    notifier = NotificationManager(
        alarm_url=config["API_ALARM_1"],
        alarm_end_url=config["API_ALARM_END_1"],
        wdt=wdt,
    )
    app = WaterGuardApp(
        sensor_pin=sensor_pin,
        wifi=wifi,
        notifier=notifier,
        status_led=status_led,
        wdt=wdt,
    )
    app.run_forever()


if __name__ == "__main__":
    main()
