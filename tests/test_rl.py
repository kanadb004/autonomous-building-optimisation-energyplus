"""RL helpers on a stub env: features, the guardrailed action-repeat wrapper
and the policy controller. No EnergyPlus, no training."""

import numpy as np
import pytest

gym = pytest.importorskip("gymnasium")  # paper-only dependency, not in the CI image

from abms import guardrails, rl  # noqa: E402
from abms.telemetry import ZONE_NAMES

LIMITS = guardrails.SINERGYM_5ZONE_LIMITS
NAMES = ["outdoor_temperature", "heating_setpoint", "cooling_setpoint", "total_electricity_HVAC",
         *[f"temp_z{i}" for i in range(1, 6)], *[f"occ_z{i}" for i in range(1, 6)]]


def record(occupants=0, **over):
    rec = {"timestamp": "1991-01-15T06:15:00", "outdoor_temp_c": 5.0, "heating_setpoint_c": 20.0,
           "cooling_setpoint_c": 25.0, "hvac_electricity_interval_kwh": 0.8}
    rec.update({f"zone_temp_c_{z}": 21.0 for z in ZONE_NAMES})
    rec.update({f"zone_occupant_count_{z}": float(occupants) for z in ZONE_NAMES})
    rec.update(over)
    return rec


class StubEnv(gym.Env):
    observation_variables = NAMES

    def __init__(self, occupants=0.0, reset_setpoints=(12.8, 40.0)):
        self.action_space = gym.spaces.Box(rl.LOW, rl.HIGH, (2,), np.float32)
        self.observation_space = gym.spaces.Box(-np.inf, np.inf, (len(NAMES),), np.float32)
        self.occupants, self.setpoints, self.applied = occupants, reset_setpoints, []

    def _obs(self):
        return np.array([5.0, *self.setpoints, 3.6e6 * 0.5, *[21.0] * 5, *[self.occupants] * 5], dtype=np.float32)

    def reset(self, **kwargs):
        return self._obs(), {}

    def step(self, action):
        self.applied.append(np.array(action))
        self.setpoints = tuple(action)
        return self._obs(), -1.5, False, False, {}


def test_features_are_finite_with_a_fixed_length():
    vec = rl.features(record(occupants=3))
    assert vec.shape == (rl.N_FEATURES,) and vec.dtype == np.float32 and np.isfinite(vec).all()
    assert vec[2] == 1.0 and vec[5] == 1.0  # a Tuesday, all zones occupied
    assert np.isclose(vec[0], 1.0, atol=0.05)  # 06:15 is near the sine peak
    assert rl.features(record(timestamp="1991-01-19T12:00:00"))[2] == 0.0


def test_summer_flag_follows_the_reward_dates():
    flags = {m: rl.features(record(timestamp=f"1991-{m:02d}-15T12:00:00"))[-1] for m in range(1, 13)}
    assert [m for m, f in flags.items() if f == 1.0] == [6, 7, 8, 9]
    assert rl.features(record(timestamp="1991-05-31T23:00:00"))[-1] == 0.0
    assert rl.features(record(timestamp="1991-06-01T00:00:00"))[-1] == 1.0
    assert rl.features(record(timestamp="1991-09-30T23:00:00"))[-1] == 1.0
    assert rl.features(record(timestamp="1991-10-01T00:00:00"))[-1] == 0.0


def test_features_survive_out_of_range_reset_setpoints():
    assert np.isfinite(rl.features(record(heating_setpoint_c=12.8, cooling_setpoint_c=40.0))).all()


def test_to_setpoints_stays_inside_the_limits():
    assert rl.to_setpoints([-1, -1]) == (LIMITS.heating_min_c, LIMITS.cooling_min_c)
    assert rl.to_setpoints([1, 1]) == (LIMITS.heating_max_c, LIMITS.cooling_max_c)
    assert rl.to_setpoints([50, -50]) == (LIMITS.heating_max_c, LIMITS.cooling_min_c)


def test_wrapper_repeats_the_action_and_sums_the_reward():
    env = rl.GuardrailActionWrapper(StubEnv())
    obs, _ = env.reset()
    assert obs.shape == (rl.N_FEATURES,)
    obs, reward, terminated, truncated, _ = env.step(np.array([0.0, 0.0], dtype=np.float32))
    assert len(env.env.applied) == rl.REPEAT and reward == -1.5 * rl.REPEAT
    assert all(np.array_equal(a, env.env.applied[0]) for a in env.env.applied)
    assert obs.shape == (rl.N_FEATURES,) and not terminated and not truncated


def test_wrapper_clamps_with_the_guardrail_rules():
    env = rl.GuardrailActionWrapper(StubEnv(occupants=2.0))
    env.reset()
    env.step(np.array([-1.0, 1.0], dtype=np.float32))  # asks for the deepest setback while occupied
    heating, cooling = env.env.applied[0]
    assert heating >= LIMITS.occupied_heat_floor_c and cooling <= LIMITS.occupied_cool_ceiling_c
    start = (min(max(12.8, LIMITS.heating_min_c), LIMITS.heating_max_c), min(max(40.0, LIMITS.cooling_min_c), LIMITS.cooling_max_c))
    assert abs(cooling - start[1]) <= LIMITS.max_step_c + 1e-6 or cooling == LIMITS.occupied_cool_ceiling_c


def test_wrapper_matches_the_runner_rule_on_unoccupied_steps():
    env = rl.GuardrailActionWrapper(StubEnv(occupants=0.0, reset_setpoints=(20.0, 25.0)))
    env.reset()
    env.step(np.array([-1.0, 1.0], dtype=np.float32))
    heating, cooling = env.env.applied[0]
    assert np.isclose(heating, 20.0 - LIMITS.max_step_c) and np.isclose(cooling, 25.0 + LIMITS.max_step_c)


class DummyModel:
    def predict(self, obs, deterministic=True):
        assert obs.shape == (rl.N_FEATURES,) and deterministic
        return np.array([0.0, 0.0], dtype=np.float32), None


def test_policy_controller_returns_two_floats():
    heating, cooling = rl.PolicyController(model=DummyModel()).decide(dict(record(), occupied=False))
    assert isinstance(heating, float) and isinstance(cooling, float)
    assert LIMITS.heating_min_c < heating < LIMITS.heating_max_c and LIMITS.cooling_min_c < cooling < LIMITS.cooling_max_c


def test_saved_policy_loads_through_its_config(tmp_path):
    import json

    PPO = pytest.importorskip("stable_baselines3").PPO
    env = rl.GuardrailActionWrapper(StubEnv())
    PPO("MlpPolicy", env, n_steps=16, batch_size=16, device="cpu", seed=1).learn(16)
    PPO("MlpPolicy", env, n_steps=16, batch_size=16, device="cpu", seed=1).save(str(tmp_path / "model"))
    (tmp_path / "config.json").write_text(json.dumps({"algo": "ppo"}))
    controller = rl.PolicyController(tmp_path / "model.zip")
    assert controller.name == "ppo"
    heating, cooling = controller.decide(dict(record(), occupied=False))
    assert isinstance(heating, float) and isinstance(cooling, float)
