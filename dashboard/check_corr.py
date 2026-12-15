"""Reconcile the published correlation tab against the raw price files. Shares no code with build.py.
Usage: python dashboard/check_corr.py <corr_stats.json> <corr_series.json> [today YYYY-MM-DD]
Prints one line per check and exits 1 if anything fails."""
import csv, datetime as dt, glob, json, math, os, statistics as st, sys
DAILY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data", "daily")
day = dt.date.fromisoformat
def raw(name):
    out = {}
    p = os.path.join(DAILY, name + ".csv")
    if not os.path.exists(p): return out
    for r in csv.DictReader(open(p)):
        try: v = float(r["close"])
        except (TypeError, ValueError): continue
        if v > 0 and day(r["time_utc"][:10]).weekday() < 5: out[r["time_utc"][:10]] = v
    return dict(sorted(out.items()))
def bdays(a, b):  # business days after a, up to and including b
    return sum((a + dt.timedelta(i)).weekday() < 5 for i in range(1, (b - a).days + 1))
def corr(x, y):
    mx, my = st.mean(x), st.mean(y)
    return sum((p - mx) * (q - my) for p, q in zip(x, y)) / math.sqrt(sum((p - mx) ** 2 for p in x) * sum((q - my) ** 2 for q in y))
stats, series = json.load(open(sys.argv[1])), json.load(open(sys.argv[2]))
today = day(sys.argv[3]) if len(sys.argv) > 3 else dt.datetime.now(dt.timezone.utc).date()
bad = []
def check(ok, text):
    print(("ok    " if ok else "FAIL  ") + text)
    if not ok: bad.append(text)
PAIRS = {"soyoil-palm", "soyoil-brent", "soyoil-heatoil", "meal-soyoil", "gasoil-palm", "gasoil-brent", "rapeseed-gasoil", "heatoil-brent"}
check({s["pair"] for s in stats} == PAIRS, "all eight pairs are present")
contracts = {k: [raw(os.path.basename(f)[:-4]) for f in glob.glob(os.path.join(DAILY, k + "[FHKNQUVZ][0-9][0-9]_CBT.csv"))] for k in ("ZL", "ZM")}
SRC = {"soyoil": "ZL_2", "meal": "ZM_2", "brent": "BZ_2", "heatoil": "HO_2", "gasoil": "ICE_GO_2", "palm": "FCPO", "rapeseed": "MATIF_RS"}
R = {k: raw(v) for k, v in SRC.items()}
ho = {}
ks = list(R["heatoil"])
for j, k in zip(ks, ks[1:]): ho[k] = math.log(R["heatoil"][k] / R["heatoil"][j])
for s in stats:
    pid = s["pair"]
    if s.get("note"): check(False, f"{pid}: {s['note']}"); continue
    a, b = pid.split("-")
    rows = sorted((r for r in series if r["pair"] == pid), key=lambda r: r["date"])
    # 1. dates: settled, recent, same for both legs
    end = day(rows[-1]["date"])
    check(end < today, f"{pid}: last close {end} is a finished session")
    check(bdays(end, today) <= 5, f"{pid}: last close {end} is at most 5 business days old")
    check(s["end"] == s["a_last_date"] == s["b_last_date"] == str(end) and s["days"] == len(rows), f"{pid}: both legs and the chart end on the same date, day count agrees")
    # 2. published closes against the raw files
    for leg, key in (("a", a), ("b", b)):
        miss = []
        for r in rows:
            v, d = r[leg], r["date"]
            if key in ("soyoil", "meal"):   # any listed contract settlement for that day, or the older continuation
                cand = [c[d] for c in contracts["ZL" if key == "soyoil" else "ZM"] if d in c]
                recent = (end - day(d)).days <= 30
                if not (recent and cand): cand += [R[key][d]] if d in R[key] else []
            else: cand = [R[key][d]] if d in R[key] else []
            if cand and not any(abs(v - c) <= 0.0006 * c for c in cand): miss.append(d)
            if not cand and key != "rapeseed": miss.append(d)
        check(not miss, f"{pid}: {key} closes agree with the raw files" + (f" (differ: {', '.join(miss[-5:])})" if miss else ""))
    # 3. sessions both markets have that the tab leaves out (rapeseed may skip the weeks around an expiry)
    if "rapeseed" not in (a, b):
        gap = [d for d in R[a] if d in R[b] and s["start"] <= d <= str(end) and d not in {r["date"] for r in rows}]
        check(len(gap) == 0, f"{pid}: no common session missing" + (f" ({', '.join(gap[-5:])})" if gap else ""))
    else:
        old = [d for d in R[a] if d in R[b] and str(end - dt.timedelta(16)) <= d <= str(end) and d not in {r["date"] for r in rows}]
        near = any(abs((dt.date(y, m, 28) - end).days) <= 24 for y in (end.year - 1, end.year, end.year + 1) for m in (1, 4, 7, 10))
        check(not old or near, f"{pid}: latest rapeseed sessions are present" + (f" (missing {', '.join(old[-5:])})" if old else ""))
    # 4. recompute every published statistic
    X = [(q["date"], math.log(q["a"] / p["a"]), math.log(q["b"] / p["b"])) for p, q in zip(rows, rows[1:])
         if not ("rapeseed" in (a, b) and (day(q["date"]) - day(p["date"])).days > 5)]
    sa, sb = st.stdev(x[1] for x in X), st.stdev(x[2] for x in X)
    drop = {x[0] for x in X if abs(x[1]) > 4 * sa or abs(x[2]) > 4 * sb}
    if "gasoil" in (a, b):
        i = 1 if a == "gasoil" else 2
        g = {x[0]: x[i] - ho[x[0]] for x in X if x[0] in ho}; sd = st.stdev(g.values())
        drop |= {k for k, v in g.items() if abs(v) > 2.5 * sd}
    X = [x for x in X if x[0] not in drop]; x, y = [r[1] for r in X], [r[2] for r in X]
    c6 = corr(x, y)
    new = {"corr_returns_6m": c6, "corr_returns_1m": corr(x[-21:], y[-21:]), "corr30_now": corr(x[-30:], y[-30:]),
           "corr_levels_6m": corr([r["a"] for r in rows], [r["b"] for r in rows]), "beta_b_on_a": c6 * st.stdev(y) / st.stdev(x),
           "a_change_pct": (rows[-1]["a"] / s["a_start"] - 1) * 100, "b_change_pct": (rows[-1]["b"] / s["b_start"] - 1) * 100}
    for f, v in new.items():
        tol = 0.35 if f.endswith("pct") else 0.015 if f.startswith("beta") else 0.0025
        if s[f] is None or abs(s[f] - v) > tol: check(False, f"{pid}: {f} published {s[f]}, recomputed {v:.3f}")
    check(True, f"{pid}: statistics recomputed (6m {c6:.2f}, last month {new['corr_returns_1m']:.2f}, 30-day {new['corr30_now']:.2f})")
print(f"\n{'RECONCILED' if not bad else str(len(bad)) + ' PROBLEM(S)'}")
sys.exit(bool(bad))
