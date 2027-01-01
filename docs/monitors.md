# Site monitors

Alertally can check sites itself, without an external monitoring tool. Admins
register them in **Monitors** (`/monitors`); everyone who can sign in sees the
results.

## Running the worker

The checks run in their own process, `monitor_worker.py`. Both Compose files start
it as the `monitor` service:

```bash
docker compose up -d --build
```

If you use your own Compose file or another platform, run `python monitor_worker.py`
from the same image, with the same environment variables as the web app. The
Monitors page shows a warning when the worker is not running.

## How a check works

- Alertally sends a `GET` and follows up to 5 redirects. The check passes when the
  final status is one of the expected ones and arrives within the timeout. TLS
  certificates must be valid. The page content is not checked.
- After the configured number of failures in a row, an alert opens. Its opening time
  is the first failure. While the site is down, each check updates the alert.
- The first successful check closes the alert. A later failure opens a new one.
- If someone closes the alert while the site is still down, the next check reopens it.
  To stop that, pause the monitor: pausing or deleting it closes its alert.
- The optional service is sent as the first label in `CATALOG_SERVICE_LABELS`, so the
  alert joins the [catalog](../README.md#features) and respects maintenance windows.
- Uptime is the share of checks that passed in the period. Results are kept for
  `MONITOR_RETENTION_DAYS` days (default 30).

## Certificate expiry

For `https` sites, Alertally reads the certificate about once an hour and opens a
**Warning** alert when it expires within the configured number of days (default 14,
`0` turns it off). Monitors created before this option use the default.

- The alert closes when a renewed certificate is found.
- It opens once per certificate: if someone closes it, it does not come back until the
  certificate changes or the monitor is paused and resumed.
- The certificate is the one of the registered address, not of a redirect target.
- It is read through a direct connection, so behind a mandatory HTTP proxy the date
  stays empty.
- A certificate that has already expired makes the site check itself fail.

## Limits

- Requests leave from the Alertally server, and internal addresses are allowed. Only
  admins can register sites, because of that.
- If the Alertally server or its network goes down, its checks stop too. Use an
  external service to watch Alertally itself.
- Alertally shows the alert but does not send it to Slack, email or other channels.
