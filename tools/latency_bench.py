"""Latency bench: transcript -> first TTS audio ready, for the fast path and the Studio LLM path.

Run on the sim PC (repo root, venv active):
  python tools/latency_bench.py --config skibodcs.toml --tts-model C:/piper/en_US-lessac-medium.onnx --stt-wav ptt_sample.wav
Without --tts-model a mock TTS is used (numbers then exclude Piper). Without --stt-wav, STT is not timed.
--raw also times the bare LLM call with NO deadline, so you see the model's true latency even when it is over budget.
Numbers printed are measured on the machine that runs this; nothing is estimated.
"""
from __future__ import annotations
import argparse
import io
import statistics
import sys
import time
import tomllib
import wave
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

FAST = ["Bogey dope", "Magic, Viper 1-1, picture", "Spiked", "Defending", "Two, break right", "Winchester",
        "Bingo fuel", "Axeman, ready to copy", "RTB", "Request rejoin", "Weapons free", "Check six"]
FREE = ["Viper 1-2, go after the guy that's lower than me on the left",
        "Axeman, talk me onto the target, I see a river and a bridge",
        "Two, stay high and cover me while I go in on the trucks",
        "Magic, is there anything coming at us from the north",
        "Axeman, can you mark the target with smoke"]


class MockTTS:
    def synthesize(self, text: str) -> bytes:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as o:
            o.setnchannels(1); o.setsampwidth(2); o.setframerate(22050); o.writeframes(b"\0\0" * 2205)
        return buf.getvalue()


def stats(xs: list[float]) -> str:
    if not xs:
        return "n/a"
    xs = sorted(xs)
    return f"median {statistics.median(xs)*1000:7.1f} ms   max {xs[-1]*1000:7.1f} ms   (n={len(xs)})"


def run(router, tts, phrases: list[str], stt_s: float = 0.0) -> list[tuple[str, str, float, str]]:
    rows = []
    for p in phrases:
        t0 = time.perf_counter()
        r = router.handle(p)
        lines = r.speech or [f"(wingman cmd {r.wingman[0]['intent']})" if r.wingman else "(silence)"]
        tts.synthesize(lines[0])                         # first audio ready to play
        rows.append((p, r.source, stt_s + time.perf_counter() - t0, lines[0]))
    return rows


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="skibodcs.toml")
    ap.add_argument("--tts-model", help="Piper .onnx (else mock TTS)")
    ap.add_argument("--stt-wav", help="a recorded push-to-talk WAV; times local Whisper per [stt]")
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--raw", action="store_true", help="also time the bare LLM call without the deadline")
    ap.add_argument("--no-llm", action="store_true")
    a = ap.parse_args(argv)

    from skibodcs import llm as L
    from skibodcs.voice.app import build, stt_kwargs
    p = Path(a.config)
    cfg = tomllib.loads(p.read_text()) if p.exists() else {}
    cfg.setdefault("airframe_table", str(ROOT / "airframes/f-16c.toml"))
    cfg.setdefault("llm", {})
    if a.no_llm:
        cfg.pop("llm"); cfg.pop("ollama", None)
    lc = L.llm_config(cfg)
    print(f"config: {p if p.exists() else '(none: Studio defaults)'}")
    if not a.no_llm:
        print(f"LLM: api={lc['api']} host={lc['host']} voice_model={lc['voice_model']} deadline={lc['voice_timeout']} s"
              f" fallback={lc['fallback_model'] or 'off'}")

    if a.tts_model:
        from skibodcs.voice.audio import PiperTTS
        tts, tts_name = PiperTTS(a.tts_model), "Piper"
        tts.synthesize("warm up")
    else:
        tts, tts_name = MockTTS(), "mock (Piper not timed)"
    print("TTS:", tts_name)

    stt_s = 0.0
    if a.stt_wav:
        from skibodcs.voice.audio import FasterWhisperSTT
        t0 = time.perf_counter()
        stt = FasterWhisperSTT(**stt_kwargs(dict(cfg.get("stt", {}))))
        print(f"STT: {stt.model_name} on {stt.device}/{stt.compute_type}, load {time.perf_counter()-t0:.1f} s"
              + (f"  (fell back: {stt.fallback_reason})" if stt.fallback_reason else ""))
        wav = Path(a.stt_wav).read_bytes()
        times = []
        for _ in range(3):
            t0 = time.perf_counter(); text = stt.transcribe(wav); times.append(time.perf_counter() - t0)
        stt_s = statistics.median(times)
        print(f"STT transcript: {text!r}   {stats(times)}")

    _, router = build(cfg)
    print("\n== fast path (no LLM) ==" + ("  [includes median STT]" if stt_s else ""))
    fast_t = []
    for _ in range(a.repeat):
        for ph, src, dt, line in run(router, tts, FAST, stt_s):
            fast_t.append(dt)
            if _ == 0:
                print(f"  {dt*1000:7.1f} ms  [{src}]  {ph!r} -> {line[:70]}")
    print("  fast path:", stats(fast_t))

    if a.no_llm or router.llm is None:
        return 0
    if a.raw:
        print("\n== raw LLM call, NO deadline ==")
        raw = L.make_llm(cfg, "generate", model=lc["voice_model"])
        raw.timeout = 60
        router_raw = type(router)(raw, router.table, router.world, router.callsign, router.awacs, router.wingman,
                                  index=router.index, jtac=router.jtac)
        rt = []
        for ph, src, dt, line in run(router_raw, tts, FREE[:2] + FREE, stt_s):   # first two = warm-up
            rt.append(dt); print(f"  {dt*1000:7.1f} ms  [{src}]  {ph!r} -> {line[:70]}")
        print("  raw (excluding 2 warm-up):", stats(rt[2:]))
    print("\n== LLM path (deadline enforced, as in the cockpit) ==")
    lt, unable = [], 0
    for _ in range(a.repeat):
        for ph, src, dt, line in run(router, tts, FREE, stt_s):
            lt.append(dt); unable += src == "unable"
            print(f"  {dt*1000:7.1f} ms  [{src}]  {ph!r} -> {line[:70]}")
    print("  LLM path:", stats(lt), f"  unable: {unable}/{len(lt)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
