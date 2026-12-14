"""Collect finished run folders into one results CSV, one row per run.

Usage: python scripts/paper/aggregate.py [--root results/paper] [--quick] [--out FILE] [--allow-fake]

Fails on duplicate cell ids, on mixed git SHAs inside one study, on a summary
without a manifest, and on any run made with the fake model (unless --allow-fake,
which the quick end-to-end test uses).
"""

import argparse
import csv
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
CELL_KEYS = ("cell_id", "study", "plant", "climate", "season", "arm", "subject", "seed", "days", "platform")
META_KEYS = ("git_sha", "dirty", "host_class", "started", "ended", "wall_s", "python", "energyplus", "sinergym", "ollama")


def flatten(obj, prefix="") -> dict:
    """Nested dicts become a_b columns; lists become JSON text."""
    flat = {}
    for key, value in obj.items():
        name = f"{prefix}{key}"
        if isinstance(value, dict):
            flat.update(flatten(value, f"{name}_"))
        elif isinstance(value, (list, tuple)):
            flat[name] = json.dumps(value)
        else:
            flat[name] = value
    return flat


def collect(root: Path, allow_fake: bool = False) -> list:
    rows, seen, shas = [], {}, {}
    for summary_path in sorted(root.rglob("summary.json")):
        rel = summary_path.relative_to(root)
        if rel.parts[0] == "quick" and root.name != "quick":
            continue
        manifest_path = summary_path.with_name("manifest.json")
        if not manifest_path.exists():
            raise SystemExit(f"{rel.parent}: summary.json without manifest.json")
        summary, manifest = json.loads(summary_path.read_text()), json.loads(manifest_path.read_text())
        cell = manifest["cell"]
        row = {"cell_id": manifest["cell_id"], **{k: cell.get(k) for k in CELL_KEYS[1:]}}
        row["subject"] = cell["subject"]
        if (summary.get("decisions") or {}).get("fake_run") and not allow_fake:
            raise SystemExit(f"{row['cell_id']}: made with the fake model; refusing to aggregate it")
        if row["cell_id"] in seen:
            raise SystemExit(f"duplicate cell id {row['cell_id']}: {seen[row['cell_id']]} and {rel.parent}")
        seen[row["cell_id"]] = rel.parent
        shas.setdefault(row["study"], {}).setdefault(manifest["git_sha"], []).append(row["cell_id"])
        row.update({k: manifest.get(k) for k in META_KEYS})
        row.update(flatten(summary))
        rows.append(row)
    for study, by_sha in shas.items():
        if len(by_sha) > 1:
            raise SystemExit(f"{study}: runs from {len(by_sha)} git SHAs ({', '.join(s[:8] for s in by_sha)}); re-run or split the study")
    return rows


def write_csv(rows: list, out: Path) -> None:
    columns = list(dict.fromkeys(k for r in rows for k in r))
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="") as f:
        w = csv.DictWriter(f, columns)
        w.writeheader()
        w.writerows(rows)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--root", default=str(REPO_ROOT / "results" / "paper"))
    p.add_argument("--quick", action="store_true", help="read <root>/quick instead")
    p.add_argument("--out", help="default <root>/results.csv")
    p.add_argument("--allow-fake", action="store_true")
    args = p.parse_args(argv)
    root = Path(args.root) / ("quick" if args.quick else "")
    rows = collect(root, args.allow_fake)
    out = Path(args.out) if args.out else root / "results.csv"
    write_csv(rows, out)
    print(f"{len(rows)} runs -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
