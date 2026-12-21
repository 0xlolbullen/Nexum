# Operations runbook

For whoever runs Nexum for a company: deploying, upgrading, backing up, monitoring and
recovering. Development setup is in the [README](../README.md); the design is in
[ARCHITECTURE.md](ARCHITECTURE.md). Commands below assume the project's virtual environment
is active (`uv run nexum …` otherwise) or run inside the container
(`docker compose exec app nexum …`).

## 1. Deployment shapes

| Shape | When | Notes |
|---|---|---|
| One container, SQLite in the `/data` volume | one site, up to roughly a hundred employees | the image runs `nexum db upgrade` on start; back up the volume |
| Container + PostgreSQL (`docker-compose.yml`) | anything shared or long-lived | set `NEXUM_SECRET_KEY` before exposing it; PostgreSQL 14 or newer |
| Virtual machine with `uv` | existing Linux estate | `uv sync --extra postgres`, `nexum db upgrade`, then uvicorn behind a reverse proxy (below) |

The scheduled-rule ticker runs inside the web process by default, so the one-container shape
needs nothing else. As soon as you run more than one web process (`--workers N`, or several
replicas), start the web processes with `NEXUM_AUTOMATION_ENABLED=false` and run exactly one
`nexum automations ticker` process beside them, otherwise every process fires the scheduled
rules. Event-driven rules (a shift published, time off requested) run inside whichever web
process handled the request and need no ticker. If you prefer cron, run
`nexum automations run-due` every minute instead of the ticker.

Scaled shape with Docker Compose (`docker-compose.override.yml`): the web service gets
`--workers 4` and `NEXUM_AUTOMATION_ENABLED=false`, and a second service from the same image
runs `nexum automations ticker` with the same environment and `depends_on: [db]`. Section 8
shows what the extra workers buy.

A systemd unit for the VM shape:

```ini
[Unit]
Description=Nexum
After=network-online.target postgresql.service

[Service]
User=nexum
WorkingDirectory=/srv/nexum
EnvironmentFile=/srv/nexum/.env
ExecStartPre=/srv/nexum/.venv/bin/nexum db upgrade
ExecStart=/srv/nexum/.venv/bin/uvicorn nexum.main:app --host 127.0.0.1 --port 8000 \
  --proxy-headers --forwarded-allow-ips 127.0.0.1
Restart=always

[Install]
WantedBy=multi-user.target
```

For the scaled shape add `--workers 4` (one per core) and `NEXUM_AUTOMATION_ENABLED=false` to
the unit above, and run the ticker as `nexum-ticker.service`:

```ini
[Unit]
Description=Nexum automation ticker
After=nexum.service

[Service]
User=nexum
WorkingDirectory=/srv/nexum
EnvironmentFile=/srv/nexum/.env
ExecStart=/srv/nexum/.venv/bin/nexum automations ticker
Restart=always

[Install]
WantedBy=multi-user.target
```

## 2. Production checklist

| Setting | Value | Why |
|---|---|---|
| `NEXUM_SECRET_KEY` | 32+ random bytes (`openssl rand -hex 32`) | signs session cookies; rotating it signs everyone out |
| `NEXUM_ENVIRONMENT` | `production` | secure cookies, no debug output |
| `NEXUM_DATABASE_URL` | PostgreSQL URL for shared installs, a UTF8-encoded database | SQLite allows one writer at a time; a `SQL_ASCII` database makes the driver return bytes and the app fails on start |
| TLS | terminate at the proxy, pass `X-Forwarded-Proto` and `X-Forwarded-For` | password-reset links and the single sign-on redirect use the request's public URL |
| `NEXUM_METRICS_TOKEN` | random string | lets Prometheus scrape `/metrics` without a login |
| `NEXUM_AUTOMATION_WEBHOOKS_ENABLED` | `false` unless rules call webhooks or chat | outbound calls from the automation engine are opt-in |
| E-mail | SMTP host, from-address and notifications on `/settings` | payslips, digests and password resets need it |
| Time zone and currency | `/settings` | schedules and pay periods are interpreted in the company time zone |
| Single sign-on | `NEXUM_OIDC_*` (README, "Single sign-on") | keep one password administrator as a fallback |

Reverse proxy with Caddy (automatic TLS):

```
nexum.example.com {
    reverse_proxy 127.0.0.1:8000
}
```

With nginx, pass `Host`, `X-Forwarded-Proto` and `X-Forwarded-For`, and start uvicorn with
`--proxy-headers --forwarded-allow-ips <proxy ip>`. Check with
`curl -sI https://nexum.example.com/login`: the response carries `content-security-policy`,
`x-frame-options: DENY` and an `x-request-id`.

## 3. Upgrades

1. Take a backup (section 4).
2. Install the new version (`docker compose pull` / `git pull && uv sync --extra postgres`).
3. Apply migrations: `nexum db upgrade` (the container does this on start). `nexum db current`
   shows the schema revision, `nexum db check` confirms models and database agree.
4. Restart and confirm `/healthz` reports the new `version` and `"status": "ok"`.
5. Read `CHANGELOG.md` for configuration changes, then open `/automations/report` once the
   first scheduled rules have run.

Roll back by restoring the backup from step 1 and starting the previous version.
`nexum db downgrade <revision>` exists, but it drops the columns the newer version added, so
prefer the backup.

## 4. Backups and restore

`nexum backup` writes a consistent copy of the database and prunes old copies:

```bash
nexum backup --out /backups --keep 14        # SQLite: online snapshot; PostgreSQL: pg_dump
```

- SQLite copies use the SQLite backup API, so they are safe while the application runs.
  Each copy is checked with `PRAGMA integrity_check` before it counts as a backup. The
  database runs in WAL mode: recent writes live in `nexum.db-wal` next to the file until a
  checkpoint, so never copy the `.db` file alone while the application is up.
- PostgreSQL copies are `pg_dump --format=custom` files; `pg_dump` must be on the `PATH`
  (install `postgresql-client`, or run it from the database container:
  `docker compose exec db pg_dump -U nexum -Fc nexum > nexum-$(date +%F).dump`).
- Schedule it: `17 2 * * * cd /srv/nexum && .venv/bin/nexum backup --out /backups`. In Docker,
  `docker compose exec app nexum backup --out /data/backups` on the host's cron.
- Copy the files off the machine (rsync, rclone or the provider's snapshot) and encrypt them at
  rest: the database holds salaries and personal data. Keep the retention in line with your
  payroll record requirements.

Restore:

1. Stop the application (`docker compose stop app` / `systemctl stop nexum`).
2. `nexum restore /backups/nexum-20260901T021700Z.sqlite3 --yes`. For PostgreSQL the command
   runs `pg_restore --clean --if-exists`; the database must exist and `pg_restore` must be on
   the `PATH`.
3. If the backup predates the running version: `nexum db upgrade`.
4. Start the application, then check `/healthz`, sign in, open the latest pay period and the
   automation report.

Rehearse the restore into a scratch database every quarter
(`NEXUM_DATABASE_URL=sqlite:////tmp/drill.db nexum restore <file> --yes`, then
`nexum db current`). A backup that has never been restored is a hope, not a backup.

## 5. Monitoring

### Health

`GET /healthz` returns JSON: `status` (`ok` or `degraded`, with HTTP 503 when the database is
unreachable), `version`, `database`, `automation_ticker` (`running`, `stopped` or
`disabled`) and `timezone`. Alert when the status code is not 200 or the ticker reads
`stopped` on the replica that should run it.

### Metrics

`GET /metrics` serves Prometheus text format. It is readable by an administrator's browser
session or with `Authorization: Bearer <NEXUM_METRICS_TOKEN>`:

```yaml
scrape_configs:
  - job_name: nexum
    scrape_interval: 30s
    authorization:
      credentials: "<NEXUM_METRICS_TOKEN>"
    static_configs:
      - targets: ["nexum.example.com:443"]
    scheme: https
```

| Metric | Type | Meaning |
|---|---|---|
| `nexum_info{version}` | gauge | running version |
| `nexum_uptime_seconds` | gauge | seconds since the process started |
| `nexum_http_requests_total{method,route,status}` | counter | requests by route template (`/automations/{rule_id}`), not raw path |
| `nexum_http_request_duration_seconds{route}` | histogram | latency buckets from 5 ms to 10 s |
| `nexum_http_requests_in_progress` | gauge | requests being handled right now |
| `nexum_automation_ticker_running` | gauge | 1 when the background ticker thread is alive |
| `nexum_automation_rules{enabled}` | gauge | rules by state |
| `nexum_automation_runs_total{status}` | counter | rule runs recorded in the database, by outcome |
| `nexum_automation_minutes_saved_total` | counter | estimated minutes saved by productive runs |
| `nexum_automation_last_run_timestamp_seconds` | gauge | when a rule last ran (0 when never) |
| `nexum_employees_active` | gauge | active employee records |
| `nexum_pending_approvals{kind}` | gauge | time-off requests, time entries and shift requests waiting for a decision |

Alerts worth having (PromQL):

```
nexum_automation_ticker_running == 0                                            # for 5m
time() - nexum_automation_last_run_timestamp_seconds > 86400                   # no rule ran in a day
increase(nexum_automation_runs_total{status="failed"}[1h]) > 3
sum(rate(nexum_http_requests_total{status=~"5.."}[5m])) / sum(rate(nexum_http_requests_total[5m])) > 0.02
histogram_quantile(0.95, sum by (le) (rate(nexum_http_request_duration_seconds_bucket[5m]))) > 1
```

### Logs

The process logs to stdout: one access line per request
(`GET /schedule -> 200 in 12.3ms [request id]`) and application logs under `nexum.*`.
Every response carries the same id in `X-Request-ID`; an incoming `X-Request-ID` header is
kept, so a proxy can tie its logs to ours. `/healthz` and `/metrics` are not access-logged
when they succeed. Ship stdout to your log system and search by request id when a user
reports an error page (the id is shown on it).

## 6. Routine work

| When | What | Where |
|---|---|---|
| daily | failed automation runs | `/automations/report`, or `nexum automations list` |
| weekly | approvals queue, open shifts for next week | `/approvals`, `/schedule` |
| end of period | close the pay period, send payslips, export the journal | `/payroll` (the close is also a recipe); "E-mail payslips"; `/payroll/{period}/export.se` for the bookkeeping system |
| when people join or leave | create the employee (with or without a login), deactivate leavers | `/employees`; deactivating also disables the login |
| quarterly | restore drill, review admin accounts, rotate the metrics token | section 4; `/settings` |

## 7. Incident playbook

| Symptom | Check | Fix |
|---|---|---|
| 502 from the proxy, `/healthz` unreachable | `docker compose logs app` / `journalctl -u nexum`; disk space | restart; free space (SQLite and backups need headroom) |
| `/healthz` says `"database": "error: …"` | database up? credentials? | fix the database first; the app recovers on its own |
| `automation_ticker: stopped` | the ticker thread raised; stack trace in the logs | restart the process; meanwhile `nexum automations run-due` from a shell |
| a rule fails every run | the run log on the rule page | disable the rule, fix the target (webhook URL, SMTP, missing data), run **Test run**, enable again |
| no e-mails | SMTP settings on `/settings`, `nexum.mailer` log lines, provider rate limits | payslips can be re-sent from the period page once SMTP works |
| nobody can sign in with single sign-on | the provider's status page; clock skew (60 s leeway); redirect URI and client secret unchanged | use password sign-in meanwhile (administrators keep one) |
| the only administrator is locked out | | `nexum create-admin` creates another administrator; or send a reset link from `/forgot` |
| `database is locked` (SQLite) | long exports or two processes on one file | one process per database file; move to PostgreSQL for shared use |
| wrong data after a mistake | the audit trail on the dashboard and on `/settings` | restore the backup into a scratch database, compare, correct by hand; never restore over production without a fresh backup |

## 8. Capacity and load test

`scripts/loadtest.py` drives concurrent virtual users through the main pages after a real
sign-in and reports latency percentiles. Run it against staging after upgrades, or against
production at a quiet hour with a small user count:

```bash
uv run python scripts/loadtest.py --base-url https://nexum.example.com \
  --email ops@example.com --password '…' --users 10 --duration 60 --max-p95-ms 800
```

Reference runs on the demo company (`nexum seed`: three departments, ten employees, four
weeks of shifts, 160 shifts and 30 time entries), SQLite, inside a 4 vCPU container. Times
are milliseconds; "one worker" is `uvicorn nexum.main:app` exactly as the Dockerfile starts
it.

One virtual user, one worker (what a single manager experiences):

| Path | Requests | Errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| `/api/v1/dashboard/admin` | 44 | 0 | 47.9 | 52.6 | 55.8 | 55.8 |
| `/api/v1/employees` | 44 | 0 | 8.5 | 10.0 | 13.5 | 13.5 |
| `/approvals` | 45 | 0 | 13.5 | 14.7 | 16.5 | 16.5 |
| `/automations` | 45 | 0 | 9.8 | 10.9 | 11.4 | 11.4 |
| `/dashboard` | 45 | 0 | 69.6 | 75.0 | 77.6 | 77.6 |
| `/employees` | 45 | 0 | 10.1 | 11.3 | 11.4 | 11.4 |
| `/payroll` | 44 | 0 | 7.8 | 9.3 | 9.7 | 9.7 |
| `/reports` | 45 | 0 | 98.1 | 107.7 | 110.5 | 110.5 |
| `/schedule` | 45 | 0 | 17.7 | 20.2 | 20.5 | 20.5 |

402 requests in 12.1s: 33.4 req/s, p50 13.2 ms, p95 98.8 ms, errors 0 (0.00%)

Ten concurrent users, one worker:

| Path | Requests | Errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| `/api/v1/dashboard/admin` | 36 | 0 | 1309.4 | 1548.6 | 1557.6 | 1557.6 |
| `/api/v1/employees` | 33 | 0 | 115.3 | 171.2 | 193.7 | 193.7 |
| `/approvals` | 33 | 0 | 204.9 | 241.4 | 259.0 | 259.0 |
| `/automations` | 34 | 0 | 260.6 | 327.6 | 354.7 | 354.7 |
| `/dashboard` | 35 | 0 | 1802.8 | 2016.1 | 2084.1 | 2084.1 |
| `/employees` | 32 | 0 | 161.5 | 221.5 | 242.9 | 242.9 |
| `/payroll` | 36 | 0 | 98.3 | 144.6 | 191.7 | 191.7 |
| `/reports` | 35 | 0 | 917.1 | 1015.7 | 1252.0 | 1252.0 |
| `/schedule` | 33 | 0 | 953.5 | 1078.2 | 1092.4 | 1092.4 |

307 requests in 20.4s: 15.0 req/s, p50 269.9 ms, p95 1826.3 ms, errors 0 (0.00%)

One process executes one Python request at a time, so ten people loading report-style pages
queue behind each other: the median grows roughly tenfold and the tails reach two seconds.
Neither SQLite nor the ticker is the limit here: the same run with the ticker disabled, and
again with WAL journaling, came out within noise of this table.

Ten concurrent users, four workers (`--workers 4` and the ticker in its own process, section 1):

| Path | Requests | Errors | p50 ms | p95 ms | p99 ms | max ms |
|---|---:|---:|---:|---:|---:|---:|
| `/api/v1/dashboard/admin` | 292 | 0 | 103.9 | 249.9 | 278.3 | 324.4 |
| `/api/v1/employees` | 291 | 0 | 17.9 | 59.7 | 76.4 | 109.0 |
| `/approvals` | 292 | 0 | 27.4 | 85.6 | 109.3 | 143.0 |
| `/automations` | 293 | 0 | 19.9 | 70.8 | 82.7 | 206.0 |
| `/dashboard` | 293 | 0 | 156.0 | 312.8 | 380.8 | 453.9 |
| `/employees` | 291 | 0 | 20.3 | 68.3 | 88.8 | 119.5 |
| `/payroll` | 291 | 0 | 16.8 | 58.9 | 69.5 | 76.1 |
| `/reports` | 294 | 0 | 195.7 | 386.0 | 440.4 | 476.4 |
| `/schedule` | 291 | 0 | 41.9 | 105.1 | 140.1 | 227.9 |

2628 requests in 20.1s: 130.5 req/s, p50 39.7 ms, p95 277.3 ms, errors 0 (0.00%)

Rules of thumb:

- A small company where one or two managers are signed in at a time is well served by the
  single-process container.
- From about five concurrent users, run one uvicorn worker per CPU core and move the
  scheduled-rule ticker to `nexum automations ticker` (section 1). The pages are CPU-bound,
  so throughput grows almost linearly with cores (15.0 to 130.5 requests per second
  above).
- `/reports`, `/dashboard` and the admin dashboard API are the expensive pages because they
  estimate the open pay period for every employee. Everything else is cheap.
- Several writers at once (a large approvals queue, many clock-ins per minute, more than one
  replica) are where SQLite's single-writer lock shows up: that is the moment to move to
  PostgreSQL, not a particular head count.
- Re-run the script after upgrades and compare with these tables; `--max-p95-ms` and
  `--max-error-rate` turn it into a release gate.

## 9. Security checklist

- Secrets only in the environment or `.env` with restricted permissions; never in the image.
- HTTPS everywhere; `NEXUM_ENVIRONMENT=production` makes session cookies `Secure`.
- Keep the Content-Security-Policy as shipped (`script-src 'self'`); the only script is
  `static/app.js`.
- Sign-in is rate-limited per address and account; CSRF tokens protect every form.
- Review administrators and managers quarterly; deactivate leavers (their logins stop too).
- Personal data: use the employee page's export and anonymise actions for access and erasure
  requests; keep backups encrypted and expire them on schedule.
- Metrics: set `NEXUM_METRICS_TOKEN` and do not expose `/metrics` without it.
