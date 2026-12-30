"""Query current UTC date and time from google.com HTTP response headers on ESP32."""

import gc
import json
import socket
import time

try:
    import network
except ImportError:
    network = None

CONFIG_FILE = "/config.json"
TARGET_HOST = "google.com"
TARGET_PORT = 80
HTTP_TIMEOUT_S = 15
WIFI_TIMEOUT_MS = 25000

_MONTHS = {
    "Jan": "01",
    "Feb": "02",
    "Mar": "03",
    "Apr": "04",
    "May": "05",
    "Jun": "06",
    "Jul": "07",
    "Aug": "08",
    "Sep": "09",
    "Oct": "10",
    "Nov": "11",
    "Dec": "12",
}


def ensure_wifi_connected(config_path=CONFIG_FILE, timeout_ms=WIFI_TIMEOUT_MS):
    """Ensure WLAN STA has an active IP connection, connecting via /config.json if needed."""
    if network is None:
        return

    wlan_cls = network.WLAN
    if_sta = getattr(wlan_cls, "IF_STA", getattr(network, "STA_IF", 0))
    wlan = wlan_cls(if_sta)

    if wlan.isconnected():
        return

    with open(config_path, "r") as f:
        cfg = json.loads(f.read())

    ssid = cfg["WIFI_SSID"]
    password = cfg["WIFI_PASSWORD"]
    hostname = cfg.get("HOSTNAME", "water-sensor-1")

    if hasattr(network, "hostname"):
        network.hostname(hostname)
    wlan.active(True)

    stat_connecting = getattr(network, "STAT_CONNECTING", 1001)
    if wlan.status() != stat_connecting:
        print("Connecting to Wi-Fi '{}'...".format(ssid))
        wlan.connect(ssid, password)

    start_ms = time.ticks_ms()
    while not wlan.isconnected():
        if time.ticks_diff(time.ticks_ms(), start_ms) >= timeout_ms:
            raise OSError("Wi-Fi connection timed out after {} s".format(timeout_ms // 1000))
        time.sleep_ms(250)

    print("Wi-Fi connected (IP: {})".format(wlan.ifconfig()[0]))


def parse_http_date(date_header):
    """Parse RFC 7231 HTTP Date header (e.g. 'Wed, 30 Dec 2026 09:43:18 GMT') into (date, time)."""
    parts = date_header.strip().split()
    # Expected format: ['Wed,', '30', 'Dec', '2026', '09:43:18', 'GMT']
    if len(parts) >= 5 and parts[2] in _MONTHS:
        day = parts[1]
        if len(day) == 1:
            day = "0" + day
        month = _MONTHS[parts[2]]
        year = parts[3]
        time_str = parts[4]
        tz = parts[5] if len(parts) >= 6 else "GMT"
        return "{}-{}-{}".format(year, month, day), "{} {}".format(time_str, tz)
    return date_header.strip(), ""


def extract_date_header(raw_headers_bytes):
    """Extract the value of the HTTP 'Date' header (case-insensitive) from response headers."""
    for raw_line in raw_headers_bytes.split(b"\r\n"):
        if len(raw_line) >= 5 and raw_line[:5].lower() == b"date:":
            return raw_line[5:].decode("utf-8").strip()
    return None


def query_google_datetime(host=TARGET_HOST, port=TARGET_PORT, timeout_s=HTTP_TIMEOUT_S):
    """Send an HTTP HEAD request to google.com and extract Date/Time from headers."""
    sock = None
    gc.collect()
    try:
        addr_list = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
        if not addr_list:
            raise OSError("DNS lookup returned no addresses for {}".format(host))

        af, socktype, proto, _, sockaddr = addr_list[0]
        sock = socket.socket(af, socktype, proto)
        sock.settimeout(timeout_s)
        sock.connect(sockaddr)

        request = (
            "HEAD / HTTP/1.1\r\n"
            "Host: {}\r\n"
            "User-Agent: WaterGuard-ESP32C6/1.0\r\n"
            "Connection: close\r\n"
            "\r\n"
        ).format(host).encode("utf-8")

        if hasattr(sock, "write"):
            mv = memoryview(request)
            sent = 0
            while sent < len(request):
                n = sock.write(mv[sent:])
                if n is None or n <= 0:
                    raise OSError("Socket write failed")
                sent += n
        else:
            sock.sendall(request)

        buf = bytearray()
        while len(buf) < 4096:
            chunk = sock.read(256) if hasattr(sock, "read") else sock.recv(256)
            if not chunk:
                break
            buf.extend(chunk)
            if b"\r\n\r\n" in buf:
                break

        if not buf:
            raise OSError("Empty HTTP response from {}".format(host))

        header_end = buf.find(b"\r\n\r\n")
        header_bytes = bytes(buf[:header_end]) if header_end != -1 else bytes(buf)

        date_header = extract_date_header(header_bytes)
        if not date_header:
            raise ValueError("No 'Date' header found in HTTP response from {}".format(host))

        iso_date, utc_time = parse_http_date(date_header)
        print("HTTP Date header: {}".format(date_header))
        if utc_time:
            print("Date: {}".format(iso_date))
            print("Time: {}".format(utc_time))
        return date_header, iso_date, utc_time

    finally:
        if sock is not None:
            try:
                sock.close()
            except Exception:
                pass
        sock = None
        gc.collect()


def main():
    ensure_wifi_connected()
    query_google_datetime()


if __name__ == "__main__":
    main()
