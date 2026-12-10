r"""
Run this once a day from a machine that can reach your Redash instance
(e.g. your work PC, on the office network/VPN).

What it does:
  1. Main L1 performance query (14600)  -> pushed to the dashboard as-is.
  2. App-install query (52336)          -> the ~100k meeting rows are crunched
     HERE on your PC into per-L1 totals (same logic as the dashboard's manual
     upload) and only that small result is pushed. Skipped if
     REDASH_QUERY_ID_APP_INSTALL is not set.
  3. Performance-by-period query        -> last 3 weeks + MTD for the
     Performance tabs, crunched here like app install. Skipped if
     REDASH_QUERY_ID_PERF is not set.
  4. Location-sales query (13308)       -> legacy, only if
     REDASH_QUERY_ID_LOCATION_SALES is set. Not needed any more: sales come
     from the sales dump you upload on the dashboard page.

  5. HC sheet + sales dump (optional)   -> if you keep the latest files in
     the "HC" and "SALES" folders next to this script (or point HC_FILE /
     SALES_FILE at them), they are uploaded too, so one run restores the
     whole dashboard even after Render has wiped it.

At the start it wakes the dashboard up (Render's free plan sleeps after 15
idle minutes and LOSES everything pushed/uploaded when it does), and at the
end it asks the dashboard what it now holds and prints a short summary.
Everything printed is also appended to push_log.txt next to this script.

If a query's cached result in Redash is not from today, the script asks
Redash to re-run it first and waits for it (up to REDASH_REFRESH_TIMEOUT
seconds, default 900), so you always push today's numbers.

The dashboard server never needs Redash credentials -- only this script does.
This file must sit next to ingest.py and dashboard_logic.py (same folder as
the rest of the dashboard code).

Setup (one time):
    pip install requests

Run -- in PowerShell:
    cd $env:USERPROFILE\Downloads\redash-dashboard-v2\redash-dashboard-v2
    $env:REDASH_BASE_URL="https://redash.intermesh.net"
    $env:REDASH_API_KEY="your-key"
    $env:REDASH_QUERY_ID="14600"
    $env:REDASH_QUERY_ID_APP_INSTALL="52336"
    $env:REDASH_QUERY_ID_PERF="<id of the new performance-by-period query>"
    $env:DASHBOARD_URL="https://zm-rm-dashboard.onrender.com"
    $env:PUSH_TOKEN="whatever-secret-you-set-on-the-server"
    python push_local.py

(In the old cmd.exe window use `set NAME=value` instead of `$env:NAME="value"`.)
"""

import datetime
import os
import sys
import time

import requests

IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def env_or_die(name):
    v = os.environ.get(name, "").strip()
    if not v:
        print(f"ERROR: environment variable {name} is not set.")
        sys.exit(1)
    return v


def _rows_of(query_result):
    data = (query_result or {}).get("data", {}) or {}
    return data.get("rows", []) or []


def _is_from_today(query_result):
    ts = (query_result or {}).get("retrieved_at")
    if not ts:
        return False
    try:
        when = datetime.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=datetime.timezone.utc)
    return when.astimezone(IST).date() == datetime.datetime.now(IST).date()


def _refresh_query(base_url, api_key, query_id):
    """Ask Redash to re-run the query and wait for the new result."""
    base = base_url.rstrip("/")
    timeout = int(os.environ.get("REDASH_REFRESH_TIMEOUT", "900"))
    print(f"  Cached result is not from today -- asking Redash to re-run query {query_id}...")
    resp = requests.post(f"{base}/api/queries/{query_id}/results",
                         params={"api_key": api_key}, json={"max_age": 0}, timeout=60)
    resp.raise_for_status()
    body = resp.json()
    if "query_result" in body:            # Redash answered straight away
        return body["query_result"]
    job = body.get("job", {})
    started = time.time()
    while True:
        status = job.get("status")
        if status == 3:                   # success
            qr_id = job.get("query_result_id")
            r = _get_big(f"{base}/api/query_results/{qr_id}.json", {"api_key": api_key})
            r.raise_for_status()
            return r.json().get("query_result", {})
        if status in (4, 5):              # failed / cancelled
            raise RuntimeError(f"Redash query {query_id} failed: {job.get('error')}")
        if time.time() - started > timeout:
            raise TimeoutError(f"Redash query {query_id} still running after {timeout}s")
        time.sleep(5)
        r = requests.get(f"{base}/api/jobs/{job.get('id')}", params={"api_key": api_key}, timeout=60)
        r.raise_for_status()
        job = r.json().get("job", {})
        print(f"  ...still running ({int(time.time() - started)}s)")


def _get_big(url, params, timeout=300, tries=4):
    """GET a (possibly very large) Redash result, retrying when the download
    is cut off half-way (IncompleteRead / connection broken / reset)."""
    last = None
    for attempt in range(1, tries + 1):
        try:
            r = requests.get(url, params=params, timeout=timeout,
                             headers={"Accept-Encoding": "gzip, deflate"})
            if r.status_code != 404:
                r.raise_for_status()
                r.json()                 # make sure the whole body arrived and parses
            return r
        except (requests.exceptions.ChunkedEncodingError, requests.exceptions.ConnectionError,
                requests.exceptions.ReadTimeout, ValueError) as e:
            last = e
            if attempt < tries:
                wait = 10 * attempt
                print(f"  Download cut off ({str(e)[:90]}...). Retrying in {wait}s (try {attempt + 1}/{tries})")
                time.sleep(wait)
    raise last


def fetch_from_redash(base_url, api_key, query_id):
    url = f"{base_url.rstrip('/')}/api/queries/{query_id}/results.json"
    print(f"Fetching from Redash: {url}")
    resp = _get_big(url, {"api_key": api_key})
    if resp.status_code == 404:
        # Redash says 404 when the query has no saved result yet (e.g. it
        # was just edited and saved). Not fatal -- run it instead.
        print("  Redash has no saved result for this query yet -- running it now.")
        qr = {}
    else:
        resp.raise_for_status()
        qr = resp.json().get("query_result", {})
    if not _is_from_today(qr):
        try:
            qr = _refresh_query(base_url, api_key, query_id)
        except Exception as e:
            print(f"  WARNING: couldn't refresh ({e}). Using the cached result from {qr.get('retrieved_at')}.")
    print(f"  Result from {qr.get('retrieved_at')} -- {len(_rows_of(qr))} rows")
    return _rows_of(qr)


class _Tee:
    """Print to the screen and append the same text to push_log.txt."""
    def __init__(self, stream, path):
        self.stream = stream
        try:
            self.f = open(path, "a", encoding="utf-8")
        except OSError:
            self.f = None

    def write(self, text):
        try:
            self.stream.write(text)
        except UnicodeEncodeError:
            self.stream.write(text.encode("ascii", "replace").decode("ascii"))
        if self.f:
            self.f.write(text)
            self.f.flush()

    def flush(self):
        self.stream.flush()


def wake_dashboard(dashboard_url, wait_secs=240):
    """Render's free plan sleeps after 15 idle minutes; the first request
    then takes ~1 minute. Ping until it answers so pushes don't time out."""
    url = f"{dashboard_url.rstrip('/')}/healthz"
    started = time.time()
    print(f"Waking the dashboard up ({url})...")
    while True:
        try:
            r = requests.get(url, timeout=90)
            if r.status_code == 200:
                up = r.json().get("up_since")
                if up:
                    t = datetime.datetime.fromtimestamp(up, IST).strftime("%d %b %H:%M")
                    print(f"  Dashboard is up (running since {t} IST).")
                else:
                    print("  Dashboard is up.")
                return True
            if r.status_code == 404:
                print("  Dashboard is up (older version without /healthz).")
                return True
            print(f"  Got HTTP {r.status_code}, retrying...")
        except requests.RequestException as e:
            print(f"  Not answering yet ({e.__class__.__name__}), retrying...")
        if time.time() - started > wait_secs:
            print("  WARNING: dashboard didn't answer within "
                  f"{wait_secs}s -- trying the pushes anyway.")
            return False
        time.sleep(10)


def _post_with_retry(url, attempts=3, **kw):
    """POST, retrying on a sleeping / restarting server (502/503/504 or no answer)."""
    last = None
    for i in range(attempts):
        try:
            resp = requests.post(url, **kw)
            if resp.status_code not in (502, 503, 504):
                return resp
            last = f"HTTP {resp.status_code}"
        except (requests.ConnectionError, requests.Timeout) as e:
            last = e.__class__.__name__
        if i < attempts - 1:
            print(f"  Server not ready ({last}) -- waiting 30s and retrying ({i + 2}/{attempts})...")
            time.sleep(30)
    raise RuntimeError(f"dashboard didn't accept the push after {attempts} tries ({last}). "
                       f"A 502 here usually means the free server ran out of memory or was restarting.")


def push_to_dashboard(dashboard_url, push_token, endpoint, body):
    url = f"{dashboard_url.rstrip('/')}{endpoint}"
    print(f"Pushing to: {url}")
    resp = _post_with_retry(url, json=body, headers={"X-Push-Token": push_token}, timeout=300)
    if 400 <= resp.status_code < 500:
        # The server explains what's wrong (e.g. wrong query) -- show that
        # instead of a bare "400 Bad Request".
        try:
            return {"ok": False, "error": resp.json().get("error", resp.text[:300])}
        except ValueError:
            return {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:300]}"}
    resp.raise_for_status()
    return resp.json()


def _newest_file(env_name, folder):
    """HC_FILE / SALES_FILE if set, else the newest .xlsx/.xls/.csv in the folder."""
    explicit = os.environ.get(env_name, "").strip().strip('"')
    if explicit:
        return explicit if os.path.isfile(explicit) else None
    here = os.path.dirname(os.path.abspath(__file__))
    d = os.path.join(here, folder)
    if not os.path.isdir(d):
        return None
    files = [os.path.join(d, f) for f in os.listdir(d)
             if f.lower().endswith((".xlsx", ".xls", ".csv")) and not f.startswith("~$")]
    return max(files, key=os.path.getmtime) if files else None


def push_sales_file(dashboard_url, push_token, path):
    """Read the sales dump HERE (a 6-month file is too slow for the free
    server) and send only the crunched numbers. Falls back to a plain upload
    if the dashboard is on an older version."""
    age = datetime.datetime.fromtimestamp(os.path.getmtime(path), IST).strftime("%d %b %H:%M")
    print(f"Reading sales dump: {os.path.basename(path)} (saved {age})")
    import ingest
    with open(path, "rb") as f:
        parsed = ingest.parse_sales_dump(f.read())
    st = parsed["stats"]
    print(f"  {st.get('sales_kept', 0)} sales kept, sale dates {parsed.get('first_sale_date')} to {parsed['as_of']}")
    result = push_to_dashboard(dashboard_url, push_token, "/api/push-sales", {"parsed": parsed})
    if result.get("ok"):
        print("Success -- Sales dump updated.")
        return True
    if "404" in str(result.get("error", "")) or "Not Found" in str(result.get("error", "")):
        return upload_file(dashboard_url, push_token, "/api/upload-sales", path, "Sales dump")
    print(f"  Sales dump push failed: {result.get('error')}")
    return False


def upload_file(dashboard_url, push_token, endpoint, path, label):
    url = f"{dashboard_url.rstrip('/')}{endpoint}"
    age = datetime.datetime.fromtimestamp(os.path.getmtime(path), IST).strftime("%d %b %H:%M")
    print(f"Uploading {label}: {os.path.basename(path)} (saved {age}) -> {url}")
    with open(path, "rb") as f:
        data = f.read()
    resp = _post_with_retry(url, files={"file": (os.path.basename(path), data)},
                            headers={"X-Push-Token": push_token}, timeout=300)
    if resp.status_code == 401:
        print(f"  {label} upload refused (401). The dashboard is on an older version that only "
              f"accepts this from the web page -- upload it there instead.")
        return False
    try:
        body = resp.json()
    except ValueError:
        body = {"ok": False, "error": f"HTTP {resp.status_code}: {resp.text[:200]}"}
    if body.get("ok"):
        print(f"Success -- {label} uploaded.")
        return True
    print(f"  {label} upload failed: {body.get('error')}")
    return False


def print_status(dashboard_url, push_token):
    """Ask the dashboard what it holds now and print a one-screen summary."""
    try:
        r = requests.get(f"{dashboard_url.rstrip('/')}/api/status",
                         headers={"X-Push-Token": push_token}, timeout=90)
        st = r.json() if r.status_code == 200 else None
    except (requests.RequestException, ValueError):
        st = None
    print()
    print("=== What the dashboard holds now ===")
    if not st or not st.get("ok"):
        print("  (couldn't read the status -- the dashboard may be on an older version)")
        return True

    def when(ts):
        return datetime.datetime.fromtimestamp(ts, IST).strftime("%d %b %H:%M") if ts else ""

    bk = st.get("backup") or {}
    if bk.get("enabled") and bk.get("pending"):
        print("  (waiting for the GitHub backup to finish...)")
        for _ in range(12):
            time.sleep(10)
            try:
                st = requests.get(f"{dashboard_url.rstrip('/')}/api/status",
                                  headers={"X-Push-Token": push_token}, timeout=90).json()
            except (requests.RequestException, ValueError):
                break
            bk = st.get("backup") or {}
            if not bk.get("pending"):
                break
    m, a, p, h, sa = st["main"], st["appinstall"], st["perf"], st["hierarchy"], st["sales"]
    lines = [
        ("Main L1 data (Performance)", m["loaded"], f"{m['rows']} L1s, pushed {when(m['at'])}"),
        ("App Install", a["loaded"], f"{a['employees']} employees, pushed {when(a['at'])}"),
        ("Weekly perf / 0 TP / Manager Review", p["loaded"] and p["has_zero_tp"],
         f"{p['employees']} L1s, as of {p['as_of']}, pushed {when(p['at'])}" if p["loaded"] else ""),
        ("Top 3 HL (since 1 Jul)", (st.get("hl") or {}).get("loaded"),
         f"{(st.get('hl') or {}).get('rows')} HL assignments, pushed {when((st.get('hl') or {}).get('at'))}"),
        ("HC sheet (L1 mapping, Activation)", h["loaded"], f"{h['rows']} employees, uploaded {when(h['at'])}"),
        ("Sales dump (Activation, sales)", sa["loaded"], f"as of {sa['as_of']}, uploaded {when(sa['at'])}"),
    ]
    if "budget" in st:
        b = st["budget"]
        lines.append(("Partner Budget HC sheet (Partners tab)", b["loaded"],
                      f"{b['rows']} partners, uploaded {when(b['at'])}"))
    all_ok = True
    for name, ok, detail in lines:
        print(f"  [{'OK' if ok else 'MISSING'}] {name}{(' -- ' + detail) if ok else ''}")
        all_ok &= bool(ok)
    if not bk:
        print(f"  Server running since {when(st.get('server_started_at'))} IST.")
    elif not bk.get("enabled"):
        print(f"  Backup: OFF -- if the server restarts (redeploy, or 15 idle minutes on the free plan) everything "
              f"above is wiped until you run this again. Set BACKUP_REPO + BACKUP_GITHUB_TOKEN on Render to fix that.")
    elif bk.get("last_error"):
        print(f"  Backup: FAILED ({bk['last_error']}). The data is live now but would be lost on a server restart.")
    elif bk.get("last_ok_at"):
        print(f"  Backup: saved to GitHub at {when(bk.get('last_ok_at'))} IST -- the dashboard will reload it by "
              f"itself after any server restart.")
    else:
        print("  Backup: ON (nothing new saved in this run).")
        if bk.get("restored_on_start"):
            print(f"  (After its last restart the server reloaded: {', '.join(bk['restored_on_start'])}.)")
    if not h["loaded"] or not sa["loaded"]:
        print("  To restore the HC sheet / sales dump automatically next time, keep the latest files in the "
              "HC and SALES folders next to this script (or upload them on the dashboard page).")
    return all_ok


APP_REQUIRED = ["glid", "meeting_id", "meeting_date", "week_start", "in_last_3_weeks",
                "in_mtd", "vertical_id", "employee_id", "employee_location", "first_install_date"]


def push_app_install(base_url, api_key, query_id, dashboard_url, push_token):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import ingest   # same parsing logic the dashboard uses for the manual upload

    rows = fetch_from_redash(base_url, api_key, query_id)
    if not rows:
        print("WARNING: app-install query returned 0 rows. Not pushing.")
        return False
    missing = [c for c in APP_REQUIRED if c not in rows[0]]
    if missing:
        print(f"ERROR: app-install query is missing columns {missing}. It must be the "
              f"meeting-level output (option A in the query).")
        return False
    parsed = ingest.parse_appinstall_rows(rows)
    print(f"  Crunched {parsed['stats'].get('meetings_read', 0)} meetings into "
          f"{len(parsed['by_owner'])} employees; periods {parsed['period_labels']}")
    result = push_to_dashboard(dashboard_url, push_token, "/api/push-appinstall", {"parsed": parsed})
    if result.get("ok"):
        print(f"Success -- app-install data updated ({result['employees']} employees).")
        return True
    print(f"Push failed: {result.get('error')}")
    return False


def push_perf(base_url, api_key, query_id, dashboard_url, push_token):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import ingest

    rows = fetch_from_redash(base_url, api_key, query_id)
    if not rows:
        print("WARNING: performance-by-period query returned 0 rows. Not pushing.")
        return False
    missing = [c for c in ingest.PERF_REQUIRED if c not in rows[0]]
    if missing:
        print(f"ERROR: performance-by-period query is missing columns {missing}.")
        return False
    parsed = ingest.parse_perf_rows(rows)
    print(f"  Crunched {len(rows)} rows: {parsed['stats']}; periods {parsed['period_labels']}")
    result = push_to_dashboard(dashboard_url, push_token, "/api/push-perf", {"parsed": parsed})
    if result.get("ok"):
        print(f"Success -- last-3-weeks / MTD performance updated ({result['employees']} L1s, "
              f"{result['leads']} HP/HL leads).")
        return True
    print(f"Push failed: {result.get('error')}")
    return False


HL_REQUIRED = ["hl_id", "glid", "hl_type", "hl_date", "employee_id", "assign_date",
               "assign_source", "met_2d", "met_14d", "meet_days_since_jul"]


def parse_hl_rows(rows):
    """Hot Leads since 1 Jul -> compact rows (for the dump) + per-L1 counts by
    month of assignment: [assigned, met within 2 days, within 14 days, met exactly 2 times]."""
    def i(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return 0
    out, agg, months = [], {}, set()
    for r in rows:
        emp = str(i(r.get("employee_id")))
        ad = str(r.get("assign_date") or "")[:10]
        if emp == "0" or len(ad) < 7:
            continue
        m2, m14, md = i(r.get("met_2d")), i(r.get("met_14d")), i(r.get("meet_days_since_jul"))
        x2 = 1 if md == 2 else 0     # met on exactly 2 days since 1 Jul
        out.append([i(r.get("hl_id")), i(r.get("glid")), str(r.get("hl_type") or ""),
                    str(r.get("hl_date") or "")[:10], emp, ad, str(r.get("assign_source") or ""),
                    m2, m14, md, str(r.get("first_meet_after_assign") or "")[:10]])
        month = ad[:7]
        months.add(month)
        e = agg.setdefault(emp, {})
        for key in (month, "all"):
            a = e.setdefault(key, [0, 0, 0, 0])
            a[0] += 1; a[1] += m2; a[2] += m14; a[3] += x2
    return {"as_of": datetime.datetime.now(IST).strftime("%Y-%m-%d"),
            "since": "2026-07-01", "months": sorted(months),
            "cols": ["hl_id", "glid", "hl_type", "hl_date", "employee_id", "assign_date",
                     "assign_source", "met_2d", "met_14d", "meet_days_since_jul", "first_meet_after_assign"],
            "rows": out, "agg": agg}


def push_hl(base_url, api_key, query_id, dashboard_url, push_token):
    rows = fetch_from_redash(base_url, api_key, query_id)
    if not rows:
        print("WARNING: Top 3 HL query returned 0 rows. Not pushing.")
        return False
    missing = [c for c in HL_REQUIRED if c not in rows[0]]
    if missing:
        print(f"ERROR: Top 3 HL query is missing columns {missing}.")
        return False
    parsed = parse_hl_rows(rows)
    print(f"  {len(parsed['rows'])} HL assignments, {len(parsed['agg'])} L1s, months {parsed['months']}")
    result = push_to_dashboard(dashboard_url, push_token, "/api/push-hl", {"parsed": parsed})
    if result.get("ok"):
        print(f"Success -- Top 3 HL updated ({result['rows']} HL assignments).")
        return True
    print(f"Push failed: {result.get('error')}")
    return False


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    sys.stdout = _Tee(sys.stdout, os.path.join(here, "push_log.txt"))
    sys.stderr = sys.stdout
    print()
    print(f"===== Run started {datetime.datetime.now(IST).strftime('%d %b %Y %H:%M')} IST =====")
    base_url = env_or_die("REDASH_BASE_URL")
    api_key = env_or_die("REDASH_API_KEY")
    query_id = env_or_die("REDASH_QUERY_ID")
    app_query_id = os.environ.get("REDASH_QUERY_ID_APP_INSTALL", "").strip()
    perf_query_id = os.environ.get("REDASH_QUERY_ID_PERF", "").strip()
    # Hot Leads tab: Redash query 53046 unless daily_push.bat says otherwise ("0" = skip)
    hl_query_id = os.environ.get("REDASH_QUERY_ID_HL", "53046").strip()
    location_sales_query_id = os.environ.get("REDASH_QUERY_ID_LOCATION_SALES", "").strip()
    dashboard_url = env_or_die("DASHBOARD_URL")
    push_token = env_or_die("PUSH_TOKEN")
    failed = False
    if not perf_query_id:
        print("NOTE: REDASH_QUERY_ID_PERF is not set, so the weekly Performance tabs, 0 TP and "
              "Manager Review will stay empty. Add  set REDASH_QUERY_ID_PERF=52358  to daily_push.bat.")

    wake_dashboard(dashboard_url)
    print()

    # --- 1. Main L1 performance query ---
    print("=== Main performance query ===")
    rows = fetch_from_redash(base_url, api_key, query_id)
    if not rows:
        print("WARNING: Redash returned 0 rows for the main query. Not pushing -- check your query.")
        sys.exit(1)
    if "fk_employeeid" not in rows[0]:
        print(f"ERROR: query {query_id} doesn't look like the main L1 query (no fk_employeeid column; "
              f"got {sorted(rows[0].keys())[:6]}...). Not pushing. Check REDASH_QUERY_ID and that "
              f"query {query_id} still has the main L1 SQL.")
        sys.exit(1)
    # The query repeats each L1 several times (join fan-out). Send one row per
    # L1 -- the same rows the server would keep -- so the upload stays small
    # enough for the free Render instance (14k rows made it run out of memory).
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from dashboard_logic import normalize_id
    seen, unique_rows = set(), []
    for r in rows:
        k = normalize_id(r.get("fk_employeeid"))
        if k in seen:
            continue
        seen.add(k)
        unique_rows.append(r)
    print(f"  {len(rows)} rows -> {len(unique_rows)} unique L1s (duplicates dropped before sending)")
    rows = unique_rows
    result = push_to_dashboard(dashboard_url, push_token, "/api/push-data", {"rows": rows})
    if result.get("ok"):
        dropped = result.get("duplicates_dropped") or 0
        extra = f" ({dropped} duplicate rows from the query were dropped)" if dropped else ""
        print(f"Success -- dashboard now has {result['row_count']} L1 rows as of this push{extra}.")
    else:
        print(f"Push failed: {result.get('error')}")
        sys.exit(1)

    # --- 2. App-install query ---
    if app_query_id:
        print()
        print("=== App-install query ===")
        try:
            failed |= not push_app_install(base_url, api_key, app_query_id, dashboard_url, push_token)
        except Exception as e:
            print(f"App-install push failed: {e}")
            failed = True

    # --- 3. Performance by period (last 3 weeks + MTD) ---
    if perf_query_id:
        print()
        print("=== Performance-by-period query ===")
        try:
            failed |= not push_perf(base_url, api_key, perf_query_id, dashboard_url, push_token)
        except Exception as e:
            print(f"Performance-by-period push failed: {e}")
            failed = True

    # --- 3b. Hot Leads since 1 Jul ---
    if hl_query_id and hl_query_id != "0":
        print()
        print("=== Top 3 HL query ===")
        try:
            failed |= not push_hl(base_url, api_key, hl_query_id, dashboard_url, push_token)
        except Exception as e:
            print(f"Top 3 HL push failed: {e}")
            failed = True

    # --- 4. Location-level sales query (optional, legacy) ---
    if location_sales_query_id:
        print()
        print("=== Location sales query (legacy) ===")
        location_rows = fetch_from_redash(base_url, api_key, location_sales_query_id)
        if location_rows:
            result2 = push_to_dashboard(dashboard_url, push_token, "/api/push-location-sales",
                                        {"rows": location_rows})
            print("Success." if result2.get("ok") else f"Push failed: {result2.get('error')}")

    # --- 5. HC sheet + sales dump from local folders (optional) ---
    for env_name, folder, endpoint, label in (("HC_FILE", "HC", "/api/upload-hierarchy", "HC sheet"),
                                              ("SALES_FILE", "SALES", "/api/upload-sales", "Sales dump"),
                                              ("BUDGET_FILE", "BUDGET", "/api/upload-budget", "Budget HC sheet")):
        path = _newest_file(env_name, folder)
        if path:
            print()
            print(f"=== {label} ===")
            try:
                if label == "Sales dump":
                    failed |= not push_sales_file(dashboard_url, push_token, path)
                else:
                    failed |= not upload_file(dashboard_url, push_token, endpoint, path, label)
            except Exception as e:
                print(f"{label} upload failed: {e}")
                failed = True

    all_ok = print_status(dashboard_url, push_token)
    print()
    print("Done." if (all_ok and not failed) else "Done, with problems -- see the lines marked MISSING / failed above.")
    if failed:
        sys.exit(1)


if __name__ == "__main__":
    main()
