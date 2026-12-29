# Water Guard

ESP32 firmware written in MicroPython for the Water Guard project.

## Project Structure

```text
water-guard/
├── src/
│   ├── boot.py             # Runs once on ESP32 startup before main.py
│   ├── main.py             # Main application entry point
│   ├── config.py           # Hardware pin assignments and runtime settings
│   └── secrets.example.py  # Template for Wi-Fi and credential settings
├── requirements-dev.txt    # Host-side flashing and deployment tools
├── .gitignore
└── README.md
```

## Getting Started

### 1. Install host tools

```bash
python -m venv .venv
# Activate the virtual environment, then install tools:
pip install -r requirements-dev.txt
```

### 2. Flash MicroPython to the ESP32

Download the appropriate ESP32 MicroPython firmware (`.bin`) from <https://micropython.org/download/>, then erase and flash the board (replace `COM3` with your serial port):

```bash
esptool --port COM3 erase_flash
esptool --port COM3 --baud 460800 write_flash 0x1000 path/to/ESP32_GENERIC.bin
```

### 3. Configure local secrets

Copy `src/secrets.example.py` to `src/secrets.py` and fill in your credentials (`src/secrets.py` is gitignored).

### 4. Deploy and run

Using `mpremote`:

```bash
mpremote connect COM3 fs cp src/boot.py :boot.py
mpremote connect COM3 fs cp src/config.py :config.py
mpremote connect COM3 fs cp src/main.py :main.py
mpremote connect COM3 fs cp src/secrets.py :secrets.py
mpremote connect COM3 reset
```

To open the interactive REPL:

```bash
mpremote connect COM3 repl
```
