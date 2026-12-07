"""Utility modules for the automation service."""

from openhands.automation.utils.api_key import (
    APIKeyError,
    get_api_key_for_automation_run,
)
from openhands.automation.utils.cron import (
    get_next_fire_time,
    get_prev_fire_time,
    is_automation_due,
    min_interval_seconds,
    validate_cron_schedule,
    validate_timezone_name,
)
from openhands.automation.utils.log_context import log_extra
from openhands.automation.utils.time import (
    UtcDatetime,
    UtcInstant,
    ensure_utc,
    to_utc,
    utcnow,
)


__all__ = [
    "APIKeyError",
    "get_api_key_for_automation_run",
    "get_next_fire_time",
    "get_prev_fire_time",
    "is_automation_due",
    "min_interval_seconds",
    "validate_cron_schedule",
    "validate_timezone_name",
    "log_extra",
    "UtcDatetime",
    "UtcInstant",
    "ensure_utc",
    "to_utc",
    "utcnow",
]
