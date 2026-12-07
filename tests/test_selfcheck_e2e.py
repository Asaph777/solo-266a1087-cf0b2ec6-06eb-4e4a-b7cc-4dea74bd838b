"""Runs the standalone end-to-end acceptance script as a pytest test.

The script boots its own uvicorn subprocess with an isolated cold/hot tree and
asserts all required scenarios (checksum failure cleanup, reusable link,
shared-capacity 507, slow download crossing TTL, post-download reclamation).
Requires the runtime dependencies (see requirements-dev.txt) so that the
spawned ``python -m uvicorn`` subprocess can import the app.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_selfcheck_script_passes():
    env = os.environ.copy()
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "examples" / "selfcheck.py")],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert proc.returncode == 0, (
        f"selfcheck failed (rc={proc.returncode})\n"
        f"--- stdout ---\n{proc.stdout[-4000:]}\n"
        f"--- stderr ---\n{proc.stderr[-4000:]}"
    )
    assert "ALL SELF-CHECKS PASSED" in proc.stdout
