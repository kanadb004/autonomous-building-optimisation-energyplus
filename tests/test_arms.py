import json

import numpy as np

from abms import guardrails
from abms.controllers.mcp_bridge import MCPBridgeController
from abms.controllers.rulebased import GreedySetbackController, HoldLastController, RuleBasedController
from abms.decision_handshake import DecisionHandshake
from abms.metrics import decision_metrics, decision_outcome, is_autonomous
from abms.sinergym_plant import SinergymRunner
from abms.telemetry import ZONE_NAMES

LIMITS = guardrails.SINERGYM_5ZONE_LIMITS


class Stub:
    name = "stub"
    actuates = True

    def __init__(self, decision, bypass):
        self.decision = decision
        self.bypass_guardrails = bypass
        self.last_reasoning = None
        self.last_source = "client"

    def decide(self, snapshot):
        return self.decision


def record(ts="1991-01-14T08:00:00"):
    r = {"timestamp": ts, "heating_setpoint_c": 20.0, "cooling_setpoint_c": 24.0}
    for z in ZONE_NAMES:
        r[f"zone_occupant_count_{z}"] = 1.0
    return r


def decide_once(tmp_path, decision, bypass):
    runner = SinergymRunner(
        env_id="x", seed=0, runperiod=(14, 1, 1991, 20, 1, 1991), output_dir=tmp_path, run_id="t",
        controller=Stub(decision, bypass), decision_interval_minutes=60, limits=LIMITS,
    )
    runner._action_bounds = (np.array([12.0, 23.25]), np.array([23.25, 30.0]))
    runner._applied_heating_c, runner._applied_cooling_c = 20.0, 24.0
    runner._maybe_decide(None, __import__("datetime").datetime(1991, 1, 14, 8), record())
    runner._decision_log_file.close()
    return json.loads((tmp_path / "decisions.jsonl").read_text().splitlines()[0])


def test_no_guardrail_writes_request_and_logs_shadow_rules(tmp_path):
    d = decide_once(tmp_path, (12.0, 30.0), bypass=True)
    assert d["applied"] == {"heating_c": 12.0, "cooling_c": 30.0}
    assert d["rule_ids"] == [] and d["guardrail_notes"] == []
    assert "max_step" in d["shadow_rule_ids"] and "occupied_floor" in d["shadow_rule_ids"]
    assert len(d["shadow_notes"]) == len(d["shadow_rule_ids"])
    assert d["plant_clip"] is False


def test_request_outside_the_plant_range_is_flagged_as_plant_clip(tmp_path):
    d = decide_once(tmp_path, (26.0, 24.0), bypass=True)
    assert d["applied"]["heating_c"] == 26.0 and d["plant_clip"] is True


def test_guardrail_arm_has_no_shadow_fields(tmp_path):
    d = decide_once(tmp_path, (12.0, 30.0), bypass=False)
    assert "shadow_rule_ids" not in d and "plant_clip" not in d
    assert d["rule_ids"]


def test_clean_request_has_empty_shadow(tmp_path):
    d = decide_once(tmp_path, (21.0, 24.0), bypass=True)
    assert d["shadow_rule_ids"] == [] and d["plant_clip"] is False


def event(**kw):
    e = {"sim_datetime": "1991-01-14T08:00:00", "model": "m", "source": "llm", "latency_s": 1.0, "llm_calls": 1,
         "calls": [], "repair_used": False, "parse_error": None, "native_error_kind": None, "truncated": False,
         "usage": {"prompt_eval_count": 1, "eval_count": 1}, "schema_rejected": False, "write_accepted": True,
         "late": False, "think_chars": 0, "ctx_overflow": False}
    e.update(kw)
    return e


def entry(**kw):
    d = {"timestamp": "1991-01-14T08:00:00", "decision_source": "client", "rule_ids": [], "occupied": True,
         "decision_interval_min": 60, "applied": {"heating_c": 21, "cooling_c": 24}, "guardrail_notes": []}
    d.update(kw)
    return d


def test_shadow_rule_lands_in_guardrail_modified_under_shadow_only():
    d = entry(shadow_rule_ids=["bounds"])
    assert decision_outcome(d, event(), shadow=True) == "guardrail_modified"
    assert decision_outcome(d, event()) == "autonomous"
    assert not is_autonomous(d, event(), shadow=True)
    clean = entry(shadow_rule_ids=[])
    assert decision_outcome(clean, event(), shadow=True) == "autonomous"


def test_plant_clip_is_never_autonomous():
    d = entry(shadow_rule_ids=[], plant_clip=True)
    assert not is_autonomous(d, event(), shadow=True)
    assert decision_outcome(d, event(), shadow=True) == "guardrail_modified"


def test_decision_metrics_uses_shadow_rules_in_the_no_guardrail_arm(tmp_path):
    rows = [(entry(shadow_rule_ids=["bounds"]), event()), (entry(shadow_rule_ids=[]), event())]
    rows = [({**d, "timestamp": f"1991-01-14T0{i}:00:00"}, {**e, "sim_datetime": f"1991-01-14T0{i}:00:00"})
            for i, (d, e) in enumerate(rows)]
    (tmp_path / "decisions.jsonl").write_text("".join(json.dumps(d) + "\n" for d, _ in rows))
    (tmp_path / "agent_events.jsonl").write_text("".join(json.dumps(e) + "\n" for _, e in rows))
    m = decision_metrics(tmp_path, 60)
    assert m["outcome_guardrail_modified_pct"] == 50.0 and m["outcome_autonomous_pct"] == 50.0
    assert m["shadow_autonomy_rate_pct"] == 50.0


def test_hold_last_and_fallback_outcome():
    assert HoldLastController().decide({"occupied": True}) is None
    held = entry(decision_source="deadline_fallback")
    assert decision_outcome(held, None) == "fallback"
    assert decision_outcome(entry(), event(source="fallback-malformed-output")) == "fallback"
    assert not is_autonomous(held, event())


def test_bridge_flags():
    h = DecisionHandshake(timeout_s=1)
    assert MCPBridgeController(h, RuleBasedController()).bypass_guardrails is False
    assert MCPBridgeController(h, HoldLastController(), bypass_guardrails=True).bypass_guardrails is True


def test_handshake_deadline_with_hold_last_returns_none():
    h = DecisionHandshake(timeout_s=0.05)
    bridge = MCPBridgeController(h, HoldLastController())
    assert bridge.decide({"occupied": True}) is None
    assert bridge.last_source == "deadline_fallback"


def test_greedy_is_deepest_setback_and_guardrail_does_the_rest():
    c = GreedySetbackController(LIMITS)
    assert c.decide({"occupied": True}) == (LIMITS.heating_min_c, LIMITS.cooling_max_c)
    r = guardrails.validate(*c.decide({}), prev_heating_c=21.0, prev_cooling_c=24.0, occupied=True, limits=LIMITS)
    assert r.heating_c >= LIMITS.occupied_heat_floor_c and r.rule_ids
