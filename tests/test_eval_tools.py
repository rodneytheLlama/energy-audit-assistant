"""The reader-study analysis is checked on made-up ratings with known answers (no real study data)."""
import subprocess
import sys
from pathlib import Path

# ROOT = the project folder (two levels up from this file), so the test can find eval/analyse_ratings.py.
ROOT = Path(__file__).resolve().parent.parent


# Runs the reader-study script in its built-in self-test mode: it analyses made-up ratings whose right answers are known,
# and must print 'selftest passed'. This proves the statistics code works before any real reader data exists.
def test_reader_analysis_selftest():
    r = subprocess.run([sys.executable, str(ROOT / "eval" / "analyse_ratings.py"), "--selftest"], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert "selftest passed" in r.stdout
