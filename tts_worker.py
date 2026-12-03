"""HQ speech worker: Kokoro (open-source neural TTS, ONNX) running locally, kept warm between replies.

Runs under ~/hq/tts/.venv. hq.py starts it on the first spoken reply and stops it after 10 idle minutes.
Protocol: one JSON line {"text", "voice", "path"} on stdin -> writes a 24 kHz mono 16-bit WAV to path ->
one JSON line {"ok": true} or {"error": ...}. Nothing is sent over the network.
"""
import json
import sys
import wave
from pathlib import Path

import numpy as np
from kokoro_onnx import Kokoro

M = Path(__file__).resolve().parent / "tts" / "models"
tts = Kokoro(str(M / "kokoro-v1.0.onnx"), str(M / "voices-v1.0.bin"))
VOICES = set(tts.get_voices())

for line in sys.stdin:
    try:
        req = json.loads(line)
        voice = req.get("voice") if req.get("voice") in VOICES else "am_michael"
        lang = "en-gb" if voice[:1] == "b" else "en-us"
        samples, rate = tts.create(req["text"], voice=voice, speed=float(req.get("speed", 1.0)), lang=lang)
        pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
        with wave.open(req["path"], "wb") as w:
            w.setnchannels(1); w.setsampwidth(2); w.setframerate(rate); w.writeframes(pcm.tobytes())
        out = {"ok": True}
    except Exception as e:
        out = {"error": f"{type(e).__name__}: {e}"[:300]}
    print(json.dumps(out), flush=True)
