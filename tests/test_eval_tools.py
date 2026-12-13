"""The reader-study analysis is checked on made-up ratings with known answers (no real study data)."""
import subprocess
import sys
from pathlib import Path

from eval.run_hallucination_eval import select_held_out_days

# ROOT = the project folder (two levels up from this file), so the test can find eval/analyse_ratings.py.
ROOT = Path(__file__).resolve().parent.parent


def test_select_held_out_days_uses_latest_requested_days():
    days = [f"2026-10-{day:02d}" for day in range(1, 31)]

    assert select_held_out_days(days, 1) == ["2026-10-30"]
    assert select_held_out_days(days, 3) == days[-3:]


def test_select_held_out_days_rejects_counts_outside_holdout():
    import pytest

    with pytest.raises(ValueError, match="between 1 and 30"):
        select_held_out_days(["2026-10-30"], 31)


# Runs the reader-study script in its built-in self-test mode: it analyses made-up ratings whose right answers are known,
# and must print 'selftest passed'. This proves the statistics code works before any real reader data exists.
def test_reader_analysis_selftest():
    r = subprocess.run([sys.executable, str(ROOT / "eval" / "analyse_ratings.py"), "--selftest"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "selftest passed" in r.stdout
