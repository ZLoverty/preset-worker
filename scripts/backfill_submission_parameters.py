"""Run Submission important-parameter analysis/backfill from the repository root."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from preset_worker.backfill_submission_parameters import main  # noqa: E402


if __name__ == "__main__":
    raise SystemExit(main())
