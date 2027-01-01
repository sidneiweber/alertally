"""Deleting old closed alerts."""
import threading
from datetime import UTC, datetime, timedelta

import pytest

import monitor_worker
from config import Config
from utils.alert_retention import delete_old_alerts
from utils.helpers import db

NOW = datetime.now(UTC)
OLD = NOW - timedelta(days=400)


@pytest.fixture
def stored(alerts):
    """One alert that can be deleted and one for each reason to stay."""
    def add(name, state="closed", update_at=OLD, closed_at=OLD):
        return alerts.insert_one({
            "incident_id": name, "name": name, "state": state, "update_at": update_at,
            "history": [{"kind": "alert_opened", "at": OLD}, {"kind": "alert_closed", "at": closed_at}],
        }).inserted_id
    add("old")
    alerts.insert_one({"incident_id": "old-no-history", "name": "old-no-history", "state": "closed", "update_at": OLD})
    add("open", state="open")
    add("recent", update_at=NOW, closed_at=NOW)
    add("closed-by-hand-today", closed_at=NOW)
    incident = db.operational_incidents.insert_one({"alert_ids": [add("in-incident")], "status": "resolved"})
    yield alerts
    db.operational_incidents.delete_one({"_id": incident.inserted_id})


KEPT = {"open", "recent", "closed-by-hand-today", "in-incident"}


def names(alerts):
    return {alert["name"] for alert in alerts.find()}


def test_keeps_everything_by_default(stored):
    assert Config.ALERT_RETENTION_DAYS == 0
    assert delete_old_alerts(NOW) == 0
    assert stored.count_documents({}) == 6


def test_deletes_only_old_closed_alerts(stored, monkeypatch):
    monkeypatch.setattr(Config, "ALERT_RETENTION_DAYS", 365)
    assert delete_old_alerts(NOW) == 2
    assert names(stored) == KEPT


@pytest.mark.parametrize("days, calls", [(0, 0), (365, 1)])
def test_worker_cleans_up_only_when_enabled(alerts, monkeypatch, days, calls):
    done = []
    monkeypatch.setattr(Config, "ALERT_RETENTION_DAYS", days)
    monkeypatch.setattr(monitor_worker, "delete_old_alerts", lambda now: done.append(now) or 0)
    monkeypatch.setattr(monitor_worker, "TICK_SECONDS", 0.01)
    stop = threading.Event()
    threading.Timer(0.2, stop.set).start()
    monitor_worker.run(stop)
    assert len(done) == calls
