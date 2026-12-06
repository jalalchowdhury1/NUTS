"""Pure-logic tests for tape.py (book, node prev/move, tape, closes). No network, no S3.

    python backend/test_tape_moves.py
"""
import os
import sys
import tempfile
from datetime import datetime

os.environ.pop("AWS_LAMBDA_FUNCTION_NAME", None)
os.environ["NUTS_TAPE_DIR"] = tempfile.mkdtemp(prefix="nuts_tape_test_")
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np
import pandas as pd
import pytz

import tape
from calculations import calculate_rsi_sma, moving_average_price, current_price, cumulative_return, max_drawdown
from data_fetcher import ALL_TICKERS
from trees.frontrunners import evaluate_frontrunners
from trees.ftlt import evaluate_ftlt
from trees.blackswan import evaluate_blackswan

ET = pytz.timezone("US/Eastern")
FAILS = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  ({detail})" if detail and not cond else ""))
    if not cond:
        FAILS.append(name)


# ── synthetic market: 400 business days ending Fri 2026-12-04 ──────────────────
rng = np.random.default_rng(7)
DATES = [d.strftime("%Y-%m-%d") for d in pd.bdate_range(end="2026-12-04", periods=400)]
SERIES = {t: pd.Series(100 * np.cumprod(1 + rng.normal(0.0003, 0.015, 400)), index=DATES)
          for t in ALL_TICKERS}
PRICES = {t: s.values.astype(float) for t, s in SERIES.items()}
FRI_1035 = ET.localize(datetime(2026, 12, 4, 10, 35))
SUNDAY = ET.localize(datetime(2026, 12, 6, 12, 0))
DQ_LIVE = {t: {"last_date": "2026-12-04"} for t in ALL_TICKERS}


def payload_for(prices):
    fr, ft, bs = evaluate_frontrunners(prices), evaluate_ftlt(prices), evaluate_blackswan(prices)
    src = "frontrunners" if fr["fired"] else "ftlt"
    return {"frontrunners": fr, "ftlt": ft, "blackswan": bs, "final_source": src,
            "final_result": fr["result"] if fr["fired"] else ft["result"]}


def node(p, nid):
    return next(n for t in ("frontrunners", "ftlt", "blackswan") for n in p[t]["nodes"] if n["id"] == nid)


# ── 1. book ──────────────────────────────────────────────────────────────────
fr_on, fr_off = {"fired": True, "result": "UVXY"}, {"fired": False, "result": "→ FTLT"}
b, txt, src = tape.book_of(fr_on, {"result": "TQQQ"}, {"result": "BIL"})
check("book: frontrunners fired = one row at 100", b == [{"ticker": "UVXY", "pct": 100}] and txt == "UVXY" and src == "frontrunners")
b, txt, _ = tape.book_of(fr_off, {"result": "SQQQ"}, {"result": "BIL"})
check("book: FTLT + BlackSwan = 50/50", b == [{"ticker": "SQQQ", "pct": 50}, {"ticker": "BIL", "pct": 50}] and txt == "SQQQ + BIL")
b, txt, _ = tape.book_of(fr_off, {"result": "SQQQ"}, {"result": "BIL/TQQQ"})
check("book: split BlackSwan half = 25/25", b == [{"ticker": "SQQQ", "pct": 50}, {"ticker": "BIL", "pct": 25}, {"ticker": "TQQQ", "pct": 25}] and txt == "SQQQ + BIL/TQQQ")
b, _, _ = tape.book_of(fr_off, {"result": "TQQQ"}, {"result": "BIL/TQQQ"})
check("book: same ticker merges (TQQQ 75, BIL 25)", b == [{"ticker": "TQQQ", "pct": 75}, {"ticker": "BIL", "pct": 25}], b)
b, _, _ = tape.book_of(fr_off, {"result": "TQQQ"}, {"result": "TQQQ"})
check("book: same ticker both sides = one row 100", b == [{"ticker": "TQQQ", "pct": 100}])


# ── 2. prev + move vs a brute-force scan with the node's own function ──────────
OWN = {"RSI": calculate_rsi_sma, "CUM_RET": cumulative_return, "MAX_DD": max_drawdown}


def own_result(n, s):
    if n.get("display_type") == "ma_gate":
        v, thr = current_price(s), moving_average_price(s, n["window"])
    else:
        v, thr = OWN[n["indicator"]](s, n["window"]), n["threshold"]
    return v > thr if n["operator"] == ">" else v < thr


def brute(n, base_series, start_pct):
    """First pct (0.002% steps from start) where the own-function result flips."""
    base = base_series[-1]
    ref = own_result(n, np.append(base_series, base * (1 + start_pct / 100)))
    best = None
    for dirn in (1, -1):
        for k in range(1, 25000):
            pc = start_pct + dirn * k * 0.002
            if abs(pc) > 25:
                break
            if own_result(n, np.append(base_series, base * (1 + pc / 100))) != ref:
                if best is None or abs(pc - start_pct) < abs(best - start_pct):
                    best = pc
                break
    return best


def test_moves(label, prices, now, dq, ids):
    p = payload_for(prices)
    tape.add_node_fields(p, prices, dq, now)
    live = now.weekday() < 5 and now.hour < 16
    for nid in ids:
        n = node(p, nid)
        s = prices[n["ticker"]]
        base_series = s[:-1] if live else s
        start = (s[-1] / s[-2] - 1) * 100 if live else 0.0
        mv = n["move"]
        want = brute(n, base_series, start)
        if want is None:
            check(f"{label} {nid}: beyond", mv is not None and mv["pct"] is None and mv.get("beyond") == 25, mv)
            continue
        ok = mv is not None and mv["pct"] is not None and abs(mv["pct"] - want) <= 0.012
        check(f"{label} {nid}: move pct {mv and mv['pct']} ~ brute {want:.3f}", ok, mv)
        if ok:
            rets = (np.diff(base_series) / base_series[:-1] * 100)[-252:]
            days = int((rets >= mv["pct"]).sum() if mv["pct"] > 0 else (rets <= mv["pct"]).sum())
            check(f"{label} {nid}: days/of", mv["days"] == days and mv["of"] == 252, (mv["days"], days))
            check(f"{label} {nid}: base/now_pct", mv["base"] == ("prev_close" if live else "last_close")
                  and abs(mv["now_pct"] - round(start, 2)) < 1e-9)
    return p


# Push a few tickers near their lines so every node kind has a crossing inside +-25%.
pr = {t: v.copy() for t, v in PRICES.items()}
pr["QQQ"][-12:] = pr["QQQ"][-13] * np.cumprod(np.full(12, 0.994))     # QQQ maxdd(10) near 6
pr["TQQQ"][-2] = pr["TQQQ"][-3] * 1.03
IDS = ["fr_node_2", "fr_node_9", "gate_spy_200ma", "b5_tqqq_vs_ma20", "bs2_tqqq_cumret_1d",
       "nma2_sh_cumret", "nma1_qqq_maxdd", "nmb3_qqq_vs_ma25", "nmb4_spy_rsi_60", "nma4b_spy_maxdd"]
p_live = test_moves("live", pr, FRI_1035, DQ_LIVE, IDS)
p_wknd = test_moves("weekend", pr, SUNDAY, DQ_LIVE, IDS)

n = node(p_live, "fr_node_2")
check("prev_value = RSI one bar earlier", n["prev_value"] == round(calculate_rsi_sma(pr["QQQ"][:-1], 10), 2))
check("prev_distance sign = value - threshold", n["prev_distance"] == round(calculate_rsi_sma(pr["QQQ"][:-1], 10) - 79, 2))
g = node(p_live, "gate_spy_200ma")
check("MA gate prev_distance = prev price - prev MA",
      g["prev_distance"] == round(pr["SPY"][-2] - moving_average_price(pr["SPY"][:-1], 200), 2))
c = node(p_live, "nma3_ief_vs_tlt_rsi")
check("compare node: move null, prev still computed", c["move"] is None and c["prev_value"] is not None)
check("leaf nodes untouched", all("move" not in x for x in p_live["ftlt"]["nodes"] if x.get("is_leaf")))

# self-check (a): a node whose live_value does not match its own function gets null
pb = payload_for(pr)
node(pb, "fr_node_2")["live_value"] += 1
tape.add_node_fields(pb, pr, DQ_LIVE, FRI_1035)
check("self-check (a) mismatch -> move null", node(pb, "fr_node_2")["move"] is None)

# beyond: an RSI(10) needing > 25% to reach 99
pc = {t: v.copy() for t, v in pr.items()}
pz = payload_for(pc)
fake = dict(node(pz, "fr_node_2"), threshold=99, distance=None, result=False)
out = tape._node_extras(fake, pc, lambda t: True, 2, lambda k, f: f())
check("no crossing within 25% -> pct null + beyond 25", out["move"]["pct"] is None and out["move"]["beyond"] == 25, out["move"])


# ── 3. tape ──────────────────────────────────────────────────────────────────
pt = payload_for(PRICES)
pt["book"], pt["book_text"], _ = tape.book_of(pt["frontrunners"], pt["ftlt"], pt["blackswan"])
t0 = tape.update_tape(pt, DQ_LIVE, SUNDAY)
check("tape empty before first read", t0 == {"date": None, "reads": []}, t0)
tape.update_tape(pt, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 9, 35)))
tape.update_tape(pt, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 9, 35, 40)))   # same minute
t2 = tape.update_tape(pt, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 15, 44)))
check("tape appends two market-hours reads (minute deduped)", [r["t"] for r in t2["reads"]] == ["09:35", "15:44"], t2)
check("tape read shape", t2["reads"][0] == {"t": "09:35", "text": pt["book_text"], "book": pt["book"], "source": pt["final_source"]})
tape.update_tape(pt, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 16, 5)))        # after the close
tape.update_tape(pt, {"SPY": {"last_date": "2026-12-03"}}, ET.localize(datetime(2026, 12, 4, 11, 0)))  # no live bar
tape.update_tape(pt, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 15, 55)))
t3 = tape.update_tape(pt, DQ_LIVE, SUNDAY)
check("outside hours / no live bar skipped; weekend shows Friday's tape",
      t3["date"] == "2026-12-04" and [r["t"] for r in t3["reads"]] == ["09:35", "15:44", "15:55"], t3)


# ── 4. closes replay + at_344 ─────────────────────────────────────────────────
rows, added, remaining = tape.fill_closes(SERIES, 5, 30, SUNDAY)
check("closes: bounded per call", added == 5 and len(rows) == 5 and remaining == 125, (added, len(rows), remaining))
while remaining:
    rows, added, remaining = tape.fill_closes(SERIES, 40, 30, SUNDAY)
check("closes: repeated calls reach 130, oldest first", len(rows) == 130 and rows[-1]["d"] == "2026-12-04"
      and rows[0]["d"] == DATES[-130] and [r["d"] for r in rows] == sorted(r["d"] for r in rows))
cut = {t: s.values[:DATES.index("2026-11-20") + 1] for t, s in SERIES.items()}
pc = payload_for(cut)
want_book, want_text, want_src = tape.book_of(pc["frontrunners"], pc["ftlt"], pc["blackswan"])
r20 = next(r for r in rows if r["d"] == "2026-11-20")
check("closes: replay = trees on history cut at d", (r20["text"], r20["book"], r20["source"]) == (want_text, want_book, want_src))
check("closes: at_344 = last read <= 15:50", rows[-1]["at_344"] and rows[-1]["at_344"]["t"] == "15:44", rows[-1]["at_344"])
check("closes: at_344 null before recording", r20["at_344"] is None)
_, added, _ = tape.fill_closes(SERIES, 40, 30, SUNDAY)
check("closes: safe to call again (nothing added)", added == 0)


# ── 5. enrich never raises ───────────────────────────────────────────────────
pe = payload_for(PRICES)
pe["frontrunners"] = None          # breaks book + node fields
tape.enrich(pe, PRICES, DQ_LIVE, SERIES)
check("enrich: broken input drops fields, no exception", "book" not in pe and "closes" in pe)

print(f"\n{len(FAILS)} failed" if FAILS else "\nALL PASS")
sys.exit(1 if FAILS else 0)
