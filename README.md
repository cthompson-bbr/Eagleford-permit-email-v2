# Eagle Ford Drilling-Permit Daily Digest

Emails you the new oil & gas drilling permits filed in the main Eagle Ford
counties, once a day, with no server to maintain (runs on GitHub Actions).

## How it works

1. Downloads the RRC **Drilling Permit Master and Trailer – Daily File**, the
   agency's officially published, nightly-refreshed permit dataset. (The RRC's
   online W-1 *query* forbids automated access and will block scrapers — this
   download is the supported path.)
2. Parses the fixed-width records and keeps permits in 14 Eagle Ford counties:
   Atascosa, Bee, DeWitt, Dimmit, Frio, Gonzales, Karnes, La Salle, Live Oak,
   Maverick, McMullen, Webb, Wilson, Zavala.
3. Emails the ones that are **new since the last run** (a small committed
   `state/seen.json` prevents repeats, since the RRC file is cumulative for the
   month).

## Files

| File | Purpose |
|------|---------|
| `eagleford_permits.py` | fetch + parse + filter + email; CLI with `run`, `diagnose`, `self-test` |
| `counties.py` | the 14 counties and their RRC codes (edit to add/remove counties) |
| `.github/workflows/daily.yml` | daily schedule + state persistence |
| `state/seen.json` | created automatically; tracks already-emailed permits |

## Setup

1. **Create a GitHub repo** and add these files.
2. **Add repository secrets** (Settings → Secrets and variables → Actions):

   | Secret | Example | Notes |
   |--------|---------|-------|
   | `SMTP_HOST` | `smtp.office365.com` | Microsoft 365 / Outlook |
   | `SMTP_PORT` | `587` | STARTTLS |
   | `SMTP_USER` | `alerts@yourco.com` | the mailbox that sends |
   | `SMTP_PASSWORD` | *app password* | see caveat below |
   | `MAIL_FROM` | `alerts@yourco.com` | usually same as `SMTP_USER` |
   | `MAIL_TO` | `you@yourco.com, geo@yourco.com` | comma-separated |

3. **Enable Actions**, then trigger a manual run from the **Actions** tab
   (`workflow_dispatch`) to confirm it works before relying on the schedule.

The schedule is `0 12 * * 1-5` (12:00 UTC, ~6–7 AM Central, weekdays). cron is
always UTC; change it in `daily.yml` for a different local time.

## ⚠️ Corporate Outlook / Microsoft 365 SMTP caveat

This is the one thing most likely to bite you. GitHub's runners send from
Microsoft cloud IPs, so:

- **Authenticated submission via `smtp.office365.com:587` must be allowed for the
  sending mailbox.** Many tenants disable "SMTP AUTH" (basic auth) by default.
- If MFA is on the mailbox, generate an **app password** and use that as
  `SMTP_PASSWORD`. If app passwords are blocked, ask IT to enable SMTP AUTH for a
  dedicated service mailbox (smallest-footprint option).
- An **internal/on-prem relay (smarthost)** generally will **not** accept mail
  from GitHub's IPs — it expects connections from inside your network.

If your tenant blocks SMTP AUTH entirely, the clean alternatives are: send via
the **Microsoft Graph API** with an app registration (no SMTP needed), or run
the script on a box inside your network with `cron` instead of GitHub Actions
(same script, just set the env vars locally).

## Verify the data parsing on first run (important)

The RRC file is a legacy fixed-width "tape" format. The core fields (county,
operator, lease, permit #, status, dates) come from the well-documented ROOT
record and are validated by `self-test`. Before trusting the daily email, run:

```bash
python eagleford_permits.py diagnose
```

(needs network access to the RRC host). It prints a few real records from your
counties with a column ruler and the value parsed at each offset, plus a tally
of every county code in the file. Confirm the Eagle Ford codes and field values
line up. If any offset is off in your environment, adjust the `FIELDS` table at
the top of `eagleford_permits.py` — that one table drives all parsing.

Adding API number or lat/long: those live in later PERMIT (02) bytes and the
GIS (14) record, whose published offsets are inconsistent, so they're omitted by
default. Use `diagnose` to read the real positions, then add them to `FIELDS`.

## Local testing

```bash
python eagleford_permits.py self-test       # offline; no network, no email
python eagleford_permits.py run --dry-run    # fetch + parse + print, no send/save
```

## Tuning

Set as repo secrets/variables or env vars:

- `INCLUDE_STATUSES` (default `A`) — set to `A,P` to also get pending applications.
- `LOOKBACK_DAYS` (default `4`) — how many days of RRC dates count as "recent".
- `RRC_DATASET_URL` — only if the RRC rotates the download link (copy the new
  "Drilling Permit Master and Trailer - Daily File" link from the data-sets page).
