#!/usr/bin/env python3
"""
Eagle Ford drilling-permit daily digest.

Pulls the Railroad Commission of Texas "Drilling Permit Master and Trailer -
Daily File", keeps permits in the main Eagle Ford counties, and emails the ones
that are new since the last run.

Why the download file (not the website):
  The RRC's online W-1 query forbids automated access and will kill the session
  if it detects scraping. The agency instead publishes this file, refreshed
  nightly, as the supported way to get the data in bulk:
  https://www.rrc.texas.gov/resource-center/research/data-sets-available-for-download/

Commands:
  python eagleford_permits.py run         # normal: fetch, filter, email, save state
  python eagleford_permits.py run --dry-run   # do everything except send + save
  python eagleford_permits.py diagnose    # fetch + print raw matched records w/ a ruler
  python eagleford_permits.py self-test   # offline parser sanity check (no network)

Config comes from environment variables (see README). Nothing secret is stored
in code; in CI these come from GitHub Secrets.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import os
import smtplib
import ssl
import sys
import zipfile
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from urllib.request import Request, urlopen

from counties import EAGLE_FORD_COUNTIES, county_name

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #

# Official "Drilling Permit Master and Trailer - Daily File (incl. lat/long)".
# If the RRC ever rotates this link, copy the new one from the data-sets page.
DATASET_URL = os.environ.get(
    "RRC_DATASET_URL",
    "https://mft.rrc.texas.gov/link/5f07cc72-2e79-4df8-ade1-9aeb792e03fc",
)

RECORD_LEN = 510  # fixed-width record length per the OGA049M layout manual

# Which application statuses to report. "A" = approved (issued permits).
# Add "P" to also catch pending applications. Records with no status flag are
# treated as approved (the daily permit master is the issued-permit file).
INCLUDE_STATUSES = set(
    s.strip().upper() for s in os.environ.get("INCLUDE_STATUSES", "A").split(",") if s.strip()
)

# Look back this many days on the permit's RRC date when deciding what's "recent".
# >1 so a missed run, weekend, or holiday doesn't drop permits; the seen-state
# file prevents duplicate emails regardless.
LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS", "4"))

STATE_PATH = Path(os.environ.get("STATE_PATH", "state/seen.json"))
STATE_RETENTION_DAYS = 70  # prune seen keys older than this so the file stays small

# Email / SMTP (corporate Microsoft 365 / Outlook defaults)
SMTP_HOST = os.environ.get("SMTP_HOST", "smtp.office365.com")
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
SMTP_USER = os.environ.get("SMTP_USER", "")
SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
MAIL_FROM = os.environ.get("MAIL_FROM", SMTP_USER)
MAIL_TO = [a.strip() for a in os.environ.get("MAIL_TO", "").split(",") if a.strip()]

# RRC public W-1 detail lookup (handy link in the email)
RRC_QUERY_URL = "https://webapps2.rrc.texas.gov/EWA/drillingPermitsQueryAction.do"

TYPE_APPLICATION = {
    "01": "New Drill",
    "02": "Deepen (below casing)",
    "03": "Deepen (within casing)",
    "04": "Plug Back",
    "05": "Other",
    "06": "Amended",
    "07": "Re-Enter",
    "08": "Sidetrack",
    "09": "Field Transfer",
    "10": "Drill (pre-1977)",
    "11": "Directional/Sidetrack",
    "12": "Horizontal",
    "13": "Sidetrack (Horizontal)",
    "14": "Recompletion",
    "15": "Reclass",
}

STATUS_LABEL = {
    "A": "Approved",
    "P": "Pending",
    "W": "Withdrawn",
    "D": "Dismissed",
    "E": "Denied",
    "C": "Closed",
    "O": "Other",
}

# --------------------------------------------------------------------------- #
# Fixed-width field layout
# --------------------------------------------------------------------------- #
# Positions are 1-indexed byte offsets straight from the OGA049M manual.
# Record type lives in the first 2 bytes. We read the two record types that
# carry the fields we report and MERGE them by permit number:
#   01 = ROOT  (has operator NAME, status flag, issue date)  -> most reliable
#   02 = PERMIT MASTER (has well #, total depth, application type)
#
# Fields beyond ~byte 70 of the PERMIT record are intentionally omitted: the
# manual's later PERMIT offsets are internally inconsistent (a duplicated record
# id shifts them), so trusting them blindly would print garbage. Everything we
# emit below is from offsets that are internally consistent. Use `diagnose` to
# verify against a real download, then extend FIELDS if you want API #/lat-long.

# (name, start, length)
FIELDS = {
    "01": [
        ("status_number", 3, 7),
        ("county_code", 12, 3),
        ("lease_name", 15, 32),
        ("district", 47, 2),
        ("operator_number", 49, 6),
        ("received_date", 59, 8),     # CCYYMMDD
        ("operator_name", 67, 32),
        ("status_flag", 101, 1),
        ("permit_number", 113, 7),
        ("issue_date", 120, 8),       # CCYYMMDD
    ],
    "02": [
        ("permit_number", 5, 7),
        ("county_code", 14, 3),
        ("lease_name", 17, 32),
        ("district", 49, 2),
        ("well_number", 51, 6),
        ("total_depth", 57, 5),
        ("operator_number", 62, 6),
        ("type_application", 68, 2),
    ],
}


def _field(rec: bytes, start: int, length: int) -> str:
    """Decode a fixed-width field (1-indexed start). latin-1 tolerates the one
    binary COMP field in the record without throwing."""
    return rec[start - 1 : start - 1 + length].decode("latin-1", "replace").strip()


def _parse_date(raw: str) -> date | None:
    raw = raw.strip()
    if len(raw) != 8 or not raw.isdigit() or raw == "00000000":
        return None
    try:
        return date(int(raw[0:4]), int(raw[4:6]), int(raw[6:8]))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# Fetch + record iteration
# --------------------------------------------------------------------------- #

def download(url: str) -> bytes:
    req = Request(url, headers={"User-Agent": "eagleford-permit-digest/1.0"})
    with urlopen(req, timeout=180) as resp:
        return resp.read()


def decompress(raw: bytes) -> bytes:
    """The download may be plain text, gzip, or a zip archive. Handle all."""
    if raw[:2] == b"PK":  # zip
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            names = [n for n in zf.namelist() if not n.endswith("/")]
            if not names:
                raise ValueError("empty zip archive")
            # pick the largest member (the data file)
            biggest = max(names, key=lambda n: zf.getinfo(n).file_size)
            return zf.read(biggest)
    if raw[:2] == b"\x1f\x8b":  # gzip
        return gzip.decompress(raw)
    return raw


def iter_records(raw: bytes, record_len: int = RECORD_LEN):
    """Yield fixed-length records. RRC 'tape' files are sometimes pure
    fixed-block (no delimiters) and sometimes line-delimited; detect which."""
    has_nl = b"\n" in raw
    if has_nl:
        lines = [ln.rstrip(b"\r") for ln in raw.split(b"\n")]
        lines = [ln for ln in lines if ln]
        near = sum(1 for ln in lines if record_len - 2 <= len(ln) <= record_len + 2)
        if lines and near >= 0.8 * len(lines):
            for ln in lines:
                yield ln.ljust(record_len)[:record_len]
            return
    # fixed-block fallback
    for i in range(0, len(raw) - record_len + 1, record_len):
        yield raw[i : i + record_len]


# --------------------------------------------------------------------------- #
# Parse -> permit objects
# --------------------------------------------------------------------------- #

def parse_permits(raw: bytes) -> dict[str, dict]:
    """Merge record types 01 and 02 into one dict per permit, keyed by the
    7-digit permit/status number (identical for all modern Eagle Ford permits)."""
    permits: dict[str, dict] = {}
    for rec in iter_records(raw):
        rectype = rec[0:2].decode("latin-1", "replace")
        spec = FIELDS.get(rectype)
        if not spec:
            continue
        vals = {name: _field(rec, start, length) for name, start, length in spec}
        key = (vals.get("permit_number") or vals.get("status_number") or "").lstrip("0") or "0"
        p = permits.setdefault(key, {"permit_number": key})
        for name, v in vals.items():
            if name in ("permit_number", "status_number"):
                continue
            # Don't overwrite a real value with a blank one from the other record.
            if v and not p.get(name):
                p[name] = v
    return permits


def best_rrc_date(p: dict) -> date | None:
    return _parse_date(p.get("issue_date", "")) or _parse_date(p.get("received_date", ""))


def is_recent(p: dict, today: date) -> bool:
    d = best_rrc_date(p)
    return d is not None and (today - d).days <= LOOKBACK_DAYS and d <= today


def passes_status(p: dict) -> bool:
    flag = (p.get("status_flag") or "").upper()
    if not flag:  # no ROOT record present -> treat as approved permit
        return "A" in INCLUDE_STATUSES
    return flag in INCLUDE_STATUSES


def select_permits(permits: dict[str, dict], today: date) -> list[dict]:
    out = []
    for p in permits.values():
        code = p.get("county_code", "")
        if code not in EAGLE_FORD_COUNTIES:
            continue
        if not passes_status(p):
            continue
        if not is_recent(p, today):
            continue
        out.append(p)
    out.sort(key=lambda x: (county_name(x["county_code"]) or "", x.get("operator_name", "")))
    return out


# --------------------------------------------------------------------------- #
# Seen-state (prevents duplicate emails across daily runs)
# --------------------------------------------------------------------------- #

def load_state() -> dict[str, str]:
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text())
        except json.JSONDecodeError:
            return {}
    return {}


def save_state(seen: dict[str, str]) -> None:
    cutoff = (date.today() - timedelta(days=STATE_RETENTION_DAYS)).isoformat()
    pruned = {k: v for k, v in seen.items() if v >= cutoff}
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(json.dumps(pruned, indent=0, sort_keys=True))


# --------------------------------------------------------------------------- #
# Email
# --------------------------------------------------------------------------- #

def render(permits: list[dict], run_day: date) -> tuple[str, str]:
    n = len(permits)
    subject_day = run_day.strftime("%b %d, %Y")
    text_lines = [f"Eagle Ford drilling permits — {subject_day}", f"{n} new permit(s).", ""]
    rows = []
    for p in permits:
        cty = county_name(p.get("county_code", "")) or p.get("county_code", "")
        op = p.get("operator_name") or f"Operator #{p.get('operator_number','').lstrip('0')}"
        lease = p.get("lease_name", "")
        well = p.get("well_number", "")
        permit_no = p.get("permit_number", "")
        typ = TYPE_APPLICATION.get(p.get("type_application", ""), p.get("type_application", ""))
        status = STATUS_LABEL.get((p.get("status_flag") or "A").upper(), "")
        d = best_rrc_date(p)
        dstr = d.strftime("%Y-%m-%d") if d else ""
        depth = p.get("total_depth", "").lstrip("0")
        depth_cell = f"TD {depth} ft" if depth else ""
        text_lines.append(
            f"[{cty}] {op} — {lease} {('#'+well) if well else ''} "
            f"| Permit {permit_no} | {typ} | {status} | {dstr}"
        )
        rows.append(
            "<tr>"
            f"<td>{cty}</td>"
            f"<td>{_h(op)}</td>"
            f"<td>{_h(lease)}{(' #'+_h(well)) if well else ''}</td>"
            f"<td style='text-align:right'>{permit_no}</td>"
            f"<td>{typ}</td>"
            f"<td>{depth_cell}</td>"
            f"<td>{status}</td>"
            f"<td>{dstr}</td>"
            "</tr>"
        )

    if not permits:
        text_lines.append("No new permits in the watched counties.")

    counties = ", ".join(name for name, _ in sorted(EAGLE_FORD_COUNTIES.values()))
    html = f"""\
<html><body style="font-family:Arial,Helvetica,sans-serif;color:#222;font-size:14px">
  <h2 style="margin:0 0 4px 0">Eagle Ford Drilling Permits</h2>
  <div style="color:#666;margin-bottom:14px">{subject_day} &middot; {n} new permit(s)</div>
  {_table(rows) if rows else "<p>No new permits in the watched counties today.</p>"}
  <p style="color:#888;font-size:12px;margin-top:18px">
    Counties watched: {counties}.<br>
    Source: RRC Drilling Permit Master &amp; Trailer daily file. Look up any permit in the
    <a href="{RRC_QUERY_URL}">RRC W-1 query</a>.
  </p>
</body></html>"""
    return "\n".join(text_lines), html


def _h(s: str) -> str:
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _table(rows: list[str]) -> str:
    head = (
        "<tr style='background:#f0f0f0;text-align:left'>"
        "<th>County</th><th>Operator</th><th>Lease</th><th>Permit #</th>"
        "<th>Type</th><th>Depth</th><th>Status</th><th>RRC Date</th></tr>"
    )
    return (
        "<table cellpadding='6' cellspacing='0' "
        "style='border-collapse:collapse;border:1px solid #ddd' "
        "border='1'>" + head + "".join(rows) + "</table>"
    )


def send_email(subject: str, text_body: str, html_body: str) -> None:
    if not (SMTP_USER and SMTP_PASSWORD and MAIL_FROM and MAIL_TO):
        raise RuntimeError("SMTP_USER, SMTP_PASSWORD, MAIL_FROM and MAIL_TO must all be set.")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = MAIL_FROM
    msg["To"] = ", ".join(MAIL_TO)
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    ctx = ssl.create_default_context()
    with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=60) as server:
        server.ehlo()
        server.starttls(context=ctx)
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.send_message(msg)


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_run(dry_run: bool) -> int:
    today = datetime.now(timezone.utc).astimezone().date()
    raw = decompress(download(DATASET_URL))
    permits = parse_permits(raw)
    selected = select_permits(permits, today)

    seen = load_state()
    fresh = [p for p in selected if p["permit_number"] not in seen]

    subject = f"Eagle Ford permits — {today:%b %d} — {len(fresh)} new"
    text_body, html_body = render(fresh, today)

    print(f"Parsed {len(permits)} permits; {len(selected)} match county/status/date; "
          f"{len(fresh)} are new since last run.")

    if dry_run:
        print("\n--- DRY RUN (not sending, not saving state) ---\n")
        print(text_body)
        return 0

    # Always email, even when empty, so a silent failure is noticeable.
    send_email(subject, text_body, html_body)
    stamp = today.isoformat()
    for p in fresh:
        seen[p["permit_number"]] = stamp
    save_state(seen)
    print(f"Sent digest to {', '.join(MAIL_TO)} and updated state.")
    return 0


def cmd_diagnose() -> int:
    """Fetch and show raw matched-county records with a position ruler so you can
    confirm the fixed-width offsets against real data before trusting the email."""
    raw = decompress(download(DATASET_URL))
    counts: dict[str, int] = {}
    shown = 0
    ruler1 = "".join(str((i // 10) % 10) for i in range(1, RECORD_LEN + 1))
    ruler2 = "".join(str(i % 10) for i in range(1, RECORD_LEN + 1))
    for rec in iter_records(raw):
        rectype = rec[0:2].decode("latin-1", "replace")
        if rectype not in FIELDS:
            continue
        code = _field(rec, *( (12, 3) if rectype == "01" else (14, 3) ))
        counts[code] = counts.get(code, 0) + 1
        if code in EAGLE_FORD_COUNTIES and shown < 6:
            shown += 1
            txt = rec.decode("latin-1", "replace")
            print(f"\n=== record type {rectype}  county {code} "
                  f"({county_name(code)}) ===")
            print(ruler1)
            print(ruler2)
            print(txt.replace("\n", " "))
            for name, start, length in FIELDS[rectype]:
                print(f"   {name:18} [{start:>3}:{start+length:<3}] = "
                      f"{_field(rec, start, length)!r}")
    print("\nCounty codes seen (code: count) — confirm the Eagle Ford ones look right:")
    for code in sorted(counts):
        tag = f"  <-- {county_name(code)}" if code in EAGLE_FORD_COUNTIES else ""
        print(f"  {code}: {counts[code]}{tag}")
    return 0


def cmd_self_test() -> int:
    """Offline check of the parser, county filter, and email builder. No network."""
    def make_root(**kw) -> bytes:
        buf = bytearray(b" " * RECORD_LEN)
        buf[0:2] = b"01"
        def put(start, length, val):
            v = str(val)[:length].ljust(length).encode("latin-1")
            buf[start - 1 : start - 1 + length] = v
        put(3, 7, kw["permit"].zfill(7))
        put(12, 3, kw["county"])
        put(15, 32, kw["lease"])
        put(47, 2, kw["district"])
        put(49, 6, kw["op_no"])
        put(59, 8, kw["received"])
        put(67, 32, kw["operator"])
        put(101, 1, kw["status"])
        put(113, 7, kw["permit"].zfill(7))
        put(120, 8, kw["issue"])
        return bytes(buf)

    def make_permit(**kw) -> bytes:
        buf = bytearray(b" " * RECORD_LEN)
        buf[0:2] = b"02"
        def put(start, length, val):
            v = str(val)[:length].ljust(length).encode("latin-1")
            buf[start - 1 : start - 1 + length] = v
        put(5, 7, kw["permit"].zfill(7))
        put(14, 3, kw["county"])
        put(17, 32, kw["lease"])
        put(49, 2, kw["district"])
        put(51, 6, kw["well"])
        put(57, 5, kw["depth"])
        put(68, 2, kw["type"])
        return bytes(buf)

    today = date.today()
    recent = today.strftime("%Y%m%d")
    raw = (
        make_root(permit="912345", county="283", lease="SMITH RANCH UNIT A",
                  district="01", op_no="123456", received=recent,
                  operator="CHESAPEAKE OPERATING LLC", status="A", issue=recent)
        + make_permit(permit="912345", county="283", lease="SMITH RANCH UNIT A",
                      district="01", well="1H", depth="12500", type="01")
        # different county -> must be filtered out (Harris=201, not Eagle Ford)
        + make_root(permit="999999", county="201", lease="BIG CITY",
                    district="03", op_no="000111", received=recent,
                    operator="URBAN OIL CO", status="A", issue=recent)
        # Eagle Ford but old -> filtered by date
        + make_root(permit="800001", county="255", lease="OLD KARNES LEASE",
                    district="02", op_no="222333", received="20240101",
                    operator="LEGACY ENERGY", status="A", issue="20240101")
    )

    permits = parse_permits(raw)
    assert "912345" in permits, "merge by permit number failed"
    p = permits["912345"]
    assert p["operator_name"] == "CHESAPEAKE OPERATING LLC", p
    assert p["county_code"] == "283"
    assert p["well_number"] == "1H", p
    assert p["type_application"] == "01"
    assert county_name("283") == "La Salle"

    selected = select_permits(permits, today)
    keys = {x["permit_number"] for x in selected}
    assert keys == {"912345"}, f"county/date filter wrong: {keys}"

    text_body, html_body = render(selected, today)
    assert "Chesapeake Operating LLC".upper() in text_body.upper()
    assert "La Salle" in html_body and "SMITH RANCH UNIT A" in html_body
    assert "New Drill" in html_body

    # empty render must still work
    render([], today)

    print("self-test: OK")
    print("\n--- sample text email ---")
    print(text_body)
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="Eagle Ford RRC permit daily digest")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="fetch, filter, email, save state")
    r.add_argument("--dry-run", action="store_true", help="don't send or save state")
    sub.add_parser("diagnose", help="print raw matched records to verify offsets")
    sub.add_parser("self-test", help="offline parser sanity check")
    args = ap.parse_args()

    if args.cmd == "run":
        return cmd_run(args.dry_run)
    if args.cmd == "diagnose":
        return cmd_diagnose()
    if args.cmd == "self-test":
        return cmd_self_test()
    return 1


if __name__ == "__main__":
    sys.exit(main())
