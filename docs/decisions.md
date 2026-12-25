# Design decision log

Dated notes on the non-obvious choices: what was decided, and why.

## Model and dependencies

- **Model: `qwen2.5:3b-instruct`, not the 7B.** The 7B pull measured about
  1.1 MB/s on this machine, with one attempt failing outright on a DNS
  error partway through. The 3B is the same family and fits the build
  budget. The controller is model-agnostic, so swapping back is a config
  change.
- **Dashboard dependencies split out.** `streamlit`, `pandas`, `plotly` and
  their heavy transitive wheels live in `requirements-dashboard.txt`.
  `matplotlib` stayed in the main requirements: the validation plots need
  it independently of the dashboard.
- **Single-completion latency, toy prompt: 8.69s.** Measured by
  `scripts/smoke_ollama.py`, cold cache, CPU inference. See below for the
  real-prompt figure, which is 2-3x this.

## EnergyPlus API

- **`requestVariable` must be called before the run starts.** The header
  says "prior to executing each simulation", and calling it from
  `callback_begin_new_environment` is too late: that fires after input
  processing, and API-only variables such as `Schedule Value` come back
  with invalid (-1) handles. Call it straight after
  `state_manager.new_state()`. Hard-failing on invalid handles caught this
  immediately instead of silently reading garbage.
- **`get_meter_value` returns the interval value, not a lifetime total.**
  The installed 26.1.0 docstring says it "currently returns the
  instantaneous value of a meter, not the cumulative value". Confirmed
  empirically: summing interval values across the week reproduces the CLI
  run's `Electricity:HVAC [J](RunPeriod)` total exactly. So `simulation.py`
  accumulates its own running total rather than differencing, and the J to
  kWh conversion happens in exactly one place.

## Building model

`5ZoneAirCooled.idf` worked cleanly, so the fallback to
`RefBldgSmallOfficeNew2004_Chicago.idf` was never needed. VAV, electric
chiller with gas boiler, an `Electricity:HVAC` meter, and all five zones on
shared named setpoint schedules. Full rationale in `models/README.md`.

Read-path validation: a one-week run (1/14-1/20, Chicago, 672 zone
timesteps, no warmup or sizing rows leaked, no callback exceptions). Total
HVAC electricity through the API wrapper was 63.60961907606415 kWh against
63.6096 kWh from a plain CLI run's `eplusmtr.csv`, matching to six decimal
places. The setpoint schedules were edited later, so that exact figure is
no longer reproducible from the committed IDF; it validated the read path,
which didn't change afterwards.

## Actuation

- **Actuators confirmed from the `.edd` listing.** Added
  `Output:EnergyManagementSystem,Verbose,Verbose,Verbose;`, reran the CLI
  pass, and grepped for `HTG-SETP-SCH` and `CLG-SETP-SCH`, both
  `Schedule:Compact` / `Schedule Value`. Excerpt in
  `docs/discovered_names.md`.
- **Wiring check with an absurd setpoint.** A one-day run forcing 15 C
  cooling, guardrails deliberately bypassed, dropped all five zones to
  16.3-18.0 C, well below the normal 21-24 C occupied band. That confirms
  the handles drive the schedule the thermostat actually reads and not a
  similarly named decoy.

## Baseline vs rule-based: three wrong answers before a real one

This took most of the controller work, and each step is a real gotcha for
this model family.

1. **Stock schedules as baseline: 0.21% saved.** The stock
   `Htg-SetP-Sch` and `Clg-SetP-Sch` already encoded setback (16.7/29.4
   unoccupied against 22.2/23.9 occupied), so the rule-based controller's
   own setback added almost nothing. Flattened the baseline schedule to a
   constant 21.0/24.0 C.
2. **Flat baseline, still 0.1-0.3% across both a January and a July
   window.** Telemetry showed the actuator stepping correctly, so this
   wasn't a wiring bug. The real cause: `FanAvailSched`,
   `CoolingCoilAvailSched` and `ReheatCoilAvailSched` already gate the
   equipment itself to weekdays 6:00-20:00 for most of the year. The system
   already implements a crude occupancy control of its own, so with the
   equipment off when unoccupied there is little left for a setpoint-only
   controller to save.

   Widening those availability schedules to 24/7 confirmed the diagnosis:
   total electricity roughly doubled from constant fan draw while the
   savings percentage barely moved, because fan power is close to
   setpoint-insensitive at this system's minimum-flow floor. That
   experiment was reverted, since running the AHU 24/7 regardless of
   thermal need isn't a realistic baseline; it just adds a large constant
   load that muddies the comparison.
3. **Following the energy: `Electricity:HVAC` excludes the boiler.** The
   boiler is on `Heating:NaturalGas`. In a Chicago January, heating
   dominates and setback's savings land almost entirely on gas. Broadened
   the telemetry schema and `metrics.total_hvac_kwh` to sum electricity and
   gas, which is standard site-energy practice. Gas turned out to be about
   90% of total HVAC energy for this building in January, which is what
   you'd expect from a gas-boiler VAV reheat system in a cold climate.
4. **Then it overshot: 65%.** Against a zero-setback baseline, which is a
   strawman rather than a defensible one. Replaced it with a modest fixed
   setback (21.0/24.0 C occupied 6:00-20:00 weekdays, 18.0/27.0 C
   otherwise, a plausible programmable thermostat), and brought the
   rule-based unoccupied setpoints in from 15/30 C to 18.3/28.0 C so the
   comparison lands somewhere believable.

**Final numbers** (`runs/phase2_validation/summary.json`, 1/14-1/20): 8.00%
of total HVAC energy saved, 56.5 kWh of 706.0 kWh; 7.2% carbon avoided;
97.7% occupied-hours comfort compliance against the baseline's 100%.

Both controllers use the same occupied setpoints and the same static
occupied window for the baseline schedule, so the savings come from two
genuine effects: a slightly deeper unoccupied setback, and reacting to the
real per-timestep occupancy signal (`OCCUPY-1`, ramping 8:00-19:00) instead
of a static 6:00-20:00 window. The second is the more interesting one,
because it means correctly setting back during the 6-8am and 7-8pm margins
where the fixed schedule assumes an occupied building that is still empty.
It survives even at a modest setback depth.

## Guardrails

Order of application matters: bounds, then step limit, then deadband, then
the occupied floor last, because the occupied floor has to win regardless
of anything else. Every branch in `tests/test_guardrails.py` has a case
where it fires and one where it doesn't.

`decisions.jsonl` holds one object per decision point, not per timestep:
timestamp, controller, occupied flag, requested action (`null` for no
change), guardrail notes, and what was actually applied.

## The agent loop

- **Structured output, not native tool calls, for production.** The agent
  runner is a real MCP client: it spawns `abms.mcp_server` over stdio,
  calls the read tools itself at each decision point, packs the state into
  one prompt, and submits the resulting JSON through `set_zone_setpoints`.
  The MCP layer is in the loop end to end.
- **Reasoning threaded through the existing handshake.**
  `set_zone_setpoints` gained an optional `reasoning` field, the handshake
  carries it across, `MCPBridgeController` surfaces it, and
  `SimulationRunner._log_decision` reads it into `decisions.jsonl`. Four
  small edits rather than a parallel logging path.
- **Fallbacks reuse the handshake machinery.** On malformed JSON after a
  repair retry, or an unreachable Ollama, the runner computes the same
  rule-based decision the sim thread would have used on timeout and submits
  it immediately with a `[fallback: ...]` reasoning string, instead of
  waiting out the full 60s timeout on every affected decision. The
  handshake's timeout stays as the backstop for the runner itself dying.
  Across the 328-decision demo run this path never fired, but it was
  exercised deliberately in a smoke test first.
- **A real bug found by the first live-Ollama run.** `ollama-py` 0.6.2 only
  rewraps `httpx.ConnectError` into the builtin `ConnectionError` it
  documents; read and pool timeouts leak out as raw `httpx.ReadTimeout`.
  One slow completion under CPU contention crashed the whole process.
  Fixed by also catching `httpx.TransportError` in `_complete` and raising
  the same `OllamaUnavailableError`: a slow Ollama should degrade like a
  refused one, not kill the run. Also raised `request_timeout_s` from 30s
  to 45s once real prompts were measured.
- **Real-prompt latency: 17-26s per completion**, against the toy prompt's
  8.69s. Well inside the 60s handshake timeout, but it's why the timeout
  needed raising and why the two-week demo took about 2h20m rather than the
  half hour estimated from the toy figure. Two one-week periods is still
  the right demo scope; an annual run at this latency would take days, not
  a night.
- **Prompt design** (`prompts/controller_system.md`): priority-ordered goals
  with comfort as a constraint above energy above carbon, the guardrail
  bounds spelled out so the model can reason about what will be clamped,
  four worked reasoning examples, and an explicit statement that "no
  change" is a valid and often correct answer. The early worry was that the
  model would fidget every cycle to look busy. It doesn't.

## Demo run results

`runs/demo_final/`, two contrasting weeks, 328 decisions, zero fallbacks.

| period | energy saved | carbon avoided | comfort compliance (AI / baseline) |
|---|---|---|---|
| January week (heating-dominated) | 3.09% | 2.71% | 95.9% / 100% |
| July week (cooling-dominated) | 16.13% | 7.82% | 100% / 100% |

Both weeks beat baseline on energy without breaking the 95% comfort floor.
Rule-based still wins on raw energy in both periods, 8.00% and 20.51%, and
that is reported rather than tuned away: rule-based is a fixed aggressive
setback with no comfort-versus-savings judgement to make, while the LLM is
also reasoning about carbon timing and is more conservative near the
comfort floor. The July result, where the AI beat rule-based on comfort
compliance (100% against 99.8%) while still saving 16%, is the better
evidence that something is reasoning rather than just clamping.

**Decision-log audit.** 20 decisions sampled at random across both weeks
with `scripts/sample_decisions.py`, which pairs each decision with the
telemetry at that timestamp. Every one was justified by the visible state:
unoccupied and in band held; unoccupied with a flat carbon forecast leaned
into setback; pre-occupancy gave explicit recovery reasoning; occupied held
within band. Three guardrail clamps appear in that sample of 20 alone, each
with an honest note, so the layer is doing visible work rather than sitting
idle.

**A degenerate decision worth keeping.** One decision in the smoke run
requested heating 17.5 / cooling 26.0 while the building held 52 people,
reasoning that it was "expected to be unoccupied soon". That was simply
wrong at 8:20 on a weekday. The occupied comfort floor clamped heating to
20.0 before it reached the actuator. Documented rather than papered over:
this is exactly what the guardrails are for, and it shows the safety layer
catching a small model's bad reasoning in practice rather than in theory.

## Peak-demand threshold

Derived from committed baseline telemetry, not guessed. Interval-average
HVAC electricity peaks at 0.416 kW in `january_week/baseline` and 0.639 kW
in `july_week/baseline`; July's cooling load is the higher, consistent with
winter savings landing on the gas reheat coil and leaving electricity flat.
The threshold is 80% of the higher value, 0.512 kW, rounded to 0.5 kW in
`config/default.yaml`. Sub-kW magnitudes are plausible here: this is
electricity alone for a small five-zone reference model, gas dominates the
heating-season total, and it isn't a commercial campus.

## Extended run, stopped partway

Launched from commit `b3c8eedc42d53be63826f719dcbce35b11076e1e` with a
clean working tree, in a separate terminal so it would survive the session
ending. `scripts/run_extended.sh` patches the model to Jan 1-31, runs the
baseline, then the AI run in structured mode at a 60 sim-minute interval,
roughly 744 decisions.

**Stopped deliberately, not a crash.** `SIGINT` rather than `SIGKILL`, so
the MCP session and subprocess context managers unwound cleanly; both
processes exited within seconds. Telemetry and decisions flush per row and
per decision, so nothing in flight was lost.

**Coverage at the stop.** The baseline completed the full month, 2976
zone-timesteps. The AI covered `1986-01-01T00:15` to `1986-01-08T06:45`:
172 decisions, zero fallbacks and zero alerts, confirmed both from
`decisions.jsonl` and an `ALERT` grep of the run log, about 23% of the
target. No crashes, no handshake timeouts, no unavailable-Ollama or
malformed-output fallbacks anywhere in the covered window. That is the
reliability evidence the run existed to produce, over 7.3 days instead of
31.

**A caveat that must not be misread.** `summary.json`'s
`comparison.ai_vs_baseline` compares a full-month baseline against a
7.3-day AI partial, so its roughly 73% "energy saved" and "carbon avoided"
figures are an artifact of the period mismatch, not a result. A
`PARTIAL_RUN_NOTE.md` sits in the run directory flagging this for anyone
browsing without reading this log. No special-casing was added to the
metrics code, since that would need a matched-period baseline slice.

## Native tool-calling

- **First round worked almost immediately.** A standalone probe against
  `qwen2.5:3b-instruct` via `ollama.Client.chat(..., tools=[...])` returned
  a valid `get_building_state` call in 8s, and a full two-round loop
  finished in about 19s.
- **A harness bug, not a model failure.** `agent_runner._call`'s
  `json.loads(result.content[0].text)` failed with `Expecting value: line 1
  column 1 (char 0)` on `set_zone_setpoints` specifically. Returning the raw
  `TextContent` on failure showed why: FastMCP's validation was correctly
  rejecting `heating_c=None, cooling_c=None`, and the resulting error text
  wasn't the plain JSON `_call` expected. Fixed by preferring
  `result.structuredContent` when present and raising a descriptive error
  otherwise, plus requiring the setpoints be actual numbers before the call
  goes out, which turns a confusing parse error into a clean
  `NativeToolCallError`.
- **A genuine model reliability issue, confirmed after that fix.**
  `qwen2.5:3b-instruct` intermittently calls `set_zone_setpoints` with
  `heating_c` and `cooling_c` explicitly `null`, or with empty arguments.
  Both are caught before the call and fall through to structured mode.
- **Showcase run** (`runs/demo_final/native_showcase/`, one simulated day,
  60 sim-minute interval): 24 of 24 decisions completed, no crashes, no
  rule-based fallbacks. Of those, 4 were genuine native decisions, one of
  which made 8 tool calls including several reads before deciding, and 20
  fell through to structured mode after a null-argument call. A roughly 17%
  native success rate is honestly low for a 3B model, but all three
  fallback layers are demonstrably working, with the evidence in
  `decisions.jsonl`.
- **Structured mode is unaffected.** A two-day structured regression run
  completed 47 of 47 decisions through the LLM with no fallbacks and no
  native-path invocation. `llm_agent.mode` defaults to `structured`, and
  `orchestrator.run_ai` never passes `mode`, so the production path always
  gets the default. Native mode exists only behind `--mode native`.
- **Outcome.** Native mode works and is demonstrated, but structured mode
  stays the production configuration: 17% isn't reliable enough to run
  unattended at scale.

## Release tags after the history rewrite

The history rewrite left three release tags on the remote pointing at the
pre-rewrite commits. They were moved to the equivalent commits on `main`:

| tag | old commit | new commit |
| --- | --- | --- |
| `v0.2-closed-loop-rulebased` | `3d7032b` | `d1b4087` |
| `v0.3-mcp` | `848b15f` | `64ab0bb` |
| `v0.4-ai-loop` | `db3381b` | `911bc8c` |

Each old and new commit has the same tree, so checking out a tag gives
exactly the code it did before; only the history behind it changed.

## Sinergym plant

> Note, 2026-12-17: the `qwen3:4b` figures here come from a thinking-only build
> (see "The 4B model build" below). They are harness checks, not results for
> the 4B model now used.

Findings from the paper-track spike (`scripts/paper/inspect_sinergym.py`,
`scripts/paper/check_ollama.py`). Versions: EnergyPlus 25.1.0
(`~/Applications/EnergyPlus-25-1-0`, run with `EPLUS_PATH` and `PYTHONPATH`
pointing at it), `sinergym==3.12.2`, `gymnasium==1.4.0`, `ollama==0.6.2`.

- **Environments.** `Eplus-5zone-{hot,mixed,cool}-continuous-stochastic-v1`
  (5ZoneAutoDXVAV; weather Davis-Monthan, JFK, Port Angeles). All three
  create and run.
- **Action.** `Box([12, 23.25], [23.25, 30], (2,), float32)`: heating then
  cooling setpoint. One pair applies to the whole building, not per zone.
  Out-of-space actions are not clipped; `step` raises `ValueError`, so the
  adapter must clip. The read-back setpoints equal the action exactly.
- **Observation (default, 17).** month, day_of_month, hour, outdoor
  temperature/humidity, wind speed/direction, diffuse/direct solar,
  air_temperature, air_humidity, people_occupant, heating/cooling setpoint,
  co2_emission, HVAC_electricity_demand_rate, total_electricity_HVAC. The
  zone variables cover only SPACE5-1.
- **All five zones.** Passing `variables=` to `gym.make` with
  `("Zone Air Temperature", z)` and `("Zone People Occupant Count", z)` for
  SPACE1-1..SPACE5-1 works. The zone names equal `ZONE_NAMES`. The default
  reward reads `air_temperature`, so `reward_kwargs` must name the new
  temperature variables.
- **Meters.** Only `Electricity:HVAC` (no gas meter in this model; the
  plant is all-electric).
- **Meter semantics.** Interval value in joules per 15-minute step, not
  cumulative. Cross-check on a 1-week run at a constant (20, 26) action:
  `obs[t]` equals `eplusout.mtr` record `t+1` (the reset observation takes
  record 0), relative difference of the sums 2.4e-12. The last step repeats
  the final record.
- **Run period and timesteps.** Default is the full year 1991 at 4
  steps/hour (35040 steps). Override with
  `building_config={"runperiod": (d0, m0, y0, d1, m1, y1), "timesteps_per_hour": n}`.
  Weather variability (stochastic ids): dry bulb (1.0, 0.0, 24.0) and
  relative humidity ((2.0, 5.0), 0.0, 24.0, (0, 100)).
- **RBC.** `RBC5Zone(env).act(obs)`; summer setpoints (23, 26), winter
  (20, 23.5).
- **Output folder.** Sinergym fixes its workspace root (one
  `Eplus-...-resN` folder per env, with `episode-N/output/`) from the
  working directory at import time. Change directory before importing
  sinergym to redirect it.
- **Ollama (qwen2.5:3b-instruct).**
  C1: the `think` kwarg is accepted and harmless. C2: a fixed `seed` at
  temperature 0.2 is not deterministic (2 distinct outputs in 4 calls); at
  temperature 0 it is (1 in 3). C3: no prefix-cache effect, an identical
  prompt reports the same `prompt_eval_count` (3636 and 3636), so token cost
  can use `prompt_eval_count`. C4: the default context is 4096 tokens and
  an over-long prompt is silently truncated (`prompt_eval_count` pins at
  about 2050); set `num_ctx` explicitly so counts are real.
- **G1 verdict.** Pass: Sinergym 5zone on EnergyPlus 25.1 runs on the Mac
  with no fallback needed.

### Sinergym plant adapter (P2)

`abms.sinergym_plant.SinergymRunner` subclasses `SimulationRunner`, so the
controllers, guardrails, `telemetry.csv` and `decisions.jsonl` are shared with
the native plant. Run with `ENERGYPLUS_DIR` and `PYTHONPATH` pointing at the
25.1 install (the default `ENERGYPLUS_DIR` is 26.1, which would shadow it).

- **Timestamps.** One `env.step` is one 15-minute zone timestep. A record's
  timestamp is the run start plus (k+1) x 15 min, the end-of-interval
  convention of the native runner. `info["time_elapsed(hours)"]` is not used
  (it drifts). The terminal observation repeats the last meter record and is
  not logged, so a week is 672 rows, as on the native plant.
- **Seeding the max-step rule.** The reset observation reports the IDF's own
  setpoints (12.8 / 40.0), outside the action space. The first previous
  setpoints are those values clipped to `SINERGYM_5ZONE_LIMITS`; without this
  the first decision's "applied" value differed from what the plant received.
- **Clipping.** Guardrails clamp to the 5zone action space; the adapter also
  `np.clip`s the action, which only matters for `bypass_guardrails`
  controllers (RBC5Zone).
- **Output.** `sinergym.config.modeling.CWD` is set per run so the workspace
  lands in `<output_dir>/sinergym/`. With `mute_console`, Sinergym's logger
  and progress bar (written to stdout) are redirected to stderr, since stdout
  is the MCP channel.
- **Determinism.** Two RBC5Zone runs (mixed, winter, seed 0) give an identical
  `telemetry.csv`.
- **Native regression.** `orchestrator compare` still gives
  `energy_saved_pct = 8.003047745494113`; `regenerate_summaries.py` shows no diff.

RBC5Zone, 1 week, seed 0, total HVAC kWh / peak interval-average kW:

| Climate | Winter (Jan 14-20) | Summer (Jul 14-20) |
|---|---|---|
| hot | 352.60 / 5.94 | 400.35 / 6.87 |
| mixed | 621.99 / 19.32 | 346.83 / 6.60 |
| cool | 346.98 / 10.08 | 341.31 / 10.67 |

**Peak-demand thresholds** (0.8 x the larger weekly peak after a 2-hour
warm-up, kW; `paper.peak_demand_kw_threshold_by_climate`,
`paper.peak_warmup_hours: 2`): hot 5.492, mixed 11.048, cool 4.700.

Decision (2026-12-14, before any controller comparison): the literal formula
(no warm-up cut) gave hot 5.492, mixed 15.456, cool 8.539. The mixed and cool
peaks (19.32 and 10.67 kW) are the cold-start recovery in the first 90
minutes from the 12.8 C initial building, the same for every controller. With
those thresholds the peak-exceedance metric would almost never trigger in two
of three climates. So the first 2 hours are excluded from the threshold
derivation and, for consistency, from the peak metrics themselves (peak
exceedance, time above threshold, peak kW); otherwise every run would carry
an unavoidable start-up exceedance. Sensitivity of the cut: 1 h gives mixed
12.274 (spike not fully decayed), 2 h and 3 h give identical values
(mixed 11.048, cool 4.700), so 2 h is on the plateau. Hot is unchanged. P3
must implement the same warm-up exclusion in the peak metrics.

**Reset setpoints.** The reset observation reports the IDF's own setpoints
(heating 12.8, cooling 40.0), outside the action space. They are clipped to
`SINERGYM_5ZONE_LIMITS` (heating 12.8, cooling 30.0) to seed the max-step
rule: the closest valid version of the real starting state, applied the same
way in every arm. No nominal seed (such as 20/24) and no exemption for the
first decision. Check on the RuleBased mixed-winter week: the max-step rule
fires at decision 0 and then once per day at the morning step, not on
several consecutive start-up decisions, so no separate start-up label is
needed. Re-check on the LLM runs in P6; if more than decisions 0-1 are
affected, extend the single warm-up window to cover them for the
intervention, autonomy and comfort metrics too.

### Decision instrumentation

Facts checked against the installed packages (ollama 0.6.2, mcp 1.28.1):

- `Client.chat` takes `think` as a keyword and `options` as a dict. `num_ctx`
  and `seed` go in `options`; `think` is sent only when set.
- Replies are subscriptable and support `.get`, so the usage counters
  (`prompt_eval_count`, `eval_count`, `total_duration`, `load_duration`) are
  read with `.get(k) or 0`. Tool-call messages are pydantic objects and are
  converted with `model_dump` before they are written to the prompt log.
- A FastMCP tool whose arguments fail validation does not raise on the client:
  `call_tool` returns an error result (`isError` true). `_call` turns that into
  `ToolCallError`. In structured mode the runner then submits the rule-based
  decision instead and logs the source as `fallback-malformed-output`; in
  native mode it counts as a `tool_error`.
- Field ranges on the tools (0-50 C for setpoints, 1-24 for history hours) are
  sanity limits, not the guardrail bounds. The guardrail still clamps inside
  them.

Log layout per run directory:

- `decisions.jsonl` (plant side) gains `decision_source` (`client` or
  `deadline_fallback`; null for controllers that are not the MCP bridge),
  `rule_ids` (parallel to `guardrail_notes`) and `decision_interval_min`.
- `agent_events.jsonl` (runner side), one line per decision, keyed by
  `sim_datetime`, which equals `timestamp` in `decisions.jsonl`. Fields:
  `source`, `latency_s` (from the runner seeing the decision pending to the
  write returning), `llm_calls`, `repair_used`, `parse_error` (first failure),
  `native_error_kind`, `usage` (summed over calls), `ctx_overflow` (a prompt of
  at least `num_ctx - 16` tokens), `write_accepted`, `late` (write refused
  because nothing was pending). A decision the runner gives up on after two
  failed reads has `source` `skipped-read-failure` and no write; the server's
  deadline fallback then applies it, so the matching `decisions.jsonl` line has
  `decision_source` `deadline_fallback`.
- `prompts.jsonl.gz`, one line per decision with every call's exact messages,
  reply and usage. Each line is appended as its own gzip member, so the file
  reads as one stream.

Token cost uses `prompt_eval_count` and `eval_count` from the reply (no
tokenizer path, per the earlier cache check). `--seed` is not yet wired to the
Ollama `seed` option; `LLMAgent(seed=...)` exists and the sweep harness will
pass it.

### Paper metrics and live checks

Metric definitions live in `metrics.py` (`paper_summary` = `summarize_run` plus
the pieces below).

- Comfort uses the seasonal band (`paper.comfort_bands`) over occupied
  zone-timesteps: kelvin-hours outside the band, zone-hours outside it, and
  zone-hours with PPD above 20% (PPD from the same fixed-assumption PMV).
- Peak metrics skip the first `peak_warmup_hours` (2 h = the first 8 rows at
  15 min), the window the thresholds were derived on. `paper_summary`
  overrides the peak keys of `summarize_run` with these.
- Decision metrics join `decisions.jsonl` rows to `agent_events.jsonl` on
  `timestamp == sim_datetime`; the decision count is the number of rows in
  `decisions.jsonl`. Unjoined rows on either side are reported, never dropped.
- Every decision gets exactly one outcome, first match wins: `fallback`
  (anything other than the model's own proposal was submitted, or the write
  was rejected or late), `guardrail_modified`, `repaired` (a retry, or a
  native-to-structured switch) or `autonomous`. The four shares are over all
  decisions in the window and sum to 100; `invalid_output_rate_pct` is over
  all decisions too. The intervention rate is the conditional one: over
  LLM-sourced decisions (`llm`, `llm-native`,
  `structured-after-native-failure`) only, so it answers "how often did the
  guardrail change what the model asked for" and is not comparable with the
  shares. Token means are over decisions that made at least one LLM call;
  fallbacks with no call carry `llm_calls` 0 and zero usage (not missing
  keys), so they do not dilute the means. Per-decision latency percentiles
  exclude the first decision, which is reported as cold start.
- Autonomy needs: source `llm` or `llm-native`, no repair, no parse or native
  error, no schema rejection, accepted and on-time write, no guardrail rule
  (`shadow_rule_ids` for the shadow variant), and `decision_source` not
  `deadline_fallback`. `skipped-read-failure` is never autonomous. A plant clip
  is logged only in the no-guardrail arm (see "Ablation arms"); with the
  guardrail on, its limits equal the plant action space, so it cannot fire.
- Events gained `model` (`fake` for `--fake-llm`; aggregation must refuse
  those runs, `decision_metrics` reports `fake_run`) and `schema_rejected`
  (the typed tool schema refused the write). Schema rejections are logged as
  `fallback-malformed-output` in every arm, so they are a layer of their own
  and must be reported separately from guardrail interventions.
- The hallucinated-state taxonomy entry is a regex heuristic. The first
  version flagged 11 of 26 decisions on the first real run, all false
  positives ("No zones are occupied", "occupied comfort band"); it now needs a
  positive "building/zone is occupied/unoccupied" claim and ignores negated
  forms. It still needs the manual audit before the numbers are quoted.

Live checks (2026-12-14, Mac, Ollama):

- Structured run, qwen2.5:3b-instruct, Sinergym mixed winter, 1 day, seed 0
  (26 decisions: the runner stops 2 decisions after the day, and the plant
  keeps stepping until then, so telemetry covers about 26 h): 80.8%
  autonomy, 16% intervention rate, one malformed output, warm latency p50
  20.6 s, about 3,065 prompt and 64 completion tokens per decision.
- qwen3:4b with `think=False`: the reply has no `thinking` field, but in free
  text it still reasons in `content` (about 800 tokens for a one-line
  question). With `format=json`, as the structured runner sends it, the reply
  is a short JSON object (218 tokens) with no thinking. So `think: false` is
  enough for structured mode; native mode, which has no JSON format, may leak
  reasoning into content and should be watched.
- Native mode, qwen2.5:3b, 5 decisions: 4 completed natively with one call
  each (the model went straight to `set_zone_setpoints` without calling a
  read tool), 1 fell back to structured because the first chat call timed out
  on a cold model load.

## Run protocol: window, latency, warm-up, thinking, schema

> Note, 2026-12-17: the `qwen3:4b` figures here come from a thinking-only build
> (see "The 4B model build" below). They are harness checks, not results for
> the 4B model now used.

Decided after the first real run (2026-12-14). Measured on the Mac, Ollama
0.40.22, Sinergym mixed winter, 1 day, seed 0, structured mode.

- **Fixed metric window.** Metrics cover `[window_start, window_start + N days)`
  in every arm: 24 decisions per day, whatever the runner did past the end
  (it stops two decisions late). The cut is made in the metrics layer, not in
  the runner. The start defaults to midnight of the first decision and the
  length to `period_days` in `run_config.json`, which both the runner and the
  rule-based path write. Telemetry rows are stamped at the end of their
  interval, so they are cut on `(start, end]`; decisions and events on
  `[start, end)`. A rule-based run and a `--fake-llm` run report the same first
  and last timestep and 24 decisions (energyplus test).
- **Latency.** Each event lists its Ollama calls (`latency_s`, prompt and
  eval counts, `prompt_eval_duration`, `eval_duration` in ns, `done_reason`).
  Per-call cold and warm p50/p95 are reported next to the per-decision
  figures; cold is quoted per call only. qwen2.5:3b, warm: 13.4 s prompt
  evaluation plus 5.2 s generation for about 2,950 prompt tokens, so the prompt
  dominates. The earlier "cold 14.4 s faster than warm 20.6 s" came from the
  26-decision window and per-decision figures; with the window and a loaded
  model the first call is 16.0 s against a 18.6 s warm median.
- **Warm-up.** `keep_alive` is -1 and the runner makes one throwaway
  completion (same `num_ctx`, `num_predict` 8) before it starts the
  simulation server, so the first decision does not pay for the load and no
  handshake deadline runs meanwhile. `warmup_s` is in the run config and the
  summary (10.7 s for qwen2.5:3b, 11.7 s for qwen3:4b). `--no-warmup` skips it.
- **Thinking off.** `think: false` per model in both modes. Any
  `<think>...</think>` block is stripped before parsing and its length logged
  as `think_chars` (0 in every run so far). Native mode has no JSON format and
  may still reason in `content`; that is a caveat for the native study.
- **Native read-tool skipping** is reported as a finding (read-tool calls per
  decision), not removed by a prompt change.
- **Generation cap.** Every call has `num_predict` 400, about twice the
  longest normal reply, and `done_reason == "length"` sets a `truncated` flag
  on the event. A truncated decision counts as malformed and as `repaired` in
  the outcome shares, and is never autonomous.
- **Reply schema as `format` (structured mode).** Plain `format: "json"` let
  qwen3:4b echo the input payload: on the full prompt, with thinking off, it
  produced 1,536 tokens (222 s) instead of a decision, and 6 of 6 replayed
  prompts hit the 400-token cap with the vendor sampling (temperature 0.7,
  top_p 0.8, top_k 20) as well, so sampling was not the cause. A short prompt
  did not show it. Passing the reply's JSON schema (`reasoning`, `heating_c`,
  `cooling_c`, all required) as `format` fixed it: 20 of 20 replayed prompts
  parsed as real decisions, none truncated, none echoed; qwen3:8b, 5 of 5.
  qwen3:8b was not replayed without the schema, so whether the echo affects the
  whole family is not measured. Consequence: syntax errors are now mostly
  prevented in structured mode, so structured-mode failures are bad values
  (range, rate, occupancy), and malformed-output evidence comes from native
  mode and from injected faults. The qwen3 tags keep the vendor sampling.
  Every other model uses temperature 0.2.
- **Measured runs (schema on, 24 decisions each, no fallbacks, no
  truncation, 0 late):**

  | Model | Autonomous | Guardrail-modified | Call p50 / p95 (s) | Cold call (s) | Completion tokens |
  |---|---|---|---|---|---|
  | qwen2.5:3b-instruct | 79.2% | 20.8% | 18.6 / 20.5 | 16.0 | 60 |
  | qwen3:4b | 87.5% | 12.5% | 33.4 / 44.2 | 28.8 | 112 |

  Both are single seeds and one day; they replace, not extend, the earlier
  figures, which came from runs without the schema.
- **Mac deadline.** One request timeout and one handshake deadline for every
  model on this platform, at least twice the slowest fault-free per-call p95
  (44.2 s, qwen3:4b): the Ollama request timeout is 90 s and the structured
  handshake deadline 120 s, so the runner's own fallback fires before the
  server's. gemma4:e4b and phi4-mini are not measured yet; their runs must
  re-check this. A fault-free cell with more than 1% late decisions is
  flagged. The previous 45 s request timeout would have cut off qwen3:4b
  decisions (p99 51.9 s).
- **Mac budget projection** (per-call p50 times decisions, plus 14 h of
  injected waits and 1.5 min of plant overhead for about 274 runs):

  | Part | Decisions | s each | Hours |
  |---|---|---|---|
  | qwen3:4b, benchmark + guardrail ablation + encoding + faults | 18,144 | 33.4 (measured) | 168 |
  | qwen2.5:3b benchmark | 3,024 | 18.6 (measured) | 16 |
  | phi4-mini benchmark | 3,024 | 18.6 (assumed) | 16 |
  | gemma4:e4b benchmark | 3,024 | 33.4 (assumed, probably low) | 28 |
  | native study, 4 Mac models | 1,152 | 33 (one completion each) | 11 |
  | injected waits, plant overhead | | | 21 |
  | **Total** | | | **about 260 (10.8 days)** |

  The earlier planning figure was about 200 h at 20 s per decision; qwen3:4b
  is slower than that and accounts for two thirds of the total. From the Dec 29
  freeze to the Jan 12 target there are 336 h, so the Mac share fits with
  about three days to spare if it runs continuously. The largest uncertainty
  is gemma4:e4b: each extra 10 s per decision adds 8.4 h. No prompt shortening
  or cuts are applied.

## Remaining Mac models: phi4-mini and gemma4:e4b

> Note, 2026-12-17: the `qwen3:4b` figures here come from a thinking-only build
> (see "The 4B model build" below). They are harness checks, not results for
> the 4B model now used.

Measured 2026-12-14, Ollama 0.40.22, Mac 16 GB. Five saved prompts from the
qwen3:4b one-day run (decisions 2, 8, 13, 18 and 23, first call of each), replayed
with the run settings: reply schema as `format`, `num_predict` 400, `think`
false, `num_ctx` 8192, temperature 0.2, no client timeout. The first call of
each model includes loading it.

| Model | Call wall p50 / max (s) | Warm calls (s) | Prompt eval | Generation | Tokens in / out | Truncated | Parsed |
|---|---|---|---|---|---|---|---|
| phi4-mini | 17.5 / 29.6 (load 4.0) | 17.3-17.8 | 12.3-13.2 s | 4.6-4.9 s | 2,640 / 44-47 | 0 of 5 | 5 of 5 |
| gemma4:e4b | 25.0 / 40.6 (load 17.3) | 21.8-25.1 | 15.2-15.7 s | 5.9-9.6 s | 3,290 / 47-53 | 0 of 5 | 5 of 5 |

Prompt evaluation is about 60-70% of every call, as for the other models.
Gemma's decisions varied (12.0/30.0, 20.0/23.5, 16.0/23.5); none needed repair.
With five calls per model the "p95" is the maximum, so these are bounds on
the median, not tail estimates.

- **Deadline.** Twice the slowest call, including the model load, is 81 s for
  gemma4:e4b and 59 s for phi4-mini, both under the 120 s handshake deadline.
  The 90 s request timeout and 120 s deadline stand for the whole platform.
- **Budget.** The earlier table assumed 18.6 s for phi4-mini and 33.4 s for
  gemma4:e4b. With the measured medians phi4-mini is 17.5 s x 3,024 = 14.7 h
  and gemma4:e4b 25.0 s x 3,024 = 21.0 h, so the Mac share is about 252 h
  (10.5 days) instead of 260. The native study line (33 s per decision) is
  unchanged and still an assumption. gemma4:e4b is still the slowest model
  and the biggest uncertainty: each extra 10 s per decision adds 8.4 h.

## Ablation arms and telemetry encodings

> Note, 2026-12-17: the `qwen3:4b` figures here come from a thinking-only build
> (see "The 4B model build" below). They are harness checks, not results for
> the 4B model now used.

Flags on `agent_runner` (passed through to the server where they apply):
`--seed`, `--no-guardrail`, `--no-fallback`, `--encoding
{json_pretty,json_compact,markdown,toon,raw}`, `--precision N`, `--num-ctx N`.
`--seed` now reaches the Ollama `seed` option of every call, warm-up included;
the qwen3 tags sample at temperature 0.7, so unseeded runs were not repeatable.
The greedy controller is passed to `orchestrator.run_single` like the other
non-LLM controllers, with the Sinergym limits.

- **No guardrail.** The request is written as is. The rules still run, for the
  log only: each decision gets `shadow_rule_ids`, `shadow_notes` and
  `plant_clip`. The outcome shares and `shadow_autonomy_rate_pct` use the
  shadow rules, so a decision a rule would have touched counts as
  `guardrail_modified`, and one with no shadow rule as `autonomous`. The tool
  schema (0-50 C) and the reply schema (types only) stay on. The plant's
  action space (heating 12-23.25, cooling 23.25-30) is not the guardrail; a
  request outside it is clipped by the plant and logged as `plant_clip`, which
  disqualifies the decision from `autonomous` (it counts as `guardrail_modified`
  in the outcome shares). RBC5Zone also bypasses the guardrail, so its
  decisions now carry the shadow fields too.
- **No fallback.** No repair retry (`max_repair_retries` 0) and no substitute
  policy: a truncated or unparseable reply goes straight to holding the setpoints
  already in force. The server's deadline fallback is `HoldLastController`
  (returns None, so the runner re-writes the applied values), and the runner's
  own substitute submits `current_setpoints` from the state it read. Both log
  as `fallback` in the outcome shares (`deadline_fallback` source, or an event
  source starting with `fallback-`).
- **Greedy.** Always asks for heating_min and cooling_max of the active limits;
  the guardrail does the rest. One day, mixed winter, seed 0: 103.7 kWh against
  124.6 kWh for the same day with qwen2.5:3b (toon).
- **Encodings.** `encode(payload, encoding, precision)` in `abms/encodings.py`.
  `json_pretty` is the previous `indent=2`; `json_compact` drops whitespace;
  `markdown` writes a bullet list and a table per list of rows; `toon` writes
  `key: value` lines, nested by indentation, with one header
  (`hourly[6]{hour,...}:`) and CSV rows per list of uniform dicts; `raw` is
  `json_pretty` with the plant's own 15-minute rows instead of hourly means
  (`get_recent_history(raw=true)`, without `run_id` and `mode`). `precision=1`
  rounds floats only. Only the user prompt changes: the system prompt, the reply
  schema and the closing instruction are the same, and native mode keeps JSON
  tool results.

**Prompt size by encoding.** One fixed decision state (mixed winter, 13:00,
six hours of history), the complete prompt as qwen2.5:3b counts it
(`prompt_eval_count` from a real call, `num_ctx` 32768). The system prompt and
instructions are about 1,185 tokens of every total, so the data part is the
total minus that.

| Encoding | Precision | User chars | Prompt tokens | Data tokens | vs json_pretty |
|---|---|---|---|---|---|
| json_pretty | full | 4,500 | 3,021 | 1,836 | 100% |
| json_pretty | 1 | 4,026 | 2,547 | 1,362 | 74% |
| json_compact | full | 3,255 | 2,620 | 1,435 | 78% |
| json_compact | 1 | 2,781 | 2,146 | 961 | 52% |
| markdown | full | 2,752 | 2,558 | 1,373 | 75% |
| markdown | 1 | 2,278 | 2,084 | 899 | 49% |
| toon | full | 2,673 | 2,502 | 1,317 | 72% |
| toon | 1 | 2,199 | 2,028 | 843 | 46% |
| raw | full | 23,889 | 12,265 | 11,080 | 603% |
| raw | 1 | 20,821 | 9,197 | 8,012 | 436% |

Compact encodings cut the data part by 22-54% but the whole prompt by only
13-33%, because the fixed 1,185 tokens stay. Characters overstate the saving:
toon is 41% fewer characters than json_pretty and 17% fewer tokens, since digits
tokenize one by one. Raw is four to six times the structured prompt.

**Raw context.** Over a three-day fake-LLM run with `raw` (74 prompts), the
longest prompt was 24,113 characters, 11,278 tokens (qwen2.5:3b; qwen3:4b
11,259); the fixed-state prompt above is 12,265. With the 400-token reply the
largest need is about 12.7k, so raw cells run with `--num-ctx 16384` (next power
of two). Ollama's default and the repo's 8192 would truncate them. The
cost is time: the longest prompt took 118 s to evaluate on qwen2.5:3b and 191 s
on qwen3:4b with nothing else running. That is above the 90 s request timeout and
120 s handshake deadline of this platform, and the model that the encoding study
uses is the slower one. A raw one-day run on qwen2.5:3b (precision 1, request
timeout 300 s, deadline 400 s) had per-call p50 67.7 s, p95 75.4 s, max prompt
9,265 tokens, no truncation.

**One-day checks** (mixed winter, seed 0, window 24 decisions, no NaN in the
summary):

| Run | Outcome shares (auto / repaired / guardrail / fallback) | Notes |
|---|---|---|
| no-guardrail, fake LLM | 87.5 / 0 / 12.5 / 0 | shadow autonomy 87.5%, shadow intervention rate 12.5% |
| no-fallback, fake LLM | 87.5 / 0 / 12.5 / 0 | no failure to exercise the hold |
| hold-last forced (deadline 1 ms) | 0 / 0 / 0 / 100 | 24 deadline substitutes, applied 12.8 / 30.0 held from the reset |
| qwen2.5:3b, toon | 66.7 / 0 / 33.3 / 0 | call p50 14.0 s, p95 15.2 s (json_pretty: 18.6 / 20.5) |
| qwen2.5:3b, raw, precision 1 | 79.2 / 0 / 20.8 / 0 | call p50 67.7 s, p95 75.4 s |

The greedy run has no decision events; it logs 24 decisions in the window.
These are single-seed, one-day checks of the plumbing, not comparisons.

## Review of the ablation arms: deviations and fixes

> Note, 2026-12-17: the `qwen3:4b` figures here come from a thinking-only build
> (see "The 4B model build" below). They are harness checks, not results for
> the 4B model now used.

- **Raw cells run at precision 1 only, with their own deadline.** The raw
  prompt is about 8k data tokens, and its evaluation alone took up to 191 s on
  qwen3:4b, so the platform's 90 s request timeout and 120 s handshake deadline
  would turn raw decisions into fallbacks and the encoding comparison would
  measure the deadline, not the encoding. Raw cells use
  `--request-timeout-s 400 --timeout-s 480` (about 2x the worst case); every
  other cell keeps 90 s / 120 s. The rule is now one deadline per platform and
  prompt condition, the same for every model. Raw cells inject no faults, and
  the fault study does not use raw, so its deadline is unaffected. A cell with
  more than 1% late decisions is still flagged. Precision 1 is about 25% fewer
  tokens than full precision; one raw condition is about 23 h of qwen3:4b time
  even so. The raw history window is not shortened: it must carry the same
  information as the other encodings, only written differently.
- **How token savings are reported.** Both the whole prompt and the data part
  (prompt minus the fixed 1,185 tokens). Raw at full precision against toon at
  precision 1 is 6.0x on the whole prompt and 13.1x on the data part;
  json_pretty against toon at precision 1 is 1.5x and 2.2x. No single headline
  ratio from older logs is quoted; these are the measured ones for this plant.
- **Plant clips in the no-guardrail arm.** A request outside the action space
  is clipped by the plant and counted as `guardrail_modified`. The guardrail
  limits equal the action space, so every clip also fires the shadow bounds
  rule and no share changes; the attribution table still shows the
  `plant_clip` count in its own column, so actuator limits and the guardrail
  stay visibly separate.
- **RBC5Zone runs without the guardrail**, as it has since the Sinergym adapter
  (it acts on the plant directly). Its decisions now carry the shadow fields, so
  the baseline's would-be interventions are visible: the fake-LLM runs, which
  replay the rule-based decisions, show 12.5%. Baselines are reported as
  unguarded.
- **Forced hold-last test.** With a 1 ms deadline the runner's reads raced the
  deadline and it never submitted, so `late_submits` stayed 0 while all 24
  decisions fell back. The outcome shares are right (the source is
  `deadline_fallback`); late and rejected writes still need a check under a
  realistic deadline with an injected timeout, which comes with fault
  injection.
- **`scripts/paper/` was never tracked.** A local exclude pattern meant for a
  top-level `paper/` folder also matched `scripts/paper/`, so
  `inspect_sinergym.py`, `check_ollama.py` (both cited above) and
  `run_plant_week.py` (the greedy hook) existed only on one machine. The
  pattern is now anchored and the three scripts are committed; any later
  script there is tracked as usual.

## Server-side fault injection

Faults are injected in the MCP server, so they do not depend on the model and
are the same for every arm. A seeded `FaultInjector` (`abms/faults.py`) has one
random stream per fault type (`"<seed>:<kind>"`), so a retried read does not
shift the write draws. Server and runner flags: `--fault-latency-s`,
`--fault-timeout-p`, `--fault-malformed-p`, `--fault-stale-p`, `--fault-seed`
(default `--seed`). The deadline is the existing `--timeout-s`. The settings are
written to `run_config.json` as `faults`.

- **Only reads and writes made while a decision is awaited are faulted.** The
  runner polls the state between decisions; faulting those would make the
  count depend on polling speed. The model warm-up happens before the server
  starts, so faults begin at the first decision.
- **Timeout.** A dropped write returns `{"accepted": false, "reason":
  "timeout"}` without submitting, but only after the call has been held until
  the handshake deadline fired. Returning at once let the runner decide again at
  the same sim time. Logged with the wait as `injected_s`.
- **Latency.** The write sleeps `latency_s`, then goes through if its decision
  is still the pending one. If the deadline passed meanwhile, the write is
  refused as `late` and not handed to the next decision.
- **Malformed.** The state payload lacks `zones` and `current_power`.
- **Stale.** The sensor fields of the state (temperatures, outdoor, setpoints,
  power) come from the record 2 h earlier; `sim_datetime` and
  `awaiting_decision` stay current. Without 2 h of history the read is
  unchanged and not logged.
- **Co-simulation.** Sim time is frozen while the server waits, so injected
  latency changes nothing in the plant. It matters only through the deadline.
- **Logs.** `faults.jsonl` lines: `sim_datetime`, `kind`, `injected_s`. Metrics
  cut them to the window like the other logs. New keys: `fault_counts`,
  `injected_s_total`, `latency_net_p50_s` and `latency_net_p95_s` (per-decision
  latency minus the injected wait; per-call Ollama latency is unaffected).

**Observed, one day, mixed winter, seed 0, qwen2.5:3b-instruct, 90 s request
timeout and 120 s deadline** (24 decisions in the window; single runs, to show
where each fault lands, not to compare):

| Fault | Injected in window | Layer that absorbed it | Outcome shares (auto / repaired / guardrail / fallback) | Wall time |
|---|---|---|---|---|
| malformed read, p 0.5 | 18 | runner re-read; 6 decisions needed both reads, the runner polled again | 87.5 / 0 / 12.5 / 0 | 469 s |
| stale read, p 0.5 | 13 | none (the model acts on old data) | 75.0 / 0 / 25.0 / 0 | 492 s |
| dropped write, p 0.15 | 3 | handshake deadline (`deadline_fallback`, 3 late writes) | 66.7 / 0 / 20.8 / 12.5 | 777 s |
| write latency 30 s | 24 | none: below the deadline | 87.5 / 0 / 12.5 / 0 | 1,038 s |

- **Malformed state reads are absorbed by the runner's re-poll.** The runner
  re-reads once, and if that also fails it polls again, so a malformed read
  costs wall time and never a decision. Only the state read is faulted, so
  `skipped-read-failure` (which comes from the goals and history reads) does not
  occur under this fault model. A state fault becomes a fallback only if the
  failures outlast the deadline. The re-read is input validation and stays on
  with or without the fallback policy.
- **Stale reads leave the outcome shares alone**, as expected; they show in the
  energy and comfort figures. The malformed run absorbed every fault and gave
  the same actions as the latency run (139.93 kWh, 9.14 K h), so it serves as
  the fault-free reference: with stale reads the day used 126.59 kWh (-9.5%)
  and had 12.28 K h of discomfort. One seed, one day.
- **Dropped writes** cost 302 s of injected wait in total (about 100 s each: the
  deadline minus the reads and model time already spent). Per-decision p95
  was 119.5 s raw; net of the wait the p50 is 18.6 s.
- **Latency below the deadline changes no outcome.** Per-decision p50 36.7 s
  raw, 6.7 s net. The short model time in that run is explained below.
- **Latency above the deadline leaves decisions with no event.** Test only,
  fake model, deadline 5 s, latency 10 s: every write misses its deadline. While
  the runner is stuck on a late write, the next deadlines expire unseen, so
  some decisions have no event at all (about half here). They count as
  `fallback`, and `decisions_without_event` is reported next to `late_submits`;
  the two add up to the decisions in the window.
- **Which no-fallback cells can differ from fallback-on.** The no-fallback
  policy only changes what happens when something falls back, so it can differ
  only where a fallback occurs: dropped writes, and latency above the deadline.
  Latency below the deadline, stale reads and malformed reads cannot differ:
  nothing falls back, and the re-read stays on in both arms. The fault study
  therefore runs the no-fallback arm only for timeouts at 5, 10 and 20%,
  latency 30 s and a fault-free control. Two identity checks (stale reads, and
  latency 5 s, each with no-fallback against fallback-on on the same seed)
  verify the claim during the pilot; if the outcomes differ, the dropped cells
  are restored.
- **All five restored.** The stale pair was identical. The latency 5 s pair was
  identical for decisions 0-24. Decision 25 had the same prompt in both runs and
  took 41.9 s with the injected wait, against the 42 s deadline: it missed with
  the fallback on, and the runs diverged from there. Latency near the deadline
  is not the same experiment in both arms, so every fault condition now runs
  with the fallback both on and off (19 conditions).

### Per-call time in the latency run

The latency run had a per-call p50 of 6.5 s against 17.0-18.5 s in the other
three. The four runs were serial (each started seconds after the previous one
ended, 14:08 to 14:54), so they did not overlap. Per call, the prompt token count
is the same (3,023) but prompt evaluation took 0.1 s against 12-13 s, while
generation time is unchanged (5.3 s against 5.0-6.3 s). Its 26 prompts were
identical to those of the malformed run (same replies, same energy), so Ollama
reused its prompt cache for them. Contention would lengthen the durations, not
shorten one of them. The timeout run, which repeats the first ten prompts of the
malformed run, had four calls at 0.0 s and the rest at 10-14 s, so the cache is
intermittent, and which repeated prompts it keeps is not established. Replaying
saved prompts would hit the same cache, so no replay was done.

- The clean per-call p50 for first-time prompts is 17.0, 18.5 and 18.5 s, within
  9% of the 18.6 s used in the budget. Nothing in the budget moves.
- Cells that repeat another cell's prompts (the same seed and model, such as a
  fault cell against its fault-free twin) can show a much lower call latency
  from the cache. Compare latency from `prompt_eval_duration` and first-time
  prompts, not from a repeated one.
- Every measurement and sweep runs one model cell at a time per Ollama server,
  with no other model load on the machine.

## Sweep harness

> Note, 2026-12-17: the `qwen3:4b` figures here come from a thinking-only build
> (see "The 4B model build" below). They are harness checks, not results for
> the 4B model now used.

2026-12-14. `scripts/paper/sweep.py` turns `config/experiments.yaml` into run
folders and `scripts/paper/aggregate.py` turns run folders into one CSV.

- **Cache rule.** Every LLM cell unloads its model (`keep_alive: 0`) and then
  warms it up, outside the run clock. Without the unload, cells that share a
  seed and model repeat prompts and Ollama's prompt cache can serve them in
  0.1 s instead of 12-13 s, which would bias latency comparisons between a cell
  and its twin. The price is one model load per cell, about 4-17 s.
- **Reference cell.** The fault-free default-prompt cell for the encoding and
  faults studies is not run again. `aggregate.py` takes the benchmark's qwen3:4b
  mixed runs and summarises them over their first 3 days, marked `derived`. That
  is only valid if a short run is a prefix of a long one. A test checks it with
  the fake model: a 3-day and a 7-day run from the same start and seed give
  identical prompts for the first 72 decisions and identical telemetry over the
  3 days. It passes, so no extra cell is run. A prompt or plant that depended on
  run length would have made the reference a separate cell (6 more runs, about
  4 h).
- **Accepted SHAs.** `aggregate.py` fails when one study mixes git SHAs, unless
  every SHA other than the main one is listed under `accepted_shas` in
  `config/experiments.yaml` with the tag it belongs to. A re-run of only the
  affected cells after a fix therefore needs a line there, which keeps a silent
  mix from reaching a table.
- **Dry-run hours.** `--dry-run` prices each model at its measured Mac call
  median (qwen2.5:3b 18.6 s, qwen3:4b 33.4 s, phi4-mini 17.5 s, gemma4:e4b
  25.0 s), raw prompts at 190 s, Colab at 9 s, adds the injected waits of the
  faults study (latency per decision; a dropped decision costs one deadline, 70 s
  until the deadline is set), and 90 s of overhead per run. Measured rates in
  `runs.csv` override these. Core scope: 430 runs, 300.6 h in all, of which 261.8 h
  on the Mac (346 runs) and 38.8 h on Colab (84 runs). By study: baselines 3.6 h,
  benchmark 105.2 h, guardrail ablation 36.5 h, encoding 52.1 h, faults 73.3 h,
  native tool-calling 29.9 h (studies mix platforms, so these do not split by
  machine).
- **Encoding study size.** Raw prompts run at precision 1 only, so the encoding
  study is 8 conditions (3,456 decisions), not 9.
- **First real cell.** One 2-day cell (benchmark, qwen2.5:3b, mixed winter,
  seed 0) went through `sweep.py` and `aggregate.py` on a clean tree: 48 decisions
  in 1,333 s (27.6 s per decision including the plant and the 9.2 s unload plus
  warm-up), the manifest holds the Ollama version (0.40.22) and the model
  digest, the folder is pruned to the kept files, a re-run is a no-op and the
  aggregated row is finite. A first attempt without `EPLUS_PATH` in the
  environment ended after 120 s with 0 decisions and was still reported as done;
  a cell with far fewer decisions than its window now fails instead.

## Baselines: tuned rule-based, PPO and SAC

- **Reward bug and first results.** The env builder passed its own reward
  parameters, which replaced the registered ones and dropped the energy scale
  (`lambda_energy` 1e-4). Sinergym fell back to 1.0, so energy was weighted
  10,000x too high in all six first trainings. Those policies saturated the
  setpoints (occupied 20 / 26 C), matched the greedy arm (about 188 kWh and 251
  Kelvin-hours per run, against 404 and 33.5 for the default rule-based
  controller) and had a flat episode reward of about -2.3e7. An earlier version
  of this entry blamed the default reward weight; that was wrong. The
  outputs are kept as `results/paper/rl_wrong_reward` and
  `results/paper/baselines_wrong_reward` and are not used. The builders now start
  from the registered parameters and override only the variable names and
  comfort bands; a test checks energy weight 0.5, `lambda_energy` 1e-4 and
  `lambda_temperature` 1.0 on the built env, and each policy's `config.json`
  records the reward parameters it was trained with.
- **Tuned rule-based search.** 108 setpoint combinations per climate and season
  (occupied heating 20/21/22, occupied cooling 23.5/24.5/25.5, unoccupied
  heating 15/17/18.3/20, unoccupied cooling 27/28/29 C) beside the default
  controller, on held-out windows (Feb 11-17 and Aug 11-17, seed 99; test
  windows and seeds are never used). The pick is the lowest energy among
  combinations whose comfort Kelvin-hours do not exceed the default
  controller's, and the default controller's own setpoints compete too, so the
  result is never worse than it on the tuning window. 654 runs. Result in
  `config/tuned_rbc.yaml`:

  | Climate | Winter | Summer (occ heat / occ cool / unocc heat / unocc cool) | Summer kWh (default) | Combos comfortable |
  |---|---|---|---|---|
  | hot | default (0/108) | default (23 / 26 band; none cheaper) | 396.6 | 24/108 |
  | mixed | default (0/108) | 20 / 25.5 / 15 / 27 | 341.7 (392.8) | 72/108 |
  | cool | default (0/108) | 20 / 25.5 / 20 / 27 | 155.7 (375.6) | 66/108 |

  In winter no combination matches the default controller's comfort. In hot
  summer the combinations that match its comfort cost more energy than it does,
  so the default setpoints stay. The earlier 81-combination search had picked a
  hot-summer band that used more energy (429 kWh) than the default; the new
  candidate rule removes that case.
- **RL training.** Stable-baselines3 2.9.2, torch 2.15.0 (CPU, 2 threads),
  MlpPolicy, library defaults, seed 100, one policy per algorithm and climate.
  One agent step is one 60-minute decision held for four 15-minute plant steps,
  rewards summed; an episode is the full year (8,760 agent steps). Budgets: SAC
  300,000 agent steps, PPO 500,000. Observation: 10 features (hour sin/cos,
  weekday, outdoor and mean zone temperature, occupied fraction, previous
  setpoints, last interval kWh, summer flag for 1 June to 30 September); the
  action is the two setpoints, scaled, passed through the same guardrails as every
  other arm. Reward: the plant's linear reward with energy weight 0.5,
  `lambda_energy` 1e-4, `lambda_temperature` 1.0. Training episodes cover the
  whole year, including the test-window days, under different stochastic weather.
  A 1-episode SAC check before the long runs gave -14,861 (mixed), against -2e7
  before the fix.
- **Timings.** SAC 2,207-2,552 s per climate (118-136 agent steps/s), PPO 767-833 s
  (600-652 agent steps/s). The six runs took 3 h 03 min one after the other.
- **Learning.** Episode reward, first to last episode: SAC hot -18.6k to -10.4k,
  mixed -14.9k to -8.7k, cool -17.5k to -10.8k; PPO hot -63.0k to -10.4k, mixed
  -69.0k to -9.8k, cool -81.0k to -11.4k. Plateau change (mean episode reward over
  the episodes covering the last 20% of steps against the 20% before): SAC -0.0012
  / 0.0128 / 0.0064 (hot / mixed / cool), PPO 0.0014 / 0.0069 / 0.0128.
- **Beats greedy.** On the held-out windows (seed 99), by training reward summed
  per window, every policy beats the greedy setback arm in every climate and
  season (for example mixed winter: SAC -271, PPO -295, greedy -4,131; hot summer:
  SAC -140, PPO -144, greedy -953). 12 of 12 comparisons.
- **Gate verdicts (SAC vs default rule-based, test windows, seeds 0-2).** The
  energy clause is not met in any climate: SAC uses 26.2% (hot), 30.4% (mixed)
  and 20.9% (cool) more energy than the default controller. Comfort is better
  than the default's (Kelvin-hours 0.95x, 0.86x, 0.86x). The plateau clause (change
  under 2%) holds in all three climates and, with the added comfort condition
  (at most 1.5x the default's Kelvin-hours), the gate passes in hot, mixed and
  cool on that clause. No retune was run. PPO, not part of the gate: 48.3%, 57.4%
  and 55.2% more energy at 0.96x, 0.86x and 0.90x the Kelvin-hours. This is not a
  trade of energy for comfort: SAC and PPO score below the default controller on
  their own training reward in all 6 climate and season test cells (mean per
  15-minute step: default -0.235, SAC -0.311, PPO -0.345) while using more
  energy. They are library-default, fixed-budget, one-training-seed baselines
  that did not reach the rule-based optimum.
- **Baselines on the test windows.** 108 runs (6 arms x 3 climates x 2 seasons x 3
  seeds), none failed, all at SHA `35669ca`. Mean per run over all climates and
  seasons:

  | Arm | kWh | K.h |
  |---|---|---|
  | default rule-based (RBC5Zone) | 404.1 | 33.5 |
  | tuned rule-based | 357.2 | 33.3 |
  | rule-based (guardrailed) | 306.3 | 83.0 |
  | greedy | 186.8 | 253.0 |
  | PPO | 622.0 | 30.7 |
  | SAC | 510.7 | 29.9 |

  Per climate and season means are in `results/paper/results.csv`
  (study `baselines`). The default root now aggregates cleanly: the tuning, policy
  and wrong-reward folders are skipped.
- **Added after the first test results were seen.** Three changes were made after
  the first (wrong-reward) baselines had been evaluated on the test windows, and
  the second set of policies was trained with them:
  - The summer flag in the observation. The reward's comfort band changes on 1 June
    and 30 September, and without a date or season feature the agent could not tell
    which band applied. It uses the same dates as the reward.
  - The default controller's setpoints as a candidate in the rule-based search,
    and 20.0 C in the unoccupied heating grid. The first search could return a
    band that used more energy than the default (hot summer), which is worse than
    doing nothing; the grid edge was added because 18.3 was the top value and the
    default's unoccupied heating is 20.
  - The gate's plateau clause now also needs comfort at most 1.5x the default's. A
    flat reward at a saturated, uncomfortable policy had passed the plateau
    clause literally in the first results; a plateau only means something if the
    policy it describes is usable.
  No value was taken from test-window numbers, but the decision to make each change
  followed seeing the first test results, so the table above is not blind to them.
- **Deviations and conservative choices.**
  - `src/abms/rl.py` is over the 100-line aim.
  - The tuning grid is the same for both seasons.
  - The retune rule fixed in advance (double the steps at the default learning
    rate, keep the retuned policy as the one of record) was not needed.
  - One test (`test_one_day_fake_run`) was extended for the unload record in the
    events file; its other assertions are unchanged.
  - The RL tests and the policy part of the sweep build test skip when gymnasium is
    missing, because CI installs only the base requirements.
  - The beats-greedy comparison is a one-off script run on the held-out windows; it
    is not part of the repository.

## The 4B model build

2026-12-17. The `qwen3:4b` tag (digest `359d7dd4bcda`) is Qwen3-4B-Thinking-2507:
its GGUF header says so and its Ollama template always opens a `<think>` block,
so `think: false` cannot turn reasoning off. In a native-mode run all 48
decisions were cut off at the 400-token cap while reasoning in plain text. It is
replaced by `qwen3:4b-q4_K_M` (header name "Qwen3 4B"), the original hybrid
model of the same family as `qwen3:8b` and `qwen3:14b`. Sampling, reply schema
and the reply cap are unchanged.

Earlier figures for the echo under plain JSON mode, native mode, latency,
deadlines, throughput, fault runs and outcome shares that name `qwen3:4b` come
from the thinking-only build. They only show that the harness works.

Model check, Ollama 0.40.22, five saved full-size prompts in structured mode and
five native decisions per model (the native runs use the real tool loop, with
tool results taken from saved states), 400-token cap, thinking off where the
model has it:

| Model | Digest | `think: false` in the template | Structured parsed / truncated | Native completed / truncated | Thinking text |
|---|---|---|---|---|---|
| `qwen3:4b-q4_K_M` | `2bfd38a7daaf4b1037efe517ccb73d1a3bbd4822cf89f1a82be1569050a114e0` | appends `/no_think` and an empty think block, on tool turns too | 5 of 5 / 0 | 5 of 5 / 0 | none |
| `qwen2.5:3b-instruct` | `357c53fb659c5076de1d65ccb0b397446227b71a42be9d1603d46168015c9e4b` | not a thinking model | 5 of 5 / 0 | 5 of 5 / 0 | none |
| `phi4-mini` | `78fad5d182a7c33065e153a5f8ba210754207ba9d91973f57dffa7f487363753` | not a thinking model | 5 of 5 / 0 | 0 of 5 / 3 | none |
| `gemma4:e4b` | `eb2177adf7646d15faead94fdad6d3e170dc8015653418a3b7d5d52a6380be5b` | built-in renderer, not visible | 5 of 5 / 0 | 5 of 5 / 0 | none in a thinking field |

- `phi4-mini` writes the tool calls out as text instead of calling them.
- `gemma4:e4b` wrote a long analysis beside the final tool call in 2 of its 5
  native decisions (1,089 and 1,288 characters, 348 and 384 tokens).
- The new 4B under plain `format: json`, without the schema, returned a proper
  decision on 6 of 6 prompts: no input echo.
- `gemma4:e4b` gave valid replies in the earlier five-prompt measurement because
  that replay set `think` false. The config did not, so the sweep ran it with
  thinking on and every reply came back empty.

### Deadline, rates and the latency level near the deadline

2026-12-18, all from `qwen3:4b-q4_K_M` runs at one commit, on AC power.

- **Faults deadline:** 25 s, `ceil(1.5 x 16.36)`, where 16.36 s is the
  per-decision p95 of 428 fault-free benchmark decisions (median 15.15 s).
- **Sustained throughput:** two back-to-back 7-day runs. First run: prefill
  256 tok/s, generation 16.0 tok/s, 15.25 s per decision. Second: 257, 16.0,
  15.28. No slowdown.
- **Platform deadlines unchanged:** 90 s per request and 120 s per handshake
  are more than twice the largest structured p95 seen (21.3 s). Raw cells keep
  400 and 480 s; the slowest raw prompt evaluation was 74.1 s.
- **Mac rates** (wall seconds per decision): 4B 16.5, `gemma4:e4b` 13.1, raw
  70.4.
- **Latency level near the deadline:** the first choice, deadline minus median
  decision time, gave 10 s, an existing level, with 0 of 48 decisions late. The
  second, deadline minus the median time without the injected wait in that run
  (10.9 s), gave 14 s with 39 of 48 late (81%). The target was 20-80%; 14 s is
  closer to 50% than 10 s and is kept. Chosen on the late share only.
- **The transition is narrow.** At 14 s the first 9 decisions were on time and
  all later ones late: decision time settled about 0.1 s over the deadline once
  the prompt history had filled. Late shares near the deadline will depend on
  the run length and machine speed.
- **Model calls are faster when a wait is injected** (about 11 s against 15 s,
  generation 23 against 16 tok/s, same token counts), probably because the
  machine rests between calls. It was not measured directly.
- **The 4B holds its setpoints.** In the 2-day winter run it applied 20/26 C on
  42 of 50 decisions, nights included. So holding the last setpoints after a
  missed deadline can give the same energy and comfort as no fault, and both
  encodings tried chose the same setpoints at every step.

## phi4-mini in the encoding and faults studies

2026-12-19. Added after the pilot, not before it. The encoding and faults
studies were registered with the 4B model alone; phi4-mini was added once the
pilot showed why that was not enough.

- **The 4B finding.** `qwen3:4b-q4_K_M` repeats its current setpoints: 167 of 168
  decisions in the 7-day mixed winter run, and 49 of 49 in each 2-day cell. The
  20/26 C it holds through the day comes from the guardrail's occupied floor;
  with the guardrail off it keeps the reset 12.8/30 C for the whole run. In
  winter its cooling setpoint stays at 26 C, above the 23.5 C comfort ceiling
  but inside the 26 C envelope, so its winter K.h is overheating. The prompt is
  the same for every model and is not changed. Other models do change setpoints
  (own changes, out of 49: gemma4:e4b 13-15, phi4-mini 11-26, qwen2.5 3-12).
- **Why a second model.** With the 4B alone, an encoding or a fault cannot move
  energy or comfort unless it changes what the guardrail or the fallback applies.
  About 84 h of the encoding and faults sweeps would measure a model that does
  not act. The 4B stays in both studies as registered.
- **Selection rule** (fixed from the pilot, ignores energy and comfort): own
  setpoint changes in at least 10% of fault-free pilot decisions in each season,
  100% structured parse, then the lowest p50. phi4-mini: 22% (winter) and 53%
  (summer), p50 10.3 s. gemma4:e4b also qualified but is slower (11.5 s);
  qwen2.5:3b-instruct failed (6% in summer).
- **Deadline.** `ceil(1.5 x 11.3) = 17 s`: 11.3 s is the per-decision p95 of 98
  warm fault-free phi4-mini decisions (two 2-day cells, `pilot/quick`). The 4B
  keeps 25 s. Deadlines and near-deadline latencies are per model in the matrix;
  the sweep gives each cell its own model's deadline, in the run and in the
  dry-run waits.
- **Near-deadline latency.** `round(17 - 10.3)`, 10.3 s being the median
  fault-free decision time: L = 7 s. The 4B keeps 14 s.
- **Late share at L = 7** (fallback on, mixed winter, seed 0, 2 days): 20 of 48
  decisions fell back for lateness (42%), inside 20-80%, so the first rule step
  stands and L was not moved. The same level with the fallback off: 39 of 48
  (81%) had no decision by the deadline.
- **Pilot cells** (phi4-mini, mixed winter, 2 days): 

  | cell | kWh | K.h | decisions late | own changes |
  |---|---|---|---|---|
  | latency 7 s, fallback on | 189.0 | 23.8 | 20 / 48 | 28% |
  | latency 7 s, fallback off | 178.7 | 53.4 | 39 / 48 | 100% |
  | latency 30 s, fallback on | 260.4 | 20.3 | 48 / 48 | 15% |
  | toon, precision 1 | 212.9 | 13.5 | 0 / 48 | 64% |

  A single seed and window each: they check the setup, not effects.
- **Counts.** Encoding 2 x 8 x 6 x 72 = 6,912 decisions (96 runs); faults
  2 x 21 x 6 x 72 = 18,144 (252 runs). The fault-free reference rows are derived
  for every model of the two studies from its benchmark mixed runs.

## Sweep rates, projected finish and the second platform

Measured 2026-12-25. Times are estimates from median rates and can move.

- **Mac**, seconds per decision (median of the finished 7-day `benchmark` cells
  in `runs.csv`): qwen2.5:3b-instruct 13.2, qwen3:4b-q4_K_M 18.0, phi4-mini
  12.6, gemma4:e4b 15.1.
- **GPU machine** (2 x H100 NVL), seconds per decision (median of the 2-day
  quick cells, model load excluded): llama3.1:8b 1.13, qwen3:8b 1.21,
  qwen3:14b 1.66.
- **Mac finish.** `--scope core`: 376 of 454 cells done, about 61 h left, so
  about 2026-12-28. `--scope full` adds 234 cells and about 112 h after that,
  so about 2027-01-02.
- **GPU finish.** `--scope core` is 84 cells, about 6 h on one GPU and 3 h on
  two. `--scope full` adds 156 cells, about 9 h on one GPU and 4 h on two. Both
  fit in the day the run starts.
- **Cross-platform plant check.** RBC5Zone, mixed winter, seed 0 gives
  621.9928086306423 kWh on the GPU machine's CPU and on the Mac.
- **Kernel cache.** The GPU image switches the CUDA kernel cache off, so every
  model load compiled the kernels again and the first request took over a
  minute. `gpu_setup.sh` turns the cache on for the Ollama servers.
