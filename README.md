# skibodcs v1.0

Three tracks in one codebase: mission generator, natural-language voice (comms, cockpit, wingman),
and a DCS bridge. Anything marked UNVERIFIED could not be run against a live DCS/Ollama/Whisper/
Piper in the build sandbox. Python is tested with fakes; the Lua is tested under LuaJIT (Lua 5.1
semantics, like DCS) against mocked DCS APIs (tests/lua).

## Setup (sim PC, Windows)
    cd $HOME\skibodcs                                  (PowerShell 5 has no `&&`: one command per line)
    py -m venv .venv
    Set-ExecutionPolicy -Scope CurrentUser RemoteSigned   (once, so the venv can activate)
    .venv\Scripts\Activate.ps1
    pip install pydcs pyproj "pydantic>=2" pillow pytest
    pip install -e ".[voice]"
    pytest                         (Lua tests are skipped unless LUAJIT=path\to\luajit.exe is set)
    skibodcs install               (add --dcs-dir "C:\Users\you\Saved Games\DCS.openbeta" if both exist)
`install` copies the Hook, mission module and Export module into Saved Games\DCS\Scripts and adds
ONE managed block at the TOP of your existing Export.lua (a broken line later in the file, e.g. another tool pointing at a missing script, would otherwise stop DCS before reaching ours) (original backed up once; `skibodcs uninstall`
removes everything cleanly).

## Four places code runs (corrected in v0.9.1 after the first real log)
`net.dostring_in('mission', ...)` does NOT reach the scripting sandbox: that state is a control layer without `world`, `coalition`
or `AI` (real log: "attempt to index global 'world' (a nil value)"). The Hook now injects skibodcs_mission.lua with `a_do_script()`
and the two sides exchange text through mission USER FLAGS (read back by whichever of six routes works on your build: the Hook probes them and logs the winner; on the author's install that is `server/trigger.misc.getUserFlag`). `a_do_script` is ASYNCHRONOUS (the code runs on the next sim frame), so injection is a state machine: send once, look for the answer on later frames, re-send after 5 s; commands wait up to 8 s for the module and 3 s for their answer (4 characters per flag, `skibo_res_*` for command answers,
`skibo_ev_*` for events, `skibo_ready` = module loaded), because a_do_script's return value is broken on some DCS builds.
Commands wait up to 3 real seconds for their answer and say so when none arrives (a PAUSED mission does not run scripts:
unpause first). Newer DCS builds can require `net.allow_dostring_in` in autoexec.cfg for hooks; dostring_in already ran on
your install, so it is allowed there.

## Three Lua states, one bridge (this is why there are three files)
| file | runs in | job |
|---|---|---|
| skibodcs_export.lua | Export (cockpit) | telemetry, locked target, cockpit clicks (UDP 14501 / TCP 14500) |
| Hooks/skibodcs_hook.lua | Hook (GUI) | sockets + files; reaches the mission via net.dostring_in (TCP 14510 / UDP 14511) |
| skibodcs_mission.lua | Mission scripting sandbox (via a_do_script) | wingman tasking, event buffer; no sockets/io (sanitized) |
The PC app is the bridge: it takes your locked target id from Export and puts it in the wingman
command it sends to the Hook.

## Use
    skibodcs generate "SEAD on an SA-6 near Kutaisi" --host http://MAC:11434 --deploy
    skibodcs deploy out\m1.miz --kneeboard F-16C_50=route.png      (kneeboards are now generated: see v0.9)
    copy skibodcs.example.toml skibodcs.toml ; skibodcs-voice --text      # type instead of speak
Wingman examples: "weapons free", "attack my target", "go wedge", "how's your fuel".

## Honest status of wingman intents
(Historical note, v0.1-v0.4. Everything below is implemented as of v0.9 - see the v0.9 section; unknown intents still
answer "not implemented", never a fake "roger".)

## Cockpit tables: generated from your own DCS files (new in v0.4)
    skibodcs find --devices D --commands C --clickable K "master arm"      # look up any control
    skibodcs extract --devices D --commands C --clickable K --aircraft F-16C_50 --out airframes\f-16c.toml
where D/C/K are the module's devices.lua, command_defs.lua, clickabledata.lua (see
Mods\aircraft\<module>\Cockpit\Scripts on your install). The extractor runs ED's own definition files
under stubs, so device ids, command ids (3000+position) and cockpit arg numbers are READ, not guessed.
Needs LuaJIT/Lua 5.1 on PATH (or LUAJIT=path) or `pip install lupa`. Add controls by extending WISHLIST in
skibodcs\extract.py. After a DCS update: re-run, `git diff airframes/` shows exactly which ids moved.
Do not commit ED's .lua files; commit only the generated TOMLs. Shipped: airframes\f-16c.toml, fa-18c.toml
(gear, hook, master arm, plus F-16 ICP COM1/COM2 and Hornet master-mode buttons).
VALUES (corrected in v0.6): hint order carries NO reliable polarity, and v0.4/v0.5 shipped gear/hook tables with
up and down INVERTED (F-16C and Hornet: gear DN = 0.0, UP = 1.0). Values are now pinned to ED's own autostart data
(`Macro_sequencies.lua`, via `--macros`): positions the game itself uses are `confirmed`; 2/3-position partners are
`inferred` only when exactly one ordering fits; everything else stays PROVISIONAL and triggers an UNVERIFIED note.
Each action carries its cockpit `arg` number so the read-back step can confirm the result.

## Every control by voice, wingman/element orders, autostart (new in v0.5)
**All controls.** `skibodcs controls --devices D --commands C --clickable K --aircraft F-16C_50 --out airframes\\f-16c.controls.json`
exports every clickable (F-16C: 268, F/A-18C: 258; ~90% usable: buttons, 2/3-position switches, multi-position knobs, axes).
Set `controls_file` in skibodcs.toml. Per utterance the app shortlists ~12 candidate controls (search over names,
abbreviations like LG/UFC/VOL, synonyms) and gives only those to the LLM, which must choose from that list
(schema-constrained). The curated TOML (gear, hook, master arm...) wins over generated duplicates.
Axes take a percentage ("UHF volume to 60"). About 10% of controls are composite (landing gear handle, emergency brake,
external power...) and are not voice-enabled yet; the curated TOML covers the important ones.
**Safety.** Eject/jettison/fire-extinguisher/canopy-jettison/harness etc. are flagged `danger`: the app says
"Confirm ...?" and runs it only if you say "confirm" within 10 s ("negative"/anything else cancels).
**Truthful feedback.** After a click the app reads the cockpit argument back (Export `R,<arg>`) and says
"<switch> unchanged" if nothing moved, instead of assuming success.
**Wingman / element (F-menu equivalents).** `who` = flight (default) | wingman (#2) | element (#3+#4) | 2 | 3 | 4.
Implemented through the mission Controller API: weapons free/hold + ROE (free/hold/return_fire/open_fire), radar
(off/attack_only/search/continuous), ECM (off/lock/detected/always), reaction (none/passive/evade/escape),
formation (line_abreast, trail, wedge, echelon_right/left, finger_four, spread, vic x close/open/group),
engage my target / nearest / bandits / ground / SEAD, cover me (Escort), rejoin (Follow), status.
Option ids and formation numbers follow MOOSE's source; task names/params follow pydcs. RTB / cleared hot / break left-right
arrived in v0.9. DCS exposes NO API to press its native F-menu
items, so these are behavioural equivalents, not the literal menu entries; compare them in the sim.
**Autostart / "cold and dark to ready to taxi".** Engine in place (`skibodcs/sequence.py`, voice intents autostart /
autostop / ready_to_taxi, "abort the start"). The sequences themselves are DATA in sequences\<aircraft>.json and are
meant to be generated from ED's own `Macro_sequencies.lua` (the game's autostart: device, command, value, delay).
That file has not been parsed yet (not supplied), so nothing ships in sequences\ and the app says "no sequence available".

## v0.6: AH-64D, ED's own autostart, value pinning
Modules shipped: F-16C (288 controls), F/A-18C (274), AH-64D (478: PLT 220 / CPG 258; `crew = "PLT"` or `"CPG"`),
F-14B (469: PLT 137 / RIO 29 / shared 303; `crew = "PLT"` or `"RIO"`; files live in Mods\\aircraft\\F14, no hyphen).
**F-14 caveats.** Heatblur defines its own helpers (the extractor wraps them) and hides cockpit argument numbers in
`draw_args.lua` (supplied in v0.8: read-back now works for 461 of 469 F-14 controls; pass `--draw-args` when regenerating). There is no ED-style autostart macro
file, so NO value is confirmed: gear/hook/parking-brake values in airframes\\f-14b.toml are guesses and the app asks you to
say "confirm" before acting on any unconfirmed value of a consequential control (gear, hook, flaps, master arm, fuel, engines,
brakes, canopy...). The F-14's command file declares Engine_Start = 311 / Engine_Stop = 312 (the standard autostart/autostop
input commands); sequences\\f-14b.json triggers those through Export's LoSetCommand instead of replaying clicks. UNVERIFIED:
that LoSetCommand honours them for this module, and what state the F-14 ends in ("ready to taxi" is not guaranteed).
    skibodcs sequences --devices D --commands C --macros M --aircraft F-16C_50 --out sequences\\f-16c.json
    skibodcs controls  --devices D --commands C --clickable K --macros M --aircraft F-16C_50 --out airframes\\f-16c.controls.json
    skibodcs extract   --devices D --commands C --clickable K --macros M --aircraft F-16C_50 --out airframes\\f-16c.toml
**Autostart / "cold and dark to ready to taxi"** = replay of ED's own timeline (device, command, value, delay) through the
same Export link as every other click. Say "autostart" or "cold and dark to ready to taxi" (same sequence: ED's autostart
ends ready to taxi), "autostop", "abort the start". Spoken: section headings, prompts, completion. Where ED asks the PILOT
to move a physical lever (throttle / power levers) it is spoken as a prompt; the sim cannot move your HOTAS.
Not replayed: ED's internal verification checks (engine RPM, INS ready...) - the timeline just continues.
Untested against a live sim: that replaying these through performClickableAction behaves like ED's internal runner.

## v0.8: A-10C and A-10C II
Files: airframes\\a-10c.* / a-10c-ii.* and sequences\\a-10c.json / a-10c-ii.json (unit types `A-10C` and `A-10C_2`; ED's two
cockpits are ~99% identical, the II adds ARC-210 radio items). 470 / 473 controls, every one with a cockpit arg number (read-back).
Autostart / autostop come from ED's own Macro_sequencies.lua (146 / 46 steps, ~6.6 min at 1x, no pilot prompts).
Pinned to ED's data: APU, battery, AC generators, APU generator, oxygen supply. NOT pinned (provisional, the app asks you to say
"confirm"): the landing gear lever (down = 1.0 / up = 0.0 is a guess; ED's autostart never touches it) and AHCP master arm.
Engine start buttons are momentary. Extractor changes that came with it: (1) the cockpit arg number is now read from the element a
module-defined helper actually returns (before, A-10 args all came out 0); (2) wishlist command names may be `DEVICE:command`,
because the A-10 reuses `device_commands.Button_N` on every device; (3) `--draw-args` for the F-14. Three controls each in the
F-16C and F/A-18C files gained their real arg numbers from (1); nothing else in those files changed.

## v0.9: F-4E, wingman RTB/cleared hot/break, JTAC, kneeboards, campaign, auto-launch, speech server
**F-4E** (Heatblur; files `airframes\\f-4e.*`, `sequences\\f-4e.json`, unit type `F-4E-45MC` - check it matches the type shown in
your mission). 486 controls: PLT 265 / WSO 210 / shared 11 (`crew = "PLT"` or `"WSO"`), 484 with cockpit arg numbers (from
draw_args.lua). No Macro_sequencies was supplied, so NO value is confirmed (gear/hook/master arm/engine masters are guesses; the
app asks for a spoken "confirm"). Autostart/autostop press the module's own AUTO_START device (88: cmd 3001 / 3002) - UNVERIFIED
that performClickableAction on a non-clickable device works; fallback is the Controls-screen binding. The extractor now also
copes with `pilot_only` / `wso_only` coming from a support file that is not supplied, and with post-processing loops in the
cockpit file. The F4U-1D files that came along were ignored.
**Wingman:** `rtb` (route to the nearest friendly AIRDROME, landing waypoint), `break_left` / `break_right` (90 degree turn point
10 nm out, relative to each wingman's heading; say "rejoin" afterwards), `cleared_hot` (AttackUnit on: your cockpit lock, else the
JTAC's primary target, else the nearest hostile ground unit within 25 nm / +-60 degrees ahead). Tested against the mocked API only.
**JTAC** (voice/jtac.py, deterministic): "Axeman, check in", "ready for the nine line", "readback", "BDA". Target = nearest hostile
ground contact to you (group = contacts within 1 nm). The IP is synthetic (10 nm from the target on a clean radial back toward you),
so lines 2-3 always match the geometry. Line 6 is lat/long (the sim's own format), line 7 laser code 1688. UNVERIFIED: Export
reporting ground objects with is_air = false and MSL altitude.
**Kneeboards** (`skibodcs kneeboard spec.json --out DIR [--deploy]`): nine 768x1024 PNG pages per aircraft - mission+comms, flight
roster + voice hints, loadout (the generator's default store per station; empty pylons are stated plainly), route, briefing, threats,
threat table (range, ceiling, guidance, tip per SAM type present), north-up map, data card (steerpoints in lat/long and radio
presets: the printed equivalent of a DTC load; real DTC files are module-specific and are NOT generated). Needs pyproj for lat/long.
**Campaign** (`skibodcs campaign new|next|ingest|status --name N --db campaign.db`): SQLite state (red sites alive/destroyed, airframe
pool, sortie number, date). `next` plans a sortie (built-in generator, or `--llm` with your Ollama model), compiles the .miz,
renders kneeboards and deploys everything. `ingest` reads the Hook's events.jsonl from where this sortie started: a site counts as
destroyed when ALL its units died; an objective needs its target destroyed (destroy) or you landing (survive); lost airframes shrink the
pool (one replacement per sortie); the next sortie never contains destroyed sites; red rebuilds a site when fewer than 3 remain; all
sites destroyed = victory. Example: `skibodcs campaign new --name Iron --home Batumi --aircraft F-16C_50` then `campaign next`, fly,
`campaign ingest`, `campaign next`. Known gap: unit-level player loss cannot be told from wingmen (events carry no player flag).
**Auto-launch:** `skibodcs launch FILE.miz` or `campaign next --launch` asks the Hook to call net.load_mission. Limits: the Hook only
listens while a mission is running (it binds in onSimulationStart), so the FIRST mission of a session is still picked by hand;
UNVERIFIED that net.load_mission starts a mission from the single-player GUI (documented for servers). Files outside
Saved Games\\DCS\\Missions are refused.
**Speech on another machine (optional, not recommended in combat):** `python -m skibodcs.voice.server --tts-model PATH.onnx` there
(default port 8766; 8765 is the mission-builder UI); on the PC set `[stt] server` / `[tts] server` to `http://HOST:8766`.
LAN only, no authentication.

## Studio-hybrid voice (v1.2)
Built so no threat call waits on the network or a big model:
* **Crisp calls never touch an LLM.** Regex fast path (`voice/router.py` FAST): bogey dope, picture, spiked, check six, declare,
  winchester, bingo, radio check, request taxi/takeoff, inbound, JTAC checking in / ready to copy / readback / BDA, weapons free/hold,
  cleared hot, engage (my target / nearest / bandits / ground / SEAD), break left/right, defending / cover me, rejoin, RTB, status.
  Optional addressee prefix ("Magic, Viper 1-1, ...", "Two, ...", "Viper 1-2, ..." sets who). Calls containing a negation
  ("don't break left") always go to the LLM.
* **STT on this PC's GPU**: faster-whisper cuda/float16, automatic CPU int8 fallback (at load or on a CUDA/cuDNN error).
* **TTS stays local Piper.**
* **Free-form only -> the Studio's fast model** (`[llm] voice_model`, default alias `agent-fast`) with a hard wall-clock deadline
  (`voice_timeout`, 2.5 s). On a miss: optional `fallback_model` on the PC's own Ollama, else the wingman says "unable, say again".
  Mission generation uses `generate_model` with a long timeout. `api = "ollama"` (native, schema in `format`) or `"openai"`
  (any /v1/chat/completions, e.g. the Studio proxy on :8787; response_format json_schema, auto-fallback to prompt + parse).
  The voice app warms the voice model in the background at start.
* `skibodcs generate` / `campaign next --llm` read `[llm]` from `--config skibodcs.toml` (`--model` / `--host` override); with no
  toml they use the Studio defaults, never localhost.
* **Measure on the sim PC:** `python tools/latency_bench.py --config skibodcs.toml --tts-model C:/piper/en_US-lessac-medium.onnx
  --stt-wav ptt.wav --raw` prints transcript -> first-audio times for the fast path and the LLM path (and STT, and the bare model
  latency with `--raw`).

## v1.0: the mission builder as a web page
`skibodcs ui` opens http://localhost:8765 in your browser: no commands, no JSON. Tabs:
* **Quick mission** - five cards: aircraft and flight, mission (task, where, how far), enemy (air defence type and count, ground
  forces, fighters, skill), conditions (date, time of day, clouds, wind, visibility), support (AWACS, tanker, JTAC). Every field
  can stay on Random; `Roll again` re-rolls with a new seed. `Build preview` shows the briefing, route, enemy, objectives, your loadout and all
  nine kneeboard pages (click to enlarge). NOTHING is installed until you press `Install into DCS`; `Start it in DCS now` then asks the Hook to load it.
* **Campaign** - create a campaign, steer the next sortie (task, time, clouds, or "let the AI plan it" with a plain-words request), install it,
  fly, then press `I flew it: score it` to record kills and losses.
* **Describe it (AI)** - type the mission in plain words; your Ollama model designs it, the app validates and builds it, same preview.
The two coloured dots show whether DCS's cockpit link and mission link are up. `--lan` makes the page reachable from other machines on your
network (no password: trusted LAN only). The DCS folder used is `dcs_dir` in skibodcs.toml, else the Saved Games folder whose dcs.log is newest.
Fixed along the way: pydcs consumes parking slots on the terrain object, so a long-running process ran out of spots at Batumi after a few
missions ("No free parking slot"); every mission now gets a fresh terrain. A failed campaign insert (duplicate name) no longer locks the database.

## Friendly support packages (v1.1)
Scenarios can carry AI flights that fly with you (`support_flights`: role `cover` or `sead`, aircraft, count, launch delay). The builder's
**Your package** card sets them: Fighter cover (none / automatic / 2x or 4x F-15C, 2x F-16C, F/A-18C, F-14B) and SEAD package (none / automatic /
2x or 4x F-16C, 2x F/A-18C). Automatic = SEAD and DEAD get fighters; Strike gets fighters AND SEAD (SEAD only when the target area has SAMs);
CAS and CAP get nothing unless you choose. `DEAD` is a new task: same aircraft task as SEAD, but EVERY air-defence site is an objective.
Campaign sorties get the same automatic packages (pass `packages: none` to decline). Cover patrols the target area (CAP task); the SEAD flight
takes off warm and flies your route with a SEAD task and lands at the start base. AI flights are delayed by how long you need to start, taxi and
take off (cold 12 min, warm 6, runway 1; cover leaves 6 min before you would be airborne, SEAD 3), so they arrive ahead of you.
UNVERIFIED in the sim: that the AI cover/SEAD behave as intended (SEAD only engages emitters it detects; loadouts come from DCS's own default payloads).

## Safety rule (v0.7)
Unconfirmed value + consequential control => the app says "Confirm <thing>? That value is unverified for this aircraft" and acts
only on a spoken "confirm" within 10 s. Confirmed values (from ED's autostart data) run immediately.

## UNVERIFIED (verify in this order)
1. Hook loads: DCS log should show "skibodcs: hook registered" then "mission module loaded".
   If LuaSocket is missing the log says so and the Hook idles.
2. getPlayerName() identifies you in single player; wingmen = other units in your group.
3. Export locked-target field (LoGetLockedTargetInformation()[1].ID) and whether that id equals
   Object:getID() in the mission state (otherwise engage_my_target says "target not found").
4. Pushing tasks/options onto AI wingmen inside a player's group behaves as expected.
5. net.dostring_in return order: code tolerates either (result, ok) or (ok, result).
6. Action VALUE polarity in airframes\*.toml (ids are real; test each action once in the sim, then set verified = true). The lupa fallback in extract.py never ran (LuaJIT path is tested).
7. Ollama accepting the generated schemas; Whisper/Piper/PTT never ran.
8. Auto-launch: net.load_mission from the Hook (see v0.9). The mission always lands in Missions\skibodcs\ so picking it by hand works.
9. v0.9 items: wingman rtb / break / cleared_hot behaviour; JTAC contact fields; F-4E gear/hook/master-arm values and the
   AUTO_START device; campaign ingest (event group/unit names match the scenario's group ids); kneeboard readability in the cockpit.
Mission events are appended to Saved Games\DCS\skibodcs\events.jsonl for the campaign step.
