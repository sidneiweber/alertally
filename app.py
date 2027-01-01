import logging
import sys
from datetime import datetime
from dotenv import load_dotenv

import humanize
from flask import Flask

# Carrega variáveis do arquivo .env
load_dotenv()
from flask_dance.contrib.google import make_google_blueprint
from flask_wtf.csrf import CSRFProtect
from pytz import UTC, timezone

from config import Config
from routes.alerts import alerts_bp
from routes.auth import auth_bp
from routes.catalog import catalog_bp
from routes.events import events_bp
from routes.history import history_bp
from routes.incidents import incidents_bp
from routes.main import main_bp
from routes.maintenance import maintenance_bp
from routes.monitors import monitors_bp
from utils.i18n import activate_humanize, init_i18n

for handler in logging.root.handlers[:]:
    logging.root.removeHandler(handler)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
logging.getLogger('alertally.alertmanager').setLevel(
    logging.DEBUG if Config.ALERTMANAGER_DEBUG else logging.INFO
)


def check_config():
    """Falha cedo quando falta configuração obrigatória."""
    if not Config.SECRET_KEY:
        raise RuntimeError(
            "SECRET_KEY is not set. Generate one with: "
            "python -c \"import secrets; print(secrets.token_hex(32))\""
        )
    if Config.ALLOW_UNAUTHENTICATED_WEBHOOKS and not Config.DISABLE_GOOGLE_LOGIN:
        logging.warning("ALLOW_UNAUTHENTICATED_WEBHOOKS is on: webhooks without credentials accept anyone.")
    elif not Config.ALLOW_UNAUTHENTICATED_WEBHOOKS:
        missing = [name for name, value in (
            ("GCP_WEBHOOK_USER", Config.GCP_WEBHOOK_USER), ("ALERTMANAGER_TOKEN", Config.ALERTMANAGER_TOKEN),
            ("AWS_SNS_USER", Config.AWS_SNS_USER), ("EVENTS_TOKEN", Config.EVENTS_TOKEN),
        ) if not value]
        if missing:
            logging.info("Webhooks refuse deliveries until their credentials are set: %s", ", ".join(missing))
    if Config.DISABLE_GOOGLE_LOGIN:
        logging.warning("DISABLE_GOOGLE_LOGIN is on: anyone can access Alertally. Use it only locally.")
        return
    if not (Config.CLIENT_ID and Config.CLIENT_SECRET):
        raise RuntimeError("CLIENT_ID and CLIENT_SECRET (Google OAuth) are required.")
    if not (Config.ALLOWED_EMAIL_DOMAINS or Config.ALLOWED_EMAILS or Config.ADMIN_USERS):
        logging.warning(
            "No ALLOWED_EMAIL_DOMAINS, ALLOWED_EMAILS or ADMIN_EMAILS set: nobody will be able to log in."
        )


check_config()

class ForceHttps:
    """Marca toda requisição como HTTPS (o TLS termina no proxy reverso)."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        environ["wsgi.url_scheme"] = "https"
        return self.wsgi_app(environ, start_response)


app = Flask(__name__)
app.config.from_object(Config())
if Config.FORCE_HTTPS:
    app.wsgi_app = ForceHttps(app.wsgi_app)
app.logger.handlers = []
app.logger.propagate = True

# Protege os formulários e POSTs da interface. Os webhooks são isentos:
# quem chama é a fonte de alertas, que se autentica de outro jeito.
csrf = CSRFProtect(app)

google_bp = make_google_blueprint(
    client_id=Config.CLIENT_ID,
    client_secret=Config.CLIENT_SECRET,
    scope=[
        "https://www.googleapis.com/auth/userinfo.email",
        "https://www.googleapis.com/auth/userinfo.profile",
        "openid",
    ],
    # Mostra o seletor de contas: permite trocar de conta depois de um acesso negado
    reprompt_select_account=True,
    redirect_to="auth.google_authorized",
)
app.register_blueprint(google_bp, url_prefix="/login")
app.register_blueprint(main_bp)
app.register_blueprint(alerts_bp)
app.register_blueprint(auth_bp)
app.register_blueprint(catalog_bp)
app.register_blueprint(events_bp)
app.register_blueprint(history_bp)
app.register_blueprint(incidents_bp)
app.register_blueprint(maintenance_bp)
app.register_blueprint(monitors_bp)

for webhook in ("parse_request", "parse_alertmanager", "parse_aws_sns"):
    csrf.exempt(f"routes.alerts.{webhook}")
csrf.exempt("routes.events.receive_events")

init_i18n(app)


@app.template_filter("operation_time")
def operation_time(value):
    if value.tzinfo is None:
        value = UTC.localize(value)
    return value.astimezone(timezone(Config.TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S %Z")


@app.template_filter("humanize_time")
def humanize_time(value):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = UTC.localize(value)

    # Converte para o fuso configurado
    tz = timezone(Config.TIMEZONE)
    local_dt = value.astimezone(tz)

    now = datetime.now(tz)
    activate_humanize()
    return humanize.naturaltime(now - local_dt)


if __name__ == "__main__":
    app.run(debug=True)
