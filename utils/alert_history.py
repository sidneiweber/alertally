from datetime import datetime

from pymongo.errors import DuplicateKeyError
from pytz import timezone

from utils.helpers import alerts
from utils.maintenance import mark_maintenance
from utils.service_discovery import ensure_service


def alert_event(kind, at, actor=None):
    return {'kind': kind, 'at': at, 'actor': actor}


def incident_opened_at(incident_id, raw, now):
    """Prefer the source's start time; keep legacy first-seen time as fallback."""
    try:
        if isinstance(raw, (int, float)):
            return datetime.fromtimestamp(raw, tz=timezone('UTC'))
        started = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if started.tzinfo is not None:
            return started
    except (ValueError, TypeError, AttributeError, OverflowError, OSError):
        pass
    previous = alerts.find_one({'incident_id': incident_id}, {'opened_at': 1, 'update_at': 1})
    if previous:
        return previous.get('opened_at') or previous.get('update_at') or now
    return now


def store_alert(alert_id, data, opened_at):
    """Store the alert, register its service and note a maintenance window it opened in."""
    result, transitioned = _write_alert(alert_id, data, opened_at)
    ensure_service(data.get('labels'), data['update_at'])
    if transitioned and data['state'] == 'open':
        mark_maintenance(alert_id, data.get('labels'), data['update_at'])
    return result


def _write_alert(alert_id, data, opened_at):
    """Record state transitions in the same write that changes the alert.

    Returns the write result and whether the alert changed state (or was created).
    """
    identity = {'incident_id': alert_id}
    state = data['state']
    fields = {'$set': data, '$min': {'opened_at': opened_at}}
    event = alert_event('alert_opened' if state == 'open' else 'alert_recovered',
                        data['update_at'])
    transition = {**fields, '$push': {'history': event}}
    if state == 'open':
        # The ACK and the snooze belong to the previous firing; the history still shows them.
        transition['$unset'] = {'ack_by': '', 'ack_by_name': '', 'ack_at': '', 'snooze': ''}

    while True:
        result = alerts.update_one({**identity, 'state': state}, fields)
        if result.matched_count:
            return result, False
        try:
            return alerts.update_one(
                {**identity, 'state': {'$ne': state}}, transition, upsert=True,
            ), True
        except DuplicateKeyError:
            # A concurrent delivery inserted or changed the same occurrence.
            continue
