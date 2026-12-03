"""HQ voice worker: local speech-to-text with Whisper (mlx), kept warm between commands.

Runs under a venv that has mlx-whisper (~/hq/stt/.venv, see README). hq.py starts it on the first
voice command and stops it after 10 idle minutes. Protocol: one JSON request per stdin line
{"path": <raw 16 kHz mono int16 PCM file>, "prompt": <vocabulary hint>} -> one JSON line {"text": ...} or {"error": ...}.
Audio never leaves this Mac: the model is loaded from the local Hugging Face cache with network access disabled.
"""
import json
import os
import sys

os.environ.setdefault("HF_HUB_OFFLINE", "1")
import numpy as np  # noqa: E402
import mlx_whisper  # noqa: E402

MODEL = "mlx-community/whisper-large-v3-turbo"

for line in sys.stdin:
    try:
        req = json.loads(line)
        pcm = np.fromfile(req["path"], dtype=np.int16).astype(np.float32) / 32768.0
        if pcm.size < 16000 * 0.25:
            out = {"text": ""}
        else:
            r = mlx_whisper.transcribe(pcm, path_or_hf_repo=MODEL, language="en", initial_prompt=req.get("prompt") or None,
                                       condition_on_previous_text=False, temperature=0.0, fp16=True)
            out = {"text": (r.get("text") or "").strip()}
    except Exception as e:  # report, keep serving
        out = {"error": f"{type(e).__name__}: {e}"[:300]}
    print(json.dumps(out), flush=True)
