"""
Ingestion of the two manual dumps that replaced Redash-side calculations:

  * SALES dump   (receipt-level export)  -> per-claimer WTD / MTD / M1 sales
  * APP-INSTALL dump (meeting-level export) -> per-owner unique-GLID install buckets

Both are parsed once at upload time into small dicts (never keeping the raw
rows around), persisted by app.py, and then layered onto the Redash-driven
ZM/RM/Location tree at compute time by the functions below.

Pure Python + openpyxl only (no pandas) so it runs on the Render free tier and
on locked-down Windows machines alike.
"""

import io
import re
import datetime
from collections import Counter, defaultdict

from dashboard_logic import METRIC_FIELDS, normalize_id, EMPLOYEE_ID_FIELD

# ---------------------------------------------------------------------------
# Sales dump rules (as specified by the business)
# ---------------------------------------------------------------------------
RECEIPT_STATUS_OK = {"cleared", "pending"}
SALE_STATUS_OK = {"hosted", "unused"}

# The dump names verticals in words; the dashboard works on vertical ids.
# Anything not listed (Tele, Inbound, ...) is outside this dashboard's scope.
SALES_VERTICAL_IDS = {
    "nsd top cities - inhouse fsf": "1",
    "nsd emerging markets - channel fsf": "42",
    "nsd top cities - channel fsf": "56",
    "nsd top cities fsf - high turnover": "65",
}

# Turnover slab text in the dump -> the dashboard's three buckets.
# Blank / "NAM" / anything unrecognised -> no_gst (same rule as everywhere else).
TURNOVER_UNDER = {"0 - 40 l", "40 l - 1.5 cr"}
TURNOVER_OVER = {"1.5 - 5 cr", "5 - 25 cr", "25 - 100 cr", "100 - 500 cr", "> 500 cr"}

SALES_PERIODS = ["wtd", "mtd", "w1", "w2", "w3", "l3w", "pm"]
# Order of the counters stored per (claimer, period); mapped to the logical
# metric names used everywhere in dashboard_logic.
SALES_KEYS = ["sales_count", "sales_value", "sales_count_under", "sales_value_under",
              "sales_count_over", "sales_value_over"]

APP_PERIODS = ["awtd", "aw1", "aw2", "aw3", "al3w", "apm", "amtd"]
APP_KEYS = ["app_met", "app_before", "app_after", "app_none"]


def ist_today():
    """Today's date in IST regardless of the server's timezone (Render = UTC)."""
    return (datetime.datetime.utcnow() + datetime.timedelta(hours=5, minutes=30)).date()


def _to_date(v):
    if v is None:
        return None
    if isinstance(v, datetime.datetime):
        return v.date()
    if isinstance(v, datetime.date):
        return v
    s = str(v).strip()
    if not s or s.lower() in ("nan", "nat", "none"):
        return None
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        pass
    # CSV exports: day-first Indian formats like 03-11-2026, 03/11/2026 10:22, 03-Nov-2026
    head = s.split(" ")[0].split("T")[0]
    for fmt in ("%d-%m-%Y", "%d/%m/%Y", "%d-%b-%Y", "%d %b %Y", "%d-%b-%y", "%d/%m/%y", "%d.%m.%Y"):
        try:
            return datetime.datetime.strptime(head if " " not in fmt else s[:11], fmt).date()
        except ValueError:
            continue
    return None


def _norm_text(v):
    return " ".join(str(v).strip().lower().split()) if v is not None else ""


def _iter_csv_dicts(file_bytes, required):
    import csv
    for enc in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            text = file_bytes.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    sample = text[:20000]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    rd = csv.reader(io.StringIO(text), dialect)
    header = next(rd, None)
    if header is None:
        raise ValueError("The uploaded file is empty.")
    header = [str(h).strip() for h in header]
    missing = [c for c in required if c not in header]
    if missing:
        raise ValueError(f"Uploaded sheet is missing expected column(s): {missing}")
    idx = {name: header.index(name) for name in required}

    def gen():
        for row in rd:
            if not row:
                continue
            yield {k: (row[i] if i < len(row) and row[i] != "" else None) for k, i in idx.items()}
    return gen()


def _iter_dicts(file_bytes, required):
    """Stream an .xlsx (or .csv) as dicts keyed by header name. Tolerates rows
    that are shorter than the header (openpyxl read-only mode can truncate them)."""
    if file_bytes[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ValueError("This is an old-format .xls file. Open it in Excel and Save As "
                         ".xlsx (or CSV), then upload that.")
    if file_bytes[:2] != b"PK":          # not a zip -> not .xlsx; treat as CSV text
        return _iter_csv_dicts(file_bytes, required)
    from openpyxl import load_workbook

    wb = load_workbook(io.BytesIO(file_bytes), read_only=True, data_only=True)
    ws = wb.active
    it = ws.iter_rows(values_only=True)
    header = next(it, None)
    if header is None:
        raise ValueError("The uploaded sheet is empty.")
    header = [str(h).strip() if h is not None else "" for h in header]
    missing = [c for c in required if c not in header]
    if missing:
        raise ValueError(f"Uploaded sheet is missing expected column(s): {missing}")
    idx = {name: header.index(name) for name in required}
    n = len(header)

    def gen():
        for row in it:
            if row is None:
                continue
            yield {k: (row[i] if i < len(row) else None) for k, i in idx.items()}
    return gen()


# ---------------------------------------------------------------------------
# SALES
# ---------------------------------------------------------------------------
def _sales_periods_for(d, as_of):
    """Which of wtd / mtd / m1 a sale date falls in. Same convention as the
    Redash query: today itself is never included (date < as_of)."""
    if d is None or d >= as_of:
        return []
    out = []
    monday = as_of - datetime.timedelta(days=as_of.weekday())
    month_start = as_of.replace(day=1)
    prev_month_start = (month_start - datetime.timedelta(days=1)).replace(day=1)
    if monday <= d:
        out.append("wtd")
    if month_start <= d:
        out.append("mtd")
    if prev_month_start <= d < month_start:
        out.append("m1")
        out.append("pm")      # previous calendar month (dashboard period)
    # Last 3 full Mon-Sun weeks (w1 = most recent) and the three combined.
    for i, key in enumerate(("w1", "w2", "w3")):
        start = monday - datetime.timedelta(days=7 * (i + 1))
        if start <= d < start + datetime.timedelta(days=7):
            out.append(key)
    if monday - datetime.timedelta(days=21) <= d < monday:
        out.append("l3w")
    return [p for p in out if p in SALES_PERIODS]


SALES_COLUMNS = ["GL USER ID", "Receipt", "Entered On", "Receipt Status", "Sale Status", "Claimed By ID",
                 "Vertical", "mode", "turnover", "Claimed Location", "Regional Manager"]


def payout_cycle(d):
    """Partner payout cycle a sale date belongs to: 26th of the previous month
    to the 25th -> labelled by the month it ends in (26 Oct-25 Nov = '2026-11')."""
    if d.day >= 26:
        y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    else:
        y, m = d.year, d.month
    return f"{y:04d}-{m:02d}"


def parse_sales_dump(file_bytes, as_of=None):
    return parse_sales_rows(_iter_dicts(file_bytes, SALES_COLUMNS), as_of)


def parse_sales_rows(row_iter, as_of=None):
    as_of = as_of or ist_today()
    stats = Counter()
    out_of_scope = Counter()
    unknown_turnover = Counter()
    seen_receipts = set()
    by_claimer = {}
    glid_last_sale = {}
    glid_sale_dates = defaultdict(set)   # GLID -> every valid sale date (Top 3 HL 14-day conversion)
    # Partner hostings: valid sales per Claimed Location per payout cycle, any vertical
    loc_cycle = defaultdict(Counter)
    loc_info = {}

    for r in row_iter:
        stats["rows_read"] += 1
        if _norm_text(r["Receipt Status"]) not in RECEIPT_STATUS_OK or \
           _norm_text(r["Sale Status"]) not in SALE_STATUS_OK:
            stats["dropped_by_status"] += 1
            continue
        receipt = normalize_id(r["Receipt"])
        if receipt and receipt in seen_receipts:
            stats["dropped_duplicate_receipt"] += 1   # multi-service receipt = one sale
            continue
        if receipt:
            seen_receipts.add(receipt)
        # GLID -> latest valid sale date (any vertical), used to mark Hot
        # Prospects / HLs as converted. Today's entries are left out, same
        # as every other number.
        glid = normalize_id(r.get("GL USER ID"))
        sd = _to_date(r["Entered On"])
        if glid and sd is not None and sd < as_of:
            iso = sd.isoformat()
            if iso > glid_last_sale.get(glid, ""):
                glid_last_sale[glid] = iso
            glid_sale_dates[glid].add(iso)
        if sd is not None and sd < as_of:
            loc = re.sub(r"\s+", " ", str(r.get("Claimed Location") or "")).strip()
            if loc and loc.lower() not in ("nan", "none", "-"):
                loc_cycle[loc][payout_cycle(sd)] += 1
                info = loc_info.setdefault(loc, {"rm": Counter(), "vertical": Counter()})
                info["rm"][str(r.get("Regional Manager") or "").strip()] += 1
                info["vertical"][str(r.get("Vertical") or "").strip()] += 1
        vname = _norm_text(r["Vertical"])
        vid = SALES_VERTICAL_IDS.get(vname)
        if not vid:
            stats["out_of_scope_vertical"] += 1
            out_of_scope[str(r["Vertical"]).strip()] += 1
            continue
        cid = normalize_id(r["Claimed By ID"])
        if not cid:
            stats["no_claimer"] += 1
            continue
        periods = _sales_periods_for(_to_date(r["Entered On"]), as_of)
        if not periods:
            stats["outside_periods"] += 1
            continue

        t = _norm_text(r["turnover"])
        if t in TURNOVER_UNDER:
            bucket = "under"
        elif t in TURNOVER_OVER:
            bucket = "over"
        else:
            bucket = "no_gst"
            if t and t not in ("nam", "na", "-", "nan"):
                unknown_turnover[str(r["turnover"]).strip()] += 1
        annual = 1 if _norm_text(r["mode"]) == "normal" else 0

        rec = by_claimer.get(cid)
        if rec is None:
            rec = by_claimer[cid] = {
                "vertical_id": vid,
                "location": r["Claimed Location"],
                "rm": r["Regional Manager"],
                "p": {},
            }
        for p in periods:
            acc = rec["p"].setdefault(p, [0] * len(SALES_KEYS))
            acc[0] += 1
            acc[1] += annual
            if bucket == "under":
                acc[2] += 1
                acc[3] += annual
            elif bucket == "over":
                acc[4] += 1
                acc[5] += annual
        stats["sales_kept"] += 1

    return {
        "as_of": as_of.isoformat(),
        "by_claimer": by_claimer,
        "glid_last_sale": glid_last_sale,
        "glid_sale_dates": {g: sorted(v) for g, v in glid_sale_dates.items()},
        "first_sale_date": min((min(v) for v in glid_sale_dates.values()), default=None),
        "loc_cycle": {loc: dict(c) for loc, c in loc_cycle.items()},
        "loc_info": {loc: {"rm": i["rm"].most_common(1)[0][0] if i["rm"] else "",
                           "vertical": i["vertical"].most_common(1)[0][0] if i["vertical"] else ""}
                     for loc, i in loc_info.items()},
        "stats": dict(stats),
        "out_of_scope_verticals": dict(out_of_scope),
        "unknown_turnover_values": dict(unknown_turnover),
    }


# ---------------------------------------------------------------------------
# APP INSTALL
# ---------------------------------------------------------------------------
APPINSTALL_COLUMNS = ["glid", "meeting_id", "meeting_date", "week_start", "in_last_3_weeks",
                      "in_mtd", "vertical_id", "employee_id", "employee_location", "first_install_date"]


def parse_appinstall_dump(file_bytes):
    return parse_appinstall_rows(_iter_dicts(file_bytes, APPINSTALL_COLUMNS))


def parse_appinstall_rows(row_iter, as_of=None):
    """Meeting-level dump -> per (period, GLID, vertical): the FIRST meeting in
    that period decides who gets credit and whether the app was already there.

      before : first install date  <  first meeting date   (already had the app)
      after  : first install date >= first meeting date    (installed after we met)
      none   : never installed

    Each GLID is counted once per period, so totals roll up by plain addition.
    """
    as_of = as_of or ist_today()
    this_monday = as_of - datetime.timedelta(days=as_of.weekday())
    month_start = as_of.replace(day=1)
    prev_month_start = (month_start - datetime.timedelta(days=1)).replace(day=1)
    stats = Counter()
    first = {}   # (period_key, glid, vertical) -> (meeting_date, meeting_id, employee_id, location, install_date)
    weeks = set()
    min_md = None

    def _mid(v):
        try:
            return int(float(v))
        except (TypeError, ValueError):
            return 0

    for r in row_iter:
        stats["meetings_read"] += 1
        md = _to_date(r["meeting_date"])
        glid = normalize_id(r["glid"])
        eid = normalize_id(r["employee_id"])
        if md is None or not glid or not eid:
            stats["dropped_bad_row"] += 1
            continue
        vid = normalize_id(r["vertical_id"])
        if min_md is None or md < min_md:
            min_md = md
        keys = []
        if _norm_text(r["in_last_3_weeks"]) == "yes":
            ws = _to_date(r["week_start"])
            if ws is not None:
                weeks.add(ws)
                keys.append("wk:" + ws.isoformat())
            keys.append("al3w")
        if _norm_text(r["in_mtd"]) == "yes":
            keys.append("amtd")
        # Week to date: this Monday up to yesterday (the query's flags don't
        # cover it, but its meeting window does).
        if this_monday <= md < as_of:
            keys.append("awtd")
        # Previous calendar month (needs the query window to start on the 1st
        # of last month).
        if prev_month_start <= md < month_start:
            keys.append("apm")
        if not keys:
            stats["outside_periods"] += 1
            continue
        cand = (md, _mid(r["meeting_id"]), eid, r["employee_location"], _to_date(r["first_install_date"]))
        for k in keys:
            key = (k, glid, vid)
            cur = first.get(key)
            if cur is None or cand[:2] < cur[:2]:
                first[key] = cand

    # Previous month only if the query window really reaches back to its 1st
    # (older query versions start ~3 weeks back -> a partial month; drop it).
    pm_covered = min_md is not None and min_md <= prev_month_start + datetime.timedelta(days=3)
    if not pm_covered:
        first = {k: v for k, v in first.items() if k[0] != "apm"}

    # Most recent complete week = aw1, then aw2, aw3.
    week_order = sorted(weeks, reverse=True)[:3]
    week_key_to_period = {"wk:" + w.isoformat(): f"aw{i + 1}" for i, w in enumerate(week_order)}
    labels = {"awtd": "WTD", "al3w": "Last 3 weeks", "amtd": "MTD"}
    if pm_covered:
        labels["apm"] = prev_month_start.strftime("%b")
    for i, w in enumerate(week_order):
        end = w + datetime.timedelta(days=6)
        if w.month == end.month:
            labels[f"aw{i + 1}"] = f"{w.day}–{end.day} {end.strftime('%b')}"
        else:
            labels[f"aw{i + 1}"] = f"{w.day} {w.strftime('%b')}–{end.day} {end.strftime('%b')}"

    by_owner = {}
    for (k, glid, vid), (md, _m, eid, loc, inst) in first.items():
        p = week_key_to_period.get(k, k if k in ("awtd", "al3w", "amtd", "apm") else None)
        if p is None:
            continue
        rec = by_owner.get(eid)
        if rec is None:
            rec = by_owner[eid] = {"vertical_id": vid, "location": loc, "p": {}}
        acc = rec["p"].setdefault(p, [0, 0, 0, 0])
        acc[0] += 1
        if inst is None:
            acc[3] += 1
        elif inst < md:
            acc[1] += 1
        else:
            acc[2] += 1
        stats["glid_periods"] += 1

    return {
        "by_owner": by_owner,
        "period_labels": {p: labels[p] for p in APP_PERIODS if p in labels},
        "stats": dict(stats),
    }


# ---------------------------------------------------------------------------
# Layering onto the Redash-driven data
# ---------------------------------------------------------------------------
def overlay_sales_on_rows(rows, sales):
    """Return (new_rows, extras). Each L1 row gets its sales written into the
    same columns the old Redash query used (so every existing metric / filter
    / rollup keeps working untouched). Claimers who are NOT an L1 row (TLs,
    pool IDs, managers) can't be shown as an employee, so they come back as
    `extras` to be added at location / RM / ZM level instead."""
    by = (sales or {}).get("by_claimer", {}) if sales else {}
    l1_ids = set()
    new_rows = []
    for r in rows:
        cid = normalize_id(r.get(EMPLOYEE_ID_FIELD))
        l1_ids.add(cid)
        rec = by.get(cid)
        nr = dict(r)
        for period in SALES_PERIODS:
            fields = METRIC_FIELDS[period]
            acc = (rec["p"].get(period) if rec else None) or [0] * len(SALES_KEYS)
            for key, val in zip(SALES_KEYS, acc):
                col = fields.get(key)
                if col:
                    nr[col] = val
        new_rows.append(nr)

    extras = []
    for cid, rec in by.items():
        if cid in l1_ids:
            continue
        metrics = {p: dict(zip(SALES_KEYS, acc)) for p, acc in rec["p"].items()}
        extras.append({"vertical_id": rec["vertical_id"], "location": rec["location"],
                       "rm": rec.get("rm"), "metrics": metrics})
    return new_rows, extras


def app_by_employee(rows, app):
    """Split app-install owners into (L1 employee metrics, extras)."""
    by = (app or {}).get("by_owner", {}) if app else {}
    l1_ids = {normalize_id(r.get(EMPLOYEE_ID_FIELD)) for r in rows}
    emp = {}
    extras = []
    for eid, rec in by.items():
        metrics = {p: dict(zip(APP_KEYS, acc)) for p, acc in rec["p"].items()}
        if eid in l1_ids:
            emp[eid] = metrics
        else:
            extras.append({"vertical_id": rec["vertical_id"], "location": rec["location"],
                           "rm": None, "metrics": metrics})
    return emp, extras


def _zero_app():
    return {k: 0 for k in APP_KEYS}


def apply_app_install(tree, emp_metrics):
    """Attach app-install metrics (under the keys aw1..amtd) to every employee
    summary and roll them up Location -> RM -> ZM by plain addition."""
    for zm_node in tree.values():
        zm_tot = {p: _zero_app() for p in APP_PERIODS}
        for rm_node in zm_node["rm_children"].values():
            rm_tot = {p: _zero_app() for p in APP_PERIODS}
            for loc_node in rm_node["location_children"].values():
                loc_tot = {p: _zero_app() for p in APP_PERIODS}
                for emp in loc_node["employees"]:
                    em = emp_metrics.get(emp["id"], {})
                    for p in APP_PERIODS:
                        vals = em.get(p) or _zero_app()
                        emp["metrics"][p] = dict(vals)
                        for k in APP_KEYS:
                            loc_tot[p][k] += vals[k]
                for p in APP_PERIODS:
                    loc_node["metrics"][p] = loc_tot[p]
                    for k in APP_KEYS:
                        rm_tot[p][k] += loc_tot[p][k]
            for p in APP_PERIODS:
                rm_node["metrics"][p] = rm_tot[p]
                for k in APP_KEYS:
                    zm_tot[p][k] += rm_tot[p][k]
        for p in APP_PERIODS:
            zm_node["metrics"][p] = zm_tot[p]


OUTSIDE_LABEL = "(Partner / outside hierarchy)"


def apply_extras(tree, extras, vertical):
    """Add non-L1 sales / app numbers at Location -> RM -> ZM level. Returns
    {"placed": n, "unplaced": [location names]} so nothing vanishes silently.
    The location is matched by name; if the same name sits under several RMs,
    the RM named in the dump wins, else the branch with the most people."""
    occ = defaultdict(list)
    for zm_node in tree.values():
        for rm_name, rm_node in zm_node["rm_children"].items():
            for loc_name, loc_node in rm_node["location_children"].items():
                occ[loc_name].append((zm_node, rm_name, rm_node, loc_node))

    placed = 0
    unplaced = Counter()
    unplaced_units = Counter()   # how many sales / GLIDs that represents, per period
    for ex in extras:
        if vertical not in (None, "", "all") and normalize_id(ex["vertical_id"]) != normalize_id(vertical):
            continue
        cands = occ.get(ex["location"])
        if not cands or cands[0][1] == OUTSIDE_LABEL:
            # Location not in the hierarchy (partner / channel offices). Park
            # it under a visible "outside hierarchy" ZM so the company totals
            # still equal the dump exactly instead of silently dropping it.
            loc = str(ex["location"] or "(blank)")
            unplaced[loc] += 1
            for period, vals in ex["metrics"].items():
                unplaced_units[period] += vals.get("sales_count", vals.get("app_met", 0))
            zm_node = tree.setdefault(OUTSIDE_LABEL, {"metrics": {}, "rm_children": {}, "headcount": 0})
            rm_node = zm_node["rm_children"].setdefault(
                OUTSIDE_LABEL, {"metrics": {}, "location_children": {}, "headcount": 0})
            loc_node = rm_node["location_children"].setdefault(
                loc, {"metrics": {}, "headcount": 0, "employees": []})
            occ[loc] = [(zm_node, OUTSIDE_LABEL, rm_node, loc_node)]
            for period, vals in ex["metrics"].items():
                for node in (loc_node, rm_node, zm_node):
                    m = node["metrics"].setdefault(period, {})
                    for k, v in vals.items():
                        m[k] = (m.get(k) or 0) + v
            continue
        if len(cands) > 1:
            hinted = [c for c in cands if ex.get("rm") and c[1] == ex["rm"]]
            cands = hinted or sorted(cands, key=lambda c: -c[3]["headcount"])
        zm_node, _rm, rm_node, loc_node = cands[0]
        for period, vals in ex["metrics"].items():
            for node in (loc_node, rm_node, zm_node):
                m = node["metrics"].setdefault(period, {})
                for k, v in vals.items():
                    m[k] = (m.get(k) or 0) + v
        placed += 1
    return {"placed": placed, "unplaced": dict(unplaced), "unplaced_units": dict(unplaced_units)}


def available_periods(rows, candidates):
    """A period is offered only if the pushed query actually contains its
    columns -- so dropping M1 from the query drops the M1 tab, not zeros."""
    if not rows:
        return []
    sample = rows[0]
    return [p for p in candidates
            if (METRIC_FIELDS[p].get("total_meet") or "") in sample]


# ---------------------------------------------------------------------------
# PERFORMANCE BY PERIOD (companion Redash query: last 3 weeks + MTD)
#
# The query returns two kinds of rows:
#   row_kind = 'emp'  : one per L1 x period -- meetings, calls, HL counts
#   row_kind = 'lead' : one per L1 x period x GLID that was a Hot Prospect
#                       and/or Top-3 HL in that period, with its anchor date,
#                       L2-met flag, TP>200 flag and turnover bucket.
# Conversion is NOT in the query: a lead counts as converted when its GLID
# has a valid sale in the uploaded sales dump on/after the lead's anchor date
# (same rule the old query used against ar_receipts).
# ---------------------------------------------------------------------------
PERF_PERIODS = ["wtd", "w1", "w2", "w3", "l3w", "mtd", "pm"]
PERF_EMP_KEYS = ["total_meet", "fresh_meet", "followup_meet", "self_meet", "with_mgr_meet",
                 "working_days", "total_meet_under", "followup_meet_under", "with_mgr_meet_under",
                 "total_meet_over", "followup_meet_over", "with_mgr_meet_over",
                 "total_attempts", "call_answered", "avg_tt_secs", "hl_assigned", "hl_meeting_done"]
PERF_REQUIRED = ["row_kind", "employee_id", "period"] + PERF_EMP_KEYS + [
    "glid", "turnover_bucket", "is_hp", "hp_anchor_date", "hp_with_mgr", "hp_tp_sum", "hp_tp_over_200",
    "is_hl", "hl_anchor_date", "hl_with_mgr", "hl_tp_over_200"]
# Optional columns (older versions of the query don't have them).
PERF_EMP_KEYS = PERF_EMP_KEYS + ["zero_tp_meet", "alone_meet", "reviewed_meet"]
_BUCKET = {"under_1.5cr": 1, "over_1.5cr": 2}


def _num0(v):
    try:
        return float(v) if v is not None and v != "" else 0.0
    except (TypeError, ValueError):
        return 0.0


def week_labels(as_of):
    monday = as_of - datetime.timedelta(days=as_of.weekday())
    month_start = as_of.replace(day=1)
    prev_month_start = (month_start - datetime.timedelta(days=1)).replace(day=1)
    labels = {"l3w": "Last 3 weeks", "mtd": "MTD", "pm": prev_month_start.strftime("%b")}
    for i, key in enumerate(("w1", "w2", "w3")):
        w = monday - datetime.timedelta(days=7 * (i + 1))
        end = w + datetime.timedelta(days=6)
        labels[key] = (f"{w.day}–{end.day} {end.strftime('%b')}" if w.month == end.month
                       else f"{w.day} {w.strftime('%b')}–{end.day} {end.strftime('%b')}")
    return labels


def parse_perf_rows(row_iter, as_of=None):
    """Redash rows -> compact structure that is cheap to push and store."""
    as_of = as_of or ist_today()
    stats = Counter()
    emp = {}
    leads = []
    mgr = {}     # L2 id -> {"name": ..., "p": {period: [attempts, answered, avg_tt_secs]}}
    for r in row_iter:
        kind = _norm_text(r.get("row_kind"))
        period = _norm_text(r.get("period"))
        eid = normalize_id(r.get("employee_id"))
        if period not in PERF_PERIODS or not eid:
            stats["dropped_bad_row"] += 1
            continue
        if kind == "emp":
            emp.setdefault(eid, {})[period] = [round(_num0(r.get(k)), 2) for k in PERF_EMP_KEYS]
            stats["emp_rows"] += 1
            if period == "pm":
                stats["has_pm"] = 1
            if "zero_tp_meet" in r:
                stats["has_zero_tp"] = 1
            if "reviewed_meet" in r:
                stats["has_review"] = 1
        elif kind == "lead":
            glid = normalize_id(r.get("glid"))
            if not glid:
                stats["dropped_bad_row"] += 1
                continue
            hp_a = _to_date(r.get("hp_anchor_date"))
            hl_a = _to_date(r.get("hl_anchor_date"))
            is_hp = int(_num0(r.get("is_hp")) > 0)
            is_hl = int(_num0(r.get("is_hl")) > 0)
            leads.append([eid, period, glid, _BUCKET.get(_norm_text(r.get("turnover_bucket")), 0),
                          is_hp, hp_a.isoformat() if (is_hp and hp_a) else "",
                          int(_num0(r.get("hp_with_mgr")) > 0), round(_num0(r.get("hp_tp_sum")), 1),
                          int(_num0(r.get("hp_tp_over_200")) > 0),
                          is_hl, hl_a.isoformat() if (is_hl and hl_a) else "",
                          int(_num0(r.get("hl_with_mgr")) > 0), int(_num0(r.get("hl_tp_over_200")) > 0)])
            stats["lead_rows"] += 1
        elif kind == "mgr":
            rec = mgr.setdefault(eid, {"name": str(r.get("name") or "").strip(), "p": {}})
            rec["p"][period] = [_num0(r.get("total_attempts")), _num0(r.get("call_answered")),
                                round(_num0(r.get("avg_tt_secs")), 1)]
            stats["mgr_rows"] += 1
        else:
            stats["dropped_bad_row"] += 1
    return {"as_of": as_of.isoformat(), "period_labels": week_labels(as_of),
            "emp": emp, "leads": leads, "mgr": mgr, "stats": dict(stats)}


def l2_calls_by_name(perf):
    """L2 own-call numbers keyed by L2 name (the tree groups L1s under their
    manager's name). Names shared by two different L2s are left out rather
    than mixed up."""
    out, seen = {}, {}
    for eid, rec in ((perf or {}).get("mgr") or {}).items():
        name = rec.get("name")
        if not name:
            continue
        if name in seen and seen[name] != eid:
            out[name] = None
            continue
        seen[name] = eid
        out[name] = {p: {"attempts": int(v[0]), "answered": int(v[1]), "talktime": _hhmmss(v[2])}
                     for p, v in rec["p"].items()}
    return {k: v for k, v in out.items() if v}


def _hhmmss(secs):
    secs = int(secs or 0)          # floor, like the query's floor()
    return f"{secs // 3600:02d}:{(secs % 3600) // 60:02d}:{secs % 60:02d}"


def overlay_perf_on_rows(rows, perf, sales):
    """Write each L1's last-3-weeks / MTD numbers into the row columns that
    METRIC_FIELDS (and the employee pop-up) read, filling conversions from
    the sales dump. Rows are modified in place (they are already copies)."""
    if not perf:
        return rows
    last_sale = (sales or {}).get("glid_last_sale", {})
    # (eid, period) -> counters
    agg = defaultdict(Counter)
    for (eid, period, glid, bucket, is_hp, hp_a, hp_wm, hp_tps, hp_tp200,
         is_hl, hl_a, hl_wm, hl_tp200) in perf["leads"]:
        a = agg[(eid, period)]
        sold = last_sale.get(glid, "")
        sfx = ("", "_under" if bucket == 1 else "_over" if bucket == 2 else None)
        for suf in sfx:
            if suf is None:
                continue
            if is_hp:
                conv = 1 if (sold and hp_a and sold >= hp_a) else 0
                a["hot_total" + suf] += 1
                a["hot_mgr" + suf] += hp_wm
                a["hp_converted" + suf] += conv
                a["hp_converted_met" + suf] += conv * hp_wm
                a["hp_tp_over_200" + suf] += hp_tp200
                if suf == "":
                    a["hp_tp_sum_met"] += hp_tps if hp_wm else 0
            if is_hl:
                conv = 1 if (sold and hl_a and sold >= hl_a) else 0
                a["hl_assigned_unique" + suf] += 1
                a["hl_l2_met" + suf] += hl_wm
                a["hl_converted" + suf] += conv
                a["hl_converted_met" + suf] += conv * hl_wm
                a["hl_tp_over_200" + suf] += hl_tp200
            # Combined pool: an HL takes precedence (its date / L2 check),
            # same as the query's combined_lead_pool.
            anchor, wm = (hl_a, hl_wm) if is_hl else (hp_a, hp_wm)
            conv = 1 if (sold and anchor and sold >= anchor) else 0
            a["combined_total" + suf] += 1
            a["combined_l2_met" + suf] += wm
            a["combined_converted" + suf] += conv
            a["combined_converted_met" + suf] += conv * wm

    emp = perf["emp"]
    from dashboard_logic import METRIC_FIELDS  # local: avoids import cycle at load
    for r in rows:
        eid = normalize_id(r.get(EMPLOYEE_ID_FIELD))
        for p in PERF_PERIODS:
            F = METRIC_FIELDS[p]
            e = dict(zip(PERF_EMP_KEYS, (emp.get(eid, {}).get(p) or [0] * len(PERF_EMP_KEYS))))
            e.setdefault("zero_tp_meet", 0)   # data pushed before this column existed
            e.setdefault("alone_meet", 0)
            e.setdefault("reviewed_meet", 0)
            a = agg.get((eid, p), Counter())
            put = lambda key, val: r.__setitem__(F[key], val) if F.get(key) else None
            put("total_meet", e["total_meet"]); put("fresh_meet", e["fresh_meet"])
            put("followup_meet", e["followup_meet"]); put("with_mgr_meet_general", e["with_mgr_meet"])
            put("working_days", e["working_days"])
            put("zero_tp_meet", e["zero_tp_meet"])
            put("alone_meet", e["alone_meet"]); put("reviewed_meet", e["reviewed_meet"])
            for suf in ("_under", "_over"):
                put("total_meet" + suf, e["total_meet" + suf])
                put("followup_meet" + suf, e["followup_meet" + suf])
                put("with_mgr_meet" + suf, e["with_mgr_meet" + suf])
            put("hl_assigned", e["hl_assigned"])
            r[f"self_meet_{p}"] = e["self_meet"]
            r[f"with_mgr_meet_{p}"] = e["with_mgr_meet"]
            r[f"total_attempts_{p}"] = e["total_attempts"]
            r[f"call_answered_{p}"] = e["call_answered"]
            r[f"avg_tt_secs_{p}"] = e["avg_tt_secs"]
            r[f"avg_tt_hhmmss_{p}"] = _hhmmss(e["avg_tt_secs"])
            r[f"hl_meeting_done_{p}"] = e["hl_meeting_done"]

            put("hot_total", a["hot_total"]); put("hot_mgr", a["hot_mgr"])
            put("hot_self", a["hot_total"] - a["hot_mgr"])
            put("hp_converted", a["hp_converted"]); put("hp_converted_met", a["hp_converted_met"])
            put("hp_tp_sum_met", a["hp_tp_sum_met"]); put("hp_tp_over_200", a["hp_tp_over_200"])
            put("hl_l2_met", a["hl_l2_met"]); put("hl_converted", a["hl_converted"])
            put("hl_converted_met", a["hl_converted_met"]); put("hl_tp_over_200", a["hl_tp_over_200"])
            for k in ("combined_total", "combined_l2_met", "combined_converted", "combined_converted_met"):
                put(k, a[k])
            for suf in ("_under", "_over"):
                put("hot_total" + suf, a["hot_total" + suf]); put("hot_mgr" + suf, a["hot_mgr" + suf])
                put("hp_converted" + suf, a["hp_converted" + suf])
                put("hp_converted_met" + suf, a["hp_converted_met" + suf])
                put("hp_tp_over_200" + suf, a["hp_tp_over_200" + suf])
                put("hl_assigned" + suf, a["hl_assigned_unique" + suf])
                put("hl_l2_met" + suf, a["hl_l2_met" + suf]); put("hl_converted" + suf, a["hl_converted" + suf])
                put("hl_converted_met" + suf, a["hl_converted_met" + suf])
                put("hl_tp_over_200" + suf, a["hl_tp_over_200" + suf])
                for k in ("combined_total", "combined_l2_met", "combined_converted", "combined_converted_met"):
                    put(k + suf, a[k + suf])
    return rows


# ---------------------------------------------------------------------------
# Hiring funnel: weekly nominations -> joined training on Monday -> ID created
# Three kinds of files (told apart by their header row, not by file name):
#   * nominations  : ATS export (.xls that is really an HTML table) with
#                    "Job Offer ID", "Call Date", "Vertical", "Mobile", "Location"
#   * joining report (one per training batch, .xlsx): sheet with "Offer ID",
#                    "Mobile", "DOJ", "status", "AM/BM", "RM", "ZM"
#   * ID creation  : employee export (.xls HTML) with "Employee ID",
#                    "Creation Date", "Mobile No", "JobOffer ID"
# Matched on the executive's mobile number (last 10 digits); the offer ID is
# used as a fallback because some joining reports carry rounded numbers
# like 9030000000.
# ---------------------------------------------------------------------------
from html.parser import HTMLParser as _HTMLParser


class _TableParser(_HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows, self._row, self._cell = [], None, None

    def handle_starttag(self, tag, attrs):
        if tag == "tr":
            self._row = []
        elif tag in ("td", "th") and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cell is not None:
            self._row.append(" ".join("".join(self._cell).split()))
            self._cell = None
        elif tag == "tr" and self._row is not None:
            self.rows.append(self._row)
            self._row = None

    def handle_data(self, data):
        if self._cell is not None:
            self._cell.append(data)


def _sheets_from_bytes(data):
    """Return a list of tables (list of rows) from an .xlsx or an HTML '.xls'."""
    head = data[:2048].lstrip().lower()
    if head.startswith(b"<") or b"<table" in head:
        p = _TableParser()
        p.feed(data.decode("utf-8", errors="ignore"))
        return [p.rows]
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    return [[list(r) for r in ws.iter_rows(values_only=True)] for ws in wb.worksheets]


def _hdr_idx(row):
    return {str(c).strip().lower(): i for i, c in enumerate(row) if c is not None and str(c).strip()}


def _mobile(v):
    if v is None:
        return ""
    if isinstance(v, float):
        v = int(v)
    d = re.sub(r"\D", "", str(v))
    return d[-10:] if len(d) >= 10 else ""


def _offer(v):
    if v is None or str(v).strip() == "":
        return ""
    try:
        return str(int(float(str(v).strip())))
    except ValueError:
        return str(v).strip()


def _hdate(v):
    if v is None or v == "":
        return None
    if isinstance(v, datetime.datetime):
        return v.date().isoformat()
    if isinstance(v, datetime.date):
        return v.isoformat()
    s = str(v).strip()
    for fmt in ("%d-%b-%y", "%d-%b-%Y", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y"):
        try:
            return datetime.datetime.strptime(s, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def hiring_vertical(v):
    v = str(v or "")
    if "top cities - channel" in v.lower():
        return "TC"
    if "emerging markets - channel" in v.lower():
        return "EM"
    if re.match(r"^nsd tele", v, flags=re.I):
        return "Tele"
    return None


def _strip_direct(v):
    return re.sub(r"^direct-\s*", "", str(v or "").strip(), flags=re.I)


def parse_hiring_files(files):
    """files: list of (name, bytes). Returns the matched records the dashboard
    needs -- no mobile numbers or e-mails leave the laptop."""
    noms, joins, ids, unknown = {}, [], {}, []
    for name, data in files:
        kinds = []
        for table in _sheets_from_bytes(data):
            hrow = None
            for i, row in enumerate(table[:15]):
                h = _hdr_idx(row)
                if "job offer id" in h and "call date" in h:
                    hrow, kind = i, "nom"
                elif "employee id" in h and "creation date" in h:
                    hrow, kind = i, "id"
                elif "offer id" in h and "doj" in h and "status" in h:
                    hrow, kind = i, "join"
                if hrow is not None:
                    break
            if hrow is None:
                continue
            h = _hdr_idx(table[hrow])
            g = lambda r, k: r[h[k]] if k in h and h[k] < len(r) else None
            kinds.append(kind)
            for r in table[hrow + 1:]:
                if not r or all(c in (None, "") for c in r):
                    continue
                if kind == "nom":
                    oid = _offer(g(r, "job offer id"))
                    cd = _hdate(g(r, "call date"))
                    if not oid or not cd:
                        continue
                    noms[oid] = {"oid": oid, "m": _mobile(g(r, "mobile")), "name": str(g(r, "name of the candidate") or "").strip(),
                                 "vertical": str(g(r, "vertical") or "").strip(), "call_date": cd,
                                 "loc": str(g(r, "location") or "").strip(),
                                 "hm": re.sub(r"\s*-\s*\d+\s*$", "", str(g(r, "hiring manager") or "").strip()),
                                 "status_hr": str(g(r, "status (hr)") or "").strip()}
                elif kind == "join":
                    doj = _hdate(g(r, "doj"))
                    if not doj:
                        continue
                    joins.append({"oid": _offer(g(r, "offer id")), "m": _mobile(g(r, "mobile")), "doj": doj,
                                  "status": str(g(r, "status") or "").strip(), "vertical": str(g(r, "vertical") or "").strip(),
                                  "bm": str(g(r, "am/bm") or "").strip(), "rm": _strip_direct(g(r, "rm")),
                                  "zm": _strip_direct(g(r, "zm")), "loc": str(g(r, "location") or "").strip()})
                else:
                    eid = _offer(g(r, "employee id"))
                    cr = _hdate(g(r, "creation date"))
                    if not eid or not cr:
                        continue
                    ids[eid] = {"eid": eid, "oid": _offer(g(r, "jobOffer id".lower())), "m": _mobile(g(r, "mobile no")),
                                "created": cr, "doj": _hdate(g(r, "joining date"))}
        if not kinds:
            unknown.append(name)

    def bad_mobile(m):        # rounded numbers like 9030000000 can't be trusted
        return not m or m.endswith("0000")

    j_by_oid, j_by_m = {}, {}
    for j in sorted(joins, key=lambda x: x["doj"]):          # earliest training batch first
        is_in = j["status"].lower() in ("joined", "already completed training")
        for key, idx in ((j["oid"], j_by_oid), (j["m"] if not bad_mobile(j["m"]) else "", j_by_m)):
            if not key:
                continue
            cur = idx.get(key)
            if cur is None or (is_in and cur["status"].lower() not in ("joined", "already completed training")):
                idx[key] = j
    i_by_oid, i_by_m = {}, {}
    for e in sorted(ids.values(), key=lambda x: x["created"]):
        if e["oid"]:
            i_by_oid.setdefault(e["oid"], e)
        if not bad_mobile(e["m"]):
            i_by_m.setdefault(e["m"], e)

    out, stats = [], {"nominations": 0, "match_join_mobile": 0, "match_join_offer": 0,
                      "match_id_mobile": 0, "match_id_offer": 0}
    for n in noms.values():
        cat = hiring_vertical(n["vertical"])
        if cat is None:
            continue
        stats["nominations"] += 1
        j = j_by_m.get(n["m"]) if not bad_mobile(n["m"]) else None
        if j:
            stats["match_join_mobile"] += 1
        else:
            j = j_by_oid.get(n["oid"])
            if j:
                stats["match_join_offer"] += 1
        e = i_by_m.get(n["m"]) if not bad_mobile(n["m"]) else None
        if e:
            stats["match_id_mobile"] += 1
        else:
            e = i_by_oid.get(n["oid"])
            if e:
                stats["match_id_offer"] += 1
        joined = bool(j) and j["status"].lower() in ("joined", "already completed training")
        if e and not joined:          # an employee ID means the person did join
            joined = True
        out.append({"oid": n["oid"], "name": n["name"], "cat": cat, "vertical": n["vertical"],
                    "call_date": n["call_date"], "loc": n["loc"], "hm": n["hm"],
                    "j_status": j["status"] if j else ("ID created" if e else ""),
                    "j_doj": (j["doj"] if j and j["status"].lower() in ("joined", "already completed training") else None)
                             or (e["doj"] if e else None) or (j["doj"] if j else None),
                    "joined": joined,
                    "j_rm": j["rm"] if j else "", "j_zm": j["zm"] if j else "", "j_bm": j["bm"] if j else "",
                    "id_created": e["created"] if e else None, "emp_id": e["eid"] if e else ""})
    stats.update({"joining_rows": len(joins), "id_rows": len(ids),
                  "join_batches": sorted({j["doj"] for j in joins}), "unknown_files": unknown})
    dates = [r["call_date"] for r in out]
    return {"rows": out, "stats": stats, "from": min(dates) if dates else None, "to": max(dates) if dates else None,
            "ids_to": max((e["created"] for e in ids.values()), default=None)}
