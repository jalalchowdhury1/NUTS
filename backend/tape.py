"""
NUTS Algo — additive /evaluate fields (6 Dec 2026). Nothing here changes a tree.

  book / book_text   the held mix as rows ({ticker, pct} summing to 100) and as text
  per-node           prev_value / prev_distance (one bar earlier) and move (the % move
                     in the node's own ticker that flips its result, self-checked)
  tape               every market-hours fresh evaluation, one read per ET minute
                     (s3 tape/YYYY-MM-DD.json, newest copy also in tape/latest.json)
  closes             the trees replayed on each of the last 130 official closes, plus
                     the last tape read at or before 15:50 ET (s3 tape/closes.json)

enrich() wraps every block: an exception leaves that field out and logs one line,
so /evaluate always still ships the old payload.
"""

import json
import os
import time
import traceback
from datetime import datetime, time as dtime

import numpy as np
import pytz

from calculations import (
    calculate_rsi_sma, moving_average_price, current_price, cumulative_return, max_drawdown,
)

EASTERN = pytz.timezone("US/Eastern")
_IS_LAMBDA = bool(os.environ.get("AWS_LAMBDA_FUNCTION_NAME"))
LOCAL_DIR = os.environ.get("NUTS_TAPE_DIR", "./nuts_tape_local")

CLOSES_KEEP = 130
REPLAY_NEWEST = 5      # each fill re-replays the newest stored days (late dividends / revised closes)
# Every series the three trees read (a replay day needs a bar dated that day in each).
TREE_TICKERS = ["SPY", "QQQ", "VTV", "VOX", "XLK", "XLP", "XLF", "SOXX", "TQQQ", "SPXL",
                "SQQQ", "TLT", "SH", "TMF", "BND", "BIL", "IEF", "VIXY"]
AT_344_FROM, AT_344_TO = "15:40", "15:45"
MOVE_RANGE = 25.0          # +-% searched for a flip
DECIMALS = {"frontrunners": 2, "ftlt": 2, "blackswan": 4}   # each tree's own rounding
ROUND_2 = {"gate_tqqq_rsi"}   # BlackSwan's hand-built gate rounds to 2, not 4

# Nodes whose threshold is another indicator: (ticker, indicator, window) of that side.
COMPARE = {
    "b5_rsi_compare":         ("TLT", "RSI", 10),
    "nma3_ief_vs_tlt_rsi":    ("TLT", "RSI", 200),
    "nma6_ief_vs_tlt_rsi":    ("TLT", "RSI", 200),
    "nmb5_ief_vs_tlt_rsi":    ("TLT", "RSI", 200),
    "nma3a_bnd_vs_spy_rsi":   ("SPY", "RSI", 45),
    "nma6a_bnd_vs_spy_rsi":   ("SPY", "RSI", 45),
    "nmb4a_bnd_vs_spy_rsi":   ("SPY", "RSI", 45),
    "nmb5a_bnd_vs_spy_rsi":   ("SPY", "RSI", 45),
    "nma4_bnd_vs_bil_cumret": ("BIL", "CUM_RET", 60),
    "nma4b_spy_maxdd":        ("SPY", "MAX_DD", 180),   # same ticker: still solvable
}


def _now_et():
    return datetime.now(EASTERN)


# 1:00 pm ET closes: the same list the Algos dashboard uses,
# copied from ~/PycharmProjects/algos/lib/marketClock.js (EARLY_CLOSES). Keep the two in sync.
EARLY_CLOSES = {"2026-11-27", "2026-12-24", "2027-11-26", "2028-07-03", "2028-11-24"}


def _session_open(now):
    """Weekday, 09:30 to the close (13:00 on an early-close day, else 16:00) ET."""
    close = dtime(13, 0) if now.strftime("%Y-%m-%d") in EARLY_CLOSES else dtime(16, 0)
    return now.weekday() < 5 and dtime(9, 30) <= now.time() < close


# ─────────────────────────────────────────────────────────────────────────────
# Storage (S3 in Lambda, local folder in dev/tests)
# ─────────────────────────────────────────────────────────────────────────────

def _get(key):
    if _IS_LAMBDA:
        from botocore.exceptions import ClientError
        from state_manager import _s3_client, S3_BUCKET
        try:
            body = _s3_client().get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()
        except ClientError as exc:
            # Without s3:ListBucket a missing key reads as AccessDenied, not NoSuchKey.
            if exc.response["Error"]["Code"] in ("NoSuchKey", "404", "AccessDenied"):
                return None
            raise
        return json.loads(body)
    try:
        with open(os.path.join(LOCAL_DIR, key)) as f:
            return json.load(f)
    except FileNotFoundError:
        return None


def _put(key, obj):
    from state_manager import _NumpyEncoder
    body = json.dumps(obj, cls=_NumpyEncoder)
    if _IS_LAMBDA:
        from state_manager import _s3_client, S3_BUCKET
        _s3_client().put_object(Bucket=S3_BUCKET, Key=key, Body=body.encode("utf-8"),
                                ContentType="application/json")
        return
    path = os.path.join(LOCAL_DIR, key)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(body)


# ─────────────────────────────────────────────────────────────────────────────
# Book
# ─────────────────────────────────────────────────────────────────────────────

def book_of(fr, ftlt, bs):
    """(book rows, book_text, source) exactly as the frontends read the three results."""
    if fr["fired"]:
        return [{"ticker": fr["result"], "pct": 100}], str(fr["result"]), "frontrunners"
    parts = [(ftlt["result"], 50)]
    bs_parts = str(bs["result"]).split("/")       # NMA/NMB disagree -> "X/Y", 50/50 of the half
    parts += [(t, 50 / len(bs_parts)) for t in bs_parts]
    book = {}
    for t, p in parts:
        book[t] = book.get(t, 0) + p
    rows = [{"ticker": t, "pct": int(p) if float(p).is_integer() else p} for t, p in book.items()]
    rows.sort(key=lambda r: -r["pct"])           # stable: FTLT's ticker first on a tie
    return rows, f"{ftlt['result']} + {bs['result']}", "ftlt"


# ─────────────────────────────────────────────────────────────────────────────
# Per-node prev_value / prev_distance / move
# ─────────────────────────────────────────────────────────────────────────────

def _ind(kind, p, w):
    if kind == "RSI":
        return calculate_rsi_sma(p, w)
    if kind == "MA":
        return current_price(p)
    if kind == "CUM_RET":
        return cumulative_return(p, w)
    if kind == "MAX_DD":
        return max_drawdown(p, w)
    raise ValueError(kind)


def _thr(node, series_of):
    """Threshold for a node given {ticker: series}; None = threshold is a constant."""
    if node["id"] in COMPARE:
        t, kind, w = COMPARE[node["id"]]
        return _ind(kind, series_of(t), w)
    if node.get("display_type") == "ma_gate":
        return moving_average_price(series_of(node["ticker"]), node["window"])
    return node["threshold"]


def _holds(v, op, thr):
    return bool(v > thr) if op == ">" else bool(v < thr)


def _close(a, b, dec):
    return a is not None and b is not None and abs(a - b) <= 0.51 * 10 ** -dec + 1e-9


def _wilder_state(p, w):
    """calculate_rsi_sma's (avg_up, avg_down) over all of p's diffs: the same loop, kept
    so the last bar can be re-priced without re-running the history. Self-checked."""
    d = np.diff(np.array(p, dtype=float))
    ups = np.where(d > 0, d, 0.0)
    downs = np.where(d < 0, -d, 0.0)
    au, ad = np.mean(ups[:w]), np.mean(downs[:w])
    for i in range(w, len(d)):
        au = (au * (w - 1) + ups[i]) / w
        ad = (ad * (w - 1) + downs[i]) / w
    return au, ad


def _solve_move(node, base_series, start, ref, fast=None):
    """Nearest price to `start` where the node's result stops being `ref`, re-pricing only
    the bar after base_series (the live bar, or a next-session bar). Returns the first
    flipped price or None. `fast(p)` is an exact shortcut for RSI, verified by the caller."""
    w, op = node["window"], node["operator"]
    thr_const = node["id"] not in COMPARE and node.get("display_type") != "ma_gate"
    buf = np.append(np.array(base_series, dtype=float), 0.0)

    def res(p):
        if fast is not None:
            return _holds(fast(p), op, node["threshold"])
        buf[-1] = p
        v = _ind(node["indicator"], buf, w)
        t = node["threshold"] if thr_const else _thr(node, lambda _t: buf)
        return None if v is None or t is None else _holds(v, op, t)

    base = base_series[-1]
    lo_p, hi_p = base * (1 - MOVE_RANGE / 100), base * (1 + MOVE_RANGE / 100)
    if not (lo_p <= start <= hi_p):
        return "bad"
    if res(start) != ref:
        return "flat"       # the re-priced bar at `start` already flips it (next-session window roll)
    step = base * 0.0025
    best = None
    for dirn in (1, -1):
        a = start
        while True:
            b = min(max(a + dirn * step, lo_p), hi_p)
            if b == a:
                break
            r = res(b)
            if r is None:
                return "bad"
            if r != ref:
                for _ in range(40):                   # bisect: a holds ref, b flipped
                    m = (a + b) / 2
                    if res(m) == ref:
                        a = m
                    else:
                        b = m
                if best is None or abs(b - start) < abs(best - start):
                    best = b
                break
            a = b
    return best


def _node_extras(node, prices_dict, live, dec, memo):
    """prev_value, prev_distance, move for one non-leaf node (never raises)."""
    out = {"prev_value": None, "prev_distance": None, "move": None}
    t, kind, w, op = node["ticker"], node["indicator"], node["window"], node["operator"]
    p = prices_dict[t]

    # prev: every series used, one bar shorter
    try:
        pv = memo((t, kind, w, 1), lambda: _ind(kind, p[:-1], w))
        pt = memo((*COMPARE[node["id"]], 1), lambda: _thr(node, lambda x: prices_dict[x][:-1])) \
            if node["id"] in COMPARE else _thr(node, lambda x: prices_dict[x][:-1])
        if pv is not None and pt is not None:
            out["prev_value"] = round(float(pv), dec)
            out["prev_distance"] = round(float(pv - pt), dec)
    except Exception as exc:
        print(f"[tape] prev {node['id']}: {exc}")

    # move: only nodes driven by their own ticker's price alone
    try:
        if node["id"] in COMPARE and COMPARE[node["id"]][0] != t:
            return out
        # (a) the node's own function must reproduce its live value / threshold / result
        v_now = memo((t, kind, w, 0), lambda: _ind(kind, p, w))
        thr_now = _thr(node, lambda x: prices_dict[x])
        if not (_close(v_now, node["live_value"], dec) and _close(thr_now, node["threshold"], dec)
                and _holds(v_now, op, thr_now) == node["result"]):
            print(f"[tape] move {node['id']}: self-check (a) failed")
            return out
        is_live = live(t)
        base_series = p[:-1] if is_live else p
        base = float(base_series[-1])
        start = float(p[-1]) if is_live else base
        now_pct = (start / base - 1) * 100

        fast = None
        if kind == "RSI" and node["id"] not in COMPARE and len(base_series) > w + 1:
            au, ad = memo((t, "state", w, is_live), lambda: _wilder_state(base_series, w))

            def fast(px, au=au, ad=ad, last=base):
                d = px - last
                u = (au * (w - 1) + max(d, 0.0)) / w
                dn = (ad * (w - 1) + max(-d, 0.0)) / w
                return 100.0 if dn == 0 else 100 - 100 / (1 + u / dn)
            probe = start * 0.99    # the shortcut must equal the own function exactly
            own_probe = memo((t, "probe", w, is_live),
                             lambda: calculate_rsi_sma(np.append(base_series, probe), w))
            if abs(fast(probe) - own_probe) > 1e-7:
                print(f"[tape] move {node['id']}: RSI shortcut mismatch")
                return out

        flip = _solve_move(node, base_series, start, node["result"], fast)
        rets = np.diff(base_series) / base_series[:-1] * 100
        rets = rets[-252:]
        if flip == "flat" and not is_live:
            # After hours: a flat next session already flips it (the look-back window rolls).
            out["move"] = {"ticker": t, "pct": None, "flat": True, "base": "last_close",
                           "days": None, "of": int(len(rets))}
            return out
        if flip in ("bad", "flat"):
            print(f"[tape] move {node['id']}: current state not reproducible on the re-priced bar")
            return out
        mv = {"ticker": t, "pct": None, "now_pct": round(now_pct, 2), "days": None,
              "of": int(len(rets)), "base": "prev_close" if is_live else "last_close"}
        if flip is None:
            mv["beyond"] = int(MOVE_RANGE)
            out["move"] = mv
            return out
        pct = round((flip / base - 1) * 100, 2)
        dirn = 1 if flip > start else -1     # the side the day's return must end on to flip it
        # (b) own function on the real series: just past the shown pct it has flipped,
        #     just before it (on the current side) it has not.
        def own(pc):
            s = np.append(base_series, base * (1 + pc / 100))
            v = _ind(kind, s, w)
            return _holds(v, op, _thr(node, lambda x: s if x == t else prices_dict[x]))
        if own(pct + dirn * 0.01) == node["result"]:
            print(f"[tape] move {node['id']}: self-check (b) no flip past {pct}")
            return out
        if abs(pct - now_pct) >= 0.01 and own(pct - dirn * 0.01) != node["result"]:
            print(f"[tape] move {node['id']}: self-check (b) flipped before {pct}")
            return out
        mv["pct"] = pct
        mv["dir"] = "up" if dirn > 0 else "down"     # day return must end >= pct (up) / <= pct (down)
        mv["days"] = int((rets >= pct).sum() if dirn > 0 else (rets <= pct).sum())
        out["move"] = mv
    except Exception as exc:
        print(f"[tape] move {node['id']}: {exc}")
    return out


def add_node_fields(payload, prices_dict, data_quality, now=None):
    now = now or _now_et()
    today = now.strftime("%Y-%m-%d")
    open_now = _session_open(now)

    def live(t):
        return open_now and (data_quality.get(t) or {}).get("last_date") == today
    session_live = live("SPY")
    newest = max((v.get("last_date") or "" for v in data_quality.values() if isinstance(v, dict)), default="")

    def behind(t):   # its last bar is older than the other funds': a failed fetch left it a bar back
        d = (data_quality.get(t) or {}).get("last_date")
        return bool(d) and d < newest

    cache = {}

    def memo(key, fn):   # same indicator on the same series is computed once per evaluation
        if key not in cache:
            cache[key] = fn()
        return cache[key]

    for tree in ("frontrunners", "ftlt", "blackswan"):
        for node in payload[tree]["nodes"]:
            if node.get("is_leaf") or not node.get("ticker"):
                continue
            dec = 2 if node["id"] in ROUND_2 else DECIMALS[tree]
            extras = _node_extras(node, prices_dict, live, dec, memo)
            # A ticker whose live fetch failed mid-session sits a bar behind: its "one bar
            # earlier" would be two closes back, so send no comparison at all.
            used = [node["ticker"]] + ([COMPARE[node["id"]][0]] if node["id"] in COMPARE else [])
            if session_live and not all(live(x) for x in used):
                extras["prev_value"] = extras["prev_distance"] = None
            # The same at any hour (the 16:05 and 16:35 computes run before the 17:00 price update): a fund a bar
            # behind the rest has a "bar before" and a needed move that belong to a session already over.
            if any(behind(x) for x in used):
                extras["prev_value"] = extras["prev_distance"] = extras["move"] = None
            node.update(extras)


# ─────────────────────────────────────────────────────────────────────────────
# Tape
# ─────────────────────────────────────────────────────────────────────────────

def update_tape(payload, data_quality, now=None, record=True):
    """Append this read (record=True: scheduled compute only) when the session is open and a
    live bar exists; return the tape of the most recent day that has reads."""
    now = now or _now_et()
    today = now.strftime("%Y-%m-%d")
    spy_day = (data_quality.get("SPY") or {}).get("last_date")
    if record and _session_open(now) and spy_day == today:
        key = f"tape/{today}.json"
        tape = _get(key) or {"date": today, "reads": []}
        t = now.strftime("%H:%M")
        read = {"t": t, "text": payload["book_text"], "book": payload["book"],
                "source": payload["final_source"]}
        tape["reads"] = sorted([r for r in tape["reads"] if r["t"] != t] + [read],
                               key=lambda r: r["t"])
        _put(key, tape)
        _put("tape/latest.json", tape)
        return tape
    return _get("tape/latest.json") or {"date": None, "reads": []}


# ─────────────────────────────────────────────────────────────────────────────
# Closes
# ─────────────────────────────────────────────────────────────────────────────

def _at_344(day):
    """The last read taken 15:40-15:45 ET (Composer trades ~15:46); null on early-close days."""
    if day in EARLY_CLOSES:
        return None
    tape = _get(f"tape/{day}.json")
    if not tape:
        return None
    reads = [r for r in tape.get("reads", []) if AT_344_FROM <= r["t"] <= AT_344_TO]
    if not reads:
        return None
    r = reads[-1]
    return {"t": r["t"], "text": r["text"], "book": r["book"], "source": r["source"]}


def replay_close(series_map, day):
    """The three trees on official closes with history cut at `day` (no live bar)."""
    from trees.frontrunners import evaluate_frontrunners
    from trees.ftlt import evaluate_ftlt
    from trees.blackswan import evaluate_blackswan
    missing = [t for t in TREE_TICKERS if t not in series_map or day not in series_map[t].index]
    if missing:
        raise ValueError(f"no bar dated {day} for {missing}")
    pd_ = {}
    for t, s in series_map.items():
        k = int(np.searchsorted(s.index.values, day, side="right"))
        v = np.array(s.values[:k], dtype=float)
        pd_[t] = v[~np.isnan(v)]
    book, text, source = book_of(evaluate_frontrunners(pd_), evaluate_ftlt(pd_),
                                 evaluate_blackswan(pd_))
    return {"d": day, "text": text, "book": book, "source": source, "at_344": _at_344(day)}


def fill_closes(series_map, max_days, budget_s, now=None):
    """Add missing finished days (newest first), at most max_days / budget_s per call."""
    now = now or _now_et()
    today = now.strftime("%Y-%m-%d")
    days = [d for d in series_map["SPY"].index if d < today][-CLOSES_KEEP:]
    stored = _get("tape/closes.json")      # raises on a real read error: then nothing is written
    if stored is None:                     # missing (or AccessDenied, which is how S3 says missing
        max_days, budget_s = CLOSES_KEEP, max(budget_s, 80)   # without ListBucket): heal it whole
    rows = {r["d"]: r for r in (stored or [])}
    missing = [d for d in reversed(days) if d not in rows]
    redo = [d for d in reversed(days) if d in rows][:REPLAY_NEWEST]
    t0, added = time.time(), 0
    for d in redo + missing[:max_days]:
        if time.time() - t0 > budget_s:
            break
        try:
            row = replay_close(series_map, d)
            if d in rows:
                row["at_344"] = rows[d].get("at_344")       # a stored row's at_344 stays as it is
            added += rows.get(d) != row
            rows[d] = row
        except Exception as exc:
            print(f"[tape] close replay {d} skipped: {exc}")
    out = [rows[d] for d in days if d in rows]
    if added:
        _put("tape/closes.json", out)
    return out, added, len([d for d in days if d not in rows])


def backfill_closes(max_days=40, budget_s=60):
    """EventBridge-style action: replay missing closes in bounded chunks (call until remaining=0)."""
    from data_manager import load_historical
    from data_fetcher import ALL_TICKERS
    series_map = {t: load_historical(t) for t in ALL_TICKERS}
    out, added, remaining = fill_closes(series_map, max_days, budget_s)
    print(f"[tape] backfill_closes added={added} total={len(out)} remaining={remaining}")
    return {"status": "ok", "added": added, "total": len(out), "remaining": remaining}


# ─────────────────────────────────────────────────────────────────────────────
# Entry from handle_evaluate
# ─────────────────────────────────────────────────────────────────────────────

_MS = {}


def _step(name, fn):
    t0 = time.time()
    try:
        fn()
    except Exception as exc:
        print(f"[tape] {name} skipped: {exc!r} {traceback.format_exc(limit=1).splitlines()[-1]}")
    _MS[name] = int((time.time() - t0) * 1000)


def enrich(payload, prices_dict, data_quality, series_map=None, record=False):
    """Add book, book_text, node fields, tape, closes in place. Never raises. Only
    record=True (the scheduled compute) writes a tape read or closes; others just read."""
    def _book():
        payload["book"], payload["book_text"], _ = book_of(
            payload["frontrunners"], payload["ftlt"], payload["blackswan"])
    _step("book", _book)
    _step("nodes", lambda: add_node_fields(payload, prices_dict, data_quality))
    if "book" in payload:
        _step("tape", lambda: payload.__setitem__(
            "tape", update_tape(payload, data_quality, record=record)))

    def _closes():
        if record and series_map and "SPY" in series_map:
            payload["closes"] = fill_closes(series_map, 3, 8)[0]
        else:
            payload["closes"] = _get("tape/closes.json") or []
    _step("closes", _closes)
    print(f"[tape] enrich ms {_MS}")
