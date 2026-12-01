"""One entry point: `python -m skibodcs.voice.app`.
  --text    type what you'd say (no audio needed; good for testing anywhere)
  default   joystick PTT -> Whisper -> Router -> Piper -> headset"""
from __future__ import annotations
import argparse
import tomllib
from pathlib import Path

from .. import llm as llmmod
from .cockpit import load_table
from .link import DCSLink, HookClient, HookStatus
from .router import Router
from .state import World


GEAR_ALIASES = {"gear": ["landing gear", "wheels", "undercarriage"], "hook": ["tailhook", "arresting hook"],
                "master_arm": ["master arm", "weapons arm"]}


STT_KEYS = ("model", "device", "compute_type", "cpu_compute_type", "beam_size", "warmup")


def stt_kwargs(stt_cfg: dict) -> dict:
    return {k: v for k, v in stt_cfg.items() if k in STT_KEYS}


def build(cfg: dict):
    world = World(magvar_east=cfg.get("magvar_east", 0.0))
    if "theater" in cfg:
        from .theater import load_theater
        load_theater(world, cfg["theater"], cfg.get("wind_from"))
    table = load_table(cfg["airframe_table"])
    # Free-form speech -> the Studio's fast model under a hard deadline ([llm] voice_timeout); optional local fallback.
    llm = llmmod.make_llm(cfg, "voice") if llmmod.configured(cfg) else None
    fallback = llmmod.make_fallback_llm(cfg) if llm else None
    index = None
    if cfg.get("controls_file") and Path(cfg["controls_file"]).exists():
        from .. import controls as cl
        _, cs = cl.load(cfg["controls_file"])
        index = cl.ControlIndex(cs, crew=cfg.get("crew", ""))
        index.merge_curated(table, GEAR_ALIASES)
    router = Router(llm, table, world, cfg.get("callsign", "Viper 1-1"), cfg.get("awacs", "Magic"),
                    cfg.get("wingman", "Viper 1-2"), index=index, jtac=cfg.get("jtac", "Axeman"), fallback_llm=fallback)
    return world, router


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="skibodcs.toml")
    ap.add_argument("--text", action="store_true")
    a = ap.parse_args(argv)
    cfg = tomllib.loads(Path(a.config).read_text())
    world, router = build(cfg)
    if router.llm is not None:                                    # load the Studio's voice model in the background
        import threading
        threading.Thread(target=llmmod.warm_up, args=(router.llm,), daemon=True).start()
    link = DCSLink(world, cfg.get("telemetry_port", 14501), cfg.get("command_port", 14500))
    link.start()
    hook = HookClient(port=cfg.get("hook_command_port", 14510))
    HookStatus(world, cfg.get("hook_status_port", 14511)).start()

    def apply_cockpit(r, say) -> None:
        """Send clicks; read the cockpit argument before/after so we never claim a switch moved when it did not."""
        if not r.cockpit:
            return
        before = {a: link.read_arg(a) for a, _ in r.checks}
        if not link.send_all(r.cockpit):
            say("DCS not reachable: cockpit commands not sent."); return
        if r.checks:
            import time as _t; _t.sleep(0.5)
            for a, name in r.checks:
                after = link.read_arg(a)
                if before.get(a) is not None and after is not None and abs(after - before[a]) < 1e-3:
                    say(f"{name} unchanged.")

    seq_runner: dict = {"cur": None}

    def run_sequence(name: str, say) -> None:
        import threading
        from ..sequence import SequenceRunner, load_sequences
        f = cfg.get("sequence_file")
        seqs = load_sequences(f) if f and Path(f).exists() else {}
        steps = seqs.get(name) or (seqs.get("autostart") if name == "ready_to_taxi" else None)   # ED's autostart ends ready to taxi
        if not steps:
            say(f"No {name.replace('_', ' ')} sequence available for this aircraft yet."); return
        if seq_runner["cur"] is not None:
            seq_runner["cur"].abort()                       # never run two sequences at once
        runner = SequenceRunner(lambda d, c, v: link.send(d, c, v), say, send_icommand=link.send_icommand)
        seq_runner["cur"] = runner
        threading.Thread(target=lambda: runner.run(steps), daemon=True).start()

    def run_wingman(r) -> list[str]:
        """Send each wingman command; speak only what the sim confirmed."""
        from . import brevity as bv
        out = []
        wcs = bv.callsign_speech(cfg.get("wingman", "Viper 1-2"))
        for cmd in r.wingman:
            ok, detail = hook.request(cmd)
            out.append(f"{wcs}, {detail}." if ok else f"{wcs}, unable, {detail}.")
        return out

    if a.text:
        print("type what you'd say; blank line quits")
        while (line := input("> ").strip()):
            r = router.handle(line)
            print(f"[{r.source}]", *r.speech, *(f"(note: {n})" for n in r.notes))
            apply_cockpit(r, lambda m: print("  ", m))
            for line in run_wingman(r):
                print("  wingman:", line)
            for name in r.sequence:
                run_sequence(name, lambda m: print("  sequence:", m))
            if r.abort_sequence and seq_runner["cur"]:
                seq_runner["cur"].abort()
        return 0

    from .audio import FasterWhisperSTT, PiperTTS, PTTRecorder, RemoteSTT, RemoteTTS, play_wav, radio_fx
    stt_cfg, tts_cfg = dict(cfg.get("stt", {})), dict(cfg.get("tts", {}))
    # Default: Whisper on this PC's GPU (CPU int8 fallback) + local Piper. Optional: [stt]/[tts] server = "http://HOST:8766"
    # runs speech on another machine (voice/server.py) - adds a network hop, not recommended in combat.
    stt = RemoteSTT(stt_cfg["server"]) if stt_cfg.get("server") else FasterWhisperSTT(**stt_kwargs(stt_cfg))
    tts = RemoteTTS(tts_cfg["server"]) if tts_cfg.get("server") else PiperTTS(tts_cfg["model"])
    ptt = PTTRecorder(**cfg.get("ptt", {}))
    while True:
        wav = ptt.record_while_held()
        if not wav:
            continue
        r = router.handle(stt.transcribe(wav))
        spoken: list[str] = []
        apply_cockpit(r, spoken.append)
        for name in r.sequence:
            run_sequence(name, spoken.append)
        if r.abort_sequence and seq_runner["cur"]:
            seq_runner["cur"].abort()
        for line in r.speech + run_wingman(r) + spoken:
            play_wav(radio_fx(tts.synthesize(line)))


if __name__ == "__main__":
    raise SystemExit(main())
