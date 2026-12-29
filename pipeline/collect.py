#!/usr/bin/env python3
"""Corruption watch collector (version 2).

Sources (all optional, set in the config files):
  - GDELT DOC API   (gdelt.json)   an open index of news articles; gives headline, link, outlet, date
  - RSS feeds       (feeds.json)   any outlet feed you are allowed to read
  - CSV import      (--import-csv) any list you made yourself: date, headline, url, outlet

Every article found is listed. Nothing is thrown away because it looks doubtful: each item gets
status "unvalidated" until a person marks it. Validation works through a spreadsheet:
  1. open site/data/validation-sheet.csv (written on every run)
  2. fill the status column (validated / rejected), and optionally place_fixed ("City, Province"), type, stage
  3. save it as pipeline/validated.csv in the repository; the next run applies it

Only headline, link, date and outlet are stored. Run a few times a day at most.

Usage:  python3 collect.py                          # normal run
        python3 collect.py --backfill-days 90       # first run: look back 90 days (GDELT keeps about 3 months)
        python3 collect.py --gdelt-file x.json      # test with a saved GDELT response
        python3 collect.py --file x.xml             # test with a saved RSS file
        python3 collect.py --import-csv list.csv    # add your own list
"""
import csv, json, os, re, sys, time, hashlib, unicodedata, datetime, urllib.request, urllib.parse
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from pathlib import Path

HERE = Path(__file__).parent
UA = "CorruptionWatchPrototype/0.2 (contact: set-your-email@example.org)"
KEEP_DAYS = 1200
NATIONAL = ("inquirer.net", "mb.com.ph", "philstar.com", "rappler.com", "gmanetwork.com", "abs-cbn.com", "pna.gov.ph",
            "bworldonline.com", "manilatimes.net", "tribune.net.ph", "businessmirror.com.ph", "pcij.org", "manilastandard.net",
            "cnnphilippines.com", "news.abs-cbn.com", "politiko.com.ph", "interaksyon.philstar.com")
REGIONAL = ("sunstar.com.ph", "mindanews.com", "visayandailystar.com", "bomboradyo.com", "pia.gov.ph", "brigada.ph", "dailyguardian.com.ph")

# ---- rules --------------------------------------------------------------------
RELEVANT = re.compile(r"\b(corrupt\w*|graft|malversation|plunder|ghost (?:project|flood|road|bridge|school)\w*|kickback\w*|"
    r"over-?pric\w+|anomal\w+|irregularit\w+|commission on audit|\bCOA\b|ombudsman|sandiganbayan|brib\w+|extortion|"
    r"unliquidated|substandard|flood[- ]control|ICI|ghost employee\w*|pork|overprice\w*|PhilGEPS|bid[- ]rigging|"
    r"misuse of (?:funds|public)|illegal(?:ly)? (?:disburse|spend)\w*|falsif\w+)\b", re.I)
CATS = [  # first match wins
    ("Bribery or extortion", r"brib\w+|extortion|kotong|payola"),
    ("Audit finding", r"commission on audit|\bCOA\b|unliquidated|audit"),
    ("Ghost or substandard project", r"ghost|substandard|incomplete project|non-?existent project"),
    ("Procurement irregularity", r"over-?pric\w+|procurement|bidding|bid[- ]rigging|PhilGEPS|contractor"),
    ("Graft or malversation", r"graft|malversation|plunder|kickback|misuse of|corrupt\w*|anomal\w+|irregularit\w+"),
]
STAGES = [  # first match wins, strongest evidence first
    ("Resolved", r"\bconvict\w+|\bacquit\w+|\bdismiss\w+ (?:the )?(?:case|charges?)|\bcleared\b|\bexonerat\w+"),
    ("Charged in court", r"\bcharged\b|\bindict\w+|\barraign\w+|sandiganbayan|\bfiles? (?:graft|plunder|malversation) (?:charges?|case)|\bwarrant\b"),
    ("Complaint filed", r"complaint|\bfiled (?:a )?case|\bpetition\b|\bombudsman\b|\binvestigat\w+|\bprobe\b"),
]
STOP_NAMES = {"real","pilar","rizal","bataan","mabini","talisay","carmen","victoria","santa","san","pio","norte","sur","oriental","occidental","city","island","islands"}

def norm(s):
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    s = re.sub(r"\bcity of ([a-z0-9 ]+)", r"\1 city", s)
    s = re.sub(r"\b(sta|sto)\.?(?=\s)", lambda m: "santa" if m.group(1) == "sta" else "santo", s)
    s = re.sub(r"[^a-z0-9 ]+", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s

def build_gazetteer(places):
    gaz = {}  # normalized name -> list of (level, c, p, r)
    for c, v in places["cities"].items():
        full = norm(v["n"])                       # e.g. 'quezon city', 'cebu city'
        bare = re.sub(r" city$", "", full)
        gaz.setdefault(full, []).append(("c", c, v["p"], v["r"]))
        if bare != full:                          # also reachable by the bare name, as a weaker match
            gaz.setdefault(bare, []).append(("c", c, v["p"], v["r"]))
    for p, v in places["provs"].items():
        gaz.setdefault(norm(v["n"]), []).append(("p", None, p, v["r"]))
    names = sorted((n for n in gaz if len(n) >= 4 and n not in STOP_NAMES), key=len, reverse=True)
    rx = re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(n) for n in names) + r")(?![a-z0-9])")
    return gaz, rx

def find_place(text, gaz, rx, places):
    """Return (r,p,c,confidence). c or p may be None. Uses the most specific unambiguous place."""
    t = " " + norm(text) + " "
    hits = []
    masked = t
    for m in rx.finditer(t):
        hits.append(m.group(1))
    hits = list(dict.fromkeys(hits))
    # drop names fully contained in a longer matched name (e.g. 'quezon' inside 'quezon city')
    hits = [h for h in hits if not any(h != o and h in o for o in hits)]
    provs_mentioned = {p for h in hits for (lv, c, p, r) in gaz[h] if lv == "p"}
    regs_mentioned = {r for h in hits for (lv, c, p, r) in gaz[h]}
    best = None
    for h in hits:
        cands = [x for x in gaz[h] if x[0] == "c"]
        if len(cands) == 1:
            best = cands[0]; conf = "high" if len(gaz[h]) == 1 else "medium"; break
        if len(cands) > 1:
            narrowed = [x for x in cands if x[2] in provs_mentioned]
            if len(narrowed) == 1:
                best = narrowed[0]; conf = "medium"; break
    if best:
        return best[3], best[2], best[1], conf
    for h in hits:
        pc = [x for x in gaz[h] if x[0] == "p"]
        if len(pc) == 1:
            return pc[0][3], pc[0][2], None, "medium"
    return None, None, None, "none"

def first(rules, text, default):
    for name, pat in rules:
        if re.search(pat, text, re.I):
            return name
    return default

# ---- sources ----------------------------------------------------------------------
def http_get(url, tries=4):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40) as r:
                return r.read()
        except Exception as e:
            code = getattr(e, "code", 0)
            wait = 60 * (i + 1) if code == 429 else 8   # "too many requests": wait longer each time
            print(f"  request problem ({e}); try {i+1}/{tries}, waiting {wait}s", file=sys.stderr)
            if i < tries - 1:
                time.sleep(wait)
    return None

def tier_of(domain):
    d = (domain or "").lower().removeprefix("www.")
    if any(d == x or d.endswith("." + x) for x in REGIONAL): return "Regional outlet"
    if any(d == x or d.endswith("." + x) for x in NATIONAL): return "National outlet"
    return "Other outlet"

def clean(t):
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", t or "")).strip()

def parse_rss(xml_bytes, outlet, tier):
    root = ET.fromstring(xml_bytes)
    for it in root.iter("item"):
        g = lambda tag: (it.findtext(tag) or "").strip()
        try:
            d = parsedate_to_datetime(g("pubDate")).astimezone(datetime.timezone(datetime.timedelta(hours=8))).date().isoformat()
        except Exception:
            d = datetime.date.today().isoformat()
        yield dict(title=clean(g("title")), desc=clean(g("description"))[:400], url=g("link"), date=d, outlet=outlet, tier=tier)

def parse_gdelt(obj):
    for a in (obj or {}).get("articles", []) or []:
        sd = a.get("seendate", "")
        try:
            d = datetime.datetime.strptime(sd[:8], "%Y%m%d").date().isoformat()
        except Exception:
            d = datetime.date.today().isoformat()
        dom = a.get("domain", "")
        yield dict(title=clean(a.get("title", "")), desc="", url=a.get("url", ""), date=d, outlet=dom, tier=tier_of(dom))

FAILED = []

def gdelt_window(cfg, q, start, end, depth=0):
    """One query over [start, end). If GDELT returns its maximum (250), split the window and ask again."""
    full = f"{q} sourcecountry:{cfg.get('sourcecountry','philippines')} sourcelang:{cfg.get('sourcelang','english')}"
    params = dict(query=full, mode="ArtList", maxrecords=250, format="json", sort="DateAsc",
                  startdatetime=start.strftime("%Y%m%d%H%M%S"), enddatetime=end.strftime("%Y%m%d%H%M%S"))
    raw = http_get("https://api.gdeltproject.org/api/v2/doc/doc?" + urllib.parse.urlencode(params))
    time.sleep(cfg.get("pause_seconds", 10))
    if not raw:
        FAILED.append(dict(q=q, s=start.isoformat(), e=end.isoformat()))   # tried again on the next run
        return []
    try:
        obj = json.loads(raw)
    except Exception:
        print("  GDELT answered with text, not data:", raw[:120], file=sys.stderr)
        return []
    arts = list(parse_gdelt(obj))
    if len(arts) >= 250 and (end - start) > datetime.timedelta(hours=6) and depth < 6:
        mid = start + (end - start) / 2
        return gdelt_window(cfg, q, start, mid, depth + 1) + gdelt_window(cfg, q, mid, end, depth + 1)
    return arts

def gdelt_items(cfg, days):
    end = datetime.datetime.now(datetime.timezone.utc).replace(microsecond=0, tzinfo=None)
    t = end - datetime.timedelta(days=days)
    step = datetime.timedelta(days=cfg.get("window_days", 7))
    while t < end:
        w_end = min(t + step, end)
        for q in cfg["queries"]:
            print(f"GDELT {t:%Y-%m-%d} to {w_end:%Y-%m-%d}: {q[:50]}...", file=sys.stderr)
            yield from gdelt_window(cfg, q, t, w_end)
        t = w_end

def csv_items(path):
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            url = row.get("url", "").strip()
            dom = urllib.parse.urlparse(url).netloc
            yield dict(title=clean(row.get("headline") or row.get("title", "")), desc="", url=url,
                       date=(row.get("date") or datetime.date.today().isoformat())[:10], outlet=row.get("outlet") or dom, tier=tier_of(dom))

def tokens(s):
    return {w for w in re.findall(r"[a-z0-9]+", s.lower()) if len(w) > 3}

STRONG = re.compile(r"corrupt|graft|malversation|plunder|ghost|kickback|overpric|ombudsman|sandiganbayan|brib|flood control|COA|audit", re.I)

# ---- validation overrides ---------------------------------------------------------------
CAT_NAMES = ["Ghost or substandard project", "Procurement irregularity", "Graft or malversation", "Audit finding", "Bribery or extortion"]
STAGE_NAMES = ["Allegation", "Complaint filed", "Charged in court", "Resolved"]

def load_overrides():
    p = HERE / "validated.csv"
    out = {}
    if p.exists():
        with open(p, newline="", encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                u = (row.get("url") or "").strip()
                if u and (row.get("status") or "").strip().lower() in ("validated", "rejected"):
                    out[u] = {k: (row.get(k) or "").strip() for k in ("status", "place_fixed", "type", "stage")}
                    out[u]["status"] = out[u]["status"].lower()
    return out

def apply_override(e, ov, gaz, rx, places):
    for u in e.get("urls", [e["url"]]):
        o = ov.get(u)
        if not o:
            continue
        e["status"] = o["status"]
        if o["place_fixed"]:
            r, p, c, conf = find_place(o["place_fixed"], gaz, rx, places)
            if p:
                e["r"], e["p"], e["c"], e["conf"] = r, p, c, "checked by hand"
        if o["type"] in CAT_NAMES: e["cat"] = o["type"]
        if o["stage"] in STAGE_NAMES: e["st"] = o["stage"]
        return

def place_label(e, places):
    if e.get("c"): return f"{places['cities'][e['c']]['n']}, {places['provs'][e['p']]['n']}"
    if e.get("p"): return places["provs"][e["p"]]["n"]
    return ""

# ---- main -----------------------------------------------------------------------------
def main():
    argv = sys.argv
    arg = lambda name: argv[argv.index(name) + 1] if name in argv else None
    places = json.load(open(HERE / "data/places.json"))
    gaz, rx = build_gazetteer(places)
    out_dir = Path(os.environ.get("LIVE_OUT_DIR", HERE / "data"))
    out_path, sheet_path = out_dir / "live-events.json", out_dir / "validation-sheet.csv"
    old = json.load(open(out_path)) if out_path.exists() else {"events": []}
    events = list(old["events"])
    seen = {u for e in events for u in e.get("urls", [e["url"]])}
    items = []
    if arg("--gdelt-file"):
        items += list(parse_gdelt(json.load(open(arg("--gdelt-file")))))
    elif arg("--file"):
        items += list(parse_rss(Path(arg("--file")).read_bytes(), "Test feed", "National outlet"))
    elif arg("--import-csv"):
        items += list(csv_items(arg("--import-csv")))
    else:
        gp = HERE / "gdelt.json"
        if gp.exists():
            cfg = json.load(open(gp))
            days = int(arg("--backfill-days") or (cfg.get("later_run_days", 3) if events else cfg.get("first_run_days", 90)))
            for g in old.get("gaps", [])[:cfg.get("max_gap_retries", 12)]:   # windows that failed on an earlier run
                before = len(FAILED)
                print("retrying a window that failed earlier:", g["s"][:10], "to", g["e"][:10], file=sys.stderr)
                items += gdelt_window(cfg, g["q"], datetime.datetime.fromisoformat(g["s"]), datetime.datetime.fromisoformat(g["e"]))
                old["gaps"] = [x for x in old["gaps"] if x != g] if len(FAILED) == before else old["gaps"]
            items += list(gdelt_items(cfg, days))
        fp = HERE / "feeds.json"
        if fp.exists():
            for f in json.load(open(fp)):
                raw = http_get(f["url"])
                if raw:
                    try: items += list(parse_rss(raw, f["name"], f["tier"]))
                    except Exception as e: print("feed unreadable:", f["name"], e, file=sys.stderr)
                time.sleep(2)
    added = 0
    for it in items:
        if not it["url"] or it["url"] in seen:
            continue
        seen.add(it["url"])
        text = it["title"] + ". " + it["desc"]
        if not RELEVANT.search(text):
            continue
        r, p, c, conf = find_place(text, gaz, rx, places)
        rec = dict(d=it["date"], r=r, p=p, c=c, cat=first(CATS, text, "Graft or malversation"), st=first(STAGES, text, "Allegation"),
                   tier=it["tier"], outlet=it["outlet"], t=it["title"], url=it["url"], urls=[it["url"]], src=1, conf=conf,
                   status="unvalidated", score=len(STRONG.findall(text)) + (1 if p else 0))
        for e in events:  # merge the same story reported twice
            if e.get("p") == p and e.get("c") == c and abs((datetime.date.fromisoformat(e["d"]) - datetime.date.fromisoformat(rec["d"])).days) <= 3:
                a, b = tokens(e["t"]), tokens(rec["t"])
                if a and b and len(a & b) / len(a | b) >= 0.5:
                    e["urls"].append(rec["url"]); e["src"] = len(e["urls"]); break
        else:
            rec["id"] = hashlib.sha1(rec["url"].encode()).hexdigest()[:10]
            events.append(rec); added += 1
    ov = load_overrides()
    for e in events:
        apply_override(e, ov, gaz, rx, places)
    cut = (datetime.date.today() - datetime.timedelta(days=KEEP_DAYS)).isoformat()
    events = sorted((e for e in events if e["d"] >= cut), key=lambda e: e["d"], reverse=True)
    out_dir.mkdir(parents=True, exist_ok=True)
    gaps = []
    for g in old.get("gaps", []) + FAILED:
        if g not in gaps: gaps.append(g)
    json.dump(dict(asof=datetime.date.today().isoformat(), sample=False, events=events, coverage={}, gaps=gaps), open(out_path, "w"), separators=(",", ":"))
    todo = sorted((e for e in events if e.get("status", "unvalidated") == "unvalidated"), key=lambda e: (-e.get("score", 0), e["d"]), reverse=False)
    with open(sheet_path, "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["status", "url", "date", "headline", "outlet", "place_auto", "place_fixed", "type", "stage", "place_confidence", "score"])
        for e in todo:
            w.writerow(["", e["url"], e["d"], e["t"], e["outlet"], place_label(e, places), "", e["cat"], e["st"], e.get("conf", ""), e.get("score", 0)])
    n_unplaced = sum(1 for e in events if not e.get("p"))
    print(f"added {added}; total {len(events)}; need a place {n_unplaced}; waiting for validation {len(todo)}; windows to retry next run {len(gaps)}")

if __name__ == "__main__":
    main()
