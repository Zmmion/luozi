"""Quick Windows microphone/capture permission check."""
import time

import numpy as np
import sounddevice as sd

try:
    print("default device:", sd.default.device)
    dev = sd.query_devices(kind="input")
    print("input:", dev["name"], "| channels:", dev["max_input_channels"], "| sr:", dev["default_samplerate"])
except Exception as exc:
    print("QUERY_ERROR", type(exc).__name__, str(exc))
    raise SystemExit(1)

data = []

def cb(indata, frames, t, status):
    if status:
        print("stream status:", status)
    data.append(indata.copy())

try:
    with sd.InputStream(samplerate=16000, channels=1, dtype="int16", blocksize=1600, callback=cb) as st:
        time.sleep(1.2)
    print("captured chunks:", len(data), "bytes:", sum(x.nbytes for x in data))
    if data:
        x = np.concatenate([d.reshape(-1) for d in data])
        print("peak:", int(np.abs(x).max()), "rms:", round(float(np.sqrt((x.astype("float32") ** 2).mean())), 1))
except Exception as exc:
    print("OPEN_ERROR", type(exc).__name__, str(exc))
    raise SystemExit(2)
