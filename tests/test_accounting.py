from datetime import datetime
from zoneinfo import ZoneInfo
from accounting import week_start

def test_week_boundary_monday_after_six():
    tz=ZoneInfo("Asia/Dhaka")
    t=datetime(2026,12,28,7,0,tzinfo=tz)
    assert week_start(t)==datetime(2026,12,28,6,0,tzinfo=tz)

def test_week_boundary_monday_before_six():
    tz=ZoneInfo("Asia/Dhaka")
    t=datetime(2026,12,28,5,0,tzinfo=tz)
    assert week_start(t)==datetime(2026,12,21,6,0,tzinfo=tz)
