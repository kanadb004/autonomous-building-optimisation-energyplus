"""Run one Sinergym week with a named controller and print its energy and peak.

Usage: ENERGYPLUS_DIR=$EPLUS_PATH PYTHONPATH=src:$EPLUS_PATH \
       python scripts/paper/run_plant_week.py {rbc5zone,rulebased,greedy} CLIMATE SEASON OUT_DIR [SEED]
"""

import csv
import json
import sys
from pathlib import Path

from abms import config, orchestrator
from abms.controllers.rbc5zone import RBC5ZoneController
from abms import guardrails
from abms.controllers.rulebased import GreedySetbackController, RuleBasedController
from abms.sinergym_plant import runperiod_for_window

STEP_H = 0.25


def main(argv) -> int:
    which, climate, season, out = argv[1:5]
    seed = int(argv[5]) if len(argv) > 5 else 0
    paper = config.load()["paper"]
    controller = {
        "rbc5zone": RBC5ZoneController,
        "rulebased": RuleBasedController,
        "greedy": lambda: GreedySetbackController(guardrails.SINERGYM_5ZONE_LIMITS),
    }[which]()
    run_dir = orchestrator.run_single(
        which,
        Path(out),
        f"{which}_{climate}_{season}_s{seed}",
        plant="sinergym",
        controller=controller,
        decision_interval_minutes=paper["decision_interval_minutes"],
        env_id=paper["climates"][climate],
        seed=seed,
        runperiod=runperiod_for_window(paper["windows"][season]),
    )
    with open(run_dir / "telemetry.csv") as f:
        kwh = [float(r["hvac_electricity_interval_kwh"]) for r in csv.DictReader(f)]
    result = {
        "controller": which, "climate": climate, "season": season, "seed": seed,
        "rows": len(kwh), "total_kwh": sum(kwh), "peak_kw": max(kwh) / STEP_H,
    }
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
