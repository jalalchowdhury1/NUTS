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
        base = base_series[-1]
        if not live and own_result(n, np.append(base_series, base)) != n["result"]:
            check(f"{label} {nid}: flips on a flat next session -> flat:true", mv is not None
                  and mv.get("flat") is True and mv["pct"] is None and mv["base"] == "last_close", mv)
            continue
        want = brute(n, base_series, start)
        if want is None:
            check(f"{label} {nid}: beyond", mv is not None and mv["pct"] is None and mv.get("beyond") == 25, mv)
            continue
        ok = mv is not None and mv["pct"] is not None and abs(mv["pct"] - want) <= 0.012
        check(f"{label} {nid}: move pct {mv and mv['pct']} ~ brute {want:.3f}", ok, mv)
        if ok:
            # Independent count: replay each of the last 252 daily returns as this bar's
            # return with the node's own function and count the ones that flip it.
            rets = (np.diff(base_series) / base_series[:-1] * 100)[-252:]
            flips = [r for r in rets if own_result(n, np.append(base_series, base * (1 + r / 100))) != n["result"]]
            days = len(flips)
            side = "up" if want > start else "down"
            check(f"{label} {nid}: dir {mv.get('dir')} = flip side {side}", mv.get("dir") == side, mv)
            check(f"{label} {nid}: days {mv['days']} = brute {days} of 252",
                  abs(mv["days"] - days) <= 1 and mv["of"] == 252, (mv["days"], days))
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

# now_pct already beyond the line: TQQQ +19% so far, bs2 (1d return > 6) is true, flip = fall to <= 6
pu = {t: v.copy() for t, v in pr.items()}
pu["TQQQ"][-1] = pu["TQQQ"][-2] * 1.19
pl_up = test_moves("now beyond pct", pu, FRI_1035, DQ_LIVE, ["bs2_tqqq_cumret_1d"])
mv = node(pl_up, "bs2_tqqq_cumret_1d")["move"]
check("now beyond pct: pct 6.0, dir down, days counts the <= side", mv["pct"] == 6.0 and mv["dir"] == "down"
      and mv["days"] > 200, mv)

# after hours, a 1-day return of +8% today: a flat next session drops it to 0 -> flips by itself
pf = {t: v.copy() for t, v in pr.items()}
pf["TQQQ"][-1] = pf["TQQQ"][-2] * 1.08
pl_f = payload_for(pf)
tape.add_node_fields(pl_f, pf, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 18, 0)))
mv = node(pl_f, "bs2_tqqq_cumret_1d")["move"]
check("after hours flat-day flip -> {pct:null, flat:true, base:last_close}",
      mv == {"ticker": "TQQQ", "pct": None, "flat": True, "base": "last_close", "days": None, "of": 252}, mv)
check("compare nodes stay move:null", node(pl_f, "nma3_ief_vs_tlt_rsi")["move"] is None)

# early close (Fri 27 Nov 2026, 13:00): 14:00 is after the session -> base last_close
pe2 = payload_for(pr)
tape.add_node_fields(pe2, pr, {t: {"last_date": "2026-11-27"} for t in pr}, ET.localize(datetime(2026, 11, 27, 14, 0)))
check("early close: 14:00 -> base last_close", node(pe2, "fr_node_2")["move"]["base"] == "last_close")

# one ticker's live fetch failed mid-session: its node's prev is null (it sits a bar behind)
dq_gap = dict(DQ_LIVE, QQQ={"last_date": "2026-12-03"})
pg = payload_for(pr)
tape.add_node_fields(pg, pr, dq_gap, FRI_1035)
check("stale ticker mid-session -> prev null", node(pg, "fr_node_2")["prev_value"] is None
      and node(pg, "fr_node_2")["prev_distance"] is None and node(pg, "fr_node_1")["prev_value"] is not None)

# the same after the close (16:05 / 16:35, before the 17:00 price update): no prev and no move for the fund a bar behind
ph = payload_for(pr)
tape.add_node_fields(ph, pr, dq_gap, ET.localize(datetime(2026, 12, 4, 16, 35)))
check("stale ticker after the close -> prev + move null, the rest untouched",
      node(ph, "fr_node_2")["prev_value"] is None and node(ph, "fr_node_2")["move"] is None
      and node(ph, "fr_node_1")["prev_value"] is not None and node(pg, "fr_node_2")["move"] is None,
      (node(ph, "fr_node_2").get("move"), node(ph, "fr_node_1").get("prev_value")))
pw = payload_for(pr)
tape.add_node_fields(pw, pr, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 16, 35)))
check("every fund on the same bar after the close -> prev + move sent", node(pw, "fr_node_2")["prev_value"] is not None
      and node(pw, "fr_node_2")["move"] is not None)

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
tape.update_tape(pt, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 15, 48)))
tape.update_tape(pt, DQ_LIVE, ET.localize(datetime(2026, 12, 4, 10, 0)), record=False)   # public GET/force
t3 = tape.update_tape(pt, DQ_LIVE, SUNDAY)
check("outside hours / no live bar / public force skipped; weekend shows Friday's tape",
      t3["date"] == "2026-12-04" and [r["t"] for r in t3["reads"]] == ["09:35", "15:44", "15:48"], t3)
check("at_344 = last read 15:40-15:45 (15:48 is after the trade)", tape._at_344("2026-12-04")["t"] == "15:44")
tape._put("tape/2026-12-03.json", {"date": "2026-12-03", "reads": [{"t": "15:35", "text": "x", "book": [], "source": "ftlt"}]})
check("at_344: a 15:35 read is never the 3:44 read", tape._at_344("2026-12-03") is None)
dq27 = {"SPY": {"last_date": "2026-11-27"}}
for hh, mm in [(12, 35), (13, 5), (15, 44)]:
    tape.update_tape(pt, dq27, ET.localize(datetime(2026, 11, 27, hh, mm)))
check("early close 27 Nov: no read after 13:00, at_344 null",
      [r["t"] for r in tape._get("tape/2026-11-27.json")["reads"]] == ["12:35"] and tape._at_344("2026-11-27") is None)


# ── 4. closes replay + at_344 ─────────────────────────────────────────────────
rows, added, remaining = tape.fill_closes(SERIES, 3, 8, SUNDAY)
check("closes: missing file heals the whole window in one fill", len(rows) == 130 and remaining == 0, (added, len(rows), remaining))
check("closes: oldest first", rows[-1]["d"] == "2026-12-04" and rows[0]["d"] == DATES[-130]
      and [r["d"] for r in rows] == sorted(r["d"] for r in rows))
cut = {t: s.values[:DATES.index("2026-11-20") + 1] for t, s in SERIES.items()}
pc = payload_for(cut)
want_book, want_text, want_src = tape.book_of(pc["frontrunners"], pc["ftlt"], pc["blackswan"])
r20 = next(r for r in rows if r["d"] == "2026-11-20")
check("closes: replay = trees on history cut at d", (r20["text"], r20["book"], r20["source"]) == (want_text, want_book, want_src))
check("closes: at_344 from the 15:40-15:45 read", rows[-1]["at_344"] and rows[-1]["at_344"]["t"] == "15:44", rows[-1]["at_344"])
check("closes: at_344 null before recording", r20["at_344"] is None)
tape._put("tape/closes.json", rows[20:])
rows, added, remaining = tape.fill_closes(SERIES, 5, 30, SUNDAY)
check("closes: bounded per call", len(rows) == 115 and remaining == 15, (added, len(rows), remaining))
while remaining:
    rows, added, remaining = tape.fill_closes(SERIES, 40, 30, SUNDAY)
check("closes: repeated calls reach 130", len(rows) == 130)
bad = [dict(r) for r in rows]
bad[-1].update(text="FROZEN BAD ROW", at_344={"t": "15:44", "text": "kept", "book": [], "source": "ftlt"})
tape._put("tape/closes.json", bad)
rows, added, _ = tape.fill_closes(SERIES, 40, 30, SUNDAY)
check("closes: newest days re-replayed, at_344 untouched", rows[-1]["text"] != "FROZEN BAD ROW"
      and rows[-1]["at_344"]["text"] == "kept" and added == 1, (rows[-1], added))
_, added, _ = tape.fill_closes(SERIES, 40, 30, SUNDAY)
check("closes: safe to call again (nothing changed)", added == 0)
S2 = dict(SERIES, SOXX=SERIES["SOXX"][SERIES["SOXX"].index < "2026-12-04"])
tape._put("tape/closes.json", rows[:-1])
rows2, _, remaining = tape.fill_closes(S2, 40, 30, SUNDAY)
check("closes: a day with no SOXX bar dated D is skipped, not replayed on D-1",
      rows2[-1]["d"] == "2026-12-03" and remaining == 1, (rows2[-1]["d"], remaining))


# ── 5. enrich never raises ───────────────────────────────────────────────────
pe = payload_for(PRICES)
pe["frontrunners"] = None          # breaks book + node fields
tape.enrich(pe, PRICES, DQ_LIVE, SERIES)
check("enrich: broken input drops fields, no exception", "book" not in pe and "closes" in pe)
before = tape._get("tape/closes.json")
tape._put("tape/closes.json", before[:-3])
pr_ = payload_for(PRICES)
tape.enrich(pr_, PRICES, DQ_LIVE, SERIES)                      # record=False: a public GET
check("enrich (public): closes read, not written", len(tape._get("tape/closes.json")) == len(before) - 3 and len(pr_["closes"]) == len(before) - 3)

print(f"\n{len(FAILS)} failed" if FAILS else "\nALL PASS")
sys.exit(1 if FAILS else 0)
