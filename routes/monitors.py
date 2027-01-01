from datetime import UTC, datetime, timedelta
from urllib.parse import urlsplit

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_babel import gettext as _

from config import Config
from routes.auth import login_required
from routes.catalog import get_document
from utils.enrichment import enrich_alerts
from utils.event_alerts import close_event
from utils.helpers import alerts, get_session_user
from utils.monitors import (
    CERTIFICATE_DAYS, alert_key, as_utc, certificate_days, certificate_key, checks, monitors, parse_statuses, uptime,
    worker_running,
)

monitors_bp = Blueprint('monitors', __name__, url_prefix='/monitors')
SEVERITIES = ['Critical', 'Error', 'Warning', 'Info']
# Field: (lowest, highest) accepted value.
NUMBERS = {'interval': (30, 86400), 'timeout': (1, 60), 'failure_threshold': (1, 10),
           'certificate_days': (0, 90)}
DEFAULTS = {'name': '', 'url': 'https://', 'interval': 60, 'timeout': 10, 'failure_threshold': 3,
            'expected_status': '200-299', 'severity': 'Critical', 'service': '',
            'certificate_days': CERTIFICATE_DAYS}
STRIP_SIZE = 60
RECENT_SIZE = 20


def can_manage():
    return get_session_user().get('email') in Config.ADMIN_USERS


@monitors_bp.app_context_processor
def inject_permissions():
    return {'can_manage_monitors': can_manage}


def _require_admin():
    if not can_manage():
        abort(403)


def _read_number(field):
    low, high = NUMBERS[field]
    try:
        value = int(request.form.get(field, ''))
    except ValueError:
        value = None
    if value is None or not low <= value <= high:
        raise ValueError({
            'interval': _('The interval must be between %(low)d and %(high)d seconds.', low=low, high=high),
            'timeout': _('The timeout must be between %(low)d and %(high)d seconds.', low=low, high=high),
            'failure_threshold': _('The number of failures must be between %(low)d and %(high)d.',
                                   low=low, high=high),
            'certificate_days': _('The certificate warning must be between %(low)d and %(high)d days.',
                                  low=low, high=high),
        }[field])
    return value


def _read_url():
    value = request.form.get('url', '').strip()
    try:
        parsed = urlsplit(value)
        parsed.port  # raises ValueError when out of range
        valid = parsed.scheme in ('http', 'https') and parsed.hostname and len(value) <= 2000 \
            and not any(character.isspace() for character in value)
    except ValueError:
        valid = False
    if not valid:
        raise ValueError(_('Enter a valid HTTP or HTTPS link.'))
    if '@' in parsed.netloc:
        # The URL is shown to everyone who can sign in.
        raise ValueError(_('The URL cannot contain a user or password.'))
    return value


def _read_monitor():
    name = request.form.get('name', '').strip()
    if not name or len(name) > 120:
        raise ValueError(_('Enter a name of up to 120 characters.'))
    values = {'name': name, 'url': _read_url(), **{field: _read_number(field) for field in NUMBERS}}
    if values['timeout'] > values['interval']:
        raise ValueError(_('The timeout cannot be longer than the interval.'))
    values['expected_status'] = request.form.get('expected_status', '').strip()
    try:
        if len(values['expected_status']) > 100:
            raise ValueError
        parse_statuses(values['expected_status'])
    except ValueError:
        raise ValueError(_('Enter the expected status as codes or ranges, such as 200-299,401.'))
    values['severity'] = request.form.get('severity')
    if values['severity'] not in SEVERITIES:
        raise ValueError(_('Invalid selection.'))
    values['service'] = request.form.get('service', '').strip()
    if len(values['service']) > 120:
        raise ValueError(_('Use up to 120 characters for the service.'))
    return values


def _restart():
    """Fields that make the next check start from scratch, right away."""
    return {'status': 'pending', 'failures': 0, 'first_failed_at': None, 'next_check_at': datetime.now(UTC),
            'certificate_checked_at': None}


def _certificate(monitor):
    """Expiry date of the certificate, the days left and whether it is inside the warning period."""
    expires_at = as_utc(monitor.get('certificate_expires_at'))
    days = certificate_days(monitor)
    if not days or expires_at is None:
        return None
    left = expires_at - datetime.now(UTC)
    return {'expires_at': expires_at, 'days': max(left.days, 0), 'warning': left <= timedelta(days=days)}


def _close_alerts(monitor):
    for key in (alert_key(monitor['_id']), certificate_key(monitor['_id'])):
        close_event(key, datetime.now(UTC), 'alert_closed', get_session_user()['email'])


@monitors_bp.get('')
@login_required
def index():
    rows = list(monitors.find().sort('name', 1))
    stats = uptime([row['_id'] for row in rows], datetime.now(UTC) - timedelta(hours=24)) if rows else {}
    for row in rows:
        row['day'] = stats.get(row['_id'])
        row['certificate'] = _certificate(row)
    order = {'down': 0, 'failing': 1, 'pending': 2, 'up': 3}
    rows.sort(key=lambda row: order[row['status']] if row['enabled'] else 4)
    return render_template('monitors/index.html', session=get_session_user(), monitors=rows,
                           stopped=any(row['enabled'] for row in rows) and not worker_running())


@monitors_bp.get('/<monitor_id>')
@login_required
def detail(monitor_id):
    monitor = get_document(monitors, monitor_id)
    now = datetime.now(UTC)
    periods = [(days, uptime([monitor['_id']], now - timedelta(days=days)).get(monitor['_id']))
               for days in (1, 7, 30) if days == 1 or days <= Config.MONITOR_RETENTION_DAYS]
    recent = list(checks.find({'monitor_id': monitor['_id']}).sort('at', -1).limit(STRIP_SIZE))
    opened = enrich_alerts(list(alerts.find({'event_key': {
        '$in': [alert_key(monitor['_id']), certificate_key(monitor['_id'])]}})
                                .sort('opened_at', -1).limit(20)))
    return render_template('monitors/detail.html', session=get_session_user(), monitor=monitor, periods=periods,
                           strip=recent[::-1], recent=recent[:RECENT_SIZE], alerts=opened,
                           certificate=_certificate(monitor), certificate_days=certificate_days(monitor),
                           stopped=monitor['enabled'] and not worker_running())


@monitors_bp.route('/new', methods=['GET', 'POST'])
@monitors_bp.route('/<monitor_id>/edit', methods=['GET', 'POST'])
@login_required
def edit(monitor_id=None):
    _require_admin()
    monitor = get_document(monitors, monitor_id) if monitor_id else None
    form = {**DEFAULTS, **(monitor or {})}
    status = 200
    if request.method == 'POST':
        try:
            values = _read_monitor()
        except ValueError as error:
            form = {**DEFAULTS, **request.form.to_dict()}
            flash(str(error), 'danger')
            status = 400
        else:
            if monitor:
                # A new address has another certificate, and turning the warning off ends its alert.
                forget = values['url'] != monitor['url'] or not certificate_days(values)
                if forget:
                    values.update(certificate_expires_at=None, certificate_alerted_for=None)
                monitors.update_one({'_id': monitor['_id']}, {'$set': {**values, **_restart()},
                                                              '$inc': {'revision': 1}})
                if forget:
                    close_event(certificate_key(monitor['_id']), datetime.now(UTC), 'alert_closed',
                                get_session_user()['email'])
                identifier = monitor['_id']
            else:
                identifier = monitors.insert_one({
                    **values, **_restart(), 'enabled': True, 'revision': 1, 'last_check': None,
                    'created_by': get_session_user()['email'], 'created_at': datetime.now(UTC),
                }).inserted_id
            return redirect(url_for('monitors.detail', monitor_id=identifier))
    return render_template('monitors/edit.html', session=get_session_user(), monitor=monitor, form=form,
                           severities=SEVERITIES, limits=NUMBERS), status


@monitors_bp.post('/<monitor_id>/enabled')
@login_required
def set_enabled(monitor_id):
    _require_admin()
    monitor = get_document(monitors, monitor_id)
    enabled = request.form.get('enabled') == '1'
    monitors.update_one({'_id': monitor['_id']}, {'$set': {'enabled': enabled, 'certificate_alerted_for': None,
                                                           **_restart()},
                                                  '$inc': {'revision': 1}})
    if not enabled:
        _close_alerts(monitor)
    flash(_('Monitor resumed.') if enabled else _('Monitor paused.'), 'success')
    return redirect(url_for('monitors.detail', monitor_id=monitor['_id']))


@monitors_bp.post('/<monitor_id>/delete')
@login_required
def delete(monitor_id):
    _require_admin()
    monitor = get_document(monitors, monitor_id)
    # The monitor goes first: the worker closes the alert of a monitor that is gone.
    monitors.delete_one({'_id': monitor['_id']})
    _close_alerts(monitor)
    checks.delete_many({'monitor_id': monitor['_id']})
    flash(_('Monitor deleted.'), 'success')
    return redirect(url_for('monitors.index'))
