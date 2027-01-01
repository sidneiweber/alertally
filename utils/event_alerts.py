"""Alerts identified by a key: used by the generic webhook and by the site monitors."""
import hashlib

from pytz import timezone

from utils.alert_history import alert_event, incident_opened_at, store_alert
from utils.helpers import alerts, alerts_dict


def _occurrence_id(key, started):
    """One alert per occurrence: the same key firing again after it resolved opens a new one."""
    digest = hashlib.sha256(key.encode()).hexdigest()[:20]
    return f"ev-{digest}-{started.astimezone(timezone('UTC')).strftime('%Y%m%dT%H%M%S%f')}"


def open_event(event, now):
    """Open the alert for the event, or update the one already open. Returns its incident id."""
    current = alerts.find_one({'event_key': event['key'], 'state': 'open'}, {'incident_id': 1})
    if current:
        incident_id = current['incident_id']
    else:
        incident_id = _occurrence_id(event['key'], event['starts_at'] or now)
    severity = event['severity']
    data = {
        'source': event['source'],
        'event_key': event['key'],
        'name': event['name'],
        'state': 'open',
        'severity': severity,
        'severity_number': alerts_dict[severity],
        'summary': event['summary'] or 'No documentation',
        'description': event['description'],
        'url': event['url'],
        'runbook_url': event['runbook_url'],
        'threshold': 'Null',
        'labels': event['labels'],
        'update_at': now,
    }
    if event['starts_at']:
        data['starts_at'] = event['starts_at'].isoformat()
    store_alert(incident_id, data, incident_opened_at(incident_id, data.get('starts_at'), now))
    return incident_id


def close_event(key, now, kind='alert_recovered', actor=None):
    """Close the open alert for the key. Returns how many alerts were closed."""
    return alerts.update_many(
        {'event_key': key, 'state': 'open'},
        {'$set': {'state': 'closed', 'ends_at': now.isoformat(), 'update_at': now},
         '$push': {'history': alert_event(kind, now, actor)}},
    ).modified_count
