"""Text encodings of the telemetry payload shown to the model.

encode() is a pure function of (payload, encoding, precision), so the same
state always gives the same prompt text. raw is json_pretty; it differs only
in the history the caller passes (15-minute rows instead of hourly means).
"""

import json

ENCODINGS = ("json_pretty", "json_compact", "markdown", "toon", "raw")


def _round(obj, precision):
    if isinstance(obj, float):
        return round(obj, precision)
    if isinstance(obj, dict):
        return {k: _round(v, precision) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_round(v, precision) for v in obj]
    return obj


def _scalar(v) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def _is_table(v) -> bool:
    return bool(v) and isinstance(v, list) and all(isinstance(r, dict) for r in v) and all(
        list(r) == list(v[0]) and not any(isinstance(x, (dict, list)) for x in r.values()) for r in v
    )


def _markdown(obj, level: int = 2, name: str = "") -> list:
    out = []
    if name:
        out += ["#" * level + " " + name, ""]
    for k, v in obj.items():
        if _is_table(v):
            out += [f"{'#' * (level + 1)} {k}", "", "| " + " | ".join(v[0]) + " |", "|" + "---|" * len(v[0])]
            out += ["| " + " | ".join(_scalar(x) for x in r.values()) + " |" for r in v] + [""]
        elif isinstance(v, dict) and any(isinstance(x, (dict, list)) for x in v.values()):
            out += _markdown(v, level + 1, k)
        elif isinstance(v, dict):
            out += [f"{'#' * (level + 1)} {k}", ""] + [f"- {a}: {_scalar(b)}" for a, b in v.items()] + [""]
        elif isinstance(v, list):
            out.append(f"- {k}: " + ", ".join(_scalar(x) if not isinstance(x, (dict, list)) else json.dumps(x) for x in v))
        else:
            out.append(f"- {k}: {_scalar(v)}")
    return out


def _toon(obj, indent: int = 0) -> list:
    pad = "  " * indent
    out = []
    for k, v in obj.items():
        if _is_table(v):
            out.append(f"{pad}{k}[{len(v)}]{{{','.join(v[0])}}}:")
            out += [f"{pad}  " + ",".join(_scalar(x) for x in r.values()) for r in v]
        elif isinstance(v, dict):
            out.append(f"{pad}{k}:")
            out += _toon(v, indent + 1)
        elif isinstance(v, list):
            out.append(f"{pad}{k}[{len(v)}]: " + ",".join(_scalar(x) if not isinstance(x, (dict, list)) else json.dumps(x) for x in v))
        else:
            out.append(f"{pad}{k}: {_scalar(v)}")
    return out


def encode(payload: dict, encoding: str = "json_pretty", precision: int | None = None) -> str:
    if encoding not in ENCODINGS:
        raise ValueError(f"unknown encoding {encoding!r}; choose from {ENCODINGS}")
    if precision is not None:
        payload = _round(payload, precision)
    if encoding == "json_compact":
        return json.dumps(payload, separators=(",", ":"))
    if encoding == "markdown":
        return "\n".join(_markdown(payload)).strip()
    if encoding == "toon":
        return "\n".join(_toon(payload))
    return json.dumps(payload, indent=2)
