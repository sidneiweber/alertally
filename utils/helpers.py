import logging

from flask import session
from pymongo import MongoClient
from pymongo.errors import PyMongoError

from config import Config

client = MongoClient(
    Config.MONGO_URL,
    Config.MONGO_PORT,
    maxPoolSize=50,  # Pool de conexões
    minPoolSize=10,
    maxIdleTimeMS=30000,
    serverSelectionTimeoutMS=5000,
    connectTimeoutMS=10000,
    socketTimeoutMS=20000,
)
db = client.flask_db
alerts = db.alerts


def create_indexes():
    try:
        # Índice composto para queries mais comuns
        alerts.create_index([("state", 1), ("severity_number", -1), ("update_at", 1)])

        # Índice para incident_id (usado em updates e deletes)
        alerts.create_index("incident_id", unique=True)

        # Histórico de alertas (/history)
        alerts.create_index([("opened_at", -1), ("_id", -1)])

        # Índice para queries de relatório
        alerts.create_index([("update_at", -1), ("name", 1), ("summary", 1)])

        # Uma entrada do catálogo por valor da label de serviço
        db.catalog.create_index("auto_key", unique=True, sparse=True)
        db.catalog_dismissed.create_index("rule", unique=True)
        db.maintenance_windows.create_index([("ends_at", 1), ("starts_at", 1)])
        alerts.create_index("maintenance_id", sparse=True)
        alerts.create_index([("event_key", 1), ("state", 1)], sparse=True)
        db.monitors.create_index([("enabled", 1), ("next_check_at", 1)])
        db.monitor_checks.create_index([("monitor_id", 1), ("at", -1)])
        # Each check carries its own expiry date, so changing the retention needs no index change
        db.monitor_checks.create_index("expires_at", expireAfterSeconds=0)

        logging.info("MongoDB indexes created successfully")
    except PyMongoError as e:
        logging.error(f"Error creating indexes: {e}")


create_indexes()

alerts_dict = {
    "Critical": 5,
    "Error": 4,
    "Warning": 3,
    "Info": 2,
    "Debug": 1,
    "Unknown": 0,
    "No severity": 0,
}


def get_session_user():
    if Config.DISABLE_GOOGLE_LOGIN:
        return {
            "name": "Local user",
            "email": "local@example.com",
            "picture": "/static/images/user.png",
        }
    return session.get("user", {})
