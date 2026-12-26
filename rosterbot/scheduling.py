from datetime import date, datetime, time as datetime_time, timedelta, timezone

from .config import (
    DEFAULT_TIMEZONE_NAME,
    DISTANT_SCHEDULE_ERROR,
    MAX_SCHEDULE_AHEAD_SECONDS,
    PACIFIC_DAYLIGHT_OFFSET,
    PACIFIC_STANDARD_OFFSET,
    REMINDER_SELECTION_GRACE_SECONDS,
    REMINDER_WINDOWS,
)


def utc_timestamp() -> float:
    return datetime.now(timezone.utc).timestamp()


def now() -> int:
    return int(utc_timestamp())


def first_sunday(year: int, month: int):
    first_day = datetime(year, month, 1).date()
    days_until_sunday = (6 - first_day.weekday()) % 7
    return first_day + timedelta(days=days_until_sunday)


def second_sunday(year: int, month: int):
    return first_sunday(year, month) + timedelta(days=7)


def us_daylight_transitions(year: int) -> tuple[datetime, datetime]:
    # US daylight-saving rules in effect since 2007.
    return (
        datetime.combine(second_sunday(year, 3), datetime_time(hour=2)),
        datetime.combine(first_sunday(year, 11), datetime_time(hour=2)),
    )


def pacific_timezone(local_datetime: datetime) -> timezone:
    dst_start, dst_end = us_daylight_transitions(local_datetime.year)
    if dst_start <= local_datetime < dst_start + timedelta(hours=1):
        raise ValueError("That local time does not exist because clocks move forward. Choose a time before 2 AM or at or after 3 AM.")
    if dst_end - timedelta(hours=1) <= local_datetime < dst_end:
        raise ValueError("That local time occurs twice because clocks move back. Choose a time before 1 AM or at or after 2 AM.")
    offset_hours = PACIFIC_DAYLIGHT_OFFSET if dst_start < local_datetime < dst_end else PACIFIC_STANDARD_OFFSET
    return timezone(timedelta(hours=offset_hours), name=DEFAULT_TIMEZONE_NAME)


def parse_raid_date(date_text: str) -> date:
    clean_date = " ".join(date_text.strip().replace("-", "/").split())

    date_formats_with_year = (
        "%Y/%m/%d",
        "%m/%d/%Y",
        "%m/%d/%y",
        "%B %d %Y",
        "%b %d %Y",
        "%B %d, %Y",
        "%b %d, %Y",
    )
    for date_format in date_formats_with_year:
        try:
            return datetime.strptime(clean_date, date_format).date()
        except ValueError:
            pass

    utc_now = datetime.fromtimestamp(utc_timestamp(), timezone.utc)
    dst_start, dst_end = us_daylight_transitions(utc_now.year)
    dst_start_utc = dst_start.replace(tzinfo=timezone.utc) - timedelta(hours=PACIFIC_STANDARD_OFFSET)
    dst_end_utc = dst_end.replace(tzinfo=timezone.utc) - timedelta(hours=PACIFIC_DAYLIGHT_OFFSET)
    offset_hours = PACIFIC_DAYLIGHT_OFFSET if dst_start_utc <= utc_now < dst_end_utc else PACIFIC_STANDARD_OFFSET
    today = utc_now.astimezone(timezone(timedelta(hours=offset_hours))).date()
    if clean_date.casefold() == "today":
        return today

    date_formats_without_year = (
        "%m/%d",
        "%B %d",
        "%b %d",
        "%B %d,",
        "%b %d,",
    )
    for date_format in date_formats_without_year:
        try:
            # Parse month/day independently, then use the raid timezone's current year.
            parsed = datetime.strptime(f"{clean_date} 2000", f"{date_format} %Y").date()
        except ValueError:
            continue
        try:
            return parsed.replace(year=today.year)
        except ValueError:
            raise ValueError(f"That date does not exist in {today.year}. Include the intended year, such as `2028-02-29`.") from None

    raise ValueError("Use `today` or a date like `5/25`, `May 25`, or `2026-05-25`.")


def parse_raid_datetime(date_text: str, time_text: str) -> int:
    parsed_date = parse_raid_date(date_text)

    clean_time = " ".join(time_text.strip().upper().replace(".", "").split())
    if clean_time.endswith("AM") or clean_time.endswith("PM"):
        suffix = clean_time[-2:]
        prefix = clean_time[:-2].strip()
        clean_time = f"{prefix} {suffix}"

    time_formats = ("%H:%M", "%I:%M %p", "%I %p")
    parsed_time = None
    for time_format in time_formats:
        try:
            parsed_time = datetime.strptime(clean_time, time_format).time()
            break
        except ValueError:
            pass

    if parsed_time is None:
        raise ValueError("Use a time like `20:00`, `8:00 PM`, `8PM`, or `8 PM`.") from None

    local_datetime = datetime.combine(parsed_date, parsed_time)
    scheduled_datetime = local_datetime.replace(tzinfo=pacific_timezone(local_datetime))
    return int(scheduled_datetime.timestamp())


def parse_future_raid_time(date_text: str, time_text: str) -> int:
    scheduled_at = parse_raid_datetime(date_text, time_text)
    current_time = now()
    if scheduled_at <= current_time:
        raise ValueError("Choose a future raid date and time in Pacific Time (PT). Dates without a year use the current year; include the year for a later year.")
    if scheduled_at > current_time + MAX_SCHEDULE_AHEAD_SECONDS:
        raise ValueError(DISTANT_SCHEDULE_ERROR)
    return scheduled_at


def choose_reminder_offset(scheduled_at: int, now: int | None = None) -> int | None:
    # The parameter shadows now(), so read the clock directly.
    current_timestamp = now if now is not None else int(utc_timestamp())
    seconds_until_raid = scheduled_at - current_timestamp
    for seconds_before, _ in REMINDER_WINDOWS:
        if seconds_until_raid + REMINDER_SELECTION_GRACE_SECONDS >= seconds_before:
            return seconds_before
    return None
