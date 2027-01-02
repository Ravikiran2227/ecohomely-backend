"""The partner's fee is credited by a listener that exists only once `app.earnings.ledger` is imported. The web server
must load it whatever the payout switches say (with the wallet on, the payouts routes are not mounted)."""

import subprocess
import sys
from pathlib import Path


def test_the_server_loads_the_fee_ledger() -> None:
    code = "import sys, app.main; sys.exit(0 if 'app.earnings.ledger' in sys.modules else 3)"
    done = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parents[1], check=False)
    assert done.returncode == 0
