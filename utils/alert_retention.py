"""Deletes old closed alerts when ALERT_RETENTION_DAYS is set."""
from datetime import timedelta

from config import Config
from utils.helpers import alerts, db


def delete_old_alerts(now):
    """Delete alerts closed for longer than the retention. Returns how many were deleted."""
    if not Config.ALERT_RETENTION_DAYS:
        return 0
    cutoff = now - timedelta(days=Config.ALERT_RETENTION_DAYS)
    return alerts.delete_many({
        'state': 'closed',
        'update_at': {'$lt': cutoff},
        # Closing by hand does not change update_at, only the history.
        'history.at': {'$not': {'$gte': cutoff}},
        # Incidents show their alerts, so those stay.
        '_id': {'$nin': db.operational_incidents.distinct('alert_ids')},
    }).deleted_count
