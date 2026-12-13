"""Setpoint clamping. Every controller decision passes through here before
it reaches an actuator, and every clamp is logged with a reason.
"""

from dataclasses import dataclass, field

HEATING_MIN_C = 12.0
HEATING_MAX_C = 23.0
COOLING_MIN_C = 22.0
COOLING_MAX_C = 32.0
MIN_DEADBAND_C = 1.0
MAX_STEP_C = 3.0

# Applied last, and overrides everything above it.
OCCUPIED_HEAT_FLOOR_C = 20.0
OCCUPIED_COOL_CEILING_C = 26.0


@dataclass(frozen=True)
class Limits:
    """The guardrail constants, bundled so a plant can bring its own."""

    heating_min_c: float
    heating_max_c: float
    cooling_min_c: float
    cooling_max_c: float
    min_deadband_c: float
    max_step_c: float
    occupied_heat_floor_c: float
    occupied_cool_ceiling_c: float


DEFAULT_LIMITS = Limits(
    HEATING_MIN_C,
    HEATING_MAX_C,
    COOLING_MIN_C,
    COOLING_MAX_C,
    MIN_DEADBAND_C,
    MAX_STEP_C,
    OCCUPIED_HEAT_FLOOR_C,
    OCCUPIED_COOL_CEILING_C,
)

# Bounds are the 5zone action space; the other fields match the native model.
SINERGYM_5ZONE_LIMITS = Limits(
    heating_min_c=12.0,
    heating_max_c=23.25,
    cooling_min_c=23.25,
    cooling_max_c=30.0,
    min_deadband_c=MIN_DEADBAND_C,
    max_step_c=MAX_STEP_C,
    occupied_heat_floor_c=OCCUPIED_HEAT_FLOOR_C,
    occupied_cool_ceiling_c=OCCUPIED_COOL_CEILING_C,
)


@dataclass
class GuardrailResult:
    heating_c: float
    cooling_c: float
    notes: list = field(default_factory=list)
    # Parallel to notes: bounds, max_step, deadband, occupied_floor or occupied_ceiling.
    rule_ids: list = field(default_factory=list)

    @property
    def clamped(self) -> bool:
        return bool(self.notes)


def validate(
    requested_heating_c: float,
    requested_cooling_c: float,
    *,
    prev_heating_c: float,
    prev_cooling_c: float,
    occupied: bool,
    limits: Limits = DEFAULT_LIMITS,
) -> GuardrailResult:
    """Clamp a requested decision.

    prev_*_c are the last applied setpoints, used by the max-step rule.
    Returns the values to write plus one note per clamp; an empty note
    list means the request passed through untouched.
    """
    notes = []
    rule_ids = []

    def note(rule_id: str, text: str) -> None:
        rule_ids.append(rule_id)
        notes.append(text)

    heating_c = requested_heating_c
    cooling_c = requested_cooling_c
    step = limits.max_step_c

    bounded = min(max(heating_c, limits.heating_min_c), limits.heating_max_c)
    if bounded != heating_c:
        note("bounds", f"heating clamped to bounds [{limits.heating_min_c}, {limits.heating_max_c}]: {heating_c} -> {bounded}")
    heating_c = bounded

    bounded = min(max(cooling_c, limits.cooling_min_c), limits.cooling_max_c)
    if bounded != cooling_c:
        note("bounds", f"cooling clamped to bounds [{limits.cooling_min_c}, {limits.cooling_max_c}]: {cooling_c} -> {bounded}")
    cooling_c = bounded

    if abs(heating_c - prev_heating_c) > step:
        stepped = prev_heating_c + max(-step, min(step, heating_c - prev_heating_c))
        note("max_step", f"heating step limited to {step}C/decision: {heating_c} -> {stepped}")
        heating_c = stepped

    if abs(cooling_c - prev_cooling_c) > step:
        stepped = prev_cooling_c + max(-step, min(step, cooling_c - prev_cooling_c))
        note("max_step", f"cooling step limited to {step}C/decision: {cooling_c} -> {stepped}")
        cooling_c = stepped

    if cooling_c - heating_c < limits.min_deadband_c:
        adjusted = min(heating_c + limits.min_deadband_c, limits.cooling_max_c)
        note("deadband", f"deadband enforced (heating {heating_c} + {limits.min_deadband_c}C): cooling {cooling_c} -> {adjusted}")
        cooling_c = adjusted

    if occupied:
        if heating_c < limits.occupied_heat_floor_c:
            note("occupied_floor", f"occupied comfort floor: heating {heating_c} -> {limits.occupied_heat_floor_c}")
            heating_c = limits.occupied_heat_floor_c
        if cooling_c > limits.occupied_cool_ceiling_c:
            note("occupied_ceiling", f"occupied comfort ceiling: cooling {cooling_c} -> {limits.occupied_cool_ceiling_c}")
            cooling_c = limits.occupied_cool_ceiling_c

    return GuardrailResult(heating_c=heating_c, cooling_c=cooling_c, notes=notes, rule_ids=rule_ids)
