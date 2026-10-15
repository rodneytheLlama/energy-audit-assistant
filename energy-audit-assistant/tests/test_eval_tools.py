"""The reader-study analysis is checked on made-up ratings with known answers (no real study data)."""
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def test_reader_analysis_selftest():
    r = subprocess.run([sys.executable, str(ROOT / "eval" / "analyse_ratings.py"), "--selftest"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "selftest passed" in r.stdout
