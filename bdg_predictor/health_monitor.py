#!/usr/bin/env python3
"""Poll the local API /health endpoint. Use --once for a single check."""
import argparse
import os
import time
import urllib.error
import urllib.request


def check_once(url: str, timeout: float = 5.0) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, OSError):
        return False


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default=os.getenv(
        "BDG_HEALTH_URL", "http://127.0.0.1:8787/health"))
    parser.add_argument("--interval", type=float, default=30.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    while True:
        healthy = check_once(args.url)
        print(f"{args.url}: {'healthy' if healthy else 'UNHEALTHY'}", flush=True)
        if args.once:
            return 0 if healthy else 1
        time.sleep(max(1.0, args.interval))


if __name__ == "__main__":
    raise SystemExit(main())
