from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import shutil
import subprocess
import sys
import traceback
import wave

# Limitar hilos en CPU para no pelear con llama.cpp (--cpu-moe) ni el navegador
for _env_var in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "VECLIB_MAXIMUM_THREADS", "NUMEXPR_NUM_THREADS"):
    os.environ.setdefault(_env_var, "4")

import numpy as np

SPANISH_VOICE_IDS = {
    "Iker", "Borja", "Guillermo", "Izan", "Nuno", "Igor",
    "Noa", "Alba", "Candela", "Lucía-Sol", "Celia", "Alicia", "Nerea", "Rebeca",
    "Regina", "Jimena", "Ximena", "Danae", "Azucena", "Lalo", "Aldo", "Yael",
    "Ulises", "Leonel", "Nico",
}


def _pcm_float_to_wav(samples: np.ndarray, sample_rate: int) -> bytes:
    arr = np.asarray(samples, dtype=np.float32).reshape(-1)
    if arr.size > 0:
        peak = float(np.max(np.abs(arr)))
        if peak > 0.98:
            arr = arr * (0.95 / peak)
    pcm16 = np.clip(arr * 32767.0, -32768, 32767).astype(np.int16)
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(pcm16.tobytes())
    return buf.getvalue()


def _apply_igor_wav_dsp(wav_bytes: bytes, sample_rate: int = 24000) -> bytes:
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin or not wav_bytes:
        return wav_bytes
    af = (
        "rubberband=pitch=0.92:tempo=0.95:formant=preserved:pitchq=quality,"
        "highpass=f=60,"
        "equalizer=f=95:t=q:w=1.0:g=3.5,"
        "equalizer=f=270:t=q:w=1.4:g=-3.5,"
        "equalizer=f=3600:t=q:w=1.5:g=2.5,"
        "acompressor=threshold=-20dB:ratio=2.5:attack=15:release=150:makeup=2,"
        "alimiter=limit=0.95"
    )
    try:
        popen_kw = {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)} if sys.platform == "win32" else {}
        res = subprocess.run(
            [
                ffmpeg_bin, "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0", "-af", af,
                "-ar", str(sample_rate), "-ac", "1", "-f", "s16le", "pipe:1",
            ],
            input=wav_bytes,
            capture_output=True,
            timeout=10,
            **popen_kw,
        )
        if res.returncode == 0 and len(res.stdout) >= 2:
            buf = io.BytesIO()
            with wave.open(buf, "wb") as wf:
                wf.setnchannels(1)
                wf.setsampwidth(2)
                wf.setframerate(sample_rate)
                wf.writeframes(res.stdout)
            return buf.getvalue()
    except Exception:
        pass
    return wav_bytes


def _load_tts():
    with contextlib.redirect_stdout(sys.stderr):
        import ptts
        return ptts.TTS("hf://ldenoue/phonon-40m-es", lang="es", device="cpu")


def _resolve_voice(voice: str, default_voice: str = "Igor") -> str:
    v = (voice or "").strip()
    if v in SPANISH_VOICE_IDS:
        return v
    # Mapear alias históricos de Kokoro/OmniVoice a la voz por defecto de MyKOS
    return default_voice if default_voice in SPANISH_VOICE_IDS else "Igor"


def main() -> None:
    tts = None
    sr = 24000
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
            text = str(req.get("text", "")).strip()
            default_voice = str(req.get("default_voice", "Igor")).strip() or "Igor"
            voice = _resolve_voice(str(req.get("voice", "")), default_voice)
            if not text:
                raise ValueError("El texto de voz está vacío")
            if tts is None:
                tts = _load_tts()
                sr = int(tts.sample_rate)
            with contextlib.redirect_stdout(sys.stderr):
                base_voice = "Nuno" if voice == "Igor" else voice
                samples = tts.synth(text, voice=base_voice)
            wav_bytes = _pcm_float_to_wav(samples, sr)
            if voice == "Igor":
                wav_bytes = _apply_igor_wav_dsp(wav_bytes, sr)
            resp = {
                "ok": True,
                "audio": base64.b64encode(wav_bytes).decode("ascii"),
                "content_type": "audio/wav",
                "voice": voice,
                "engine": "Phonon-40M-ES local (CPU · 0 VRAM)",
                "external_services": False,
                "api_key_required": False,
            }
        except Exception as exc:
            resp = {
                "ok": False,
                "error": str(exc),
                "traceback": traceback.format_exc(limit=2),
            }
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
