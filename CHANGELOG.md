# Changelog

## 0.3.0 - 2026-12-21

### Insights
- `/reports`: labour cost per department and month against a monthly budget (payslips when the period is computed, live estimates otherwise), overtime and premium hours trend, absence and sick-leave rates, and a coverage heatmap (staffed vs template headcount per hour) for the coming days. Filters by months, days and department.
- Department budgets: `monthly_budget` on departments (migration 0002), editable on the reports page and with `PATCH /api/v1/departments/{id}`.
- JSON and CSV endpoints: `/api/v1/reports/labour-cost[.csv]`, `/api/v1/reports/absence[.csv]`, `/api/v1/reports/coverage`.
- `email_report` action and the `weekly-insight-digest` recipe send managers a plain-text digest every Monday.
- Dashboard tile for this month's labour cost against budget.
- Tests pin the clock (`nexum.models.types.freeze_time`) so the suite does not depend on the real date.

### Fixed
- Payroll counted a published shift twice when it crossed Sunday midnight or a pay-period boundary (once in each week or period). Paid time is now attributed to the week and period the shift starts in; an approved time entry linked to a shift follows that shift, so a clock-in a few minutes after midnight no longer moves the pay. Payslip estimates also load each employee's time with a handful of queries instead of a pair per week, which makes the dashboard and the reports pages about twice as fast.

### Operations
- `nexum backup` writes a consistent copy of the database (SQLite backup API with an integrity check, or `pg_dump`) and prunes old copies; `nexum restore` puts one back.
- `/metrics` in Prometheus text format: requests and latency histograms per route template, automation rules, runs, minutes saved and ticker state, active employees and the approval backlog. Readable by administrators or with `NEXUM_METRICS_TOKEN`.
- `/healthz` and `/metrics` are no longer access-logged when they succeed.
- `nexum automations ticker` runs the scheduled-rule ticker as its own process, so the web app can run with several uvicorn workers (`NEXUM_AUTOMATION_ENABLED=false` there). File-based SQLite databases now use WAL journaling.
- `scripts/loadtest.py` drives concurrent signed-in users through the main pages and reports latency percentiles; `docs/OPERATIONS.md` is the runbook (deployment, checklist, upgrades, backups, monitoring, incidents, security).

### Single sign-on
- Sign in through any OpenID Connect provider (Microsoft Entra ID, Google Workspace, Okta, Keycloak, ...): authorization code flow with PKCE, ID tokens verified against the provider's keys, accounts matched by e-mail and pinned to the provider's subject on first use. Optional domain allow-list and automatic logins for existing employee records. Configured with the `NEXUM_OIDC_*` variables; password sign-in remains as a fallback.

### Automation editor
- Rules are built from rows: a field/operator/value row per condition (with suggestions and plain-language operators, any/all matching) and a block per action whose parameter fields follow the chosen action. Values are typed automatically (numbers, booleans, lists). JSON remains available under *Advanced* and is used for nested conditions.
- Rule pages describe conditions and actions in words; the JSON definition folds away.

### Payroll documents and bookkeeping
- Payslips as PDF: per payslip, per period (one page each) and for employees on *My pay*; a dependency-free PDF writer (`nexum.services.pdf`).
- Payslips by e-mail: `POST /payroll/{id}/email`, `POST /api/v1/payroll/periods/{id}/email`, the `email_payslips` action and the opt-in `payslip-emails` recipe (fires on `pay_period.closed`). Each payslip remembers when it was sent, so re-runs only send what is missing.
- Bookkeeping journal per closed period (wages per account and cost centre, accrued wages, employer contributions) with SIE 4 and CSV downloads: `/payroll/{id}/journal`, `/api/v1/payroll/periods/{id}/export.se`, `.../journal`.
- Settings → Bookkeeping: organisation number, employer contribution rate and BAS account numbers (migration 0003).
- E-mail attachments in the mailer; recipes can ship disabled (`"enabled": false`).

## 0.2.0 - 2026-09-07

Databases created by 0.1.0 have no migration history; recreate them (`nexum init-db --drop`)
or stamp them by hand. From now on `nexum db upgrade` applies schema changes.

### Operate safely
- Company settings (name, time zone, currency, payroll rules, e-mail) with an admin page and `/api/v1/company`.
- Everything that means "a day", "a week" or "08:00" now uses the company time zone; storage stays UTC.
- Alembic migrations shipped in the package: `nexum db upgrade | downgrade | current | check | revision`.
- CSRF tokens on every web form, session rotation on login, per-user session invalidation on password change.
- Request ids and an access log; `/healthz` reports database, automation ticker and time zone.
- Security headers and a Content-Security-Policy; inline JavaScript removed.
- PostgreSQL job in CI; the test suite runs against PostgreSQL with `NEXUM_TEST_DATABASE_URL`.

### Scheduling
- Availability rules (unavailable / preferred windows, overnight aware) respected by auto-assignment, claims and hand-overs.
- Skills on employees, templates and shifts; candidate filtering by skill.
- Shift requests: employees claim open shifts, ask to drop a shift or hand it to a colleague; managers decide; conflict-free claims are auto-approved by a recipe.
- Employee edit page, per-employee iCal feed, print stylesheet.

### Payroll
- Paid time from time entries minus explicit or automatic breaks, rounded per company rules.
- Premium windows (evening/night/weekend) and public holidays; highest multiplier wins where they overlap.
- Bi-weekly pay periods, vacation balance, printable payslips, CSV export per period.

### Automation
- E-mail delivery of notifications (per-user opt-out), `send_email` and `chat_webhook` actions, retries with backoff.
- Rule editor with structured trigger fields, duplicate rules, dry runs that roll everything back.
- Effectiveness report per rule (`/automations/report`).
- New recipes: auto-approve claims, drop/hand-over routing, no-show detection, forgotten clock-outs, understaffing forecast, ending contracts (29 built-in recipes in total).

### Security and onboarding
- Forgot-password e-mails, admin-generated reset links, password change page, login rate limiting.
- GDPR: export a person's data as JSON; anonymise a person while keeping payroll history.
- First-run wizard at `/setup`.

## 0.1.0 - 2026-09-06

Foundation: domain model, services, automation engine with 15 recipes, JSON API, web UI, CLI,
tests, CI, Docker and the product plan.
