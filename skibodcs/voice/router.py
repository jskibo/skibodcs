"""Transcript -> actions. Fast regex path for crisp brevity (no LLM, instant),
LLM path for everything natural. Code, not the LLM, produces all numbers."""
from __future__ import annotations
import json
import re
import time
from dataclasses import dataclass, field

from .. import controls as ctl
from ..llm import LLM
from . import brevity as bv
from . import comms
from . import jtac as jt
from .cockpit import AirframeTable
from .intents import COMMS_INTENTS, SEQUENCE_INTENTS, WINGMAN_INTENTS, Command, Parsed, intent_schema
from .state import World

# Crisp brevity -> intent with NO LLM (instant, works with the Studio down). Each pattern matches the WHOLE call after
# an optional addressee prefix ("Magic, Viper 1-1, ..." / "two, ..." / "Viper flight, ..."), see Router._fast.
_F = lambda rx, domain, intent: (re.compile(rf"^(?:{rx})$"), (domain, intent))
FAST = [
    # AWACS
    _F(r"(?:request |say )?bog(?:ey|ie|y) dope", "comms", "bogey_dope"),
    _F(r"spiked?(?: [\w ]+)?", "comms", "bogey_dope"),                  # RWR spike: AWACS calls the nearest threat
    _F(r"check (?:your |my )?six", "comms", "bogey_dope"),
    _F(r"(?:request |say )?picture", "comms", "picture"),
    _F(r"radio check", "comms", "radio_check"),
    _F(r"declare(?: [\w ]+)?", "comms", "declare"),
    _F(r"(?:i am |im )?winchester", "comms", "winchester"),
    _F(r"(?:i am |im )?bingo(?: fuel)?", "comms", "bingo"),
    # ATC
    _F(r"request taxi", "comms", "atc_taxi"),
    _F(r"(?:request (?:takeoff|departure)|ready for (?:takeoff|departure))", "comms", "atc_takeoff"),
    _F(r"(?:inbound(?: for landing)?|request landing)", "comms", "atc_inbound"),
    # JTAC
    _F(r"(?:checking in|on station)", "comms", "jtac_checkin"),
    _F(r"(?:ready to copy|ready for tasking|(?:send|request)(?: the)? (?:nine|9) line)", "comms", "jtac_nine_line"),
    _F(r"(?:ready for readback|ready to read ?back|reading back)", "comms", "jtac_readback"),
    _F(r"(?:request |say )?bda", "comms", "jtac_bda"),
    # wingman / flight
    _F(r"weapons free", "wingman", "weapons_free"),
    _F(r"(?:weapons hold|hold fire)", "wingman", "weapons_hold"),
    _F(r"cleared hot", "wingman", "cleared_hot"),
    _F(r"engage (?:nearest|closest)(?: \w+)?", "wingman", "engage_nearest"),
    _F(r"engage (?:bandits?|air(?: targets)?)", "wingman", "engage_bandits"),
    _F(r"engage ground(?: targets)?", "wingman", "engage_ground"),
    _F(r"(?:sead|engage (?:sams?|air defenses?|radars?)|suppress (?:sams?|air defenses?))", "wingman", "engage_sead"),
    _F(r"(?:engage(?: my)?(?: target| lock)?|attack my target|shoot my lock)", "wingman", "engage_my_target"),
    _F(r"break left", "wingman", "break_left"),
    _F(r"break right", "wingman", "break_right"),
    _F(r"(?:cover me|support me|(?:i am |im |engaged )?defensive|(?:i am |im )?defending(?: [\w ]+)?)", "wingman", "cover_me"),
    _F(r"(?:request )?(?:rejoin|form up|join up)", "wingman", "rejoin"),
    _F(r"(?:rtb|return to base|go home)", "wingman", "rtb"),
    _F(r"(?:say )?(?:status|fuel state)|say fuel", "wingman", "status"),
]
# Words allowed in a multi-word addressee prefix (plus the configured callsigns). A single unknown word is also accepted
# ("Overlord, picture"). Negations never take the fast path ("don't break left" must not break).
PREFIX_WORDS = {"flight", "element", "wingman", "lead", "dash", "tower", "ground", "awacs", "jtac", "this", "is",
                "one", "two", "three", "four", "1", "2", "3", "4", "11", "12", "13", "14"}
NEGATION = re.compile(r"\b(?:dont|do not|never|not|no|negative|belay|cancel|disregard|unable)\b")
WHO_WORDS = {"two": "2", "2": "2", "12": "2", "three": "3", "3": "3", "13": "3", "four": "4", "4": "4", "14": "4",
             "element": "element", "wingman": "wingman", "flight": "flight"}
CONFIRM = re.compile(r"^(?:confirm|confirmed|affirm|affirmative|yes|do it|execute)\.?$")
CANCEL = re.compile(r"^(?:cancel|negative|no|abort|disregard|belay that)\.?$")
CONFIRM_SECONDS = 10.0
# Controls where a wrong guess about the value's meaning matters. If the value is not confirmed from ED's own data,
# ask for a spoken "confirm" first instead of trusting a guess.
CONSEQUENTIAL = re.compile(r"\b(gear|hook|master arm|flaps?|canopy|fuel|engines?|throttle|brakes?|speed ?brake|"
                           r"wing sweep|apu|jfs|generator|battery|battery|ignition)\b", re.I)

PROMPT = """You convert a pilot's spoken words (already transcribed, may be messy) into commands.
Return JSON only. Several commands are allowed (max 6) for compound requests.

COMMS intents (domain "comms"):
{comms}
WINGMAN intents (domain "wingman"). who = flight (all, default) | wingman (#2) | element (#3+#4) | 2 | 3 | 4.
Use level / shape / spacing only where the intent description says so:
{wingman}
SEQUENCE intents (domain "sequence"):
{sequence}
CURATED cockpit actions (domain "cockpit"), with allowed values:
{cockpit}
CONTROLS (domain "control"): any other cockpit control. Pick the id from THIS shortlist only, then a position
from its list; for [axis] controls give amount 0-100 (percent). If none fit, use domain "none".
{controls}

Rules:
- Use domain "none" with empty fields if the pilot is NOT addressing a controller/AI or giving a cockpit order (chatting, talking to a human wingman, noise).
- Never invent actions, controls or values; use only those listed.
- addressed_to: the name the pilot called (e.g. Magic, Tower), or "".
- emergency=true only for urgent distress (fuel, engine fire, etc.).
Context: {ctx}"""


class LLMUnavailable(RuntimeError):
    """Every configured LLM failed or missed its deadline for this utterance."""


@dataclass
class Result:
    speech: list[str] = field(default_factory=list)
    cockpit: list[tuple[int, int, float]] = field(default_factory=list)
    wingman: list[dict] = field(default_factory=list)      # JSON-ready commands for the Hook
    sequence: list[str] = field(default_factory=list)      # autostart / autostop / ready_to_taxi
    checks: list[tuple[int, str]] = field(default_factory=list)   # (cockpit arg, name) to read back after sending
    abort_sequence: bool = False
    source: str = "none"                 # fast | llm | unable | none
    notes: list[str] = field(default_factory=list)


class Router:
    def __init__(self, llm: LLM | None, table: AirframeTable, world: World,
                 callsign: str = "Viper 1-1", awacs: str = "Magic", wingman: str = "Viper 1-2",
                 index: ctl.ControlIndex | None = None, clock=time.time, jtac: str = "Axeman",
                 fallback_llm: LLM | None = None):
        self.llm, self.table, self.world = llm, table, world
        self.fallback_llm = fallback_llm          # optional small local model, tried only if the main LLM fails/times out
        self._prefix_ok = PREFIX_WORDS | {w for n in (callsign, awacs, wingman, jtac) for w in self._norm(n).replace(",", " ").split()}
        self.callsign, self.awacs, self.wingman, self.jtac = callsign, awacs, wingman, jtac
        self.index, self.clock = index, clock
        self._seq = 0
        self.pending: tuple[list, str, float] | None = None
        self.pending_seq: tuple[str, float] | None = None       # a start request waiting for a spoken "confirm"
        self.started = False                                    # a start sequence was already issued in this session
        self.schema = intent_schema(table.action_names(), table.all_values())
        self._covered = {(a.device, a.command) for a in table.actions.values()}

    # -- parse
    @staticmethod
    def _norm(text: str) -> str:
        return re.sub(r"[^\w\s,.]", "", text.lower().replace("-", " ")).strip()

    def _who(self, prefix: list[str]) -> str:
        """Which ship a prefixed wingman call addresses: 'two' / 'Viper 1-2' -> 2 or wingman, 'element', 'flight'."""
        wing = self._norm(self.wingman).split()
        if prefix and prefix[-len(wing):] == wing:
            return "wingman"
        for w in reversed(prefix):
            if w in WHO_WORDS:
                return WHO_WORDS[w]
        return ""

    def _fast(self, text: str) -> Parsed | None:
        t = self._norm(text)
        if NEGATION.search(t):
            return None
        words = [w for w in re.sub(r"[,.]", " ", t).split()]
        for i in range(0, min(len(words), 6)):
            pre, body = words[:i], " ".join(words[i:])
            if i > 1 and not all(w in self._prefix_ok for w in pre):
                break
            for rx, (domain, intent) in FAST:
                if rx.match(body):
                    who = self._who(pre) if domain == "wingman" else ""
                    return Parsed(commands=[Command(domain=domain, intent=intent, who=who)])
        return None

    def _context(self) -> str:
        af = comms.nearest_airfield(self.world)
        return json.dumps({"callsign": self.callsign, "awacs": self.awacs,
                           "nearest_airfield": af.name if af else None,
                           "hostiles_known": len(self.world.hostiles())})

    def _shortlist(self, text: str) -> list[ctl.Control]:
        if not self.index:
            return []
        return [c for c in self.index.search(text, 14) if (c.device, c.commands[0]) not in self._covered][:12]

    def _llm(self, text: str) -> Parsed | None:
        if not self.llm:
            return None
        short = self._shortlist(text)
        cockpit = "\n".join(f"- {n}: {sorted(a.values)}" for n, a in sorted(self.table.actions.items()))
        lines = []
        for c in short:
            how = "[axis 0-100]" if c.kind == "axis" else f"{list(c.positions)}"
            lines.append(f"- {c.id}: {c.name} {how}")
        sys_msg = PROMPT.format(
            comms="\n".join(f"- {k}: {v}" for k, v in COMMS_INTENTS.items()),
            wingman="\n".join(f"- {k}: {v}" for k, v in WINGMAN_INTENTS.items()),
            sequence="\n".join(f"- {k}: {v}" for k, v in SEQUENCE_INTENTS.items()),
            cockpit=cockpit or "- (none)", controls="\n".join(lines) or "- (none)", ctx=self._context())
        schema = intent_schema(self.table.action_names(), self.table.all_values(),
                               [c.id for c in short], [p for c in short for p in c.positions])
        msgs = [{"role": "system", "content": sys_msg}, {"role": "user", "content": text}]
        errors = []
        for llm in (self.llm, self.fallback_llm):
            if llm is None:
                continue
            try:
                out = llm.chat(msgs, schema)
            except Exception as e:                           # noqa: BLE001 - timeout, connection refused, HTTP error...
                errors.append(f"{type(e).__name__}: {e}")
                continue
            try:
                return Parsed.model_validate_json(out)
            except Exception:                                # noqa: BLE001
                return None
        raise LLMUnavailable("; ".join(errors))

    # -- execute
    def handle(self, transcript: str) -> Result:
        r = Result()
        text = transcript.strip()
        if not text:
            return r
        now = self.clock()
        if self.pending and now > self.pending[2]:
            self.pending = None
        t = self._norm(text)
        if self.pending_seq and now > self.pending_seq[1]:
            self.pending_seq = None
        if self.pending_seq:
            intent, _ = self.pending_seq
            self.pending_seq = None
            if CONFIRM.match(t):
                r.sequence.append(intent); r.source = "fast"
                r.speech.append("Confirmed, running the start sequence again.")
                return r
            if CANCEL.match(t):
                r.source = "fast"; r.speech.append("Cancelled.")
                return r
        if self.pending:
            cmds, label, _ = self.pending
            self.pending = None
            if CONFIRM.match(t):
                r.cockpit, r.source = cmds, "fast"
                r.speech.append(f"{label}, confirmed.")
                return r
            if CANCEL.match(t):
                r.source = "fast"; r.speech.append("Cancelled.")
                return r
        if re.match(r"^(?:abort|stop|cancel)(?: the)? (?:start|autostart|sequence|startup)\.?$", t):
            r.abort_sequence, r.source = True, "fast"
            return r
        parsed = self._fast(text)
        r.source = "fast" if parsed else "llm"
        if parsed is None:
            try:
                parsed = self._llm(text)
            except LLMUnavailable as e:                      # missed the latency budget / Studio down: never hang the pilot
                r.source = "unable"
                r.speech.append(f"{bv.callsign_speech(self.wingman)}, unable, say again.")
                r.notes.append(f"LLM unavailable: {e}")
                return r
            if parsed is None:
                r.source, r.notes = "none", ["could not parse model output"]
                return r
        for c in parsed.commands:
            self._exec(c, r)
        if not (r.speech or r.cockpit or r.wingman or r.sequence) and r.source == "llm":
            r.source = "none"
        return r

    def _exec(self, c: Command, r: Result):
        w = self.world
        if c.domain == "none":
            return
        if c.domain == "comms":
            if c.intent.startswith("jtac_"):
                self._jtac(c, r)
                return
            ctrl = c.addressed_to or self.awacs
            h = {"bogey_dope": lambda: comms.bogey_dope(w, self.callsign, ctrl),
                 "picture": lambda: comms.picture(w, self.callsign, ctrl),
                 "radio_check": lambda: comms.radio_check(self.callsign, ctrl),
                 "atc_taxi": lambda: comms.atc_taxi(w, self.callsign),
                 "atc_takeoff": lambda: comms.atc_takeoff(w, self.callsign),
                 "atc_inbound": lambda: comms.atc_inbound(w, self.callsign, c.emergency),
                 "declare": lambda: comms.declare(w, self.callsign, ctrl),
                 "winchester": lambda: comms.winchester(self.callsign, ctrl),
                 "bingo": lambda: comms.bingo(w, self.callsign, ctrl)}.get(c.intent)
            if h:
                r.speech.append(h())
            else:
                r.notes.append(f"unknown comms intent '{c.intent}'")
            return
        if c.domain == "sequence":
            if c.intent in SEQUENCE_INTENTS:
                if c.intent in ("autostart", "ready_to_taxi"):
                    if self.started:                     # replaying ED's start over a running aircraft can undo it (throttle to OFF...)
                        self.pending_seq = (c.intent, self.clock() + CONFIRM_SECONDS * 3)
                        r.speech.append("The aircraft was already started this session. Running the start sequence again can shut it down. Say confirm.")
                        return
                    self.started = True
                elif c.intent == "autostop":
                    self.started = False
                r.sequence.append(c.intent)
            else:
                r.notes.append(f"unknown sequence '{c.intent}'")
            return
        if c.domain == "wingman":
            self._wingman(c, r)
            return
        if c.domain == "control":
            self._control(c, r)
            return
        if c.domain == "cockpit":
            try:
                cmds = self.table.resolve(c.action, c.value)
                a = self.table.actions[c.action]
                label = f"{c.action.replace('_', ' ')} {c.value}"
                if c.value not in a.confirmed:
                    r.notes.append(f"action '{c.action}' value '{c.value}' is UNVERIFIED (ids come from the game files; this value is not in ED's autostart data)")
                    if CONSEQUENTIAL.search(c.action.replace("_", " ")):
                        self.pending = (cmds, label, self.clock() + CONFIRM_SECONDS)
                        r.speech.append(f"Confirm {label}? That value is unverified for this aircraft. Say confirm.")
                        return
                r.cockpit += cmds
                r.speech.append(label)
                if a.arg and not a.momentary:
                    r.checks.append((a.arg, c.action.replace("_", " ")))
            except KeyError as e:
                r.notes.append(str(e).strip("'\""))

    def _jtac(self, c: Command, r: Result):
        w, name = self.world, (c.addressed_to or self.jtac)
        if c.intent == "jtac_checkin":
            r.speech.append(jt.checkin(w, self.callsign, name))
        elif c.intent == "jtac_nine_line":
            nl = jt.nine_line(w)
            if nl is None:
                r.speech.append(f"{bv.callsign_speech(self.callsign)}, {name}, no hostile ground contacts known, standing by.")
                return
            w.jtac_target, w.jtac_primary = nl["target_ids"], nl["primary_id"]
            r.speech.append(jt.speech_nine_line(w, self.callsign, name, nl))
            r.notes.append("9-line: " + "; ".join(f"{n} {v}" for n, (_, v) in nl["lines"].items()))
        elif c.intent == "jtac_readback":
            r.speech.append(jt.readback(self.callsign, name, bool(w.jtac_target)))
        elif c.intent == "jtac_bda":
            r.speech.append(jt.bda(w, self.callsign, name, w.jtac_target))
        else:
            r.notes.append(f"unknown JTAC intent '{c.intent}'")

    def _control(self, c: Command, r: Result):
        k = self.index.by_id.get(c.control) if self.index else None
        if k is None:
            r.notes.append(f"unknown control '{c.control}'")
            return
        try:
            cmds = ctl.resolve(k, c.position, c.amount)
        except KeyError as e:
            msg = str(e).strip("'\"")
            r.notes.append(msg)
            if "how much" in msg:
                r.speech.append(f"{k.name}, say how much.")
            return
        label = f"{k.name} {int(round(c.amount))} percent" if k.kind == "axis" else f"{k.name} {c.position}"
        unconfirmed = k.kind != "axis" and c.position not in k.confirmed and c.position not in k.inferred
        if k.danger or (unconfirmed and CONSEQUENTIAL.search(k.name)):
            self.pending = (cmds, label, self.clock() + CONFIRM_SECONDS)
            r.speech.append(f"Confirm {label}?" + (" That value is unverified for this aircraft." if not k.danger else "") + " Say confirm.")
            return
        r.cockpit += cmds
        r.speech.append(label)
        if not k.momentary and k.kind != "button":
            r.checks.append((k.arg, k.name))
        if c.position not in k.confirmed and c.position not in k.inferred and k.kind != "axis":
            r.notes.append(f"control '{k.id}' position '{c.position}' is UNVERIFIED")

    def _wingman(self, c: Command, r: Result):
        if c.intent not in WINGMAN_INTENTS:
            r.notes.append(f"unknown wingman intent '{c.intent}'")
            return
        params: dict = {}
        if c.who and c.who != "flight":
            params["who"] = c.who
        if c.intent == "engage_my_target":
            if not self.world.own.lock_id:
                r.speech.append(f"{bv.callsign_speech(self.callsign)}, unable, no target locked.")
                return
            params["target_id"] = self.world.own.lock_id
        if c.intent == "cleared_hot":                                # lock wins, then the JTAC's target, else nearest ahead (sim side)
            tid = self.world.own.lock_id or self.world.jtac_primary
            if tid:
                params["target_id"] = tid
        if c.intent in ("roe", "radar", "ecm", "reaction"):
            if not c.level:
                r.notes.append(f"{c.intent} needs a level"); return
            params["level"] = c.level
        if c.intent == "formation":
            params["shape"] = c.shape or c.mode or "spread"
            params["spacing"] = c.spacing or "open"
        self._seq += 1
        r.wingman.append({"id": f"w{self._seq}", "type": "wingman", "intent": c.intent, "params": params})
