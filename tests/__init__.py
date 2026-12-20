"""Test package setup.

Inserting ``bdg_predictor/`` into ``sys.path`` here (mirroring
``tests/conftest.py``, which only pytest loads) makes
``python -m unittest discover`` from the repo root work without
PYTHONPATH being set.
"""
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_BDG_DIR = str(ROOT / "bdg_predictor")
if _BDG_DIR not in sys.path:
    sys.path.insert(0, _BDG_DIR)
os.environ.setdefault("BDG_LOG_DIR", "/tmp/bdg-test-logs")
# Tests must never inherit live credentials / opt-ins from the shell.
for _var in ("DISCORD_WEBHOOK_URL", "DISCORD_NOTIFY_TOKEN",
             "DISCORD_MONITOR_ENABLED", "DISCORD_NOTIFY_ENABLED",
             "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"):
    os.environ.pop(_var, None)
