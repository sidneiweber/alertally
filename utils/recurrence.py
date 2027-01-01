"""How often the same alert fired before, and how long it usually lasts."""
import time
from datetime import UTC, timedelta
from statistics import median

from utils.helpers import alerts
from utils.report_metrics import occurrences
from utils.service_discovery import candidate_rule

RECURRENCE_DAYS = 30
# The list refreshes every 5 seconds in every open tab, so results are kept for a while.
CACHE_SECONDS = 60
_cache = {}


def similar_labels(alert):
    """Labels that say what the alert is about, so another host or service is another alert."""
    labels = alert.get('labels')
    if not isinstance(labels, dict):
        return {}
    similar = candidate_rule(labels) or {}
    if isinstance(labels.get('instance'), str):
        similar['instance'] = labels['instance']
    return similar


def _key(alert):
    return alert.get('name'), alert.get('source'), tuple(sorted(similar_labels(alert).items()))


def similar_query(alert):
    """Conditions matching the firings of the same alert, this one included."""
    conditions = [{'name': alert.get('name')}, {'source': alert.get('source')}]
    conditions.extend({f'labels.{key}': value} for key, value in similar_labels(alert).items())
    return {'$and': conditions}


def _naive_utc(value):
    return value.astimezone(UTC).replace(tzinfo=None) if value.tzinfo else value


def _load(names, now):
    since = _naive_utc(now - timedelta(days=RECURRENCE_DAYS))
    found = {}
    rows = alerts.find({'update_at': {'$gte': since}, 'name': {'$in': names}},
                       {'name': 1, 'source': 1, 'labels': 1, 'history': 1, 'opened_at': 1, 'update_at': 1,
                        'ack_at': 1})
    for alert in rows:
        durations = found.setdefault(_key(alert), {'count': 0, 'durations': []})
        for occurrence in occurrences(alert):
            if occurrence['opened'] < since:
                continue
            durations['count'] += 1
            if occurrence['resolved'] and occurrence['resolved'] >= occurrence['opened']:
                durations['durations'].append((occurrence['resolved'] - occurrence['opened']).total_seconds())
    return found


def add_recurrence(rows, now):
    """Add how many times each alert fired in RECURRENCE_DAYS days and its usual duration."""
    moment = time.monotonic()
    for key in [key for key, (expires, _) in _cache.items() if expires <= moment]:
        _cache.pop(key, None)
    missing = {key: alert for alert in rows if (key := _key(alert)) not in _cache}
    found = _load(list({key[0] for key in missing}), now) if missing else {}
    for key in missing:
        stats = found.get(key, {'count': 0, 'durations': []})
        _cache[key] = (moment + CACHE_SECONDS, {
            # An alert open for longer than the period still counts as one firing.
            'count': max(stats['count'], 1),
            'usual': median(stats['durations']) if stats['durations'] else None,
        })
    for alert in rows:
        alert['recurrence'] = _cache[_key(alert)][1]
    return rows


def clear_cache():
    _cache.clear()
