"""Public market data collector for a private research repo.
Runs on GitHub's servers (GitHub Actions). It only downloads public, delayed market data
and writes CSV/JSON files into this repo. It has no access to anything else.
Every source is optional: if one fails, the others still run and the failure is logged in data/status.json.
"""
import csv, json, os, re, sys, time, datetime as dt
import requests

UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36"}
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
MONTHS = "FGHJKMNQUVXZ"

# CBOT listed months per product
CYCLES = {"ZL": "FHKNQUVZ", "ZM": "FHKNQUVZ", "ZS": "FHKNQUX", "ZC": "HKNUZ"}
CONTINUOUS = ["ZL=F", "ZM=F", "ZS=F", "ZC=F", "HO=F", "BZ=F", "CL=F", "RB=F"]
# Other agricultural futures (continuous), used to value fund positions across all agri markets
AGRI = ["ZW=F", "KE=F", "MWE=F", "ZO=F", "ZR=F", "RS=F", "CT=F", "SB=F", "KC=F", "CC=F", "OJ=F", "LE=F", "GF=F", "HE=F"]
# Freight proxy: Breakwave Dry Bulk Shipping ETF (holds Capesize/Panamax/Supramax freight futures)
FREIGHT = ["BDRY"]
FX = ["CAD=X", "MYR=X", "BRL=X", "ARS=X", "INR=X", "CNY=X", "IDR=X", "EGP=X", "EURUSD=X", "DX-Y.NYB"]
SINA_HF = {"hf_BO": "CBOT soyoil (front)", "hf_SM": "CBOT soymeal (front)", "hf_S": "CBOT soybeans (front)", "hf_C": "CBOT corn (front)",
           "hf_HO": "NYMEX heating oil (front)", "hf_OIL": "ICE Brent (front)", "hf_CL": "NYMEX WTI (front)", "hf_FCPO": "Bursa crude palm oil (3rd month benchmark)"}
SINA_FX = ["fx_susdmyr", "fx_susdbrl", "fx_susdinr", "fx_susdcny", "fx_seurusd", "fx_susdidr"]
SINA = {"Y0": "DCE soyoil (main)", "P0": "DCE palm olein (main)", "M0": "DCE soymeal (main)", "A0": "DCE soybean No.1 (main)"}

def contract_symbols(today=None, n=6):
    today = today or dt.date.today()
    out = []
    for root, cyc in CYCLES.items():
        y, m = today.year, today.month
        got = 0
        nn = 9 if root == "ZL" else n
        start = 0 if today.day <= 14 else 1   # CBOT soy complex months expire around mid-month
        for k in range(start, 36):
            mm = (m - 1 + k) % 12 + 1
            yy = y + (m - 1 + k) // 12
            code = MONTHS[mm - 1]
            if code in cyc:
                out.append(f"{root}{code}{str(yy)[-2:]}.CBT")
                got += 1
            if got == nn:
                break
    return out

def yahoo_chart(symbol, interval="1d", rng="1mo"):
    """Delayed Yahoo Finance data via the yfinance library (handles the session cookies that plain requests lack)."""
    import yfinance as yf
    h = yf.Ticker(symbol).history(period=rng, interval=interval, auto_adjust=False)
    if h is None or h.empty:
        raise ValueError("no data")
    rows = []
    for idx, r in h.iterrows():
        t = idx.tz_convert("UTC") if idx.tzinfo else idx
        rows.append({"time_utc": t.strftime("%Y-%m-%d %H:%M"), "open": round(float(r["Open"]), 4), "high": round(float(r["High"]), 4),
                     "low": round(float(r["Low"]), 4), "close": round(float(r["Close"]), 4), "volume": int(r["Volume"]) if r["Volume"] == r["Volume"] else None})
    last = rows[-1]
    prev = rows[-2]["close"] if len(rows) > 1 else None
    snap = {"symbol": symbol, "last": last["close"], "prev_close": prev, "time_utc": last["time_utc"], "source": "yahoo (delayed)"}
    return snap, rows

def parse_yahoo(js):
    res = (js.get("chart") or {}).get("result") or []
    if not res:
        raise ValueError(f"no result: {(js.get('chart') or {}).get('error')}")
    res = res[0]
    meta = res.get("meta", {})
    ts = res.get("timestamp") or []
    q = ((res.get("indicators") or {}).get("quote") or [{}])[0]
    rows = []
    for i, t in enumerate(ts):
        c = (q.get("close") or [None] * len(ts))[i]
        if c is None:
            continue
        g = lambda k: (q.get(k) or [None] * len(ts))[i]
        rows.append({"time_utc": dt.datetime.fromtimestamp(t, dt.timezone.utc).strftime("%Y-%m-%d %H:%M"),
                     "open": g("open"), "high": g("high"), "low": g("low"), "close": c, "volume": g("volume")})
    snap = {"symbol": meta.get("symbol"), "last": meta.get("regularMarketPrice"),
            "prev_close": meta.get("chartPreviousClose") or meta.get("previousClose"),
            "time_utc": dt.datetime.fromtimestamp(meta["regularMarketTime"], dt.timezone.utc).strftime("%Y-%m-%d %H:%M") if meta.get("regularMarketTime") else None,
            "currency": meta.get("currency"), "exchange": meta.get("exchangeName")}
    return snap, rows

def sina(codes):
    url = "https://hq.sinajs.cn/list=" + ",".join("nf_" + c for c in codes)
    r = requests.get(url, headers={**UA, "Referer": "https://finance.sina.com.cn"}, timeout=20)
    r.encoding = "gbk"
    return parse_sina(r.text)

def parse_sina(text):
    out = {}
    for code, body in re.findall(r'hq_str_nf_(\w+)="([^"]*)"', text):
        f = body.split(",")
        if len(f) < 15:
            continue
        num = lambda i: float(f[i]) if i < len(f) and re.fullmatch(r"-?\d+(\.\d+)?", f[i] or "") else None
        # Field layout for Chinese commodity futures (verify on first live run):
        # 0 name, 1 time hhmmss, 2 open, 3 high, 4 low, 5 prev close, 6 bid, 7 ask, 8 last,
        # 9 settle, 10 prev settle, 11 bid vol, 12 ask vol, 13 open interest, 14 volume, ... 17 date
        out[code] = {"last": num(8), "open": num(2), "high": num(3), "low": num(4), "prev_settle": num(10),
                     "open_interest": num(13), "volume": num(14), "date": f[17] if len(f) > 17 else None,
                     "time": f[1], "raw": body[:300]}
    return out

def sina_raw(codes):
    r = requests.get("https://hq.sinajs.cn/list=" + ",".join(codes), headers={**UA, "Referer": "https://finance.sina.com.cn"}, timeout=20)
    r.encoding = "gbk"
    return r.text

def parse_sina_hf(text):
    """Global futures: 0 last, 2 bid, 3 ask, 4 high, 5 low, 6 time (Beijing), 7 prev settle, 8 open, 12 date."""
    out = {}
    for code, body in re.findall(r'hq_str_(hf_\w+)="([^"]*)"', text):
        f = body.split(",")
        if len(f) < 13 or not f[0]:
            continue
        fl = lambda i: float(f[i]) if re.fullmatch(r"-?\d+(\.\d+)?", f[i] or "") else None
        out[code] = {"last": fl(0), "high": fl(4), "low": fl(5), "prev_settle": fl(7), "open": fl(8), "time_beijing": f[6], "date": f[12]}
    return out

def parse_sina_fx(text):
    out = {}
    for code, body in re.findall(r'hq_str_(fx_s\w+)="([^"]*)"', text):
        f = body.split(",")
        if len(f) > 8:
            try:
                out[code] = {"last": float(f[8]), "time": f[0], "date": f[-1]}
            except ValueError:
                pass
    return out

SINA_KLINE = {  # daily history (OHLC) from Sina's public chart endpoints
    "FCPO": ("global", "FCPO"),          # Bursa Malaysia crude palm oil, MYR/t
    "DCE_Y0": ("inner", "Y0"),            # Dalian soyoil main
    "DCE_P0": ("inner", "P0"),            # Dalian palm olein main
    "DCE_M0": ("inner", "M0"),            # Dalian soymeal main
}

def sina_kline(kind, sym):
    if kind == "global":
        url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={sym}"
    else:
        url = f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/InnerFuturesNewService.getDailyKLine?symbol={sym}"
    r = requests.get(url, headers={**UA, "Referer": "https://finance.sina.com.cn"}, timeout=30)
    return parse_kline(r.text)

def parse_kline(text):
    m = re.search(r"\((\[.*\])\)", text, re.S)
    if not m:
        raise ValueError("no kline data: " + text[:120])
    arr = json.loads(m.group(1))
    rows = []
    for a in arr:
        g = lambda *ks: next((a[k] for k in ks if k in a and a[k] not in (None, "")), None)
        d, c = g("date", "d"), g("close", "c")
        if d is None or c is None:
            continue
        rows.append({"time_utc": str(d)[:10] + " 00:00", "open": float(g("open", "o") or c), "high": float(g("high", "h") or c),
                     "low": float(g("low", "l") or c), "close": float(c), "volume": g("volume", "v")})
    return rows

def percentiles():
    """2-year percentiles of key spreads from daily files."""
    import pandas as pd
    def load(name):
        p = os.path.join(DATA, "daily", name)
        if not os.path.exists(p):
            return None
        d = pd.read_csv(p)
        d["date"] = pd.to_datetime(d["time_utc"]).dt.normalize()
        return d.groupby("date")["close"].last()
    zl, zm, zs, ho, myr = load("ZL_F.csv"), load("ZM_F.csv"), load("ZS_F.csv"), load("HO_F.csv"), load("MYR_X.csv")
    fcpo, y0, p0 = load("FCPO.csv"), load("DCE_Y0.csv"), load("DCE_P0.csv")
    zlh, zlz = load("ZLH27_CBT.csv"), load("ZLZ26_CBT.csv")
    series = {}
    if zl is not None and ho is not None:
        series["boho_usd_gal"] = (ho - zl / 100 * 7.37)
    if zl is not None and zm is not None:
        series["oilshare_pct"] = zl * 11 / (zl * 11 + zm * 2.2) * 100
        if zs is not None:
            series["board_crush_usd_bu"] = zl * 0.11 + zm * 0.022 - zs / 100
    if zl is not None and fcpo is not None and myr is not None:
        series["soy_minus_palm_usd_t"] = zl * 22.0462 - fcpo / myr.reindex(fcpo.index, method="ffill")
    if fcpo is not None:
        series["fcpo_myr_t"] = fcpo
    if zl is not None:
        series["zl_cents_lb"] = zl
    if y0 is not None and p0 is not None:
        series["dalian_soyoil_minus_palmolein_cny_t"] = y0 - p0
    if zlz is not None and zlh is not None:
        series["zl_dec_minus_mar"] = zlz - zlh
    out = {}
    for k, s in series.items():
        s = s.dropna()
        s = s[s.index >= s.index.max() - pd.Timedelta(days=730)]
        if len(s) < 30:
            continue
        last = float(s.iloc[-1])
        out[k] = {"last": round(last, 3), "date": s.index[-1].strftime("%Y-%m-%d"), "pct_2y": round(float((s < last).mean() * 100), 1),
                  "pct_1y": round(float((s[s.index >= s.index.max() - pd.Timedelta(days=365)] < last).mean() * 100), 1),
                  "median_2y": round(float(s.median()), 3), "min_2y": round(float(s.min()), 3), "max_2y": round(float(s.max()), 3), "n": int(len(s))}
    return out

COT_CODES = {"005602": "soybeans", "007601": "soybean_oil", "026603": "soybean_meal", "002602": "corn"}
COT_FIELDS = ["report_date_as_yyyy_mm_dd", "cftc_contract_market_code", "open_interest_all",
              "prod_merc_positions_long", "prod_merc_positions_short",
              "swap_positions_long_all", "swap__positions_short_all", "swap__positions_spread_all",
              "m_money_positions_long_all", "m_money_positions_short_all", "m_money_positions_spread",
              "other_rept_positions_long", "other_rept_positions_short", "other_rept_positions_spread",
              "nonrept_positions_long_all", "nonrept_positions_short_all"]

def cot():
    """CFTC disaggregated futures-only (public Socrata API), weekly, from 2023."""
    codes = ",".join(f"'{c}'" for c in COT_CODES)
    params = {"$where": f"cftc_contract_market_code in({codes}) AND report_date_as_yyyy_mm_dd > '2023-01-01T00:00:00'",
              "$limit": "5000", "$order": "report_date_as_yyyy_mm_dd"}
    r = requests.get("https://publicreporting.cftc.gov/resource/72hh-3qpy.json", params=params, headers=UA, timeout=60)
    r.raise_for_status()
    rows = []
    for a in r.json():
        row = {"key": a.get("report_date_as_yyyy_mm_dd", "")[:10] + "_" + COT_CODES.get(a.get("cftc_contract_market_code"), a.get("cftc_contract_market_code")),
               "date": a.get("report_date_as_yyyy_mm_dd", "")[:10], "market": COT_CODES.get(a.get("cftc_contract_market_code"))}
        for f in COT_FIELDS[2:]:
            row[f] = a.get(f)
        rows.append(row)
    return rows

CME_PRODUCTS = {"ZL": 312, "ZM": 310, "ZS": 320, "ZC": 300}
def cme_volume_oi():
    """CME daily volume and open interest (all months) for the soy complex and corn, last few trade dates.
    Used to estimate fund flows since the last CFTC report (price + open-interest change)."""
    from curl_cffi import requests as cr
    p = os.path.join(DATA, "cme_oi.csv")
    import pandas as pd
    old = pd.read_csv(p) if os.path.exists(p) else pd.DataFrame()
    rows, dbg = [], {}
    for sym, pid in CME_PRODUCTS.items():
        u = f"https://www.cmegroup.com/CmeWS/mvc/Volume/TradeDates?productid={pid}&exchange=CBOT"
        r = cr.get(u, impersonate="chrome", timeout=30, headers={"Referer": "https://www.cmegroup.com/"})
        dbg[sym + "_dates"] = [r.status_code, r.text[:300]]
        if r.status_code != 200: continue
        dates = [x.get("tradeDate") for x in r.json()][:6]
        for d in dates:
            u2 = f"https://www.cmegroup.com/CmeWS/mvc/Volume/Details/F/{pid}/{d}/P"
            r2 = cr.get(u2, impersonate="chrome", timeout=30, headers={"Referer": "https://www.cmegroup.com/"})
            if r2.status_code != 200:
                dbg[f"{sym}_{d}"] = [r2.status_code, r2.text[:200]]; continue
            j = r2.json(); t = j.get("totals") or {}
            num = lambda v: float(str(v).replace(",", "")) if v not in (None, "", "-") else None
            rows.append({"key": f"{d}_{sym}", "date": f"{d[:4]}-{d[4:6]}-{d[6:8]}", "symbol": sym,
                         "volume": num(t.get("totalVolume")), "open_interest": num(t.get("atClose")), "oi_change": num(t.get("change"))})
            time.sleep(0.5)
        time.sleep(1)
    with open(os.path.join(DATA, "cme_oi_debug.json"), "w") as fh: json.dump(dbg, fh, indent=1)
    if rows:
        df = pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("key", keep="last").sort_values(["symbol", "date"])
        df.to_csv(p, index=False)
    return len(rows)

CME_DELIVERY_FILES = {
    "receipts_shipments": "https://www.cmegroup.com/delivery_reports/daily-receipts-and-shipments.xls",
    "under_registration": "https://www.cmegroup.com/delivery_reports/deliverable-commodities-under-registration.xls",
    "issues_stops": "https://www.cmegroup.com/delivery_reports/IssuesAndStopsReport.pdf",
    "issues_stops_mtd": "https://www.cmegroup.com/delivery_reports/IssuesAndStopsMTDReport.pdf",
}

def _soyoil_block_xls(path):
    """Every sheet: the rows from a 'SOYBEAN OIL' header down to the next commodity header (or 40 rows), as text cells."""
    import pandas as pd
    out = []
    sheets = pd.read_excel(path, sheet_name=None, header=None, dtype=str)
    for name, df in sheets.items():
        df = df.fillna("")
        rows = [[str(c).strip() for c in r] for r in df.values.tolist()]
        date_hint = next((" ".join(c for c in r if c) for r in rows[:8] if re.search(r"\d{1,2}/\d{1,2}/\d{2,4}|20\d\d", " ".join(r))), "")
        i = 0
        while i < len(rows):
            line = " ".join(c for c in rows[i] if c)
            if re.search(r"SOYBEAN\s+OIL|SOY\s*OIL", line, re.I) and not re.search(r"MEAL", line, re.I):
                block = [rows[i]]
                j = i + 1
                while j < len(rows) and j < i + 40:
                    nxt = " ".join(c for c in rows[j] if c)
                    if re.search(r"^(CORN|WHEAT|SOYBEANS?\b(?!\s+OIL)|SOYBEAN MEAL|OATS|ROUGH RICE|ETHANOL|KC |HRW|SRW|MINI|SORGHUM)", nxt, re.I):
                        break
                    block.append(rows[j]); j += 1
                out.append({"sheet": name, "date_hint": date_hint, "rows": [[c for c in r if c] for r in block if any(r)]})
                i = j
            else:
                i += 1
    return out

def _soyoil_block_pdf(path):
    """Text lines of the SOYBEAN OIL contract section(s) of a CME Issues and Stops PDF, plus the business date."""
    import pdfplumber
    lines = []
    with pdfplumber.open(path) as pdf:
        for pg in pdf.pages:
            lines += (pg.extract_text() or "").splitlines()
    bdate = next((m.group(1) for l in lines[:15] for m in [re.search(r"BUSINESS DATE:?\s*(\d{1,2}/\d{1,2}/\d{2,4})", l, re.I)] if m), "")
    secs, cur = [], None
    for l in lines:
        if re.search(r"CONTRACT:", l, re.I):
            if cur: secs.append(cur)
            cur = {"header": l.strip(), "lines": []} if re.search(r"SOYBEAN OIL", l, re.I) else None
            continue
        if cur is not None:
            cur["lines"].append(l.rstrip())
    if cur: secs.append(cur)
    for s in secs:
        tot = [l for l in s["lines"] if re.match(r"\s*TOTAL", l, re.I)]
        nums = [re.findall(r"[\d,]+", t) for t in tot]
        s["total_lines"] = tot
        s["totals"] = [[int(x.replace(",", "")) for x in n if x.replace(",", "").isdigit()] for n in nums]
    return {"business_date": bdate, "sections": secs}

def cme_delivery_reports():
    """CME registrar (soybean oil receipts registered/cancelled/outstanding) and CBOT Issues & Stops (soybean oil notices).
    Keeps each distinct file under data/cme_delivery/raw and a parsed soybean oil log in data/cme_delivery/soyoil_log.json."""
    from curl_cffi import requests as cr
    import hashlib
    base = os.path.join(DATA, "cme_delivery"); raw = os.path.join(base, "raw")
    os.makedirs(raw, exist_ok=True)
    logp = os.path.join(base, "soyoil_log.json")
    log = json.load(open(logp)) if os.path.exists(logp) else []
    seen = {e.get("sha256") for e in log}
    stamp = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%MZ")
    status = {}
    for key, url in CME_DELIVERY_FILES.items():
        try:
            r = cr.get(url, impersonate="chrome", timeout=60, headers={"Referer": "https://www.cmegroup.com/"})
        except Exception as e:
            status[key] = f"error {str(e)[:120]}"; continue
        if r.status_code != 200 or len(r.content) < 500:
            status[key] = f"http {r.status_code} {len(r.content)}b"; continue
        sha = hashlib.sha256(r.content).hexdigest()
        if sha in seen:
            status[key] = "unchanged"; continue
        ext = url.rsplit(".", 1)[-1]
        fp = os.path.join(raw, f"{stamp[:10]}_{stamp[11:13]}{stamp[14:16]}_{key}.{ext}")
        with open(fp, "wb") as fh: fh.write(r.content)
        entry = {"fetched_utc": stamp, "report": key, "url": url, "file": os.path.relpath(fp, DATA), "sha256": sha}
        try:
            entry["soyoil"] = _soyoil_block_pdf(fp) if ext == "pdf" else _soyoil_block_xls(fp)
        except Exception as e:
            entry["parse_error"] = str(e)[:200]
        log.append(entry); seen.add(sha)
        status[key] = "new"
    log = log[-600:]
    with open(logp, "w") as fh: json.dump(log, fh, indent=1, ensure_ascii=False)
    latest = {}
    for e in log:
        latest[e["report"]] = e
    with open(os.path.join(base, "soyoil_latest.json"), "w") as fh:
        json.dump({"updated_utc": stamp, "status": status, "latest": latest}, fh, indent=1, ensure_ascii=False)
    # keep raw files for 120 days
    cutoff = (dt.datetime.utcnow() - dt.timedelta(days=120)).strftime("%Y-%m-%d")
    for f in os.listdir(raw):
        if f[:10] < cutoff: os.remove(os.path.join(raw, f))
    return status

def cot_agri(dataset="72hh-3qpy"):
    """CFTC disaggregated report for every agricultural market (commodity group AGRICULTURE), weekly, from mid-2024.
    72hh-3qpy = futures only; kh3c-gbw2 = futures and options combined (the figure most market commentary quotes)."""
    params = {"$where": "commodity_group_name='AGRICULTURE' AND report_date_as_yyyy_mm_dd > '2024-06-01T00:00:00'",
              "$select": "report_date_as_yyyy_mm_dd,cftc_contract_market_code,market_and_exchange_names,commodity_subgroup_name,commodity_name,"
                         "open_interest_all,m_money_positions_long_all,m_money_positions_short_all",
              "$limit": "50000", "$order": "report_date_as_yyyy_mm_dd"}
    r = requests.get(f"https://publicreporting.cftc.gov/resource/{dataset}.json", params=params, headers=UA, timeout=90)
    r.raise_for_status()
    rows = []
    for a in r.json():
        d, c = a.get("report_date_as_yyyy_mm_dd", "")[:10], a.get("cftc_contract_market_code")
        rows.append({"key": f"{d}_{c}", "date": d, "code": c, "name": a.get("market_and_exchange_names"),
                     "subgroup": a.get("commodity_subgroup_name"), "commodity": a.get("commodity_name"),
                     "open_interest": a.get("open_interest_all"), "mm_long": a.get("m_money_positions_long_all"),
                     "mm_short": a.get("m_money_positions_short_all")})
    return rows

EURONEXT_COT = {"EBM": "Milling wheat", "ECO": "Rapeseed", "EMA": "Corn"}

def euronext_probe():
    """Find the latest Euronext weekly position report (PDF) per MATIF product and save its text,
    so the parser can be written against the real layout. Also records which quote pages respond."""
    out_dir = os.path.join(DATA, "euronext")
    os.makedirs(out_dir, exist_ok=True)
    found = {}
    today = dt.date.today()
    for prod in EURONEXT_COT:
        for back in range(0, 22):
            d = today - dt.timedelta(days=back)
            for lang in ("en",):
                url = f"https://live.euronext.com/sites/default/files/commodities_reporting/{d:%Y/%m/%d}/{lang}/cdwpr_{prod}_{d:%Y%m%d}.pdf"
                try:
                    r = requests.get(url, headers=UA, timeout=30)
                except Exception as e:
                    continue
                if r.status_code == 200 and r.content[:4] == b"%PDF":
                    import io, pdfplumber
                    with pdfplumber.open(io.BytesIO(r.content)) as pdf:
                        text = "\n\n=== PAGE ===\n".join((p.extract_text() or "") for p in pdf.pages)
                    with open(os.path.join(out_dir, f"raw_{prod}.txt"), "w") as fh:
                        fh.write(url + "\n" + text)
                    found[prod] = url
                    break
            if prod in found:
                break
    probes = {}
    for u in ["https://live.euronext.com/en/ajax/getDetailedQuote/EBM-DPAR",
              "https://live.euronext.com/en/product/commodities-futures/EBM-DPAR",
              "https://live.euronext.com/en/ajax/getPricesFutures/commodities-futures/EBM/DPAR"]:
        try:
            r = requests.get(u, headers=UA, timeout=30)
            probes[u] = {"status": r.status_code, "type": r.headers.get("content-type"), "head": r.text[:4000]}
        except Exception as e:
            probes[u] = {"error": str(e)[:200]}
    for u in ["https://shipandbunker.com/prices",
              "https://shipandbunker.com/prices/apac/sea/sg-sin-singapore",
              "https://shipandbunker.com/prices/emea/nwe/nl-rtm-rotterdam",
              "https://www.balticexchange.com/en/index.html",
              "https://www.hellenicshippingnews.com/category/shipping-news/dry-bulk-market/"]:
        try:
            r = requests.get(u, headers=UA, timeout=30)
            t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.text, flags=re.S)
            t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))
            probes[u] = {"status": r.status_code, "type": r.headers.get("content-type"), "text": t[:6000]}
        except Exception as e:
            probes[u] = {"error": str(e)[:200]}
    try:
        pg = requests.get("https://live.euronext.com/en/product/commodities-futures/EBM-DPAR", headers=UA, timeout=30).text
        probes["ajax_urls"] = sorted(set(re.findall(r"/(?:en/)?ajax/[A-Za-z0-9_/\-{}.]+", pg)))[:60]
    except Exception as e:
        probes["ajax_urls"] = str(e)[:200]
    tries = {}
    for sym in ["RSX26.NYB", "RSF27.NYB", "RS=F", "MWEZ26.MGE", "MWE=F"]:
        try:
            yahoo_chart(sym, "1d", "5d"); tries[sym] = "ok"
        except Exception as e:
            tries[sym] = str(e)[:80]
    probes["yahoo_tries"] = tries
    with open(os.path.join(out_dir, "probe.json"), "w") as fh:
        json.dump({"found": found, "quotes": probes}, fh, indent=1)
    return found

def _segs(tokens, n):
    """All ways to group space-separated tokens into n numbers (thousands groups of 3 digits)."""
    out = []
    def rec(i, cur):
        if len(cur) > n: return
        if i == len(tokens):
            if len(cur) == n: out.append(list(cur))
            return
        if not re.fullmatch(r"-?\d{1,3}(\.\d+)?", tokens[i]) and not re.fullmatch(r"-?\d+(\.\d+)?", tokens[i]): return
        num = tokens[i]; j = i + 1
        cur.append(float(num)); rec(j, cur); cur.pop()
        while j < len(tokens) and re.fullmatch(r"\d{3}(\.\d+)?", tokens[j]) and "." not in num:
            num = num + tokens[j]; j += 1
            cur.append(float(num)); rec(j, cur); cur.pop()
    rec(0, [])
    return out

def parse_euronext(text):
    rep = re.search(r"Report date (\d{2})/(\d{2})/(\d{4})", text)
    date = f"{rep.group(3)}-{rep.group(2)}-{rep.group(1)}" if rep else None
    tot = re.search(r"\nOther [^\n]*\nTotal ([\d .\-]+)\n", text)
    pct = re.search(r"\nTotal ((?:[\d.]+% ?){10})", text)
    if not (tot and pct): raise ValueError("layout not recognised")
    p = [float(x) / 100 for x in re.findall(r"([\d.]+)%", pct.group(1))]
    best, err = None, 1e18
    for s in _segs(tot.group(1).split(), 10):
        ois = [v / q for v, q in zip(s, p) if q >= 0.05 and v > 0]
        if not ois: continue
        m = sum(ois) / len(ois); e = sum((o - m) ** 2 for o in ois) / m ** 2
        if e < err: best, err, oi = s, e, m
    if not best: raise ValueError("could not segment totals")
    return {"date": date, "funds_long": best[2], "funds_short": best[3], "inv_firms_long": best[0], "inv_firms_short": best[1],
            "commercial_long": best[6], "commercial_short": best[7], "open_interest": round(oi)}

def euronext_pdf_text(url):
    r = requests.get(url, headers=UA, timeout=30)
    if r.status_code != 200 or r.content[:4] != b"%PDF":
        return None
    import io, pdfplumber
    with pdfplumber.open(io.BytesIO(r.content)) as pdf:
        return "\n\n=== PAGE ===\n".join((p.extract_text() or "") for p in pdf.pages)

def euronext_cot(mode):
    """Euronext weekly position reports (MiFID II) for MATIF wheat, rapeseed and corn. Published Wednesdays."""
    weeks = 110 if mode == "backfill" else 3
    today = dt.date.today()
    last_wed = today - dt.timedelta(days=(today.weekday() - 2) % 7)
    rows, misses = [], []
    for w in range(weeks):
        wed = last_wed - dt.timedelta(weeks=w)
        for prod, name in EURONEXT_COT.items():
            got = None
            for shift in (0, 1, -1, 2):
                d = wed + dt.timedelta(days=shift)
                url = f"https://live.euronext.com/sites/default/files/commodities_reporting/{d:%Y/%m/%d}/en/cdwpr_{prod}_{d:%Y%m%d}.pdf"
                try:
                    t = euronext_pdf_text(url)
                except Exception:
                    t = None
                if t:
                    try:
                        got = parse_euronext(t)
                    except Exception as e:
                        misses.append(f"{prod} {d}: {e}")
                    break
            if got:
                rows.append({"key": f"{got['date']}_{prod}", "product": prod, "name": name, "publication": f"{d:%Y-%m-%d}", **got})
            else:
                misses.append(f"{prod} week of {wed}")
    return rows, misses[:20]

def euronext_prices():
    """Front-month and curve settlements for MATIF wheat, rapeseed and corn from Euronext's public price table."""
    out = []
    for prod in EURONEXT_COT:
        r = requests.get(f"https://live.euronext.com/en/ajax/getPricesFutures/commodities-futures/{prod}/DPAR", headers=UA, timeout=30)
        r.raise_for_status()
        day = re.search(r"Prices\s*-\s*(\d{1,2} \w{3} \d{4})", r.text)
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", r.text, flags=re.S):
            cells = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip() for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S)]
            i = next((k for k, c in enumerate(cells) if re.fullmatch(r"[A-Z][a-z]{2} \d{4}", c)), None)
            if i is not None and len(cells) >= i + 12:
                f = lambda x: float(x.replace(",", "")) if re.fullmatch(r"-?[\d,]+(\.\d+)?", x or "") else None
                out.append({"product": prod, "delivery": cells[i], "price_date": day.group(1) if day else None,
                            "last": f(cells[i + 3]), "settle": f(cells[i + 10]), "open_interest": f(cells[i + 11])})
    return out

def bunkers():
    """Ship & Bunker public port prices ($/mt) for VLSFO, IFO380 (HSFO) and MGO."""
    r = requests.get("https://shipandbunker.com/prices", headers=UA, timeout=30)
    t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", r.text, flags=re.S)
    t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t)).replace("&mdash;", "0").replace("&nbsp;", " ")
    out = {}
    px = r"\$([\d,]+\.\d+)\s+[+-]?[\d.]+"
    for port in ["Global 20 Ports Average", "Singapore", "Rotterdam", "Houston", "Fujairah", "Santos"]:
        m = re.search(re.escape(port) + r"\s+" + px + r"\s+" + px + r"\s+" + px, t)
        if not m:
            continue
        key = port.split(" Ports")[0].replace(" ", "")
        for fuel, v in zip(["VLSFO", "IFO380", "MGO"], m.groups()):
            out[f"{fuel}_{key}"] = float(v.replace(",", ""))
    if not out:
        raise ValueError("no prices parsed")
    return out

def _plain(h):
    return " ".join(re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>|<style.*?</style>", " ", h, flags=re.S)).split()).replace("&nbsp;", " ")

def _ws_current(s):
    """Worldscale level a Baltic sentence ends the week at."""
    s = re.sub(r"\(\s*[+\-\u2212]\s*(?:WS\s?)?[\d.,]+[^)]*\)", " ", s)   # drop week-on-week changes such as "(+WS21.07)" or "(-37)"
    for p in (r"currently (?:assessed|marked|publishing|at)\s*(?:at\s*)?WS\s?([\d.]+)", r"current WS\s?([\d.]+)", r"is currently at WS\s?([\d.]+)"):
        m = re.search(p, s)
        if m:
            return float(m.group(1))
    m = re.search(r"between WS\s?([\d.]+) and WS\s?([\d.]+)", s)
    if m:
        return round((float(m.group(1)) + float(m.group(2))) / 2, 2)
    ws = re.findall(r"WS\s?(\d+(?:\.\d+)?)", s)
    return float(ws[-1]) if ws else None

def _tanker_from_text(t):
    out = {}
    for s in re.split(r"(?<=[.!?])\s+", t):
        tce = re.findall(r"\$(\d{1,3}(?:,\d{3})+|\d{4,6})\s*(?:/|per)\s*day", s)
        if "TC14" in s and "WS" in s and "tc14_ws" not in out:
            out["tc14_ws"] = _ws_current(s); out["tc14_tce"] = float(tce[-1].replace(",", "")) if tce else None
        elif re.search(r"TC2\b", s) and "WS" in s and "tc2_ws" not in out:
            out["tc2_ws"] = _ws_current(s); out["tc2_tce"] = float(tce[-1].replace(",", "")) if tce else None
        if "Triangulation" in s and tce and "mr_basket" not in out:
            out["mr_basket"] = float(tce[-1].replace(",", ""))
    return out

def tc14_weekly(backfill=False):
    """Baltic TC14 (38kt US Gulf/UK-Continent) and TC2 weekly closes: primarily the Baltic Exchange's public weekly tanker report (from 2022), cross-checked against two republications of it, DCN (Australia) and The Edge (Malaysia)."""
    path = os.path.join(DATA, "freight", "tc14_weekly.csv"); os.makedirs(os.path.dirname(path), exist_ok=True)
    have = set()
    if os.path.exists(path):
        with open(path, newline="") as fh:
            have = {r["key"] for r in csv.DictReader(fh)}
    rows = []; today = dt.date.today()
    start = dt.date(2025, 11, 7) if (backfill or not have) else today - dt.timedelta(days=21)
    fri = start + dt.timedelta(days=(4 - start.weekday()) % 7)
    while fri <= today:
        if f"{fri}|dcn" not in have:
            for d in (fri, fri - dt.timedelta(days=1), fri + dt.timedelta(days=3)):
                u = f"https://www.thedcn.com.au/news/baltic-exchange-weekly-report-{d.day}-{d.strftime('%B').lower()}-{d.year}"
                try:
                    r = requests.get(u, headers=UA, timeout=40)
                except Exception:
                    continue
                if r.status_code == 200 and "TC14" in r.text:
                    v = _tanker_from_text(_plain(r.text))
                    if v.get("tc14_ws"):
                        rows.append({"key": f"{fri}|dcn", "week": str(fri), "source": "DCN", "url": u, **v}); break
                time.sleep(0.4)
        fri += dt.timedelta(days=7)
    for page in ((1, 2, 3, 4, 5) if (backfill or not have) else (1,)):
        try:
            h = requests.get("https://theedgemalaysia.com/news-search-results?keywords=Baltic%20Exchange%20shipping%20updates" + (f"&page={page}" if page > 1 else ""), headers=UA, timeout=40).text
        except Exception:
            continue
        for node, dtxt in dict.fromkeys(re.findall(r'href="/node/(\d+)".{0,900}?Baltic Exchange shipping updates: (\w{3} \d{1,2}, \d{4})', h, flags=re.S)):
            try:
                d = dt.datetime.strptime(dtxt, "%b %d, %Y").date()
            except ValueError:
                continue
            wk = d + dt.timedelta(days=(4 - d.weekday()) % 7) if d.weekday() <= 4 else d - dt.timedelta(days=d.weekday() - 4)
            if f"{wk}|edge" in have or d < dt.date(2025, 11, 1):
                continue
            try:
                a = requests.get(f"https://theedgemalaysia.com/node/{node}", headers=UA, timeout=40)
                v = _tanker_from_text(_plain(a.text))
                if v.get("tc14_ws"):
                    rows.append({"key": f"{wk}|edge", "week": str(wk), "source": "The Edge", "url": f"https://theedgemalaysia.com/node/{node}", **v}); have.add(f"{wk}|edge")
            except Exception:
                pass
            time.sleep(0.4)
    # Primary: the Baltic Exchange's own public weekly tanker report (same text DCN and The Edge republish), back to 2022.
    # URL: /tanker/news/{year}/tanker-report-week-{iso week}.html, published Fridays; crawl-delay 1s per robots.txt.
    have |= {r["key"] for r in rows}
    # Newest week first, so a slow or partial run still gets the latest weeks; older weeks fill in over later runs (budget ~4 min / 80 pages a run).
    fri = today - dt.timedelta(days=(today.weekday() - 4) % 7); misses = 0; t0 = time.time(); tries = 0
    while fri >= dt.date(2022, 1, 7) and time.time() - t0 < 240 and tries < 80:
        if f"{fri}|baltic" not in have:
            tries += 1
            yr, wk, _ = fri.isocalendar()
            u = f"https://www.balticexchange.com/en/data-services/WeeklyRoundup/tanker/news/{yr}/tanker-report-week-{wk}.html"
            try:
                r = requests.get(u, headers=UA, timeout=15)
                if r.status_code == 200 and "TC14" in r.text:
                    v = _tanker_from_text(_plain(r.text))
                    if v.get("tc14_ws"):
                        rows.append({"key": f"{fri}|baltic", "week": str(fri), "source": "Baltic Exchange", "url": u, **v}); misses = 0
                else:
                    misses += 1
            except Exception:
                misses += 1
            time.sleep(1.1)
            if misses >= 8:
                break                                            # site unreachable, or reached weeks it does not publish
        fri -= dt.timedelta(days=7)
    if rows:
        append_csv(path, rows, key="key")
    return len(rows)

_ROUTES = ("TC14", "TC18", "TC2_37", "TC21", "TC24", "TC6", "TC12", "TC17", "TC19", "TC23")

def _optima_routes(text):
    """Route rows from an Optima 'Clean Tanker Index Summary': route code followed by WS, change, TCE ($/day), $/mt."""
    out = {}
    num = r"(-?[\d,]+(?:\.\d+)?)"
    for rc in _ROUTES:
        m = re.search(r"\b" + rc + r"\b(.{0,160})", text)
        if not m:
            continue
        seg = re.split(r"\bTC\d|\bBCTI\b|\bMR Atlantic", m.group(1))[0]          # stop at the next route
        seg = re.sub(r"\b\d{1,3}(?:[.,]\d{3})?\s?(?:k|kt|mt|t)\b", " ", seg, flags=re.I)   # cargo sizes such as 38k / 37,000mt
        vals = [float(v.replace(",", "")) for v in re.findall(num, seg)[:8]]
        ws = next((v for v in vals if 30 <= v <= 1200), None)
        rest = vals[vals.index(ws) + 1:] if ws is not None else vals
        tce = next((v for v in rest if 3000 <= v <= 250000), None)
        after = rest[rest.index(tce) + 1:] if tce is not None else []
        mt = next((v for v in after if 5 <= v <= 400), None)
        k = rc.lower()
        if ws is not None: out[k + "_ws"] = ws
        if tce is not None: out[k + "_tce"] = tce
        if mt is not None: out[k + "_usd_t"] = mt
    m = re.search(r"BCTI\D{0,40}([\d,]{3,6})", text)
    if m: out["bcti"] = float(m.group(1).replace(",", ""))
    m = re.search(r"MR Atlantic Basket\D{0,40}\$?([\d,]{4,7})", text)
    if m: out["mr_atlantic_basket"] = float(m.group(1).replace(",", ""))
    return out

def optima_clean_daily(backfill=False):
    """Daily Baltic clean tanker assessments (TC14 WS, TCE, $/mt and other US Gulf MR routes) as reprinted in Optima Shipbroking's public
    'Clean Tanker Index Summary'. Each report carries the previous business day's 16:00 London assessment."""
    path = os.path.join(DATA, "freight", "clean_daily_optima.csv")
    have = set()
    if os.path.exists(path):
        with open(path, newline="") as fh:
            have = {r["key"] for r in csv.DictReader(fh)}
    rows = []; today = dt.date.today(); d = dt.date(2026, 9, 25) if (backfill or not have) else today - dt.timedelta(days=10)
    dbg = []; t0 = time.time()
    while d <= today and time.time() - t0 < 180:
        if d.weekday() < 5 and f"{d}|optima" not in have:
            mon = d.strftime("%B").lower()
            for day in dict.fromkeys((str(d.day), f"{d.day:02d}")):
                u = f"https://www.optimashipbroking.com/market-report/clean-tanker-index-summary-{day}-{mon}-{d.year}/"
                try:
                    r = requests.get(u, headers=UA, timeout=15)
                except Exception as e:
                    dbg.append(f"{u} {e}"[:200]); continue
                if r.status_code == 200 and "TC14" in r.text:
                    txt = _plain(r.text); v = _optima_routes(txt)
                    m = re.search(r"(\d{1,2})(?:st|nd|rd|th)?\s+(January|February|March|April|May|June|July|August|September|October|November|December)\s+(\d{4})", txt[txt.find("TC14") - 3000 if txt.find("TC14") > 3000 else 0: txt.find("TC14")])
                    asof = None
                    if m:
                        try: asof = str(dt.datetime.strptime(" ".join(m.groups()), "%d %B %Y").date())
                        except ValueError: pass
                    if not asof:
                        pb = d - dt.timedelta(days=1)
                        while pb.weekday() >= 5: pb -= dt.timedelta(days=1)
                        asof = str(pb)
                    if v.get("tc14_ws"):
                        rows.append({"key": f"{d}|optima", "report_date": str(d), "date": asof, "source": "Optima (Baltic daily)", "url": u, **v})
                    else:
                        dbg.append(f"{u} parsed nothing: " + txt[txt.find("TC14"): txt.find("TC14") + 300])
                    break
                time.sleep(0.6)
        d += dt.timedelta(days=1)
    if dbg:
        with open(os.path.join(DATA, "freight", "optima_debug.txt"), "w") as fh: fh.write("\n".join(dbg[-40:]))
    if rows:
        append_csv(path, rows, key="key")
    return len(rows)

def fis_tc14_ffa():
    """TC14 forward curve (FFA) from the public FIS 'Tanker FFA Morning Report' PDF: tenor, WS and $/mt bids/offers or values, flat rate, spot."""
    import io
    try:
        import pdfplumber
    except ImportError:
        return 0
    path = os.path.join(DATA, "freight", "fis_tc14_ffa.csv"); raw_dir = os.path.join(DATA, "freight", "fis_raw"); os.makedirs(raw_dir, exist_ok=True)
    rows = []; today = dt.date.today()
    for back in range(0, 6):
        d = today - dt.timedelta(days=back)
        if d.weekday() >= 5:
            continue
        u = f"https://fisapp.com/wp-content/uploads/{d.year}/{d.month:02d}/FIS-Tanker-FFA-Morning-Report-{d.day:02d}-{d.month:02d}-{d.year}.pdf"
        if os.path.exists(os.path.join(raw_dir, f"{d}.txt")):
            continue
        try:
            r = requests.get(u, headers=UA, timeout=20)
        except Exception:
            continue
        if r.status_code != 200 or not r.content.startswith(b"%PDF"):
            continue
        with pdfplumber.open(io.BytesIO(r.content)) as pdf:
            txt = "\n".join((pg.extract_text() or "") for pg in pdf.pages)
        with open(os.path.join(raw_dir, f"{d}.txt"), "w") as fh: fh.write(txt)
        i = txt.find("TC14")
        block = txt[i: i + 2500] if i >= 0 else ""
        fr = re.search(r"Flat\s*rate\D{0,20}([\d.]+)", block, flags=re.I); sp = re.search(r"Spot\D{0,20}([\d.]+)", block, flags=re.I)
        for line in block.splitlines():
            m = re.match(r"\s*((?:Bal\w*|BOM|Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s*\d{2}|Q[1-4]\s*\(?\d{2}\)?|Cal\s*\d{2}|Bal\s*Month)\b(.*)", line, flags=re.I)
            if not m:
                continue
            nums = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", m.group(2))]
            if not nums:
                continue
            rows.append({"key": f"{d}|{m.group(1).strip()}", "date": str(d), "tenor": m.group(1).strip(), "values": " ".join(str(x) for x in nums[:6]),
                         "flat_rate": float(fr.group(1)) if fr else None, "spot_ws": float(sp.group(1)) if sp else None, "url": u})
        time.sleep(1)
    if rows:
        append_csv(path, rows, key="key")
    return len(rows)

def bunker_g20_history():
    """Ship & Bunker Global 20 Ports Average daily history (VLSFO, MGO, IFO380, $/mt), from the chart data on its public page."""
    r = requests.get("https://shipandbunker.com/prices/av/global/av-g20-global-20-ports-average", headers=UA, timeout=40)
    m = re.search(r"const PORT_CHART\s*=\s*(\{.*?\});", r.text, flags=re.S)
    if not m:
        raise ValueError("no chart data")
    j = json.loads(m.group(1)); by = {}
    for fuel in ("VLSFO", "MGO", "IFO380"):
        for ts, v in j.get(fuel, []):
            d = dt.datetime.utcfromtimestamp(ts / 1000).strftime("%Y-%m-%d"); by.setdefault(d, {"date": d})[fuel] = v
    path = os.path.join(DATA, "freight", "bunker_g20_daily.csv"); os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "VLSFO", "MGO", "IFO380"], restval=""); w.writeheader()
        for d in sorted(by):
            w.writerow(by[d])
    return len(by)

def mabux_global(backfill=False):
    """MABUX Global Bunker Index (380 HSFO, VLSFO, MGO LS, $/mt): today's value from mabux.com, weekly history from MABUX reports on Hellenic Shipping News."""
    path = os.path.join(DATA, "freight", "mabux_global.csv"); os.makedirs(os.path.dirname(path), exist_ok=True)
    rows = []
    t = _plain(requests.get("https://www.mabux.com/", headers=UA, timeout=40).text)
    num = r"(\d{1,2}\s?\d{3}\.\d+|\d{3}\.\d+)"
    m = re.search(r"MABUX Global Bunker Index 380HSFO \$/mton VLS FO \$/mton MGO LS \$/mton Date " + num + r" [+-]?[\d.]+ " + num + r" [+-]?[\d.]+ " + num + r" [+-]?[\d.]+ (\w{3} \d{1,2})", t)
    if m:
        f = lambda x: float(x.replace(" ", ""))
        d = dt.datetime.strptime(m.group(4) + " " + str(dt.date.today().year), "%b %d %Y").date()
        if d > dt.date.today() + dt.timedelta(days=2):
            d = d.replace(year=d.year - 1)
        rows.append({"date": str(d), "HSFO380": f(m.group(1)), "VLSFO": f(m.group(2)), "MGO": f(m.group(3)), "source": "mabux.com daily"})
    have = set()
    if os.path.exists(path):
        with open(path, newline="") as fh:
            have = {r["date"] for r in csv.DictReader(fh)}
    pages = range(1, 13) if (backfill or len(have) < 20) else range(1, 2)
    for p in pages:
        try:
            h = requests.get("https://www.hellenicshippingnews.com/" + (f"page/{p}/" if p > 1 else "") + "?s=MABUX", headers=UA, timeout=40).text
        except Exception:
            continue
        for u in dict.fromkeys(re.findall(r'href="(https://www\.hellenicshippingnews\.com/mabux-[a-z0-9\-]+/)"', h)):
            try:
                a = _plain(requests.get(u, headers=UA, timeout=40).text)
            except Exception:
                continue
            if "week" not in u and "week-on-week" not in a and "last week" not in a:
                continue  # monthly outlooks quote averages, not a dated level
            dm = re.search(r"in International Shipping News (\d{2})/(\d{2})/(\d{4})", a)
            vm = re.search(r"VLSFO index(?:[^.]|\.(?=\d)){0,220}?(?:to|at|reached|stood at) USD\s?([\d,]+\.\d+)\s*/\s*MT", a)
            if not (dm and vm):
                continue
            d = f"{dm.group(3)}-{dm.group(2)}-{dm.group(1)}"
            if d in have:
                continue
            hm = re.search(r"380 HSFO index(?:[^.]|\.(?=\d)){0,220}?(?:to|at|reached|stood at) USD\s?([\d,]+\.\d+)\s*/\s*MT", a)
            gm = re.search(r"MGO(?: LS)? index(?:[^.]|\.(?=\d)){0,220}?(?:to|at|reached|stood at) USD\s?([\d,]+\.\d+)\s*/\s*MT", a)
            g = lambda mm: float(mm.group(1).replace(",", "")) if mm else None
            rows.append({"date": d, "HSFO380": g(hm), "VLSFO": g(vm), "MGO": g(gm), "source": "MABUX weekly (Hellenic Shipping News)", "url": u}); have.add(d)
            time.sleep(0.3)
    if not rows:
        raise ValueError("no MABUX values parsed")
    append_csv(path, rows, key="date")
    return len(rows)

def baltic_headline():
    """Baltic Dry Index level from public news headlines (the exchange's own indices are licensed)."""
    r = requests.get("https://www.hellenicshippingnews.com/category/shipping-news/dry-bulk-market/", headers=UA, timeout=30)
    m = re.search(r"Baltic Dry Index[^<]{0,40}? to ([\d,]+)", r.text)
    if not m:
        raise ValueError("no BDI headline")
    return float(m.group(1).replace(",", ""))

def sunoil_eurostat():
    """EU-27 imports of sunflower oil (CN 1512 11 crude, 1512 19 refined) by origin and month, from Eurostat Comext. Raw JSON-stat saved; parsed by the build."""
    d = os.path.join(DATA, "sunoil"); os.makedirs(d, exist_ok=True)
    base = "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data/DS-045409"
    out = {}
    for prod in ("151211", "151219"):
        url = (f"{base}?format=JSON&lang=en&freq=M&reporter=EU27_2020&flow=1&indicators=QUANTITY_IN_100KG&product={prod}"
               "&partner=UA&partner=RU&partner=AR&partner=MD&partner=RS&partner=TR&partner=EXT_EU27_2020&sinceTimePeriod=2023-01")
        try:
            r = requests.get(url, headers=UA, timeout=120)
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text[:500]
            out[prod] = {"status": r.status_code, "body": body}
        except Exception as e:
            out[prod] = {"status": "error", "body": str(e)[:300]}
        time.sleep(2)
    if not any(v["status"] == 200 for v in out.values()):
        raise ValueError("eurostat sunoil: " + str({k: v["status"] for k, v in out.items()}))
    with open(os.path.join(d, "eurostat_eu_imports_1512.json"), "w") as fh:
        json.dump(out, fh)

def sunoil_comtrade():
    """Mirror data for Black Sea sunflower oil: monthly imports of HS 151211 + 151219 reported by India, China, Turkey and Egypt,
    from Russia, Ukraine and Argentina (and world), via the UN Comtrade public preview API (no key). Keeps earlier months."""
    d = os.path.join(DATA, "sunoil"); os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "comtrade_sunoil_imports.json")
    old = json.load(open(path)) if os.path.exists(path) else {"rows": [], "log": {}}
    now = dt.date.today()
    have = {(r["reporter_code"], r["period"]) for r in old["rows"]}
    periods = [f"{y}{m:02d}" for y in range(now.year - 2, now.year + 1) for m in range(1, 13) if dt.date(y, m, 1) <= now]
    recent = set(periods[-5:])
    rows = [r for r in old["rows"] if r["period"] not in recent]
    log = dict(old.get("log", {}))
    for rep in (699, 792, 818):  # China (156) stopped monthly reporting after 2024
        for per in periods:
            if (rep, per) in have and per not in recent:
                continue
            url = (f"https://comtradeapi.un.org/public/v1/preview/C/M/HS?reporterCode={rep}&flowCode=M&cmdCode=151211,151219"
                   f"&partnerCode=0,643,804,32&period={per}")
            for attempt in range(3):
                try:
                    r = requests.get(url, headers=UA, timeout=90)
                    if r.status_code == 429:
                        time.sleep(20 * (attempt + 1)); continue
                    data = (r.json().get("data") or []) if r.status_code == 200 else []
                    log[f"{rep}-{per}"] = [r.status_code, len(data)]
                    for x in data:
                        if x.get("partner2Code") not in (0, None) or x.get("motCode") not in (0, None) or x.get("customsCode") not in ("C00", None):
                            continue
                        rows.append({"reporter_code": rep, "period": str(x.get("period")), "cmd": str(x.get("cmdCode")), "partner_code": x.get("partnerCode"),
                                     "net_kg": x.get("netWgt"), "value_usd": x.get("primaryValue")})
                    break
                except Exception as e:
                    log[f"{rep}-{per}"] = ["error", str(e)[:200]]; break
            time.sleep(3)
    with open(path, "w") as fh:
        json.dump({"fetched": now.isoformat(), "log": log, "rows": rows}, fh)

def probe_sun_lineups():
    """One-off: which Black Sea / Baltic / Danube port pages are reachable and show vessel lists."""
    d = os.path.join(DATA, "sunoil"); os.makedirs(d, exist_ok=True)
    urls = ["https://www.ampnovo.ru/", "http://www.ampnovo.ru/", "https://ampnovo.ru/ships", "https://www.pasp.ru/", "https://pasp.ru/",
            "https://www.azovseaports.ru/", "https://ampazov.ru/", "https://www.mapm.ru/", "https://www.portofconstantza.com/",
            "https://www.uspa.gov.ua/", "https://izmail.uspa.gov.ua/", "https://reni.uspa.gov.ua/", "https://www.izmailport.com.ua/",
            "https://mcx.gov.ru/press-service/news/", "https://aemcx.ru/", "https://spikebrokers.com/", "https://www.apk-inform.com/en",
            "https://seaofindia.com/", "https://www.seaofindia.com/import-export-data/"]
    out = {}
    for u in urls:
        try:
            r = requests.get(u, headers=UA, timeout=25)
            t = r.text
            links = re.findall(r'href="([^"]+)"[^>]*>([^<]{0,80})', t)
            keep = [(h, x.strip()) for h, x in links if re.search(r"(?i)суд|vessel|ship|nave|line|судн|розстанов|расстанов|import|export|пошлин|duty|статист", h + " " + x)]
            out[u] = {"status": r.status_code, "len": len(t), "title": (re.search(r"<title>(.*?)</title>", t, re.S) or [None, ""])[1][:120], "links": keep[:40]}
        except Exception as e:
            out[u] = {"status": "error", "err": str(e)[:200]}
    with open(os.path.join(d, "probe_lineups.json"), "w") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=1)

EC_APIS = ("https://api.tech.ec.europa.eu/agrifood/api", "https://ec.europa.eu/agrifood/api")
EC_API = EC_APIS[0]
VEGOIL_CN8 = {"15121191": "sun_crude", "15121199": "sun_crude_other", "15121910": "sun_refined_ind", "15121990": "sun_refined",
              "15111090": "palm_crude", "15119019": "palm_refined_solid", "15119099": "palm_refined_liquid",
              "15071090": "soy_crude", "15079090": "soy_refined", "15141190": "rape_crude", "15141990": "rape_refined"}

def ec_taxud_vegoil():
    """EU weekly customs surveillance (TAXUD) imports of vegetable oils by CN8 code, member state and origin, from the
    European Commission agri-food data portal API (official, about one week behind). Raw rows saved; parsed by the build."""
    d = os.path.join(DATA, "official"); os.makedirs(d, exist_ok=True)
    out = {"fetched": dt.datetime.utcnow().isoformat(), "log": {}, "rows": []}
    now = dt.date.today()
    for yr in (now.year - 2, now.year - 1, now.year):
        params = [("cn8ProductCodes", c) for c in VEGOIL_CN8] + [("marketingYears", str(yr))]
        try:
            for base in EC_APIS:
                r = requests.get(base + "/taxud/weeklyData/import", params=params, headers=UA, timeout=180)
                if r.status_code == 200:
                    break
            out["log"][str(yr)] = [r.status_code, r.text[:300] if r.status_code != 200 else ""]
            if r.status_code == 200:
                js = r.json()
                out["rows"] += js if isinstance(js, list) else js.get("data", [])
        except Exception as e:
            out["log"][str(yr)] = ["error", str(e)[:200]]
        time.sleep(2)
    if not out["rows"]:
        for path in ("/taxud/weeklyData/import/cn8ProductCodes", "/taxud/weeklyData/import/products", "/taxud/weeklyData/sectors"):
            try:
                r = requests.get(EC_API + path, headers=UA, timeout=60)
                out["log"][path] = [r.status_code, r.text[:3000]]
            except Exception as e:
                out["log"][path] = ["error", str(e)[:200]]
    with open(os.path.join(d, "ec_taxud_vegoil_imports.json"), "w") as fh:
        json.dump(out, fh)
    if not out["rows"]:
        raise ValueError("taxud: no rows " + json.dumps(out["log"])[:300])

def ec_oilseed_prices():
    """EU weekly oilseed, meal and vegetable oil prices reported by member states (European Commission agri-food data portal)."""
    d = os.path.join(DATA, "official"); os.makedirs(d, exist_ok=True)
    out = {"fetched": dt.datetime.utcnow().isoformat(), "log": {}}
    for path in ("/oilseeds/products", "/oilseeds/productTypes", "/oilseeds/markets", "/oilseeds/marketStages"):
        try:
            r = requests.get(EC_API + path, headers=UA, timeout=60); out[path] = r.json() if r.status_code == 200 else r.text[:500]
        except Exception as e:
            out[path] = str(e)[:200]
    begin = (dt.date.today() - dt.timedelta(days=800)).strftime("%d/%m/%Y")
    try:
        for base in EC_APIS:
            r = requests.get(base + "/oilseeds/prices", params={"beginDate": begin}, headers=UA, timeout=180)
            if r.status_code == 200:
                break
        out["log"]["prices"] = r.status_code
        out["prices"] = r.json() if r.status_code == 200 else r.text[:500]
    except Exception as e:
        out["log"]["prices"] = str(e)[:200]
    with open(os.path.join(d, "ec_oilseed_prices.json"), "w") as fh:
        json.dump(out, fh)

def usda_psd_oils():
    """USDA FAS PSD (official supply and demand, updated on WASDE day): vegetable oils and oilseeds for key countries, from the public CSV download."""
    import zipfile, io, csv
    d = os.path.join(DATA, "official"); os.makedirs(d, exist_ok=True)
    r = requests.get("https://apps.fas.usda.gov/psdonline/downloads/psd_oilseeds_csv.zip", headers=UA, timeout=180)
    r.raise_for_status()
    z = zipfile.ZipFile(io.BytesIO(r.content))
    name = [n for n in z.namelist() if n.lower().endswith(".csv")][0]
    rows = list(csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig")))
    keep_c = ("Oil, Sunflowerseed", "Oil, Palm", "Oil, Soybean", "Oil, Rapeseed", "Oilseed, Sunflowerseed", "Oilseed, Soybean", "Meal, Sunflowerseed")
    keep_k = ("Ukraine", "Russia", "European Union", "India", "Turkey", "China", "World", "Argentina", "Indonesia", "Malaysia", "United States", "Brazil", "Kazakhstan")
    now = dt.date.today().year
    out = [r_ for r_ in rows if r_.get("Commodity_Description") in keep_c and r_.get("Country_Name") in keep_k and int(r_.get("Market_Year") or 0) >= now - 6]
    with open(os.path.join(d, "usda_psd_oils.csv"), "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=list(out[0].keys())); w.writeheader(); w.writerows(out)

def nass_fats_oils():
    """USDA NASS Fats & Oils monthly (official US crush, oil production, stocks, incl. canola and sunflower): latest releases as text."""
    d = os.path.join(DATA, "official", "nass"); os.makedirs(d, exist_ok=True)
    today = dt.date.today(); got = 0
    for k in range(0, 4):
        y, m = today.year, today.month - k
        while m < 1: m += 12; y -= 1
        fn = f"cafo{m:02d}{y % 100:02d}.txt"
        if os.path.exists(os.path.join(d, fn)):
            got += 1; continue
        try:
            r = requests.get("https://release.nass.usda.gov/reports/" + fn, headers=UA, timeout=60)
            if r.status_code == 200 and "Crushings" in r.text:
                open(os.path.join(d, fn), "w").write(r.text); got += 1
        except Exception:
            pass
    if not got:
        raise ValueError("NASS fats & oils: nothing fetched")

def eia_biofuel_feedstock():
    """EIA monthly biofuel feedstock consumption (soybean oil, canola, corn oil, yellow grease/UCO, tallow ...), official, from the dnav XLS."""
    d = os.path.join(DATA, "official"); os.makedirs(d, exist_ok=True)
    for u in ("https://www.eia.gov/dnav/pet/xls/PET_PNP_FEEDBIOFUEL_DCU_NUS_M.xls", "https://www.eia.gov/biofuels/update/table2.xlsx"):
        r = requests.get(u, headers=UA, timeout=90)
        if r.status_code == 200 and len(r.content) > 5000:
            open(os.path.join(d, os.path.basename(u)), "wb").write(r.content)
            return
    raise ValueError("EIA feedstock: no file")

def probe_pfl_bursa():
    """One-off: find the latest public PFL RIN recap PDF and Bursa/Bernama palm settlement pages."""
    d = os.path.join(DATA, "probe"); os.makedirs(d, exist_ok=True)
    out = {}
    today = dt.date.today()
    for k in range(0, 21):
        day = today - dt.timedelta(days=k)
        u = f"https://pflpetroleum.com/reports/wp-content/uploads/{day:%Y}/{day:%m}/PFL_RIN_RECAP_V6_{day.year}_{day.month}_{day.day}.pdf"
        try:
            r = requests.get(u, headers=UA, timeout=30)
            out[u] = [r.status_code, len(r.content), r.headers.get("content-type", "")]
            if r.status_code == 200 and r.content[:4] == b"%PDF":
                open(os.path.join(d, "pfl_latest.pdf"), "wb").write(r.content)
                import pdfplumber, io
                with pdfplumber.open(io.BytesIO(r.content)) as pdf:
                    txt = "\n".join((p.extract_text() or "") for p in pdf.pages[:3])
                open(os.path.join(d, "pfl_latest.txt"), "w").write(u + "\n" + txt)
                break
        except Exception as e:
            out[u] = ["error", str(e)[:150]]
    try:
        from curl_cffi import requests as creq
    except Exception:
        creq = None
    for u in ["https://www.bursamalaysia.com/market_information/market_data/derivatives",
              "https://www.bursamalaysia.com/trade/our_products_services/derivatives/commodity_derivatives/crude_palm_oil_futures",
              "https://www.bursamalaysia.com/market_information/equities_prices?",
              "https://www.bernama.com/en/business/", "https://www.bernama.com/en/market/",
              "https://www.bernama.com/en/search.php?terms=CPO%20futures",
              "https://www.theedgemalaysia.com/categories/commodities"]:
        for lib, getter in (("requests", requests.get), ("curl_cffi", (lambda url, **kw: creq.get(url, impersonate="chrome", **kw)) if creq else None)):
            if getter is None: continue
            try:
                r = getter(u, headers=UA if lib == "requests" else None, timeout=30)
                t = r.text
                links = re.findall(r'href="([^"]+)"[^>]*>([^<]{0,90})', t)
                keep = [(h, x.strip()) for h, x in links if re.search(r"(?i)cpo|palm|settle|fcpo|derivativ", h + " " + x)]
                out[lib + " " + u] = {"status": r.status_code, "len": len(t), "links": keep[:40], "snip": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))[:600]}
            except Exception as e:
                out[lib + " " + u] = {"err": str(e)[:150]}
    json.dump(out, open(os.path.join(d, "probe_pfl_bursa.json"), "w"), indent=1)

MONTHS_EN = {m: i for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"], 1)}

def pfl_rin_recap():
    """PFL Petroleum's public weekly RIN recap (Mondays): daily D4 and D6 RIN closes, LCFS credits and Argo ethanol for the prior week.
    Appends to data/rins/pfl_daily.csv (date, d4, d6, lcfs, ethanol, source)."""
    import csv
    d = os.path.join(DATA, "rins"); os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "pfl_daily.csv")
    have = {}
    if os.path.exists(path):
        for r in csv.DictReader(open(path)): have[r["date"]] = r
    today = dt.date.today(); got = 0
    for k in range(0, 22):
        day = today - dt.timedelta(days=k)
        u = f"https://pflpetroleum.com/reports/wp-content/uploads/{day:%Y}/{day:%m}/PFL_RIN_RECAP_V6_{day.year}_{day.month}_{day.day}.pdf"
        try:
            r = requests.get(u, headers=UA, timeout=30)
        except Exception:
            continue
        if r.status_code != 200 or r.content[:4] != b"%PDF":
            continue
        try:
            rows, txt = _pfl_parse(r.content)
        except Exception:
            continue
        for k_, rec in rows.items():
            have[k_] = {"date": k_, "d4": rec.get("d4", ""), "d6": rec.get("d6", ""), "lcfs": rec.get("lcfs", ""), "ethanol": rec.get("ethanol", ""), "source": u}
            got += 1
    if have:
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["date", "d4", "d6", "lcfs", "ethanol", "source"]); w.writeheader()
            for k_ in sorted(have): w.writerow(have[k_])
    if not got:
        raise ValueError("PFL: no recap parsed")

PFL_PATS = (("d4", r"D4 RINs? (?:closed|settled|finished|ended)[^$.]{0,60}?\$([\d.]+)"), ("d6", r"D6 RINs? (?:closed|settled|finished|ended)[^$.]{0,60}?\$([\d.]+)"),
            ("lcfs", r"LCFS credits in California (?:closed|settled|finished|ended)[^$.]{0,60}?\$([\d.]+)"), ("ethanol", r"Ethanol at Argo (?:closed|settled|finished|ended)[^$.]{0,60}?\$([\d.]+)"))

FRAC = {"½": 0.5, "1/2": 0.5, "¼": 0.25, "1/4": 0.25, "¾": 0.75, "3/4": 0.75}
_PX = re.compile(r"\$\s?(?P<d>\d+(?:\.\d+)?)(?:\s+and\s+(?P<fd>½|¼|¾|1/2|1/4|3/4)(?:\s+of\s+a)?)?\s*(?:cents?\s+)?per RIN"
                 r"|(?<![\$\d.])(?P<c>\d+(?:\.\d+)?)(?:\s+and\s+(?P<fc>½|¼|¾|1/2|1/4|3/4)(?:\s+of\s+a)?)?\s+cents?\s+per RIN", re.I)

def _pfl_rin_price(seg):
    """The closing price in one D4 or D6 clause: '$1.90 per RIN', '$0.93 cents per RIN', '$1.01 and ½ cents per RIN',
    '81 cents per RIN', '81 and ½ of a cent per RIN'. An intraday high or low quoted first is skipped in favour of the
    price followed by the day's change."""
    found = []
    for m in _PX.finditer(seg):
        if m.group("d") is not None:
            v = float(m.group("d")) + FRAC.get(m.group("fd") or "", 0) / 100
        else:
            v = (float(m.group("c")) + FRAC.get(m.group("fc") or "", 0)) / 100
        tail = seg[m.end():m.end() + 25].lower()
        found.append((v, bool(re.match(r"\s*[,.]?\s*(up|down|no change|flat|unchanged|even|$)", tail))))
    for v, ok in found:
        if ok:
            return round(v, 4)
    # PDF text can lose the space after a price ("$2.39also up 12 cents per RIN"): a dollar figure beats a bare cents change
    md = re.search(r"\$\s?(\d+\.\d+)(?:\s+and\s+(½|¼|¾|1/2|1/4|3/4))?", seg)
    if md:
        return round(float(md.group(1)) + FRAC.get(md.group(2) or "", 0) / 100, 4)
    return round(found[0][0], 4) if found else None

def _pfl_parse_text(txt):
    """Daily closes from the text of one PFL RIN recap: {date: {d4, d6, lcfs, ethanol}}."""
    m = re.search(r"(January|February|March|April|May|June|July|August|September|October|November|December) (\d{1,2}),? (?:\d{4},? )?(?:to|-|–|through) (?:(January|February|March|April|May|June|July|August|September|October|November|December) )?(\d{1,2}),? (\d{4})", txt, re.I)
    if not m:
        return {}
    y = int(m.group(5)); mo = lambda s_: MONTHS_EN[s_[0].upper() + s_[1:].lower()]
    start = dt.date(y, mo(m.group(1)), int(m.group(2)))
    end_m = mo(m.group(3)) if m.group(3) else mo(m.group(1))
    if start > dt.date(y, end_m, int(m.group(4))):
        start = start.replace(year=y - 1)
    days = {"Monday": 0, "Tuesday": 1, "Wednesday": 2, "Thursday": 3, "Friday": 4}
    cur, vals = None, {}
    for p in re.split(r"(?<=[.])\s+(?=[A-Z])", txt[m.end():]):
        wd = re.search(r"\b(Monday|Tuesday|Wednesday|Thursday|Friday) of (?:last|the) week", p) or re.search(r"\b[Oo]n (?:a |an )?(?:\w+ )?(Monday|Tuesday|Wednesday|Thursday|Friday)\b", p)
        if wd: cur = wd.group(1)
        if cur is None: continue
        rec = vals.setdefault(cur, {})
        for key, lab in (("d4", "D4"), ("d6", "D6")):
            mm = re.search(lab + r"\s*RINs?\s*(?:closed|settled|finished|ended)", p, re.I)
            if mm and key not in rec:
                seg = p[mm.end():]
                cut = re.search(r"(?:D4|D6)\s*RIN|LCFS|Ethanol at Argo", seg, re.I)
                v = _pfl_rin_price(seg[:cut.start()] if cut else seg)
                if v is not None and 0.05 < v < 5: rec[key] = v
        for key, pat in PFL_PATS[2:]:
            mm = re.search(pat, p, re.I)
            if mm and key not in rec:
                try: rec[key] = float(mm.group(1).rstrip("."))
                except ValueError: pass
    out = {}
    for wd, rec in vals.items():
        if rec.get("d4") or rec.get("d6"):
            out[(start + dt.timedelta(days=days[wd])).isoformat()] = rec
    return out

def _pfl_parse(content):
    """Daily closes from one PFL RIN recap PDF, plus the extracted text."""
    import pdfplumber, io
    with pdfplumber.open(io.BytesIO(content)) as pdf:
        txt = " ".join((p.extract_text() or "") for p in pdf.pages[:3])
    txt = re.sub(r"\s+", " ", txt)
    return _pfl_parse_text(txt), txt

def pfl_rin_backfill(since="2024-01-01", max_pdfs=220):
    """One-off history for data/rins/pfl_daily.csv: lists PFL's RIN recap PDFs (WordPress media search, then a Monday/Tuesday
    URL scan from `since`), parses each one not yet used, and records progress in data/rins/pfl_backfill.json.
    Recaps whose text gave no D4 or D6 close are saved under data/rins/pfl_text/ to fix the parser."""
    import csv
    d = os.path.join(DATA, "rins"); os.makedirs(os.path.join(d, "pfl_text"), exist_ok=True)
    path, sp = os.path.join(d, "pfl_daily.csv"), os.path.join(d, "pfl_backfill.json")
    stt = json.load(open(sp)) if os.path.exists(sp) else {"tried": [], "done": False}
    tried = set(stt.get("tried", []))
    have = {}
    if os.path.exists(path):
        for r in csv.DictReader(open(path)): have[r["date"]] = r
    used = {r.get("source") for r in have.values()}
    urls = set()
    try:
        for page in range(1, 15):
            r = requests.get("https://pflpetroleum.com/reports/wp-json/wp/v2/media", params={"search": "RIN_RECAP", "per_page": 100, "page": page, "_fields": "source_url,date"}, headers=UA, timeout=40)
            if r.status_code != 200: break
            js = r.json()
            if not js: break
            urls.update(x["source_url"] for x in js if str(x.get("source_url", "")).lower().endswith(".pdf"))
            if len(js) < 100: break
        stt["wp_api"] = len(urls)
    except Exception as e:
        stt["wp_api_error"] = str(e)[:200]
    day = dt.date.fromisoformat(since)
    while day <= dt.date.today():
        if day.weekday() in (0, 1):
            urls.add(f"https://pflpetroleum.com/reports/wp-content/uploads/{day:%Y}/{day:%m}/PFL_RIN_RECAP_V6_{day.year}_{day.month}_{day.day}.pdf")
        day += dt.timedelta(days=1)
    todo = sorted(u for u in urls if u not in used and u not in tried)
    n = got = 0
    for u in todo[:max_pdfs]:
        tried.add(u); n += 1
        try:
            r = requests.get(u, headers=UA, timeout=30)
        except Exception:
            continue
        if r.status_code != 200 or r.content[:4] != b"%PDF":
            continue
        try:
            rows, txt = _pfl_parse(r.content)
        except Exception:
            continue
        if not rows:
            open(os.path.join(d, "pfl_text", os.path.basename(u)[:-4] + ".txt"), "w").write(u + "\n" + txt[:20000])
        for k_, rec in rows.items():
            if k_ in have and have[k_].get("d4"):
                continue
            have[k_] = {"date": k_, "d4": rec.get("d4", ""), "d6": rec.get("d6", ""), "lcfs": rec.get("lcfs", ""), "ethanol": rec.get("ethanol", ""), "source": u}
            got += 1
    if have:
        with open(path, "w", newline="") as fh:
            w = csv.DictWriter(fh, fieldnames=["date", "d4", "d6", "lcfs", "ethanol", "source"]); w.writeheader()
            for k_ in sorted(have): w.writerow(have[k_])
    stt.update({"tried": sorted(tried), "done": len(todo) <= max_pdfs, "last_run": dt.datetime.utcnow().isoformat(timespec="seconds") + "Z",
                "rows": len(have), "earliest": min(have) if have else None, "added_last_run": got, "fetched_last_run": n})
    json.dump(stt, open(sp, "w"), indent=0)
    return {"added": got, "fetched": n, "rows": len(have), "earliest": stt["earliest"], "done": stt["done"]}

def pfl_reparse(since="2026-01-01"):
    """Download again every PFL recap behind rows dated from `since`, parse it with the current parser and overwrite those rows."""
    import csv
    d = os.path.join(DATA, "rins"); path = os.path.join(d, "pfl_daily.csv"); os.makedirs(os.path.join(d, "pfl_text"), exist_ok=True)
    have = {r["date"]: r for r in csv.DictReader(open(path))}
    urls = sorted({r["source"] for r in have.values() if r["date"] >= since and r.get("source")})
    n = changed = 0
    for u in urls:
        try:
            r = requests.get(u, headers=UA, timeout=30)
            if r.status_code != 200 or r.content[:4] != b"%PDF": continue
            rows, txt = _pfl_parse(r.content)
        except Exception:
            continue
        n += 1
        open(os.path.join(d, "pfl_text", os.path.basename(u)[:-4] + ".txt"), "w").write(u + "\n" + txt[:20000])
        for k_, rec in rows.items():
            new = {"date": k_, "d4": rec.get("d4", ""), "d6": rec.get("d6", ""), "lcfs": rec.get("lcfs", ""), "ethanol": rec.get("ethanol", ""), "source": u}
            old = have.get(k_)
            if not old or any(str(old.get(f, "")) != str(new[f]) for f in ("d4", "d6")): changed += 1
            have[k_] = new
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "d4", "d6", "lcfs", "ethanol", "source"]); w.writeheader()
        for k_ in sorted(have): w.writerow({f: have[k_].get(f, "") for f in ["date", "d4", "d6", "lcfs", "ethanol", "source"]})
    return {"recaps": n, "of": len(urls), "rows_changed": changed, "rows": len(have)}

def bernama_cpo_curve():
    """Bursa Malaysia CPO futures settlements by contract month, parsed from Bernama's daily 'CPO Futures End ...' close articles.
    Appends to data/palm/fcpo_curve.csv (date, contract YYYY-MM, settle, change, url)."""
    import csv
    d = os.path.join(DATA, "palm"); os.makedirs(d, exist_ok=True)
    path = os.path.join(d, "fcpo_curve.csv")
    rows = {}
    if os.path.exists(path):
        for r in csv.DictReader(open(path)): rows[(r["date"], r["contract"])] = r
    seen_urls = {r["url"] for r in rows.values()}
    r = requests.get("https://www.bernama.com/en/search.php?terms=CPO%20futures", headers=UA, timeout=40)
    links = re.findall(r'href="(https://www\.bernama\.com/en/market/news\.php\?id=\d+)"[^>]*>([^<]{0,120})', r.text)
    links = [(u, t) for u, t in links if re.search(r"(?i)^CPO Futures (End|Close|Finish|Settle)", t.strip())]
    for u, t in links[:15]:
        if u in seen_urls: continue
        try:
            a = requests.get(u, headers=UA, timeout=40).text
        except Exception:
            continue
        txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", a))
        dm = re.search(r"(\d{2})/(\d{2})/(\d{4}) \d{2}:\d{2}", txt)
        if not dm: continue
        date = f"{dm.group(3)}-{dm.group(2)}-{dm.group(1)}"
        i0 = txt.find("At the close"); seg = txt[i0:i0 + 1500] if i0 >= 0 else txt
        seg = seg.split("Trading volume")[0]
        for part in re.split(r"\.\s|;\s|,\s(?:and|while)\s|\swhile\s", seg):
            ms = re.findall(r"(January|February|March|April|May|June|July|August|September|October|November|December) (20\d{2})", part)
            ps = [float(p_.replace(",", "")) for p_ in re.findall(r"RM([\d,]{5,})\s*(?:per tonne|a tonne)?", part)]
            ps = [p_ for p_ in ps if p_ > 1000]
            if not ms or not ps: continue
            pairs = list(zip(ms, ps)) if len(ms) == len(ps) else ([(ms[-1], ps[-1])] if len(ms) == 1 else [])
            for (mon, yr), settle in pairs:
                con = f"{yr}-{MONTHS_EN[mon]:02d}"
                rows[(date, con)] = {"date": date, "contract": con, "settle": settle, "change": "", "url": u}
        time.sleep(1)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["date", "contract", "settle", "change", "url"]); w.writeheader()
        for k_ in sorted(rows): w.writerow(rows[k_])
    if not rows:
        raise ValueError("bernama: no curve parsed")

NABSA = "https://www.nabsa.com.ar/assets/"

def _num_es(x):
    x = (x or "").strip().replace(".", "").replace(",", ".")
    try:
        return float(x)
    except ValueError:
        return None

COUNTRIES = ["UNITED ARAB EMIRATES", "KOREA (REPUBLIC OF SOUTH KOREA)", "SOUTH KOREA", "KOREA", "DOMINICAN REPUBLIC", "SAUDI ARABIA", "SOUTH AFRICA",
    "UNITED KINGDOM", "UNITED STATES", "U.S.A.", "USA", "NEW ZEALAND", "SRI LANKA", "COSTA RICA", "EL SALVADOR", "PUERTO RICO", "IVORY COAST",
    "CAPE VERDE", "TRINIDAD AND TOBAGO", "PAPUA NEW GUINEA", "NETHERLANDS ANTILLES", "CZECH REPUBLIC", "HONG KONG", "SIERRA LEONE",
    "NOT AVAILABLE", "TO ORDERS", "OPTIONAL", "PERSIAN GULF", "RUSSIAN FEDERATION", "RED SEA", "WEST AFRICA", "EAST AFRICA", "CARIBBEAN", "MEDITERRANEAN", "CONTINENT", "FAR EAST", "INDIA", "CHINA", "PERU", "MOROCCO", "ALGERIA", "EGYPT", "BANGLADESH", "PAKISTAN", "MOZAMBIQUE",
    "MEXICO", "MADAGASCAR", "GUATEMALA", "TOGO", "SPAIN", "VENEZUELA", "COLOMBIA", "ECUADOR", "CHILE", "BOLIVIA", "PARAGUAY", "URUGUAY", "BRAZIL",
    "HONDURAS", "NICARAGUA", "PANAMA", "CUBA", "JAMAICA", "HAITI", "NETHERLANDS", "HOLLAND", "BELGIUM", "GERMANY", "FRANCE", "ITALY", "PORTUGAL",
    "POLAND", "DENMARK", "NORWAY", "SWEDEN", "FINLAND", "IRELAND", "GREECE", "TURKEY", "ISRAEL", "LEBANON", "SYRIA", "JORDAN", "IRAQ", "IRAN",
    "KUWAIT", "QATAR", "OMAN", "YEMEN", "BAHRAIN", "LIBYA", "TUNISIA", "SUDAN", "KENYA", "TANZANIA", "ANGOLA", "NIGERIA", "GHANA", "SENEGAL",
    "CAMEROON", "BENIN", "GUINEA", "LIBERIA", "MAURITANIA", "MAURITIUS", "DJIBOUTI", "ETHIOPIA", "SOMALIA", "VIETNAM", "THAILAND", "MALAYSIA",
    "INDONESIA", "PHILIPPINES", "JAPAN", "TAIWAN", "SINGAPORE", "MYANMAR", "CAMBODIA", "NEPAL", "AUSTRALIA", "CANADA", "RUSSIA", "UKRAINE",
    "GEORGIA", "ROMANIA", "BULGARIA", "CROATIA", "SLOVENIA", "ALBANIA", "MALTA", "CYPRUS", "ARMENIA", "AZERBAIJAN", "KAZAKHSTAN", "UZBEKISTAN"]
ORIGINS = r"(ARGENTINA|PARAGUAY|BOLIVIA|URUGUAY|BRAZIL)"
CARGOES = ["NEUTRALIZED SOYBEAN OIL", "REFINED SOYBEAN OIL", "SOYBEAN OIL", "SOY ACID OIL", "SOYBEANMEAL", "SOYBEAN MEAL", "SOYBEANS", "SOYBEAN",
           "SUN FLOWER OIL", "SUNFLOWER OIL", "SUN FLOWER MEAL", "SUNFLOWER MEAL", "CORN", "WHEAT", "BARLEY", "SORGHUM", "BIODIESEL", "GLYCERINE",
           "CORN OIL", "VEGETABLE OIL", "SOYA HULL PELLETS", "SUNFLOWER SEED PELLETS", "MALT", "RICE",
           "SOYA BEAN OIL (BLEND)", "SOYBEANOIL REFINED", "SOYA BEAN", "NEUTRAL OIL", "OLEIN", "LECITHIN", "SUN FLOWER PELLETS",
           "SUN FLOWER MEAL PELLETS", "SUNFLOWER PELLETS", "WOOD LOGS", "WOOD PULP", "WOOD CHIPS", "IRON ORE", "CRUDE OIL", "BALANCED FEED",
           "SULPHURIC ACID", "PEANUTS", "PEANUT OIL", "CHICKPEAS", "BEANS"]

def _country(rest):
    """Split 'DESTINATION COORDINATOR CHARTERER' by the longest known country prefix."""
    for c in sorted(COUNTRIES, key=len, reverse=True):
        if rest == c or rest.startswith(c + " "):
            return c, rest[len(c):].strip()
    return None, rest

def _cargo(text):
    for c in sorted(CARGOES, key=len, reverse=True):
        if text == c or text.startswith(c + " "):
            return c, text[len(c):].strip()
    return None, text

def _tons_es(t):
    return _num_es(t.replace(" ", ""))

def parse_nabsa_sailed(text):
    rows, bad = [], []
    for line in text.splitlines():
        m = re.search(r"^(.*?) (SAILED|SAILING) (\d{2}/\d{2}/\d{4}) ([\d .]*\d,\d{2}) (.+?) " + ORIGINS + r" (.+)$", line)
        if not m:
            if " SAILED " in line: bad.append(line[:160])
            continue
        head, _, date, tons, cargo, origin, rest = m.groups()
        dest, tail = _country(rest)
        if not dest: bad.append(line[:160])
        d, mth, y = date.split("/")
        rows.append({"head": head, "date": f"{y}-{mth}-{d}", "tons": _tons_es(tons), "cargo": cargo.strip(), "origin": origin,
                     "destination": dest or "UNPARSED", "rest": tail})
    return rows, bad

def _interleave(a, b, s):
    """True if s is an interleaving of a and b (order kept within each)."""
    if len(a) + len(b) != len(s): return False
    prev = [True] * (len(b) + 1)
    for j in range(1, len(b) + 1): prev[j] = prev[j - 1] and b[j - 1] == s[j - 1]
    for i in range(1, len(a) + 1):
        cur = [prev[0] and a[i - 1] == s[i - 1]] + [False] * len(b)
        for j in range(1, len(b) + 1):
            cur[j] = (prev[j] and a[i - 1] == s[i + j - 1]) or (cur[j - 1] and b[j - 1] == s[i + j - 1])
        prev = cur
    return prev[-1]

ORIGIN_LIST = ["ARGENTINA", "PARAGUAY", "BOLIVIA", "URUGUAY", "BRAZIL"]

def split_dest_origin(rest):
    """rest = 'DEST ORIGIN CHARTERER', where DEST and ORIGIN may be interleaved letter by letter by the PDF text layer."""
    for c in sorted(COUNTRIES, key=len, reverse=True):
        for o in ORIGIN_LIST:
            clean = c + " " + o
            if rest == clean or rest.startswith(clean + " "):
                return c, o, rest[len(clean):].strip()
    toks = rest.split(" ")
    for c in sorted(COUNTRIES, key=len, reverse=True):
        cw = c.split(" ")
        for o in ORIGIN_LIST:
            # the first len(cw)-1 words match exactly, the last word of the country is interleaved with the origin
            if len(toks) < len(cw): continue
            if cw[:-1] != toks[:len(cw) - 1]: continue
            merged = toks[len(cw) - 1]
            if _interleave(cw[-1], o, merged):
                return c, o, " ".join(toks[len(cw):])
    return None, None, rest

def parse_nabsa_lineup(text, issue):
    rows, bad = [], []
    for line in text.splitlines():
        m = re.search(r"^(.*?) (load|disch|discharge) ([\d][\d .,]*?) ([A-Z(].*)$", line)
        if not m:
            continue
        head, op, tons, rest = m.groups()
        if op != "load":
            continue
        cargo, rest2 = _cargo(rest)
        dest, origin, charterer = split_dest_origin(rest2) if cargo else (None, None, rest)
        if not cargo or not dest:
            bad.append(line[:170])
        eta = re.search(r"(ETA(?: REC| CZONE)?|ETB|ETF) (\d{2})/(\d{2})", head)
        rows.append({"head": re.sub(r"( (ETA|ETB|ETF|ETS|AT|REC|CZONE|BERTHED|SHIFTING|ANCHORED|\d{2}/\d{2}))+$", "", head), "tons": _tons_es(tons), "cargo": cargo or "UNPARSED",
                     "destination": dest or "UNPARSED", "origin": origin, "charterer": charterer, "eta": f"{eta.group(2)}/{eta.group(3)}" if eta else None,
                     "eta_kind": eta.group(1) if eta else None, "raw": line[:200] if not (cargo and dest) else ""})
    return rows, bad

def nabsa_reports():
    """Argentine vessel reports from Agencia Maritima Nabsa: sailed vessels (month to date) and line-ups (current + 4 prior issues).
    Rows are archived so monthly totals build up over time. Raw text is kept for checking the parser."""
    import io, pdfplumber
    raw_dir = os.path.join(DATA, "lineups", "raw")
    os.makedirs(raw_dir, exist_ok=True)
    out = {"sailed": [], "lineup": [], "bad": []}
    for kind, base in (("sailed", "vessels_sailed_"), ("lineup", "vessel_")):
        for suffix in ["prior4", "prior3", "prior2", "prior1", "update"]:   # oldest first, so the newest issue wins in the archive
            url = NABSA + base + suffix + ".pdf"
            try:
                r = requests.get(url, headers=UA, timeout=60)
                if r.status_code != 200 or r.content[:4] != b"%PDF":
                    continue
                with pdfplumber.open(io.BytesIO(r.content)) as pdf:
                    text = "\n".join((p.extract_text() or "") for p in pdf.pages)
                with open(os.path.join(raw_dir, f"{kind}_{suffix}.txt"), "w") as fh:
                    fh.write(url + "\n" + text[:300000])
                if suffix == "update":
                    with open(os.path.join(raw_dir, f"{kind}_{suffix}.pdf"), "wb") as fh:
                        fh.write(r.content)
                if kind == "sailed":
                    m = re.search(r"BUENOS AIRES, (\d{1,2})-([A-Za-z]{3})-(\d{2})", text)
                    issue = dt.datetime.strptime(" ".join(m.groups()), "%d %b %y").strftime("%Y-%m-%d") if m else None
                    rows, bad = parse_nabsa_sailed(text)
                else:
                    m = re.search(r"Line Up: ([A-Za-z]+ \d{1,2}, \d{4})", text)
                    issue = dt.datetime.strptime(m.group(1), "%B %d, %Y").strftime("%Y-%m-%d") if m else None
                    rows, bad = parse_nabsa_lineup(text, issue)
                for i, r_ in enumerate(rows):
                    r_["issue"] = issue
                    r_["key"] = "|".join(str(r_.get(k)) for k in ("head", "date", "eta", "cargo", "destination", "tons", "issue" if kind == "lineup" else "x"))
                out[kind] += rows
                out["bad"] += [f"{kind}_{suffix}: {b}" for b in bad[:10]]
            except Exception as e:
                out["bad"].append(f"{kind}_{suffix} error: {str(e)[:120]}")
    return out

def indec_exports():
    """Official Argentine exports by NCM and destination (INDEC monthly files): keeps soy oil, meal, beans, sunflower oil and corn."""
    import io, zipfile
    keep = ("1507", "2304", "1201", "1512", "1005", "1517", "3826")
    for year in (2025, 2026):
        r = requests.get(f"https://comex.indec.gob.ar/files/zips/exports_{year}_M.zip", headers=UA, timeout=120, verify=False)
        r.raise_for_status()
        z = zipfile.ZipFile(io.BytesIO(r.content))
        info = {"members": z.namelist()}
        rows = []
        for name in z.namelist():
            raw = z.read(name)
            txt = raw.decode("latin-1")
            info.setdefault("heads", {})[name] = txt[:600]
            lines = txt.splitlines()
            if not lines: continue
            sep = ";" if lines[0].count(";") >= lines[0].count(",") else ","
            hdr = [h.strip().strip('"') for h in lines[0].split(sep)]
            for ln in lines[1:]:
                cells = [c.strip().strip('"') for c in ln.split(sep)]
                if any(c.replace(".", "").startswith(keep) for c in cells[:6]):
                    rows.append(dict(zip(hdr, cells), _file=name))
        with open(os.path.join(DATA, "lineups", f"indec_exports_{year}.json"), "w") as fh:
            json.dump({"info": info, "rows": rows}, fh)

def indec_country_probe():
    """INDEC's destination codes (Pdes) come from the map layer in its comex web app: properties._id -> name.common."""
    base = "https://comex.indec.gob.ar/"
    r = requests.get(base, headers=UA, timeout=60, verify=False)
    js = re.findall(r'src="([^"]+\.js[^"]*)"', r.text)
    codes = {}
    for j in js:
        u = j if j.startswith("http") else base + j.lstrip("/")
        try:
            t = requests.get(u, headers=UA, timeout=60, verify=False).text
        except Exception:
            continue
        for m in re.finditer(r'"_id":(\d+),"name":\{"common":"([^"]+)"', t):
            codes[m.group(1)] = m.group(2)
    if len(codes) < 50:
        raise ValueError(f"only {len(codes)} country codes found")
    with open(os.path.join(DATA, "lineups", "indec_countries.json"), "w") as fh:
        json.dump(dict(sorted(codes.items())), fh, indent=0, ensure_ascii=False)

def comexstat_exports():
    """Official Brazilian exports by NCM and destination (Comex Stat API), soybean oil crude and refined, monthly."""
    body = {"flow": "export", "monthDetail": True, "period": {"from": "2025-01", "to": "2026-12"},
            "filters": [{"filter": "ncm", "values": ["15071000", "15079011", "15079019"]}],
            "details": ["country", "ncm"], "metrics": ["metricKG", "metricFOB"]}
    last = None
    for attempt in range(4):
        r = requests.post("https://api-comexstat.mdic.gov.br/general?language=en", json=body,
                          headers={**UA, "Content-Type": "application/json"}, timeout=90, verify=False)
        last = r
        if r.status_code == 200:
            with open(os.path.join(DATA, "lineups", "comexstat_soyoil.json"), "w") as fh:
                fh.write(r.text)
            return True
        time.sleep(15)
    raise ValueError(f"comexstat {last.status_code}: {last.text[:150]}")

def lineup_probes():
    """One-off checks of other sources for cross-checking Argentine and Brazilian shipments."""
    res = {}
    try:
        r = requests.get("https://nabsa.info/", headers=UA, timeout=30)
        links = sorted(set(re.findall(r'href="([^"]+)"', r.text)))[:120]
        res["nabsa_info"] = {"status": r.status_code, "links": links, "text": re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))[:3000]}
    except Exception as e:
        res["nabsa_info"] = str(e)[:200]
    body = {"flow": "export", "monthDetail": True, "period": {"from": "2026-01", "to": "2026-12"},
            "filters": [{"filter": "ncm", "values": ["15071000", "15079011"]}],
            "details": ["country", "ncm"], "metrics": ["metricKG", "metricFOB"]}
    for u in ["https://api-comexstat.mdic.gov.br/general?language=en", "https://api-comexstat.mdic.gov.br/general"]:
        try:
            r = requests.post(u, json=body, headers={**UA, "Content-Type": "application/json"}, timeout=60, verify=False)
            res["comexstat " + u] = {"status": r.status_code, "head": r.text[:3000]}
            if r.status_code == 200:
                with open(os.path.join(DATA, "lineups", "comexstat_raw.json"), "w") as fh:
                    fh.write(r.text)
                break
        except Exception as e:
            res["comexstat " + u] = str(e)[:200]
    for u in ["https://comex.indec.gob.ar/", "https://comex.indec.gob.ar/files/zips/exports_2026_M.zip",
              "https://comex.indec.gob.ar/files/zips/exports_2025_M.zip", "https://www.indec.gob.ar/indec/web/Nivel4-Tema-3-2-40"]:
        try:
            r = requests.get(u, headers=UA, timeout=60, verify=False)
            res["indec " + u] = {"status": r.status_code, "type": r.headers.get("content-type"), "len": len(r.content),
                                 "head": (re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", r.text))[:1500] if "text" in (r.headers.get("content-type") or "") else ""),
                                 "links": sorted(set(re.findall(r'href="([^"]*(?:zip|csv|xls)[^"]*)"', r.text)))[:80] if "text" in (r.headers.get("content-type") or "") else []}
        except Exception as e:
            res["indec " + u] = str(e)[:200]
    with open(os.path.join(DATA, "lineups", "probes.json"), "w") as fh:
        json.dump(res, fh, indent=1)

def palm_fob():
    r = requests.get("https://www.zyotwdhon.com/en/palm-oil-daily-prices", headers=UA, timeout=20)
    return parse_palm(r.text)

def parse_palm(html):
    text = re.sub(r"<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text)
    out = {}
    for label in ["Indonesian Crude Palm Oil (CPO)", "Malaysian Crude Palm Oil (CPO)", "RBD Palm Olein", "RBD Palm Stearin", "Palm Fatty Acid Distillate (PFAD)"]:
        m = re.search(re.escape(label) + r"\s*\$?\s*([\d,]+(?:\.\d+)?)", text)
        if m:
            out[label] = float(m.group(1).replace(",", ""))
    return out

def append_csv(path, rows, key="time_utc"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    existing = {}
    if os.path.exists(path):
        with open(path, newline="") as fh:
            for r in csv.DictReader(fh):
                existing[r[key]] = r
    for r in rows:
        existing[r[key]] = {k: ("" if v is None else v) for k, v in r.items()}
    if not existing:
        return
    fields = []
    for r in existing.values():
        for k in r:
            if k not in fields:
                fields.append(k)
    with open(path, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=fields, restval="", extrasaction="ignore")
        w.writeheader()
        for k in sorted(existing):
            w.writerow(existing[k])

def spreads(latest):
    g = lambda s: (latest.get(s) or {}).get("last")
    hf = latest.get("_sina_futures") or {}
    h = lambda k: (hf.get(k) or {}).get("last")
    zl, zm, zs, ho = h("hf_BO") or g("ZL=F"), h("hf_SM") or g("ZM=F"), h("hf_S") or g("ZS=F"), h("hf_HO") or g("HO=F")
    usdmyr = ((latest.get("_sina_fx") or {}).get("fx_susdmyr") or {}).get("last") or g("MYR=X")
    fcpo = h("hf_FCPO")
    palm = (latest.get("_palm_fob") or {}).get("Malaysian Crude Palm Oil (CPO)")
    out = {}
    if zl and zm:
        oil, meal = zl * 11 / 100, zm * 0.022
        out["oilshare_pct"] = round(oil / (oil + meal) * 100, 2)
        if zs:
            out["board_crush_usd_bu"] = round(oil + meal - zs / 100, 3)
    if zl and ho:
        out["boho_usd_gal"] = round(ho - zl / 100 * 7.37, 3)
    if zl and palm:
        out["soy_minus_palm_fob_usd_t"] = round(zl * 22.0462 - palm, 1)
    if usdmyr:
        out["usdmyr"] = usdmyr
    if zl and fcpo and usdmyr:
        out["soy_minus_fcpo_usd_t"] = round(zl * 22.0462 - fcpo / usdmyr, 1)
    out["inputs"] = {"zl": zl, "zm": zm, "zs": zs, "ho": ho, "fcpo": fcpo}
    return out

def comtrade_uco():
    """China exports of HS 151800 (used cooking oil is reported under this code) by partner and month, from the UN Comtrade public preview API (no key)."""
    d = os.path.join(DATA, "uco"); os.makedirs(d, exist_ok=True)
    now = dt.date.today()
    periods = []
    for y in range(now.year - 2, now.year + 1):
        for m in range(1, 13):
            if dt.date(y, m, 1) <= now: periods.append(f"{y}{m:02d}")
    rows, log = [], {}
    for per in periods:
        url = ("https://comtradeapi.un.org/public/v1/preview/C/M/HS?reporterCode=156&flowCode=X&cmdCode=151800"
               f"&period={per}")
        for attempt in range(3):
            try:
                r = requests.get(url, headers=UA, timeout=90)
                if r.status_code == 429:
                    time.sleep(20 * (attempt + 1)); continue
                js = r.json() if r.status_code == 200 else {}
                data = js.get("data") or []
                log[per] = [r.status_code, len(data), (js.get("error") or "") if r.status_code == 200 else r.text[:200]]
                for x in data:
                    rows.append({"period": str(x.get("period")), "partner_code": x.get("partnerCode"), "net_kg": x.get("netWgt"),
                                 "qty": x.get("qty"), "qty_unit_code": x.get("qtyUnitCode"), "fob_usd": x.get("fobvalue") or x.get("primaryValue")})
                break
            except Exception as e:
                log[per] = ["error", str(e)[:200]]
                break
        time.sleep(4)
    with open(os.path.join(d, "comtrade_china_151800.json"), "w") as fh:
        json.dump({"fetched": now.isoformat(), "log": log, "rows": rows}, fh)

def eurostat_uco():
    """EU imports from China of CN 1518 00 (used cooking oil and other modified fats), by EU member state and month, from Eurostat Comext (mirror of China's exports to the EU)."""
    d = os.path.join(DATA, "uco"); os.makedirs(d, exist_ok=True)
    base = "https://ec.europa.eu/eurostat/api/comext/dissemination/statistics/1.0/data/DS-045409"
    out = {}
    for prod in ("151800", "15180095", "15180099", "15180091"):
        for since in ("2024-01", "202401", "2024M1"):
            url = f"{base}?format=JSON&lang=en&freq=M&partner=CN&flow=1&indicators=QUANTITY_IN_100KG&product={prod}&sinceTimePeriod={since}"
            try:
                r = requests.get(url, headers=UA, timeout=120)
                body = r.json() if r.headers.get("content-type", "").startswith("application/json") else r.text[:500]
            except Exception as e:
                r, body = None, str(e)[:300]
            out[prod] = {"status": getattr(r, "status_code", "error"), "since": since, "body": body}
            time.sleep(2)
            if getattr(r, "status_code", 0) == 200: break
    with open(os.path.join(d, "eurostat_eu_imports_from_china_1518.json"), "w") as fh:
        json.dump(out, fh)

def census_uco():
    """US imports of HTS 1518.00.40 (where UCO is entered) and of all HTS 1518.00, by country of origin and month, from the US Census Bureau trade API (no key)."""
    d = os.path.join(DATA, "uco"); os.makedirs(d, exist_ok=True)
    out = {}
    key = os.environ.get("CENSUS_KEY", "").strip()
    if not key:
        with open(os.path.join(d, "census_us_imports_1518.json"), "w") as fh:
            json.dump({"skipped": "no CENSUS_KEY secret set"}, fh)
        return
    variants = [("1518004000", "https://api.census.gov/data/timeseries/intltrade/imports/hs?get=CTY_CODE,CTY_NAME,GEN_VAL_MO,GEN_QY1_MO,UNIT_QY1&I_COMMODITY=1518004000&time=from+2024-01&key=" + key),
                ("1518004000_y", "https://api.census.gov/data/timeseries/intltrade/imports/hs?get=CTY_CODE,CTY_NAME,GEN_VAL_MO,GEN_QY1_MO,UNIT_QY1&I_COMMODITY=1518004000&YEAR=2025&key=" + key),
                ("151800", "https://api.census.gov/data/timeseries/intltrade/imports/hs?get=CTY_CODE,CTY_NAME,GEN_VAL_MO,CON_QY1_MO,UNIT_QY1&I_COMMODITY=151800&time=from+2024-01&key=" + key)]
    for code, url in variants:
        try:
            r = requests.get(url, headers=UA, timeout=120)
            try:
                body = r.json()
            except Exception:
                body = r.text[:800]
            out[code] = {"status": r.status_code, "body": body}
        except Exception as e:
            out[code] = {"status": "error", "body": str(e)[:300]}
        time.sleep(2)
    with open(os.path.join(d, "census_us_imports_1518.json"), "w") as fh:
        json.dump(out, fh)

def comtrade_us_uco():
    """US imports of HS 151800 (UCO is entered under 1518.00.40) by origin and month, from the UN Comtrade public preview API (no key)."""
    d = os.path.join(DATA, "uco"); os.makedirs(d, exist_ok=True)
    now = dt.date.today()
    periods = [f"{y}{m:02d}" for y in range(now.year - 2, now.year + 1) for m in range(1, 13) if dt.date(y, m, 1) <= now]
    rows, log = [], {}
    for per in periods:
        url = f"https://comtradeapi.un.org/public/v1/preview/C/M/HS?reporterCode=842&flowCode=M&cmdCode=151800&period={per}"
        for attempt in range(3):
            try:
                r = requests.get(url, headers=UA, timeout=90)
                if r.status_code == 429:
                    time.sleep(20 * (attempt + 1)); continue
                js = r.json() if r.status_code == 200 else {}
                data = js.get("data") or []
                log[per] = [r.status_code, len(data)]
                for x in data:
                    rows.append({"period": str(x.get("period")), "partner_code": x.get("partnerCode"), "net_kg": x.get("netWgt"),
                                 "qty": x.get("qty"), "qty_unit_code": x.get("qtyUnitCode"), "value_usd": x.get("primaryValue")})
                break
            except Exception as e:
                log[per] = ["error", str(e)[:200]]; break
        time.sleep(4)
    with open(os.path.join(d, "comtrade_us_imports_151800.json"), "w") as fh:
        json.dump({"fetched": now.isoformat(), "log": log, "rows": rows}, fh)

def magyp_lineups():
    """Argentine Agriculture Ministry (SSMA) port reports, independent of NABSA: vessels loaded and announced, next-15-day line-up,
    and the weekly internal port movements PDF; plus its ocean-freight files. Saved raw each run; parsed by the dashboard build."""
    d = os.path.join(DATA, "lineups", "magyp"); os.makedirs(d, exist_ok=True)
    base = "https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/logistica/_archivos/"
    lu = "000022_Posici%C3%B3n%20de%20Buques%20en%20Puertos%20y%20Anunciados%20(Line%20up)/"
    fl = "000010_Fletes%20Internacionales/"
    urls = {
        "cargados.html": base + lu + "000050_Buques%20Anunciados%20y%20Cargados.php",
        "proximos15.html": base + lu + "000052_Buques%20Anunciados,%20Pr%C3%B3ximos%2015%20D%C3%ADas.php",
        "movimientos_actual.pdf": base + lu + "000053_Movimientos%20Portuarios%20Internos%20-%20Actual.pdf",
        "flete_maritimo.xlsx": base + fl + "flete-maritimo.xlsx",
        "flete_semanal.html": base + fl + "000010_Informe%20Semanal%20Actual.php",
        "flete_diario.html": base + fl + "000010_Informe%20Diario%20Maritimo.php",
        "emb_destino.html": "https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/exportaciones/_archivos/000030_Embarques%20-%20Exportaciones%20de%20Granos,%20Aceites%20y%20Subproductos/000030_Por%20Destino.php?accion=imp",
        "emb_puerto.html": "https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/exportaciones/_archivos/000030_Embarques%20-%20Exportaciones%20de%20Granos,%20Aceites%20y%20Subproductos/000030_Por%20Puerto.php?accion=imp",
        "emb_ranking.html": "https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/exportaciones/_archivos/000020_Ranking%20Exportaciones%20por%20Exportador%20de%20Granos%20y%20Subproductos/000001_Ranking_Exportaciones_Actual.php",
        "emb_base.html": "https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/exportaciones/_archivos/000033_Base%20de%20Datos%20de%20Transporte%20y%20Embarque%20de%20Granos/",
        "djve.html": "https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/areas/granos/_archivos/000058_Estad%C3%ADsticas/000020_Compras%20y%20DJVE%20de%20Granos.php?accion=imp",
    }
    log = {}
    for name, url in urls.items():
        try:
            r = requests.get(url, headers=UA, timeout=60)
            log[name] = [r.status_code, len(r.content), r.headers.get("content-type", "")]
            if r.status_code == 200 and len(r.content) > 500:
                with open(os.path.join(d, name), "wb") as fh: fh.write(r.content)
        except Exception as ex:
            log[name] = ["error", str(ex)[:200]]
    log["_fetched"] = dt.datetime.utcnow().isoformat()
    with open(os.path.join(d, "log.json"), "w") as fh: json.dump(log, fh)

INVESTING = {"ICE_GO": (8861, "ICE low sulphur gasoil, front month, USD/t"), "MATIF_RS": (964534, "Euronext (MATIF) rapeseed, front month, EUR/t"),
             # second-month continuations (c2), used for the correlation charts to keep expiry noise out
             "ICE_GO_2": (1184929, "ICE gasoil, 2nd month, USD/t"), "BZ_2": (1184865, "ICE Brent, 2nd month, USD/bbl"),
             "HO_2": (1178044, "NYMEX heating oil, 2nd month, USD/gal"), "ZL_2": (1178329, "CBOT soyoil, 2nd month, c/lb"),
             "ZM_2": (1178332, "CBOT soymeal, 2nd month, USD/st")}
def investing_history(days=420):
    """Daily history for ICE gasoil and MATIF rapeseed (front month) from Investing.com, which Yahoo does not carry."""
    from curl_cffi import requests as cr
    today = dt.date.today()
    failed = []
    for name, (pid, _) in INVESTING.items():
        u = (f"https://api.investing.com/api/financialdata/historical/{pid}?start-date={today - dt.timedelta(days=days):%Y-%m-%d}"
             f"&end-date={today:%Y-%m-%d}&time-frame=Daily&add-missing-rows=false")
        r = cr.get(u, impersonate="chrome", headers={"domain-id": "www"}, timeout=40)
        data = (r.json() or {}).get("data") or [] if r.status_code == 200 else []
        num = lambda x: float(str(x).replace(",", "")) if x not in (None, "", "-") else None
        rows = [{"time_utc": x["rowDateTimestamp"][:10] + " 00:00", "open": num(x.get("last_open")), "high": num(x.get("last_max")),
                 "low": num(x.get("last_min")), "close": num(x.get("last_close")), "volume": x.get("volumeRaw") or 0} for x in data if x.get("rowDateTimestamp")]
        if not rows:
            failed.append(f"{name}: no rows (HTTP {r.status_code})")   # keep going: one blocked series must not stop the rest
            time.sleep(1); continue
        append_csv(os.path.join(DATA, "daily", name + ".csv"), sorted(rows, key=lambda x: x["time_utc"]), key="time_utc")
        time.sleep(1)
    if failed:
        raise ValueError("; ".join(failed))

def probe_second_month():
    """Test Investing.com second-month continuation ids and look for soy/rapeseed ones."""
    d = os.path.join(DATA, "probe2"); os.makedirs(d, exist_ok=True)
    from curl_cffi import requests as cr
    out = {"hist": {}, "pages": {}}
    today = dt.date.today()
    for name, pid in {"LGOc2": 1184929, "LCOc2": 1184865, "HOc2": 1178044, "LGOc1": 1184928}.items():
        u = (f"https://api.investing.com/api/financialdata/historical/{pid}?start-date={today - dt.timedelta(days=40):%Y-%m-%d}"
             f"&end-date={today:%Y-%m-%d}&time-frame=Daily&add-missing-rows=false")
        try:
            r = cr.get(u, impersonate="chrome", headers={"domain-id": "www"}, timeout=40)
            data = (r.json() or {}).get("data") or [] if r.status_code == 200 else []
            out["hist"][name] = {"status": r.status_code, "n": len(data), "last": [(x.get("rowDateTimestamp","")[:10], x.get("last_close")) for x in data[:5]]}
        except Exception as ex:
            out["hist"][name] = {"error": str(ex)[:150]}
        time.sleep(1)
    for slug in ["us-soybean-oil-contracts", "us-soybean-meal-contracts", "rapeseed-futures-contracts", "rapeseed-contracts",
                 "crude-palm-oil-contracts", "palm-oil-contracts"]:
        try:
            r = cr.get("https://www.investing.com/commodities/" + slug, impersonate="chrome", timeout=30)
            ids = []
            for m in re.finditer(r'cid=(\d+)"[^>]*>([^<]*)', r.text):
                t = re.sub(r'\s+|&nbsp;', ' ', m.group(2)).strip()
                if t: ids.append((m.group(1), t))
            out["pages"][slug] = {"status": r.status_code, "ids": ids[:30]}
        except Exception as ex:
            out["pages"][slug] = {"error": str(ex)[:150]}
        time.sleep(1)
    with open(os.path.join(d, "contracts.json"), "w") as fh: json.dump(out, fh, indent=1)

PARANAGUA = "https://www.appaweb.appa.pr.gov.br/appaweb/pesquisa.aspx?WCI=relLineUpRetroativo"
def paranagua_lineup():
    """Paranaguá port line-up (public): every vegetable-oil export vessel, with agency, terminal, tonnes, dates and status.
    The page shows only ~3 days of departures, so each run merges into a running vessel file."""
    from curl_cffi import requests as cr
    r = cr.get(PARANAGUA, impersonate="chrome", timeout=60)
    r.raise_for_status()
    t = r.text
    os.makedirs(os.path.join(DATA, "lineups", "paranagua"), exist_ok=True)
    with open(os.path.join(DATA, "lineups", "paranagua", "raw_latest.html"), "w") as fh: fh.write(t)
    clean = lambda c: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
    rows = []
    parts = re.split(r"<th colspan='\d+'[^>]*>\s*([^<]+?)\s*</th>", t)
    for i in range(1, len(parts) - 1, 2):
        sec, body = parts[i].strip(), parts[i + 1]
        if sec == "LEGENDA": break
        heads = [clean(h) for h in re.findall(r"<th[^>]*>(.*?)</th>", body, flags=re.S)]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", body, flags=re.S):
            cells = [clean(c) for c in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S)]
            if len(cells) != len(heads) or not cells[0].isdigit(): continue
            rec = dict(zip(heads, cells))
            prod = rec.get("Mercadoria", "")
            if not re.search(r"(?i)[óo]leo (de )?(soja|vegetal|girassol|milho|algod|canola|palm)", prod): continue
            q = re.search(r"([\d.]+),(\d+) Tons", rec.get("Previsto", "") or rec.get("Saldo Total", ""))
            rows.append({"section": sec, "prog": rec.get("Programação"), "vessel": rec.get("Embarcação"), "imo": rec.get("IMO"),
                         "berth": rec.get("Berço"), "direction": rec.get("Sentido"), "agency": rec.get("Agência"), "terminal": rec.get("Operador"),
                         "product": prod, "arrival": rec.get("Chegada"), "berthed": rec.get("Atracação"), "etb": rec.get("ETB"), "eta": rec.get("ETA"),
                         "sailed": rec.get("Desatracacao"), "tons": float(q.group(1).replace(".", "") + "." + q.group(2)) if q else None})
    if not rows: raise ValueError("no vegetable-oil rows parsed")
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    d = os.path.join(DATA, "lineups", "paranagua"); os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "latest.json"), "w") as fh: json.dump({"fetched_utc": now, "rows": rows}, fh, indent=1, ensure_ascii=False)
    p = os.path.join(d, "vessels.json")
    hist = json.load(open(p)) if os.path.exists(p) else {}
    for x in rows:
        k = f"{x['prog']}_{x['vessel']}_{x['product']}"
        old = hist.get(k, {"first_seen": now})
        # a vessel can appear twice (two terminals); keep the larger section tonnage and the latest status
        hist[k] = {**old, **{kk: v for kk, v in x.items() if v not in (None, "")}, "last_seen": now}
    with open(p, "w") as fh: json.dump(hist, fh, indent=1, ensure_ascii=False)
    return len(rows)

SANTOS = "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/navios-esperados-carga/"
def santos_lineup():
    """Santos expected-ship list (public): vegetable-oil export vessels with agency, tonnes and terminal.
    (The site's certificate chain is incomplete, so verification is skipped for this public page.)"""
    r = requests.get(SANTOS, headers=UA, timeout=60, verify=False); r.raise_for_status()
    clean = lambda c: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", c)).strip()
    rows = []
    for tb in re.findall(r"<table.*?</table>", r.text, flags=re.S):
        heads = [clean(h).split(" ")[0] for h in re.findall(r"<th[^>]*>(.*?)</th>", tb, flags=re.S)]
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", tb, flags=re.S):
            c = [clean(x) for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S)]
            if len(c) < 15: continue
            rec = dict(zip(heads[1:], c))
            prod = rec.get("Mercadoria", "")
            if not re.search(r"(?i)[óo]leo (de )?(soja|vegetal|girassol|milho|algod|canola|palm)", prod): continue
            rows.append({"vessel": rec.get("Navio"), "imo": rec.get("IMO"), "arrival": rec.get("Cheg/Arrival"), "agency": rec.get("Agência"),
                         "direction": rec.get("Operaç"), "product": prod, "tons": float(rec["Peso"]) if re.fullmatch(r"[\d.]+", rec.get("Peso", "")) else None,
                         "terminal": rec.get("Terminal"), "duv": rec.get("DUV")})
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    d = os.path.join(DATA, "lineups", "santos"); os.makedirs(d, exist_ok=True)
    with open(os.path.join(d, "latest.json"), "w") as fh: json.dump({"fetched_utc": now, "rows": rows}, fh, indent=1, ensure_ascii=False)
    p = os.path.join(d, "vessels.json")
    hist = json.load(open(p)) if os.path.exists(p) else {}
    for x in rows:
        k = f"{x['duv']}_{x['vessel']}_{x['product']}"
        hist[k] = {**hist.get(k, {"first_seen": now}), **x, "last_seen": now}
    with open(p, "w") as fh: json.dump(hist, fh, indent=1, ensure_ascii=False)
    return len(rows)

def comexstat_ports():
    """Brazilian soybean oil exports by port (URF) and destination, monthly (Comex Stat)."""
    body = {"flow": "export", "monthDetail": True, "period": {"from": "2025-01", "to": "2026-12"},
            "filters": [{"filter": "ncm", "values": ["15071000", "15079011", "15079019"]}],
            "details": ["country", "urf"], "metrics": ["metricKG"]}
    for attempt in range(4):
        r = requests.post("https://api-comexstat.mdic.gov.br/general?language=en", json=body,
                          headers={**UA, "Content-Type": "application/json"}, timeout=90, verify=False)
        if r.status_code == 200: break
        time.sleep(20)
    if r.status_code != 200: raise ValueError(f"comexstat urf {r.status_code}: {r.text[:150]}")
    with open(os.path.join(DATA, "lineups", "comexstat_soyoil_ports.json"), "w") as fh: fh.write(r.text)

EMTS_PAGE = "https://www.epa.gov/fuels-registration-reporting-and-compliance-help/spreadsheet-rin-generation-data-renewable-fuel"
def emts_generation(since_year=2024):
    """EPA EMTS monthly RIN generation (generationbreakout CSVs): every file linked on EPA's page from since_year on.
    Saved raw under data/rins/ and combined into data/rins/emts_generation.csv."""
    import pandas as pd
    from curl_cffi import requests as cr
    d = os.path.join(DATA, "rins"); os.makedirs(d, exist_ok=True)
    page = cr.get(EMTS_PAGE, impersonate="chrome", timeout=60).text
    links = sorted(set(re.findall(r'href="([^"]*generationbreakout[^"]*\.csv)"', page)))
    got = []
    for u in links:
        u = u if u.startswith("http") else "https://www.epa.gov" + u
        m = re.search(r"generationbreakout[-_]([A-Za-z]+)(\d{2,4})", u)
        if not m: continue
        y = int(m.group(2)) if len(m.group(2)) == 4 else 2000 + int(m.group(2))
        if y < since_year: continue
        fn_ = os.path.join(d, os.path.basename(u))
        if not os.path.exists(fn_):
            r = cr.get(u, impersonate="chrome", timeout=60)
            if r.status_code != 200: continue
            open(fn_, "wb").write(r.content); time.sleep(0.5)
        got.append(fn_)
    frames = []
    for f in got:
        try:
            x = pd.read_csv(f, encoding="latin-1"); x["file"] = os.path.basename(f); frames.append(x)
        except Exception:
            pass
    if frames:
        pd.concat(frames, ignore_index=True).to_csv(os.path.join(d, "emts_generation.csv"), index=False)
    return len(got)

def probe_brazil():
    """Find public Brazilian port line-ups that list soyoil cargoes vessel by vessel."""
    d = os.path.join(DATA, "probe_br"); os.makedirs(d, exist_ok=True)
    from curl_cffi import requests as cr
    urls = {
        "appa_lineup": "https://www.appaweb.appa.pr.gov.br/appaweb/pesquisa.aspx?WCI=relLineUpRetroativo",
        "appa_lineup2": "https://www.appaweb.appa.pr.gov.br/appaweb/pesquisa.aspx?WCI=relEmitirLineUp",
        "appa_home": "https://www.appaweb.appa.pr.gov.br/appaweb/",
        "pr_lineup_page": "https://www.portosdoparana.pr.gov.br/Operacional/Pagina/Line",
        "pr_site": "https://www.portosdoparana.pr.gov.br/",
        "santos_esperados": "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/navios-esperados-carga/",
        "santos_atracados": "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/atracacoes-programadas/",
        "santos_nav": "https://www.portodesantos.com.br/informacoes-operacionais/operacoes-portuarias/navegacao-e-movimento-de-navios/",
        "portosrs_home": "https://www.portosrs.com.br/site/",
        "portosrs_alt": "https://portosrs.com.br/site/public/index.php/line_up",
        "balanca_main": "https://balanca.economia.gov.br/balanca/pg_principal_bc/principais_resultados.html",
        "balanca_semanal": "https://balanca.economia.gov.br/balanca/pg_principal_bc/principais_resultados.html#semanal",
        "mdic_semanal": "https://www.gov.br/mdic/pt-br/assuntos/comercio-exterior/estatisticas/balanca-comercial-brasileira-semanal",
        "portosrs_lineup": "https://www.portosrs.com.br/site/line_up",
    }
    out = {}
    for k, u in urls.items():
        try:
            r = requests.get(u, headers=UA, timeout=40, verify=False) if k.startswith("santos") else cr.get(u, impersonate="chrome", timeout=40)
            t = r.text
            with open(os.path.join(d, k + ".html"), "w") as fh: fh.write(t)
            txt = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<script.*?</script>|<style.*?</style>", " ", t, flags=re.S)))
            hits = [txt[max(0, m.start() - 200): m.start() + 200] for m in re.finditer(r"(?i)[óo]leo", txt)][:8]
            links = sorted(set(re.findall(r'href="([^"]*(?i:line|navio|esperad|programa|atraca|semana|xls|csv|zip)[^"]*)"', t)))[:60]
            out[k] = {"status": r.status_code, "len": len(t), "oleo_hits": hits, "links": links}
        except Exception as ex:
            out[k] = {"error": str(ex)[:200]}
        time.sleep(1)
    with open(os.path.join(d, "probe.json"), "w") as fh: json.dump(out, fh, indent=1, ensure_ascii=False)

EPA_QLIK_APP = "73b2b6a5-70c6-4820-b3fa-186ac094f10d"

class Qlik:
    """Minimal Qlik Sense engine (JSON-RPC over websocket) client for EPA's public EMTS dashboard."""
    def __init__(self, app=EPA_QLIK_APP, host="edap.epa.gov", prefix="public"):
        import websocket
        s = requests.Session(); s.headers.update(UA)
        r0 = s.get(f"https://{host}/{prefix}/single/?appid={app}&sheet=724a8750-42eb-4cdf-8018-c3f1c3c53779&opt=ctxmenu", timeout=60)
        self.landing = {"status": r0.status_code, "url": r0.url, "cookies": list(s.cookies.get_dict().keys())}
        cookie = "; ".join(f"{k}={v}" for k, v in s.cookies.get_dict().items())
        self.ws = websocket.create_connection(f"wss://{host}/{prefix}/app/{app}", timeout=120,
                                              header=[f"Origin: https://{host}", f"User-Agent: {UA['User-Agent']}"] + ([f"Cookie: {cookie}"] if cookie else []))
        self.i = 0
        self.first = None
        try:
            self.ws.settimeout(5); self.first = json.loads(self.ws.recv())
        except Exception:
            pass
        self.ws.settimeout(120)
    def call(self, handle, method, params=None):
        self.i += 1; mid = self.i
        self.ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "handle": handle, "params": params if params is not None else {}}))
        while True:
            m = json.loads(self.ws.recv())
            if m.get("id") == mid:
                if "error" in m: raise RuntimeError(f"{method}: {m['error']}")
                return m["result"]
    def open(self, app=EPA_QLIK_APP):
        r = self.call(-1, "OpenDoc", [app]); self.doc = r["qReturn"]["qHandle"]; return self.doc

def epa_generation_detail():
    """RIN generation by RIN year, production month, producer type, D code and fuel category, from EPA's public
    EMTS dashboard (the 'RINs Generated Transactions' Generation Summary), via the Qlik engine API.
    Writes data/rins/epa_generation_detail.csv (replaced only when the pull looks complete)."""
    import pandas as pd
    q = Qlik(); doc = q.open()
    dims = ["Generation_RIN_YEAR", "Generation_PRODUCTION_MONTH", "Generation_PRODUCER_TYPE", "Generation_FUEL_CODE", "Generation_FUEL_CATEGORY"]
    hc = {"qInfo": {"qType": "rf-cube"}, "qHyperCubeDef": {
        "qDimensions": [{"qDef": {"qFieldDefs": [f]}, "qNullSuppression": True} for f in dims],
        "qMeasures": [{"qDef": {"qDef": "Sum([Generation_TOTAL_RINS])"}}, {"qDef": {"qDef": "Sum([Generation_TOTAL_VOLUME])"}}],
        "qSuppressZero": False, "qSuppressMissing": True, "qInitialDataFetch": []}}
    h = q.call(doc, "CreateSessionObject", [hc])["qReturn"]["qHandle"]
    L = q.call(h, "GetLayout")["qLayout"]["qHyperCube"]; n = L["qSize"]["qcy"]; w = L["qSize"]["qcx"]
    rows, top, page = [], 0, 1400
    while top < n:
        pg = q.call(h, "GetHyperCubeData", ["/qHyperCubeDef", [{"qTop": top, "qLeft": 0, "qWidth": w, "qHeight": min(page, n - top)}]])
        for r in pg["qDataPages"][0]["qMatrix"]:
            rows.append([c.get("qText") for c in r[:5]] + [r[5].get("qNum"), r[6].get("qNum")])
        top += page
    df = pd.DataFrame(rows, columns=["rin_year", "month", "producer_type", "d_code", "fuel_category", "rins", "gallons"])
    df["rin_year"] = pd.to_numeric(df["rin_year"], errors="coerce"); df["month"] = pd.to_numeric(df["month"], errors="coerce")
    df = df.dropna(subset=["rin_year", "month"])
    df["rin_year"] = df["rin_year"].astype(int); df["month"] = df["month"].astype(int)
    df["d_code"] = "D" + df["d_code"].astype(str).str.extract(r"(\d)")[0]
    df = df[pd.to_numeric(df["rins"], errors="coerce").fillna(0) != 0]
    df = df.sort_values(["rin_year", "month", "d_code", "producer_type", "fuel_category"])
    df["source"] = "EPA EMTS dashboard (Qlik), " + dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d")
    d = os.path.join(DATA, "rins"); os.makedirs(d, exist_ok=True)
    p = os.path.join(d, "epa_generation_detail.csv")
    old = pd.read_csv(p) if os.path.exists(p) else None
    ok = len(df) >= (0.95 * len(old) if old is not None else 1000)
    if ok: df.to_csv(p, index=False)
    lm = df[["rin_year", "month"]].max(axis=0).tolist() if len(df) else None
    last = df.sort_values(["rin_year", "month"]).iloc[-1] if len(df) else None
    meta = {"fetched_utc": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M"), "rows": len(df), "saved": ok,
            "latest": f"{int(last.rin_year)}-{int(last.month):02d}" if last is not None else None,
            "old_rows": None if old is None else len(old)}
    with open(os.path.join(d, "epa_generation_meta.json"), "w") as fh: json.dump(meta, fh, indent=1)
    return meta

def epa_rin_prices():
    """Weekly volume-weighted RIN prices by D code from EPA's public EMTS dashboard (Qlik), all trade types combined."""
    import pandas as pd
    q = Qlik(); doc = q.open()
    hc = {"qInfo": {"qType": "rinpx"}, "qHyperCubeDef": {
        "qDimensions": [{"qDef": {"qFieldDefs": [f]}} for f in ["Price_Transfer Date by week", "Price_FUEL_CD"]],
        "qMeasures": [{"qDef": {"qDef": "Sum([Price_VWA_PRICE]*[Price_TOTAL_RINS])/Sum([Price_TOTAL_RINS])"}}, {"qDef": {"qDef": "Sum([Price_TOTAL_RINS])"}}],
        "qInitialDataFetch": []}}
    h = q.call(doc, "CreateSessionObject", [hc])["qReturn"]["qHandle"]
    n = q.call(h, "GetLayout")["qLayout"]["qHyperCube"]["qSize"]["qcy"]
    rows, top = [], 0
    while top < n:
        pg = q.call(h, "GetHyperCubeData", ["/qHyperCubeDef", [{"qTop": top, "qLeft": 0, "qWidth": 4, "qHeight": 2000}]])
        rows += [[c.get("qText") for c in r[:2]] + [r[2].get("qNum"), r[3].get("qNum")] for r in pg["qDataPages"][0]["qMatrix"]]
        top += 2000
    df = pd.DataFrame(rows, columns=["week", "d_code", "price", "rins"])
    df["week"] = pd.to_datetime(df["week"], format="%m/%d/%Y", errors="coerce")
    df = df.dropna(subset=["week"]).sort_values(["week", "d_code"])
    df["d_code"] = "D" + df["d_code"].astype(str)
    p = os.path.join(DATA, "rins", "epa_rin_prices.csv")
    if len(df) > 500:
        df.to_csv(p, index=False)
    return {"rows": len(df), "latest": str(df["week"].max())[:10] if len(df) else None}

RONI_SEASONS = ["DJF", "JFM", "FMA", "MAM", "AMJ", "MJJ", "JJA", "JAS", "ASO", "SON", "OND", "NDJ"]

def _roni_html_rows(html):
    """Year rows of a CPC ENSO table page: a 4-digit year then up to 12 seasonal values (blank when not yet posted)."""
    out = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", html, re.S | re.I):
        cells = [re.sub(r"<[^>]+>|&nbsp;", " ", c).strip() for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)]
        if len(cells) < 2 or not re.fullmatch(r"(19[5-9]\d|20[0-4]\d)", cells[0]):
            continue
        vals = cells[1:13]
        if not any(re.fullmatch(r"-?\d+(\.\d+)?", v) for v in vals):
            continue
        for i, v in enumerate(vals):
            if re.fullmatch(r"-?\d+(\.\d+)?", v):
                out.append({"season": RONI_SEASONS[i], "year": int(cells[0]), "roni": float(v)})
    return out

def _roni_text_rows(t):
    """Plain-text ENSO index files: 'SEAS YR TOTAL ANOM' (like oni.ascii.txt) or 'YEAR v1 .. v12' grids."""
    out = []
    for l in t.splitlines():
        p = l.split()
        if len(p) in (3, 4) and p[0] in RONI_SEASONS and re.fullmatch(r"\d{4}", p[1]):
            try: out.append({"season": p[0], "year": int(p[1]), "roni": float(p[-1])})
            except ValueError: pass
        elif len(p) == 13 and re.fullmatch(r"(19|20)\d\d", p[0]):
            for i, v in enumerate(p[1:]):
                try:
                    f = float(v)
                    if abs(f) < 9: out.append({"season": RONI_SEASONS[i], "year": int(p[0]), "roni": f})
                except ValueError: pass
    return out

def roni():
    """NOAA CPC Relative Oceanic Nino Index (official ENSO index since 1 Feb 2026), ERSSTv6, plus the v5 table for reference.
    Tries plain-text files first, then parses the CPC table pages. Writes data/climate/roni.csv (season, year, roni)."""
    import pandas as pd
    d = os.path.join(DATA, "climate"); os.makedirs(d, exist_ok=True)
    log, best = [], {}
    txt = ["https://www.cpc.ncep.noaa.gov/data/indices/RONI.ascii.txt"]
    pages = {"v6": "https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso/roni/",
             "v5": "https://www.cpc.ncep.noaa.gov/products/analysis_monitoring/enso/roni/v5/"}
    for u in txt:
        try:
            r = requests.get(u, headers=UA, timeout=40); rows = _roni_text_rows(r.text) if r.ok else []
            log.append({"url": u, "status": r.status_code, "rows": len(rows), "head": r.text[:300]})
            if len(rows) > 500 and "v6" not in best and "psl" not in u: best["v6"] = (u, rows)
            if len(rows) > 500 and "psl" in u: best.setdefault("psl", (u, rows))
        except Exception as e:
            log.append({"url": u, "error": str(e)[:200]})
    for k, u in pages.items():
        try:
            r = requests.get(u, headers=UA, timeout=40); rows = _roni_html_rows(r.text) if r.ok else []
            links = sorted(set(re.findall(r'href="([^"]+\.(?:txt|ascii|data|csv))"', r.text, re.I)))[:20]
            log.append({"url": u, "status": r.status_code, "rows": len(rows), "links": links})
            if len(rows) > 500: best.setdefault(k + "_html", (u, rows))
        except Exception as e:
            log.append({"url": u, "error": str(e)[:200]})
    main = best.get("v6") or best.get("v6_html")  # CPC RONI.ascii.txt has 2 decimals; the HTML table 1. PSL roni.data is monthly, not seasonal: logged only
    res = {"log": log, "sources": {k: (v[0], len(v[1])) for k, v in best.items()}}
    if main:
        df = pd.DataFrame(main[1]).drop_duplicates(["year", "season"], keep="last")
        df.to_csv(os.path.join(d, "roni.csv"), index=False); res["roni_csv"] = {"source": main[0], "rows": len(df)}
    if "v5_html" in best:
        pd.DataFrame(best["v5_html"][1]).drop_duplicates(["year", "season"], keep="last").to_csv(os.path.join(d, "roni_v5.csv"), index=False)
    with open(os.path.join(d, "roni_probe.json"), "w") as f:
        json.dump(res, f, indent=1)
    return res

def palm_hist():
    """One-off/occasional: MPOB monthly supply and demand (production, closing stocks, exports, imports of palm oil) from the
    bepi web_report1 yearly summaries, 2008 onward; full Sina FCPO daily history; FRED/IMF monthly palm oil and MYR/USD for the
    years Sina and MPOB do not cover."""
    import pandas as pd
    from concurrent.futures import ThreadPoolExecutor
    out = {}
    d = os.path.join(DATA, "palm"); os.makedirs(d, exist_ok=True)
    MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    clean = lambda x: re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", x).replace("&nbsp;", " ")).strip()
    def one(y):
        r = requests.get(f"https://bepi.mpob.gov.my/stat/web_report1.php?val={y}84", headers=UA, timeout=(15, 90))
        trs = [[clean(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)] for tr in re.split(r"</tr>", r.text, flags=re.I)]
        hdr = next((row for row in trs if sum(1 for c in row if c[:3] in MON) >= 6), None)
        if not hdr: return y, []
        months = [c for c in hdr if c[:3] in MON]
        start = dt.date(y - 1, 12, 1) if months[0].startswith("Dec") else dt.date(y, MON.index(months[0][:3]) + 1, 1)
        sec, rows = None, {}
        want = {("PRODUCTION", "crude palm oil"): "production", ("CLOSING STOCK", "palm oil"): "stocks",
                ("EXPORT", "palm oil"): "exports", ("IMPORT", "palm oil (cpo+ppo)"): "imports"}
        for row in trs:
            if len(row) == 1 and row[0].isupper(): sec = row[0]; continue
            if not row or not sec: continue
            for (s0, lab), key in want.items():
                if sec.startswith(s0) and row[0].lower() == lab:
                    cells = row[1:1 + len(months)]
                    for i, c in enumerate(cells):
                        c = c.replace(",", "")
                        if re.fullmatch(r"\d+(\.\d+)?", c):
                            mm = start.month - 1 + i
                            rows.setdefault(f"{start.year + mm // 12}-{mm % 12 + 1:02d}", {})[key] = float(c)
        return y, [{"month": k, **v, "report_year": y} for k, v in rows.items()]
    allrows = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for y, rows in ex.map(one, range(2008, dt.date.today().year + 2)):
            allrows += rows; out[f"mpob_{y}"] = len(rows)
    if allrows:
        df = pd.DataFrame(allrows).sort_values(["month", "report_year"]).groupby("month").last().reset_index()
        df.to_csv(os.path.join(d, "mpob_sd_monthly.csv"), index=False); out["mpob_rows"] = len(df)
    try:
        rows = sina_kline("global", "FCPO")
        pd.DataFrame(rows).to_csv(os.path.join(d, "fcpo_sina_full.csv"), index=False)
        out["sina_fcpo"] = {"rows": len(rows), "first": rows[0]["time_utc"] if rows else None}
    except Exception as e:
        out["sina_fcpo"] = {"error": str(e)[:200]}
    for sid in ("PPOILUSDM", "EXMAUS"):
        try:
            r = requests.get(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}", headers=UA, timeout=(15, 60))
            open(os.path.join(d, f"fred_{sid}.csv"), "w").write(r.text); out[sid] = {"status": r.status_code, "lines": r.text.count("\n"), "head": r.text[:80]}
        except Exception as e:
            out[sid] = {"error": str(e)[:200]}
    with open(os.path.join(d, "palm_hist_log.json"), "w") as f: json.dump(out, f, indent=1)
    return out

def palm_prices():
    """One-off: MPOB monthly local-delivered CPO prices (price.mpob.gov.my yearly PDFs) and BNM table VIII.7 (monthly
    PORLA/MPOB local-delivered CPO average), saved as extracted text for parsing."""
    import pdfplumber, io
    d = os.path.join(DATA, "palm", "prices_raw"); os.makedirs(d, exist_ok=True)
    out = {}
    urls = {f"mpob_{y}": f"https://price.mpob.gov.my/pdf/monthly/palm_product/{y}-12-01" for y in range(2013, 2026)}
    urls["mpob_2026"] = "https://price.mpob.gov.my/pdf/monthly/palm_product/2026-11-01"
    urls["bnm_a"] = "https://www.bnm.gov.my/documents/20124/74952/viii_07.pdf"
    urls["bnm_b"] = "https://www.bnm.gov.my/media/zp1g4nwd/viii_07.pdf"
    for k, u in urls.items():
        try:
            r = requests.get(u, headers=UA, timeout=(15, 90))
            info = {"status": r.status_code, "bytes": len(r.content), "ctype": r.headers.get("content-type")}
            if r.ok and r.content[:4] == b"%PDF":
                with pdfplumber.open(io.BytesIO(r.content)) as pdf:
                    txt = "\n".join(f"=== page {i + 1}\n" + (pg.extract_text() or "") for i, pg in enumerate(pdf.pages[:40]))
                open(os.path.join(d, k + ".txt"), "w").write(txt); info["pages"] = txt.count("=== page")
            out[k] = info
        except Exception as e:
            out[k] = {"error": str(e)[:200]}
    with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1)
    return out

def price_hist():
    """One-off: long monthly histories for palm price-driver analysis. Yahoo monthly (max) for soyoil, crude, heating oil,
    ringgit, rupiah, dollar index; World Bank Pink Sheet monthly prices; USDA PSD vegetable-oil balances (palm, soy, rapeseed,
    sunflower) for all countries."""
    import pandas as pd, zipfile, io, csv
    d = os.path.join(DATA, "hist"); os.makedirs(d, exist_ok=True)
    out = {}
    for sym in ["ZL=F", "ZS=F", "ZM=F", "BZ=F", "CL=F", "HO=F", "MYR=X", "IDR=X", "DX-Y.NYB", "INR=X"]:
        try:
            _, rows = yahoo_chart(sym, interval="1mo", rng="max")
            pd.DataFrame(rows).to_csv(os.path.join(d, "yahoo_" + re.sub(r"[^A-Za-z0-9]", "_", sym) + "_monthly.csv"), index=False)
            out[sym] = {"rows": len(rows), "first": rows[0]["time_utc"]}
        except Exception as e:
            out[sym] = {"error": str(e)[:200]}
    try:
        pg = requests.get("https://www.worldbank.org/en/research/commodity-markets", headers=UA, timeout=(15, 60)).text
        links = re.findall(r'href="([^"]+CMO-Historical-Data-Monthly\.xlsx)"', pg)
        out["wb_links"] = links[:3]
        if links:
            u = links[0] if links[0].startswith("http") else "https://www.worldbank.org" + links[0]
            r = requests.get(u, headers=UA, timeout=(15, 120))
            out["wb_xlsx"] = {"status": r.status_code, "bytes": len(r.content)}
            x = pd.read_excel(io.BytesIO(r.content), sheet_name="Monthly Prices", header=None)
            hdr_row = next(i for i in range(10) if any(str(v).strip().lower().startswith("crude oil") for v in x.iloc[i].values))
            cols = [str(v).strip() for v in x.iloc[hdr_row].values]
            body = x.iloc[hdr_row + 3:].copy(); body.columns = cols
            keep = [c for c in cols if re.search(r"palm|soybean|rapeseed|sunflower|crude oil|coconut|maize|wheat|^nan$", c, re.I)]
            body = body[keep]; body = body.rename(columns={keep[0]: "month"})
            body.to_csv(os.path.join(d, "worldbank_monthly.csv"), index=False)
            out["wb_cols"] = keep
    except Exception as e:
        out["wb"] = {"error": str(e)[:300]}
    try:
        r = requests.get("https://apps.fas.usda.gov/psdonline/downloads/psd_oilseeds_csv.zip", headers=UA, timeout=(15, 180))
        z = zipfile.ZipFile(io.BytesIO(r.content)); name = [n for n in z.namelist() if n.lower().endswith(".csv")][0]
        want = {"Oil, Palm", "Oil, Soybean", "Oil, Rapeseed", "Oil, Sunflowerseed", "Oil, Palm Kernel"}
        attrs = {"Beginning Stocks", "Production", "Imports", "Exports", "Domestic Consumption", "Ending Stocks", "Industrial Dom. Cons.", "Food Use Dom. Cons."}
        rows = [x for x in csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig"))
                if x.get("Commodity_Description") in want and x.get("Attribute_Description") in attrs]
        df = pd.DataFrame([{"commodity": x["Commodity_Description"], "country": x["Country_Name"], "my": int(x["Market_Year"]),
                            "attr": x["Attribute_Description"], "kt": float(x["Value"])} for x in rows])
        df.to_csv(os.path.join(d, "psd_vegoils.csv"), index=False); out["psd"] = {"rows": len(df)}
    except Exception as e:
        out["psd"] = {"error": str(e)[:300]}
    with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1, default=str)
    return out

def lead_data():
    """One-off: month-end Argentine official FOB prices (MAGyP API, Ley 21.453) 2000-2026 for soy/sun products; Sina global
    daily klines for CBOT soy complex and energy; Yahoo monthly for canola, BRL, ARS, CNY."""
    import pandas as pd, calendar
    from concurrent.futures import ThreadPoolExecutor
    d = os.path.join(DATA, "hist"); os.makedirs(d, exist_ok=True)
    out = {}
    urls = ["https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/ws/ssma/precios_fob.php?Fecha={}",
            "https://monitorsiogranos.magyp.gob.ar/ws/ssma/precios_fob.php?Fecha={}"]
    keep = re.compile(r"SOJA|GIRASOL|1507|1512|2304|1201", re.I)
    sample = {}
    def month(ym):
        y, m = ym
        last = calendar.monthrange(y, m)[1]
        for back in range(0, 8):
            dd = dt.date(y, m, last) - dt.timedelta(days=back)
            if dd.weekday() >= 5 or dd > dt.date.today(): continue
            fs = dd.strftime("%d/%m/%Y")
            for u in urls:
                try:
                    r = requests.get(u.format(fs), headers=UA, timeout=(10, 40))
                    if not r.ok or len(r.text) < 50: continue
                    j = r.json()
                    if not sample: sample["x"] = r.text[:4000]
                    recs = j if isinstance(j, list) else next((v for v in j.values() if isinstance(v, list)), [])
                    if isinstance(j, dict) and not recs:
                        for v in j.values():
                            if isinstance(v, dict):
                                recs = next((w for w in v.values() if isinstance(w, list)), [])
                                if recs: break
                    rows = [dict(x, _date=dd.isoformat()) for x in recs if isinstance(x, dict) and keep.search(json.dumps(x, ensure_ascii=False))]
                    if rows: return rows
                except Exception:
                    continue
        return []
    t0 = time.time(); allrows = []
    months = [(y, m) for y in range(2000, 2027) for m in range(1, 13) if dt.date(y, m, 1) <= dt.date.today()]
    with ThreadPoolExecutor(max_workers=6) as ex:
        for rows in ex.map(month, months):
            allrows += rows
    out["fob_ar"] = {"rows": len(allrows), "months": len({r["_date"][:7] for r in allrows}), "secs": round(time.time() - t0)}
    with open(os.path.join(d, "fob_ar_sample.txt"), "w") as f: f.write(sample.get("x", ""))
    if allrows: pd.DataFrame(allrows).to_csv(os.path.join(d, "fob_ar_monthend.csv"), index=False)
    for sym in ["BO", "S", "SM", "OIL", "CL", "HO", "NG", "C", "W", "RS", "GO", "FCPO", "CPO"]:
        try:
            rows = sina_kline("global", sym)
            if rows:
                pd.DataFrame(rows).to_csv(os.path.join(d, f"sina_{sym}.csv"), index=False)
            out["sina_" + sym] = {"rows": len(rows), "first": rows[0]["time_utc"] if rows else None}
        except Exception as e:
            out["sina_" + sym] = {"error": str(e)[:120]}
    for sym in ["RS=F", "BRL=X", "ARS=X", "CNY=X", "KE=F", "ZC=F"]:
        try:
            _, rows = yahoo_chart(sym, interval="1mo", rng="max")
            pd.DataFrame(rows).to_csv(os.path.join(d, "yahoo_" + re.sub(r"[^A-Za-z0-9]", "_", sym) + "_monthly.csv"), index=False)
            out[sym] = {"rows": len(rows), "first": rows[0]["time_utc"]}
        except Exception as e:
            out[sym] = {"error": str(e)[:120]}
    with open(os.path.join(d, "lead_log.json"), "w") as f: json.dump(out, f, indent=1, default=str)
    return out

def discovery():
    """One-off: who-leads-whom data. Sina/Eastmoney intraday bars for DCE palm olein / soyoil and BMD FCPO, CBOT soyoil;
    Yahoo intraday; daily volume/open interest; CFTC Commitments of Traders history for CBOT soybean oil."""
    import pandas as pd
    d = os.path.join(DATA, "disc"); os.makedirs(d, exist_ok=True)
    out = {}
    H = {**UA, "Referer": "https://finance.sina.com.cn"}
    def save(name, text):
        with open(os.path.join(d, name), "w") as f: f.write(text)
    def get(url, name, hdr=H, timeout=40):
        try:
            r = requests.get(url, headers=hdr, timeout=timeout)
            save(name, r.text)
            out[name] = {"status": r.status_code, "len": len(r.text), "head": r.text[:160]}
        except Exception as e:
            out[name] = {"error": str(e)[:160]}
    # 1. Sina domestic (DCE/CZCE) minute bars: continuous + individual palm/soyoil contracts
    for sym in ["P0", "Y0", "OI0"]:
        for typ in [1, 5, 15, 60]:
            get(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}_{typ}=/InnerFuturesNewService.getFewMinLine?symbol={sym}&type={typ}", f"sina_in_{sym}_{typ}.txt")
    for c in ["P2601", "P2605", "P2609", "P2509", "P2505", "P2501", "Y2601", "Y2605", "Y2509", "Y2505"]:
        for typ in [5, 60]:
            get(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{c}_{typ}=/InnerFuturesNewService.getFewMinLine?symbol={c}&type={typ}", f"sina_in_{c}_{typ}.txt")
    # 2. Sina global minute bars
    for sym in ["FCPO", "BO", "HO", "CL"]:
        for typ in [1, 5, 15, 60]:
            get(f"https://gu.sina.cn/ft/api/jsonp.php/var%20_{sym}_{typ}=/GlobalService.getMink?symbol={sym}&type={typ}", f"sina_gl_{sym}_{typ}.txt")
        get(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/GlobalFuturesService.getGlobalFuturesMinLine?symbol={sym}", f"sina_gl_{sym}_minline.txt")
    # 3. Sina daily raw (all fields, incl. open interest where given)
    for sym in ["P0", "Y0", "OI0", "M0"]:
        get(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/InnerFuturesNewService.getDailyKLine?symbol={sym}", f"sina_in_{sym}_daily.txt")
    for sym in ["FCPO", "BO"]:
        get(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{sym}=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={sym}", f"sina_gl_{sym}_daily.txt")
    # 4. Eastmoney: find quote ids, then minute/daily klines
    EH = {**UA, "Referer": "https://quote.eastmoney.com/"}
    ids = set()
    for q in ["FCPO", "马棕", "棕榈油", "豆油", "美豆油", "ZL"]:
        try:
            r = requests.get("https://searchapi.eastmoney.com/api/suggest/get", params={"input": q, "type": "14", "token": "D43BF722C8E33BDC906FB84D85E326E8", "count": "20"}, headers=EH, timeout=20)
            save(f"em_suggest_{len(ids)}_{abs(hash(q))%997}.json", r.text)
            for it in (r.json().get("QuotationCodeTable") or {}).get("Data") or []:
                ids.add((it.get("QuoteID"), it.get("Name")))
        except Exception as e:
            out["em_suggest_" + q] = str(e)[:120]
    out["em_ids"] = sorted([list(x) for x in ids if x[0]])
    want = [i for i, n in ids if i and re.search(r"棕|豆油|FCPO|ZL|BO", (n or "") + i, re.I)]
    want += ["114.pm", "114.ym", "114.p2605", "114.y2605"]
    for sid in sorted(set(want))[:24]:
        for klt in [5, 60, 101]:
            try:
                r = requests.get("https://push2his.eastmoney.com/api/qt/stock/kline/get", params={"secid": sid, "klt": klt, "fqt": 0, "beg": "0", "end": "20500101", "lmt": "100000",
                                 "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57,f58"}, headers=EH, timeout=40)
                nm = f"em_{sid.replace('.', '_')}_{klt}.json"; save(nm, r.text)
                j = r.json().get("data") or {}
                out[nm] = {"n": len(j.get("klines") or []), "name": j.get("name"), "first": (j.get("klines") or [None])[0]}
            except Exception as e:
                out[f"em_{sid}_{klt}"] = str(e)[:120]
    # 5. Yahoo intraday
    for sym, iv, rng in [("ZL=F", "60m", "730d"), ("ZL=F", "5m", "60d"), ("ZL=F", "1m", "7d"), ("HO=F", "60m", "730d"), ("CL=F", "60m", "730d"),
                         ("MYR=X", "60m", "730d"), ("CNY=X", "60m", "730d"), ("HO=F", "5m", "60d")]:
        try:
            _, rows = yahoo_chart(sym, interval=iv, rng=rng)
            pd.DataFrame(rows).to_csv(os.path.join(d, "yh_" + re.sub(r"[^A-Za-z0-9]", "_", sym) + f"_{iv}.csv"), index=False)
            out[f"yh_{sym}_{iv}"] = {"rows": len(rows), "first": rows[0]["time_utc"], "last": rows[-1]["time_utc"]}
        except Exception as e:
            out[f"yh_{sym}_{iv}"] = str(e)[:120]
    # 6. CFTC Commitments of Traders, CBOT soybean oil (007601): disaggregated F&O combined, disaggregated futures-only, legacy futures-only
    for ds_id, nm in [("kh3c-gbw2", "cot_disagg_combined"), ("72hh-3qpy", "cot_disagg_fut"), ("6dca-aqww", "cot_legacy_fut")]:
        try:
            r = requests.get(f"https://publicreporting.cftc.gov/resource/{ds_id}.json", params={"cftc_contract_market_code": "007601", "$limit": "50000", "$order": "report_date_as_yyyy_mm_dd"}, headers=UA, timeout=90)
            js = r.json()
            pd.DataFrame(js).to_csv(os.path.join(d, nm + ".csv"), index=False)
            out[nm] = {"rows": len(js), "first": js[0].get("report_date_as_yyyy_mm_dd") if js else None, "last": js[-1].get("report_date_as_yyyy_mm_dd") if js else None}
        except Exception as e:
            out[nm] = str(e)[:160]
    with open(os.path.join(d, "disc_log.json"), "w") as f: json.dump(out, f, indent=1, ensure_ascii=False, default=str)
    return out

def discovery2():
    """One-off: Eastmoney intraday klines, fetched slowly, for BMD palm (110.MPM*), DCE palm/soyoil (114.*), CBOT soyoil (103.ZL*)."""
    d = os.path.join(DATA, "disc"); os.makedirs(d, exist_ok=True)
    EH = {**UA, "Referer": "https://quote.eastmoney.com/"}
    out = {}
    secs = ["110.MPM27H", "110.MPM27G", "110.MPM27F", "110.MPM27J", "110.MPM27K", "110.MPM00Y",
            "114.p2705", "114.p2701", "114.y2705", "114.y2701", "114.pm", "114.ym", "103.ZL27H", "103.ZL27K"]
    for sid in secs:
        for klt in [5, 1, 15, 60, 101]:
            nm = f"em_{sid.replace('.', '_')}_{klt}.json"
            for attempt in range(4):
                time.sleep(2.5 + attempt * 4)
                try:
                    r = requests.get("https://push2his.eastmoney.com/api/qt/stock/kline/get", params={"secid": sid, "klt": klt, "fqt": 0, "beg": "0", "end": "20500101", "lmt": "100000",
                                     "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57,f58"}, headers=EH, timeout=40)
                    j = r.json().get("data") or {}
                    kl = j.get("klines") or []
                    with open(os.path.join(d, nm), "w") as f: f.write(r.text)
                    out[nm] = {"n": len(kl), "name": j.get("name"), "first": kl[0] if kl else None, "last": kl[-1] if kl else None}
                    break
                except Exception as e:
                    out[nm] = {"error": str(e)[:100], "attempt": attempt}
    with open(os.path.join(d, "disc2_log.json"), "w") as f: json.dump(out, f, indent=1, ensure_ascii=False, default=str)
    return out

def discovery3():
    """One-off: Sina intraday for current Dalian palm/soyoil contracts (to remove roll jumps)."""
    d = os.path.join(DATA, "disc"); os.makedirs(d, exist_ok=True)
    H = {**UA, "Referer": "https://finance.sina.com.cn"}
    out = {}
    for c in ["P2701", "P2705", "Y2701", "Y2705"]:
        for typ in [5, 15, 60]:
            nm = f"sina_in_{c}_{typ}.txt"
            try:
                r = requests.get(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{c}_{typ}=/InnerFuturesNewService.getFewMinLine?symbol={c}&type={typ}", headers=H, timeout=40)
                with open(os.path.join(d, nm), "w") as f: f.write(r.text)
                out[nm] = {"len": len(r.text), "head": r.text[:120]}
            except Exception as e:
                out[nm] = str(e)[:120]
    with open(os.path.join(d, "disc3_log.json"), "w") as f: json.dump(out, f, indent=1)
    return out

def daily_hist():
    """One-off: Yahoo daily history (max range) for CBOT soyoil, NY heating oil, Brent and USD/MYR."""
    import pandas as pd
    d = os.path.join(DATA, "hist", "daily"); os.makedirs(d, exist_ok=True)
    out = {}
    for sym in ["ZL=F", "HO=F", "BZ=F", "MYR=X", "CL=F"]:
        try:
            _, rows = yahoo_chart(sym, interval="1d", rng="max")
            pd.DataFrame(rows).to_csv(os.path.join(d, re.sub(r"[^A-Za-z0-9]", "_", sym) + ".csv"), index=False)
            out[sym] = {"rows": len(rows), "first": rows[0]["time_utc"], "last": rows[-1]["time_utc"]}
        except Exception as e:
            out[sym] = str(e)[:150]
    with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1)
    return out

def gasoil_probe():
    """One-off: look for an ICE low-sulphur gasoil (LGO) daily history from free sources."""
    d = os.path.join(DATA, "hist", "gasoil"); os.makedirs(d, exist_ok=True)
    out = {}
    def save(nm, txt):
        with open(os.path.join(d, nm), "w") as f: f.write(txt)
    # Yahoo candidates
    for sym in ["LGO=F", "G=F", "GO=F", "QS=F", "LGOF27.NYM", "GAS=F"]:
        try:
            _, rows = yahoo_chart(sym, interval="1d", rng="max")
            import pandas as pd
            pd.DataFrame(rows).to_csv(os.path.join(d, "yh_" + re.sub(r"[^A-Za-z0-9]", "_", sym) + ".csv"), index=False)
            out["yh_" + sym] = {"rows": len(rows), "first": rows[0]["time_utc"], "last": rows[-1]["time_utc"], "last_close": rows[-1].get("close")}
        except Exception as e:
            out["yh_" + sym] = str(e)[:100]
    # Stooq candidates
    for s in ["lgo.f", "go.f", "gas.f", "lg.f", "qs.f", "g.f"]:
        try:
            r = requests.get(f"https://stooq.com/q/d/l/?s={s}&i=d", headers=UA, timeout=30)
            save(f"stooq_{s.replace('.', '_')}.csv", r.text)
            out["stooq_" + s] = {"status": r.status_code, "len": len(r.text), "head": r.text[:120]}
        except Exception as e:
            out["stooq_" + s] = str(e)[:100]
    # Sina global futures daily candidates
    H = {**UA, "Referer": "https://finance.sina.com.cn"}
    for s in ["G", "GAS", "LGO", "GO", "QS", "ICEGO"]:
        try:
            r = requests.get(f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{s}=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={s}", headers=H, timeout=30)
            save(f"sina_{s}.txt", r.text)
            out["sina_" + s] = {"len": len(r.text), "head": r.text[:120]}
        except Exception as e:
            out["sina_" + s] = str(e)[:100]
    # Eastmoney search, then daily kline for anything that looks like gasoil
    EH = {**UA, "Referer": "https://quote.eastmoney.com/"}
    ids = []
    for q in ["柴油", "Gasoil", "ICE柴油", "低硫柴油", "瓦斯油"]:
        try:
            time.sleep(2)
            r = requests.get("https://searchapi.eastmoney.com/api/suggest/get", params={"input": q, "type": "14", "token": "D43BF722C8E33BDC906FB84D85E326E8", "count": "20"}, headers=EH, timeout=20)
            for it in (r.json().get("QuotationCodeTable") or {}).get("Data") or []:
                ids.append([it.get("QuoteID"), it.get("Name"), it.get("SecurityTypeName")])
        except Exception as e:
            out["em_suggest_" + q] = str(e)[:100]
    out["em_ids"] = ids
    for sid, nm, _ in ids[:8]:
        if not sid: continue
        try:
            time.sleep(3)
            r = requests.get("https://push2his.eastmoney.com/api/qt/stock/kline/get", params={"secid": sid, "klt": 101, "fqt": 0, "beg": "0", "end": "20500101", "lmt": "100000",
                             "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57"}, headers=EH, timeout=40)
            save(f"em_{sid.replace('.', '_')}.json", r.text)
            j = (r.json().get("data") or {}); kl = j.get("klines") or []
            out["em_" + sid] = {"name": j.get("name"), "n": len(kl), "first": kl[0] if kl else None, "last": kl[-1] if kl else None}
        except Exception as e:
            out["em_" + sid] = str(e)[:100]
    with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1, ensure_ascii=False)
    return out

def perf_snap():
    """One-off: latest daily bars plus 15-minute bars for the markets in the performance check."""
    d = os.path.join(DATA, "snap"); os.makedirs(d, exist_ok=True)
    out = {}
    for sym in ["BZ=F", "HO=F", "ZL=F", "ZLH27.CBT", "ZLF27.CBT", "MYR=X", "CL=F"]:
        for iv, rng in [("1d", "1mo"), ("15m", "5d")]:
            try:
                s, rows = yahoo_chart(sym, interval=iv, rng=rng)
                out[f"{sym}|{iv}"] = {"snap": s, "rows": rows[-60:] if iv == "15m" else rows}
            except Exception as e:
                out[f"{sym}|{iv}"] = str(e)[:120]
    H = {**UA, "Referer": "https://finance.sina.com.cn"}
    for s in ["GAS", "FCPO"]:
        for nm, url in [("daily", f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{s}=/GlobalFuturesService.getGlobalFuturesDailyKLine?symbol={s}"),
                        ("min", f"https://stock2.finance.sina.com.cn/futures/api/jsonp.php/var%20_{s}=/GlobalFuturesService.getGlobalFuturesMinLine?symbol={s}")]:
            try:
                r = requests.get(url, headers=H, timeout=30); t = r.text
                out[f"sina_{s}|{nm}"] = t[-6000:]
            except Exception as e:
                out[f"sina_{s}|{nm}"] = str(e)[:120]
    out["fetched_utc"] = dt.datetime.utcnow().strftime("%Y-%m-%d %H:%M")
    with open(os.path.join(d, "snap.json"), "w") as f: json.dump(out, f)
    return {k: (v if isinstance(v, str) else v.get("snap")) for k, v in out.items() if "|1d" in k or k == "fetched_utc"}

def magyp_djve_hist():
    """One-off: Wayback Machine copies of the SAGyP DJVE statistics page near late December of past years (same-date comparison)."""
    d = os.path.join(DATA, "ar", "djve", "wayback"); os.makedirs(d, exist_ok=True)
    page = "www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/djve/_archivos/000012_Estad%C3%ADsticas%20de%20las%20DJVE%20de%20Granos%20y%20Subproductos.php"
    out = {}
    snaps = []
    for q in [page, page.replace("%C3%AD", "\u00ed").replace("%20", " ")]:
        try:
            r = requests.get("https://web.archive.org/cdx/search/cdx", params={"url": q, "output": "json", "from": "2019", "to": "2026", "filter": "statuscode:200", "collapse": "timestamp:8"}, headers=UA, timeout=90)
            rows = r.json()[1:] if r.text.strip().startswith("[") else []
            out.setdefault("cdx", []).append({"q": q[:60], "status": r.status_code, "n": len(rows)})
            snaps += [(x[1], x[2]) for x in rows]
        except Exception as e:
            out.setdefault("cdx", []).append({"q": q[:60], "error": str(e)[:150]})
    snaps = sorted(set(snaps))
    out["all_ts"] = [t for t, _ in snaps]
    picks = {}
    for y in range(2019, 2026):
        tgt = dt.datetime(y, 12, 28)
        best = None
        for t, orig in snaps:
            try: tt = dt.datetime.strptime(t[:8], "%Y%m%d")
            except Exception: continue
            dd = abs((tt - tgt).days)
            if dd <= 60 and (best is None or dd < best[0]): best = (dd, t, orig)
        if best: picks[y] = best
    for y, (dd, t, orig) in picks.items():
        try:
            time.sleep(3)
            r = requests.get(f"https://web.archive.org/web/{t}id_/{orig}", headers=UA, timeout=120)
            with open(os.path.join(d, f"djve_{t}.html"), "wb") as f: f.write(r.content)
            out[str(y)] = {"ts": t, "days_off": dd, "status": r.status_code, "bytes": len(r.content)}
        except Exception as e:
            out[str(y)] = {"ts": t, "error": str(e)[:150]}
    with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1)
    return out

def magyp_djve():
    """One-off: Argentine SAGyP DJVE statistics page (user-supplied link) plus the spreadsheets it links to."""
    from urllib.parse import urljoin, unquote
    d = os.path.join(DATA, "ar", "djve"); os.makedirs(d, exist_ok=True)
    page = "https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/djve/_archivos/000012_Estad%C3%ADsticas%20de%20las%20DJVE%20de%20Granos%20y%20Subproductos.php"
    out = {"files": []}
    try:
        r = requests.get(page, headers=UA, timeout=60)
        out["status"] = r.status_code
        html = r.content.decode(r.encoding or "latin-1", errors="replace")
        with open(os.path.join(d, "page.html"), "w") as f: f.write(html)
    except Exception as e:
        out["error"] = str(e)[:300]
        with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1)
        return out
    links = []
    for href, txt in re.findall(r'href="([^"]+)"[^>]*>(.*?)</a>', html, flags=re.S):
        t = re.sub(r"<[^>]+>|\s+", " ", txt).strip()
        u = urljoin(page, href)
        links.append({"url": u, "text": t[:150]})
    out["links"] = [l for l in links if re.search(r"(?i)\.(xls|xlsx|csv|zip|pdf)(\?|$)", l["url"]) or re.search(r"(?i)djve|compra|estad", l["url"] + l["text"])][:80]
    n = 0
    for l in out["links"]:
        if n >= 12 or not re.search(r"(?i)\.(xls|xlsx|csv|zip)(\?|$)", l["url"]): continue
        try:
            time.sleep(1.5)
            r = requests.get(l["url"], headers=UA, timeout=90)
            if r.status_code == 200 and len(r.content) < 30_000_000:
                name = re.sub(r"[^A-Za-z0-9._-]+", "_", unquote(l["url"].split("/")[-1]))[:120]
                with open(os.path.join(d, name), "wb") as f: f.write(r.content)
                out["files"].append({"name": name, "bytes": len(r.content), "text": l["text"]}); n += 1
        except Exception as e:
            out["files"].append({"url": l["url"], "error": str(e)[:150]})
    with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1, ensure_ascii=False)
    return out

def bmd_curve_probe():
    """One-off: test sources for BMD 1st/2nd/3rd-month history (Eastmoney continuous and contract dailies; Bernama search paging)."""
    d = os.path.join(DATA, "probe_bmd"); os.makedirs(d, exist_ok=True)
    out = {}
    EH = {**UA, "Referer": "https://quote.eastmoney.com/"}
    for sid in ["110.MPM00Y", "110.MPM27F", "110.MPM27G", "110.MPM27H", "110.MPM27J"]:
        for attempt in range(3):
            time.sleep(4 + attempt * 6)
            try:
                r = requests.get("https://push2his.eastmoney.com/api/qt/stock/kline/get", params={"secid": sid, "klt": 101, "fqt": 0, "beg": "0", "end": "20500101", "lmt": "100000",
                                 "fields1": "f1,f2,f3,f4,f5,f6", "fields2": "f51,f52,f53,f54,f55,f56,f57"}, headers=EH, timeout=40)
                j = (r.json().get("data") or {}); kl = j.get("klines") or []
                with open(os.path.join(d, f"em_{sid.replace('.', '_')}.json"), "w") as f: f.write(r.text)
                out[sid] = {"name": j.get("name"), "n": len(kl), "first": kl[0] if kl else None, "last": kl[-1] if kl else None}
                break
            except Exception as e:
                out[sid] = str(e)[:100]
    for pg in [1, 2, 5, 20, 60]:
        for pat in [f"https://www.bernama.com/en/search.php?terms=CPO%20futures&page={pg}", f"https://www.bernama.com/en/search.php?terms=CPO%20futures&p={pg}"]:
            try:
                time.sleep(1.5)
                r = requests.get(pat, headers=UA, timeout=40)
                links = re.findall(r'href="(https://www\.bernama\.com/en/market/news\.php\?id=\d+)"[^>]*>([^<]{0,120})', r.text)
                ts = [t.strip() for u, t in links if re.search(r"(?i)CPO Futures", t)]
                dates = re.findall(r"(\d{2}/\d{2}/\d{4})", r.text)
                out[pat] = {"status": r.status_code, "n_cpo": len(ts), "first_titles": ts[:3], "dates": dates[:3] + dates[-2:]}
            except Exception as e:
                out[pat] = str(e)[:100]
    with open(os.path.join(d, "log.json"), "w") as f: json.dump(out, f, indent=1, ensure_ascii=False)
    return out

def lead_ar():
    """One-off: Argentine soybean oil FOB month-ends. Bolsa de Cereales daily FOB CSV and MAGyP official FOB API,
    queried sequentially (politely) for the last business day of each month."""
    import pandas as pd, calendar, io
    d = os.path.join(DATA, "hist"); os.makedirs(d, exist_ok=True)
    out = {"bc": 0, "mg": 0}; bc_rows, mg_rows = [], []
    t0 = time.time()
    months = [(y, m) for y in range(2026, 2004, -1) for m in range(12, 0, -1) if dt.date(y, m, 1) <= dt.date.today()]
    for (y, m) in months:
        if time.time() - t0 > 1500: out["stopped_at"] = f"{y}-{m:02d}"; break
        last = calendar.monthrange(y, m)[1]
        got_bc = got_mg = False
        for back in range(0, 6):
            dd = dt.date(y, m, last) - dt.timedelta(days=back)
            if dd.weekday() >= 5 or dd >= dt.date.today(): continue
            if not got_bc:
                try:
                    r = requests.get(f"https://www.bolsadecereales.com/admin/reportes/reportes_csv.php?reporte=fob&fecha={dd.isoformat()}", headers=UA, timeout=(10, 30))
                    t = r.text
                    if r.ok and re.search(r"ACEITE", t, re.I):
                        for line in t.splitlines():
                            if re.search(r"ACEITE DE SOJA|ACEITE SOJA", line, re.I):
                                bc_rows.append({"date": dd.isoformat(), "line": line[:300]})
                        got_bc = True
                        if out["bc"] == 0: open(os.path.join(d, "bc_sample.csv"), "w").write(t[:3000])
                        out["bc"] += 1
                except Exception as e:
                    out["bc_err"] = str(e)[:150]
            if not got_mg:
                try:
                    r = requests.get("https://www.magyp.gob.ar/sitio/areas/ss_mercados_agropecuarios/ws/ssma/precios_fob.php?Fecha=" + dd.strftime("%d/%m/%Y"), headers=UA, timeout=(10, 30))
                    j = r.json() if r.ok else {}
                    posts = j.get("posts", []) if isinstance(j, dict) else []
                    sel = [dict(x, _date=dd.isoformat()) for x in posts if str(x.get("posicion", "")).startswith(("1507", "1201", "2304", "1512"))]
                    if sel: mg_rows += sel; got_mg = True; out["mg"] += 1
                except Exception as e:
                    out["mg_err"] = str(e)[:150]
            time.sleep(0.4)
            if got_bc and got_mg: break
    out["secs"] = round(time.time() - t0)
    if bc_rows: pd.DataFrame(bc_rows).to_csv(os.path.join(d, "bc_fob_soyoil_monthend.csv"), index=False)
    if mg_rows: pd.DataFrame(mg_rows).to_csv(os.path.join(d, "magyp_fob_monthend.csv"), index=False)
    with open(os.path.join(d, "lead_ar_log.json"), "w") as f: json.dump(out, f, indent=1)
    return out

def climate_indices():
    """El Nino (NOAA weekly Nino 3.4 and monthly ONI) and Indian Ocean Dipole (Bureau of Meteorology weekly) indices."""
    import pandas as pd
    d = os.path.join(DATA, "climate"); os.makedirs(d, exist_ok=True)
    t = requests.get("https://www.cpc.ncep.noaa.gov/data/indices/wksst9120.for", headers=UA, timeout=40).text
    rows = []
    for line in t.splitlines():
        m = re.match(r"\s*(\d{2}[A-Z]{3}\d{4})\s+(.*)$", line)
        if m:
            nums = re.findall(r"-?\d+\.\d", m.group(2))
            if len(nums) >= 8:
                rows.append({"week": pd.to_datetime(m.group(1), format="%d%b%Y"), "nino34_sst": float(nums[4]), "nino34_anom": float(nums[5])})
    nino = pd.DataFrame(rows)
    t = requests.get("http://www.bom.gov.au/clim_data/IDCK000072/iod_1.txt", headers=UA, timeout=40).text
    iod = pd.DataFrame([{"week": pd.to_datetime(a, format="%Y%m%d"), "iod": float(v)} for a, _, v in (l.split(",") for l in t.splitlines() if l.count(",") == 2)])
    t = requests.get("https://www.cpc.ncep.noaa.gov/data/indices/oni.ascii.txt", headers=UA, timeout=40).text
    oni = pd.DataFrame([{"season": a, "year": int(b), "oni": float(c)} for a, b, _, c in (l.split() for l in t.splitlines()[1:] if len(l.split()) == 4)])
    if len(nino) > 100: nino.to_csv(os.path.join(d, "nino34_weekly.csv"), index=False)
    if len(iod) > 100: iod.to_csv(os.path.join(d, "iod_weekly.csv"), index=False)
    if len(oni) > 100: oni.to_csv(os.path.join(d, "oni.csv"), index=False)
    try: rn = roni().get("roni_csv", {}).get("rows")
    except Exception as e: rn = "error: " + str(e)[:100]
    return {"nino": len(nino), "iod": len(iod), "oni": len(oni), "roni": rn}

def climate_hist():
    """Long histories for the ENSO/IOD vs palm chart: monthly DMI (NOAA PSL, HadISST), MPOB monthly CPO production
    (bepi web_report1 yearly summaries, fetched in parallel with a time budget) and the MPOB statistics PDF as an annual fallback."""
    import pandas as pd
    from concurrent.futures import ThreadPoolExecutor, as_completed
    out = {}
    d = os.path.join(DATA, "climate"); os.makedirs(d, exist_ok=True)
    rawdir = os.path.join(DATA, "probe_mpob"); os.makedirs(rawdir, exist_ok=True)
    def save_log():
        with open(os.path.join(rawdir, "log.json"), "w") as fh: json.dump(out, fh, indent=1, default=str)
    try:
        t = requests.get("https://psl.noaa.gov/gcos_wgsp/Timeseries/Data/dmi.had.long.data", headers=UA, timeout=(15, 60)).text
        rows = []
        for line in t.splitlines():
            p = line.split()
            if len(p) == 13 and re.fullmatch(r"\d{4}", p[0]):
                for m, v in enumerate(p[1:], 1):
                    v = float(v)
                    if v > -99: rows.append({"month": f"{p[0]}-{m:02d}", "dmi": v})
        dmi = pd.DataFrame(rows)
        if len(dmi) > 500: dmi.to_csv(os.path.join(d, "dmi_monthly.csv"), index=False)
        out["dmi"] = {"rows": len(dmi), "last": dmi["month"].iloc[-1] if len(dmi) else None}
    except Exception as ex:
        out["dmi"] = {"error": str(ex)[:300]}
    print("dmi", out["dmi"], flush=True); save_log()
    # annual fallback: MPOB statistics yearbook PDF (annual production 1975 onward)
    try:
        u = "https://prestasisawit.mpob.gov.my/storage/publication/Malaysian%20Oil%20Palm%20Statistics%202025,%2045th%20Edition.pdf"
        t0 = time.time(); r = requests.get(u, headers=UA, timeout=(15, 120))
        out["stats_pdf"] = {"status": r.status_code, "bytes": len(r.content), "secs": round(time.time() - t0, 1), "ctype": r.headers.get("content-type")}
        if r.status_code == 200 and r.content[:4] == b"%PDF":
            import pdfplumber, io
            keep = []
            with pdfplumber.open(io.BytesIO(r.content)) as pdf:
                for i, pg in enumerate(pdf.pages[:120]):
                    tx = pg.extract_text() or ""
                    if re.search(r"Annual Production of Oil Palm Products", tx, re.I):
                        keep.append(f"=== page {i + 1}\n{tx}")
            with open(os.path.join(rawdir, "stats_annual_production.txt"), "w") as fh: fh.write("\n".join(keep))
            out["stats_pdf"]["pages"] = len(keep)
    except Exception as ex:
        out["stats_pdf"] = {"error": str(ex)[:300]}
    print("stats_pdf", out.get("stats_pdf"), flush=True); save_log()
    # annual history back to the 1960s: USDA PSD palm oil production, Malaysia and Indonesia (Oct/Sep marketing years)
    try:
        import zipfile, io, csv
        r = requests.get("https://apps.fas.usda.gov/psdonline/downloads/psd_oilseeds_csv.zip", headers=UA, timeout=(15, 180))
        z = zipfile.ZipFile(io.BytesIO(r.content)); name = [n for n in z.namelist() if n.lower().endswith(".csv")][0]
        rows = [x for x in csv.DictReader(io.TextIOWrapper(z.open(name), encoding="utf-8-sig"))
                if x.get("Commodity_Description") == "Oil, Palm" and x.get("Country_Name") in ("Malaysia", "Indonesia") and x.get("Attribute_Description") == "Production"]
        ps = pd.DataFrame([{"country": x["Country_Name"], "market_year": int(x["Market_Year"]), "production_kt": float(x["Value"])} for x in rows])
        ps = ps.sort_values(["country", "market_year"]).drop_duplicates(["country", "market_year"], keep="last")
        ps.to_csv(os.path.join(DATA, "palm", "psd_palm_production_annual.csv"), index=False)
        out["psd"] = {"rows": len(ps), "first": int(ps.market_year.min()), "last": int(ps.market_year.max())}
    except Exception as ex:
        out["psd"] = {"error": str(ex)[:300]}
    print("psd", out.get("psd"), flush=True); save_log()
    MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    def clean(x):
        return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", x).replace("&nbsp;", " ")).strip()
    def one(y):
        u = f"https://bepi.mpob.gov.my/stat/web_report1.php?val={y}84"
        t0 = time.time()
        r = requests.get(u, headers=UA, timeout=(15, 90))
        h = r.text
        trs = [[clean(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", tr, re.S | re.I)] for tr in re.split(r"</tr>", h, flags=re.I)]
        hdr = next((row for row in trs if sum(1 for c in row if c[:3] in MON) >= 6), None)
        seen_prod, vals = False, None
        for row in trs:
            if "PRODUCTION" in " ".join(row).upper(): seen_prod = True
            if seen_prod and row and row[0].lower().startswith("crude palm oil"):
                vals = [float(c.replace(",", "")) for c in row[1:] if re.fullmatch(r"[\d,]+(\.\d+)?", c)]
                break
        months = [c for c in (hdr or []) if c[:3] in MON]
        info = {"status": r.status_code, "len": len(h), "secs": round(time.time() - t0, 1), "months": months, "n_vals": len(vals or [])}
        rows = []
        if vals and months and len(vals) <= len(months):
            start = dt.date(y - 1, 12, 1) if months[0].startswith("Dec") else dt.date(y, MON.index(months[0][:3]) + 1, 1)
            for i, v in enumerate(vals):
                mm = start.month - 1 + i
                rows.append({"month": f"{start.year + mm // 12}-{mm % 12 + 1:02d}", "cpo_t": v, "report_year": y})
        elif y % 5 == 0 or y >= 2024:
            with open(os.path.join(rawdir, f"{y}.html"), "w") as fh: fh.write(h)
        return y, info, rows
    prod, log, t_start = [], {}, time.time()
    years = list(range(dt.date.today().year, 1985, -1))
    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = {ex.submit(one, y): y for y in years}
        for f in as_completed(futs):
            y = futs[f]
            try:
                y, info, rows = f.result(); prod += rows; log[y] = info
            except Exception as e:
                log[y] = {"error": str(e)[:200]}
            print(y, log[y], flush=True)
            if time.time() - t_start > 900:
                print("time budget reached", flush=True); break
        ex.shutdown(wait=False, cancel_futures=True)
    out["mpob_log"] = {k: log[k] for k in sorted(log)}
    if prod:
        p = pd.DataFrame(prod).sort_values(["month", "report_year"]).drop_duplicates("month", keep="last")
        p.to_csv(os.path.join(DATA, "palm", "mpob_cpo_production_monthly.csv"), index=False)
        out["mpob"] = {"rows": len(p), "first": p["month"].iloc[0], "last": p["month"].iloc[-1]}
    save_log()
    return {k: v for k, v in out.items() if k != "mpob_log"}

def faostat_palm():
    """FAOSTAT calendar-year palm oil production (item 257) for Indonesia and Malaysia, from the QCL bulk download."""
    import zipfile, io, csv
    out = {}
    urls = ["https://bulks-faostat.fao.org/production/Production_Crops_Livestock_E_All_Data_(Normalized).zip",
            "https://fenixservices.fao.org/faostat/static/bulkdownloads/Production_Crops_Livestock_E_All_Data_(Normalized).zip",
            "https://bulks-faostat.fao.org/production/Production_Crops_Livestock_E_Asia_(Normalized).zip"]
    rows = []
    for u in urls:
        try:
            t0 = time.time(); r = requests.get(u, headers=UA, timeout=(20, 300))
            out[u] = {"status": r.status_code, "bytes": len(r.content), "secs": round(time.time() - t0, 1)}
            if r.status_code != 200 or r.content[:2] != b"PK": continue
            z = zipfile.ZipFile(io.BytesIO(r.content))
            name = [n for n in z.namelist() if n.lower().endswith(".csv") and "flag" not in n.lower() and "itemcode" not in n.lower() and "areacode" not in n.lower() and "element" not in n.lower()][0]
            out[u]["file"] = name
            with z.open(name) as fh:
                rd = csv.DictReader(io.TextIOWrapper(fh, encoding="latin-1"))
                for x in rd:
                    if x.get("Item Code") == "257" and x.get("Area") in ("Indonesia", "Malaysia") and x.get("Element") == "Production":
                        rows.append({"country": x["Area"], "year": int(x["Year"]), "tonnes": float(x["Value"] or 0), "flag": x.get("Flag", "")})
            if rows: break
        except Exception as ex:
            out[u] = {"error": str(ex)[:300]}
    if rows:
        import pandas as pd
        df = pd.DataFrame(rows).sort_values(["country", "year"])
        df.to_csv(os.path.join(DATA, "palm", "faostat_palm_oil.csv"), index=False)
        out["rows"] = len(df); out["last"] = int(df.year.max())
    return out

def ams_agenergy(start="2025-01-01"):
    """USDA AMS National Weekly Ag Energy Round-Up: crude soybean oil cash prices (c/lb) by state.
    History from the Barchart-hosted weekly copies, latest from AMS. Writes data/usda/ams_crude_soyoil_weekly.csv."""
    import pandas as pd, pdfplumber, io
    from concurrent.futures import ThreadPoolExecutor
    out_f = os.path.join(DATA, "usda", "ams_crude_soyoil_weekly.csv"); os.makedirs(os.path.dirname(out_f), exist_ok=True)
    have = pd.read_csv(out_f) if os.path.exists(out_f) else pd.DataFrame(columns=["report_date", "region", "low", "high", "source"])
    MON = {m: i for i, m in enumerate(["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"], 1)}
    def parse(b, src):
        with pdfplumber.open(io.BytesIO(b)) as pdf:
            tx = "\n".join((p.extract_text() or "") for p in pdf.pages)
        m = re.search(r"(Mon|Tue|Wed|Thu|Fri|Sat), (\w{3}) (\d{1,2}), (\d{4})", tx)
        if not m: return []
        d = dt.date(int(m.group(4)), MON[m.group(2)], int(m.group(3))).isoformat()
        rows = []
        for line in tx.splitlines():
            mm = re.match(r"^(Illinois|Indiana/Ohio|Iowa|Minnesota)\s+(unq|[\d.]+(?:\s*-\s*[\d.]+)?)\s+.*(Soybean Processor)\s*$", line.strip())
            if mm:
                v = mm.group(2)
                if v == "unq": continue
                p = [float(x) for x in re.findall(r"[\d.]+", v)]
                rows.append({"report_date": d, "region": mm.group(1), "low": p[0], "high": p[-1], "source": src})
        return rows
    urls = []
    d0 = dt.date.fromisoformat(start)
    seen = set(have["report_date"].astype(str)) if len(have) else set()
    day = d0
    while day <= dt.date.today():
        if day.weekday() in (3, 4, 5) and not any(abs((dt.date.fromisoformat(x) - day).days) <= 2 for x in seen if x):
            urls.append(f"https://s3.amazonaws.com/barchart-news-store-prod/external_links/USDA/{day:%Y%m%d}-lswagenergy.pdf")
        day += dt.timedelta(days=1)
    def get(u):
        try:
            r = requests.get(u, headers=UA, timeout=(10, 60))
            if r.status_code == 200 and r.content[:4] == b"%PDF": return parse(r.content, u.split("/")[-1])
        except Exception as ex:
            return [{"error": str(ex)[:120], "u": u}]
        return []
    rows = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for res in ex.map(get, urls): rows += [r for r in res if "error" not in r]
    rows += get("https://www.ams.usda.gov/mnreports/LSWAgEnergy.pdf")
    df = pd.concat([have, pd.DataFrame(rows)], ignore_index=True) if rows else have
    df = df.drop_duplicates(["report_date", "region"], keep="last").sort_values(["report_date", "region"])
    df.to_csv(out_f, index=False)
    return {"tried": len(urls), "new_rows": len(rows), "weeks": int(df["report_date"].nunique()), "last": str(df["report_date"].max()) if len(df) else None}

def delivery_data():
    """SOFR (NY Fed), used to finance the soybean oil carry calculations."""
    out = {}
    d = os.path.join(DATA, "cme_delivery"); os.makedirs(d, exist_ok=True)
    try:
        j = requests.get("https://markets.newyorkfed.org/api/rates/secured/sofr/last/30.json", headers=UA, timeout=30).json()
        rows = [{"date": x["effectiveDate"], "sofr": x["percentRate"]} for x in j.get("refRates", [])]
        import pandas as pd
        f = os.path.join(d, "sofr.csv")
        old = pd.read_csv(f) if os.path.exists(f) else pd.DataFrame(columns=["date", "sofr"])
        pd.concat([old, pd.DataFrame(rows)]).drop_duplicates("date", keep="last").sort_values("date").to_csv(f, index=False)
        out["sofr"] = rows[0] if rows else None
    except Exception as ex:
        out["sofr_error"] = str(ex)[:200]
    out["run"] = dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%MZ")
    with open(os.path.join(d, "delivery_log.json"), "w") as fh: json.dump(out, fh, indent=1)
    return out

def probe_cme_options():
    """Check whether CME's public option settlement endpoints answer through curl_cffi (as the volume/OI feed does)."""
    from curl_cffi import requests as cr
    out = {}
    for k, u in {"opt_dates_312": "https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/TradeDateAndExpirations/312",
                 "opt_dates_313": "https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/TradeDateAndExpirations/313",
                 "prod_cal_312": "https://www.cmegroup.com/CmeWS/mvc/ProductCalendar/Options/312",
                 "opt_list_312": "https://www.cmegroup.com/CmeWS/mvc/Options/Categories/List/312/G?optionTypeFilter="}.items():
        try:
            r = cr.get(u, impersonate="chrome", timeout=40, headers={"Referer": "https://www.cmegroup.com/markets/agriculture/oilseeds/soybean-oil.settlements.options.html"})
            out[k] = {"status": r.status_code, "head": r.text[:1500]}
        except Exception as ex:
            out[k] = {"error": str(ex)[:300]}
    os.makedirs(os.path.join(DATA, "probe3"), exist_ok=True)
    with open(os.path.join(DATA, "probe3", "cme_options.json"), "w") as fh: json.dump(out, fh, indent=1)

def probe_cme_opt2():
    from curl_cffi import requests as cr
    H = {"Referer": "https://www.cmegroup.com/markets/agriculture/oilseeds/soybean-oil.settlements.options.html"}
    j = cr.get("https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/TradeDateAndExpirations/313", impersonate="chrome", timeout=40, headers=H).json()
    out = {"expirations": [{"label": e["label"], "code": e["expiration"]["code"], "cid": e.get("contractId"), "pid": e.get("productId"),
                            "dates": [t["date"]["default24"] for t in e.get("tradeDates", [])][:3]} for e in j[0]["expirations"][:4]]}
    e = j[0]["expirations"][1]; td = e["tradeDates"][0]["date"]["default24"][:10]
    code, cid = e["expiration"]["code"], e.get("contractId")
    cands = {
        "a": f"https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/Settlements/313/OOF?strategy=DEFAULT&optionProductId=313&monthYear={cid}&optionExpiration=313-{code}&tradeDate={td}&pageSize=500",
        "b": f"https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/Settlements/313/OOF?monthYear={cid}&strategy=DEFAULT&tradeDate={td}",
        "c": f"https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/Settlements/313/OOF?strategy=DEFAULT&optionProductId=313&monthYear={cid}&tradeDate={td}&pageSize=500",
        "fut": f"https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/312/FUT?strategy=DEFAULT&tradeDate={td}&pageSize=50",
    }
    for k, u in cands.items():
        try:
            r = cr.get(u, impersonate="chrome", timeout=40, headers=H)
            out[k] = {"url": u, "status": r.status_code, "head": r.text[:2500]}
        except Exception as ex:
            out[k] = {"url": u, "error": str(ex)[:300]}
    with open(os.path.join(DATA, "probe3", "cme_opt2.json"), "w") as fh: json.dump(out, fh, indent=1)

def cme_soyoil_options():
    """CBOT soybean oil option settlements (public CME settlement pages) for the nearest four expiries,
    with the matching futures settlements and expiry dates. One CSV per trade date in data/options/."""
    from curl_cffi import requests as cr
    import pandas as pd
    H = {"Referer": "https://www.cmegroup.com/markets/agriculture/oilseeds/soybean-oil.settlements.options.html"}
    get = lambda u: cr.get(u, impersonate="chrome", timeout=40, headers=H).json()
    d = os.path.join(DATA, "options"); os.makedirs(d, exist_ok=True)
    cal = get("https://www.cmegroup.com/CmeWS/mvc/ProductCalendar/Options/313")
    last_trade = {}
    for grp in cal:
        if grp.get("optionType") != "AME": continue
        for e in grp.get("calendarEntries", []):
            last_trade[e["productCode"]] = e.get("lastTrade")
    j = get("https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/TradeDateAndExpirations/313")
    exps = [e for g in j if g.get("optionType") == "AME" for e in g["expirations"]][:4]
    dates = sorted({t["formatedDate"] for e in exps for t in e.get("tradeDates", []) if t.get("reportType") == "Final"},
                   key=lambda x: pd.to_datetime(x, format="%m/%d/%Y"))
    num = lambda x: pd.to_numeric(str(x).replace(",", "").rstrip("AB"), errors="coerce")
    saved = []
    for td in dates[-5:]:
        fn = os.path.join(d, f"zl_options_{pd.to_datetime(td, format='%m/%d/%Y'):%Y-%m-%d}.csv")
        if os.path.exists(fn): continue
        fut = get(f"https://www.cmegroup.com/CmeWS/mvc/Settlements/Futures/Settlements/312/FUT?strategy=DEFAULT&tradeDate={td}&pageSize=50")
        fs = {r["month"]: r["settle"] for r in fut.get("settlements", []) if r.get("month")}
        rows = []
        for e in exps:
            code, cid = e["expiration"]["code"], e.get("contractId")
            und = pd.Timestamp(year=e["expiration"]["year"], month=e["expiration"]["month"], day=1)
            while und.month not in (1, 3, 5, 7, 8, 9, 10, 12): und = und + pd.offsets.MonthBegin(1)   # serial options settle into the next futures month
            ukey = f"{und:%b %y}".upper()
            st = get(f"https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/Settlements/313/OOF?strategy=DEFAULT&optionProductId=313&monthYear={cid}&optionExpiration=313-{code}&tradeDate={td}&pageSize=500")
            for r in st.get("settlements", []):
                if not r.get("strike") or r.get("type") not in ("Call", "Put"): continue
                rows.append({"trade_date": f"{pd.to_datetime(td, format='%m/%d/%Y'):%Y-%m-%d}", "expiry_label": e["label"], "contract": cid,
                             "last_trade": last_trade.get(cid), "underlying": ukey, "underlying_settle": num(fs.get(ukey)),
                             "strike": num(r["strike"]), "type": r["type"][0], "settle": num(r["settle"]),
                             "volume": num(r.get("volume")), "open_interest": num(r.get("openInterest"))})
            time.sleep(0.5)
        if rows:
            pd.DataFrame(rows).to_csv(fn, index=False); saved.append(fn)
    return {"saved": len(saved), "dates": dates[-5:]}

def probe3():
    """Probe sources for new dashboard cards: bunkers page, climate indices, CME option settlements, EPA RIN prices, grain feeds."""
    d = os.path.join(DATA, "probe3"); os.makedirs(d, exist_ok=True)
    out = {}
    urls = {
        "shipbunker": "https://shipandbunker.com/prices",
        "oni": "https://www.cpc.ncep.noaa.gov/data/indices/oni.ascii.txt",
        "nino_weekly": "https://www.cpc.ncep.noaa.gov/data/indices/wksst9120.for",
        "dmi_psl": "https://psl.noaa.gov/gcos_wgsp/Timeseries/Data/dmi.had.long.data",
        "bom_iod": "https://www.bom.gov.au/climate/enso/indices/iod-latest.txt",
        "bom_iod2": "http://www.bom.gov.au/clim_data/IDCK000072/iod_1.txt",
        "cme_opt_dates": "https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/TradeDateAndExpirations/312",
        "cme_opt_dates2": "https://www.cmegroup.com/CmeWS/mvc/Settlements/Options/TradeDateAndExpirations/313",
        "cme_vol_dates": "https://www.cmegroup.com/CmeWS/mvc/Volume/Options/Details/313",
        "yahoo_mwe": "https://query1.finance.yahoo.com/v8/finance/chart/MWE%3DF?range=5d&interval=1d",
        "yahoo_rs": "https://query1.finance.yahoo.com/v8/finance/chart/RS%3DF?range=5d&interval=1d",
        "nopa": "https://www.nopa.org/resources/datapoints/",
        "eia_feed": "https://www.eia.gov/biofuels/update/",
        "mpob": "https://bepi.mpob.gov.my/index.php/en/production/production-2026/production-of-crude-oil-palm-2026",
    }
    for k, u in urls.items():
        try:
            r = requests.get(u, headers=UA, timeout=40)
            out[k] = {"status": r.status_code, "len": len(r.text), "head": r.text[:1500], "ctype": r.headers.get("content-type")}
        except Exception as ex:
            out[k] = {"error": str(ex)[:300]}
    # bunkers: show where the price tables sit in the text
    try:
        t = re.sub(r"<script.*?</script>|<style.*?</style>", " ", requests.get(urls["shipbunker"], headers=UA, timeout=40).text, flags=re.S)
        t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t))
        i = t.find("Singapore"); out["shipbunker_text"] = t[max(0, i - 1500):i + 1500]
    except Exception as ex:
        out["shipbunker_text"] = str(ex)[:300]
    # EPA RIN prices (weekly volume-weighted average) through the public Qlik app
    try:
        q = Qlik(); doc = q.open()
        hc = {"qInfo": {"qType": "px"}, "qHyperCubeDef": {
            "qDimensions": [{"qDef": {"qFieldDefs": [f]}} for f in ["Price_Transfer Date by week", "Price_FUEL_CD", "Price_QAP_SERVICE_TYPE_CD"]],
            "qMeasures": [{"qDef": {"qDef": "Sum([Price_VWA_PRICE]*[Price_TOTAL_RINS])/Sum([Price_TOTAL_RINS])"}}, {"qDef": {"qDef": "Sum([Price_TOTAL_RINS])"}},
                          {"qDef": {"qDef": "Avg([Price_VWA_PRICE])"}}],
            "qInitialDataFetch": []}}
        h = q.call(doc, "CreateSessionObject", [hc])["qReturn"]["qHandle"]
        L = q.call(h, "GetLayout")["qLayout"]["qHyperCube"]; n = L["qSize"]["qcy"]
        pg = q.call(h, "GetHyperCubeData", ["/qHyperCubeDef", [{"qTop": max(0, n - 60), "qLeft": 0, "qWidth": 6, "qHeight": 60}]])
        out["rin_px_rows"] = n
        out["rin_px_tail"] = [[c.get("qText") for c in r] for r in pg["qDataPages"][0]["qMatrix"]]
        pg0 = q.call(h, "GetHyperCubeData", ["/qHyperCubeDef", [{"qTop": 0, "qLeft": 0, "qWidth": 6, "qHeight": 10}]])
        out["rin_px_head"] = [[c.get("qText") for c in r] for r in pg0["qDataPages"][0]["qMatrix"]]
    except Exception as ex:
        import traceback; out["rin_px_error"] = traceback.format_exc()[-1500:]
    with open(os.path.join(d, "probe3.json"), "w") as fh: json.dump(out, fh, indent=1, default=str)

def probe_epa_qlik():
    d = os.path.join(DATA, "probe_epa"); os.makedirs(d, exist_ok=True)
    out = {}
    try:
        q = Qlik(); out["landing"] = q.landing; out["first"] = q.first
        doc = q.open()
        fl = q.call(doc, "CreateSessionObject", [{"qInfo": {"qType": "FieldList"}, "qFieldListDef": {"qShowSystem": False}}])
        lay = q.call(fl["qReturn"]["qHandle"], "GetLayout")
        out["fields"] = [f["qName"] for f in lay["qLayout"]["qFieldList"]["qItems"]]
        infos = q.call(doc, "GetAllInfos")["qInfos"]
        out["infos"] = infos
        objs = {}
        for inf in infos:
            if inf["qType"] in ("sheet", "masterobject", "table", "pivot-table", "barchart", "linechart", "combochart", "straighttable", "kpi"):
                try:
                    h = q.call(doc, "GetObject", {"qId": inf["qId"]})["qReturn"]["qHandle"]
                    L = q.call(h, "GetLayout")["qLayout"]
                    hc = L.get("qHyperCube") or {}
                    objs[inf["qId"]] = {"type": inf["qType"], "title": L.get("title") or (L.get("qMeta") or {}).get("title"),
                                        "dims": [x.get("qFallbackTitle") for x in hc.get("qDimensionInfo", [])],
                                        "meas": [x.get("qFallbackTitle") for x in hc.get("qMeasureInfo", [])],
                                        "size": hc.get("qSize"), "cells": [c.get("name") for c in (L.get("cells") or [])][:40] if L.get("cells") else None}
                    if inf["qType"] in ("table", "straighttable", "pivot-table", "barchart", "combochart", "linechart"):
                        try:
                            P = q.call(h, "GetProperties")["qProp"]
                            hd = P.get("qHyperCubeDef", {})
                            objs[inf["qId"]]["dim_defs"] = [x.get("qDef", {}).get("qFieldDefs") or x.get("qLibraryId") for x in hd.get("qDimensions", [])]
                            objs[inf["qId"]]["meas_defs"] = [x.get("qDef", {}).get("qDef") or x.get("qLibraryId") for x in hd.get("qMeasures", [])]
                        except Exception as ex:
                            objs[inf["qId"]]["prop_err"] = str(ex)[:200]
                except Exception as ex:
                    objs[inf["qId"]] = {"type": inf["qType"], "err": str(ex)[:200]}
        out["objects"] = objs
        try:
            ms = q.call(doc, "CreateSessionObject", [{"qInfo": {"qType": "MeasureList"}, "qMeasureListDef": {"qType": "measure", "qData": {"title": "/qMetaDef/title", "expr": "/qMeasure/qDef"}}}])
            out["measures"] = q.call(ms["qReturn"]["qHandle"], "GetLayout")["qLayout"]["qMeasureList"]["qItems"]
            ds = q.call(doc, "CreateSessionObject", [{"qInfo": {"qType": "DimensionList"}, "qDimensionListDef": {"qType": "dimension", "qData": {"title": "/qMetaDef/title", "f": "/qDim/qFieldDefs"}}}])
            out["dimensions"] = q.call(ds["qReturn"]["qHandle"], "GetLayout")["qLayout"]["qDimensionList"]["qItems"]
        except Exception as ex:
            out["lists_err"] = str(ex)[:300]
    except Exception as ex:
        import traceback; out["error"] = traceback.format_exc()[-1500:]
    with open(os.path.join(d, "qlik.json"), "w") as fh: json.dump(out, fh, indent=1, default=str)

def probe_usda_exports():
    """One-off probe: FGIS export inspection CSVs and the ESRQS (export sales) API."""
    d = os.path.join(DATA, "probe_usda"); os.makedirs(d, exist_ok=True)
    out = {}
    for y in (2026, 2025):
        u = f"https://fgisonline.ams.usda.gov/ExportGrainReport/CY{y}.csv"
        try:
            r = requests.get(u, headers=UA, timeout=120)
            out[f"fgis_{y}"] = {"status": r.status_code, "len": len(r.content), "head": r.text[:1500]}
            if r.status_code == 200:
                with open(os.path.join(d, f"fgis_CY{y}_head.csv"), "w") as fh: fh.write("\n".join(r.text.splitlines()[:30]))
        except Exception as ex:
            out[f"fgis_{y}"] = {"error": str(ex)[:300]}
    for u in ("https://www.ams.usda.gov/mnreports/wa_gr101.txt", "https://apps.fas.usda.gov/esrqs/", "https://apps.fas.usda.gov/esrqs/#/home"):
        try:
            r = requests.get(u, headers=UA, timeout=60)
            out[u] = {"status": r.status_code, "len": len(r.text), "head": r.text[:3000]}
            if "esrqs" in u and r.status_code == 200:
                js = re.findall(r'src="([^"]+\.js)"', r.text)
                out["esrqs_js"] = js
                hits = {}
                for j in js[:8]:
                    ju = j if j.startswith("http") else "https://apps.fas.usda.gov/esrqs/" + j.lstrip("/")
                    try:
                        t = requests.get(ju, headers=UA, timeout=60).text
                        hits[ju] = sorted(set(re.findall(r'["\'`](/?(?:esrqs/)?api/[A-Za-z0-9_/{}\-.?=&$]+)["\'`]', t)))[:200]
                        hits[ju + "#urls"] = sorted(set(re.findall(r'https?://[A-Za-z0-9_./-]*fas\.usda\.gov[A-Za-z0-9_./{}?=&-]*', t)))[:80]
                    except Exception as ex:
                        hits[ju] = str(ex)[:200]
                out["esrqs_api_strings"] = hits
        except Exception as ex:
            out[u] = {"error": str(ex)[:300]}
    for u in ("https://apps.fas.usda.gov/esrqs/api/commodities", "https://apps.fas.usda.gov/esrqs/api/esr/commodities",
              "https://apps.fas.usda.gov/OpenData/api/esr/commodities", "https://api.fas.usda.gov/api/esr/commodities"):
        try:
            r = requests.get(u, headers=dict(UA, Accept="application/json"), timeout=60)
            out[u] = {"status": r.status_code, "head": r.text[:800]}
        except Exception as ex:
            out[u] = {"error": str(ex)[:300]}
    with open(os.path.join(d, "probe.json"), "w") as fh: json.dump(out, fh, indent=1)

def probe_esrqs_js():
    d = os.path.join(DATA, "probe_usda"); os.makedirs(d, exist_ok=True)
    h = requests.get("https://apps.fas.usda.gov/esrqs/", headers=UA, timeout=60).text
    out = {}
    for j in re.findall(r'src="([^"]+\.js)"', h) + re.findall(r'import\("\./([^"]+\.js)"\)', h):
        t = requests.get("https://apps.fas.usda.gov/esrqs/" + j, headers=UA, timeout=60).text
        lits = sorted(set(m for m in re.findall(r'["\'`]([^"\'`\s]{3,140})["\'`]', t) if "/" in m and not m.startswith(("M", "m0", "<", "data:"))))
        ctx = [t[max(0, i.start() - 200): i.start() + 300] for i in re.finditer(r'esrqs/api|apiUrl|baseUrl|/api/', t)][:60]
        chunks = re.findall(r'"\./(chunk-[A-Za-z0-9]+\.js)"', t)
        out[j] = {"literals": lits[:600], "ctx": ctx, "chunks": chunks}
        for c in chunks[:40]:
            tc = requests.get("https://apps.fas.usda.gov/esrqs/" + c, headers=UA, timeout=60).text
            out[c] = {"literals": sorted(set(m for m in re.findall(r'["\'`]([^"\'`\s]{3,140})["\'`]', tc) if "/" in m))[:300],
                      "ctx": [tc[max(0, i.start() - 200): i.start() + 300] for i in re.finditer(r'apiUrl|baseUrl|/api/|http\.get|http\.post', tc)][:40]}
    with open(os.path.join(d, "esrqs_js.json"), "w") as fh: json.dump(out, fh, indent=1)

def probe_esrqs_api():
    d = os.path.join(DATA, "probe_usda"); os.makedirs(d, exist_ok=True)
    B = "https://apps.fas.usda.gov/esrqs/api"
    out = {}
    t = requests.get("https://apps.fas.usda.gov/esrqs/main-WLKZ33AV.js", headers=UA, timeout=60).text
    out["ctx"] = {k: [t[max(0, i.start() - 500): i.start() + 500] for i in re.finditer(re.escape(k), t)][:3]
                  for k in ("GetCsvFile", "WeeklyHistorialReportData", "GetTrendCsvFile", "GetExportsByMarketingYear", "ESRQueryStartDate", "Comparison5YearReport")}
    for path in ("/lookups/Commodities", "/lookups/GetWeekEndingDates", "/reports/GetLatestPublishedWeekEndingDate", "/lookups/ESRQueryStartDate",
                 "/reports/WeeklyHistorialReportData?WeekEndingDate=2026-11-26", "/reports/WeeklyHistorialReportData?WeekEndingDate=11/26/2026",
                 "/reports/WeeklyHighlightsData?WeekEndingDate=2026-11-26"):
        try:
            r = requests.get(B + path, headers=dict(UA, Accept="application/json"), timeout=90)
            out[path] = {"status": r.status_code, "ctype": r.headers.get("content-type"), "len": len(r.text), "head": r.text[:4000]}
        except Exception as ex:
            out[path] = {"error": str(ex)[:300]}
    with open(os.path.join(d, "esrqs_api.json"), "w") as fh: json.dump(out, fh, indent=1)

def probe_esrqs_csv():
    d = os.path.join(DATA, "probe_usda"); os.makedirs(d, exist_ok=True)
    B = "https://apps.fas.usda.gov/esrqs/api"
    out = {}
    t = requests.get("https://apps.fas.usda.gov/esrqs/main-WLKZ33AV.js", headers=UA, timeout=60).text
    out["ctx_token"] = [t[max(0, i.start() - 700): i.start() + 700] for i in re.finditer(r"tokenEndpoint", t)][:4]
    out["ctx_csv_caller"] = [t[max(0, i.start() - 900): i.start() + 300] for i in re.finditer(r"getCsvFile\$\(", t)][:4]
    out["ctx_anon"] = [t[max(0, i.start() - 400): i.start() + 400] for i in re.finditer(r"grant_type|anonymous|guest|public", t)][:8]
    com = requests.get(B + "/lookups/Commodities", headers=UA, timeout=60).json()
    out["commodities"] = [{k: c.get(k) for k in ("id", "commodityCode", "commodityName", "marketingYearTypeId", "myStartDate")} for c in com if c.get("commodityCode") in (801, 901, 902)]
    S = requests.Session(); S.headers.update(UA)
    tok = None
    for body in ({"grant_type": "client_credentials"}, {"grant_type": "password", "username": "public", "password": "public"}, {"grant_type": "anonymous"}):
        try:
            r = S.post("https://apps.fas.usda.gov/esrqs/token", data=body, timeout=60)
            out["token_" + body["grant_type"]] = {"status": r.status_code, "head": r.text[:500]}
            if r.status_code == 200 and "access_token" in r.text: tok = r.json()["access_token"]
        except Exception as ex:
            out["token_" + body["grant_type"]] = str(ex)[:300]
    ids = [c["id"] for c in out["commodities"]]
    for cid in ids[:1]:
        for ws, we in (("2026-11-01", "2026-11-26"), ("11/01/2026", "11/26/2026")):
            for fmt in ("csv", "CSV", "1"):
                u = f"{B}/reports/GetCsvFile?weekStartDate={ws}&weekEndDate={we}&commodityId={cid}&destinationCode=0&format={fmt}"
                for h in ({}, {"Authorization": "Bearer " + tok} if tok else None):
                    if h is None: continue
                    try:
                        r = S.get(u, headers=h, timeout=90)
                        out[u + (" +tok" if h else "")] = {"status": r.status_code, "ctype": r.headers.get("content-type"), "head": r.text[:1500]}
                    except Exception as ex:
                        out[u] = str(ex)[:300]
    with open(os.path.join(d, "esrqs_csv.json"), "w") as fh: json.dump(out, fh, indent=1)

def probe_esr_alt():
    d = os.path.join(DATA, "probe_usda"); os.makedirs(d, exist_ok=True)
    out = {}
    t = requests.get("https://apps.fas.usda.gov/esrqs/main-WLKZ33AV.js", headers=UA, timeout=60).text
    out["ctx_temp"] = [t[max(0, i.start() - 900): i.start() + 600] for i in re.finditer(r"tempTokenKey", t)][:6]
    out["ctx_tokenpost"] = [t[max(0, i.start() - 600): i.start() + 600] for i in re.finditer(r"tokenEndpoint,", t)][:4]
    for u in ("https://apps.fas.usda.gov/export-sales/h801.htm", "https://apps.fas.usda.gov/export-sales/h901.htm", "https://apps.fas.usda.gov/export-sales/esrd1.html",
              "https://apps.fas.usda.gov/export-sales/highlite.htm", "https://apps.fas.usda.gov/export-sales/cmmtys.htm",
              "https://apps.fas.usda.gov/opendatawebv2/api/esr/exports/commodityCode/901/allCountries/marketYear/2027",
              "https://apps.fas.usda.gov/opendatawebv2/api/esr/commodities", "https://apps.fas.usda.gov/opendatawebv2/home",
              "https://apps.fas.usda.gov/EXPORT-SALES/year2026/CAM%2011-26-26.pdf", "https://apps.fas.usda.gov/export-sales/year2026/"):
        try:
            r = requests.get(u, headers=UA, timeout=90)
            out[u] = {"status": r.status_code, "ctype": r.headers.get("content-type"), "len": len(r.content), "head": r.text[:2500] if "pdf" not in (r.headers.get("content-type") or "") else "pdf"}
        except Exception as ex:
            out[u] = {"error": str(ex)[:300]}
    with open(os.path.join(d, "esr_alt.json"), "w") as fh: json.dump(out, fh, indent=1)

def probe_esr_token():
    d = os.path.join(DATA, "probe_usda"); os.makedirs(d, exist_ok=True)
    t = requests.get("https://apps.fas.usda.gov/esrqs/main-WLKZ33AV.js", headers=UA, timeout=60).text
    out = {"ctx": [t[max(0, i.start() - 1200): i.start() + 400] for i in re.finditer(r"\.getAuthToken\(", t)][:6]}
    with open(os.path.join(d, "esr_token.json"), "w") as fh: json.dump(out, fh, indent=1)

def esrqs_session():
    S = requests.Session(); S.headers.update(UA)
    r = S.post("https://apps.fas.usda.gov/esrqs/token", data="client_id=eAuth_Client&client_secret=00000000-0000-0000-0000-00000000000000000000-0000-0000-0000-000000000000&grant_type=client_credentials",
               headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=60)
    r.raise_for_status()
    S.headers["Authorization"] = "Bearer " + r.json()["access_token"]
    return S

def probe_esr_csv2():
    d = os.path.join(DATA, "probe_usda"); os.makedirs(d, exist_ok=True)
    B = "https://apps.fas.usda.gov/esrqs/api"
    out = {}
    try:
        S = esrqs_session(); out["token"] = "ok"
    except Exception as ex:
        out["token"] = str(ex)[:300]; json.dump(out, open(os.path.join(d, "esr_csv2.json"), "w"), indent=1); return
    t = requests.get("https://apps.fas.usda.gov/esrqs/main-WLKZ33AV.js", headers=UA, timeout=60).text
    out["ctx_format"] = [t[max(0, i.start() - 300): i.start() + 300] for i in re.finditer(r"formatName", t)][:6]
    for path in ("/lookups/ActiveCountries?WeekEndingDate=11/26/2026", "/reports/GetLatestPublishedWeekEndingDate"):
        r = S.get(B + path, timeout=90); out[path] = {"status": r.status_code, "head": r.text[:1500]}
    for dest in ("", "0", "ALL", "-1"):
        for fmt in ("Grand Total", "Known", "1", "csv"):
            for ws, we in (("11/05/2026", "11/26/2026"), ("2026-11-05", "2026-11-26")):
                u = f"{B}/reports/GetCsvFile?weekStartDate={ws}&weekEndDate={we}&commodityId=15&destinationCode={dest}&format={fmt}"
                try:
                    r = S.get(u, timeout=120); out[u] = {"status": r.status_code, "ctype": r.headers.get("content-type"), "head": r.text[:1200]}
                    if r.status_code == 200 and len(r.text) > 200: break
                except Exception as ex:
                    out[u] = str(ex)[:200]
    r = requests.get("https://fgisonline.ams.usda.gov/ExportGrainReport/CY2026.csv", headers=UA, timeout=180)
    import io
    import pandas as pd
    df = pd.read_csv(io.StringIO(r.text), low_memory=False)
    df.columns = [c.strip() for c in df.columns]
    sb = df[df["Grain"].astype(str).str.strip().str.upper() == "SOYBEANS"]
    out["fgis"] = {"rows": len(df), "soy_rows": len(sb), "thursday_sample": sb["Thursday"].astype(str).head(5).tolist(), "grains": df["Grain"].astype(str).str.strip().value_counts().head(15).to_dict(),
                   "soy_by_week_t": (sb.groupby("Thursday")["Pounds"].sum() / 2204.62).round(0).tail(8).to_dict(), "cols": list(df.columns)[:25],
                   "sample": sb.head(3).iloc[:, :22].astype(str).to_dict("records")}
    with open(os.path.join(d, "esr_csv2.json"), "w") as fh: json.dump(out, fh, indent=1, default=str)

def usda_exports():
    """US soybean export inspections (FGIS certificate data, weekly by destination and port region) and
    export sales for soybeans and soybean meal (FAS ESRQS public query, weekly by destination)."""
    import io
    import pandas as pd
    d = os.path.join(DATA, "usda"); os.makedirs(d, exist_ok=True)
    log = {"run": dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%MZ")}
    # --- inspections ---
    ip = os.path.join(d, "inspections_soy.csv")
    old = pd.read_csv(ip, dtype={"week": str}) if os.path.exists(ip) else pd.DataFrame(columns=["week", "destination", "region", "tonnes"])
    this_year = dt.date.today().year
    years = [this_year] + ([this_year - 1] if not (old["week"].astype(str).str[:4] == str(this_year - 1)).any() else [])
    if dt.date.today().month == 1: years.append(this_year - 1)
    parts = [old[~old["week"].astype(str).str[:4].isin([str(y) for y in years])]]
    for y in sorted(set(years)):
        try:
            r = requests.get(f"https://fgisonline.ams.usda.gov/ExportGrainReport/CY{y}.csv", headers=UA, timeout=240); r.raise_for_status()
            df = pd.read_csv(io.StringIO(r.text), low_memory=False, dtype=str); df.columns = [c.strip() for c in df.columns]
            sb = df[df["Grain"].str.strip().str.upper() == "SOYBEANS"].copy()
            sb["tonnes"] = pd.to_numeric(sb["Pounds"], errors="coerce") / 2204.6226
            sb["week"] = pd.to_datetime(sb["Thursday"].str.strip(), format="%Y%m%d").dt.strftime("%Y-%m-%d")
            sb["destination"] = sb["Destination"].fillna("UNKNOWN").str.strip().str.title()
            sb["region"] = sb["AMS Reg"].fillna("").str.strip().str.title()
            parts.append(sb.groupby(["week", "destination", "region"], as_index=False)["tonnes"].sum().round(1))
            log[f"fgis_{y}"] = int(len(sb))
        except Exception as ex:
            log[f"fgis_{y}"] = "failed: " + str(ex)[:200]
    pd.concat(parts, ignore_index=True).sort_values(["week", "destination", "region"]).to_csv(ip, index=False)
    # --- export sales ---
    B = "https://apps.fas.usda.gov/esrqs/api"
    try:
        S = esrqs_session()
        cs = S.get(B + "/lookups/ActiveCountries?WeekEndingDate=" + dt.date.today().strftime("%m/%d/%Y"), timeout=90).json()
        codes = ",".join(str(c["countryCode"]) for c in cs)
        latest = S.get(B + "/reports/GetLatestPublishedWeekEndingDate", timeout=60).json()[:10]
        log["esr_latest"] = latest
        end = dt.date.fromisoformat(latest); start = end - dt.timedelta(days=7 * 82)
        fmts = ["Commodity/WeekEndingDate/ReportingMarketingYearName/Country", "Commodity/Country/WeekEndingDate/ReportingMarketingYearName"]
        for cid, code, name in ((14, 801, "soybeans"), (15, 901, "soymeal")):
            got = None
            for cparam in (str(cid), str(code)):
                for fmt in fmts:
                    for ds in (start.strftime("%m/%d/%Y"), start.isoformat()):
                        de = end.strftime("%m/%d/%Y") if "/" in ds else end.isoformat()
                        u = f"{B}/reports/GetCsvFile?weekStartDate={ds}&weekEndDate={de}&commodityId={cparam}&destinationCode={codes}&format={fmt}"
                        try:
                            r = S.get(u, timeout=300)
                            log[f"{name}|{cparam}|{fmt[:20]}|{ds}"] = [r.status_code, r.text[:300]]
                            if r.status_code == 200 and len(r.text) > 500:
                                got = r.text; break
                        except Exception as ex:
                            log[f"{name}|{cparam}|{fmt[:20]}|{ds}"] = str(ex)[:200]
                    if got: break
                if got: break
            if got:
                with open(os.path.join(d, f"esr_{name}.csv"), "w") as fh: fh.write(got)
    except Exception as ex:
        log["esr"] = "failed: " + str(ex)[:300]
    with open(os.path.join(d, "usda_exports_log.json"), "w") as fh: json.dump(log, fh, indent=1)
    return log

def main(mode):
    if mode == "bernama_debug":
        d = os.path.join(DATA, "probe"); os.makedirs(d, exist_ok=True)
        r = requests.get("https://www.bernama.com/en/search.php?terms=CPO%20futures", headers=UA, timeout=40)
        links = re.findall(r'href="([^"]*news\.php\?id=\d+)"[^>]*>([^<]{0,120})', r.text)
        out = {"links": links[:12]}
        if links:
            u = links[0][0] if links[0][0].startswith("http") else "https://www.bernama.com/en/market/" + links[0][0]
            a_ = requests.get(u, headers=UA, timeout=40)
            out["status"] = a_.status_code; out["len"] = len(a_.text)
            t = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", a_.text))
            i0 = t.find("RM4"); out["excerpt"] = t[max(0, i0 - 1500): i0 + 2500]
        json.dump(out, open(os.path.join(d, "bernama_debug.json"), "w"), indent=1)
        return
    if mode == "probe_usda":
        probe_usda_exports(); return
    if mode == "probe_esrqs":
        probe_esrqs_js(); return
    if mode == "probe_esrqs_api":
        probe_esrqs_api(); return
    if mode == "probe_esrqs_csv":
        probe_esrqs_csv(); return
    if mode == "probe_esr_alt":
        probe_esr_alt(); return
    if mode == "probe_esr_token":
        probe_esr_token(); return
    if mode == "probe_esr_csv2":
        probe_esr_csv2(); return
    if mode == "ams_agenergy":
        print(json.dumps(ams_agenergy(), indent=1)); return
    if mode == "delivery_data":
        print(json.dumps(delivery_data(), indent=1)); return
    if mode == "faostat_palm":
        print(json.dumps(faostat_palm(), indent=1)); return
    if mode == "magyp_djve_hist":
        print(json.dumps(magyp_djve_hist())[:3000]); return
    if mode == "magyp_djve":
        print(json.dumps(magyp_djve(), ensure_ascii=False)[:3000]); return
    if mode == "bmd_curve_probe":
        print(json.dumps(bmd_curve_probe(), ensure_ascii=False)[:3000]); return
    if mode == "snap":
        print(json.dumps(perf_snap(), default=str)[:3000]); return
    if mode == "gasoil_probe":
        print(json.dumps(gasoil_probe(), ensure_ascii=False)[:3000]); return
    if mode == "daily_hist":
        print(json.dumps(daily_hist())[:2000]); return
    if mode == "discovery3":
        print(json.dumps(discovery3())[:2000]); return
    if mode == "discovery2":
        print(json.dumps(discovery2(), ensure_ascii=False, default=str)[:3000]); return
    if mode == "discovery":
        print(json.dumps(discovery(), default=str)[:3000]); return
    if mode == "lead_ar":
        print(json.dumps(lead_ar(), indent=1)); return
    if mode == "lead_data":
        print(json.dumps(lead_data(), indent=1, default=str)[:4000]); return
    if mode == "price_hist":
        print(json.dumps(price_hist(), indent=1, default=str)[:4000]); return
    if mode == "palm_prices":
        print(json.dumps(palm_prices(), indent=1)[:4000]); return
    if mode == "palm_hist":
        print(json.dumps(palm_hist(), indent=1)[:4000]); return
    if mode == "roni":
        print(json.dumps(roni(), indent=1)[:4000]); return
    if mode == "climate_hist":
        print(json.dumps(climate_hist(), indent=1)[:3000]); return
    if mode == "usda_exports":
        print(usda_exports()); return
    if mode == "cme_delivery":
        print(json.dumps(cme_delivery_reports(), indent=1)); return
    if mode == "tanker":
        for name, fn in (("tc14_weekly", lambda: tc14_weekly(backfill=True)), ("optima_clean_daily", lambda: optima_clean_daily(backfill=True)), ("bunker_g20_history", bunker_g20_history), ("mabux_global", lambda: mabux_global(backfill=True))):
            try:
                print(name, fn())
            except Exception as e:
                print(name, "failed", e)
        return
    if mode == "pfl_palm":
        for name, fn in (("pfl_rin_recap", pfl_rin_recap), ("bernama_cpo_curve", bernama_cpo_curve)):
            try:
                fn(); print(name, "ok")
            except Exception as e:
                print(name, "failed", e)
        return
    if mode == "pfl_reparse":
        print(pfl_reparse()); return
    if mode == "pfl_backfill":
        print(pfl_rin_backfill(max_pdfs=700)); return
    if mode == "probe_pfl":
        probe_pfl_bursa(); return
    if mode == "official":
        for name, fn in (("ec_taxud_vegoil", ec_taxud_vegoil), ("ec_oilseed_prices", ec_oilseed_prices), ("usda_psd_oils", usda_psd_oils), ("nass_fats_oils", nass_fats_oils), ("eia_biofuel_feedstock", eia_biofuel_feedstock)):
            try:
                fn(); print(name, "ok")
            except Exception as e:
                print(name, "failed", e)
        return
    if mode == "sunoil":
        for name, fn in (("probe_sun_lineups", probe_sun_lineups), ("sunoil_eurostat", sunoil_eurostat), ("sunoil_comtrade", sunoil_comtrade)):
            try:
                fn()
            except Exception as e:
                print(name, "failed", e)
        return
    if mode == "probe_epa":
        probe_epa_qlik(); return
    if mode == "probe3":
        probe3(); return
    if mode == "options":
        print(cme_soyoil_options()); return
    if mode == "cme_opt2":
        probe_cme_opt2(); return
    if mode == "build2":
        for name, fn in (("bunkers", bunkers), ("epa_rin_prices", epa_rin_prices), ("climate", climate_indices), ("cme_opt_probe", probe_cme_options)):
            try:
                r = fn(); print(name, r)
                if name == "bunkers":
                    with open(os.path.join(DATA, "probe3", "bunkers_test.json"), "w") as fh: json.dump(r, fh)
            except Exception as ex:
                import traceback; os.makedirs(os.path.join(DATA, "probe3"), exist_ok=True)
                with open(os.path.join(DATA, "probe3", f"{name}_error.txt"), "w") as fh: fh.write(traceback.format_exc()[-2000:])
        return
    if mode == "epa_gen":
        try: epa_generation_detail()
        except Exception as ex:
            import traceback; os.makedirs(os.path.join(DATA, "rins"), exist_ok=True)
            with open(os.path.join(DATA, "rins", "epa_generation_error.txt"), "w") as fh: fh.write(traceback.format_exc()[-3000:])
        return
    if mode == "investing":
        investing_history(); return
    if mode == "probe2":
        probe_second_month(); return
    if mode == "emts":
        n = emts_generation()
        with open(os.path.join(DATA, "rins", "emts_status.json"), "w") as fh: json.dump({"files": n}, fh)
        return
    if mode == "probe_oi":
        errs = {}
        try: append_csv(os.path.join(DATA, "cot_agri_fo.csv"), cot_agri("kh3c-gbw2"), key="key")
        except Exception as ex: errs["fo"] = str(ex)[:300]
        try: cme_volume_oi()
        except Exception as ex: errs["cme"] = str(ex)[:300]
        with open(os.path.join(DATA, "probe_oi_errors.json"), "w") as fh: json.dump(errs, fh, indent=1)
        return
    if mode == "probe_br":
        probe_brazil()
        errs = {}
        for f in (paranagua_lineup, santos_lineup, comexstat_ports):
            try: f()
            except Exception as ex: errs[f.__name__] = str(ex)[:300]
        with open(os.path.join(DATA, "probe_br", "errors.json"), "w") as fh: json.dump(errs, fh, indent=1)
        return
    now = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M")
    status, latest = {"run_utc": now, "mode": mode, "errors": {}}, {}
    rng = "2y" if mode == "backfill" else "10d"
    symbols = CONTINUOUS + FX + AGRI + FREIGHT + contract_symbols()
    for s in symbols:
        try:
            snap, daily = yahoo_chart(s, "1d", rng)
            latest[s] = snap
            append_csv(os.path.join(DATA, "daily", s.replace("=", "_").replace(".", "_") + ".csv"), daily)
            if mode != "backfill" and s in CONTINUOUS + contract_symbols()[:1]:
                _, intraday = yahoo_chart(s, "30m", "5d")
                append_csv(os.path.join(DATA, "intraday", s.replace("=", "_").replace(".", "_") + ".csv"), intraday)
        except Exception as e:
            status["errors"][s] = str(e)[:200]
        time.sleep(1.0)
    try:
        hf = parse_sina_hf(sina_raw(list(SINA_HF)))
        latest["_sina_futures"] = hf
        append_csv(os.path.join(DATA, "sina_futures.csv"), [{"time_utc": now, **{f"{k}_last": v["last"] for k, v in hf.items()}, **{f"{k}_prev": v["prev_settle"] for k, v in hf.items()}}])
    except Exception as e:
        status["errors"]["sina_futures"] = str(e)[:200]
    try:
        fx = parse_sina_fx(sina_raw(SINA_FX))
        latest["_sina_fx"] = fx
    except Exception as e:
        status["errors"]["sina_fx"] = str(e)[:200]
    try:
        dce = sina(list(SINA))
        latest["_dalian"] = dce
        append_csv(os.path.join(DATA, "dalian.csv"),
                   [{"time_utc": now, **{f"{c}_last": v.get("last") for c, v in dce.items()}, **{f"{c}_prev_settle": v.get("prev_settle") for c, v in dce.items()}}])
    except Exception as e:
        status["errors"]["dalian"] = str(e)[:200]
    for name, (kind, sym) in SINA_KLINE.items():
        try:
            rows = sina_kline(kind, sym)
            if mode != "backfill":
                rows = rows[-15:]
            append_csv(os.path.join(DATA, "daily", name + ".csv"), rows)
        except Exception as e:
            status["errors"]["kline_" + name] = str(e)[:200]
    try:
        rows = cot()
        append_csv(os.path.join(DATA, "cot_disaggregated.csv"), rows, key="key")
    except Exception as e:
        status["errors"]["cot"] = str(e)[:200]
    try:
        rows = cot_agri()
        append_csv(os.path.join(DATA, "cot_agri.csv"), rows, key="key")
    except Exception as e:
        status["errors"]["cot_agri"] = str(e)[:200]
    try:
        rows = cot_agri("kh3c-gbw2")
        append_csv(os.path.join(DATA, "cot_agri_fo.csv"), rows, key="key")
    except Exception as e:
        status["errors"]["cot_agri_fo"] = str(e)[:200]
    if dt.datetime.utcnow().minute < 15:
        try:
            cme_volume_oi()
        except Exception as e:
            status["errors"]["cme_volume_oi"] = str(e)[:200]
    try:
        rows, misses = euronext_cot(mode)
        append_csv(os.path.join(DATA, "euronext_cot.csv"), rows, key="key")
        if misses:
            status["euronext_cot_misses"] = misses
    except Exception as e:
        status["errors"]["euronext_cot"] = str(e)[:200]
    try:
        ep = euronext_prices()
        append_csv(os.path.join(DATA, "euronext_prices.csv"), [{"key": f"{r['price_date']}_{r['product']}_{r['delivery']}", **r} for r in ep], key="key")
    except Exception as e:
        status["errors"]["euronext_prices"] = str(e)[:200]
    try:
        nb = nabsa_reports()
        append_csv(os.path.join(DATA, "lineups", "nabsa_sailed.csv"), nb["sailed"], key="key")
        lu = [dict(r, key=r["key"] + "|" + str(r["issue"])) for r in nb["lineup"]]
        append_csv(os.path.join(DATA, "lineups", "nabsa_lineup.csv"), lu, key="key")
        status["nabsa_rows"] = {"sailed": len(nb["sailed"]), "lineup": len(nb["lineup"]), "unparsed_examples": nb["bad"][:15]}
    except Exception as e:
        status["errors"]["nabsa"] = str(e)[:200]
    if mode in ("backfill", "probe") or dt.datetime.utcnow().minute < 15:
        try:
            investing_history()
        except Exception as e:
            status["errors"]["investing_history"] = str(e)[:200]
        for name, fn in (("paranagua_lineup", paranagua_lineup), ("santos_lineup", santos_lineup), ("bernama_cpo_curve", bernama_cpo_curve)):
            try:
                fn()
            except Exception as e:
                status["errors"][name] = str(e)[:200]
    # US export inspections (Mon ~16:00 UTC) and export sales (Thu 13:30 UTC): once a day, plus a late run on those release days
    try:
        ulog = os.path.join(DATA, "usda", "usda_exports_log.json")
        last_u = json.load(open(ulog)).get("run", "") if os.path.exists(ulog) else ""
        now_u = dt.datetime.utcnow()
        release_slot = now_u.strftime("%Y-%m-%dT") + ("17" if now_u.weekday() in (0, 3) and now_u.hour >= 17 else "06")
        if mode in ("backfill", "daily") or (now_u.hour >= 6 and last_u[:13] < release_slot):
            usda_exports()
    except Exception as e:
        status["errors"]["usda_exports"] = str(e)[:200]
    # CME soybean oil registrar receipts and delivery notices: hourly (files change once or twice a day; unchanged files are skipped)
    if mode in ("cme_delivery", "backfill", "daily") or dt.datetime.utcnow().minute < 15:
        try:
            status["cme_delivery"] = cme_delivery_reports()
        except Exception as e:
            status["errors"]["cme_delivery"] = str(e)[:200]
    try:
        dlog = os.path.join(DATA, "cme_delivery", "delivery_log.json")
        last_s = json.load(open(dlog)).get("run", "") if os.path.exists(dlog) else ""
        if mode == "daily" or last_s[:10] < dt.datetime.utcnow().strftime("%Y-%m-%d"):
            delivery_data()
    except Exception as e:
        status["errors"]["sofr"] = str(e)[:200]
    try:
        af = os.path.join(DATA, "usda", "ams_crude_soyoil_weekly.csv")
        now_a = dt.datetime.utcnow()
        last_a = open(af).read().strip().splitlines()[-1].split(",")[0] if os.path.exists(af) else ""
        due = (now_a.weekday() == 4 and now_a.hour >= 21) or now_a.weekday() in (5, 6, 0)
        if mode == "daily" or (due and last_a < (now_a.date() - dt.timedelta(days=(now_a.weekday() - 4) % 7)).isoformat()):
            ams_agenergy(start=(now_a.date() - dt.timedelta(days=21)).isoformat())
    except Exception as e:
        status["errors"]["ams_agenergy"] = str(e)[:200]
    marker = os.path.join(DATA, "daily_last_run.txt")
    today_s = dt.datetime.utcnow().strftime("%Y-%m-%d")
    last_daily = open(marker).read().strip() if os.path.exists(marker) else ""
    if mode in ("backfill", "probe", "daily") or (dt.datetime.utcnow().hour >= 6 and last_daily != today_s):
        with open(marker, "w") as fh:
            fh.write(today_s)
        for name, fn in (("indec", indec_exports), ("comexstat", comexstat_exports), ("comexstat_ports", comexstat_ports), ("emts_generation", emts_generation), ("epa_generation_detail", epa_generation_detail), ("epa_rin_prices", epa_rin_prices), ("climate", climate_indices), ("cme_options", cme_soyoil_options), ("sunoil_eurostat", sunoil_eurostat), ("sunoil_comtrade", sunoil_comtrade), ("usda_psd_oils", usda_psd_oils), ("nass_fats_oils", nass_fats_oils), ("eia_biofuel_feedstock", eia_biofuel_feedstock), ("ec_taxud_vegoil", ec_taxud_vegoil), ("ec_oilseed_prices", ec_oilseed_prices), ("pfl_rin_recap", pfl_rin_recap), ("indec_countries", indec_country_probe), ("eurostat_uco", eurostat_uco), ("census_uco", census_uco), ("comtrade_us_uco", comtrade_us_uco), ("tc14_weekly", tc14_weekly), ("optima_clean_daily", optima_clean_daily), ("fis_tc14_ffa", fis_tc14_ffa), ("bunker_g20_history", bunker_g20_history), ("mabux_global", mabux_global)):
            try:
                fn()
            except Exception as e:
                status["errors"][name] = str(e)[:200]
    try:
        _bf = os.path.join(DATA, "rins", "pfl_backfill.json")
        if not (os.path.exists(_bf) and json.load(open(_bf)).get("done")):
            pfl_rin_backfill()
    except Exception as e:
        status["errors"]["pfl_backfill"] = str(e)[:200]
    try:
        b = bunkers()
        latest["_bunkers"] = b
        append_csv(os.path.join(DATA, "bunkers.csv"), [{"time_utc": now, **b}])
    except Exception as e:
        status["errors"]["bunkers"] = str(e)[:200]
    try:
        bdi = baltic_headline()
        append_csv(os.path.join(DATA, "freight.csv"), [{"time_utc": now, "bdi_headline": bdi}])
    except Exception as e:
        status["errors"]["bdi"] = str(e)[:200]
    if mode == "backfill":
        try:
            status["euronext_found"] = euronext_probe()
        except Exception as e:
            status["errors"]["euronext"] = str(e)[:200]
    try:
        p = palm_fob()
        latest["_palm_fob"] = p
        append_csv(os.path.join(DATA, "palm_fob.csv"), [{"time_utc": now, **p}])
    except Exception as e:
        status["errors"]["palm_fob"] = str(e)[:200]
    sp = spreads(latest)
    latest["_spreads"] = sp
    flat = {k: v for k, v in sp.items() if k != "inputs"}
    flat.update({f"in_{k}": v for k, v in (sp.get("inputs") or {}).items()})
    append_csv(os.path.join(DATA, "spreads.csv"), [{"time_utc": now, **flat}])
    try:
        latest["_percentiles"] = percentiles()
        with open(os.path.join(DATA, "percentiles.json"), "w") as fh:
            json.dump(latest["_percentiles"], fh, indent=1)
    except Exception as e:
        status["errors"]["percentiles"] = str(e)[:200]
    with open(os.path.join(DATA, "latest.json"), "w") as fh:
        json.dump(latest, fh, indent=1, ensure_ascii=False)
    status["ok"] = len([k for k in latest if not k.startswith("_")])
    with open(os.path.join(DATA, "status.json"), "w") as fh:
        json.dump(status, fh, indent=1)
    print(json.dumps(status, indent=1))

if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "update")
