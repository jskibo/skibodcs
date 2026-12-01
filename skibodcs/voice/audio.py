"""Audio interfaces. Real backends import their libs lazily so the rest of the
app (and the tests) work on machines without audio/ML packages.
NOTE: real backends below are UNTESTED in the build sandbox."""
from __future__ import annotations
import io
import wave
from typing import Protocol


class STT(Protocol):
    def transcribe(self, wav: bytes) -> str: ...


class TTS(Protocol):
    def synthesize(self, text: str) -> bytes: ...          # returns WAV bytes


# Short names accepted for [stt] model (anything else is passed to faster-whisper as-is: a size or a local path).
WHISPER_ALIASES = {"distil": "distil-large-v3", "distil-small": "distil-small.en", "turbo": "large-v3-turbo"}
_GPU_ERR = ("cuda", "cudnn", "cublas", "gpu", "out of memory", "ctranslate2")


def _silence_wav(seconds: float = 0.5, sr: int = 16000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as o:
        o.setnchannels(1); o.setsampwidth(2); o.setframerate(sr); o.writeframes(b"\0\0" * int(sr * seconds))
    return buf.getvalue()


class FasterWhisperSTT:
    """Whisper on the sim PC's GPU by default (RTX 5090: small.en float16 needs ~1 GB VRAM, ~0.2 s per short call).
    If CUDA is not usable (no NVIDIA driver, missing cuDNN/cuBLAS DLLs, out of VRAM) it falls back to CPU int8 on its own,
    at load time or on the first failing transcription, and keeps working. device: cuda | cpu | auto."""
    def __init__(self, model: str = "small.en", device: str = "cuda", compute_type: str = "float16",
                 cpu_compute_type: str = "int8", beam_size: int = 1, warmup: bool = True, loader=None):
        self.model_name = WHISPER_ALIASES.get(model, model)
        self.cpu_compute_type, self.beam_size = cpu_compute_type, beam_size
        if loader is None:
            from faster_whisper import WhisperModel
            loader = WhisperModel
        self._loader = loader
        self.fallback_reason = ""
        if device in ("cuda", "auto"):
            try:
                self.m = loader(self.model_name, device="cuda", compute_type=compute_type if device == "cuda" else "float16")
                self.device, self.compute_type = "cuda", compute_type
                if warmup:
                    self._run(_silence_wav(), vad=False)          # loads the CUDA kernels now, not on the first radio call
            except Exception as e:                                # noqa: BLE001
                self._to_cpu(e)
        else:
            self.m = loader(self.model_name, device=device, compute_type=compute_type)
            self.device, self.compute_type = device, compute_type

    def _to_cpu(self, err: Exception):
        self.fallback_reason = f"{type(err).__name__}: {err}"[:300]
        print(f"[stt] CUDA unavailable ({self.fallback_reason}); using CPU {self.cpu_compute_type}")
        self.m = self._loader(self.model_name, device="cpu", compute_type=self.cpu_compute_type)
        self.device, self.compute_type = "cpu", self.cpu_compute_type

    def _run(self, wav: bytes, vad: bool = True) -> str:
        segs, _ = self.m.transcribe(io.BytesIO(wav), language="en", beam_size=self.beam_size, vad_filter=vad)
        return " ".join(s.text for s in segs).strip()            # segments are lazy: decoding happens here

    def transcribe(self, wav: bytes) -> str:
        try:
            return self._run(wav)
        except Exception as e:                                    # noqa: BLE001
            if self.device != "cuda" or not any(k in str(e).lower() for k in _GPU_ERR):
                raise
            self._to_cpu(e)
            return self._run(wav)


class PiperTTS:
    """Runs Piper as `python -m piper -m MODEL -f out.wav` (the pip package `piper-tts`; works inside the venv with no PATH setup).
    `-m` / `-f` are accepted by both the current Python CLI and the old C++ binary, unlike --output_file vs --output-file.
    Pass piper_exe to use a standalone piper.exe instead."""
    def __init__(self, model_path: str, piper_exe: str | None = None):
        self.model, self.exe = model_path, piper_exe

    def command(self, out_path: str) -> list[str]:
        import sys
        base = [self.exe] if self.exe else [sys.executable, "-m", "piper"]
        return base + ["-m", self.model, "-f", out_path]

    def synthesize(self, text: str) -> bytes:
        import os, subprocess, tempfile
        fd, out = tempfile.mkstemp(suffix=".wav"); os.close(fd)
        try:
            r = subprocess.run(self.command(out), input=text.encode(), capture_output=True)
            if r.returncode != 0:
                raise RuntimeError("piper failed: " + r.stderr.decode(errors="replace")[-300:])
            with open(out, "rb") as f:
                return f.read()
        finally:
            os.unlink(out)


def _http_error(e: Exception) -> str:
    import json, urllib.error
    if isinstance(e, urllib.error.HTTPError):
        try:
            return f"HTTP {e.code}: {json.loads(e.read()).get('error', '')}"
        except Exception:                                            # noqa: BLE001
            return f"HTTP {e.code}"
    return str(e)


class RemoteSTT:
    """Whisper running on another machine (see voice/server.py). Raises RuntimeError with the reason on failure."""
    def __init__(self, url: str, timeout: float = 15.0):
        self.url, self.timeout = url.rstrip("/"), timeout

    def transcribe(self, wav: bytes) -> str:
        import json, urllib.request
        req = urllib.request.Request(self.url + "/stt", data=wav, headers={"Content-Type": "audio/wav"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return str(json.loads(r.read()).get("text", "")).strip()
        except Exception as e:                                       # noqa: BLE001
            raise RuntimeError(f"speech server STT failed: {_http_error(e)}") from e


class RemoteTTS:
    def __init__(self, url: str, timeout: float = 15.0):
        self.url, self.timeout = url.rstrip("/"), timeout

    def synthesize(self, text: str) -> bytes:
        import json, urllib.request
        req = urllib.request.Request(self.url + "/tts", data=json.dumps({"text": text}).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return r.read()
        except Exception as e:                                       # noqa: BLE001
            raise RuntimeError(f"speech server TTS failed: {_http_error(e)}") from e


def radio_fx(wav: bytes, lo: float = 300.0, hi: float = 3400.0, drive: float = 1.8) -> bytes:
    """Band-limit to the radio passband and add mild clipping. Pure numpy."""
    import numpy as np
    with wave.open(io.BytesIO(wav)) as w:
        n, sr, ch = w.getnframes(), w.getframerate(), w.getnchannels()
        x = np.frombuffer(w.readframes(n), dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        x = x.reshape(-1, ch).mean(axis=1)
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1.0 / sr)
    X[(f < lo) | (f > hi)] = 0
    y = np.tanh(np.fft.irfft(X, len(x)) * drive)
    y = y / max(1e-6, float(np.abs(y).max())) * 0.9
    buf = io.BytesIO()
    with wave.open(buf, "wb") as o:
        o.setnchannels(1); o.setsampwidth(2); o.setframerate(sr)
        o.writeframes((y * 32767).astype(np.int16).tobytes())
    return buf.getvalue()


def play_wav(wav: bytes):
    import sounddevice as sd, soundfile as sf
    data, sr = sf.read(io.BytesIO(wav))
    sd.play(data, sr); sd.wait()


class PTTRecorder:
    """Records while push-to-talk is held. Either a joystick button (pygame) or a keyboard key (the `keyboard` package, global:
    it works while DCS has focus). Pass key="right ctrl" for the keyboard; otherwise joystick_index / button are used."""
    def __init__(self, joystick_index: int = 0, button: int = 0, samplerate: int = 16000, key: str | None = None):
        self.sr, self.key = samplerate, key
        if key:
            import keyboard                                           # pip install keyboard
            self.kb = keyboard
        else:
            import pygame
            pygame.init(); pygame.joystick.init()
            self.js = pygame.joystick.Joystick(joystick_index); self.js.init()
            self.button, self.pg = button, pygame

    def _held(self) -> bool:
        if self.key:
            return bool(self.kb.is_pressed(self.key))
        self.pg.event.pump()
        return bool(self.js.get_button(self.button))

    def record_while_held(self) -> bytes | None:
        import time, numpy as np, sounddevice as sd
        while not self._held():
            time.sleep(0.01)
        chunks = []
        with sd.InputStream(samplerate=self.sr, channels=1, dtype="int16",
                            callback=lambda d, f, t, s: chunks.append(d.copy())):
            while self._held():
                time.sleep(0.01)
        if not chunks:
            return None
        pcm = np.concatenate(chunks).tobytes()
        buf = io.BytesIO()
        with wave.open(buf, "wb") as o:
            o.setnchannels(1); o.setsampwidth(2); o.setframerate(self.sr); o.writeframes(pcm)
        return buf.getvalue()
