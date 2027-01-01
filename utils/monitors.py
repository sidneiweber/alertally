"""Site monitors: the HTTP check and what its result does to the monitor and its alert."""
import re
import time
from datetime import UTC, datetime, timedelta

import requests
from pymongo import ReturnDocument

from config import Config
from utils.event_alerts import close_event, open_event
from utils.helpers import db

monitors = db.monitors
checks = db.monitor_checks
worker_state = db.monitor_worker

USER_AGENT = 'Alertally-Monitor/1.0'
MAX_REDIRECTS = 5
WORKER_STALE_SECONDS = 60
STATUS_RANGE = re.compile(r'([1-5]\d\d)(?:-([1-5]\d\d))?')


def as_utc(value):
    return value.replace(tzinfo=UTC) if value is not None and value.tzinfo is None else value


def parse_statuses(text):
    """Turn "200-299, 401" into [(200, 299), (401, 401)], or raise ValueError."""
    ranges = []
    for part in text.split(','):
        match = STATUS_RANGE.fullmatch(part.strip())
        if not match:
            raise ValueError(part)
        low = int(match[1])
        high = int(match[2] or low)
        if high < low:
            raise ValueError(part)
        ranges.append((low, high))
    return ranges


def alert_key(monitor_id):
    # Webhook keys look like "<source>/<id>", and a source cannot contain ":".
    return f'monitor:{monitor_id}'


def run_check(monitor):
    """Request the site once. Never raises for a site problem: the error is in the result."""
    timeout = monitor['timeout']
    status_code = error = None
    started = time.monotonic()
    try:
        with requests.Session() as session:
            session.max_redirects = MAX_REDIRECTS
            # stream: the status is enough, so the body is never downloaded.
            with session.get(monitor['url'], timeout=timeout, stream=True,
                             headers={'User-Agent': USER_AGENT, 'Cache-Control': 'no-cache'}) as response:
                status_code = response.status_code
    except requests.exceptions.SSLError:
        error = 'tls'
    except requests.exceptions.Timeout:
        error = 'timeout'
    except requests.exceptions.TooManyRedirects:
        error = 'redirects'
    except requests.exceptions.ConnectionError:
        error = 'connection'
    except (requests.exceptions.RequestException, ValueError):
        error = 'invalid'
    elapsed = time.monotonic() - started
    if error is None:
        if elapsed > timeout:
            # The timeout of requests covers each step; redirects can add up to more.
            error = 'timeout'
        elif not any(low <= status_code <= high for low, high in parse_statuses(monitor['expected_status'])):
            error = 'status'
    return {'ok': error is None, 'status_code': status_code, 'error': error,
            'response_ms': round(elapsed * 1000)}


def describe(monitor, check):
    """Alert text. Like the content of every alert, it is not translated."""
    return {
        'status': f"HTTP {check['status_code']}, expected {monitor['expected_status']}",
        'timeout': f"No response within {monitor['timeout']} s",
        'tls': 'TLS certificate or handshake error',
        'connection': 'Could not connect',
        'redirects': f'More than {MAX_REDIRECTS} redirects',
        'invalid': 'Invalid response',
    }[check['error']]


def _alert_event(monitor, check, first_failed_at):
    labels = {'monitor': monitor['name'], 'url': monitor['url']}
    if monitor.get('service'):
        labels[Config.CATALOG_SERVICE_LABELS[0]] = monitor['service']
    return {
        'key': alert_key(monitor['_id']), 'source': 'monitor', 'name': f"{monitor['name']} is down",
        'severity': monitor['severity'], 'summary': describe(monitor, check), 'description': None,
        'url': monitor['url'], 'runbook_url': None, 'labels': labels, 'starts_at': first_failed_at,
    }


def claim_due(now):
    """Take one monitor whose check is due and schedule its next check, or return None.

    The write is atomic, so two workers never take the same check.
    """
    due = monitors.find_one({'enabled': True, 'next_check_at': {'$lte': now}}, sort=[('next_check_at', 1)])
    while due:
        claimed = monitors.find_one_and_update(
            {'_id': due['_id'], 'enabled': True, 'next_check_at': due['next_check_at']},
            {'$set': {'next_check_at': now + timedelta(seconds=due['interval'])}},
            return_document=ReturnDocument.AFTER,
        )
        if claimed:
            return claimed
        due = monitors.find_one({'enabled': True, 'next_check_at': {'$lte': now}}, sort=[('next_check_at', 1)])
    return None


def record_check(monitor, check, now):
    """Store a result and open or close the alert.

    The alert is written before the monitor: if the worker stops in between,
    the next check repeats the step instead of leaving a stuck alert.
    """
    # A result for a monitor edited, paused or deleted during the check no longer applies.
    current = {'_id': monitor['_id'], 'enabled': True, 'revision': monitor['revision']}
    if not monitors.find_one(current, {'_id': 1}):
        return
    key = alert_key(monitor['_id'])
    checks.insert_one({'monitor_id': monitor['_id'], 'at': now, **check,
                       'expires_at': now + timedelta(days=Config.MONITOR_RETENTION_DAYS)})
    changes = {'last_check': {'at': now, **check}}
    if check['ok']:
        if monitor['status'] != 'up':
            close_event(key, now)
        changes.update(status='up', failures=0, first_failed_at=None)
    else:
        failures = monitor['failures'] + 1
        first_failed_at = as_utc(monitor.get('first_failed_at')) or now
        down = failures >= monitor['failure_threshold']
        if down:
            open_event(_alert_event(monitor, check, first_failed_at), now)
        changes.update(status='down' if down else 'failing', failures=failures, first_failed_at=first_failed_at)
    monitors.update_one(current, {'$set': changes})
    if not check['ok'] and not monitors.find_one({'_id': monitor['_id'], 'enabled': True}, {'_id': 1}):
        # Paused or deleted while the alert was being opened: nothing would close it later.
        close_event(key, now, 'alert_closed')


def beat(now):
    worker_state.update_one({'_id': 'worker'}, {'$set': {'seen_at': now}}, upsert=True)


def worker_running(now=None):
    state = worker_state.find_one({'_id': 'worker'})
    return bool(state) and (now or datetime.now(UTC)) - as_utc(state['seen_at']) \
        < timedelta(seconds=WORKER_STALE_SECONDS)


def uptime(ids, since):
    """Share of successful checks and average response time since a moment, per monitor id."""
    rows = checks.aggregate([
        {'$match': {'monitor_id': {'$in': list(ids)}, 'at': {'$gte': since}}},
        {'$group': {'_id': '$monitor_id', 'total': {'$sum': 1},
                    'ok': {'$sum': {'$cond': ['$ok', 1, 0]}},
                    'response_ms': {'$avg': {'$cond': ['$ok', '$response_ms', None]}}}},
    ])
    return {row['_id']: {'ratio': row['ok'] / row['total'], 'total': row['total'],
                         'response_ms': row['response_ms']} for row in rows}
