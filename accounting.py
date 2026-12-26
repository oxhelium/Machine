from __future__ import annotations
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo
from decimal import Decimal
from typing import Any

STATE_DIR = Path("state")
STATE_DIR.mkdir(exist_ok=True)
HISTORY_FILE = STATE_DIR / "weekly_history.json"
TZ = ZoneInfo("Asia/Dhaka")

def week_start(now: datetime | None = None) -> datetime:
    local = (now or datetime.now(TZ)).astimezone(TZ)
    days = (local.weekday() - 0) % 7
    start = (local - timedelta(days=days)).replace(hour=6, minute=0, second=0, microsecond=0)
    if local < start:
        start -= timedelta(days=7)
    return start

def load_history() -> dict[str, Any]:
    if HISTORY_FILE.exists():
        try:
            return json.loads(HISTORY_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            pass
    return {"weeks": {}}

def save_history(data: dict[str, Any]) -> None:
    tmp = HISTORY_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(HISTORY_FILE)

def rollover_week(current_volume: Decimal = Decimal("0")) -> dict[str, Any]:
    data = load_history()
    start = week_start()
    key = start.isoformat()
    data.setdefault("weeks", {}).setdefault(key, {"start": key, "volume_usd": str(current_volume), "closed": False})
    # Close any earlier week only after its next Monday 06:00 Dhaka boundary.
    for week_key, row in data["weeks"].items():
        try:
            old_start = datetime.fromisoformat(week_key).astimezone(TZ)
        except ValueError:
            continue
        if old_start < start and not row.get("closed"):
            row["closed"] = True
            row["closed_at"] = start.isoformat()
    save_history(data)
    return data["weeks"][key]

def add_weekly_volume(amount: Decimal) -> None:
    data = load_history()
    row = rollover_week()
    row["volume_usd"] = str(Decimal(row.get("volume_usd", "0")) + amount)
    save_history(data)
