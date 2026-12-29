"""ESP32 boot script.

MicroPython executes this file once on power-up or reset before running main.py.
Keep boot-time logic minimal so startup remains fast and easy to debug.
"""

import gc

gc.collect()
