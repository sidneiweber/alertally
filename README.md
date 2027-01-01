# Alertally

A web dashboard that brings alerts from several monitoring sources into one place.
Your team sees what is open, acknowledges alerts ("I'm on it") and follows reports
on the most frequent ones.

Supported sources:

- **GCP Cloud Monitoring** (`POST /gcp`)
- **Prometheus Alertmanager** (`POST /alertmanager`) — see [docs/alertmanager.md](docs/alertmanager.md)
- **AWS CloudWatch via SNS** (`POST /aws`) — see [docs/aws.md](docs/aws.md)
- **Any other tool or script** that can send JSON (`POST /events`) — see [docs/webhook.md](docs/webhook.md)

Built with Flask and MongoDB. Google sign-in, with the UI in English, Portuguese and
Spanish (see [docs/i18n.md](docs/i18n.md)).

## Features

- List of open alerts, sorted by severity, then by oldest opening time first within each severity. Repeated notifications
  preserve the opening time shown in the list.
  The alert counter refreshes every minute. The list starts with 100 alerts and can show more, and a warning
  appears when it stops refreshing.
- Labels use a compact, scrollable area so alerts with many labels stay readable.
  When present, `resource` and `service` appear first with visual emphasis.
- **Filters**: the list can be filtered by severity, catalog service, owner and ACK. The filters stay in the address,
  so a filtered list can be bookmarked or shared.
- **Recurrence**: each alert shows how many times it fired in the last 30 days and how long it usually lasts, with a
  link to those firings. Firings are of the same alert when the name, source and identifying labels (such as
  `service`, `instance` or `namespace`) match.
- **Snooze**: takes an alert out of the list and the counter for 1 hour, 4 hours or until 9 am the next day, with a
  reason. It comes back if it is still open, and a new firing ends the snooze. Anyone who can sign in can snooze.
- **ACK**: shows who is handling an alert. Admins can remove other people's ACKs. An alert that fires again starts without an ACK.
- **Close alert**: admins only. Alerts also close on their own when the source reports them as resolved.
- **Service catalog** (`/catalog`): link technical services to alert labels and group them into shared views.
- **Incidents** (`/incidents`): create an incident from an alert, track ownership and confirmed impact, and follow the investigation timeline. See the [catalog and incident guide](docs/plans/2026-11-18-catalogo-e-incidentes-design.md).
- **Alert context**: each alert shows its catalog service, owning team and runbook/dashboard links. A `runbook_url` annotation from Alertmanager takes precedence over the service's runbook.
- **Maintenance windows** (`/maintenance`): admins schedule windows of up to 24 hours for catalog services, groups or label rules. Matching alerts are still stored, but move to a collapsed section of the alert list and leave the counter. Alerts that open during a window are left out of the reports unless you include them.
- **Monitors** (`/monitors`): admins register sites to check periodically. A site that keeps failing opens an alert, which closes when the site recovers. HTTPS sites also get a warning before the certificate expires. See [docs/monitors.md](docs/monitors.md).
- **Alert history** (`/history`): open and closed alerts, with search by text or `label=value` and filters by
  period, state, severity, source and service.
- **Reports** (`/reports`): most frequent alerts and daily counts over the last 1, 7, 15, 30 or 60 days, for everything or for one alert or catalog service.
- Access control by email domain, email list or admin list.

## Screenshots

Active alerts, sorted by severity, with ACK status and a shortcut to open an incident:

![Active alerts list](screenshots/active-alerts.png)

Reports with the most fired alerts, severity breakdown and daily trend:

![Reports page](screenshots/reports.png)

## Running locally

You only need Docker with Compose.

```bash
docker compose -f docker-compose.dev.yaml up --build
```

- App at <http://localhost:5000>, **without Google sign-in** (fixed user `local@example.com`, admin).
- MongoDB at `localhost:27017`.
- The code is copied into the image: run the command again after changing a file. To reload on save
  instead, uncomment the `volumes` lines of the `web` service in `docker-compose.dev.yaml`.

A `.env` file is optional in dev mode. Use one to test webhooks with
authentication (`ALERTMANAGER_TOKEN`, `AWS_SNS_*`, `GCP_WEBHOOK_*`).

> **Fedora / SELinux:** that volume uses `.:/app:z` so the container can read the
> project folder. Without `:z`, the app fails with `Error: Could not import 'app'`.

### Sending a test alert

```bash
curl -X POST http://localhost:5000/alertmanager \
  -H 'Content-Type: application/json' \
  -d '{
    "version": "4",
    "status": "firing",
    "alerts": [{
      "status": "firing",
      "fingerprint": "test-1",
      "labels": {"alertname": "DiskFull", "severity": "critical"},
      "annotations": {"summary": "Disk at 95%"}
    }]
  }'
```

### Without Docker

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements-dev.txt
pybabel compile -d translations
DISABLE_GOOGLE_LOGIN=true flask --app app run --debug
```

Requires MongoDB at `127.0.0.1:27017` (or set `MONGO_URL` / `MONGO_PORT`).

## Tests

```bash
pip install -r requirements-dev.txt
pytest -q tests
```

Tests use `mongomock`, so no running MongoDB is needed. CI
(`.github/workflows/ci.yml`) runs the tests, compiles the translations and builds
the Docker image.

## Production

```bash
cp .env.example .env    # then fill it in
docker compose up -d --build
```

The app runs with gunicorn on port 5000. Put a reverse proxy with HTTPS in front
of it and set `FORCE_HTTPS=true`, so the Google sign-in returns to `https://`
and the session cookie is marked secure.

### Configuration

Everything comes from environment variables (the `.env` file). See
[.env.example](.env.example) for the full list with comments.

| Variable | Required | Purpose |
|---|---|---|
| `SECRET_KEY` | Yes | Signs the session cookie. Generate with `python -c "import secrets; print(secrets.token_hex(32))"`. |
| `CLIENT_ID` / `CLIENT_SECRET` | Yes | Google OAuth. Redirect URI: `https://<your-host>/login/google/authorized`. |
| `ALLOWED_EMAIL_DOMAINS` | One of the three | Domains allowed to sign in (e.g. `example.com`). |
| `ALLOWED_EMAILS` | One of the three | Specific emails allowed to sign in. |
| `ADMIN_EMAILS` | One of the three | Admins: always allowed in, can close alerts and remove other people's ACKs. |
| `TIMEZONE` | No | Time zone for displayed times (default `UTC`). |
| `CATALOG_SERVICE_LABELS` | No | Comma-separated alert labels that name a technical service in the catalog, in priority order (default `service`). The first label present in an alert wins. |
| `CATALOG_AUTO_CREATE` | No | Create catalog services from that label automatically (default `true`). |
| `MAINTENANCE_MAX_HOURS` | No | Longest maintenance window an admin can create, in hours (default `24`). |
| `MONITOR_RETENTION_DAYS` | No | Days to keep the result of each site check (default `30`). |
| `ALERT_RETENTION_DAYS` | No | Delete alerts closed for more than this many days, such as `365` (default `0`: keep forever). Open alerts and alerts linked to an incident are always kept. Runs hourly in the monitor worker. Deleted alerts also leave the history and the reports, which look back up to 120 days. |
| `CATALOG_STALE_DAYS` | No | Days without alerts before a service is flagged as having no recent activity (default `30`). |
| `FORCE_HTTPS` | No | Treat every request as HTTPS when TLS ends at a reverse proxy. Fixes the Google sign-in returning to `http://`. Also turns on `SESSION_COOKIE_SECURE` unless that is set (default `false`). |
| `SESSION_COOKIE_SECURE` | No | `true` when served only over HTTPS (default: the value of `FORCE_HTTPS`). |
| `MONGO_URL` / `MONGO_PORT` | No | Where MongoDB is (Compose already points to `mongo`). |
| `GCP_WEBHOOK_USER` / `GCP_WEBHOOK_PASSWORD` | For `/gcp` | Basic auth for the `/gcp` webhook. |
| `ALERTMANAGER_TOKEN` | For `/alertmanager` | Bearer token required on `/alertmanager`. |
| `ALERTMANAGER_DEBUG` | No | Detailed webhook logs for troubleshooting (default `false`); includes alert labels. |
| `AWS_SNS_USER` / `AWS_SNS_PASSWORD` | For `/aws` | Basic auth for `/aws`. |
| `AWS_SNS_TOPIC_ARNS` | No | Accepted SNS topics for `/aws` (recommended). |
| `AWS_SNS_VERIFY_SIGNATURE` | No | Check the signature of SNS messages (default `true`). |
| `EVENTS_TOKEN` | For `/events` | Bearer token required on the generic webhook. |
| `ALLOW_UNAUTHENTICATED_WEBHOOKS` | No | Accept deliveries on webhooks whose credentials are not set (default `false`, `true` in local development). |
| `DISABLE_GOOGLE_LOGIN` | No | Local development only. **Never use in production.** |

Webhooks skip Google sign-in and use their own credentials instead. A webhook whose
credentials are not set refuses deliveries with `503` (the sender retries later), so
set the credentials of each source you use. `ALLOW_UNAUTHENTICATED_WEBHOOKS=true`
turns this off; use it only on a private network.

## Project layout

```
app.py            # creates the Flask app, registers blueprints, CSRF and i18n
monitor_worker.py # process that checks the sites in /monitors and deletes old alerts
config.py         # configuration read from the environment
docs/             # integration guides (Alertmanager, AWS) and i18n
routes/
  alerts.py       # alert list, ACK, close and webhooks (/gcp, /alertmanager, /aws)
  events.py       # generic webhook (/events)
  history.py      # alert history (/history)
  auth.py         # Google sign-in and logout
  monitors.py     # site monitors (/monitors)
  main.py         # home page, reports and language switch
utils/            # Mongo access, session and i18n helpers
templates/        # HTML pages (Jinja)
static/           # CSS, JS and images
translations/     # pt_BR and es translations
tests/            # pytest + mongomock tests
```

## License

[MIT](LICENSE)
