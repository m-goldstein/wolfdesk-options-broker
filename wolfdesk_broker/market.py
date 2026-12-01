"""Trading sessions and option quote validation."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal as D, InvalidOperation
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def stamp(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(ET)


def session_context(api, clock):
    now = stamp(clock["timestamp"])
    target = now.date() if clock["is_open"] else stamp(clock["next_open"]).date()
    sessions = api.paper("calendar?" + urlencode({"start": target - timedelta(days=14), "end": target}))
    previous, current = sessions[-2:]
    if current["date"] != target.isoformat():
        raise ValueError("Calendar disagrees with market clock")
    close = datetime.combine(target, time.fromisoformat(current["close"]), ET)
    previous_close = datetime.combine(date.fromisoformat(previous["date"]), time.fromisoformat(previous["close"]), ET)
    return now, target, close, previous_close


def quotes(q, reference, max_age, spread_pct=20):
    if not q:
        return None
    try:
        age = (reference - stamp(q["t"])).total_seconds()
        bid, ask = D(str(q["bp"])), D(str(q["ap"]))
    except (KeyError, ValueError, TypeError, AttributeError, InvalidOperation):
        return None
    if (bid.is_finite() and ask.is_finite() and -2 <= age <= max_age and 0 < bid <= ask
            and (ask-bid) / ((ask+bid)/2) <= D(spread_pct) / 100):
        return bid, ask
    return None
