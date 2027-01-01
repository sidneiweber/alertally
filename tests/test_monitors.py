"""Site monitors: check, alert lifecycle, worker claims and pages."""
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from conftest import ADMIN, login

import monitor_worker
from routes.maintenance import windows
from utils import monitors as service
from utils.helpers import db
from utils.monitors import alert_key, checks, claim_due, monitors, parse_statuses, record_check, run_check

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
OK = {'ok': True, 'status_code': 200, 'error': None, 'response_ms': 50}
FAILED = {'ok': False, 'status_code': 503, 'error': 'status', 'response_ms': 50}
FORM = {'name': 'Shop', 'url': 'https://shop.example.com/health', 'interval': '60', 'timeout': '10',
        'failure_threshold': '2', 'expected_status': '200-299', 'severity': 'Error', 'service': ''}


@pytest.fixture(autouse=True)
def clean(alerts):
    collections = (monitors, checks, service.worker_state, db.catalog, windows)
    for collection in collections:
        collection.delete_many({})
    yield
    for collection in collections:
        collection.delete_many({})


@pytest.fixture
def admin(client):
    login(client, ADMIN)
    return client


@pytest.fixture
def site():
    """A local site whose path is the status it answers with."""
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.strip('/')
            if path == 'slow':
                release.wait(5)
                path = '200'
            self.send_response(302 if path in ('loop', 'moved') else int(path))
            if path in ('loop', 'moved'):
                self.send_header('Location', '/loop' if path == 'loop' else '/200')
            self.send_header('Content-Length', '0')
            self.end_headers()

        def log_message(self, *args):
            pass

    release = threading.Event()
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_port}'
    release.set()
    server.shutdown()
    server.server_close()


def create(client, **fields):
    response = client.post('/monitors/new', data={**FORM, **fields})
    assert response.status_code == 302, response.data
    return monitors.find_one({'name': fields.get('name', 'Shop')})


def record(check, minutes=0):
    record_check(monitors.find_one({}), check, NOW + timedelta(minutes=minutes))
    return monitors.find_one({})


# The check

def test_parse_statuses():
    assert parse_statuses('200-299, 401') == [(200, 299), (401, 401)]
    for text in ('', '200,', '299-200', '99', '600', 'ok'):
        with pytest.raises(ValueError):
            parse_statuses(text)


@pytest.mark.parametrize('path, expected, error, code', [
    ('200', '200-299', None, 200),
    ('moved', '200-299', None, 200),
    ('401', '200-299,401', None, 401),
    ('503', '200-299', 'status', 503),
    ('loop', '200-299', 'redirects', None),
    ('slow', '200-299', 'timeout', None),
])
def test_run_check(site, path, expected, error, code):
    result = run_check({'url': f'{site}/{path}', 'timeout': 0.5, 'expected_status': expected})
    assert (result['ok'], result['error'], result['status_code']) == (error is None, error, code)


@pytest.mark.parametrize('raised, error', [
    (requests.exceptions.SSLError, 'tls'),
    (requests.exceptions.ConnectTimeout, 'timeout'),
    (requests.exceptions.ConnectionError, 'connection'),
    (requests.exceptions.InvalidURL, 'invalid'),
])
def test_run_check_errors(monkeypatch, raised, error):
    def fail(*args, **kwargs):
        raise raised()
    monkeypatch.setattr(requests.Session, 'get', fail)
    monitor = {'url': 'https://x.example.com', 'timeout': 5, 'expected_status': '200'}
    result = run_check(monitor)
    assert result['error'] == error and not result['ok']
    assert service.describe(monitor, result)


# Alerts

def test_alert_opens_after_threshold_and_closes_on_recovery(admin, alerts):
    monitor = create(admin, service='shop')
    assert record(FAILED)['status'] == 'failing'
    assert alerts.count_documents({}) == 0

    assert record(FAILED, 1)['status'] == 'down'
    alert = alerts.find_one({})
    assert alert['state'] == 'open' and alert['source'] == 'monitor' and alert['severity'] == 'Error'
    assert alert['event_key'] == alert_key(monitor['_id'])
    assert alert['summary'] == 'HTTP 503, expected 200-299'
    assert alert['labels'] == {'monitor': 'Shop', 'url': FORM['url'], 'service': 'shop'}
    assert alert['opened_at'].replace(tzinfo=UTC) == NOW
    assert db.catalog.find_one({'name': 'shop'})

    record(FAILED, 2)
    assert alerts.count_documents({}) == 1

    assert record(OK, 3)['status'] == 'up'
    alert = alerts.find_one({})
    assert alert['state'] == 'closed'
    assert [event['kind'] for event in alert['history']] == ['alert_opened', 'alert_recovered']

    record(FAILED, 4)
    record(FAILED, 5)
    assert alerts.count_documents({}) == 2


def test_success_resets_the_failure_count(admin, alerts):
    create(admin)
    for minute, check in enumerate((FAILED, OK, FAILED)):
        record(check, minute)
    assert alerts.count_documents({}) == 0


def test_alert_closed_by_hand_reopens_while_down(admin, alerts):
    create(admin, failure_threshold='1')
    record(FAILED)
    admin.post(f"/close/{alerts.find_one({})['incident_id']}")
    assert alerts.find_one({})['state'] == 'closed'
    record(FAILED, 1)
    assert alerts.count_documents({}) == 1 and alerts.find_one({})['state'] == 'open'


def test_edit_keeps_open_alert_until_next_check(admin, alerts):
    monitor = create(admin, failure_threshold='1')
    record(FAILED)
    admin.post(f"/monitors/{monitor['_id']}/edit", data={**FORM, 'url': 'https://new.example.com'})
    assert alerts.find_one({})['state'] == 'open'
    record(OK, 1)
    assert alerts.find_one({})['state'] == 'closed'


@pytest.mark.parametrize('action, data', [('enabled', {'enabled': '0'}), ('delete', {})])
def test_pause_and_delete_close_the_alert(admin, alerts, action, data):
    monitor = create(admin, failure_threshold='1')
    record(FAILED)
    assert admin.post(f"/monitors/{monitor['_id']}/{action}", data=data).status_code == 302
    alert = alerts.find_one({})
    assert alert['state'] == 'closed'
    assert alert['history'][-1]['kind'] == 'alert_closed' and alert['history'][-1]['actor'] == ADMIN['email']
    # A check that was already running no longer counts.
    record_check(monitor, FAILED, NOW)
    assert alerts.count_documents({'state': 'open'}) == 0
    assert claim_due(datetime.now(UTC) + timedelta(days=1)) is None


def test_monitor_deleted_while_alert_opens(admin, alerts, monkeypatch):
    monitor = create(admin, failure_threshold='1')
    original = service.open_event

    def open_then_delete(*args):
        original(*args)
        monitors.delete_one({'_id': monitor['_id']})
    monkeypatch.setattr(service, 'open_event', open_then_delete)
    record_check(monitor, FAILED, NOW)
    assert alerts.find_one({})['state'] == 'closed'


# The worker

def test_claim_schedules_the_next_check(admin):
    create(admin)
    now = datetime.now(UTC)
    assert claim_due(now)['name'] == 'Shop'
    assert claim_due(now) is None
    assert claim_due(now + timedelta(seconds=59)) is None
    assert claim_due(now + timedelta(seconds=60))


def test_worker_runs_due_checks(admin, alerts, site):
    create(admin, url=f'{site}/503', failure_threshold='1')
    create(admin, name='Blog', url=f'{site}/200')
    stop = threading.Event()
    worker = threading.Thread(target=monitor_worker.run, args=(stop,))
    worker.start()
    for _ in range(50):
        if checks.count_documents({}) == 2:
            break
        stop.wait(0.1)
    stop.set()
    worker.join(10)
    assert {row['name']: row['status'] for row in monitors.find()} == {'Shop': 'down', 'Blog': 'up'}
    assert alerts.count_documents({'state': 'open'}) == 1
    assert service.worker_running()


# Pages

def test_only_admins_manage(client):
    login(client)
    assert client.get('/monitors').status_code == 200
    assert client.get('/monitors/new').status_code == 403
    assert client.post('/monitors/new', data=FORM).status_code == 403
    identifier = monitors.insert_one({'name': 'Shop'}).inserted_id
    for path in ('edit', 'enabled', 'delete'):
        assert client.post(f'/monitors/{identifier}/{path}', data=FORM).status_code == 403
    assert monitors.count_documents({}) == 1


def test_login_is_required(client):
    assert client.get('/monitors').status_code == 302


@pytest.mark.parametrize('fields', [
    {'name': ''}, {'url': 'ftp://example.com'}, {'url': 'https://'}, {'url': 'https://user:pass@example.com'},
    {'url': 'https://example.com:99999'}, {'interval': '5'}, {'interval': 'x'}, {'timeout': '0'},
    {'interval': '30', 'timeout': '40'}, {'failure_threshold': '0'}, {'expected_status': 'ok'},
    {'severity': 'Unknown'}, {'service': 'x' * 121},
])
def test_invalid_form(admin, fields):
    response = admin.post('/monitors/new', data={**FORM, **fields})
    assert response.status_code == 400 and b'alert-danger' in response.data
    assert monitors.count_documents({}) == 0


def test_pages_show_status_uptime_and_worker_warning(admin):
    monitor = create(admin)
    now = datetime.now(UTC)
    for check in (OK, OK, FAILED):
        record_check(monitors.find_one({}), check, now)
    page = admin.get('/monitors').data.decode()
    assert '66.66%' in page and 'Failing' in page and 'worker is not running' in page
    detail = admin.get(f"/monitors/{monitor['_id']}").data.decode()
    assert 'Unexpected status: HTTP 503' in detail and '66.66%' in detail
    service.beat(now)
    assert 'worker is not running' not in admin.get('/monitors').data.decode()
    assert admin.get(f"/monitors/{monitor['_id']}/edit").status_code == 200


def test_alert_list_shows_monitor_alert(admin):
    create(admin, failure_threshold='1')
    record(FAILED)
    assert b'Shop is down' in admin.get('/alerts').data
