"""Main entry point for Water Guard."""

import time
from machine import Pin

import config


def main():
    led = Pin(config.STATUS_LED_PIN, Pin.OUT)
    print("Water Guard starting...")

    while True:
        led.value(not led.value())
        time.sleep_ms(config.POLL_INTERVAL_MS)


if __name__ == "__main__":
    main()
