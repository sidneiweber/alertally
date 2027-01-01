"""Order of CloudWatch state changes.

SNS does not guarantee order and delivers again after a failure, so an ALARM can
arrive after the OK that ended it. StateChangeTime tells which one is newer.
"""
from datetime import UTC, datetime

from utils.alert_history import alert_event
from utils.helpers import alerts, db

states = db.aws_alarm_states


def _as_utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _parse(state_time):
    try:
        parsed = datetime.fromisoformat(state_time.replace('Z', '+00:00'))
    except (ValueError, AttributeError):
        return None
    return parsed if parsed.tzinfo else None


def record_ok(alarm_arn, state_time):
    """Remember the latest time the alarm went back to OK."""
    at = _parse(state_time)
    if at:
        states.update_one({'_id': alarm_arn}, {'$max': {'ok_at': at}}, upsert=True)


def recovered_after(alarm_arn, state_time):
    """Time of an OK newer than this state change, or None."""
    at = _parse(state_time)
    state = states.find_one({'_id': alarm_arn}) if at else None
    ok_at = _as_utc(state['ok_at']) if state else None
    return ok_at if ok_at and ok_at > at else None


def close_recovered(alarm_arn, state_time, now):
    """Close the alarm's alerts that opened before this OK. Returns how many were closed."""
    query = {'source': 'aws', 'aws_alarm_arn': alarm_arn, 'state': 'open'}
    at = _parse(state_time)
    if at:
        # A late OK must not close an alert from a newer ALARM.
        query['$or'] = [{'opened_at': {'$lte': at}}, {'opened_at': {'$exists': False}}]
    return alerts.update_many(query, {
        '$set': {'state': 'closed', 'ends_at': state_time, 'update_at': now},
        '$push': {'history': alert_event('alert_recovered', now)},
    }).modified_count


def store_recovered(incident_id, data, recovered_at):
    """Keep a firing that arrived after its OK as a closed alert; one already stored is not touched."""
    opened_at = _parse(data['starts_at'])
    alerts.update_one({'incident_id': incident_id}, {'$setOnInsert': {
        **data, 'state': 'closed', 'opened_at': opened_at, 'ends_at': recovered_at.isoformat(),
        'history': [alert_event('alert_opened', opened_at), alert_event('alert_recovered', recovered_at)],
    }}, upsert=True)
