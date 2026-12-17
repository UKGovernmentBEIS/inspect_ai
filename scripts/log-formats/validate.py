"""Check `convert_fixtures.py` output with EEE's and Harbor's validators.

Usage: python scripts/log-formats/validate.py <output-dir>

Runs in a venv with the pinned validators (requirements.txt here), not in
Inspect's environment.
"""

import subprocess
import sys
from pathlib import Path


def main(output_dir: Path) -> None:
    eee = sorted(
        str(p)
        for p in (output_dir / "eee").rglob("*")
        if p.suffix in (".json", ".jsonl")
    )
    trajectories = sorted(
        str(p)
        for p in (output_dir / "atif").rglob("*.json")
        if p.parent.name != "images"
    )
    if not eee or not trajectories:
        sys.exit(f"No converted files under {output_dir}")

    failed = subprocess.run(["every_eval_ever", "validate", *eee]).returncode != 0
    for trajectory in trajectories:
        result = subprocess.run(
            [sys.executable, "-m", "harbor.utils.trajectory_validator", trajectory]
        )
        failed = failed or result.returncode != 0
    print(f"Checked {len(eee)} EEE files and {len(trajectories)} ATIF trajectories.")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main(Path(sys.argv[1]))
