#!/usr/bin/env python3
"""Report environment readiness without printing secret values."""
import importlib.util
import os
import sys

REQUIRED = ("requests",)
OPTIONAL = ("firebase_admin", "torch")


def main() -> int:
    print(f"Python {sys.version.split()[0]}")
    ok = sys.version_info >= (3, 11)
    if not ok:
        print("ERROR: Python 3.11+ required (see runtime.txt / Dockerfile)")
    for name in REQUIRED:
        present = importlib.util.find_spec(name) is not None
        print(f"{'OK ' if present else 'MISSING'} required package: {name}")
        ok = ok and present
    for name in OPTIONAL:
        present = importlib.util.find_spec(name) is not None
        print(f"{'OK ' if present else 'absent'} optional package: {name}")
    for var in ("DISCORD_WEBHOOK_URL", "DISCORD_NOTIFY_TOKEN",
                "FIREBASE_SERVICE_ACCOUNT_PATH"):
        print(f"{var}: {'set' if os.getenv(var) else 'not set'}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
