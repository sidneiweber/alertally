
import hmac
import json
import logging
import re
from uuid import uuid4
from datetime import UTC, datetime
from urllib.parse import quote, urlparse

import requests

from flask import Blueprint, current_app, flash, redirect, request, url_for, jsonify, render_template
from flask_babel import gettext as _
from pytz import timezone

from config import Config
from routes.auth import login_required
from utils import aws_alarms, sns
from utils.alert_history import alert_event, incident_opened_at, store_alert
from utils.alert_filters import apply_filters, read_filters
from utils.enrichment import catalog_services, enrich_alerts
from utils.helpers import alerts, alerts_dict, get_session_user
from utils.maintenance import active_windows, window_for, window_rules
from utils.recurrence import RECURRENCE_DAYS, add_recurrence
from utils.snooze import OPTIONS, REASON_LIMIT, active_snooze, snooze_until

alerts_bp = Blueprint('alerts', __name__)
am_logger = logging.getLogger('alertally.alertmanager')
# Alerts shown at first and added by each "show more", up to MAX_LISTED.
PAGE_SIZE = 100
MAX_LISTED = 1000


@alerts_bp.route('/alerts', methods=['GET'])
@login_required
def alerts_list():
    limit = min(max(request.args.get('limit', PAGE_SIZE, type=int), PAGE_SIZE), MAX_LISTED)
    filters = read_filters(request.args)
    now = datetime.now(UTC)
    windows = active_windows()
    compiled = window_rules(windows)
    services = catalog_services()
    # Every open alert is sorted and split first, with few fields, so the alerts
    # in maintenance or snoozed don't take the place of the active ones.
    rows = list(alerts.aggregate([
        {'$match': {'state': 'open'}},
        {'$project': {'labels': 1, 'severity': 1, 'severity_number': 1, 'ack_by': 1, 'snooze': 1,
                      'opened_at': {'$ifNull': ['$opened_at', '$update_at']}}},
        {'$sort': {'severity_number': -1, 'opened_at': 1}},
    ]))
    matching = apply_filters(rows, filters, services, get_session_user().get('email'))
    sections = {'active': [], 'snoozed': [], 'maintenance': []}
    for row in matching:
        row['snooze'] = active_snooze(row, now)
        row['maintenance'] = window_for(row.get('labels'), compiled) if compiled else None
        # Snoozing is a person's choice about this alert, so it comes first.
        sections['snoozed' if row['snooze'] else 'maintenance' if row['maintenance'] else 'active'].append(row)

    shown = [row['_id'] for section in sections.values() for row in section[:limit]]
    documents = {alert['_id']: alert for alert in alerts.find({'_id': {'$in': shown}})}
    # An alert deleted between the two reads is left out.
    pages = {name: [{**documents[row['_id']], **{key: row[key] for key in ('opened_at', 'snooze', 'maintenance')}}
                    for row in section[:limit] if row['_id'] in documents]
             for name, section in sections.items()}
    for page in pages.values():
        enrich_alerts(page, services)
    add_recurrence([alert for page in pages.values() for alert in page], now)
    return render_template('alerts.html', alerts=pages['active'], pages=pages, sections=sections,
                           total=len(sections['active']), filtered_out=len(rows) - len(matching), filters=filters,
                           limit=limit, next_limit=min(limit + PAGE_SIZE, MAX_LISTED), page_size=PAGE_SIZE,
                           max_listed=MAX_LISTED, windows=windows, recurrence_days=RECURRENCE_DAYS,
                           session=get_session_user(), admin_users=Config.ADMIN_USERS)


@alerts_bp.route('/close/<incident_id>', methods=['POST'])
@login_required
def close_alert(incident_id):
    user = get_session_user()
    if user.get('email') not in Config.ADMIN_USERS:
        current_app.logger.warning(f'Close of {incident_id} denied for {user.get("email")}')
        return jsonify({'error': _('Only administrators can close alerts')}), 403
    if request.method == 'POST':
        alerts.update_one(
            {'incident_id': incident_id, 'state': 'open'},
            {'$set': {'state': 'closed'},
             '$push': {'history': alert_event('alert_closed', datetime.now(tz=timezone('UTC')),
                                              user['email'])}}
        )
        flash(_("You have successfully closed the alert."))
        current_app.logger.info(f'Incident {incident_id} closed')
    return redirect(url_for('main.index'))

def _http_url(value):
    """Return value when it is an HTTP(S) link short enough to show, otherwise None."""
    if not isinstance(value, str) or len(value) > 2000:
        return None
    try:
        parsed = urlparse(value.strip())
    except ValueError:
        return None
    return value.strip() if parsed.scheme in ('http', 'https') and parsed.hostname else None


def _same(given, expected):
    """Constant-time comparison that also accepts non-ASCII input."""
    return hmac.compare_digest((given or '').encode(), (expected or '').encode())


def _not_configured(variable):
    """A webhook without credentials refuses deliveries unless explicitly allowed.

    503 makes the sender retry, so no alert is lost while the setting is fixed.
    """
    current_app.logger.error(f'{request.path} refused: set {variable} '
                             'or ALLOW_UNAUTHENTICATED_WEBHOOKS=true')
    return jsonify({'error': 'Webhook credentials are not configured'}), 503


def _check_basic_auth(user, password, variable):
    """None when the request may go on, otherwise the error response."""
    if not user:
        return None if Config.ALLOW_UNAUTHENTICATED_WEBHOOKS else _not_configured(variable)
    auth = request.authorization
    if auth and _same(auth.username, user) and _same(auth.password, password):
        return None
    return 'Unauthorized', 401, {'WWW-Authenticate': 'Basic realm="alertally"'}


def _check_bearer(token, variable):
    """None when the request may go on, otherwise the error response."""
    if not token:
        return None if Config.ALLOW_UNAUTHENTICATED_WEBHOOKS else _not_configured(variable)
    if _same(request.headers.get('Authorization'), f'Bearer {token}'):
        return None
    return jsonify({'error': 'Unauthorized'}), 401


def _gcp_labels(incident, metric):
    """Merge resource, metric and policy labels; policy labels take precedence."""
    labels = {}
    resource = incident.get('resource') or {}
    for source in (resource.get('labels') if isinstance(resource, dict) else None,
                   metric.get('labels'), incident.get('policy_user_labels')):
        if isinstance(source, dict):
            labels.update(source)
    return labels


@alerts_bp.route('/gcp', methods=['POST'])
def parse_request():
    refused = _check_basic_auth(Config.GCP_WEBHOOK_USER, Config.GCP_WEBHOOK_PASSWORD, 'GCP_WEBHOOK_USER')
    if refused:
        return refused

    payload = request.get_json(silent=True)
    incident = payload.get('incident') if isinstance(payload, dict) else None
    if not isinstance(incident, dict) or not incident.get('incident_id'):
        return jsonify({'error': 'Invalid GCP Monitoring payload'}), 400

    incident_id = incident['incident_id']
    severity = _normalize_severity(incident.get('severity'))
    documentation = incident.get('documentation') or {}
    summary = (documentation.get('content') if isinstance(documentation, dict) else None) or 'No documentation'
    metric = incident.get('metric') or {}

    update_data = {
        'source': 'gcp',
        'name': incident.get('condition_name') or incident.get('policy_name') or 'Unnamed alert',
        'state': 'closed' if str(incident.get('state', '')).lower() == 'closed' else 'open',
        'severity': severity,
        'severity_number': alerts_dict[severity],
        'summary': summary,
        'url': incident.get('url'),
        'threshold': incident.get('observed_value', 'Null'),
        'labels': _gcp_labels(incident, metric),
        'update_at': datetime.now(tz=timezone(Config.TIMEZONE)),
    }

    store_alert(incident_id, update_data, incident_opened_at(
        incident_id, incident.get('started_at'), update_data['update_at'],
    ))

    current_app.logger.info(f"GCP incident {incident_id} {update_data['state']}")
    return jsonify({'incident': incident_id, 'state': update_data['state']})


def _normalize_severity(raw, default='Unknown'):
    """Mapeia um texto de severidade (critical, warning...) para as chaves de alerts_dict."""
    raw = str(raw or '').strip().lower()
    mapping = {
        'critical': 'Critical',
        'page': 'Critical',
        'high': 'Error',
        'error': 'Error',
        'warning': 'Warning',
        'warn': 'Warning',
        'medium': 'Warning',
        'info': 'Info',
        'low': 'Info',
        'debug': 'Debug',
        'none': 'No severity',
        'no severity': 'No severity',
    }
    return mapping.get(raw, default)


def _alertmanager_severity(labels):
    """Mapeia o label `severity` do Prometheus para as chaves de alerts_dict."""
    return _normalize_severity(labels.get('severity'))


def _close_previous_alertmanager_occurrences(fingerprint, starts_at, incident_id, now, request_id):
    """A later startsAt proves that an earlier occurrence is no longer firing.

    Do not infer resolution across severities or from absence in a batch.
    Keep ends_at untouched: the actual resolution time was never received.
    """
    try:
        started = datetime.fromisoformat(starts_at.replace('Z', '+00:00'))
        if started.tzinfo is None:
            return
    except (ValueError, TypeError, AttributeError):
        return
    candidates = alerts.find({
        'source': 'alertmanager', 'state': 'open',
        'incident_id': {'$regex': '^am-' + re.escape(fingerprint) + '-'},
    })
    for previous in candidates:
        try:
            previous_start = datetime.fromisoformat(previous['starts_at'].replace('Z', '+00:00'))
            if previous_start >= started:
                continue
        except (KeyError, ValueError, TypeError, AttributeError):
            continue
        result = alerts.update_one(
            {'_id': previous['_id'], 'state': 'open'},
            {'$set': {'state': 'closed', 'closure_reason': 'superseded',
                      'superseded_by': incident_id, 'update_at': now},
             '$push': {'history': alert_event('alert_superseded', now)}},
        )
        if result.modified_count:
            am_logger.warning(
                'Alertmanager previous occurrence superseded: request_id=%s incident_id=%s superseded_by=%s; resolved webhook not received',
                request_id, previous['incident_id'], incident_id,
            )


def _valid_alertmanager(payload):
    """Check the whole batch first, so a bad alert never leaves it half stored."""
    batch = payload.get('alerts') if isinstance(payload, dict) else None
    return isinstance(batch, list) and all(
        isinstance(alert, dict)
        and all(isinstance(alert.get(field) or {}, dict) for field in ('labels', 'annotations'))
        and all(isinstance(alert.get(field) or '', str) for field in ('fingerprint', 'startsAt'))
        for alert in batch
    )


@alerts_bp.route('/alertmanager', methods=['POST'])
def parse_alertmanager():
    request_id = uuid4().hex
    # "Authorization: Bearer <token>" (http_config.authorization no Alertmanager)
    refused = _check_bearer(Config.ALERTMANAGER_TOKEN, 'ALERTMANAGER_TOKEN')
    if refused:
        am_logger.warning('Alertmanager refused request_id=%s', request_id)
        return refused

    payload = request.get_json(silent=True)
    if not _valid_alertmanager(payload):
        am_logger.warning('Alertmanager invalid payload request_id=%s', request_id)
        return jsonify({'error': 'Invalid Alertmanager payload'}), 400

    am_logger.debug('Alertmanager batch %s', json.dumps({
        'request_id': request_id, 'receiver': payload.get('receiver'),
        'groupKey': payload.get('groupKey'), 'groupLabels': payload.get('groupLabels'),
        'status': payload.get('status'), 'alerts_count': len(payload['alerts']),
        'truncatedAlerts': payload.get('truncatedAlerts', 0),
    }))
    if payload.get('truncatedAlerts'):
        am_logger.warning('Alertmanager truncated batch request_id=%s truncatedAlerts=%s; check max_alerts',
                          request_id, payload['truncatedAlerts'])

    processed = []
    for am_alert in payload['alerts']:
        labels = am_alert.get('labels') or {}
        annotations = am_alert.get('annotations') or {}

        fingerprint = am_alert.get('fingerprint')
        if not fingerprint:
            am_logger.warning('Alertmanager alert without fingerprint ignored request_id=%s', request_id)
            continue

        # fingerprint identifica o conjunto de labels; startsAt diferencia cada
        # ocorrência, para que um alerta que dispara de novo vire um novo incidente
        starts_at = am_alert.get('startsAt') or ''
        incident_id = f"am-{fingerprint}-{starts_at}".replace(':', '').replace('.', '')

        severity = _alertmanager_severity(labels)
        state = 'closed' if am_alert.get('status') == 'resolved' else 'open'
        am_logger.debug('Alertmanager alert %s', json.dumps({
            'request_id': request_id, 'incident_id': incident_id,
            'fingerprint': fingerprint, 'startsAt': starts_at,
            'endsAt': am_alert.get('endsAt'), 'status': am_alert.get('status'),
            'state': state, 'labels': labels,
        }))

        update_data = {
            'source': 'alertmanager',
            'name': labels.get('alertname', 'Unnamed alert'),
            'state': state,
            'severity': severity,
            'severity_number': alerts_dict[severity],
            'summary': annotations.get('summary') or annotations.get('description') or 'No documentation',
            'description': annotations.get('description'),
            'runbook_url': _http_url(annotations.get('runbook_url')),
            'url': am_alert.get('generatorURL') or payload.get('externalURL'),
            'threshold': annotations.get('value', 'Null'),
            'labels': labels,
            'starts_at': starts_at,
            'ends_at': am_alert.get('endsAt'),
            'update_at': datetime.now(tz=timezone(Config.TIMEZONE)),
        }

        result = store_alert(incident_id, update_data, incident_opened_at(
            incident_id, starts_at, update_data['update_at'],
        ))
        am_logger.debug('Alertmanager database result %s', json.dumps({
            'request_id': request_id, 'incident_id': incident_id, 'state': state,
            'matched_count': result.matched_count, 'modified_count': result.modified_count,
            'inserted': result.upserted_id is not None,
        }))
        if state == 'closed' and result.upserted_id is not None:
            am_logger.warning(
                'Alertmanager resolved without matching incident: request_id=%s fingerprint=%s startsAt=%s resource=%s service=%s',
                request_id, fingerprint, starts_at, labels.get('resource'), labels.get('service'),
            )
        if state == 'open':
            _close_previous_alertmanager_occurrences(
                fingerprint, starts_at, incident_id, update_data['update_at'], request_id,
            )
        current_app.logger.info(f'Alertmanager incident {incident_id} {state}')
        processed.append(incident_id)

    am_logger.debug('Alertmanager completed request_id=%s processed=%s', request_id, len(processed))
    return jsonify({'processed': len(processed), 'incidents': processed})


# ---------- AWS: CloudWatch Alarm -> SNS -> HTTPS ----------

# Convenção na descrição do alarme: "severity=critical" (ou "severity: critical")
_SEVERITY_TAG = re.compile(r'\bseverity\s*[=:]\s*([a-zA-Z]+)', re.IGNORECASE)


def _aws_alarm_url(alarm_arn, alarm_name):
    # arn:aws:cloudwatch:<região>:<conta>:alarm:<nome>
    parts = alarm_arn.split(':')
    region = parts[3] if len(parts) > 3 else ''
    if not region:
        return None
    return (f"https://{region}.console.aws.amazon.com/cloudwatch/home"
            f"?region={region}#alarmsV2:alarm/{quote(alarm_name, safe='')}")


def _aws_labels(alarm, region):
    trigger = alarm.get('Trigger') or {}
    labels = {
        'account': alarm.get('AWSAccountId'),
        'region': region,
        # Not "namespace": that one qualifies Kubernetes resources in the catalog.
        'aws_namespace': trigger.get('Namespace'),
        'metric': trigger.get('MetricName'),
    }
    for dim in trigger.get('Dimensions') or []:
        name, value = dim.get('name') or dim.get('Name'), dim.get('value') or dim.get('Value')
        if name:
            labels[name] = value
    return {k: v for k, v in labels.items() if v}


@alerts_bp.route('/aws', methods=['POST'])
def parse_aws_sns():
    # O SNS só envia as credenciais depois de receber o desafio 401
    refused = _check_basic_auth(Config.AWS_SNS_USER, Config.AWS_SNS_PASSWORD, 'AWS_SNS_USER')
    if refused:
        return refused

    # O SNS envia JSON com Content-Type text/plain
    try:
        envelope = json.loads(request.get_data(as_text=True))
    except ValueError:
        envelope = None
    if not isinstance(envelope, dict):
        return jsonify({'error': 'Invalid SNS payload'}), 400

    # Type is part of the signed text, so it wins over the header.
    msg_type = envelope.get('Type') or request.headers.get('x-amz-sns-message-type')
    topic_arn = envelope.get('TopicArn', '')
    if Config.AWS_SNS_TOPIC_ARNS and topic_arn not in Config.AWS_SNS_TOPIC_ARNS:
        current_app.logger.warning(f'SNS topic not allowed: {topic_arn}')
        return jsonify({'error': 'Topic not allowed'}), 403

    if Config.AWS_SNS_VERIFY_SIGNATURE and not sns.verify(envelope):
        current_app.logger.warning(f'SNS message with an invalid signature from {topic_arn}')
        return jsonify({'error': 'Invalid SNS signature'}), 403

    if msg_type == 'SubscriptionConfirmation':
        subscribe_url = envelope.get('SubscribeURL', '')
        if not sns.is_sns_url(subscribe_url):
            return jsonify({'error': 'Invalid SubscribeURL'}), 400
        requests.get(subscribe_url, timeout=10).raise_for_status()
        current_app.logger.info(f'SNS subscription confirmed for {topic_arn}')
        return jsonify({'confirmed': topic_arn})

    if msg_type != 'Notification':
        # UnsubscribeConfirmation e afins: nada a fazer
        return jsonify({'ignored': msg_type})

    try:
        alarm = json.loads(envelope.get('Message', ''))
    except ValueError:
        alarm = None
    if not isinstance(alarm, dict) or 'AlarmName' not in alarm:
        # Não é um alarme do CloudWatch. Responde 200 para o SNS não reenviar.
        current_app.logger.warning(f'SNS message ignored (not a CloudWatch alarm) from {topic_arn}')
        return jsonify({'ignored': 'not a CloudWatch alarm'})

    name = alarm['AlarmName']
    alarm_arn = alarm.get('AlarmArn', name)
    new_state = alarm.get('NewStateValue')
    state_time = alarm.get('StateChangeTime', '')
    now = datetime.now(tz=timezone(Config.TIMEZONE))

    if new_state == 'OK':
        aws_alarms.record_ok(alarm_arn, state_time)
        closed = aws_alarms.close_recovered(alarm_arn, state_time, now)
        current_app.logger.info(f'AWS alarm {name} OK, {closed} incident(s) closed')
        return jsonify({'closed': closed})

    if new_state != 'ALARM':
        # INSUFFICIENT_DATA: falta de dados, não é disparo
        return jsonify({'ignored': new_state})

    description = alarm.get('AlarmDescription') or ''
    tag = _SEVERITY_TAG.search(description)
    severity = _normalize_severity(tag.group(1) if tag else None, default='Warning')
    summary = _SEVERITY_TAG.sub('', description).strip(' \n;,-') or alarm.get('NewStateReason') or 'No documentation'

    region = alarm_arn.split(':')[3] if alarm_arn.count(':') >= 3 else None
    # ARN + horário da mudança de estado: reentregas do SNS caem no mesmo incidente
    incident_id = 'aws-' + re.sub(r'[^A-Za-z0-9_-]', '', f"{alarm_arn.split(':')[-1]}-{state_time}")[:200]
    trigger = alarm.get('Trigger') or {}

    update_data = {
        'source': 'aws',
        'name': name,
        'state': 'open',
        'severity': severity,
        'severity_number': alerts_dict[severity],
        'summary': summary,
        'description': alarm.get('NewStateReason'),
        'url': _aws_alarm_url(alarm_arn, name),
        'threshold': trigger.get('Threshold', 'Null'),
        'labels': _aws_labels(alarm, region),
        'aws_alarm_arn': alarm_arn,
        'starts_at': state_time,
        'update_at': now,
    }
    recovered_at = aws_alarms.recovered_after(alarm_arn, state_time)
    if recovered_at:
        # Late or repeated delivery: the alarm is already back to OK.
        aws_alarms.store_recovered(incident_id, update_data, recovered_at)
        current_app.logger.info(f'AWS incident {incident_id} had already recovered')
        return jsonify({'incident': incident_id, 'state': 'closed'})
    store_alert(incident_id, update_data, incident_opened_at(incident_id, state_time, now))
    # An OK handled by another worker meanwhile found nothing to close yet.
    recovered_at = aws_alarms.recovered_after(alarm_arn, state_time)
    if recovered_at:
        aws_alarms.close_recovered(alarm_arn, recovered_at.isoformat(), now)
    current_app.logger.info(f'AWS incident {incident_id} opened')
    return jsonify({'incident': incident_id})


@alerts_bp.route('/ack/<incident_id>', methods=['POST'])
@login_required
def ack_alert(incident_id):
    user = get_session_user()
    
    if request.method == 'POST':
        alert = alerts.find_one({'incident_id': incident_id})
        
        if not alert:
            return jsonify({'error': _('Alert not found')}), 404
            
        now = datetime.now(tz=timezone(Config.TIMEZONE))
        # The ack_by condition makes the first of two simultaneous clicks win.
        result = alerts.update_one(
            {'incident_id': incident_id, 'state': 'open', 'ack_by': None},
            {'$set': {
                'ack_by': user.get('email'),
                'ack_by_name': user.get('name'),
                'ack_at': now,
            },
             '$push': {'history': alert_event('alert_acked', now, user.get('email'))}}
        )
        if not result.modified_count:
            current = alerts.find_one({'incident_id': incident_id}) or alert
            if current.get('state') != 'open':
                return jsonify({'error': _('This alert is already closed.')}), 400
            return jsonify({'error': _('Alert already acknowledged by %(name)s',
                                       name=current.get('ack_by_name') or _('someone'))}), 400

        current_app.logger.info(f'Incident {incident_id} acknowledged by {user.get("email")}')
        
        if request.headers.get('Content-Type') == 'application/json':
            return jsonify({
                'success': True, 
                'message': _('Alert acknowledged by %(name)s', name=user.get('name')),
                'ack_by': user.get('email'),
                'ack_by_name': user.get('name')
            })
        else:
            flash(_("You have successfully acknowledged the alert."))
            return redirect(url_for('main.index'))

@alerts_bp.route('/unack/<incident_id>', methods=['POST'])
@login_required
def unack_alert(incident_id):
    user = get_session_user()
    
    if request.method == 'POST':
        alert = alerts.find_one({'incident_id': incident_id})
        
        if not alert:
            return jsonify({'error': _('Alert not found')}), 404
            
        if alert.get('ack_by') != user.get('email') and user.get('email') not in Config.ADMIN_USERS:
            return jsonify({'error': _('You can only remove your own acknowledgment')}), 403
        
        if alert.get('ack_by'):
            # Only the ACK that was checked above is removed, not one made since.
            alerts.update_one(
                {'incident_id': incident_id, 'ack_by': alert['ack_by']},
                {'$unset': {
                    'ack_by': '',
                    'ack_by_name': '',
                    'ack_at': ''
                },
                 '$push': {'history': alert_event('alert_unacked', datetime.now(tz=timezone(Config.TIMEZONE)),
                                                  user.get('email'))}}
            )

        current_app.logger.info(f'Incident {incident_id} acknowledgment removed by {user.get("email")}')
        
        if request.headers.get('Content-Type') == 'application/json':
            return jsonify({'success': True, 'message': _('Acknowledgment removed')})
        else:
            flash(_("You have successfully removed the acknowledgment."))
            return redirect(url_for('main.index'))

@alerts_bp.route('/count', methods=['GET'])
@login_required
def count_alerts():
    # Snoozed alerts and alerts in a maintenance window don't count.
    now = datetime.now(UTC)
    compiled = window_rules(active_windows())
    rows = alerts.find({'state': 'open'}, {'labels': 1, 'snooze': 1})
    return str(sum(1 for alert in rows if not active_snooze(alert, now)
                   and not window_for(alert.get('labels'), compiled)))


@alerts_bp.route('/snooze/<incident_id>', methods=['POST'])
@login_required
def snooze_alert(incident_id):
    option = request.form.get('until')
    reason = request.form.get('reason', '').strip()
    if option not in OPTIONS:
        return jsonify({'error': _('Invalid selection.')}), 400
    if not reason or len(reason) > REASON_LIMIT:
        return jsonify({'error': _('Enter a reason of up to 300 characters.')}), 400
    user = get_session_user()
    now = datetime.now(UTC)
    until = snooze_until(option, now)
    result = alerts.update_one({'incident_id': incident_id, 'state': 'open'}, {
        '$set': {'snooze': {'until': until, 'reason': reason, 'by': user['email'], 'by_name': user.get('name')}},
        '$push': {'history': {**alert_event('alert_snoozed', now, user['email']), 'until': until, 'reason': reason}},
    })
    if not result.matched_count:
        return jsonify({'error': _('This alert is already closed.')}), 400
    current_app.logger.info(f'Incident {incident_id} snoozed until {until.isoformat()} by {user["email"]}')
    return jsonify({'success': True, 'message': _('Alert snoozed.')})


@alerts_bp.route('/unsnooze/<incident_id>', methods=['POST'])
@login_required
def unsnooze_alert(incident_id):
    user = get_session_user()
    alerts.update_one({'incident_id': incident_id, 'state': 'open', 'snooze': {'$exists': True}}, {
        '$unset': {'snooze': ''},
        '$push': {'history': alert_event('alert_unsnoozed', datetime.now(UTC), user['email'])},
    })
    return jsonify({'success': True, 'message': _('The alert is back in the list.')})
