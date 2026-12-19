"""Exact arithmetic and matching a decision module can rely on. Amounts are whole cents."""

import re
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from runtime.world import WorldError

NUMBERS = ("two", "three", "four", "five", "six", "seven", "eight", "nine", "ten")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


def usd(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def days_between(start: str, end: str) -> int:
    """Whole calendar days from start to end; the start day is day 0."""
    return (date.fromisoformat(end[:10]) - date.fromisoformat(start[:10])).days


def moment(when: str, tz: str = "UTC") -> datetime:
    """A time that compares safely with any other moment; tz is the zone of a text without an offset."""
    found = datetime.fromisoformat(when.replace("Z", "+00:00"))
    return found if found.tzinfo else found.replace(tzinfo=ZoneInfo(tz))


def next_weekly(slot: str, tz: str, after: datetime) -> datetime:
    """The next time a weekly slot such as "sun 18:00", in time zone tz, comes round at or after a moment."""
    day, _, clock = slot.strip().lower().partition(" ")
    hour, minute = (int(n) for n in (clock or "00:00").split(":")[:2])
    local = after.astimezone(ZoneInfo(tz))
    days = (DAYS.index(day[:3]) - local.weekday()) % 7
    found = (local + timedelta(days=days)).replace(hour=hour, minute=minute, second=0, microsecond=0)
    return found if found >= local else found + timedelta(days=7)


def flat(answer: dict) -> dict:
    """An answer whose record may sit inside one key, {"order": {...}}, with the record's fields on top."""
    inner = [v for v in answer.values() if isinstance(v, dict)]
    return {**inner[0], **answer} if len(inner) == 1 else dict(answer)


def find(name: str, *answers):
    """The first value called name at any depth; subscription_id also finds subscription: {"id": ...}."""
    short = name.removesuffix("_id")
    for answer in answers:
        if isinstance(answer, dict):
            if answer.get(name) not in (None, ""):
                return answer[name]
            inside = answer.get(short)
            if short != name and isinstance(inside, str) and inside:
                return inside
            if short != name and isinstance(inside, dict) and inside.get("id"):
                return inside["id"]
        nested = answer.values() if isinstance(answer, dict) else answer if isinstance(answer, list) else ()
        if (found := find(name, *nested)) is not None:
            return found
    return None


def first_found(read, tool: str, argument: str, *ids) -> dict | None:
    """The first answer, flat, to reading tool with each id in turn; None when the service knows none.

    The answer's own id is under the argument's name, whichever id found it.
    """
    for one in dict.fromkeys(i for i in ids if i):
        try:
            answer = flat(read(tool, **{argument: one}))
        except WorldError:
            continue
        return {**answer, argument: answer.get(argument) or answer.get("id") or one}
    return None


def cents(price) -> int | None:
    """A price in whole cents: 1250 stays, "12.50" and "€12.50" are 1250; None when unreadable."""
    if isinstance(price, bool) or price is None:
        return None
    if isinstance(price, int):
        return price
    found = re.search(r"\d+(?:[.,]\d{1,2})?", str(price))
    if not found:
        return None
    whole, _, part = found[0].replace(",", ".").partition(".")
    return int(whole) * 100 + int(part.ljust(2, "0") or 0)


def week_of(when: datetime, later: int = 0) -> str:
    """The ISO week of a moment, such as 2026-W11, or of one some weeks later (negative for earlier)."""
    year, week, _ = (when + timedelta(weeks=later)).isocalendar()
    return f"{year}-W{week:02d}"


def share(amount: int, part: int, total: int) -> int:
    """amount × part ÷ total, rounded half up to the cent."""
    return (2 * amount * part + total) // (2 * total)


def percent(amount: int, pct: int) -> int:
    """pct percent of amount, rounded half up to the cent."""
    return share(amount, pct, 100)


def best_match(wanted: list[str], names: list[str]) -> int | None:
    """Index of the one name the customer's words fit best; None when nothing or several fit equally."""
    said = {w for text in wanted for w in _words(text)}
    scores = [len(said & _words(name)) / max(len(_words(name)), 1) for name in names]
    top = max(scores, default=0)
    return scores.index(top) if top > 0 and scores.count(top) == 1 else None


def line_of(words: list[str], lines: list[dict], name: str = "item") -> dict | None:
    """The order line the customer means: the best name match, or any line when every line has one price."""
    if (i := best_match(words, [str(line.get(name) or "") for line in lines])) is not None:
        return lines[i]
    return lines[0] if len({cents(line.get("price")) for line in lines}) == 1 else None


def count_said(words: list[str]) -> int:
    """How many of an item a customer names, as in "3 x curry" or "two meals"; 1 when they say none."""
    said = " ".join(words).lower()
    if found := re.search(r"(?<![\d.,€$£])(\d{1,2})\s*(?:x\b|×|[a-z]{3,})", said):
        return max(int(found[1]), 1)
    return next((n for n, word in enumerate(NUMBERS, 2) if re.search(rf"\b{word}\b", said)), 1)


def _words(text: str) -> set[str]:
    return {w.rstrip("s") for w in re.findall(r"[a-z0-9]+", text.lower()) if len(w) > 2}
