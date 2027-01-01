"""Active list: filters, recurrence and snooze. Reports: filters."""
import re
from datetime import UTC, datetime, timedelta

import pytest
from conftest import OTHER_USER, USER, login

from config import Config
from utils.helpers import db
from utils.snooze import snooze_until

NOW = datetime.now(UTC)


def add(alerts, name, opened=NOW, **fields):
    alerts.insert_one({
        "incident_id": fields.pop("incident_id", name), "name": name, "source": "aws", "state": "open",
        "severity": "Critical", "severity_number": 5, "summary": "s", "labels": {}, "opened_at": opened,
        "update_at": opened, "history": [{"kind": "alert_opened", "at": opened, "actor": None}], **fields})


def listed(client, **args):
    """Alerts in the main part of the list."""
    html = client.get("/alerts", query_string=args).get_data(as_text=True)
    return re.findall(r'<tr class="alert-row sev-\w+" id="alert-([^"]+)"', html)


@pytest.fixture
def shop():
    identifier = db.catalog.insert_one({"kind": "service", "name": "Shop", "owner": "Payments",
                                        "rules": [{"app": "shop"}]}).inserted_id
    yield str(identifier)
    db.catalog.delete_one({"_id": identifier})


# Filters

def test_filters(client, alerts, shop):
    login(client)
    add(alerts, "cart", labels={"app": "shop"}, ack_by=USER["email"], ack_at=NOW)
    add(alerts, "disk", severity="Warning", severity_number=3, ack_by=OTHER_USER["email"], ack_at=NOW)
    add(alerts, "cpu")
    assert listed(client) == ["cart", "cpu", "disk"]
    assert listed(client, severity="Warning") == ["disk"]
    assert listed(client, service=shop) == listed(client, owner="Payments") == ["cart"]
    assert listed(client, ack="none") == ["cpu"]
    assert listed(client, ack="mine") == ["cart"]
    assert listed(client, severity="bogus", ack="bogus") == ["cart", "cpu", "disk"]


def test_empty_filter_result_is_not_all_clear(client, alerts):
    login(client)
    add(alerts, "cpu")
    html = client.get("/alerts?severity=Info").get_data(as_text=True)
    assert "All clear" not in html and "1 open alert is hidden by the filters." in html


def test_refresh_and_show_more_keep_the_filters(client, alerts):
    login(client)
    for number in range(101):
        add(alerts, f"n{number}")
    html = client.get("/alerts?severity=Critical").get_data(as_text=True)
    assert 'hx-get="/alerts?severity=Critical"' in html
    assert 'hx-get="/alerts?limit=200&amp;severity=Critical"' in html
    assert 'hx-get="/alerts?severity=Critical"' in client.get("/?severity=Critical").get_data(as_text=True)


# Recurrence

def test_recurrence_counts_the_same_alert_only(client, alerts):
    login(client)
    for days in (2, 5):
        start = NOW - timedelta(days=days)
        add(alerts, "cpu", opened=start, incident_id=f"past-{days}", state="closed", labels={"instance": "vm-1"},
            history=[{"kind": "alert_opened", "at": start}, {"kind": "alert_recovered", "at": start + timedelta(minutes=10)}])
    add(alerts, "cpu", opened=NOW - timedelta(days=40), incident_id="too-old", state="closed", labels={"instance": "vm-1"})
    add(alerts, "cpu", incident_id="now", labels={"instance": "vm-1"})
    add(alerts, "cpu", incident_id="other-host", labels={"instance": "vm-2"})
    html = client.get("/alerts").get_data(as_text=True)
    assert html.count("3 times in 30 days") == 1 and html.count("First time in 30 days") == 1
    assert html.count("usually lasts 10min") == 1

    link = re.search(r'href="(/history\?[^"]*like=[^"]+)"', html)[1].replace("&amp;", "&")
    page = client.get(link).get_data(as_text=True)
    assert "3 alerts" in page and "Only firings of this alert" in page


def test_history_ignores_an_unknown_similar_alert(client, alerts):
    login(client)
    add(alerts, "cpu")
    for value in ("x", "0" * 24):
        assert "1 alert<" in client.get(f"/history?like={value}").get_data(as_text=True)


# Snooze

def snooze(client, incident_id="cpu", **data):
    return client.post(f"/snooze/{incident_id}", data={"until": "1h", "reason": "Known issue", **data})


def test_snooze_leaves_list_and_counter_then_returns(client, alerts):
    login(client)
    add(alerts, "cpu")
    add(alerts, "disk")
    assert snooze(client).json["success"]
    assert listed(client) == ["disk"] and client.get("/count").text == "1"
    html = client.get("/alerts").get_data(as_text=True)
    assert "1 snoozed alert" in html and "Known issue" in html and "snoozed-row" in html
    event = alerts.find_one({"name": "cpu"})["history"][-1]
    assert (event["kind"], event["actor"], event["reason"]) == ("alert_snoozed", USER["email"], "Known issue")

    alerts.update_one({"name": "cpu"}, {"$set": {"snooze.until": NOW - timedelta(seconds=1)}})
    assert sorted(listed(client)) == ["cpu", "disk"] and client.get("/count").text == "2"


def test_unsnooze(client, alerts):
    login(client)
    add(alerts, "cpu")
    snooze(client)
    assert client.post("/unsnooze/cpu").json["success"]
    assert listed(client) == ["cpu"]
    assert alerts.find_one()["history"][-1]["kind"] == "alert_unsnoozed"


def test_snooze_validation(client, alerts):
    add(alerts, "cpu")
    assert snooze(client).status_code == 302
    login(client)
    for data in ({"until": "9h"}, {"reason": " "}, {"reason": "x" * 301}):
        assert snooze(client, **data).status_code == 400
    alerts.update_one({}, {"$set": {"state": "closed"}})
    assert snooze(client).status_code == 400
    assert "snooze" not in alerts.find_one()


def test_snooze_until_tomorrow_uses_the_time_zone(monkeypatch):
    monkeypatch.setattr(Config, "TIMEZONE", "America/Sao_Paulo")
    # 01:00 UTC on the 10th is still the 9th in São Paulo.
    assert snooze_until("tomorrow", datetime(2026, 11, 10, 1, tzinfo=UTC)) == datetime(2026, 11, 10, 12, tzinfo=UTC)


def test_new_firing_ends_the_snooze(client, alerts):
    login(client)

    def send(status):
        client.post("/alertmanager", json={"alerts": [{
            "status": status, "fingerprint": "f", "startsAt": "2026-11-01T10:00:00Z", "labels": {"alertname": "A"}}]})
    send("firing")
    snooze(client, alerts.find_one()["incident_id"])
    send("firing")
    assert alerts.find_one()["snooze"]
    send("resolved")
    send("firing")
    assert "snooze" not in alerts.find_one()


def test_snooze_appears_in_the_incident_timeline(client, alerts):
    login(client)
    add(alerts, "cpu")
    snooze(client)
    identifier = alerts.find_one()["_id"]
    try:
        client.post(f"/incidents/new/{identifier}", data={"title": "T", "severity": "Critical"})
        page = client.get(f"/incidents/{identifier}").get_data(as_text=True)
        assert "Snoozed the alert" in page and ": Known issue" in page
    finally:
        db.operational_incidents.delete_one({"_id": identifier})


# Reports

def ranked(client, **args):
    html = client.get("/reports", query_string=args).get_data(as_text=True)
    return sorted(re.findall(r'<span class="name mono">([^<]+)</span>', html)), html


def test_report_filters(client, alerts, shop):
    login(client)
    add(alerts, "Cart errors", labels={"app": "shop"})
    add(alerts, "Cart slow")
    add(alerts, "Disk")
    assert ranked(client)[0] == ["Cart errors", "Cart slow", "Disk"]
    assert ranked(client, alert="cart")[0] == ["Cart errors", "Cart slow"]
    assert ranked(client, service=shop)[0] == ["Cart errors"]
    names, html = ranked(client, service=shop, alert="disk")
    assert names == []
    # Period links keep the filters.
    assert f"days=30&amp;alert=disk&amp;service={shop}" in html
