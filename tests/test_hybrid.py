"""Studio-hybrid voice: crisp-call fast path, hard LLM deadline + 'unable', OpenAI-compatible client,
[llm] config split, GPU Whisper with CPU fallback, speech-server port."""
import json, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from skibodcs import llm as L
from skibodcs.voice.cockpit import load_table
from skibodcs.voice.router import Router
from skibodcs.voice.state import Airfield, Contact, World

AF = Path(__file__).parent.parent / "airframes/f-16c.toml"


class Boom:
    def chat(self, *a, **k): raise AssertionError("LLM must not be called on the fast path")


def fast_router(world=None):
    return Router(Boom(), load_table(AF), world or World(), callsign="Viper 1-1", wingman="Viper 1-2", awacs="Magic")


FAST_CASES = [
    ("Bogey dope.", "comms", "bogey_dope"), ("Magic, Viper 1-1, bogey dope", "comms", "bogey_dope"),
    ("request picture", "comms", "picture"), ("Magic, picture.", "comms", "picture"),
    ("Spiked!", "comms", "bogey_dope"), ("spiked two seven zero", "comms", "bogey_dope"),
    ("check six", "comms", "bogey_dope"), ("Magic, declare", "comms", "declare"),
    ("Winchester.", "comms", "winchester"), ("Viper 1-1, bingo fuel", "comms", "bingo"),
    ("radio check", "comms", "radio_check"), ("request taxi", "comms", "atc_taxi"),
    ("Tower, request takeoff", "comms", "atc_takeoff"), ("inbound for landing", "comms", "atc_inbound"),
    ("Axeman, ready to copy", "comms", "jtac_nine_line"), ("ready for tasking", "comms", "jtac_nine_line"),
    ("checking in", "comms", "jtac_checkin"), ("ready for readback", "comms", "jtac_readback"),
    ("request BDA", "comms", "jtac_bda"),
    ("Weapons free!", "wingman", "weapons_free"), ("hold fire", "wingman", "weapons_hold"),
    ("Defending!", "wingman", "cover_me"), ("engaged defensive", "wingman", "cover_me"),
    ("cover me", "wingman", "cover_me"), ("engage bandits", "wingman", "engage_bandits"),
    ("engage nearest", "wingman", "engage_nearest"), ("engage ground targets", "wingman", "engage_ground"),
    ("SEAD", "wingman", "engage_sead"), ("break left", "wingman", "break_left"),
    ("Two, break right!", "wingman", "break_right"), ("RTB", "wingman", "rtb"),
    ("request rejoin", "wingman", "rejoin"), ("Viper 1-2, rejoin", "wingman", "rejoin"),
    ("say status", "wingman", "status"), ("cleared hot", "wingman", "cleared_hot"),
]


@pytest.mark.parametrize("text,domain,intent", FAST_CASES)
def test_combat_calls_take_fast_path(text, domain, intent):
    r = fast_router()
    p = r._fast(text)
    assert p is not None, text
    c = p.commands[0]
    assert (c.domain, c.intent) == (domain, intent)
    res = r.handle(text)
    assert res.source == "fast"


def test_fast_path_who_prefix():
    r = fast_router()
    assert r._fast("Two, break right").commands[0].who == "2"
    assert r._fast("Viper 1-2, rejoin").commands[0].who == "wingman"
    assert r._fast("element, engage bandits").commands[0].who == "element"
    assert r._fast("rejoin").commands[0].who == ""
    assert fast_router().handle("Two, rejoin").wingman[0]["params"] == {"who": "2"}


@pytest.mark.parametrize("text", ["don't break left", "do not rtb", "negative, weapons free",
                                  "I think we should probably rtb soon", "rtb when able", "what's the weather"])
def test_not_crisp_goes_to_llm(text):
    assert fast_router()._fast(text) is None


def test_declare_winchester_bingo_speech():
    w = World(); w.own.lat, w.own.lon = 42.0, 42.0
    w.contacts = [Contact("77", 42.2, 42.2, 20000, 90, 400, "red")]
    w.airfields = [Airfield("Kutaisi", 42.18, 42.48, 150, [70])]
    r = fast_router(w)
    assert "no lock" in r.handle("declare").speech[0]
    w.own.lock_id = "77"
    assert r.handle("Magic, declare").speech[0].endswith("hostile.")
    w.contacts[0].coalition = "blue"
    assert r.handle("declare").speech[0].endswith("friendly.")
    assert "copy winchester" in r.handle("winchester").speech[0]
    b = r.handle("bingo").speech[0]
    assert "copy bingo, Kutaisi" in b


# ---------- hard deadline + unable

class Slow:
    def __init__(self, s, reply='{"commands": []}'): self.s, self.reply, self.calls = s, reply, 0
    def chat(self, messages, schema=None):
        self.calls += 1; time.sleep(self.s); return self.reply


def test_deadline_llm_enforces_wall_clock():
    d = L.DeadlineLLM(Slow(2.0), 0.2)
    t0 = time.perf_counter()
    with pytest.raises(L.LLMTimeout):
        d.chat([{"role": "user", "content": "x"}])
    assert time.perf_counter() - t0 < 0.5


def test_llm_timeout_says_unable_through_wingman():
    r = Router(L.DeadlineLLM(Slow(2.0), 0.2), load_table(AF), World(), wingman="Viper 1-2")
    t0 = time.perf_counter()
    res = r.handle("JTAC, talk me onto the target by the river bend")
    assert time.perf_counter() - t0 < 0.6
    assert res.source == "unable" and res.speech == ["Viper one two, unable, say again."]
    assert "LLM unavailable" in res.notes[0]


def test_connection_refused_says_unable():
    r = Router(L.make_llm({"llm": {"host": "http://127.0.0.1:9", "voice_timeout": 1.0}}, "voice"), load_table(AF), World())
    res = r.handle("kill the guy on the left side of the bridge")
    assert res.source == "unable" and "unable" in res.speech[0]


def test_local_fallback_model_answers_when_studio_misses():
    reply = json.dumps({"commands": [{"domain": "wingman", "intent": "cover_me"}]})
    r = Router(L.DeadlineLLM(Slow(2.0), 0.2), load_table(AF), World(), fallback_llm=Slow(0.0, reply))
    res = r.handle("stay on my wing and watch my back")
    assert res.source == "llm" and res.wingman[0]["intent"] == "cover_me"


# ---------- config split

def test_llm_config_defaults_point_at_studio_not_localhost():
    lc = L.llm_config({})
    assert lc["host"] == "http://192.168.68.190:11434" and "localhost" not in lc["host"]
    assert lc["voice_model"] == "agent-fast" and lc["generate_model"] == "general-quality"
    assert lc["voice_timeout"] == 2.5 and lc["generate_timeout"] >= 300 and lc["fallback_model"] == ""
    assert L.llm_config({"llm": {"api": "openai"}})["host"] == "http://192.168.68.190:8787/v1"


def test_old_ollama_section_still_works():
    lc = L.llm_config({"ollama": {"host": "http://h:11434", "model": "m1"}})
    assert lc["host"] == "http://h:11434" and lc["voice_model"] == lc["generate_model"] == "m1"


def test_make_llm_roles_and_aliases():
    v = L.make_llm({"llm": {}}, "voice")
    assert isinstance(v, L.DeadlineLLM) and v.deadline == 2.5
    assert v.inner.model == "inkling-2-mini:26b-a5b-nvfp4"            # alias resolved for native Ollama
    g = L.make_llm({"llm": {}}, "generate")
    assert isinstance(g, L.OllamaClient) and g.model == "qwen3.8:27b-mxfp8" and g.timeout >= 300
    o = L.make_llm({"llm": {"api": "openai"}}, "voice")
    assert isinstance(o.inner, L.OpenAIClient) and o.inner.model == "agent-fast"   # proxy resolves its own alias
    assert L.make_fallback_llm({"llm": {}}) is None
    fb = L.make_fallback_llm({"llm": {"fallback_model": "qwen3:4b"}})
    assert fb.inner.host == "http://127.0.0.1:11434" and fb.inner.model == "qwen3:4b"


# ---------- OpenAI-compatible client

def _openai_server(handler_fn):
    seen = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            seen.append((self.path, body, self.headers.get("Authorization")))
            code, out = handler_fn(body)
            data = json.dumps(out).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data))); self.end_headers(); self.wfile.write(data)

        def log_message(self, *a): pass
    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, seen


def _choice(content): return {"choices": [{"message": {"content": content}}]}


def test_openai_client_json_schema(monkeypatch):
    srv, seen = _openai_server(lambda b: (200, _choice('<think>hm</think>{"commands": []}')))
    monkeypatch.setenv("SKIBODCS_TEST_KEY", "k-test")
    try:
        c = L.OpenAIClient("agent-fast", f"http://127.0.0.1:{srv.server_address[1]}", api_key_env="SKIBODCS_TEST_KEY")
        assert json.loads(c.chat([{"role": "user", "content": "x"}], {"type": "object"})) == {"commands": []}
        path, body, auth = seen[0]
        assert path == "/v1/chat/completions" and body["model"] == "agent-fast"
        assert body["response_format"]["type"] == "json_schema" and body["response_format"]["json_schema"]["schema"] == {"type": "object"}
        assert auth == "Bearer k-test"
    finally:
        srv.shutdown()


def test_openai_client_falls_back_to_prompt_when_schema_rejected():
    def h(b):
        if b.get("response_format", {}).get("type") == "json_schema":
            return 400, {"error": "response_format not supported"}
        return 200, _choice('```json\n{"commands": [{"domain": "none"}]}\n```')
    srv, seen = _openai_server(h)
    try:
        c = L.OpenAIClient("agent-fast", f"http://127.0.0.1:{srv.server_address[1]}/v1")
        out = c.chat([{"role": "system", "content": "sys"}, {"role": "user", "content": "x"}], {"type": "object"})
        assert json.loads(out) == {"commands": [{"domain": "none"}]}
        assert c.structured == "prompt" and "JSON schema" in seen[1][1]["messages"][0]["content"]
        c.chat([{"role": "user", "content": "y"}], {"type": "object"})
        assert len(seen) == 3 and seen[2][1]["response_format"]["type"] == "json_object"   # no more json_schema attempts
    finally:
        srv.shutdown()


def test_router_through_openai_client_end_to_end():
    reply = json.dumps({"commands": [{"domain": "wingman", "intent": "engage_sead", "who": "element"}]})
    srv, _ = _openai_server(lambda b: (200, _choice(reply)))
    try:
        cfg = {"llm": {"api": "openai", "host": f"http://127.0.0.1:{srv.server_address[1]}/v1"}}
        r = Router(L.make_llm(cfg, "voice"), load_table(AF), World())
        res = r.handle("element go kill that SA-6 north of the lake")
        assert res.source == "llm" and res.wingman[0]["intent"] == "engage_sead" and res.wingman[0]["params"] == {"who": "element"}
    finally:
        srv.shutdown()


# ---------- CLI reads skibodcs.toml

def test_cli_generate_llm_reads_toml(tmp_path):
    from skibodcs import cli
    from types import SimpleNamespace
    t = tmp_path / "skibodcs.toml"
    t.write_text('[llm]\napi = "openai"\nhost = "http://studio:8787/v1"\ngenerate_model = "general-quality"\n')
    c = cli._generate_llm(SimpleNamespace(config=str(t), model=None, host=None))
    assert isinstance(c, L.OpenAIClient) and c.base == "http://studio:8787/v1" and c.model == "general-quality"
    c = cli._generate_llm(SimpleNamespace(config=str(tmp_path / "missing.toml"), model=None, host=None))
    assert isinstance(c, L.OllamaClient) and c.host == "http://192.168.68.190:11434"
    c = cli._generate_llm(SimpleNamespace(config=str(t), model="x", host="http://other:1/v1"))
    assert c.model == "x" and c.base == "http://other:1/v1"


def test_cli_parsers_have_no_localhost_default(capsys):
    import skibodcs.cli as cli
    src = Path(cli.__file__).read_text()
    assert "localhost:11434" not in src


# ---------- STT on GPU with CPU fallback

class FakeSeg:
    def __init__(self, t): self.text = t


class FakeModel:
    def __init__(self, name, device, compute_type, fail_load=False, fail_run=None):
        if fail_load:
            raise RuntimeError("CUDA driver version is insufficient")
        self.name, self.device, self.compute_type, self.fail_run, self.runs = name, device, compute_type, fail_run, 0

    def transcribe(self, f, **kw):
        self.runs += 1
        if self.fail_run and self.device == "cuda" and self.runs > 1:
            raise RuntimeError(self.fail_run)
        return iter([FakeSeg(" bogey dope")]), None


def test_whisper_uses_cuda_float16_by_default():
    from skibodcs.voice.audio import FasterWhisperSTT
    s = FasterWhisperSTT(loader=lambda n, device, compute_type: FakeModel(n, device, compute_type))
    assert (s.device, s.compute_type, s.m.name) == ("cuda", "float16", "small.en")
    assert s.m.runs == 1                                              # warm-up ran on load
    assert s.transcribe(b"") == "bogey dope"


def test_whisper_falls_back_to_cpu_int8_when_cuda_missing():
    from skibodcs.voice.audio import FasterWhisperSTT
    s = FasterWhisperSTT("turbo", loader=lambda n, device, compute_type: FakeModel(n, device, compute_type, fail_load=device == "cuda"))
    assert (s.device, s.compute_type, s.m.name) == ("cpu", "int8", "large-v3-turbo") and "CUDA" in s.fallback_reason


def test_whisper_falls_back_at_runtime_on_cudnn_error():
    from skibodcs.voice.audio import FasterWhisperSTT
    s = FasterWhisperSTT("distil", loader=lambda n, device, compute_type: FakeModel(n, device, compute_type,
                                                                                    fail_run="Could not load library cudnn_ops64_9.dll"))
    assert s.device == "cuda" and s.m.name == "distil-large-v3"
    assert s.transcribe(b"") == "bogey dope" and s.device == "cpu"


def test_stt_kwargs_filter_and_speech_port():
    from skibodcs.voice.app import stt_kwargs
    from skibodcs.voice.server import SPEECH_PORT
    assert stt_kwargs({"model": "small.en", "device": "cuda", "server": ""}) == {"model": "small.en", "device": "cuda"}
    assert SPEECH_PORT == 8766 != 8765                                # 8765 is the mission-builder UI


def test_warm_up_lifts_deadline_and_restores_timeout():
    class C:
        timeout = 2.5
        def chat(self, m, schema=None):
            assert self.timeout == 120.0; return "{}"
    c = C(); d = L.DeadlineLLM(c, 2.5)
    assert L.warm_up(d, log=lambda *_: None) is not None and c.timeout == 2.5
    assert L.warm_up(L.make_llm({"llm": {"host": "http://127.0.0.1:9"}}, "voice"), log=lambda *_: None) is None


def test_example_toml_parses_and_uses_hybrid_defaults():
    import tomllib
    c = tomllib.loads((Path(__file__).parent.parent / "skibodcs.example.toml").read_text())
    assert c["llm"]["voice_model"] == "agent-fast" and c["llm"]["voice_timeout"] == 2.5
    assert c["stt"]["device"] == "cuda" and c["stt"]["compute_type"] == "float16" and "server" not in c["stt"]
