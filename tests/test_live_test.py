"""The live test itself, against answers it makes up. What it says about real providers needs real keys."""
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "live_test.py"


def test_every_check_passes_against_simulated_providers():
    done = subprocess.run([sys.executable, str(SCRIPT), "--simulate", "--rounds", "2"], capture_output=True, text=True, timeout=180)
    assert done.returncode == 0 and "NOT" not in done.stdout, done.stdout + done.stderr


def test_the_spending_limit_holds_over_several_runs(tmp_path):
    sys.path.insert(0, str(SCRIPT.parent))
    try:
        from live_test import CLAUDE, Purse
    finally:
        sys.path.pop(0)
    file = tmp_path / "spent.json"
    purse = Purse(0.01, file)
    held = purse.hold(CLAUDE, 1000, 10_000)
    purse.settle(held, 0.004)
    later = Purse(0.01, file)
    assert abs(later.spent - 0.004) < 1e-9
    assert later.hold(CLAUDE, 1000, 20_000) is None and abs(later.spent - 0.004) < 1e-9
