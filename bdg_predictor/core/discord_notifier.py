"""Optional Discord alerts via a webhook supplied by environment.

The webhook URL must come from DISCORD_WEBHOOK_URL and must never be
committed. A previously committed webhook must be treated as compromised
and rotated in Discord; removing it from the tree does not remove it from
Git history. With the variable unset, sending is a graceful no-op.

Scores produced by the predictor are uncalibrated model scores, not
measured accuracy, so alerts say so and never claim a "sure shot".
No @everyone mention is sent unless DISCORD_ALERT_MENTION is explicitly
set (e.g. to a role mention the operator controls).
"""
import datetime
import json
import logging
import os
import urllib.error
import urllib.request
from typing import Any, Dict

logger = logging.getLogger(__name__)


def discord_configured() -> bool:
    return bool(os.getenv("DISCORD_WEBHOOK_URL"))


def build_alert_payload(game_mode: str, period: str,
                        pred_data: Dict[str, Any]) -> Dict[str, Any]:
    """Read-only prediction notification payload (no stake instructions)."""
    color_name = str(pred_data.get("color", ""))
    color_val = 0x800080 if "Violet" in color_name else (
        0x2E8B57 if "Green" in color_name else 0xDC143C)
    fields = [
        {
            "name": "Prediction",
            "value": (f"**Number:** {pred_data.get('number', '?')}\n"
                      f"**Size:** {pred_data.get('size', '?')}\n"
                      f"**Colour:** {color_name or '?'}"),
            "inline": True,
        },
        {
            "name": "Model score (uncalibrated)",
            "value": f"{pred_data.get('confidence', '--')}",
            "inline": True,
        },
        {
            "name": "Detected pattern",
            "value": str(pred_data.get("pattern") or "None"),
            "inline": False,
        },
    ]
    payload: Dict[str, Any] = {
        "embeds": [{
            "title": "BDG high-score signal (uncalibrated)",
            "description": (
                f"Model score crossed the configured threshold for "
                f"**{str(game_mode).replace('_', ' ')}** period "
                f"**{str(period)[-8:]}**. This is not a measured win "
                f"probability and not betting advice."
            ),
            "color": color_val,
            "fields": fields,
            "footer": {"text": "BDG Predictor - read-only alert"},
            "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        }]
    }
    mention = os.getenv("DISCORD_ALERT_MENTION", "").strip()
    if mention:
        payload["content"] = mention
        payload["allowed_mentions"] = {"parse": ["roles", "users"]}
    else:
        payload["allowed_mentions"] = {"parse": []}
    return payload


def send_prediction_alert(game_mode: str, period: str,
                          pred_data: Dict[str, Any]) -> bool:
    """Send an alert if configured. Returns True only if Discord accepted it."""
    webhook_url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not webhook_url:
        logger.info("DISCORD_WEBHOOK_URL not set; skipping Discord alert")
        return False
    if not webhook_url.startswith("https://"):
        logger.warning("DISCORD_WEBHOOK_URL must be an https URL; skipping")
        return False
    payload = build_alert_payload(game_mode, period, pred_data)
    request = urllib.request.Request(
        webhook_url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "User-Agent": "BDG-Predictor/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            ok = response.status in (200, 204)
            if not ok:
                logger.warning("Discord webhook returned status %s", response.status)
            return ok
    except (urllib.error.URLError, OSError) as exc:
        # Never log the URL (it is a secret).
        logger.warning("Discord alert failed: %s", type(exc).__name__)
        return False
