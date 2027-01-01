"""ACK, remoção de ACK e fechamento de alertas pela interface."""
import re
import time
from datetime import datetime, timedelta, timezone

import pytest

from config import Config
from conftest import ADMIN, OTHER_USER, USER, login
from routes.main import _daily_counts
from utils.maintenance import windows


@pytest.fixture
def open_alert(alerts):
    alerts.insert_one({
        "incident_id": "inc-1", "name": "HighCPU", "source": "alertmanager", "state": "open",
        "severity": "Critical", "severity_number": 5, "summary": "cpu", "url": "http://x",
        "update_at": datetime.now(timezone.utc), "labels": {},
    })
    return "inc-1"


def _post_json(client, url, **kw):
    return client.post(url, headers={"Content-Type": "application/json"}, **kw)


def test_alerts_sorted_by_severity_then_oldest_update(client, alerts):
    login(client)
    now = datetime.now(timezone.utc)
    for incident_id, severity, age in (
        ("warning-new", "Warning", 0),
        ("critical-new", "Critical", 1),
        ("warning-old", "Warning", 4),
        ("critical-old", "Critical", 2),
    ):
        alerts.insert_one({
            "incident_id": incident_id, "name": incident_id, "state": "open",
            "severity": severity, "severity_number": 5 if severity == "Critical" else 3,
            "summary": "test", "url": "http://x", "labels": {},
            "update_at": now - timedelta(hours=age),
        })

    response = client.get("/alerts")

    assert response.status_code == 200
    assert re.findall(r'<tr class="alert-row [^"]+" id="alert-([^"]+)"',
                      response.get_data(as_text=True)) == [
        "critical-old", "critical-new", "warning-old", "warning-new",
    ]


def test_ack_and_unack(client, alerts, open_alert):
    login(client)
    resp = _post_json(client, f"/ack/{open_alert}")
    assert resp.status_code == 200 and resp.json["success"]
    assert alerts.find_one({"incident_id": open_alert})["ack_by"] == USER["email"]

    resp = _post_json(client, f"/ack/{open_alert}")
    assert resp.status_code == 400

    resp = _post_json(client, f"/unack/{open_alert}")
    assert resp.status_code == 200
    assert "ack_by" not in alerts.find_one({"incident_id": open_alert})


def test_reports_separate_resource_service_and_source(client, alerts, monkeypatch):
    from routes import main

    login(client)
    for i, (source, labels) in enumerate([
        ('alertmanager', {'resource': 'api-geral', 'service': 'api'}),
        ('alertmanager', {'resource': 'api-geral', 'service': 'api'}),
        ('alertmanager', {'resource': 'api-validation', 'service': 'api'}),
        ('alertmanager', {'resource': 'api-geral', 'service': 'worker'}),
        ('gcp', {'resource': 'api-geral', 'service': 'api'}),
        ('alertmanager', {}),
    ]):
        alerts.insert_one({
            'incident_id': str(i), 'name': 'NodeMemoryUsage', 'source': source,
            'severity': 'Warning', 'severity_number': 3, 'labels': labels,
            'summary': 'Memory usage', 'update_at': datetime.now(timezone.utc),
        })
    context = {}
    render_template = main.render_template

    def capture(template, **kwargs):
        context.update(kwargs)
        return render_template(template, **kwargs)

    monkeypatch.setattr(main, 'render_template', capture)
    response = client.get('/reports')
    assert response.status_code == 200
    assert sorted(r['count'] for r in context['reports']) == [1, 1, 1, 1, 2]
    assert 'resource=api-validation' in response.get_data(as_text=True)
    assert 'service=worker' in response.get_data(as_text=True)


def test_ack_and_unack_are_recorded_in_history(client, alerts, open_alert):
    login(client)
    _post_json(client, f"/ack/{open_alert}")
    _post_json(client, f"/unack/{open_alert}")
    history = alerts.find_one({"incident_id": open_alert})["history"]
    assert [(e["kind"], e["actor"]) for e in history] == [
        ("alert_acked", USER["email"]), ("alert_unacked", USER["email"])]


class _StaleReads:
    """Collection whose first find_one returns the alert as it was before another click."""

    def __init__(self, collection, stale):
        self._collection, self._stale = collection, stale

    def find_one(self, *args, **kwargs):
        if self._stale is not None:
            stale, self._stale = self._stale, None
            return stale
        return self._collection.find_one(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._collection, name)


def test_simultaneous_acks_keep_the_first(client, alerts, open_alert, monkeypatch):
    import routes.alerts
    stale = alerts.find_one({"incident_id": open_alert})
    alerts.update_one({"incident_id": open_alert},
                      {"$set": {"ack_by": OTHER_USER["email"], "ack_by_name": OTHER_USER["name"]}})
    monkeypatch.setattr(routes.alerts, "alerts", _StaleReads(alerts, stale))

    login(client)
    resp = _post_json(client, f"/ack/{open_alert}")
    assert resp.status_code == 400 and OTHER_USER["name"] in resp.json["error"]
    assert alerts.find_one({"incident_id": open_alert})["ack_by"] == OTHER_USER["email"]


def test_unack_does_not_remove_an_ack_made_since(client, alerts, open_alert, monkeypatch):
    import routes.alerts
    alerts.update_one({"incident_id": open_alert}, {"$set": {"ack_by": USER["email"]}})
    stale = alerts.find_one({"incident_id": open_alert})
    # Ana removed her ACK in another tab and Bruno took the alert.
    alerts.update_one({"incident_id": open_alert}, {"$set": {"ack_by": OTHER_USER["email"]}})
    monkeypatch.setattr(routes.alerts, "alerts", _StaleReads(alerts, stale))

    login(client)
    _post_json(client, f"/unack/{open_alert}")
    assert alerts.find_one({"incident_id": open_alert})["ack_by"] == OTHER_USER["email"]


def test_count_requires_login(client, alerts):
    assert client.get("/count").status_code == 302
    login(client)
    assert client.get("/count").data == b"0"


def test_cannot_remove_someone_elses_ack(client, alerts, open_alert):
    login(client)
    _post_json(client, f"/ack/{open_alert}")
    login(client, OTHER_USER)
    assert _post_json(client, f"/unack/{open_alert}").status_code == 403


def test_admin_can_remove_any_ack(client, alerts, open_alert):
    login(client)
    _post_json(client, f"/ack/{open_alert}")
    login(client, ADMIN)
    assert _post_json(client, f"/unack/{open_alert}").status_code == 200


def test_ack_unknown_alert(client, alerts):
    login(client)
    assert _post_json(client, "/ack/missing").status_code == 404


def test_only_admin_can_close(client, alerts, open_alert):
    login(client)
    assert client.post(f"/close/{open_alert}").status_code == 403
    assert alerts.find_one({"incident_id": open_alert})["state"] == "open"

    login(client, ADMIN)
    assert client.post(f"/close/{open_alert}").status_code == 302
    assert alerts.find_one({"incident_id": open_alert})["state"] == "closed"


def test_ack_message_is_translated(client, alerts, open_alert):
    login(client)
    resp = client.post(f"/ack/{open_alert}",
                       headers={"Content-Type": "application/json", "Accept-Language": "es"})
    assert resp.json["message"] == "Alerta reconocida por Ana"


class TestCsrf:
    @pytest.fixture(autouse=True)
    def csrf_on(self, app):
        app.config["WTF_CSRF_ENABLED"] = True

    def test_post_without_token_is_rejected(self, client, alerts, open_alert):
        login(client)
        assert _post_json(client, f"/ack/{open_alert}").status_code == 400
        assert "ack_by" not in alerts.find_one({"incident_id": open_alert})

    def test_post_with_token_from_page_works(self, client, alerts, open_alert):
        login(client)
        html = client.get("/").get_data(as_text=True)
        token = re.search(r'name="csrf-token" content="([^"]+)"', html).group(1)
        resp = client.post(f"/ack/{open_alert}",
                           headers={"Content-Type": "application/json", "X-CSRFToken": token})
        assert resp.status_code == 200

    def test_close_form_carries_token(self, client, alerts, open_alert):
        login(client, ADMIN)
        html = client.get("/alerts").get_data(as_text=True)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
        assert client.post(f"/close/{open_alert}", data={"csrf_token": token}).status_code == 302

    def test_webhooks_are_exempt(self, client, alerts):
        resp = client.post("/alertmanager", json={"alerts": []})
        assert resp.status_code == 200


def test_alert_list_uses_opening_time_after_recent_notification(client, alerts):
    login(client)
    now = datetime.now(timezone.utc)
    for incident_id, opening_age, update_age in [('old', 48, 0), ('new', 2, 1)]:
        alerts.insert_one({
            'incident_id': incident_id, 'name': incident_id, 'state': 'open',
            'severity': 'Warning', 'severity_number': 3, 'summary': 'test',
            'labels': {}, 'url': 'http://x',
            'opened_at': now - timedelta(hours=opening_age),
            'update_at': now - timedelta(hours=update_age),
        })
    response = client.get('/alerts')
    html = response.get_data(as_text=True)
    assert response.status_code == 200
    assert html.index('id="alert-old"') < html.index('id="alert-new"')
    from app import humanize_time
    with client.application.test_request_context():
        assert humanize_time(now - timedelta(hours=48)) in html


def test_csrf_token_outlives_one_hour(client, app, alerts, open_alert, monkeypatch):
    app.config["WTF_CSRF_ENABLED"] = True
    login(client)
    token = re.search(r'name="csrf-token" content="([^"]+)"', client.get("/").get_data(as_text=True))[1]
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + 9 * 3600)
    response = client.post(f"/ack/{open_alert}", json={}, headers={"X-CSRFToken": token})
    assert response.status_code == 200
    assert client.post(f"/unack/{open_alert}", json={}).status_code == 400


def _insert_open(alerts, count, **fields):
    now = datetime.now(timezone.utc)
    alerts.insert_many([{
        "incident_id": f"{fields.get('name', 'n')}-{i}", "name": "n", "state": "open", "severity": "Critical",
        "severity_number": 5, "summary": "s", "url": "http://x", "labels": {}, "update_at": now, **fields,
    } for i in range(count)])


def _rows(html):
    return html.count('<tr class="alert-row')


def test_list_says_when_there_are_more_alerts(client, alerts):
    login(client)
    _insert_open(alerts, 105)
    html = client.get("/alerts").get_data(as_text=True)
    assert _rows(html) == 100
    assert "Showing 100 of 105 active alerts" in html and 'hx-get="/alerts?limit=200"' in html

    html = client.get("/alerts?limit=200").get_data(as_text=True)
    assert _rows(html) == 105 and "Showing" not in html
    # The automatic refresh keeps the larger list.
    assert 'hx-get="/alerts?limit=200"' in html


def test_alerts_in_maintenance_do_not_take_the_place_of_active_ones(client, alerts):
    windows.delete_many({})
    now = datetime.now(timezone.utc)
    windows.insert_one({"title": "W", "starts_at": now - timedelta(hours=1), "ends_at": now + timedelta(hours=1),
                        "rules": [{"env": "test"}], "entry_ids": [], "created_by": "a@example.com"})
    try:
        _insert_open(alerts, 120, name="held", labels={"env": "test"})
        _insert_open(alerts, 3, name="active", severity="Info", severity_number=2)
        login(client)
        html = client.get("/alerts").get_data(as_text=True)
    finally:
        windows.delete_many({})
    assert html.count('id="alert-active-') == 3
    assert "120 alerts in maintenance" in html


def test_cannot_ack_a_closed_alert(client, alerts, open_alert):
    alerts.update_one({"incident_id": open_alert}, {"$set": {"state": "closed"}})
    login(client)
    response = _post_json(client, f"/ack/{open_alert}")
    assert response.status_code == 400 and "already closed" in response.json["error"]
    assert "ack_by" not in alerts.find_one({"incident_id": open_alert})


def test_daily_counts_use_the_configured_time_zone(monkeypatch):
    monkeypatch.setattr(Config, "TIMEZONE", "America/Sao_Paulo")
    # 01:00 UTC on the 10th is 22:00 on the 9th in São Paulo.
    docs = [{"update_at": datetime(2026, 11, 10, 1)}]
    days = _daily_counts(docs, datetime(2026, 11, 8, 12, tzinfo=timezone.utc),
                         datetime(2026, 11, 10, 12, tzinfo=timezone.utc))
    assert [(day["_id"]["day"], day["count"]) for day in days] == [(8, 0), (9, 1), (10, 0)]


def test_pages_load_nothing_from_other_sites(client, alerts):
    login(client)
    for path in ("/", "/reports", "/history", "/catalog"):
        html = client.get(path).get_data(as_text=True)
        assert not re.findall(r'<(?:script|link)[^>]+(?:src|href)="https?://[^"]+', html), path
