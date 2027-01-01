"""Alert history: open and closed alerts, with search and filters."""
import re
from datetime import UTC, datetime, timedelta

from bson import ObjectId
from flask import Blueprint, render_template, request
from flask_babel import gettext as _

from routes.auth import login_required
from routes.catalog import LABEL_KEY, alert_query, catalog_entries
from utils.enrichment import enrich_alerts
from utils.helpers import alerts, alerts_dict, get_session_user
from utils.recurrence import similar_labels, similar_query

history_bp = Blueprint('history', __name__, url_prefix='/history')
PAGE_SIZE = 50
DAYS = (1, 7, 30, 90, 365)
DEFAULT_DAYS = 30
SEARCH_LIMIT = 200
CLOSING = ('alert_recovered', 'alert_closed', 'alert_superseded')


def _as_utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _read_filters():
    """Filters from the address. An unknown value falls back to "no filter"."""
    args = request.args
    days = args.get('days', DEFAULT_DAYS, type=int)
    return {
        'q': args.get('q', '').strip()[:SEARCH_LIMIT],
        'days': days if days in DAYS or days == 0 else DEFAULT_DAYS,
        'state': args.get('state') if args.get('state') in ('open', 'closed') else '',
        'severity': args.get('severity') if args.get('severity') in alerts_dict else '',
        'source': args.get('source', '')[:40],
        'service': args.get('service', '')[:24],
        'like': args.get('like', '') if ObjectId.is_valid(args.get('like', '')) else '',
    }


def _search(text):
    """"label=value" looks for that exact label; anything else, for text in the name or summary."""
    key, separator, value = text.partition('=')
    if separator and value and LABEL_KEY.fullmatch(key):
        return {f'labels.{key}': value}
    pattern = {'$regex': re.escape(text), '$options': 'i'}
    return {'$or': [{'name': pattern}, {'summary': pattern}]}


def _query(filters, services, now, like=None):
    conditions = [{field: filters[field]} for field in ('state', 'severity', 'source') if filters[field]]
    if filters['q']:
        conditions.append(_search(filters['q']))
    if like:
        conditions.append(similar_query(like))
    if filters['service']:
        conditions.append(alert_query([s for s in services if str(s['_id']) == filters['service']]))
    if filters['days']:
        since = now - timedelta(days=filters['days'])
        # Alerts stored by old versions have no opening time.
        conditions.append({'$or': [{'opened_at': {'$gte': since}},
                                   {'opened_at': {'$exists': False}, 'update_at': {'$gte': since}}]})
    return {'$and': conditions} if conditions else {}


def _add_closing(alert):
    """Add when and how a closed alert ended, and how long its last occurrence lasted."""
    if alert.get('state') != 'closed':
        return
    events = alert.get('history') or []
    closing = next((event for event in reversed(events) if event['kind'] in CLOSING), None)
    if closing is None:
        return
    opening = next((event for event in reversed(events)
                    if event['kind'] == 'alert_opened' and event['at'] <= closing['at']), None)
    # Only the first occurrence can use the opening time reported by the source.
    reopened = sum(event['kind'] == 'alert_opened' for event in events) > 1
    started = opening['at'] if reopened and opening else alert.get('opened_at')
    alert['closing'] = closing
    # The real end of a superseded alert was never received.
    if started and closing['kind'] != 'alert_superseded' and _as_utc(closing['at']) >= _as_utc(started):
        alert['lasted'] = (_as_utc(closing['at']) - _as_utc(started)).total_seconds()


@history_bp.get('')
@login_required
def index():
    filters = _read_filters()
    services = catalog_entries('service')
    like = alerts.find_one({'_id': ObjectId(filters['like'])}) if filters['like'] else None
    if like is None:
        filters['like'] = ''
    query = _query(filters, services, datetime.now(UTC), like)
    total = alerts.count_documents(query)
    pages = max(1, -(-total // PAGE_SIZE))
    page = min(max(request.args.get('page', 1, type=int), 1), pages)
    rows = list(alerts.find(query).sort([('opened_at', -1), ('_id', -1)])
                .skip((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))
    for alert in enrich_alerts(rows, services):
        alert['opened_at'] = alert.get('opened_at') or alert.get('update_at')
        _add_closing(alert)
    sources = sorted(source for source in alerts.distinct('source') if source)
    return render_template(
        'history/index.html', session=get_session_user(), alerts=rows, total=total, page=page, pages=pages,
        filters=filters, like=like, active_filters={key: value for key, value in filters.items() if value != ''},
        like_labels=similar_labels(like) if like else {}, severities=alerts_dict, sources=sources, services=services,
        periods=[*((days, None) for days in DAYS), (0, _('Any time'))],
    )
