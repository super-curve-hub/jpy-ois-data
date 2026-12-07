# Cloud operation (disabled by default)

## Decision record — 2026-12-07

Workspace: MOTOKI's workspace (Render). Keep the existing reversal service independent.
Do not provision paid resources without owner approval.
The owner cannot run a self-managed computer. All production operations must be cloud-based.

JSCC site policy: https://www.jpx.co.jp/jscc/jouhou/site_policy.html
JPX terms: https://www.jpx.co.jp/term-of-use/
Do not automate acquisition, extraction, retention, or internal reuse until the owner has confirmed the applicable permission, including cloud hosting and backup conditions.
The public repository and CI must contain source code and synthetic data only.

## Implementation

- cloud_update.py reuses the existing official-source parser and validation rules.
- One complete 35-tenor curve is committed as one JSONB row, keyed by valuation_date.
- An advisory transaction lock serializes writes; a duplicate with identical rates retains the first observation.
- Corrections, rollbacks, missing tenors, invalid units and large changes are rejected without replacing history.
- The permission reference is recorded per accepted curve; no rate, URL credentials or source bytes are printed.
- Tests use a disposable localhost PostgreSQL 16 instance and exclusively synthetic rows.
- The original file-based collector remains available for compatibility, but is not the cloud production entry point.

## Future deployment — not enabled

Preferred topology: independent Render cron service + durable PostgreSQL, same workspace and region. No public HTTP endpoint.
Render free PostgreSQL expires after 30 days; do not use it as the research archive.
Render cron has a monthly minimum charge. Obtain explicit cost approval before creation.
Use an internal database connection; disable external database access and verify access restrictions, role privileges, retention, backup and restore before enabling. Restrict workspace and log access. A configuration flag alone does not establish actual privacy.
Set database credentials in Render secrets, never the repository.

Required environment variables for cloud_update.py:
- SC_JSCC_LIVE=enabled (otherwise rejected)
- SC_JSCC_PERMISSION_REF: actual written permission or confirmed applicable authorization reference, retained privately
- SC_JSCC_DB_PRIVATE_CONFIRMED=yes: only after verifying database/network and user access controls
- SC_JSCC_DATABASE_URL: internal secret connection string

Initial run, only after permissions and private storage checks: python cloud_update.py --expected-date YYYY-MM-DD
Recurring run: python cloud_update.py --calendar /path/to/verified/private/calendar.csv
Use the same existing verified-calendar format; never infer holidays from weekdays.
The previously discussed morning schedule is 0 21 * * * UTC (06:00 JST next calendar day).
Do not enable the schedule before live acceptance and independent comparison with the source PDF.
Check database recovery, duplicates, authorization, latest publication date, and safe failure.
The cloud adapter currently saves parsed values and source SHA-256, not original PDF bytes; confirm any original retention requirements with the data provider.

## Remaining acceptance gates

1. Written provider clarification/authorization for automatic collection, cloud storage and internal quantitative research.
2. Owner-approved costs or a separately confirmed durable free private storage provider.
3. Actual cloud-to-JPX connectivity and official-PDF parse/independent numeric reconciliation.
4. Verified private database permissions, backup/restore and operational monitoring.
5. Enable schedule only after all gates pass.

Do not treat successful synthetic tests as live market data validation.

## Existing Supabase archive — 2026-12-07

The owner already has an active super-curve-data project. Prefer it over a new paid Render PostgreSQL instance, subject to provider permission and actual security/retention verification. A separate sc_jscc schema was created with daily and control tables. RLS is enabled; PUBLIC and API roles have no grants; no exposure configuration was changed. An insert trigger rejects all writes until the database control row is explicitly enabled and permission_ref matches. The cloud collector checks this independent control row before making a JPX request. The archive remains empty and disabled. Do not enable either runtime or database gate until written permission is confirmed; cloud network/TLS, dedicated writer credentials, backup/restore and official PDF tests remain pending. No changes were made to sc_obs. No new paid service was provisioned.
