"""
Spaced repetition for drills: Anki-style SM-2, aimed at an exam date.

Each unit's schedule is replayed from its attempt history (no extra table), so the attempts
recorded before this existed count straight away and a hand-flipped mark is respected. An
attempt's composite score becomes an Anki-style grade:

    score >= 0.95 and band "fluent"  -> easy   (5)
    score >= 0.85                    -> good   (4)
    score >= 0.60                    -> hard   (3)
    otherwise                        -> again  (lapse)

Again sends the card back RELEARN_MIN minutes later and resets its run of passes. A pass grows the
interval 1 day -> 3 days -> interval x ease (x HARD_FACTOR on "hard"), and SM-2's ease update
nudges ease from the grade. Every interval is capped at half the days left before the exam, so a
card is never last seen weeks before it.

Picking the next drill (app/drills.py: pick_next_unit) works from three buckets:
  due   seen, due now, most overdue first;
  new   never attempted, highest exam-yield first, paced by a daily quota
        (unseen at the start of the day / days left), so every card gets seen before the exam;
  later seen, not yet due: only used when nothing's due and today's new cards are done.
"""
import math
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_EXAM_DATE = "2026-11-15"
RELEARN_MIN = 10
FIRST_INTERVAL_D = 1.0
SECOND_INTERVAL_D = 3.0
START_EASE = 2.5
MIN_EASE = 1.3
HARD_FACTOR = 1.2


def grade(attempt: dict) -> int:
    s = attempt.get("score")
    if s is None:  # attempts from before composite scoring: plain recall
        s = attempt["correct_items"] / attempt["total_items"] if attempt.get("total_items") else 0.0
    if s >= 0.95 and attempt.get("band") == "fluent":
        return 5
    if s >= 0.85:
        return 4
    if s >= 0.60:
        return 3
    return 1


def _parse(ts: str) -> datetime:
    t = datetime.fromisoformat(ts)
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def days_left(exam_date: str | None, today: date) -> float:
    try:
        exam = date.fromisoformat(exam_date or DEFAULT_EXAM_DATE)
    except ValueError:
        exam = date.fromisoformat(DEFAULT_EXAM_DATE)
    return float((exam - today).days)


def max_interval_days(exam_date: str | None, today: date) -> float:
    left = days_left(exam_date, today)
    return max(1.0, left / 2) if left > 0 else 7.0


def card_state(attempts_newest_first: list[dict], cap_days: float) -> dict | None:
    """None for a never-attempted unit, else {"due": datetime, "interval": days, "ease", "reps",
    "lapses", "last": datetime}."""
    if not attempts_newest_first:
        return None
    ease, reps, lapses, interval = START_EASE, 0, 0, 0.0
    last = None
    for a in reversed(attempts_newest_first):
        q = grade(a)
        last = _parse(a["created_at"])
        if q < 3:
            reps, lapses = 0, lapses + 1
            ease = max(MIN_EASE, ease - 0.2)
            interval = RELEARN_MIN / 1440
            continue
        reps += 1
        if reps == 1:
            interval = FIRST_INTERVAL_D
        elif reps == 2:
            interval = SECOND_INTERVAL_D
        else:
            interval = interval * (HARD_FACTOR if q == 3 else ease)
        ease = max(MIN_EASE, ease + 0.1 - (5 - q) * (0.08 + (5 - q) * 0.02))
        interval = min(interval, cap_days)
    return {"due": last + timedelta(days=interval), "interval": interval, "ease": ease,
            "reps": reps, "lapses": lapses, "last": last}


def local_today(tz: str | None) -> tuple[datetime, date, ZoneInfo]:
    try:
        zone = ZoneInfo(tz or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        zone = ZoneInfo("UTC")
    now = datetime.now(timezone.utc)
    return now, now.astimezone(zone).date(), zone


def plan(units: list[dict], history: dict[str, list[dict]], exam_date: str | None,
         tz: str | None) -> dict:
    """Buckets `units` for scheduling: {"due": [(unit, state, overdue_ratio)], "new": [unit],
    "later": [(unit, state)], "new_today": int, "new_quota": int, "days_left": float}."""
    now, today, zone = local_today(tz)
    cap = max_interval_days(exam_date, today)
    due, new, later = [], [], []
    new_today = 0
    for u in units:
        attempts = history.get(u["unit_id"], [])
        st = card_state(attempts, cap)
        if st is None:
            new.append(u)
            continue
        if _parse(attempts[-1]["created_at"]).astimezone(zone).date() == today:
            new_today += 1  # first ever attempt was today
        if st["due"] <= now:
            overdue = (now - st["due"]).total_seconds() / 86400
            due.append((u, st, overdue / max(st["interval"], RELEARN_MIN / 1440)))
        else:
            later.append((u, st))
    left = days_left(exam_date, today)
    unseen_at_day_start = len(new) + new_today
    quota = math.ceil(unseen_at_day_start / max(1.0, left)) if unseen_at_day_start else 0
    return {"due": due, "new": new, "later": later, "new_today": new_today,
            "new_quota": quota, "days_left": left}
