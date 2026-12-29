"""Comprehensive host unit tests for Water Guard ESP32 MicroPython firmware."""

import json
import os
import tempfile
import unittest
from unittest import mock

import main as wg


class FakeClock:
    """Deterministic 30-bit MicroPython ticks_ms clock simulator."""

    TICKS_PERIOD = 1 << 30
    TICKS_MAX = TICKS_PERIOD - 1
    TICKS_HALFPERIOD = TICKS_PERIOD >> 1

    def __init__(self, initial_ms=0):
        self._now = initial_ms & self.TICKS_MAX

    def ticks_ms(self):
        return self._now

    def ticks_add(self, ticks, delta):
        return (ticks + delta) & self.TICKS_MAX

    def ticks_diff(self, ticks1, ticks2):
        return ((ticks1 - ticks2 + self.TICKS_HALFPERIOD) & self.TICKS_MAX) - self.TICKS_HALFPERIOD

    def advance(self, delta_ms):
        self._now = (self._now + delta_ms) & self.TICKS_MAX
        return self._now

    def sleep_ms(self, ms):
        if ms > 0:
            self.advance(ms)


class FakePin:
    def __init__(self, initial=1):
        self._val = initial
        self.history = []

    def value(self, new_val=None):
        if new_val is None:
            return self._val
        self._val = int(bool(new_val))
        self.history.append(self._val)
        return None


class FakeWDT:
    def __init__(self):
        self.feed_count = 0

    def feed(self):
        self.feed_count += 1


class FakeNetModule:
    # Real MicroPython exposes STA_IF/AP_IF on `network` and IF_STA/IF_AP on `network.WLAN`
    # (NOT `network.IF_STA` on the module itself).
    STA_IF = 0
    AP_IF = 1
    STAT_IDLE = 1000
    STAT_CONNECTING = 1001
    STAT_WRONG_PASSWORD = 202
    STAT_NO_AP_FOUND = 201
    STAT_CONNECT_FAIL = 1002
    STAT_ASSOC_FAIL = 203
    STAT_BEACON_TIMEOUT = 200
    STAT_HANDSHAKE_TIMEOUT = 204
    STAT_GOT_IP = 1010

    def __init__(self, sta_wlan, events=None):
        self.sta_wlan = sta_wlan
        self.events = [] if events is None else events
        self.current_hostname = None
        net_self = self

        class WLANFactory:
            IF_STA = 0
            IF_AP = 1

            def __new__(cls, iface):
                net_self.events.append(("WLAN", iface))
                if iface == cls.IF_STA:
                    return net_self.sta_wlan
                return FakeAPWLAN(net_self.events)

        self.WLAN = WLANFactory

    def hostname(self, name=None):
        if name is not None:
            self.current_hostname = name
            self.events.append(("hostname", name))
        return self.current_hostname


class FakeAPWLAN:
    def __init__(self, events):
        self._active = False
        self._events = events

    def active(self, state=None):
        if state is None:
            return self._active
        self._active = bool(state)
        self._events.append(("ap_active", self._active))


class FakeSTAWLAN:
    def __init__(self, events=None):
        self.events = [] if events is None else events
        self._active = False
        self._connected = False
        self._status = FakeNetModule.STAT_IDLE
        self.connect_calls = 0
        self.disconnect_calls = 0
        self.config_calls = []

    def active(self, state=None):
        if state is None:
            return self._active
        self._active = bool(state)
        self.events.append(("sta_active", self._active))
        if not self._active:
            self._connected = False
            self._status = FakeNetModule.STAT_IDLE

    def connect(self, ssid, password):
        self.connect_calls += 1
        self.events.append(("connect", ssid, password))
        self._status = FakeNetModule.STAT_CONNECTING

    def disconnect(self):
        self.disconnect_calls += 1
        self.events.append(("disconnect",))
        self._connected = False
        if self._status == FakeNetModule.STAT_CONNECTING:
            self._status = FakeNetModule.STAT_IDLE

    def isconnected(self):
        return self._connected

    def status(self):
        return self._status

    def ifconfig(self):
        return ("192.168.1.42", "255.255.255.0", "192.168.1.1", "192.168.1.1")

    def config(self, *args, **kwargs):
        self.config_calls.append((args, kwargs))


class TestConfigAndSchema(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.schema_path = os.path.join(self.tmpdir.name, "config.schema.json")
        self.config_path = os.path.join(self.tmpdir.name, "config.json")

    def tearDown(self):
        self.tmpdir.cleanup()

    def _valid_config(self, **overrides):
        cfg = {
            "WIFI_SSID": "BasementIoT",
            "WIFI_PASSWORD": "strong-wpa2-password",
            "HOSTNAME": "water-sensor-1",
            "API_ALARM_1": "https://api.callmebot.com/whatsapp.php?phone=491701234567&text=LEAK&apikey=987654",
            "API_ALARM_END_1": "https://api.callmebot.com/whatsapp.php?phone=491701234567&text=CLEAR&apikey=987654",
            "ENABLE_WDT": True,
        }
        cfg.update(overrides)
        return cfg

    def _write_cfg(self, payload):
        with open(self.config_path, "w", encoding="utf-8") as f:
            if isinstance(payload, str):
                f.write(payload)
            else:
                json.dump(payload, f)

    def test_schema_json_matches_contract_and_flash_wear_safety(self):
        parsed = json.loads(wg.CONFIG_SCHEMA_JSON)
        self.assertEqual(parsed, wg.CONFIG_SCHEMA_DICT)
        self.assertEqual(parsed["$schema"], "http://json-schema.org/draft-07/schema#")
        self.assertIs(parsed["additionalProperties"], False)
        self.assertEqual(
            set(parsed["required"]),
            {"WIFI_SSID", "WIFI_PASSWORD", "HOSTNAME", "API_ALARM_1", "API_ALARM_END_1"},
        )

        # First call writes missing schema file
        self.assertTrue(wg.ensure_config_schema(self.schema_path))
        with open(self.schema_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), wg.CONFIG_SCHEMA_JSON)

        # Second call MUST NOT write to flash when identical
        with mock.patch("builtins.open", wraps=open) as mocked_open:
            self.assertFalse(wg.ensure_config_schema(self.schema_path))
            write_calls = [
                call for call in mocked_open.call_args_list if len(call.args) > 1 and "w" in call.args[1]
            ]
            self.assertEqual(len(write_calls), 0)

        # Corrupted/outdated schema triggers update
        with open(self.schema_path, "w", encoding="utf-8") as f:
            f.write('{"outdated": true}')
        self.assertTrue(wg.ensure_config_schema(self.schema_path))
        with open(self.schema_path, "r", encoding="utf-8") as f:
            self.assertEqual(f.read(), wg.CONFIG_SCHEMA_JSON)

    def test_config_example_template_rejected_by_fail_loud_validator(self):
        repo_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        example_path = os.path.join(repo_root, "config.example.json")
        self.assertTrue(os.path.exists(example_path))
        with self.assertRaises(wg.ConfigError):
            wg.load_config(example_path)

    def test_valid_configs_and_optional_defaults(self):
        # Full config
        self._write_cfg(self._valid_config())
        loaded = wg.load_config(self.config_path)
        self.assertEqual(loaded["HOSTNAME"], "water-sensor-1")
        self.assertIs(loaded["ENABLE_WDT"], True)

        # Empty API_ALARM_END_1, open Wi-Fi password, omitted ENABLE_WDT
        cfg = self._valid_config(WIFI_PASSWORD="", API_ALARM_END_1="")
        del cfg["ENABLE_WDT"]
        self._write_cfg(cfg)
        loaded2 = wg.load_config(self.config_path)
        self.assertEqual(loaded2["WIFI_PASSWORD"], "")
        self.assertEqual(loaded2["API_ALARM_END_1"], "")
        self.assertIs(loaded2["ENABLE_WDT"], True)

        # Local HTTP webhook (e.g. Home Assistant on LAN)
        self._write_cfg(
            self._valid_config(
                API_ALARM_1="http://192.168.1.10:8123/api/webhook/water_leak",
                API_ALARM_END_1="http://192.168.1.10:8123/api/webhook/water_clear",
                ENABLE_WDT=False,
            )
        )
        loaded3 = wg.load_config(self.config_path)
        self.assertIs(loaded3["ENABLE_WDT"], False)

    def test_invalid_configs_fail_loud(self):
        # Missing file
        with self.assertRaises(wg.ConfigError):
            wg.load_config(os.path.join(self.tmpdir.name, "nonexistent.json"))

        # Malformed JSON
        self._write_cfg("{bad json")
        with self.assertRaises(wg.ConfigError):
            wg.load_config(self.config_path)

        # Additional unexpected property
        self._write_cfg(self._valid_config(EXTRA_KEY=123))
        with self.assertRaises(wg.ConfigError):
            wg.load_config(self.config_path)

        # Missing required property
        for key in ("WIFI_SSID", "WIFI_PASSWORD", "HOSTNAME", "API_ALARM_1", "API_ALARM_END_1"):
            bad = self._valid_config()
            del bad[key]
            self._write_cfg(bad)
            with self.assertRaises(wg.ConfigError):
                wg.load_config(self.config_path)

        # Boolean rejected for numeric type helper; int rejected for boolean ENABLE_WDT
        with self.assertRaises(wg.ConfigError):
            wg.validate_field_type("PORT", True, int)
        with self.assertRaises(wg.ConfigError):
            wg.validate_field_type("TIMEOUT", False, (int, float))
        self._write_cfg(self._valid_config(ENABLE_WDT=1))
        with self.assertRaises(wg.ConfigError):
            wg.load_config(self.config_path)

        # Placeholder SSID and placeholder URLs
        self._write_cfg(self._valid_config(WIFI_SSID="YOUR_WIFI_SSID"))
        with self.assertRaises(wg.ConfigError):
            wg.load_config(self.config_path)
        self._write_cfg(self._valid_config(API_ALARM_1="https://example.com/alarm"))
        with self.assertRaises(wg.ConfigError):
            wg.load_config(self.config_path)
        self._write_cfg(self._valid_config(API_ALARM_1="ftp://files.local/alarm"))
        with self.assertRaises(wg.ConfigError):
            wg.load_config(self.config_path)

        # Invalid hostnames
        for bad_host in ("", "-bad", "bad-", "bad_host", "bad.host", "a" * 64):
            self._write_cfg(self._valid_config(HOSTNAME=bad_host))
            with self.assertRaises(wg.ConfigError):
                wg.load_config(self.config_path)

    def test_diagnostic_idle_loop_blinks_led_and_logs_every_10s(self):
        clock = FakeClock(0)
        led = FakePin(0)
        wdt = FakeWDT()
        logs = []
        with (
            mock.patch.object(wg, "ticks_ms", clock.ticks_ms),
            mock.patch.object(wg, "ticks_diff", clock.ticks_diff),
            mock.patch.object(wg, "sleep_ms", clock.sleep_ms),
            mock.patch.object(wg, "log", side_effect=lambda lvl, cmp, msg: logs.append((clock.ticks_ms(), lvl, msg))),
        ):
            # 55 iterations x 200 ms = 11,000 ms -> initial CRITICAL at 0 ms + second CRITICAL at 10,000 ms
            wg.run_diagnostic_idle_loop("Missing /config.json", status_led=led, wdt=wdt, max_iterations=55)

        self.assertEqual(len(led.history), 55)
        self.assertEqual(led.history[:4], [1, 0, 1, 0])
        self.assertEqual(wdt.feed_count, 55)
        crit_times = [t for t, lvl, _ in logs if lvl == "CRITICAL"]
        self.assertEqual(crit_times, [0, 10000])


class TestSensorDebounceAndNotifications(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(0)
        self.patches = [
            mock.patch.object(wg, "ticks_ms", self.clock.ticks_ms),
            mock.patch.object(wg, "ticks_add", self.clock.ticks_add),
            mock.patch.object(wg, "ticks_diff", self.clock.ticks_diff),
            mock.patch.object(wg, "sleep_ms", self.clock.sleep_ms),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def _build_app(self, pin_initial=1, wifi_connected=True, end_url="https://hooks.home.local/clear"):
        pin = FakePin(pin_initial)
        led = FakePin(0)
        wdt = FakeWDT()
        sta = FakeSTAWLAN()
        sta._active = True
        sta._connected = wifi_connected
        sta._status = FakeNetModule.STAT_GOT_IP if wifi_connected else FakeNetModule.STAT_CONNECTING
        net_mod = FakeNetModule(sta)
        wifi = wg.WifiSupervisor("HomeSSID", "pw", "water-sensor-1", wlan=sta, net_mod=net_mod)
        notifier = wg.NotificationManager(
            alarm_url="https://hooks.home.local/alarm",
            alarm_end_url=end_url,
            wdt=wdt,
        )
        app = wg.WaterGuardApp(
            sensor_pin=pin,
            wifi=wifi,
            notifier=notifier,
            status_led=led,
            wdt=wdt,
        )
        return app, pin, led, sta, wdt

    def test_boot_dry_never_triggers_alarm_or_all_clear(self):
        app, pin, led, _, _ = self._build_app(pin_initial=1, wifi_connected=True)
        calls = []

        def fake_http(url, wdt=None):
            calls.append((self.clock.ticks_ms(), url))
            return True, 200, None

        for _ in range(240):  # 60 seconds at 250 ms ticks
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        self.assertEqual(app.debouncer.confirmed_state, wg.STATE_DRY)
        self.assertEqual(calls, [])
        self.assertEqual(led.value(), 0)

    def test_boot_wet_triggers_at_15s_and_delivers_3_spaced_alarms(self):
        app, pin, led, _, _ = self._build_app(pin_initial=0, wifi_connected=True)
        calls = []

        def fake_http(url, wdt=None):
            calls.append((self.clock.ticks_ms(), url))
            return True, 200, None

        # Step through 200 seconds at 250 ms cadence
        for _ in range(800):
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        self.assertEqual(app.debouncer.confirmed_state, wg.STATE_WET)
        self.assertEqual(led.value(), 1)
        self.assertEqual(
            calls,
            [
                (15000, "https://hooks.home.local/alarm"),
                (75000, "https://hooks.home.local/alarm"),
                (135000, "https://hooks.home.local/alarm"),
            ],
        )

    def test_debounce_resets_immediately_on_opposing_sample_both_directions(self):
        deb = wg.SensorDebouncer()
        # 2 LOW then 1 HIGH -> resets to 0
        self.assertIsNone(deb.process_sample(True))
        self.assertIsNone(deb.process_sample(True))
        self.assertEqual(deb.consecutive_count, 2)
        self.assertIsNone(deb.process_sample(False))
        self.assertEqual(deb.consecutive_count, 0)
        self.assertEqual(deb.confirmed_state, wg.STATE_DRY)

        # Need full 3 consecutive LOWs now
        self.assertIsNone(deb.process_sample(True))
        self.assertIsNone(deb.process_sample(True))
        self.assertEqual(deb.process_sample(True), wg.TRANSITION_DRY_TO_WET)
        self.assertEqual(deb.confirmed_state, wg.STATE_WET)

        # 2 HIGH then 1 LOW while WET -> resets to 0 and stays WET
        self.assertIsNone(deb.process_sample(False))
        self.assertIsNone(deb.process_sample(False))
        self.assertEqual(deb.consecutive_count, 2)
        self.assertIsNone(deb.process_sample(True))
        self.assertEqual(deb.consecutive_count, 0)
        self.assertEqual(deb.confirmed_state, wg.STATE_WET)

        # 3 consecutive HIGHs -> WET_TO_DRY
        self.assertIsNone(deb.process_sample(False))
        self.assertIsNone(deb.process_sample(False))
        self.assertEqual(deb.process_sample(False), wg.TRANSITION_WET_TO_DRY)
        self.assertEqual(deb.confirmed_state, wg.STATE_DRY)

    def test_retry_every_20s_and_enforce_60s_gap_between_successful_deliveries(self):
        app, pin, _, _, _ = self._build_app(pin_initial=0, wifi_connected=True)
        outcomes = [
            (True, 200, None),            # Delivery 1 succeeds at t=15s
            (False, 503, "HTTP 503"),     # Attempt at t=75s fails -> retry in 20s
            (True, 200, None),            # Retry at t=95s succeeds (Delivery 2)
            (True, 200, None),            # Delivery 3 MUST wait 60s after 95s -> t=155s!
        ]
        calls = []

        def fake_http(url, wdt=None):
            calls.append((self.clock.ticks_ms(), url))
            return outcomes.pop(0)

        for _ in range(800):  # 200 seconds
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        self.assertEqual([t for t, _ in calls], [15000, 75000, 95000, 155000])

    def test_wifi_offline_retains_alarm_and_prevents_burst_on_reconnect(self):
        app, pin, _, sta, _ = self._build_app(pin_initial=0, wifi_connected=False)
        calls = []

        def fake_http(url, wdt=None):
            calls.append((self.clock.ticks_ms(), url))
            return True, 200, None

        # Offline from 0..50s (leak confirmed at 15s while offline)
        for _ in range(200):
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)
        self.assertEqual(app.debouncer.confirmed_state, wg.STATE_WET)
        self.assertEqual(calls, [])

        # Reconnect Wi-Fi at t=50.25s -> Delivery 1 immediately, Delivery 2 at +60s, Delivery 3 at +120s
        sta._connected = True
        sta._status = FakeNetModule.STAT_GOT_IP
        for _ in range(600):  # 150 more seconds
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        self.assertEqual([t for t, _ in calls], [50250, 110250, 170250])

    def test_wet_to_dry_cancels_remaining_alarms_and_sends_all_clear_with_retries(self):
        app, pin, led, _, _ = self._build_app(pin_initial=0, wifi_connected=True)
        calls = []

        def fake_http(url, wdt=None):
            calls.append((self.clock.ticks_ms(), url))
            if url.endswith("/alarm"):
                return True, 200, None
            # Fail first 2 all-clear attempts, succeed on 3rd
            end_calls = sum(1 for _, u in calls if u.endswith("/clear"))
            if end_calls < 3:
                return False, 502, "Bad Gateway"
            return True, 200, None

        # Wet for 20s -> Delivery 1 fires at 15s
        for _ in range(80):
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        # Dry from t=20s -> 3 HIGH samples at 25s, 30s, 35s -> WET_TO_DRY at 35s!
        pin.value(1)
        for _ in range(600):  # 150s more
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        self.assertEqual(app.debouncer.confirmed_state, wg.STATE_DRY)
        self.assertEqual(led.value(), 0)
        self.assertEqual(
            calls,
            [
                (15000, "https://hooks.home.local/alarm"),
                (35000, "https://hooks.home.local/clear"),
                (65000, "https://hooks.home.local/clear"),
                (95000, "https://hooks.home.local/clear"),
            ],
        )

    def test_all_clear_caps_at_5_attempts_and_cancels_if_wet_recurs(self):
        # Part 1: Verify 5-attempt cap on persistent failure
        nm = wg.NotificationManager("https://hooks.home.local/alarm", "https://hooks.home.local/clear")
        nm.on_wet_confirmed(0)
        nm.step(0, True, http_get_fn=lambda url, wdt=None: (False, 500, "HTTP 500"))
        # Alarm was attempted (even though 500), so WET -> DRY must schedule API_ALARM_END_1
        nm.on_dry_confirmed(15000)

        end_timestamps = []

        def always_fail(url, wdt=None):
            end_timestamps.append(self.clock.ticks_ms())
            return False, 500, "HTTP 500"

        self.clock._now = 15000
        for _ in range(1000):  # 250 seconds
            nm.step(self.clock.ticks_ms(), True, http_get_fn=always_fail)
            self.clock.advance(250)

        self.assertEqual(end_timestamps, [15000, 45000, 75000, 105000, 135000])
        self.assertFalse(nm.end_active)

        # Part 2: Verify pending API_ALARM_END_1 retry is cancelled on new DRY -> WET
        nm2 = wg.NotificationManager("https://hooks.home.local/alarm", "https://hooks.home.local/clear")
        self.clock._now = 0
        nm2.on_wet_confirmed(0)
        nm2.step(0, True, http_get_fn=lambda url, wdt=None: (False, 500, "HTTP 500"))
        self.clock.advance(15000)
        nm2.on_dry_confirmed(self.clock.ticks_ms())
        nm2.step(self.clock.ticks_ms(), True, http_get_fn=lambda url, wdt=None: (False, 500, "HTTP 500"))
        self.assertTrue(nm2.end_active)

        # New leak confirmed 10s later -> cancels pending end retry immediately
        self.clock.advance(10000)
        nm2.on_wet_confirmed(self.clock.ticks_ms())
        self.assertFalse(nm2.end_active)
        self.assertTrue(nm2.alarm_active)

    def test_empty_alarm_end_url_skips_cleanly(self):
        app, pin, _, _, _ = self._build_app(pin_initial=0, wifi_connected=True, end_url="")
        calls = []

        def fake_http(url, wdt=None):
            calls.append((self.clock.ticks_ms(), url))
            return True, 200, None

        for _ in range(80):  # 20s wet -> 1 alarm at 15s
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        pin.value(1)
        for _ in range(200):  # 50s dry
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)

        self.assertEqual(calls, [(15000, "https://hooks.home.local/alarm")])

    def test_ticks_wraparound_and_7_day_halfperiod_immunity(self):
        # Start 7 seconds before 30-bit ticks_ms wraparound (0x3FFFFFFF)
        start_Near_Wrap = FakeClock.TICKS_MAX - 7000
        self.clock._now = start_Near_Wrap

        app, pin, _, _, _ = self._build_app(pin_initial=0, wifi_connected=True)
        calls = []

        def fake_http(url, wdt=None):
            calls.append(url)
            return True, 200, None

        # Run across wraparound for 150 seconds -> all 3 alarms deliver cleanly
        for _ in range(600):
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)
        self.assertEqual(len(calls), 3)

        # Return to DRY
        pin.value(1)
        for _ in range(100):
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)
        self.assertEqual(len(calls), 4)  # +1 all-clear

        # Now simulate 7.5 days of continuous DRY uptime (exceeding 6.21-day half-period!)
        # Advance in 60,000 ms increments across 7.5 days (648,000,000 ms = 10,800 steps)
        calls.clear()
        with mock.patch.object(wg.gc, "collect"):
            for _ in range(10800):
                self.clock.advance(60000)
                app.step(http_get_fn=fake_http)
        self.assertEqual(calls, [])

        # Pipe bursts at Day 7.5 -> MUST trigger immediately after 15s (not blocked by stale cooldown!)
        pin.value(0)
        for _ in range(60):  # 15 seconds at 250 ms
            self.clock.advance(250)
            app.step(http_get_fn=fake_http)
        self.assertEqual(calls, ["https://hooks.home.local/alarm"])

    def test_blocking_http_timeout_does_not_cause_catchup_sample_burst(self):
        app, pin, _, _, _ = self._build_app(pin_initial=0, wifi_connected=True)

        def slow_timeout_http(url, wdt=None):
            # Simulate a 15-second stalled network timeout
            self.clock.advance(15000)
            return False, None, "OSError: ETIMEDOUT"

        # Reach t=15s -> triggers WET + blocks 15s inside HTTP until t=30s
        for _ in range(60):
            self.clock.advance(250)
            app.step(http_get_fn=slow_timeout_http)
        self.assertEqual(self.clock.ticks_ms(), 30000)
        self.assertEqual(app.debouncer.confirmed_state, wg.STATE_WET)

        # Pin bounces HIGH briefly for 1 second (t=30.0s..31.0s), then back to LOW (wet)
        pin.value(1)
        for _ in range(4):  # 30.25s, 30.50s, 30.75s, 31.00s
            self.clock.advance(250)
            app.step(http_get_fn=lambda url, wdt=None: (True, 200, None))

        # Only ONE sample should have been taken at 30.25s (not 3 rapid catch-up samples!)
        self.assertEqual(app.debouncer.confirmed_state, wg.STATE_WET)
        self.assertEqual(app.debouncer.consecutive_count, 1)


class TestBootWatchdogAndResetCause(unittest.TestCase):
    def test_esp32c6_pin_constants_and_spi_flash_guard(self):
        self.assertEqual(wg.SENSOR_PIN, 21)
        self.assertIsNone(wg.STATUS_LED_PIN)
        wg.validate_esp32c6_gpio(21, "SENSOR_PIN")
        wg.validate_esp32c6_gpio(0, "TEST_PIN")
        wg.validate_esp32c6_gpio(23, "TEST_PIN")
        for reserved_pin in (24, 25, 26, 27, 28, 29, 30, -1, 31):
            with self.assertRaises(ValueError):
                wg.validate_esp32c6_gpio(reserved_pin, "BAD_PIN")
        with self.assertRaises(ValueError):
            wg.validate_esp32c6_gpio(True, "BOOL_PIN")

    def test_wdt_5s_grace_period_and_reset_cause(self):
        clock = FakeClock(1000)
        fake_wdt_instance = FakeWDT()
        fake_machine = mock.MagicMock()
        fake_machine.WDT_RESET = 3
        fake_machine.PWRON_RESET = 1
        fake_machine.reset_cause.return_value = 3
        fake_machine.WDT.return_value = fake_wdt_instance

        with (
            mock.patch.object(wg, "machine", fake_machine),
            mock.patch.object(wg, "ticks_ms", clock.ticks_ms),
            mock.patch.object(wg, "ticks_diff", clock.ticks_diff),
            mock.patch.object(wg, "sleep_ms", clock.sleep_ms),
        ):
            self.assertEqual(wg.format_reset_cause(), "WDT_RESET (3)")
            self.assertIsNone(wg._arm_watchdog_with_grace(False))
            self.assertEqual(clock.ticks_ms(), 1000)

            wdt = wg._arm_watchdog_with_grace(True)
            self.assertIs(wdt, fake_wdt_instance)
            # Must have waited full 5000 ms startup grace period
            self.assertEqual(clock.ticks_ms(), 6000)
            fake_machine.WDT.assert_called_once_with(timeout=60000)
            self.assertEqual(fake_wdt_instance.feed_count, 1)


class TestWifiSupervisor(unittest.TestCase):
    def setUp(self):
        self.clock = FakeClock(0)
        self.patches = [
            mock.patch.object(wg, "ticks_ms", self.clock.ticks_ms),
            mock.patch.object(wg, "ticks_add", self.clock.ticks_add),
            mock.patch.object(wg, "ticks_diff", self.clock.ticks_diff),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()

    def test_hostname_before_active_no_pm_none_no_duplicate_connect_and_120s_cycle(self):
        events = []
        sta = FakeSTAWLAN(events=events)
        net_mod = FakeNetModule(sta, events=events)
        sup = wg.WifiSupervisor("MySSID", "MyPass", "water-sensor-1", wlan=None, net_mod=net_mod)

        # Initial tick: hostname MUST precede sta_active(True), and default PM left untouched
        sup.step(self.clock.ticks_ms())
        self.assertEqual(sta.config_calls, [])
        hostname_idx = events.index(("hostname", "water-sensor-1"))
        active_idx = events.index(("sta_active", True))
        self.assertLess(hostname_idx, active_idx)
        self.assertEqual(sta.connect_calls, 1)

        # While STAT_CONNECTING for 24.75s, connect() MUST NOT be called again
        for _ in range(99):
            self.clock.advance(250)
            sup.step(self.clock.ticks_ms())
        self.assertEqual(sta.connect_calls, 1)

        # At 25.0s, attempt #1 times out -> enters 5s backoff (attempt #2 at 30.0s)
        self.clock.advance(250)
        sup.step(self.clock.ticks_ms())
        self.assertEqual(sup.state, wg.WifiSupervisor.STATE_BACKOFF)
        self.assertEqual(sup.failure_count, 1)

        for _ in range(19):  # +4.75s (still in 5s backoff)
            self.clock.advance(250)
            sup.step(self.clock.ticks_ms())
        self.assertEqual(sta.connect_calls, 1)

        self.clock.advance(250)  # t=30.0s -> attempt #2 starts
        sup.step(self.clock.ticks_ms())
        self.assertEqual(sta.connect_calls, 2)

        # Simulate fast terminal rejection (STAT_NO_AP_FOUND) to test stepped backoff (10s -> 20s)
        self.clock.advance(1000)
        sta._status = FakeNetModule.STAT_NO_AP_FOUND
        sup.step(self.clock.ticks_ms())
        self.assertEqual(sup.failure_count, 2)
        # Should wait 10s before attempt #3
        self.clock.advance(9750)
        sup.step(self.clock.ticks_ms())
        self.assertEqual(sta.connect_calls, 2)
        self.clock.advance(250)
        sup.step(self.clock.ticks_ms())
        self.assertEqual(sta.connect_calls, 3)

        # Run past >120s total continuous disconnection -> MUST cycle active(False) -> 1s -> active(True)
        while self.clock.ticks_ms() <= 135000:
            self.clock.advance(250)
            sup.step(self.clock.ticks_ms())
            if sup.state == wg.WifiSupervisor.STATE_CYCLING_OFF:
                break

        self.assertEqual(sup.state, wg.WifiSupervisor.STATE_CYCLING_OFF)
        self.assertIn(("sta_active", False), events)

        # Advance 1.0s non-blocking dwell -> radio turns back ON and reconnects
        for _ in range(4):
            self.clock.advance(250)
            sup.step(self.clock.ticks_ms())
        self.assertTrue(sta.active())
        self.assertEqual(sup.state, wg.WifiSupervisor.STATE_CONNECTING)


class TestMemorySafeHttpsClient(unittest.TestCase):
    def test_https_get_cert_none_timeout_gc_wdt_and_unconditional_close(self):
        raw_sock = mock.MagicMock()
        tls_sock = mock.MagicMock()
        tls_sock.write.side_effect = lambda mv: len(mv)
        tls_sock.read.side_effect = [b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nOK", b""]

        fake_ctx = mock.MagicMock()
        fake_ctx.wrap_socket.return_value = tls_sock
        wdt = FakeWDT()

        with (
            mock.patch.object(wg.gc, "collect") as mock_gc,
            mock.patch.object(wg.socket, "getaddrinfo", return_value=[(2, 1, 0, "", ("1.2.3.4", 443))]),
            mock.patch.object(wg.socket, "socket", return_value=raw_sock),
            mock.patch.object(wg.ssl, "SSLContext", return_value=fake_ctx),
        ):
            ok, status, err = wg.http_get(
                "https://api.callmebot.com/whatsapp.php?phone=123&apikey=456", wdt=wdt
            )

        self.assertTrue(ok)
        self.assertEqual(status, 200)
        self.assertIsNone(err)
        raw_sock.settimeout.assert_called_once_with(15)
        self.assertEqual(fake_ctx.verify_mode, wg.ssl.CERT_NONE)
        fake_ctx.wrap_socket.assert_called_once_with(raw_sock, server_hostname="api.callmebot.com")
        tls_sock.close.assert_called_once()
        raw_sock.close.assert_called_once()
        self.assertGreaterEqual(mock_gc.call_count, 2)
        self.assertGreaterEqual(wdt.feed_count, 2)

    def test_https_get_closes_raw_socket_on_tls_handshake_failure(self):
        raw_sock = mock.MagicMock()
        fake_ctx = mock.MagicMock()
        fake_ctx.wrap_socket.side_effect = OSError("TLS handshake timeout")
        wdt = FakeWDT()

        with (
            mock.patch.object(wg.gc, "collect") as mock_gc,
            mock.patch.object(wg.socket, "getaddrinfo", return_value=[(2, 1, 0, "", ("1.2.3.4", 443))]),
            mock.patch.object(wg.socket, "socket", return_value=raw_sock),
            mock.patch.object(wg.ssl, "SSLContext", return_value=fake_ctx),
        ):
            ok, status, err = wg.http_get("https://api.callmebot.com/whatsapp.php?x=1", wdt=wdt)

        self.assertFalse(ok)
        self.assertIsNone(status)
        self.assertIn("TLS handshake timeout", err)
        raw_sock.close.assert_called_once()
        self.assertEqual(mock_gc.call_count, 2)
        self.assertGreaterEqual(wdt.feed_count, 2)


if __name__ == "__main__":
    unittest.main()
