"""Optional provider date filters and candidate date clues for discovery."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date
import re


def _day(value: object) -> date:
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value, flags=re.ASCII):
        raise ValueError("publication bounds must use YYYY-MM-DD")
    return date.fromisoformat(value)


@dataclass(frozen=True)
class PublicationWindow:
    start: str
    end: str

    def __post_init__(self) -> None:
        if _day(self.start) > _day(self.end):
            raise ValueError("publication start is after end")

    @classmethod
    def from_plan(cls, plan: dict) -> PublicationWindow | None:
        if "publication_window" not in plan:
            return None
        data = plan["publication_window"]
        if not isinstance(data, dict) or set(data) != {"start", "end"}:
            raise ValueError("invalid publication window")
        return cls(data["start"], data["end"])

    def europepmc(self, query: str) -> str:
        return f"({query}) AND FIRST_PDATE:[{self.start} TO {self.end}]"

    def crossref(self) -> str:
        return f"from-pub-date:{self.start},until-pub-date:{self.end}"


def _parts(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    dates = value.get("date-parts")
    if not isinstance(dates, list) or not dates:
        return None
    numbers = dates[0]
    if not isinstance(numbers, list) or len(numbers) not in {1, 2, 3}:
        return None
    if any(type(number) is not int for number in numbers) or not 1 <= numbers[0] <= 9999:
        return None
    return f"{numbers[0]:04d}" + "".join(f"-{number:02d}" for number in numbers[1:])


def _precision(value: str) -> str | None:
    try:
        if re.fullmatch(r"[0-9]{4}", value):
            date(int(value), 1, 1)
            return "year"
        if re.fullmatch(r"[0-9]{4}-[0-9]{2}", value):
            _day(value + "-01")
            return "month"
        _day(value)
        return "day"
    except ValueError:
        return None


def summarize_dates(candidates: list[dict], window: PublicationWindow) -> dict[str, int]:
    counts = Counter()
    for candidate in candidates:
        clues = set()
        for observation in candidate["observations"]:
            payload = observation["payload"]
            for field in ("firstPublicationDate", "electronicPublicationDate", "pubYear",
                          "published-online", "published", "issued"):
                raw = payload.get(field)
                value = raw if isinstance(raw, str) else _parts(raw)
                if value is not None and (precision := _precision(value)):
                    clues.add((field, value, precision))
        days = {value for _, value, precision in clues if precision == "day"}
        inside = {window.start <= day <= window.end for day in days}
        if len(inside) == 2:
            status = "conflicting_window_clues"
        elif inside == {True}:
            status = "window_day_clue"
        elif days:
            status = "outside_day_clue"
        elif clues:
            status = "coarse_date_only"
        else:
            status = "missing_date"
        candidate["publication_date_clues"] = {"status": status, "values": [
            {"field": field, "value": value, "precision": precision}
            for field, value, precision in sorted(clues)
        ]}
        counts[status] += 1
    return dict(sorted(counts.items()))
