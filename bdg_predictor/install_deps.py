#!/usr/bin/env python3
"""Check dependencies; install only when explicitly asked with --install.

Startup scripts call this in check-only mode so booting the dashboard
never silently mutates the Python environment.
"""
import importlib.util
import subprocess
import sys
from pathlib import Path

REQUIRED = ("requests",)


def missing():
    return [name for name in REQUIRED if importlib.util.find_spec(name) is None]


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    absent = missing()
    if not absent:
        print("All required dependencies are installed.")
        return 0
    print(f"Missing required dependencies: {', '.join(absent)}")
    if "--install" not in argv:
        print("Run: pip install -r requirements.txt  (or re-run with --install)")
        return 1
    req = Path(__file__).with_name("requirements.txt")
    return subprocess.call([sys.executable, "-m", "pip", "install", "-r", str(req)])


if __name__ == "__main__":
    raise SystemExit(main())
