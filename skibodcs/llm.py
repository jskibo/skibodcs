"""Minimal LLM client layer. Stdlib only.

Two wire formats, picked by config (`[llm] api`):
  * "ollama"  - Ollama's native /api/chat. A JSON schema in `format` constrains decoding to that schema.
  * "openai"  - any OpenAI-compatible /v1/chat/completions (e.g. the Studio proxy on :8787 with its aliases).
                Structured output via response_format=json_schema; if the server rejects that, it falls back
                to "schema in the prompt + parse/validate" and remembers the downgrade.

Two roles, two budgets:
  * voice    - free-form radio calls. Hard deadline (default 2.5 s). On timeout/error the router answers
               "unable" (or an optional small local fallback model answers instead).
  * generate - mission/campaign generation. Long timeout, bigger model.
"""
from __future__ import annotations
import json
import os
import re
import threading
import urllib.error
import urllib.request
from typing import Protocol

STUDIO_HOST = "192.168.68.190"
OLLAMA_PORT, PROXY_PORT = 11434, 8787
# Proxy aliases on the Studio (~/john-ai/configs/model-aliases.json) -> the Ollama tag behind them. Used only when
# api = "ollama" (native Ollama has no aliases); with api = "openai" the alias is sent as-is to the proxy.
STUDIO_ALIASES = {
    "agent-fast": "inkling-2-mini:26b-a5b-nvfp4",
    "general-quality": "qwen3.8:27b-mxfp8",
    "agent-quality": "qwen3.8:27b-mxfp8",
    "vision": "qwen3.8:27b-mxfp8",
}
DEFAULTS = {
    "api": "ollama",
    "host": f"http://{STUDIO_HOST}:{OLLAMA_PORT}",          # api = "openai" -> http://192.168.68.190:8787/v1
    "voice_model": "agent-fast",
    "generate_model": "general-quality",
    "voice_timeout": 2.5,
    "generate_timeout": 600.0,
    "fallback_model": "",                                  # e.g. "qwen3:4b" on the sim PC's own Ollama; off by default
    "fallback_host": "http://127.0.0.1:11434",
    "fallback_timeout": 2.0,
    "structured": "json_schema",                           # openai only: json_schema | prompt
    "api_key_env": "",                                     # openai only: NAME of an env var holding the key (never the key)
    "keep_alive": "30m",                                   # ollama only: keep the voice model loaded between calls
}


class LLM(Protocol):
    def chat(self, messages: list[dict], schema: dict | None = None) -> str: ...


class LLMTimeout(TimeoutError):
    pass


def _clean_json(text: str) -> str:
    """Strip <think> blocks and ``` fences; return the first JSON object/array in the text."""
    t = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S).strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", t, flags=re.S)
    if m:
        t = m.group(1).strip()
    if t[:1] in "{[":
        return t
    i = min([p for p in (t.find("{"), t.find("[")) if p >= 0], default=-1)
    return t[i:] if i >= 0 else t


class OllamaClient:
    def __init__(self, model: str, host: str = f"http://{STUDIO_HOST}:{OLLAMA_PORT}",
                 temperature: float = 0.2, timeout: float = 120.0, num_ctx: int = 8192,
                 think: bool = False, keep_alive: str = "30m"):
        self.model, self.host = STUDIO_ALIASES.get(model, model), host.rstrip("/")
        self.temperature, self.timeout, self.num_ctx = temperature, timeout, num_ctx
        self.think, self.keep_alive = think, keep_alive

    def chat(self, messages: list[dict], schema: dict | None = None) -> str:
        # think=False: reasoning models (qwen3, gpt-oss) must not spend seconds "thinking" before a one-line intent;
        # keep_alive keeps the model loaded between radio calls.
        body = {"model": self.model, "messages": messages, "stream": False, "think": self.think, "keep_alive": self.keep_alive,
                "options": {"temperature": self.temperature, "num_ctx": self.num_ctx}}
        if schema is not None:
            body["format"] = schema
        req = urllib.request.Request(f"{self.host}/api/chat", json.dumps(body).encode(),
                                     {"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read())["message"]["content"]


class OpenAIClient:
    """OpenAI-compatible chat completions. `host` may end in /v1 or not."""
    def __init__(self, model: str, host: str = f"http://{STUDIO_HOST}:{PROXY_PORT}/v1", temperature: float = 0.2,
                 timeout: float = 120.0, structured: str = "json_schema", api_key_env: str = "",
                 max_tokens: int | None = None):
        h = host.rstrip("/")
        self.base = h if h.endswith("/v1") else h + "/v1"
        self.model, self.temperature, self.timeout = model, temperature, timeout
        self.structured, self.api_key_env, self.max_tokens = structured, api_key_env, max_tokens

    def _post(self, body: dict) -> dict:
        headers = {"Content-Type": "application/json"}
        key = os.environ.get(self.api_key_env, "") if self.api_key_env else ""
        if key:
            headers["Authorization"] = "Bearer " + key
        req = urllib.request.Request(f"{self.base}/chat/completions", json.dumps(body).encode(), headers)
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.loads(r.read())

    def chat(self, messages: list[dict], schema: dict | None = None) -> str:
        body: dict = {"model": self.model, "messages": messages, "stream": False, "temperature": self.temperature}
        if self.max_tokens:
            body["max_tokens"] = self.max_tokens
        if schema is not None and self.structured == "json_schema":
            body["response_format"] = {"type": "json_schema",
                                       "json_schema": {"name": "result", "schema": schema, "strict": True}}
            try:
                return _clean_json(self._post(body)["choices"][0]["message"]["content"])
            except urllib.error.HTTPError as e:
                if e.code not in (400, 415, 422, 501):
                    raise
                self.structured = "prompt"                     # server does not do json_schema; stop asking
                body.pop("response_format")
        if schema is not None:
            note = ("Reply with ONE JSON object only, no prose, no code fences. It must validate against this JSON schema:\n"
                    + json.dumps(schema, separators=(",", ":")))
            msgs = list(messages)
            if msgs and msgs[0].get("role") == "system":
                msgs[0] = {**msgs[0], "content": msgs[0]["content"] + "\n\n" + note}
            else:
                msgs.insert(0, {"role": "system", "content": note})
            body["messages"] = msgs
            body["response_format"] = {"type": "json_object"}
            try:
                return _clean_json(self._post(body)["choices"][0]["message"]["content"])
            except urllib.error.HTTPError as e:
                if e.code not in (400, 415, 422, 501):
                    raise
                body.pop("response_format")
        content = self._post(body)["choices"][0]["message"]["content"]
        return _clean_json(content) if schema is not None else content


class DeadlineLLM:
    """Wraps a client with a HARD wall-clock deadline. urllib's timeout is per socket operation (a slow trickle of
    bytes can exceed it), so the call runs on a daemon thread and we stop waiting at the deadline."""
    def __init__(self, inner: LLM, deadline: float):
        self.inner, self.deadline = inner, deadline

    def chat(self, messages: list[dict], schema: dict | None = None) -> str:
        box: dict = {}

        def run():
            try:
                box["out"] = self.inner.chat(messages, schema)
            except BaseException as e:                          # noqa: BLE001
                box["err"] = e
        t = threading.Thread(target=run, daemon=True)
        t.start(); t.join(self.deadline)
        if t.is_alive():
            raise LLMTimeout(f"no answer within {self.deadline:g} s")
        if "err" in box:
            raise box["err"]
        return box["out"]


def llm_config(cfg: dict) -> dict:
    """Merged [llm] settings. Old configs with only [ollama] host/model keep working (that model for both roles)."""
    out = dict(DEFAULTS)
    old = cfg.get("ollama") or {}
    if old:
        out["host"] = old.get("host", out["host"])
        if old.get("model"):
            out["voice_model"] = out["generate_model"] = old["model"]
    new = cfg.get("llm") or {}
    if new.get("api") == "openai" and "host" not in new and not old:
        out["host"] = f"http://{STUDIO_HOST}:{PROXY_PORT}/v1"
    out.update(new)
    return out


def configured(cfg: dict) -> bool:
    return "llm" in cfg or bool(cfg.get("ollama"))


def _client(lc: dict, model: str, host: str, timeout: float, api: str | None = None) -> LLM:
    api = api or lc["api"]
    if api == "openai":
        return OpenAIClient(model, host, timeout=timeout, structured=lc.get("structured", "json_schema"),
                            api_key_env=lc.get("api_key_env", ""))
    if api != "ollama":
        raise ValueError(f"[llm] api must be 'ollama' or 'openai', not {api!r}")
    return OllamaClient(model, host, timeout=timeout, keep_alive=str(lc.get("keep_alive", "30m")))


def warm_up(client: LLM, log=print) -> float | None:
    """One tiny call with no deadline so the voice model is resident before the first radio call. Returns seconds."""
    import time
    inner = getattr(client, "inner", client)
    old = getattr(inner, "timeout", None)
    try:
        if old is not None:
            inner.timeout = 120.0
        t0 = time.perf_counter()
        inner.chat([{"role": "user", "content": "Reply with {}"}], {"type": "object"})
        dt = time.perf_counter() - t0
        log(f"[llm] voice model warm ({dt:.1f} s)")
        return dt
    except Exception as e:                                     # noqa: BLE001
        log(f"[llm] warm-up failed: {type(e).__name__}: {e} - free-form calls will answer 'unable' until it is reachable")
        return None
    finally:
        if old is not None:
            inner.timeout = old


def make_llm(cfg: dict, role: str = "generate", model: str | None = None, host: str | None = None) -> LLM:
    """role = 'voice' -> DeadlineLLM around the fast model; 'generate' -> long-timeout client for mission building."""
    lc = llm_config(cfg)
    if role == "voice":
        t = float(lc["voice_timeout"])
        return DeadlineLLM(_client(lc, model or lc["voice_model"], host or lc["host"], t), t)
    return _client(lc, model or lc["generate_model"], host or lc["host"], float(lc["generate_timeout"]))


def make_fallback_llm(cfg: dict) -> LLM | None:
    """Optional small model on the sim PC's own Ollama, tried only when the Studio misses its deadline."""
    lc = llm_config(cfg)
    if not lc.get("fallback_model"):
        return None
    t = float(lc["fallback_timeout"])
    return DeadlineLLM(OllamaClient(lc["fallback_model"], lc["fallback_host"], timeout=t), t)
