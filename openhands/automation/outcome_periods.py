"""When an outcome fact counts: its period or its time, checked per key."""

import re
from datetime import UTC, datetime, timedelta

from openhands.automation.outcome_values import OutcomeGrain, OutcomeReporting
from openhands.automation.utils import to_utc, utcnow


# A clock a few minutes ahead is normal. A time further ahead is a typo.
MAX_CLOCK_SKEW = timedelta(minutes=5)

# grain -> (pattern, format, example). [0-9], not \d: \d also matches digits of
# other scripts, which int() converts, so one period would have several spellings.
_PERIODS: dict[str, tuple[str, str, str]] = {
    "hour": (
        r"([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2})",
        "YYYY-MM-DDTHH",
        "2026-11-24T14",
    ),
    "day": (r"([0-9]{4})-([0-9]{2})-([0-9]{2})", "YYYY-MM-DD", "2026-11-24"),
    "week": (r"([0-9]{4})-W([0-9]{2})", "YYYY-Www, an ISO week", "2026-W48"),
    "month": (r"([0-9]{4})-([0-9]{2})", "YYYY-MM", "2026-11"),
}


def parse_period(period: str, grain: OutcomeGrain) -> datetime:
    """The UTC start of ``period``. The text must match ``grain`` exactly."""
    pattern, form, example = _PERIODS[grain]
    match = re.fullmatch(pattern, period)
    try:
        if match is None:
            raise ValueError
        parts = [int(part) for part in match.groups()]
        if grain == "week":
            start = datetime.fromisocalendar(parts[0], parts[1], 1)
        elif grain == "month":
            start = datetime(parts[0], parts[1], 1)
        elif grain == "day":
            start = datetime(parts[0], parts[1], parts[2])
        else:
            start = datetime(parts[0], parts[1], parts[2], parts[3])
    except ValueError:
        raise ValueError(
            f"period {period!r} is not a {grain} period. "
            f"Use {form}, for example {example}"
        ) from None
    return start.replace(tzinfo=UTC)


def resolve_effective_at(
    key: str,
    reporting: OutcomeReporting,
    grain: OutcomeGrain | None,
    *,
    period: str | None,
    effective_at: datetime | None,
    dedupe_key: str | None,
    now: datetime | None = None,
) -> datetime:
    """The time a fact counts at, after checking the fields fit the key.

    A fact reported by period counts at the start of its period. A fact reported
    for each event counts at the ``effective_at`` it was sent with, or now.
    """
    now = now or utcnow()
    if reporting == "periods":
        if grain is None:
            raise ValueError(f"Outcome key {key!r} is reported by period with no grain")
        if period is None:
            _, form, example = _PERIODS[grain]
            raise ValueError(
                f"Outcome key {key!r} is reported by period. Send period as {form}, "
                f"for example {example}"
            )
        if effective_at is not None or dedupe_key is not None:
            raise ValueError(
                f"Outcome key {key!r} is reported by period. A later report for "
                "the same period replaces the earlier one, so effective_at and "
                "dedupe_key do not apply"
            )
        counts_at = parse_period(period, grain)
    else:
        if period is not None:
            raise ValueError(
                f"Outcome key {key!r} is reported for each event. period applies "
                "only to a key reported by period"
            )
        try:
            counts_at = to_utc(effective_at) if effective_at is not None else now
        except ValueError as exc:
            raise ValueError(f"effective_at {exc}") from None
    if counts_at > now + MAX_CLOCK_SKEW:
        raise ValueError(f"Outcome key {key!r} cannot count at a future time")
    return counts_at
