"""Frontrunners rule 9 (QQQ dip) reads RSI(12); the other nine rules read RSI(10).
28 Nov 2026: he moved live Main's QQQ dip rule to RSI(12) by hand on 24 Nov, and NUTS kept
measuring it on RSI(10), so on a day the two disagree NUTS showed a dip buy Composer would
not make (or missed one it would). Run: python test_frontrunner_windows.py"""
import numpy as np
from calculations import calculate_rsi_sma
from trees.frontrunners import NODE_DEFS, evaluate_frontrunners

quiet = 100 + np.cumsum(np.tile([1.0, -0.9], 40))            # RSI about 53: no rule fires
assert 30 < calculate_rsi_sma(quiet, 10) < 75


def qqq(want):
    """The first seeded walk whose (RSI(10), RSI(12)) passes want."""
    for seed in range(5000):
        px = 100 * np.cumprod(1 + np.random.RandomState(seed).normal(-0.004, 0.012, 80))
        if want(calculate_rsi_sma(px, 10), calculate_rsi_sma(px, 12)): return px
    raise AssertionError("no walk found")


def run(px):
    out = evaluate_frontrunners({nd["ticker"]: (px if nd["ticker"] == "QQQ" else quiet) for nd in NODE_DEFS})
    return out, {n["id"]: n for n in out["nodes"]}


# RSI(10) under 30 but RSI(12) not: live Main does NOT buy the dip
px = qqq(lambda r10, r12: r10 < 29.5 and r12 > 30.5)
out, n = run(px)
assert (out["fired"], out["result"]) == (False, "→ FTLT"), (out["fired"], out["result"])
assert (n["fr_node_9"]["window"], n["fr_node_9"]["label"]) == (12, "QQQ RSI(12) < 30"), n["fr_node_9"]["label"]
assert n["fr_node_9"]["live_value"] == round(calculate_rsi_sma(px, 12), 2) and n["fr_node_9"]["result"] is False
assert (n["fr_node_2"]["window"], n["fr_node_2"]["label"]) == (10, "QQQ RSI(10) > 79"), n["fr_node_2"]["label"]
assert n["fr_node_2"]["live_value"] == round(calculate_rsi_sma(px, 10), 2)
print("PASS RSI(10) under 30, RSI(12) over: no dip buy -> FTLT")

# RSI(12) under 30 but RSI(10) not: live Main DOES buy the dip
px = qqq(lambda r10, r12: r12 < 29.5 and r10 > 30.5)
out, n = run(px)
assert (out["fired"], out["result"]) == (True, "TECL"), (out["fired"], out["result"])
assert n["fr_node_9"]["result"] is True and n["fr_node_9"]["distance"] == round(calculate_rsi_sma(px, 12) - 30, 2)
print("PASS RSI(12) under 30, RSI(10) over: dip buy -> TECL")

# only rule 9 moved
assert [x["window"] for x in out["nodes"] if x["id"] in {d["id"] for d in NODE_DEFS}] == [10] * 8 + [12, 10]
print("PASS the other nine rules stay on RSI(10)")
