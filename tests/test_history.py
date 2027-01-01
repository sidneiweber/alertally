"""Alert history page: filters, search, closing details and pages."""
from datetime import datetime, timedelta, timezone

import pytest

from conftest import login
from utils.helpers import db

NOW = datetime.now(timezone.utc)


def add(alerts, name, age_hours=1, **fields):
    opened = NOW - timedelta(hours=age_hours)
    alerts.insert_one({
        "incident_id": name, "name": name, "source": "aws", "state": "open", "severity": "Critical",
        "severity_number": 5, "summary": "summary of " + name, "labels": {}, "opened_at": opened,
        "update_at": opened, "history": [{"kind": "alert_opened", "at": opened, "actor": None}], **fields,
    })


@pytest.fixture
def page(client, alerts):
    login(client)

    def get(**args):
        response = client.get("/history", query_string=args)
        assert response.status_code == 200
        return response.get_data(as_text=True)
    return get


def shown(html, *names):
    return [name for name in names if f"summary of {name}<" in html]


def test_requires_login(client):
    assert client.get("/history").status_code == 302


def test_filters(page, alerts):
    add(alerts, "Disk")
    add(alerts, "Latency", state="closed", severity="Warning", source="gcp", labels={"env": "prod"})
    add(alerts, "Ancient", age_hours=24 * 60)
    names = ("Disk", "Latency", "Ancient")
    assert shown(page(), *names) == ["Disk", "Latency"]
    assert shown(page(days=0), *names) == list(names)
    assert shown(page(state="closed"), *names) == ["Latency"]
    assert shown(page(severity="Critical"), *names) == ["Disk"]
    assert shown(page(source="gcp"), *names) == ["Latency"]
    assert shown(page(q="dIsK"), *names) == ["Disk"]
    assert shown(page(q="env=prod"), *names) == ["Latency"]
    assert shown(page(q=".*"), *names) == []


def test_service_filter(page, alerts):
    service = db.catalog.insert_one({"kind": "service", "name": "Shop", "rules": [{"app": "shop"}]}).inserted_id
    try:
        add(alerts, "Cart", labels={"app": "shop"})
        add(alerts, "Other")
        assert shown(page(service=str(service)), "Cart", "Other") == ["Cart"]
        assert shown(page(service="unknown"), "Cart", "Other") == []
    finally:
        db.catalog.delete_one({"_id": service})


def test_invalid_filters_are_ignored(page, alerts):
    add(alerts, "Disk")
    html = page(days="x", state="y", severity="z", page="-4")
    assert shown(html, "Disk") == ["Disk"]


def test_old_alert_without_opening_time(page, alerts):
    add(alerts, "Legacy")
    alerts.update_one({}, {"$unset": {"opened_at": "", "history": ""}})
    assert shown(page(), "Legacy") == ["Legacy"]


def test_closing_details_use_the_last_occurrence(page, alerts):
    start = NOW - timedelta(hours=10)
    events = [("alert_opened", 0, None), ("alert_recovered", 60, None),
              ("alert_opened", 300, None), ("alert_closed", 305, "ana@example.com")]
    add(alerts, "Twice", age_hours=10, state="closed", history=[
        {"kind": kind, "at": start + timedelta(minutes=minutes), "actor": actor} for kind, minutes, actor in events])
    html = page()
    assert "Closed by ana@example.com" in html and "Duration: 5min" in html


def test_pages_keep_the_filters(page, alerts):
    for number in range(51):
        add(alerts, f"n{number}", age_hours=number / 10)
    html = page(severity="Critical")
    assert "51 alerts" in html and "Page 1 of 2" in html
    assert "severity=Critical" in html.split('rel="next"')[1][:200]
    assert shown(page(page=2), "n50", "n49") == ["n50"]
    assert shown(page(page=99), "n50") == ["n50"]
