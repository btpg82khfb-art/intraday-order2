"""Keeps BSE 'Award of Order / Receipt of Order' announcements for stocks that
Zerodha allows for intraday (MIS), adds Moneycontrol news and its Stocks to Watch
picks, and writes docs/data.json for the phone page."""
import csv, io, json, os, time
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import mc

try:
    from curl_cffi import requests as http  # looks like Chrome to the bot filters
    KW, UA = {"impersonate": "chrome"}, {}
except ImportError:
    import requests as http
    KW = {}
    UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"}

IST = ZoneInfo("Asia/Kolkata")
OUT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "data.json")
BSE = {"Referer": "https://www.bseindia.com/", "Origin": "https://www.bseindia.com",
       "Accept": "application/json, text/plain, */*", **UA}
errors = []


def get(url, headers=None, params=None, tries=3):
    last = ""
    for i in range(tries):
        try:
            r = http.get(url, headers=headers or UA, params=params, timeout=40, **KW)
            if r.status_code == 200:
                return r
            last = f"HTTP {r.status_code}"
        except Exception as e:
            last = str(e)[:100]
        if i < tries - 1:
            time.sleep(3 * (i + 1))
    raise RuntimeError(f"{url.split('?')[0]} -> {last}")


def jget(*a, **k):
    r = get(*a, **k)
    try:
        return r.json()
    except Exception:
        raise RuntimeError(f"{a[0].split('?')[0]} -> reply was not JSON (blocked?)")


def safe(label, fn, default, quiet=False):
    try:
        return fn()
    except Exception as e:
        print(f"{label}: {e}")
        if not quiet:
            errors.append(f"{label}: {e}")
        return default


def pick(d, *keys):
    for k in keys:
        if d.get(k):
            return d[k]
    return ""


def when(x):
    for k in ("DissemDT", "NEWS_DT", "DT_TM"):
        try:
            return datetime.fromisoformat(str(x.get(k))[:19]).replace(tzinfo=IST)
        except ValueError:
            pass
    return None


def announcements(since, now):
    rows, page, total = {}, 1, 1
    while page <= min(total, 10):
        j = jget("https://api.bseindia.com/BseIndiaAPI/api/AnnSubCategoryGetData/w", BSE, {
            "pageno": page, "strCat": "Company Update",
            "strPrevDate": since.strftime("%Y%m%d"), "strScrip": "", "strSearch": "P",
            "strToDate": now.strftime("%Y%m%d"), "strType": "C",
            "subcategory": "Award of Order / Receipt of Order"})
        t = j.get("Table") or []
        for x in t:
            rows[x.get("NEWSID")] = x
        total = int(t[0].get("TotalPageCnt") or 1) if t else 0
        page += 1
        time.sleep(1)
    return list(rows.values())


def scrip_master():  # optional: gives ISIN and BSE symbol for each scrip code
    j = jget("https://api.bseindia.com/BseIndiaAPI/api/ListofScripData/w", BSE,
             {"Group": "", "Scripcode": "", "industry": "", "segment": "Equity", "status": "Active"})
    j = j if isinstance(j, list) else j.get("Table", [])
    return {str(x.get("SCRIP_CD")): x for x in j}


def nse_isins():  # optional: ISIN -> NSE symbol
    last = None
    for u in ("https://nsearchives.nseindia.com/content/equities/EQUITY_L.csv",
              "https://archives.nseindia.com/content/equities/EQUITY_L.csv"):
        try:
            out = {}
            for r in csv.DictReader(io.StringIO(get(u, tries=2).text)):
                r = {(k or "").strip(): (v or "").strip() for k, v in r.items()}
                out[r.get("ISIN NUMBER")] = r.get("SYMBOL")
            if out:
                return out
        except Exception as e:
            last = e
    raise last or RuntimeError("empty list")


def zerodha_names():  # NSE symbol -> company name
    out = {}
    for r in csv.DictReader(io.StringIO(get("https://api.kite.trade/instruments/NSE",
                                            {"X-Kite-Version": "3", **UA}).text)):
        if r.get("instrument_type") == "EQ" and r.get("name"):
            out[r["tradingsymbol"].upper()] = r["name"]
    if not out:
        raise RuntimeError("list was empty")
    return out


def zerodha_mis():  # NSE symbol -> intraday leverage
    j = jget("https://api.kite.trade/margins/equity", {"X-Kite-Version": "3", **UA})
    j = j if isinstance(j, list) else j.get("data", [])
    out = {}
    for r in j:
        sym = (r.get("tradingsymbol") or "").upper()
        x = r.get("mis_multiplier")
        if x is None and r.get("mis_margin"):
            x = 100 / float(r["mis_margin"])
        if sym and x and float(x) > 0:
            out[sym] = round(float(x), 1)
    if not out:
        raise RuntimeError("list was empty")
    return out


def main():
    now = datetime.now(IST)
    d = now.date() - timedelta(days=1)
    while d.weekday() > 4:  # back to the last weekday, since its 3:30 pm close
        d -= timedelta(days=1)
    since = datetime.combine(d, dtime(15, 30), IST)

    ann = safe("BSE announcements", lambda: announcements(since, now), None)
    mis = safe("Zerodha intraday list", zerodha_mis, {})
    names = safe("Zerodha symbol list", zerodha_names, {})
    master = safe("BSE company list", scrip_master, {}, quiet=True)
    isin = safe("NSE ISIN list", nse_isins, {}, quiet=True)

    try:
        with open(OUT, encoding="utf-8") as f:
            old = json.load(f)
    except Exception:
        old = {}
    tradable, excluded = old.get("tradable", []), old.get("excluded", [])

    if ann is not None and mis and names:  # only replace the lists when inputs are good
        exact = {}
        for s in sorted(names, key=lambda s: ("-" in s, s)):
            exact.setdefault(mc.norm(names[s]), s)
        tradable, excluded, unmapped = [], [], 0
        for x in sorted(ann, key=lambda r: when(r) or since, reverse=True):
            t = when(x)
            if t and t < since:
                continue
            code = str(x.get("SCRIP_CD"))
            m = master.get(code, {})
            nm = mc.clean(x.get("SLONGNAME")) or pick(m, "Scrip_Name", "SCRIP_NAME") or code
            cands = [str(s).upper() for s in (isin.get(pick(m, "ISIN_NUMBER", "ISIN")),
                                              exact.get(mc.norm(nm)), pick(m, "scrip_id", "SCRIP_ID")) if s]
            sym = next((s for s in cands if s in mis), cands[0] if cands else code)
            more, head = mc.clean(x.get("MORE")), mc.clean(x.get("HEADLINE"))
            att = x.get("ATTACHMENTNAME")
            item = {
                "name": nm, "symbol": sym,
                "time": t.isoformat(timespec="minutes") if t else None,
                "text": (more if len(more) > len(head) else head)[:320],
                "pdf": ("https://www.bseindia.com/xml-data/corpfiling/AttachLive/" + att) if att
                       else x.get("NSURL"),
                "bse": f"https://www.bseindia.com/stock-share-price/x/y/{code}/",
            }
            if sym in mis:
                item["mis"] = mis[sym]
                tradable.append(item)
            else:
                unmapped += 0 if cands else 1
                item["why"] = ("Not allowed for intraday on Zerodha" if cands
                               else "Company not matched to a trading symbol")
                excluded.append(item)
        if ann and unmapped == len(excluded) and not tradable:
            errors.append("No announcement could be matched to a symbol: BSE field names may have changed")

    heads = safe("Moneycontrol news", lambda: mc.headlines(lambda u: get(u, tries=1)), [])
    pk, prev = None, old.get("picks")
    try:
        if not (prev and now - datetime.fromisoformat(prev["found"]) < timedelta(hours=36)):
            prev = None
    except Exception:
        prev = None
    if names and mis:
        pk = safe("Moneycontrol stocks to watch",
                  lambda: mc.picks(lambda u: get(u, tries=2), heads, names, mis, prev), None)
    if pk is None:
        pk = old.get("picks")
    elif not pk["mentioned"]:
        errors.append("Moneycontrol: article read but no companies recognised")

    pick_syms = {p["symbol"] for p in (pk or {}).get("items", [])}
    bse_syms = {x["symbol"] for x in tradable}
    for x in tradable:
        x["news"] = mc.news_for([x["name"], names.get(x["symbol"], "")], x["symbol"], heads) if heads else x.get("news", [])
        x["also"] = "Also in Moneycontrol picks" if x["symbol"] in pick_syms else ""
    others = [h for h in heads if h["u"] != (pk or {}).get("url")]  # the picks article is linked already
    for p in (pk or {}).get("items", []):
        p["news"] = mc.news_for([p["name"]], p["symbol"], others) if heads else p.get("news", [])
        p["also"] = "Also a BSE order win" if p["symbol"] in bse_syms else ""

    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump({"checked": now.isoformat(timespec="minutes"),
                   "since": since.isoformat(timespec="minutes"),
                   "errors": errors, "tradable": tradable, "excluded": excluded, "picks": pk},
                  f, ensure_ascii=False, indent=1)
    print(f"tradable={len(tradable)} excluded={len(excluded)} picks={len((pk or {}).get('items', []))} errors={errors}")


if __name__ == "__main__":
    main()
