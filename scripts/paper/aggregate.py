"""Collect finished run folders into one results CSV, one row per run.

Usage: python scripts/paper/aggregate.py [--root results/paper] [--quick] [--out FILE] [--allow-fake]

Fails on duplicate cell ids, on mixed git SHAs inside one study (unless each extra
SHA is listed in accepted_shas in config/experiments.yaml), on a summary without a
manifest, and on any run made with the fake model (unless --allow-fake, which the
quick end-to-end test uses).

The default-prompt reference for the encoding and faults studies is not run again:
for every model of those studies it is derived from the benchmark's mixed runs of
that model over their first 3 days and marked derived.
"""

import argparse
import csv
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT / "src"))

import yaml  # noqa: E402

from abms import config, metrics  # noqa: E402

# Search runs, trained policies and pilot runs live beside the studies but are not
# part of them.
SKIP_DIRS = ("tune", "rl", "rl_smoke", "pilot")
REFERENCE_DAYS = 3
REFERENCE_STUDIES = ("encoding", "faults")
CELL_KEYS = ("cell_id", "study", "plant", "climate", "season", "arm", "subject", "seed", "days", "platform")
META_KEYS = ("git_sha", "dirty", "host_class", "started", "ended", "wall_s", "python", "energyplus", "sinergym", "ollama",
             "prefill_tokens_per_s", "generation_tokens_per_s", "power_source", "low_power_mode")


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


def accepted_shas(path=REPO_ROOT / "config" / "experiments.yaml") -> set:
    return {e["sha"] for e in (yaml.safe_load(Path(path).read_text()).get("accepted_shas") or [])}


def reference_studies(subject: str, matrix: dict) -> list:
    """The reference studies whose core models include this model."""
    return [s for s in REFERENCE_STUDIES if subject in matrix["studies"][s]["models"]["core"]]


def reference_rows(row: dict, run_dir: Path, studies) -> list:
    """The default-prompt cell for each of the given studies, from a benchmark
    run summarised over its first REFERENCE_DAYS days."""
    paper = config.load()["paper"]
    summary = metrics.paper_summary(
        run_dir, paper["comfort_bands"], paper["peak_demand_kw_threshold_by_climate"][row["climate"]], window_days=REFERENCE_DAYS
    )
    out = []
    for study in studies:
        ref = {**row, "study": study, "arm": "default_reference", "days": REFERENCE_DAYS, "derived": True, "derived_from": row["cell_id"]}
        ref["cell_id"] = f"{study}/{row['cell_id'].split('/', 1)[1].replace('/full/', '/default_reference/')}"
        ref.update(flatten(summary))
        out.append(ref)
    return out


def collect(root: Path, allow_fake: bool = False, accepted=None) -> list:
    accepted = accepted_shas() if accepted is None else accepted
    rows, seen, shas, dirs = [], {}, {}, {}
    for summary_path in sorted(root.rglob("summary.json")):
        rel = summary_path.relative_to(root)
        if rel.parts[0] == "quick" and root.name != "quick":
            continue
        if rel.parts[0] in SKIP_DIRS or rel.parts[0].endswith("_wrong_reward"):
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
        row["derived"] = False
        rows.append(row)
        dirs[row["cell_id"]] = summary_path.parent
    for study, by_sha in shas.items():
        main = max(by_sha, key=lambda sha: len(by_sha[sha]))
        unlisted = [sha for sha in by_sha if sha != main and sha not in accepted]
        if unlisted:
            raise SystemExit(f"{study}: runs from git SHAs {', '.join(x[:8] for x in unlisted)} besides {main[:8]} "
                             "that are not in accepted_shas; re-run those cells or list the SHA with its tag")
    matrix = yaml.safe_load((REPO_ROOT / "config" / "experiments.yaml").read_text())
    for row in [r for r in rows if r["study"] == "benchmark" and r["climate"] == "mixed" and r["arm"] == "full"]:
        studies = reference_studies(row["subject"], matrix)
        if studies:
            rows.extend(reference_rows(row, dirs[row["cell_id"]], studies))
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
