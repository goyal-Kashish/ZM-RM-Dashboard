import os
import datetime
import io
import json
import re
import time
import gzip
from flask import Flask, jsonify, send_from_directory, request, Response, g
from threading import Lock, Thread
from collections import Counter

from dashboard_logic import merge_and_build_tree, tree_payload, normalize_id, apply_authoritative_location_sales, compute_company_headcount_by_rm_location, EMPLOYEE_ID_FIELD
import ingest

app = Flask(__name__, static_folder="static", static_url_path="")

# --- Configuration ---
# Note: this server no longer needs any Redash credentials at all — those
# stay on whichever machine runs push_local.py. This server only needs a
# shared secret so it can tell a legitimate push apart from a random request.
PUSH_TOKEN = os.environ.get("PUSH_TOKEN", "")
DASHBOARD_TITLE = os.environ.get("DASHBOARD_TITLE", "ZM / RM / Location Performance")

# --- Password protection for the dashboard itself ---
# Uses the browser's built-in login prompt (HTTP Basic Auth) -- not a custom
# login page, but simple and secure over HTTPS (which Render provides by
# default). Supports multiple individual logins, one per person, via a
# single env var: DASHBOARD_USERS="rahul:pass123,priya:pass456,amit:pass789"
# (comma-separated name:password pairs). The older single-pair
# DASHBOARD_USERNAME/DASHBOARD_PASSWORD still works too, if set, folded into
# the same list -- so existing setups don't break.
#
# The two push endpoints (/api/push-data, /api/push-location-sales) are
# deliberately EXCLUDED from this check -- those are called by push_local.py,
# an automated script with no browser and no way to type a password. They
# already have their own protection via PUSH_TOKEN, checked separately in
# each of those routes below.
DASHBOARD_USERNAME = os.environ.get("DASHBOARD_USERNAME", "")
DASHBOARD_PASSWORD = os.environ.get("DASHBOARD_PASSWORD", "")
DASHBOARD_USERS_RAW = os.environ.get("DASHBOARD_USERS", "")
_PUSH_ONLY_PATHS = {"/api/push-data", "/api/push-location-sales",
                    "/api/push-appinstall", "/api/push-perf", "/api/push-hl", "/api/push-sales", "/api/push-hiring"}   # each checks X-Push-Token itself
# push_local.py may also call these with X-Push-Token instead of a login, so
# one daily run can restore everything (HC sheet, sales dump, status check).
_TOKEN_OR_LOGIN_PATHS = {"/api/upload-hierarchy", "/api/upload-sales", "/api/upload-sales-status",
                         "/api/upload-budget", "/api/status"}
SERVER_STARTED_AT = time.time()


def _push_token_ok():
    return bool(PUSH_TOKEN) and request.headers.get("X-Push-Token", "") == PUSH_TOKEN


def _parse_dashboard_users():
    users = {}
    if DASHBOARD_USERNAME and DASHBOARD_PASSWORD:
        users[DASHBOARD_USERNAME] = DASHBOARD_PASSWORD
    for pair in DASHBOARD_USERS_RAW.split(","):
        pair = pair.strip()
        if not pair or ":" not in pair:
            continue
        name, _, password = pair.partition(":")
        name, password = name.strip(), password.strip()
        if name and password:
            users[name] = password
    return users


DASHBOARD_USERS = _parse_dashboard_users()


@app.before_request
def _require_dashboard_login():
    if request.path in _PUSH_ONLY_PATHS or request.path == "/healthz":
        return None
    if request.path in _TOKEN_OR_LOGIN_PATHS and _push_token_ok():
        return None
    if not DASHBOARD_USERS:
        return None  # not configured yet -- don't accidentally lock everyone out
    auth = request.authorization
    if not auth or DASHBOARD_USERS.get(auth.username) != auth.password:
        return Response(
            "Login required to view this dashboard.",
            401,
            {"WWW-Authenticate": 'Basic realm="ZM/RM/Location Dashboard"'},
        )
    # "Log out everyone": a device must have re-entered the login since the
    # last log-out (cookie login_epoch == current epoch). Browsers keep Basic
    # auth logins, so we answer 401 once to make them ask again.
    if request.path in ("/", "/visits", "/api/dashboard-data"):
        ep = _login_epoch()
        if request.cookies.get("login_epoch") != ep:
            if request.path.startswith("/api/"):
                return jsonify({"ok": False, "relogin": True, "error": "Please log in again."}), 401
            if request.cookies.get("relogin_pending") == ep:
                g.set_login_epoch = ep          # the login was just typed in again: accept it
            else:
                resp = Response("You have been logged out. Please log in again.", 401,
                                {"WWW-Authenticate": 'Basic realm="ZM/RM/Location Dashboard"'})
                resp.set_cookie("relogin_pending", ep, max_age=900, httponly=True,
                                secure=_is_https(), samesite="Lax")
                return resp
    # Visits are logged by the page itself (POST /api/visit, once per page
    # load) so the viewer's own name -- asked once and remembered on that
    # device -- can go with the shared login.
    if request.path == "/api/visit" and request.method == "POST":
        body = request.get_json(silent=True) or {}
        who = " ".join(str(body.get("who") or "").split())[:60]
        _append_visit({"name": auth.username, "who": who, "ts": time.time(),
                       "ip": request.headers.get("X-Forwarded-For", request.remote_addr or "")})
    return None


LOGIN_EPOCH_FILE = os.path.join(os.path.dirname(__file__), "login_epoch.txt")


def _login_epoch():
    try:
        with open(LOGIN_EPOCH_FILE) as f:
            return f.read().strip() or "0"
    except Exception:
        return "0"


def _is_https():
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "") == "https"


@app.after_request
def _set_login_epoch_cookie(resp):
    ep = getattr(g, "set_login_epoch", None)
    if ep is not None:
        resp.set_cookie("login_epoch", ep, max_age=365 * 86400, httponly=True,
                        secure=_is_https(), samesite="Lax")
        resp.delete_cookie("relogin_pending")
    return resp


HIERARCHY_FILE = os.path.join(os.path.dirname(__file__), "hierarchy_upload.xlsx")
HIERARCHY_CACHE_FILE = os.path.join(os.path.dirname(__file__), "hierarchy_cache.json")
REDASH_CACHE_FILE = os.path.join(os.path.dirname(__file__), "redash_cache.json")
LOCATION_SALES_CACHE_FILE = os.path.join(os.path.dirname(__file__), "location_sales_cache.json")
VISIT_LOG_CACHE_FILE = os.path.join(os.path.dirname(__file__), "visit_log_cache.json")
SALES_CACHE_FILE = os.path.join(os.path.dirname(__file__), "sales_cache.json")
APPINSTALL_CACHE_FILE = os.path.join(os.path.dirname(__file__), "appinstall_cache.json")
PERF_CACHE_FILE = os.path.join(os.path.dirname(__file__), "perf_cache.json")
HL_CACHE_FILE = os.path.join(os.path.dirname(__file__), "hl_cache.json")
BUDGET_CACHE_FILE = os.path.join(os.path.dirname(__file__), "budget_cache.json")
HIRING_CACHE_FILE = os.path.join(os.path.dirname(__file__), "hiring_cache.json")
VISIT_LOG_MAX_ENTRIES = 2000  # keep the file from growing unbounded over time

_lock = Lock()
_state = {
    "redash_rows": None,        # list of raw dicts, received via /api/push-data
    "redash_pushed_at": 0,
    "location_sales_rows": None,   # list of raw dicts, received via /api/push-location-sales
    "location_sales_pushed_at": 0,
    "hierarchy_map": None,      # {employee_id: {am, rm, zm}}
    "hierarchy_uploaded_at": 0,
    "hierarchy_row_count": 0,
    "computed_by_vertical": {},  # cached merge_and_build_tree() results, keyed by vertical filter
    "_company_headcount_by_rm_location": None,  # cached vertical-independent headcount lookup
    "visit_log": [],  # [{name, ts, ip}, ...] -- who's opened the dashboard, name self-reported
    "sales": None,            # parsed sales dump (see ingest.parse_sales_dump)
    "sales_uploaded_at": 0,
    "appinstall": None,       # parsed app-install dump (see ingest.parse_appinstall_dump)
    "appinstall_uploaded_at": 0,
    "perf": None,             # last-3-weeks/MTD query (see ingest.parse_perf_rows)
    "perf_uploaded_at": 0,
    "hl": None,               # Hot Leads since 1 Jul (push_local.parse_hl_rows)
    "hl_uploaded_at": 0,
    "budget": None,              # partner Budget HC sheet: {"rows": [[location, hc], ...], "file": name}
    "budget_uploaded_at": 0,
    "hiring": None,              # hiring funnel rows from push_local (nominations matched to joining + IDs)
    "hiring_uploaded_at": 0,
    "_prepared": None,        # cached sales/app overlay on top of the Redash rows
}


def dedupe_rows(rows):
    """The L1 query can return the same employee several times (a join fan-out
    on manager/location lookups gives identical copies). Counting every copy
    would multiply headcount and every metric, so keep one row per employee."""
    seen = set()
    out = []
    for r in rows:
        key = normalize_id(r.get(EMPLOYEE_ID_FIELD))
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


# ---------------------------------------------------------------------------
# Disk persistence so a restart doesn't lose the last known-good data
# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------
# Off-server backup in a PRIVATE GitHub repo.
# Render's free plan wipes this server's disk on every restart / redeploy /
# sleep. With BACKUP_GITHUB_TOKEN + BACKUP_REPO set, every push/upload is also
# saved (gzipped) to that repo, and on start-up anything missing locally is
# downloaded from it -- so the dashboard keeps showing the last data until the
# next push. Without those two env vars nothing changes.
#   BACKUP_REPO          e.g. "goyal-Kashish/zm-rm-dashboard-data" (private!)
#   BACKUP_GITHUB_TOKEN  fine-grained token: that one repo, Contents read/write
#   BACKUP_BRANCH        optional, default "main"
# ---------------------------------------------------------------------------
import base64
import requests as _rq

BACKUP_REPO = os.environ.get("BACKUP_REPO", "").strip()
BACKUP_TOKEN = os.environ.get("BACKUP_GITHUB_TOKEN", "").strip()
BACKUP_BRANCH = os.environ.get("BACKUP_BRANCH", "main").strip() or "main"
BACKUP_DELAY_SECS = 20          # wait for a burst of pushes/uploads to finish
_backup = {"enabled": bool(BACKUP_REPO and BACKUP_TOKEN), "dirty": set(), "timer": None,
           "last_ok_at": None, "last_error": None, "restored": [], "restore_error": None}
_backup_lock = Lock()


def _gh(method, path, **kw):
    headers = kw.pop("headers", {})
    headers.update({"Authorization": f"Bearer {BACKUP_TOKEN}",
                    "X-GitHub-Api-Version": "2022-11-28"})
    return _rq.request(method, f"https://api.github.com/repos/{BACKUP_REPO}/contents/{path}",
                       headers=headers, timeout=120, **kw)


def _backup_upload(local_path):
    name = os.path.basename(local_path) + ".gz"
    with open(local_path, "rb") as f:
        blob = gzip.compress(f.read(), compresslevel=6)
    sha = None
    r = _gh("GET", name, params={"ref": BACKUP_BRANCH})
    if r.status_code == 200:
        sha = r.json().get("sha")
    elif r.status_code != 404:
        raise RuntimeError(f"GitHub GET {name}: HTTP {r.status_code} {r.text[:150]}")
    body = {"message": f"backup {name}", "branch": BACKUP_BRANCH,
            "content": base64.b64encode(blob).decode("ascii")}
    if sha:
        body["sha"] = sha
    r = _gh("PUT", name, json=body)
    if r.status_code not in (200, 201):
        raise RuntimeError(f"GitHub PUT {name}: HTTP {r.status_code} {r.text[:150]}")


def _backup_flush():
    with _backup_lock:
        paths, _backup["dirty"], _backup["timer"] = list(_backup["dirty"]), set(), None
    for path in paths:
        try:
            if os.path.exists(path):
                _backup_upload(path)
            _backup["last_ok_at"] = time.time()
            _backup["last_error"] = None
        except Exception as e:
            _backup["last_error"] = f"{os.path.basename(path)}: {e}"


# ---------------------------------------------------------------------------
# Several gunicorn worker processes each keep their own copy of the data in
# memory. A push lands in ONE of them; without this the others kept showing
# the older data, so the same page could flip between old and new numbers.
# Every save bumps a version file; any worker that sees a newer version
# reloads everything from disk before answering.
# ---------------------------------------------------------------------------
DATA_VERSION_FILE = os.path.join(os.path.dirname(__file__), "data_version.txt")
_data_version = {"loaded": 0.0}


def _read_data_version():
    try:
        with open(DATA_VERSION_FILE) as f:
            return float(f.read().strip() or 0)
    except Exception:
        return 0.0


def _bump_data_version():
    v = time.time()
    try:
        tmp = DATA_VERSION_FILE + f".{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            f.write(repr(v))
        os.replace(tmp, DATA_VERSION_FILE)
        _data_version["loaded"] = v
    except Exception:
        pass


def _schedule_backup(path, bump=True):
    if bump:
        _bump_data_version()
    if not _backup["enabled"]:
        return
    from threading import Timer
    with _backup_lock:
        _backup["dirty"].add(path)
        if _backup["timer"] is None:
            t = Timer(BACKUP_DELAY_SECS, _backup_flush)
            t.daemon = True
            _backup["timer"] = t
            t.start()


def _restore_from_backup(paths):
    """Download any cache file that is missing locally (fresh Render instance)."""
    if not _backup["enabled"]:
        return
    for path in paths:
        if os.path.exists(path):
            continue
        name = os.path.basename(path) + ".gz"
        try:
            r = _gh("GET", name, params={"ref": BACKUP_BRANCH},
                    headers={"Accept": "application/vnd.github.raw"})
            if r.status_code == 404:
                continue
            r.raise_for_status()
            with open(path, "wb") as f:
                f.write(gzip.decompress(r.content))
            _backup["restored"].append(os.path.basename(path))
        except Exception as e:
            _backup["restore_error"] = f"{name}: {e}"


def _load_disk_state():
    if os.path.exists(REDASH_CACHE_FILE):
        try:
            with open(REDASH_CACHE_FILE, "r") as f:
                payload = json.load(f)
                _state["redash_rows"] = payload.get("rows")
                _state["redash_pushed_at"] = payload.get("pushed_at", 0)
        except Exception:
            pass
    if os.path.exists(LOCATION_SALES_CACHE_FILE):
        try:
            with open(LOCATION_SALES_CACHE_FILE, "r") as f:
                payload = json.load(f)
                _state["location_sales_rows"] = payload.get("rows")
                _state["location_sales_pushed_at"] = payload.get("pushed_at", 0)
        except Exception:
            pass
    if os.path.exists(HIERARCHY_CACHE_FILE):
        try:
            with open(HIERARCHY_CACHE_FILE, "r") as f:
                payload = json.load(f)
                _state["hierarchy_map"] = payload.get("map")
                _state["hierarchy_uploaded_at"] = payload.get("uploaded_at", 0)
                _state["hierarchy_row_count"] = payload.get("row_count", 0)
        except Exception:
            pass
    if os.path.exists(VISIT_LOG_CACHE_FILE):
        try:
            with open(VISIT_LOG_CACHE_FILE, "r") as f:
                _state["visit_log"] = json.load(f).get("entries", [])
        except Exception:
            pass
    for key, path in (("sales", SALES_CACHE_FILE), ("appinstall", APPINSTALL_CACHE_FILE),
                      ("perf", PERF_CACHE_FILE), ("hl", HL_CACHE_FILE), ("budget", BUDGET_CACHE_FILE),
                      ("hiring", HIRING_CACHE_FILE)):
        if os.path.exists(path):
            try:
                with open(path, "r") as f:
                    payload = json.load(f)
                    _state[key] = payload.get("data")
                    _state[key + "_uploaded_at"] = payload.get("uploaded_at", 0)
            except Exception:
                pass
    if _state["redash_rows"]:
        _state["redash_rows"] = dedupe_rows(_state["redash_rows"])


def _save_redash_cache():
    try:
        with open(REDASH_CACHE_FILE, "w") as f:
            json.dump({"rows": _state["redash_rows"], "pushed_at": _state["redash_pushed_at"]}, f)
        _schedule_backup(REDASH_CACHE_FILE)
    except Exception:
        pass


def _save_location_sales_cache():
    try:
        with open(LOCATION_SALES_CACHE_FILE, "w") as f:
            json.dump({"rows": _state["location_sales_rows"], "pushed_at": _state["location_sales_pushed_at"]}, f)
        _schedule_backup(LOCATION_SALES_CACHE_FILE)
    except Exception:
        pass


def _save_hierarchy_cache():
    try:
        with open(HIERARCHY_CACHE_FILE, "w") as f:
            json.dump({
                "map": _state["hierarchy_map"],
                "uploaded_at": _state["hierarchy_uploaded_at"],
                "row_count": _state["hierarchy_row_count"],
            }, f)
        _schedule_backup(HIERARCHY_CACHE_FILE)
    except Exception:
        pass


def _save_visit_log():
    try:
        with open(VISIT_LOG_CACHE_FILE, "w") as f:
            json.dump({"entries": _state["visit_log"]}, f)
    except Exception:
        pass


def _read_visit_file():
    try:
        with open(VISIT_LOG_CACHE_FILE) as f:
            return json.load(f).get("entries", [])
    except Exception:
        return []


def _append_visit(entry):
    """Add one visit to the log FILE (shared by all worker processes; a file
    lock stops two workers from overwriting each other's entries)."""
    with _lock:
        try:
            import fcntl
            with open(VISIT_LOG_CACHE_FILE + ".lock", "w") as lk:
                fcntl.flock(lk, fcntl.LOCK_EX)
                entries = _read_visit_file()
                entries.append(entry)
                entries = entries[-VISIT_LOG_MAX_ENTRIES:]
                tmp = VISIT_LOG_CACHE_FILE + f".{os.getpid()}.tmp"
                with open(tmp, "w") as f:
                    json.dump({"entries": entries}, f)
                os.replace(tmp, VISIT_LOG_CACHE_FILE)
                _state["visit_log"] = entries
        except Exception:
            _state["visit_log"].append(entry)
            _save_visit_log()
    _schedule_backup(VISIT_LOG_CACHE_FILE, bump=False)


_restore_from_backup([REDASH_CACHE_FILE, LOCATION_SALES_CACHE_FILE, HIERARCHY_CACHE_FILE,
                      SALES_CACHE_FILE, APPINSTALL_CACHE_FILE, PERF_CACHE_FILE, HL_CACHE_FILE,
                      BUDGET_CACHE_FILE, HIRING_CACHE_FILE, VISIT_LOG_CACHE_FILE, LOGIN_EPOCH_FILE])
_load_disk_state()
_data_version["loaded"] = _read_data_version()


@app.before_request
def _sync_with_other_workers():
    """Reload from disk if another worker saved newer data since we last loaded."""
    if not request.path.startswith("/api/") or request.method != "GET" and not request.path.startswith("/api/hl-dump"):
        return
    v = _read_data_version()
    if v > _data_version["loaded"]:
        with _lock:
            if v > _data_version["loaded"]:
                _load_disk_state()
                _invalidate()
                _HL_AGG_CACHE.update(key=None, val=None)
                _data_version["loaded"] = v


# ---------------------------------------------------------------------------
# Receiving pushed Redash data (from push_local.py, run on someone's PC)
# ---------------------------------------------------------------------------
@app.route("/api/push-data", methods=["POST"])
def push_data():
    if not PUSH_TOKEN:
        return jsonify({"ok": False, "error": "Server has no PUSH_TOKEN configured"}), 500
    supplied = request.headers.get("X-Push-Token", "")
    if supplied != PUSH_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    payload = request.get_json(force=True, silent=True) or {}
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return jsonify({"ok": False, "error": "Expected JSON body like {\"rows\": [...]}"}), 400

    # Guard: only the main L1 query (14600) may replace the base data. A
    # different query pushed here would collapse into one blank row and
    # empty the whole dashboard.
    if rows and not any(isinstance(r, dict) and r.get(EMPLOYEE_ID_FIELD) not in (None, "") for r in rows[:50]):
        cols = sorted(rows[0].keys())[:8] if isinstance(rows[0], dict) else []
        return jsonify({"ok": False, "error": f"These rows have no '{EMPLOYEE_ID_FIELD}' column -- this isn't the main "
                        f"L1 query (14600). Nothing was changed. Columns seen: {cols}"}), 400

    raw_count = len(rows)
    rows = dedupe_rows(rows)
    with _lock:
        _state["redash_rows"] = rows
        _state["redash_pushed_at"] = time.time()
        _state["_prepared"] = None
        _state["computed_by_vertical"] = {}  # invalidate merged cache
        _state["_company_headcount_by_rm_location"] = None  # invalidate too
        _save_redash_cache()

    return jsonify({"ok": True, "row_count": len(rows), "rows_received": raw_count,
                    "duplicates_dropped": raw_count - len(rows), "pushed_at": _state["redash_pushed_at"]})


@app.route("/api/push-location-sales", methods=["POST"])
def push_location_sales():
    """Receives query 13308's rows: authoritative per-location sales figures
    (WTD/MTD/M1), which replace the employee-summed numbers at the Location
    level (and their RM/ZM rollups) when viewing All Verticals."""
    if not PUSH_TOKEN:
        return jsonify({"ok": False, "error": "Server has no PUSH_TOKEN configured"}), 500
    supplied = request.headers.get("X-Push-Token", "")
    if supplied != PUSH_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401

    payload = request.get_json(force=True, silent=True) or {}
    rows = payload.get("rows")
    if not isinstance(rows, list):
        return jsonify({"ok": False, "error": "Expected JSON body like {\"rows\": [...]}"}), 400

    with _lock:
        _state["location_sales_rows"] = rows
        _state["location_sales_pushed_at"] = time.time()
        _invalidate()
        _save_location_sales_cache()

    return jsonify({"ok": True, "row_count": len(rows), "pushed_at": _state["location_sales_pushed_at"]})


# ---------------------------------------------------------------------------
# Hierarchy upload / parse (unchanged — still uploaded directly to this server)
# ---------------------------------------------------------------------------
def parse_hierarchy_file(file_bytes):
    """Parse the weekly HC sheet. Column letters per the org's convention:
    B=Employee ID, H=L3 Name (AM), J=L4 Name (RM), L=L5 Name (ZM). Only L1s matter.
    Uses openpyxl directly (pure Python, no compiled deps)."""
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    ws = wb.active

    rows_iter = ws.iter_rows(values_only=True)
    header = next(rows_iter)
    header = [str(h).strip() if h is not None else "" for h in header]

    required = ["Employee ID", "L3 Name", "L4 Name", "L5 Name", "Level"]
    missing = [c for c in required if c not in header]
    if missing:
        raise ValueError(f"Uploaded sheet is missing expected column(s): {missing}")

    col_idx = {name: header.index(name) for name in required}
    loc_col = header.index("Location") if "Location" in header else None

    hierarchy_map = {}
    for row in rows_iter:
        if row is None:
            continue
        level = row[col_idx["Level"]]
        if level != "L1":
            continue
        eid = row[col_idx["Employee ID"]]
        if eid is None:
            continue
        hierarchy_map[normalize_id(eid)] = {
            "am": row[col_idx["L3 Name"]],
            "rm": row[col_idx["L4 Name"]],
            "zm": row[col_idx["L5 Name"]],
            "loc": row[loc_col] if loc_col is not None else None,
        }
    return hierarchy_map


@app.route("/api/upload-hierarchy", methods=["POST"])
def upload_hierarchy():
    if "file" not in request.files:
        return jsonify({"ok": False, "error": "No file uploaded"}), 400
    f = request.files["file"]
    file_bytes = f.read()
    try:
        hierarchy_map = parse_hierarchy_file(file_bytes)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Couldn't parse file: {e}"}), 400

    with _lock:
        _state["hierarchy_map"] = hierarchy_map
        _state["hierarchy_uploaded_at"] = time.time()
        _state["hierarchy_row_count"] = len(hierarchy_map)
        _invalidate()
        _save_hierarchy_cache()
        try:
            with open(HIERARCHY_FILE, "wb") as out:
                out.write(file_bytes)
        except Exception:
            pass

    return jsonify({"ok": True, "row_count": len(hierarchy_map)})


def _parse_budget_sheet(file_bytes):
    """Partner Budget HC sheet: a location / partner name column and a
    budget column ('Target', 'Budget', 'Budget HC' or 'HC'). First sheet,
    header in the first 10 rows."""
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    ws = wb.worksheets[0]
    rows = list(ws.iter_rows(values_only=True))
    for hi, hdr in enumerate(rows[:10]):
        names = [str(c or "").strip().lower() for c in hdr]
        loc_i = next((i for i, n in enumerate(names) if "location" in n or "partner" in n or n == "name"), None)
        hc_i = next((i for i, n in enumerate(names) if n in ("target", "budget", "budget hc", "hc", "budget_hc")
                     or "budget" in n), None)
        if loc_i is not None and hc_i is not None:
            break
    else:
        raise ValueError("couldn't find a 'Location Name' and a 'Target' / 'Budget HC' column")
    out = []
    for r in rows[hi + 1:]:
        if loc_i >= len(r) or not r[loc_i]:
            continue
        name = " ".join(str(r[loc_i]).split())
        try:
            hc = float(r[hc_i]) if hc_i < len(r) and r[hc_i] not in (None, "") else 0.0
        except (TypeError, ValueError):
            hc = 0.0
        out.append([name, hc])
    if not out:
        raise ValueError("no partner rows found under the header")
    return out


@app.route("/api/upload-budget", methods=["POST"])
def upload_budget():
    file_bytes, err = _read_upload()
    if err:
        return err
    try:
        rows = _parse_budget_sheet(file_bytes)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Couldn't read the Budget HC sheet: {e}"}), 400
    data = {"rows": rows, "file": getattr(request.files.get("file"), "filename", "")}
    with _lock:
        _state["budget"] = data
        _state["budget_uploaded_at"] = time.time()
        _invalidate()
        _save_json(BUDGET_CACHE_FILE, data, _state["budget_uploaded_at"])
    return jsonify({"ok": True, "row_count": len(rows)})


def _loc_key(name):
    return " ".join(str(name or "").lower().split())


def _name_key(n):
    n = re.sub(r"^direct-\s*", "", str(n or "").strip(), flags=re.I)
    return re.sub(r"\s+", " ", n).lower()


def _rm_to_zm():
    """RM name -> ZM name, from the uploaded HC (L4 -> L5, most common pairing)."""
    cnt = {}
    for h in (_state["hierarchy_map"] or {}).values():
        rm, zm = _name_key(h.get("rm")), re.sub(r"^direct-\s*", "", str(h.get("zm") or "").strip(), flags=re.I)
        if rm and zm:
            cnt.setdefault(rm, Counter())[zm] += 1
    return {rm: c.most_common(1)[0][0] for rm, c in cnt.items()}


def _loc_hierarchy():
    """Location -> (RM, ZM) from the L1s posted there (Redash rows + uploaded HC),
    i.e. the same mapping the other tabs use. Most common pairing wins."""
    from dashboard_logic import LOCATION_FIELD
    hmap = _state["hierarchy_map"] or {}
    cnt = {}
    pairs = [(h, h.get("loc")) for h in hmap.values()]              # HC "Location" column
    if not any(loc for _, loc in pairs):                             # older HC cache: use Redash rows
        pairs = [(hmap.get(normalize_id(row.get(EMPLOYEE_ID_FIELD))), row.get(LOCATION_FIELD))
                 for row in _state["redash_rows"] or []]
    for h, loc in pairs:
        if not h or not loc or not h.get("rm"):
            continue
        zm = re.sub(r"^direct-\s*", "", str(h.get("zm") or "").strip(), flags=re.I)
        rm = str(h["rm"]).strip()
        if re.match(r"^direct-", rm, flags=re.I):        # no RM: L1s report straight to the ZM
            rm = "Direct – " + (zm or re.sub(r"^direct-\s*", "", rm, flags=re.I))
        cnt.setdefault(_loc_key(loc), Counter())[(rm, zm)] += 1
    return {k: c.most_common(1)[0][0] for k, c in cnt.items()}


def _partner_payload():
    """Partner tab: hostings (valid sales by Claimed Location) per payout cycle
    (26th-25th) and Budget HC from the uploaded sheet. Sales of a numbered
    sub-office ('Neha Communication-2 Kolhapur') that isn't in the sheet are
    added to its parent ('Neha Communication Kolhapur') when that is."""
    budget, sales = _state["budget"], _state["sales"] or {}
    loc_cycle = sales.get("loc_cycle")
    if not budget or loc_cycle is None:
        return {"ready": False, "has_budget": bool(budget), "has_sales": loc_cycle is not None}
    info = sales.get("loc_info") or {}
    rm_zm = _rm_to_zm()
    sheet = {_loc_key(n): (n, hc) for n, hc in budget["rows"]}
    rows = {k: {"name": n, "hc": hc, "rm": "", "h": {}, "merged": []} for k, (n, hc) in sheet.items()}
    extra = {}
    for loc, cyc in loc_cycle.items():
        k = _loc_key(loc)
        target = k if k in rows else None
        if target is None:
            parent = re.sub(r"-\d+(?=\s|,|$)", "", k, count=1)
            if parent != k and parent in rows:
                target = parent
                rows[target]["merged"].append(loc)
        if target is None:
            if "channel sales" in k:          # a partner office missing from the sheet
                e = extra.setdefault(k, {"name": loc, "h": {}, "rm": (info.get(loc) or {}).get("rm", "")})
                for c, n in cyc.items():
                    e["h"][c] = e["h"].get(c, 0) + n
            continue
        row = rows[target]
        for c, n in cyc.items():
            row["h"][c] = row["h"].get(c, 0) + n
        if not row["rm"]:
            row["rm"] = (info.get(loc) or {}).get("rm", "")
    # 0D HC = L1s posted at the partner today, per the latest uploaded HC
    l1_cnt = Counter(_loc_key(h.get("loc")) for h in (_state["hierarchy_map"] or {}).values() if h.get("loc"))
    for k, n in l1_cnt.items():
        tgt = k if k in rows or k in extra else None
        if tgt is None:
            parent = re.sub(r"-\d+(?=\s|,|$)", "", k, count=1)
            tgt = parent if parent != k and parent in rows else None
        if tgt is not None:
            r = rows.get(tgt) or extra.get(tgt)
            r["hc0"] = r.get("hc0", 0) + n
    loc_h = _loc_hierarchy()
    for k, r in list(rows.items()) + list(extra.items()):
        r.setdefault("hc0", 0)
        if k in loc_h:                       # RM / ZM of the L1s posted at this partner
            r["rm"], r["zm"] = loc_h[k][0], loc_h[k][1] or rm_zm.get(_name_key(loc_h[k][0]), "")
        else:                                # else RM from the sales dump, ZM via the HC
            r["zm"] = rm_zm.get(_name_key(r["rm"]), "") if r["rm"] else ""
    cycles = sorted({c for cyc in loc_cycle.values() for c in cyc})
    return {"ready": True, "cycles": cycles, "rows": list(rows.values()),
            "not_in_sheet": sorted(extra.values(), key=lambda e: e["name"]),
            "sales_from": sales.get("first_sale_date"), "sales_to": sales.get("as_of"),
            "budget_file": budget.get("file"), "budget_uploaded_at": _state["budget_uploaded_at"],
            "hc0_loaded": bool(l1_cnt), "hc0_as_of": _state["hierarchy_uploaded_at"]}


@app.route("/api/hierarchy-status")
def hierarchy_status():
    return jsonify({
        "ok": True,
        "loaded": _state["hierarchy_map"] is not None,
        "uploaded_at": _state["hierarchy_uploaded_at"],
        "row_count": _state["hierarchy_row_count"],
    })


# ---------------------------------------------------------------------------
# Manual dump uploads: Sales dump + App-install dump (.xlsx exports)
# ---------------------------------------------------------------------------
def _save_json(path, data, uploaded_at):
    try:
        with open(path, "w") as f:
            json.dump({"data": data, "uploaded_at": uploaded_at}, f)
        _schedule_backup(path)
    except Exception:
        pass


def _read_upload():
    if "file" not in request.files:
        return None, (jsonify({"ok": False, "error": "No file uploaded"}), 400)
    return request.files["file"].read(), None


def _invalidate():
    _state["_prepared"] = None
    _state["computed_by_vertical"] = {}
    _state["_company_headcount_by_rm_location"] = None


def _store_sales(parsed):
    with _lock:
        _state["sales"] = parsed
        _state["sales_uploaded_at"] = time.time()
        _invalidate()
        _save_json(SALES_CACHE_FILE, parsed, _state["sales_uploaded_at"])


def _sales_result(parsed):
    return {"ok": True, "as_of": parsed["as_of"], "stats": parsed["stats"],
            "first_sale_date": parsed.get("first_sale_date"),
            "out_of_scope_verticals": parsed["out_of_scope_verticals"],
            "unknown_turnover_values": parsed["unknown_turnover_values"]}


_sales_job = {"state": "idle"}


def _run_sales_job(file_bytes):
    """A 6-month sales export can take longer to read than a web request is
    allowed (gunicorn kills it at 30 s), so it is parsed in the background."""
    try:
        parsed = ingest.parse_sales_dump(file_bytes)
        _store_sales(parsed)
        _sales_job.update({"state": "done", "result": _sales_result(parsed), "finished_at": time.time()})
    except Exception as e:
        _sales_job.update({"state": "error", "error": f"Couldn't parse sales dump: {e}"})


@app.route("/api/upload-sales", methods=["POST"])
def upload_sales():
    file_bytes, err = _read_upload()
    if err:
        return err
    if _sales_job.get("state") == "processing":
        return jsonify({"ok": False, "error": "A sales dump is already being processed -- wait a minute."}), 409
    _sales_job.clear()
    _sales_job.update({"state": "processing", "started_at": time.time()})
    t = Thread(target=_run_sales_job, args=(file_bytes,), daemon=True)
    t.start()
    t.join(20)                 # small files finish inside the request, as before
    if _sales_job["state"] == "done":
        return jsonify(_sales_job["result"])
    if _sales_job["state"] == "error":
        return jsonify({"ok": False, "error": _sales_job["error"]}), 400
    return jsonify({"ok": True, "processing": True})


@app.route("/api/upload-sales-status")
def upload_sales_status():
    return jsonify(_sales_job)


@app.route("/api/push-hiring", methods=["POST"])
def push_hiring():
    """Hiring funnel rows, already matched on the laptop (push_local.py)."""
    if not PUSH_TOKEN:
        return jsonify({"ok": False, "error": "Server has no PUSH_TOKEN configured"}), 500
    if request.headers.get("X-Push-Token", "") != PUSH_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    parsed = (request.get_json(force=True, silent=True) or {}).get("parsed")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("rows"), list):
        return jsonify({"ok": False, "error": "Expected JSON body like {\"parsed\": {\"rows\": [...]}}"}), 400
    with _lock:
        _state["hiring"] = parsed
        _state["hiring_uploaded_at"] = time.time()
        _invalidate()
        _save_json(HIRING_CACHE_FILE, parsed, _state["hiring_uploaded_at"])
    return jsonify({"ok": True, "rows": len(parsed["rows"]), "stats": parsed.get("stats", {})})


def _hiring_payload():
    """Hiring tab: one row per nomination with ZM / RM from the HC (by the
    nominated location), else from the joining report."""
    h = _state["hiring"]
    if not h:
        return None
    loc_h = _loc_hierarchy()
    rm_zm = _rm_to_zm()
    rows = []
    for r in h.get("rows") or []:
        k = _loc_key(r.get("loc"))
        rm, zm = loc_h.get(k, ("", ""))
        if not rm:
            parent = re.sub(r"-\d+(?=\s|,|$)", "", k, count=1)
            rm, zm = loc_h.get(parent, ("", ""))
        if not rm and r.get("j_rm"):
            rm = r["j_rm"]
            zm = r.get("j_zm") or rm_zm.get(_name_key(rm), "")
        if rm and not zm:
            zm = rm_zm.get(_name_key(rm), "")
        if str(rm).strip().upper() in ("#N/A", "N/A", "NA", "-"):
            rm = ""
        if re.match(r"^direct[\s\-\u2013]+", str(rm), flags=re.I):      # no RM: reports straight to the ZM
            rm = "Direct \u2013 " + (zm or re.sub(r"^direct[\s\-\u2013]+", "", rm, flags=re.I))
        if not rm and "freelancer" in k:        # freelancer pools have no RM in the HC
            rm = zm = "Tele Freelancer"
        loc = re.sub(r"^NSD Channel Sales\s*\([^)]*\)\s*", "", str(r.get("loc") or ""), flags=re.I).strip() or r.get("loc") or ""
        rows.append({"cat": r.get("cat"), "cd": r.get("call_date"), "zm": zm or "", "rm": rm or "", "loc": loc,
                     "name": r.get("name", ""), "oid": r.get("oid", ""), "joined": bool(r.get("joined")),
                     "doj": r.get("j_doj"), "jst": r.get("j_status", ""), "idc": r.get("id_created"),
                     "eid": r.get("emp_id", "")})
    st = h.get("stats") or {}
    return {"rows": rows, "from": h.get("from"), "to": h.get("to"), "ids_to": h.get("ids_to"),
            "batches": st.get("join_batches", []), "uploaded_at": _state["hiring_uploaded_at"]}


@app.route("/api/push-sales", methods=["POST"])
def push_sales():
    """Sales dump already parsed on the laptop (push_local.py) -- the server
    does no Excel reading at all."""
    if not PUSH_TOKEN:
        return jsonify({"ok": False, "error": "Server has no PUSH_TOKEN configured"}), 500
    if request.headers.get("X-Push-Token", "") != PUSH_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    payload = request.get_json(force=True, silent=True) or {}
    parsed = payload.get("parsed")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("by_claimer"), dict) \
            or not isinstance(parsed.get("glid_last_sale"), dict):
        return jsonify({"ok": False, "error": "Expected JSON body like {\"parsed\": {\"by_claimer\": {...}, ...}}"}), 400
    parsed.setdefault("out_of_scope_verticals", {})
    parsed.setdefault("unknown_turnover_values", {})
    parsed.setdefault("stats", {})
    _store_sales(parsed)
    return jsonify(_sales_result(parsed))


_appinstall_job = {"state": "idle"}


def _run_appinstall_job(file_bytes):
    """The app-install export is ~100k rows; reading an .xlsx that size takes
    longer than a web request is allowed to, so it runs in the background and
    the page polls /api/upload-appinstall-status."""
    try:
        parsed = ingest.parse_appinstall_dump(file_bytes)
        parsed["source"] = "upload"
        with _lock:
            _state["appinstall"] = parsed
            _state["appinstall_uploaded_at"] = time.time()
            _invalidate()
            _save_json(APPINSTALL_CACHE_FILE, parsed, _state["appinstall_uploaded_at"])
        _appinstall_job.update({"state": "done", "stats": parsed["stats"],
                                "period_labels": parsed["period_labels"], "finished_at": time.time()})
    except Exception as e:
        _appinstall_job.update({"state": "error", "error": f"Couldn't parse app-install dump: {e}"})


@app.route("/api/upload-appinstall", methods=["POST"])
def upload_appinstall():
    file_bytes, err = _read_upload()
    if err:
        return err
    if _appinstall_job.get("state") == "processing":
        return jsonify({"ok": False, "error": "An app-install file is already being processed -- wait for it to finish."}), 409
    _appinstall_job.clear()
    _appinstall_job.update({"state": "processing", "started_at": time.time()})
    Thread(target=_run_appinstall_job, args=(file_bytes,), daemon=True).start()
    return jsonify({"ok": True, "processing": True})


@app.route("/api/push-appinstall", methods=["POST"])
def push_appinstall():
    """Automated path for the app-install query (Redash 52336). push_local.py
    fetches the ~100k meeting rows on the laptop, runs the same
    ingest.parse_appinstall_rows() there, and sends only the per-L1 result
    (a few hundred KB) -- so Render never has to hold the raw meetings."""
    if not PUSH_TOKEN:
        return jsonify({"ok": False, "error": "Server has no PUSH_TOKEN configured"}), 500
    if request.headers.get("X-Push-Token", "") != PUSH_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    payload = request.get_json(force=True, silent=True) or {}
    parsed = payload.get("parsed")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("by_owner"), dict) \
            or not isinstance(parsed.get("period_labels"), dict):
        return jsonify({"ok": False, "error": "Expected JSON body like {\"parsed\": {\"by_owner\": {...}, \"period_labels\": {...}}}"}), 400
    parsed.setdefault("stats", {})
    parsed["source"] = "redash"
    with _lock:
        _state["appinstall"] = parsed
        _state["appinstall_uploaded_at"] = time.time()
        _invalidate()
        _save_json(APPINSTALL_CACHE_FILE, parsed, _state["appinstall_uploaded_at"])
    return jsonify({"ok": True, "employees": len(parsed["by_owner"]), "stats": parsed["stats"],
                    "period_labels": parsed["period_labels"]})


@app.route("/api/push-perf", methods=["POST"])
def push_perf():
    """Last-3-weeks / MTD performance query, pre-crunched by push_local.py
    (ingest.parse_perf_rows) so only a compact result travels."""
    if not PUSH_TOKEN:
        return jsonify({"ok": False, "error": "Server has no PUSH_TOKEN configured"}), 500
    if request.headers.get("X-Push-Token", "") != PUSH_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    payload = request.get_json(force=True, silent=True) or {}
    parsed = payload.get("parsed")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("emp"), dict) \
            or not isinstance(parsed.get("leads"), list):
        return jsonify({"ok": False, "error": "Expected JSON body like {\"parsed\": {\"emp\": {...}, \"leads\": [...]}}"}), 400
    with _lock:
        _state["perf"] = parsed
        _state["perf_uploaded_at"] = time.time()
        _invalidate()
        _save_json(PERF_CACHE_FILE, parsed, _state["perf_uploaded_at"])
    return jsonify({"ok": True, "employees": len(parsed["emp"]), "leads": len(parsed["leads"]),
                    "period_labels": parsed.get("period_labels")})


@app.route("/api/push-hl", methods=["POST"])
def push_hl():
    """Hot Leads since 1 Jul, pre-crunched by push_local.parse_hl_rows."""
    if not PUSH_TOKEN:
        return jsonify({"ok": False, "error": "Server has no PUSH_TOKEN configured"}), 500
    if request.headers.get("X-Push-Token", "") != PUSH_TOKEN:
        return jsonify({"ok": False, "error": "unauthorized"}), 401
    payload = request.get_json(force=True, silent=True) or {}
    parsed = payload.get("parsed")
    if not isinstance(parsed, dict) or not isinstance(parsed.get("rows"), list) \
            or not isinstance(parsed.get("agg"), dict):
        return jsonify({"ok": False, "error": "Expected JSON body like {\"parsed\": {\"rows\": [...], \"agg\": {...}}}"}), 400
    with _lock:
        _state["hl"] = parsed
        _state["hl_uploaded_at"] = time.time()
        _save_json(HL_CACHE_FILE, parsed, _state["hl_uploaded_at"])
    return jsonify({"ok": True, "rows": len(parsed["rows"]), "employees": len(parsed["agg"])})


def _hl_bucket(md):
    """Meeting days since 1 Jul -> filter bucket '0' / '1' / '2' / '3' (3 = 3 or more)."""
    try:
        md = int(md or 0)
    except (TypeError, ValueError):
        md = 0
    return str(min(max(md, 0), 3))


def _hl_sale_within(glid, ad, days=14):
    """First valid sale date on the GLID from the assignment day up to `days`
    days after it (from the uploaded sales dump, any vertical), else ''."""
    sales = _state.get("sales") or {}
    dates = (sales.get("glid_sale_dates") or {}).get(normalize_id(glid))
    if not dates or len(ad) < 10:
        return ""
    try:
        end = (datetime.date.fromisoformat(ad[:10]) + datetime.timedelta(days=days)).isoformat()
    except ValueError:
        return ""
    for d in dates:            # sorted ascending
        if d > end:
            break
        if d >= ad[:10]:
            return d
    return ""


_HL_AGG_CACHE = {"key": None, "val": None}


def _hl_bucket_agg(hl):
    """Per L1 x month (and 'all'): {bucket: [assigned, met <=2d, converted <=14d]},
    built from the stored rows + the sales dump, so it works for data pushed by
    any version and follows every new sales upload."""
    if not hl:
        return {}
    key = (id(hl), _state.get("sales_uploaded_at"))
    if _HL_AGG_CACHE["key"] == key:
        return _HL_AGG_CACHE["val"]
    out = {}
    for r in hl.get("rows") or []:
        glid, emp, ad, m2, md = r[1], r[4], r[5], r[7], r[9]
        b = _hl_bucket(md)
        c14 = 1 if _hl_sale_within(glid, ad) else 0
        e = out.setdefault(emp, {})
        for k in (ad[:7], "all"):
            a = e.setdefault(k, {}).setdefault(b, [0, 0, 0])
            a[0] += 1; a[1] += 1 if m2 else 0; a[2] += c14
    _HL_AGG_CACHE.update(key=key, val=out)
    return out


HL_DUMP_HEADER = ["HL ID", "GLID", "HL Types", "HL Date", "Assigned Date", "Assigned Via",
                  "L1 ID", "L1 Name", "L2", "Location", "RM", "ZM",
                  "Met within 2 days", "Met within 14 days", "Converted within 14 days", "Sale date",
                  "Meeting days since 1 Jul", "First meeting after assignment"]


@app.route("/api/hl-dump", methods=["POST"])
def hl_dump():
    """CSV of the HL assignments behind the Hot Leads tab, for the L1s the
    page is currently showing (ids sent by the page) and the chosen month."""
    import csv
    body = request.get_json(force=True, silent=True) or {}
    month = str(body.get("month") or "all")
    vertical = body.get("vertical") or "all"
    ids = {normalize_id(x) for x in (body.get("ids") or [])}
    buckets = {str(b) for b in (body.get("buckets") or [])} & {"0", "1", "2", "3"}
    hl = _state["hl"]
    if not hl:
        return jsonify({"ok": False, "error": "No Top 3 HL data on the server yet."}), 404
    info = {}
    computed = get_computed(vertical=vertical)
    if computed:
        for zm, zn in computed["tree"].items():
            for rm, rn in zn["rm_children"].items():
                for loc, ln in rn["location_children"].items():
                    for e in ln["employees"]:
                        info[e["id"]] = (e.get("name") or "", e.get("manager_name") or "", loc, rm, zm)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(HL_DUMP_HEADER)
    n = 0
    for r in hl["rows"]:
        hl_id, glid, types, hl_date, emp, ad, src, m2, m14, md, first = r
        if ids and emp not in ids:
            continue
        if month != "all" and not ad.startswith(month):
            continue
        if buckets and _hl_bucket(md) not in buckets:
            continue
        sale14 = _hl_sale_within(glid, ad)
        name, l2, loc, rm, zm = info.get(emp, ("", "", "", "", ""))
        w.writerow([hl_id, glid, types, hl_date, ad, "Direct assignment" if src == "direct" else "Company owner",
                    emp, name, l2, loc, rm, zm, "Yes" if m2 else "No", "Yes" if m14 else "No",
                    "Yes" if sale14 else "No", sale14, md, first])
        n += 1
    data = out.getvalue().encode("utf-8-sig")
    fname = f"top3_hl_{'since_1_jul' if month == 'all' else month}.csv"
    resp = Response(data, mimetype="text/csv")
    resp.headers["Content-Disposition"] = f'attachment; filename="{fname}"'
    resp.headers["X-Row-Count"] = str(n)
    return resp


@app.route("/healthz")
def healthz():
    """Tiny unauthenticated ping, for a keep-alive job (Render's free plan
    sleeps after 15 idle minutes and wipes everything pushed/uploaded)."""
    return jsonify({"ok": True, "up_since": SERVER_STARTED_AT})


@app.route("/api/status")
def api_status():
    """What the server is holding right now (push_local.py prints this)."""
    perf = _state["perf"] or {}
    app_ = _state["appinstall"] or {}
    sales = _state["sales"] or {}
    return jsonify({
        "ok": True,
        "server_started_at": SERVER_STARTED_AT,
        "backup": {"enabled": _backup["enabled"], "last_ok_at": _backup["last_ok_at"],
                   "last_error": _backup["last_error"], "restored_on_start": _backup["restored"],
                   "restore_error": _backup["restore_error"], "pending": len(_backup["dirty"])},
        "main": {"loaded": bool(_state["redash_rows"]), "rows": len(_state["redash_rows"] or []),
                 "at": _state["redash_pushed_at"] or None},
        "appinstall": {"loaded": _state["appinstall"] is not None, "at": _state["appinstall_uploaded_at"] or None,
                       "employees": len(app_.get("by_owner") or {})},
        "perf": {"loaded": _state["perf"] is not None, "at": _state["perf_uploaded_at"] or None,
                 "as_of": perf.get("as_of"), "employees": len(perf.get("emp") or {}),
                 "has_zero_tp": bool((perf.get("stats") or {}).get("has_zero_tp")),
                 "has_review": bool((perf.get("stats") or {}).get("has_review"))},
        "hl": {"loaded": _state["hl"] is not None, "at": _state["hl_uploaded_at"] or None,
               "rows": len((_state["hl"] or {}).get("rows") or [])},
        "hierarchy": {"loaded": _state["hierarchy_map"] is not None, "at": _state["hierarchy_uploaded_at"] or None,
                      "rows": _state["hierarchy_row_count"]},
        "budget": {"loaded": _state["budget"] is not None, "at": _state["budget_uploaded_at"] or None,
                   "rows": len((_state["budget"] or {}).get("rows") or [])},
        "hiring": {"loaded": _state["hiring"] is not None, "at": _state["hiring_uploaded_at"] or None,
                   "rows": len((_state["hiring"] or {}).get("rows") or [])},
        "sales": {"loaded": _state["sales"] is not None, "at": _state["sales_uploaded_at"] or None,
                  "as_of": sales.get("as_of")},
    })


@app.route("/api/upload-appinstall-status")
def upload_appinstall_status():
    return jsonify(dict(_appinstall_job, ok=True))


@app.route("/api/visit-log")
def visit_log():
    """Raw visit log, most recent first. Check this URL directly (same
    site-wide password) to see who's opened the dashboard and when."""
    entries = list(reversed(_read_visit_file()))
    return jsonify({"ok": True, "count": len(entries), "entries": entries})


@app.route("/api/logout-all", methods=["POST"])
def logout_all():
    """Every device has to type the login again (the password stays the same)."""
    ep = str(int(time.time()))
    with open(LOGIN_EPOCH_FILE, "w") as f:
        f.write(ep)
    _schedule_backup(LOGIN_EPOCH_FILE, bump=False)
    g.set_login_epoch = ep       # the person who pressed it stays logged in
    return jsonify({"ok": True})


@app.route("/api/visit", methods=["POST"])
def api_visit():
    return jsonify({"ok": True})      # logged in _require_dashboard_login


@app.route("/visits")
def visits_page():
    """Who opened the dashboard: one row per login name, plus the latest visits (IST)."""
    from html import escape
    entries = _read_visit_file()
    ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
    fmt = lambda ts: datetime.datetime.fromtimestamp(ts, ist).strftime("%d %b %Y, %I:%M %p")
    now = time.time()
    users = {}
    for e in entries:
        u = users.setdefault(e.get("who") or f"(no name given - login {e.get('name') or '?'})", {"n": 0, "n7": 0, "first": e["ts"], "last": e["ts"], "days": set()})
        u["n"] += 1
        u["n7"] += 1 if now - e["ts"] <= 7 * 86400 else 0
        u["first"] = min(u["first"], e["ts"]); u["last"] = max(u["last"], e["ts"])
        u["days"].add(datetime.datetime.fromtimestamp(e["ts"], ist).date())
    rows = "".join(
        f"<tr><td>{escape(n)}</td><td>{u['n']}</td><td>{u['n7']}</td><td>{len(u['days'])}</td>"
        f"<td>{fmt(u['last'])}</td><td>{fmt(u['first'])}</td></tr>"
        for n, u in sorted(users.items(), key=lambda kv: -kv[1]["last"]))
    recent = "".join(
        f"<tr><td>{fmt(e['ts'])}</td><td>{escape(e.get('who') or '-')}</td><td>{escape(e.get('name') or '?')}</td><td>{escape(str(e.get('ip') or '').split(',')[0])}</td></tr>"
        for e in reversed(entries[-200:]))
    since = fmt(entries[0]["ts"]) if entries else "-"
    html = f"""<!doctype html><html><head><meta charset="utf-8"><title>Dashboard visits</title>
<style>body{{font-family:Segoe UI,Arial,sans-serif;margin:24px;color:#1b2a3a}} h1{{font-size:20px;margin:0 0 4px}}
.sub{{color:#667;font-size:13px;margin-bottom:16px}} table{{border-collapse:collapse;margin-bottom:28px;font-size:14px}}
th,td{{border:1px solid #d8dee6;padding:6px 12px;text-align:left}} th{{background:#1F3A5F;color:#fff}}
td:nth-child(n+2){{font-variant-numeric:tabular-nums}}</style></head><body>
<form method="post" action="/api/logout-all" style="float:right" onsubmit="if(!confirm('Log out EVERY device? Everyone (except you) will have to type the dashboard login and password again. The password stays the same.')) return false; fetch('/api/logout-all',{{method:'POST'}}).then(()=>alert('Done - all other devices are logged out.')); return false;">
<button style="background:#B42318;color:#fff;border:0;border-radius:8px;padding:9px 14px;font-weight:700;cursor:pointer">Log out all devices</button></form>
<h1>Who opened the dashboard</h1>
<div class="sub">{len(entries)} visits logged since {since} (IST) · one visit = one page load · name = what the person typed the first time they opened the dashboard on that device</div>
<table><tr><th>Name</th><th>Visits</th><th>Last 7 days</th><th>Days active</th><th>Last visit</th><th>First visit</th></tr>{rows}</table>
<h1 style="font-size:16px">Latest 200 visits</h1>
<table><tr><th>When (IST)</th><th>Name</th><th>Login</th><th>IP</th></tr>{recent}</table></body></html>"""
    return Response(html, mimetype="text/html")


# ---------------------------------------------------------------------------
# Vertical filter (e.g. Inhouse / TC-Channel / Emerging)
# ---------------------------------------------------------------------------
VERTICAL_FIELD = "vertical_id"
VERTICAL_LABELS = {"1": "Inhouse", "56": "TC-Channel", "42": "Emerging", "65": "HT"}


def get_available_verticals(rows):
    """Look at whatever's actually in the pushed data rather than hardcoding
    just 1/42/56 — if a new vertical gets added to the query later, it shows
    up here automatically."""
    seen = set()
    for r in rows:
        v = r.get(VERTICAL_FIELD)
        if v is not None and str(v).strip() != "":
            seen.add(normalize_id(v))
    ordered = sorted(seen, key=lambda x: (x not in VERTICAL_LABELS, x))
    return [{"value": v, "label": VERTICAL_LABELS.get(v, f"Vertical {v}")} for v in ordered]


def filter_rows_by_vertical(rows, vertical):
    if not vertical or vertical == "all":
        return rows
    return [r for r in rows if normalize_id(r.get(VERTICAL_FIELD)) == normalize_id(vertical)]


# ---------------------------------------------------------------------------
# Merge + serve
# ---------------------------------------------------------------------------
def _prepared():
    """Redash rows with the sales dump layered on, plus the extras (sales /
    app-install by people who aren't an L1 row) and per-employee app-install
    numbers. Built once per push/upload, shared by every vertical view.
    Must be called with _lock held."""
    if _state["_prepared"] is None:
        rows, sales_extras = ingest.overlay_sales_on_rows(_state["redash_rows"], _state["sales"])
        rows = ingest.overlay_perf_on_rows(rows, _state["perf"], _state["sales"])
        app_emp, app_extras = ingest.app_by_employee(rows, _state["appinstall"])
        _state["_prepared"] = {
            "rows": rows, "sales_extras": sales_extras,
            "app_emp": app_emp, "app_extras": app_extras,
        }
    return _state["_prepared"]


def get_computed(vertical="all"):
    with _lock:
        if _state["redash_rows"] is None:
            return None
        cache = _state.setdefault("computed_by_vertical", {})
        key = vertical or "all"
        prep = _prepared()

        # Company-wide (all-vertical) headcount per (RM, location) — needed
        # so an ambiguous location's "true" RM is decided the same way no
        # matter which vertical someone is currently viewing. Only used by
        # the legacy location-sales overlay below.
        if _state.get("_company_headcount_by_rm_location") is None:
            hmap = _state["hierarchy_map"] or {}
            full_tree = merge_and_build_tree(prep["rows"], hmap)["tree"]
            _state["_company_headcount_by_rm_location"] = compute_company_headcount_by_rm_location(full_tree)

        if key not in cache:
            hmap = _state["hierarchy_map"] or {}
            rows = filter_rows_by_vertical(prep["rows"], key)
            computed = merge_and_build_tree(rows, hmap)
            computed["ambiguous_locations"] = []
            computed["unmatched_locations"] = []

            # Sales: the uploaded sales dump is the source of truth when it
            # exists. The old per-location Redash query (13308) is only used
            # as a fallback, so it can never overwrite dump-based numbers.
            if _state["sales"] is None and _state["location_sales_rows"]:
                overlay_result = apply_authoritative_location_sales(
                    computed["tree"], _state["location_sales_rows"],
                    _state["_company_headcount_by_rm_location"],
                )
                computed["ambiguous_locations"] = overlay_result["ambiguous"]
                computed["unmatched_locations"] = overlay_result["unmatched"]

            computed["extras_report"] = {}
            if _state["sales"] is not None:
                computed["extras_report"]["sales"] = ingest.apply_extras(
                    computed["tree"], prep["sales_extras"], key)
            ingest.apply_app_install(computed["tree"], prep["app_emp"])
            if _state["appinstall"] is not None:
                computed["extras_report"]["app"] = ingest.apply_extras(
                    computed["tree"], prep["app_extras"], key)
            cache[key] = computed
        return cache[key]


def gzip_json_response(obj):
    payload = json.dumps(obj)
    accept_encoding = request.headers.get("Accept-Encoding", "")
    if "gzip" in accept_encoding:
        compressed = gzip.compress(payload.encode("utf-8"))
        resp = Response(compressed, mimetype="application/json")
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
        return resp
    return Response(payload, mimetype="application/json")


@app.route("/api/dashboard-data")
def api_dashboard_data():
    try:
        vertical = request.args.get("vertical", "all")
        computed = get_computed(vertical=vertical)
        if computed is None:
            return jsonify({
                "ok": False,
                "error": "No data has been pushed yet. Run push_local.py from a machine with Redash access first.",
            })
        payload = tree_payload(computed)
        payload["ok"] = True
        payload["title"] = DASHBOARD_TITLE
        payload["redash_cached_at"] = _state["redash_pushed_at"]
        payload["hierarchy_uploaded_at"] = _state["hierarchy_uploaded_at"]
        payload["hierarchy_row_count"] = _state["hierarchy_row_count"]
        payload["location_sales_pushed_at"] = _state["location_sales_pushed_at"]
        payload["location_sales_row_count"] = len(_state["location_sales_rows"] or [])
        payload["ambiguous_locations"] = computed.get("ambiguous_locations", [])
        payload["unmatched_locations"] = computed.get("unmatched_locations", [])
        payload["served_at"] = time.time()
        payload["selected_vertical"] = vertical
        # With the last-3-weeks query pushed, the Performance tabs match the
        # App Install ones (3 weeks, last 3 weeks, MTD); otherwise WTD / MTD
        # straight from the main query.
        perf = _state["perf"]
        payload["available_periods"] = ((["wtd", "w3", "w2", "w1", "l3w"]
                                         + (["pm"] if (perf.get("stats") or {}).get("has_pm") else [])
                                         + ["mtd"]) if perf
                                        else ingest.available_periods(_state["redash_rows"], ["wtd", "mtd"]))
        payload["perf_period_labels"] = (perf or {}).get("period_labels", {})
        payload["l2_calls"] = ingest.l2_calls_by_name(perf)
        payload["perf_meta"] = None if perf is None else {
            "uploaded_at": _state["perf_uploaded_at"], "as_of": perf.get("as_of"), "stats": perf.get("stats", {})}
        payload["app_periods"] = ingest.APP_PERIODS
        payload["app_period_labels"] = (_state["appinstall"] or {}).get("period_labels", {})
        payload["sales_meta"] = None if _state["sales"] is None else {
            "uploaded_at": _state["sales_uploaded_at"], "as_of": _state["sales"]["as_of"],
            "stats": _state["sales"]["stats"],
        }
        payload["app_meta"] = None if _state["appinstall"] is None else {
            "uploaded_at": _state["appinstall_uploaded_at"], "stats": _state["appinstall"]["stats"],
            "source": _state["appinstall"].get("source", "upload"),
        }
        hl = _state["hl"]
        payload["hl_meta"] = None if hl is None else {
            "uploaded_at": _state["hl_uploaded_at"], "as_of": hl.get("as_of"),
            "since": hl.get("since"), "months": hl.get("months", []),
            "sales_loaded": bool((_state["sales"] or {}).get("glid_sale_dates")),
            "sales_from": (_state["sales"] or {}).get("first_sale_date"),
            "sales_to": (_state["sales"] or {}).get("as_of")}
        payload["hl_emp"] = _hl_bucket_agg(hl)
        payload["partner"] = _partner_payload()
        payload["hiring"] = _hiring_payload()
        payload["extras_report"] = computed.get("extras_report", {})
        payload["available_verticals"] = get_available_verticals(_state["redash_rows"])
        return gzip_json_response(payload)
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/api/employee/<employee_id>")
def api_employee(employee_id):
    try:
        vertical = request.args.get("vertical", "all")
        computed = get_computed(vertical=vertical)
        if computed is None:
            return jsonify({"ok": False, "error": "No data has been pushed yet."}), 404
        eid = normalize_id(employee_id)
        row = computed["employees"].get(eid)
        if row is None:
            return jsonify({"ok": False, "error": "Employee not found in latest data"}), 404
        hmap = _state["hierarchy_map"] or {}
        h = hmap.get(eid, {})
        enriched = dict(row)
        enriched["_am"] = h.get("am")
        enriched["_rm"] = h.get("rm")
        enriched["_zm"] = h.get("zm")
        return jsonify({"ok": True, "employee": enriched})
    except Exception as e:
        return jsonify({"ok": False, "error": str(e)}), 500


@app.route("/")
def index():
    # Always re-check the page, so a redeploy is picked up on the next load
    # (an old cached page + new data shows NaN).
    resp = send_from_directory(app.static_folder, "index.html", max_age=0)
    resp.headers["Cache-Control"] = "no-cache, must-revalidate"
    return resp


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
