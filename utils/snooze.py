"""Snoozed alerts: still open, but out of the main list and the counter until a given time."""
from datetime import UTC, datetime, time, timedelta

from pytz import timezone

from config import Config

OPTIONS = ('1h', '4h', 'tomorrow')
REASON_LIMIT = 300
MORNING = time(9)


def snooze_until(option, now):
    """End of the snooze in UTC. "tomorrow" is 9 am of the next day in TIMEZONE."""
    if option == 'tomorrow':
        tz = timezone(Config.TIMEZONE)
        day = now.astimezone(tz).date() + timedelta(days=1)
        return tz.localize(datetime.combine(day, MORNING)).astimezone(UTC)
    return now + timedelta(hours={'1h': 1, '4h': 4}[option])


def active_snooze(alert, now):
    """The alert's snooze when it has not ended yet, or None."""
    snooze = alert.get('snooze')
    if not snooze:
        return None
    until = snooze['until'] if snooze['until'].tzinfo else snooze['until'].replace(tzinfo=UTC)
    return snooze if until > now else None
