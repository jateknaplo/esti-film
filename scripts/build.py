"""Esti film: musor.tv (+ port.hu) műsor -> filmek -> IMDb pont -> site/index.html.

Futtatás:  python scripts/build.py            (élő lekérés)
           python scripts/build.py --offline  (csak a cache-ből)
Környezet: TMDB_API_KEY (v3 kulcs vagy v4 token; nélküle csak az IMDb-címindex párosít)
"""
import argparse
import csv
import difflib
import gzip
import json
import os
import re
import shutil
import sys
import time
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import imdb_data  # noqa: E402
import musortv  # noqa: E402
import porthu  # noqa: E402
import tvmustra  # noqa: E402
import render  # noqa: E402
from musortv import BUD  # noqa: E402
from textnorm import loose, norm  # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
P = lambda *a: os.path.join(ROOT, *a)

MIN_VOTES = 500        # ennél kevesebb szavazatnál a pontszám nem számít "jónak"
NEG_RETRY_DAYS = 7     # sikertelen párosítást ennyi nap múlva próbálunk újra
WEEK_DAYS = 7


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, obj):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1, sort_keys=True)
    os.replace(tmp, path)


def load_consts(path):
    if not os.path.exists(path):
        return None
    with open(path, encoding="utf-8-sig", newline="") as f:
        return {r["Const"].strip() for r in csv.DictReader(f) if r.get("Const")}


def split_watchlist(path, seen_from):
    """(meg akarom nézni, láttam): a seen_from napon vagy utána felvett tételeket a felhasználó
    megnézés után teszi fel, ezek "láttam"-nak számítanak. None, ha nincs fájl."""
    if not os.path.exists(path):
        return None, set()
    want, seen = set(), set()
    with open(path, encoding="utf-8-sig", newline="") as f:
        for r in csv.DictReader(f):
            if not r.get("Const"):
                continue
            created = (r.get("Created") or "")[:10]
            (seen if seen_from and created >= seen_from else want).add(r["Const"].strip())
    return want, seen


# ---------------------------------------------------------------- műsor

def fetch_schedules(channels, today, offline, log):
    """{kód: [esemény]} -- a napi oldalak cache/schedule/<kód>/<nap>.json-ban."""
    errors = []
    plan = []  # (csatorna, nap)
    for ch in channels:
        plan += [(ch, today + timedelta(days=i)) for i in range(WEEK_DAYS)]

    def cpath(ch, d):
        return P("cache", "schedule", ch["kod"], f"{d:%Y-%m-%d}.json")

    def stale(ch, d):
        c = load_json(cpath(ch, d), None)
        if c is None:
            return True
        age = time.time() - c["fetched"]
        limit = 1800 if d == today else 6 * 3600 if d == today + timedelta(days=1) else 20 * 3600
        return age > limit

    def tvmustra_fill(items):
        """A port.hu-n nem szereplő csatornák (Canal+ Action) a tvmustra.hu napi oldaláról."""
        if not items:
            return []
        dpath = P("cache", "schedule", "_tvmustra", "details.json")
        details = load_json(dpath, {})
        missing = []
        for ch, d in items:
            try:
                evs = tvmustra.day(ch["tvmustra"], d, details)
                if not evs:
                    raise ValueError("üres műsor")
                save_json(cpath(ch, d), {"fetched": time.time(), "src": "tvmustra.hu", "events": evs})
                log(f"  tvmustra {ch['kod']} {d:%m.%d} {len(evs)} műsor")
            except Exception as e:
                log(f"  tvmustra {ch['kod']} {d:%m.%d} HIBA: {e}")
                missing.append((ch, d))
        if len(details) > 3000:
            details = dict(sorted(details.items(), key=lambda kv: int(kv[0]))[-2000:])
        save_json(dpath, details)
        return missing

    # ESTI_FORRAS=port (GitHubon): a musor.tv 403-mal tiltja a GitHub szervereit, ezért kimarad.
    # port.hu: naponta egy kérés az összes csatornára; az időnként adott 503 miatt két újrapróba
    # (1 és 3 perc múlva). Ha így sem megy, a régebbi letöltés marad; ahol nincs semmi, ott tvmustra.hu.
    port_mode = os.environ.get("ESTI_FORRAS") == "port" and not offline
    if port_mode:
        pending = {}
        for ch, d in plan:
            if ch.get("port") and stale(ch, d):
                pending.setdefault(d, []).append(ch)
        for attempt in range(3):
            for d in sorted(pending):
                need = pending[d]
                if not need:
                    continue
                try:
                    got = porthu.day([ch["port"] for ch in need], d)
                except Exception as e:
                    log(f"  port.hu {d:%m.%d} HIBA: {e}")
                    continue
                for ch in need:
                    if got.get(ch["port"]):
                        save_json(cpath(ch, d), {"fetched": time.time(), "src": "port.hu", "events": got[ch["port"]]})
                pending[d] = [ch for ch in need if not got.get(ch["port"])]
                log(f"  port.hu {d:%m.%d}: {len(need) - len(pending[d])}/{len(need)} csatorna")
            if not any(pending.values()) or attempt == 2:
                break
            wait = 60 if attempt == 0 else 180
            log(f"  port.hu: {sum(1 for v in pending.values() if v)} nap hiányzik, újrapróba {wait} mp múlva")
            time.sleep(wait)
        for d, chs in sorted(pending.items()):
            if any(os.path.exists(cpath(ch, d)) for ch in chs):
                errors.append({"ch": "port.hu", "day": d.isoformat(),
                               "msg": "nem válaszolt, a korábban letöltött műsor látszik"})
        # tvmustra: a port.hu-n nem szereplők, és ahol a port.hu-ból egyáltalán nincs adat (max. 60 csatorna-nap)
        items = [(ch, d) for ch, d in plan if ch.get("tvmustra") and not ch.get("port") and stale(ch, d)]
        items += [(ch, d) for d, chs in sorted(pending.items()) for ch in chs
                  if ch.get("tvmustra") and not os.path.exists(cpath(ch, d))][:60]
        tvmustra_fill(items)
        for ch, d in plan:
            if not os.path.exists(cpath(ch, d)):
                errors.append({"ch": ch["nev"], "day": d.isoformat(), "msg": "nincs műsor egyik forrásból sem"})

    failed = []
    streak = 0  # egymás utáni hibák: 5 után a musor.tv-t erre a futásra feladjuk
    for ch, d in plan:
        if offline or port_mode or not stale(ch, d):
            continue
        if streak >= 5:
            failed.append((ch, d, "musor.tv nem elérhető"))
            continue
        url = musortv.day_url(ch["kod"], d, today)
        try:
            evs = musortv.parse(musortv.fetch(url, tries=2))
            if not evs:
                raise ValueError("üres műsor")
            save_json(cpath(ch, d), {"fetched": time.time(), "src": "musor.tv", "events": evs})
            log(f"  {ch['kod']} {d:%m.%d} {len(evs)} műsor")
            streak = 0
        except Exception as e:
            log(f"  {ch['kod']} {d:%m.%d} HIBA: {e}")
            failed.append((ch, d, str(e)))
            streak += 1

    # tartalék: port.hu, naponta egy kérés az összes hiányzó csatornára
    by_day = {}
    for ch, d, err in failed:
        by_day.setdefault(d, []).append((ch, err))
    for d, items in sorted(by_day.items()):
        ids = [ch["port"] for ch, _ in items if ch.get("port")]
        got = {}
        if ids:
            try:
                got = porthu.day(ids, d)
            except Exception as e:
                log(f"  port.hu {d:%m.%d} HIBA: {e}")
        for ch, err in items:
            evs = got.get(ch.get("port"), [])
            if evs:
                save_json(cpath(ch, d), {"fetched": time.time(), "src": "port.hu", "events": evs})
                errors.append({"ch": ch["nev"], "day": d.isoformat(), "msg": "musor.tv hiba, port.hu-ról pótolva"})
            elif ch.get("tvmustra") and not ch.get("port") and not tvmustra_fill([(ch, d)]):
                if os.environ.get("ESTI_FORRAS") != "port":
                    errors.append({"ch": ch["nev"], "day": d.isoformat(), "msg": "musor.tv hiba, tvmustra.hu-ról pótolva"})
            elif os.path.exists(cpath(ch, d)):
                errors.append({"ch": ch["nev"], "day": d.isoformat(), "msg": "nem sikerült frissíteni, régebbi adat"})
            else:
                errors.append({"ch": ch["nev"], "day": d.isoformat(), "msg": "nincs adat egyik forrásból sem"})

    out = {}
    for ch, d in plan:
        c = load_json(cpath(ch, d), None)
        if c is None:
            if offline:
                errors.append({"ch": ch["nev"], "day": d.isoformat(), "msg": "nincs adat a cache-ben"})
            continue
        seen = {e["start"] for e in out.get(ch["kod"], [])}
        out.setdefault(ch["kod"], []).extend(e for e in c["events"] if e["start"] not in seen)
    # régi napok törlése
    sched = P("cache", "schedule")
    for code in os.listdir(sched) if os.path.isdir(sched) else []:
        for fn in os.listdir(os.path.join(sched, code)):
            if fn[:10] < f"{today - timedelta(days=1):%Y-%m-%d}":
                os.remove(os.path.join(sched, code, fn))
    return out, errors


# ---------------------------------------------------------------- film-e

BAD = re.compile(r"sorozat|műsor|show|reality|híradó|hírek|magazin|vetélked|stand ?up|talk|"
                 r"telenovella|\brész\b|közvetítés|sport|kvíz|riport|valóság", re.I)
EPISODE = re.compile(r"\b[IVXLC]+\.\s*/\s*\d+|\d+\.\s*/\s*\d+|\b\d+\.\s*rész")
GOOD = re.compile(r"film|vígjáték|thriller|western|dráma|krimi|akció|horror|animációs|mese|kaland|"
                  r"sci-fi|fantasy|romantikus|musical|háborús|életrajzi|történelmi|családi|misztikus|"
                  r"katasztrófa|paródia|szatíra|noir|szörny|music|komédia", re.I)
KID = re.compile(r"animációs|családi|mese|rajzfilm|bábfilm", re.I)

def kid_by_genres(g):
    """Animációs mindig mese; a "családi" csak ha nem romantikus, tévéfilm vagy dráma
    (a TMDb a karácsonyi romantikus tévéfilmeket is családinak jelöli)."""
    g = set(g)
    return 16 in g or (10751 in g and not g & {10749, 10770, 18})
NOT_FILM_TITLE = re.compile(r"^(labdarúgás|tenisz|snooker|forma[- ]1|műsorszünet|képújság)", re.I)


def classify(ev):
    """(True/False/None, év) -- None = bizonytalan, a párosítás típusa dönt."""
    desc, title = ev["desc"], ev["title"]
    if BAD.search(desc) or EPISODE.search(title) or EPISODE.search(desc) or NOT_FILM_TITLE.search(title):
        return False, None
    if re.search(r"\d{4}\s*[-–]\s*\d{4}", desc):
        return False, None
    years = re.findall(r"\b(18[89]\d|19\d\d|20\d\d)\b", desc)
    if not years:
        return False, None
    year = int(years[-1])
    genre = desc[: desc.rfind(years[-1])]
    if GOOD.search(genre):
        return True, year
    return None, year


# ---------------------------------------------------------------- párosítás

class Matcher:
    def __init__(self, log, offline):
        self.log = log
        self.offline = offline
        self.cache = load_json(P("cache", "matches.json"), {})
        self.manual = {self._mkey(k): v for k, v in load_json(P("config", "manual_matches.json"), {}).items()
                       if not k.startswith("_")}
        self.key = os.environ.get("TMDB_API_KEY", "").strip()
        self.index = None
        self.tmdb_calls = 0
        self.tmdb_dead = False
        self._genres = None

    @staticmethod
    def _mkey(k):
        t, _, y = k.rpartition("|") if "|" in k else (k, "", "")
        return f"{norm(t)}|{y.strip()}" if y.strip().isdigit() else norm(k)

    def _index(self):
        if self.index is None:
            path = P("cache", "hu_index.json.gz")
            if os.path.exists(path):
                with gzip.open(path, "rt", encoding="utf-8") as f:
                    self.index = json.load(f)
            else:
                self.index = {}
            self.loose = {}
            for k, lst in self.index.items():
                self.loose.setdefault(loose(k), []).extend(lst)
        return self.index

    @staticmethod
    def variants(title):
        v = [title]
        for sep in (" - ", ": ", " – "):
            if sep in title:
                v.append(title.split(sep)[0])
                v.append(title.split(sep, 1)[1])
        v.append(re.sub(r"\s*\(.*?\)", "", title))
        out = []
        for x in v:
            n = norm(x)
            if n and n not in out:
                out.append(n)
        return out

    # --- TMDb
    def _tmdb(self, path, **params):
        if self.tmdb_dead:
            return None
        headers = {"Accept": "application/json"}
        if self.key.startswith("eyJ"):
            headers["Authorization"] = "Bearer " + self.key
        else:
            params["api_key"] = self.key
        url = "https://api.themoviedb.org/3" + path + "?" + urllib.parse.urlencode(params)
        for attempt in range(3):
            try:
                time.sleep(0.12)
                self.tmdb_calls += 1
                with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
                    return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 429:
                    time.sleep(3)
                    continue
                if e.code == 401:
                    self.log("  TMDb: érvénytelen kulcs, TMDb kikapcsolva")
                    self.tmdb_dead = True
                    return None
                return None
            except Exception:
                time.sleep(2)
        return None

    def _tmdb_match(self, title, year):
        for q in [title] + [v for v in re.split(r" - |: ", title)[:1] if v != title]:
            nq = norm(q)
            for params in ({"primary_release_year": year}, {"year": year}, {}):
                res = self._tmdb("/search/movie", query=q, language="hu-HU", include_adult="false", **params)
                if res is None:
                    return None
                best = None
                for r in res.get("results", [])[:10]:
                    ry = int(r["release_date"][:4]) if r.get("release_date", "")[:4].isdigit() else None
                    if ry is None or abs(ry - year) > 1:
                        continue
                    names = {norm(r.get("title", "")), norm(r.get("original_title", ""))}
                    sim = max(difflib.SequenceMatcher(None, nq, n).ratio() for n in names)
                    score = (nq in names, sim, ry == year, r.get("vote_count", 0))
                    if (nq in names or sim >= 0.85) and (best is None or score > best[0]):
                        best = (score, r, ry)
                if best:
                    r = best[1]
                    ext = self._tmdb(f"/movie/{r['id']}/external_ids") or {}
                    if ext.get("imdb_id"):
                        return {"imdb": ext["imdb_id"], "orig": r.get("original_title"), "y": best[2],
                                "kind": "movie", "src": "tmdb"}
            # nem film? -- sorozat
            res = self._tmdb("/search/tv", query=q, language="hu-HU") or {}
            for r in res.get("results", [])[:5]:
                if nq in {norm(r.get("name", "")), norm(r.get("original_name", ""))}:
                    return {"imdb": None, "kind": "tv", "src": "tmdb"}
        return {"imdb": None, "src": "tmdb"}

    def _index_match(self, title, year, ratings):
        """Pontos cím, majd sorrend- és számfüggetlen cím (év ±1), végül a teljes cím év ±4-gyel."""
        idx = self._index()
        vs = self.variants(title)
        for tol, table, keys in ((1, idx, vs), (1, self.loose, [loose(v) for v in vs]), (4, idx, vs[:1])):
            for v in keys:
                cands = [c for c in table.get(v, []) if c[1] and abs(c[1] - year) <= tol]
                if cands:
                    cands.sort(key=lambda c: (-abs(c[1] - year), c[2] == "movie",
                                              ratings.get(c[0], (0, 0))[1]), reverse=True)
                    c = cands[0]
                    return {"imdb": c[0], "orig": c[3], "y": c[1], "kind": "movie", "src": "index"}
        return {"imdb": None, "src": "index"}

    def match(self, title, year, ratings, alt=""):
        """alt: az eredeti cím, ha a forrás megadja (port.hu URL) -- ha a magyar címmel nincs találat."""
        k = f"{norm(title)}|{year}"
        if k in self.manual or norm(title) in self.manual:
            tt = self.manual.get(k, self.manual.get(norm(title)))
            return {"imdb": tt if tt and tt.startswith("tt") else None, "src": "manual", "kind": "movie" if tt else None}
        today = date.today().isoformat()
        c = self.cache.get(k)
        retry_tmdb = self.key and not self.tmdb_dead and c and c.get("src") == "index" and not c.get("tmdb_tried")
        fresh = c and (c.get("imdb") or c.get("kind") == "tv" or
                       (date.fromisoformat(c["ts"]) > date.today() - timedelta(days=NEG_RETRY_DAYS)))
        if c and fresh and not retry_tmdb:
            return c
        if self.offline and c:
            return c
        m = None
        if self.key and not self.offline and not self.tmdb_dead:
            m = self._tmdb_match(title, year)
        if m is None or (not m.get("imdb") and m.get("kind") != "tv"):
            im = self._index_match(title, year, ratings)
            if im.get("imdb"):
                im["tmdb_tried"] = bool(self.key and not self.tmdb_dead)
                m = im
            elif m is None:
                m = im
        if alt and not m.get("imdb") and m.get("kind") != "tv" and norm(alt) != norm(title):
            am = None
            if self.key and not self.offline and not self.tmdb_dead:
                am = self._tmdb_match(alt, year)
            if not am or not am.get("imdb"):
                am = self._index_match(alt, year, ratings)
            if am.get("imdb"):
                am["alt"] = alt
                m = am
        m["ts"] = today
        self.cache[k] = m
        return m

    def genres(self, tt):
        """TMDb műfaj-azonosítók egy IMDb-filmhez (cache/genres.json); a műsorújság műfajsora
        sokszor csak "vígjáték" ott is, ahol a TMDb családi filmnek tartja (pl. Egértanya)."""
        if self._genres is None:
            self._genres = load_json(P("cache", "genres.json"), {})
        if tt not in self._genres and self.key and not self.offline and not self.tmdb_dead:
            res = self._tmdb(f"/find/{tt}", external_source="imdb_id")
            if res is not None:
                self._genres[tt] = sorted({g for m in res.get("movie_results", []) for g in m.get("genre_ids", [])})
        return self._genres.get(tt, [])

    def save(self):
        save_json(P("cache", "matches.json"), self.cache)
        if self._genres is not None:
            save_json(P("cache", "genres.json"), self._genres)


# ---------------------------------------------------------------- tiltólista

def blocked_fn(cfg):
    chans = cfg.get("csatornak", {})
    films = []
    for f in cfg.get("filmek", []):
        if isinstance(f, str):
            code, _, title = f.partition("|")
            f = {"csatorna": code, "cim": title}
        films.append((f.get("csatorna", "").strip(), norm(f.get("cim", "")), f.get("datum"), f.get("ok", "")))

    def blocked(code, title, start):
        if code in chans:
            return chans[code] or "felvétel tiltva ezen a csatornán"
        nt = norm(title)
        for c, t, d, why in films:
            if c in (code, "*") and t == nt and (not d or start.startswith(d)):
                return why or "ez a film nem volt felvehető"
        return None
    return blocked


# ---------------------------------------------------------------- fő

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--offline", action="store_true", help="nincs letöltés, csak cache")
    ap.add_argument("--quiet", action="store_true")
    a = ap.parse_args()
    log = (lambda *x: None) if a.quiet else (lambda *x: print(*x, flush=True))

    now = datetime.now(BUD)
    today = now.date()
    ccfg = load_json(P("config", "channels.json"), {})
    channels = [dict(c, group="fo") for c in ccfg["fo"]]
    if ccfg.get("proba_aktiv", True):
        g = "proba" if ccfg.get("proba_kulon", True) else "fo"
        channels += [dict(c, group=g) for c in ccfg.get("proba", [])]
    channels += [dict(c, group="kizart") for c in ccfg.get("kizart", [])]
    by_code = {c["kod"]: c for c in channels}

    log("Műsor letöltése…")
    sched, errors = fetch_schedules(channels, today, a.offline, log)

    log("IMDb pontszámok…")
    try:
        ratings = imdb_data.load_ratings(P("work", "imdb")) if not a.offline or os.path.exists(
            P("work", "imdb", "title.ratings.tsv.gz")) else {}
    except Exception as e:
        ratings = {}
        errors.append({"ch": "IMDb", "day": today.isoformat(), "msg": f"pontszámfájl nem tölthető le: {e}"})
    watch, seen_wl = split_watchlist(P("data", "watchlist.csv"), ccfg.get("watchlist_lattam_tol"))
    if watch is None and os.environ.get("WATCHLIST_IDS"):
        # GitHubon: a watchlist nincs a (publikus) repóban, csak az azonosítók titkos változókban
        watch = set(re.findall(r"tt\d+", os.environ["WATCHLIST_IDS"]))
        seen_wl = set(re.findall(r"tt\d+", os.environ.get("SEEN_IDS", "")))
    # a felhasználónál a watchlist = "láttam": minden tétele ✅, és a "Jó, nem láttam" kihagyja
    if watch is not None:
        watch |= seen_wl
    seen = (load_consts(P("data", "ratings.csv")) or set()) | (watch or set())
    blocked = blocked_fn(load_json(P("config", "felvetel_tiltott.json"), {}))

    log("Filmek párosítása…")
    matcher = Matcher(log, a.offline)
    films = []
    for code, evs in sched.items():
        ch = by_code[code]
        for ev in evs:
            start = datetime.fromisoformat(ev["start"])
            if start.date() < today or start.date() >= today + timedelta(days=WEEK_DAYS):
                continue
            is_film, year = classify(ev)
            if is_film is False:
                continue
            m = matcher.match(ev["title"], year, ratings, ev.get("alt", ""))
            if is_film is None and m.get("kind") != "movie":
                continue
            tt = m.get("imdb")
            r = ratings.get(tt) if tt else None
            films.append({
                "code": code, "ch": ch["nev"], "group": ch["group"], "start": start,
                "title": ev["title"], "desc": ev["desc"], "year": year, "url": ev.get("url"),
                "imdb": tt, "orig": m.get("orig"), "rating": r[0] if r else None, "votes": r[1] if r else 0,
                "wl": bool(watch and tt in watch), "seen": tt in seen if tt else False,
                "blocked": blocked(code, ev["title"], ev["start"]),
                "kid": bool(KID.search(ev["desc"]) or (tt and kid_by_genres(matcher.genres(tt)))),
            })
    matcher.save()
    log(f"  {len(films)} filmvetítés, TMDb-hívás: {matcher.tmdb_calls}")

    ctx = {
        "now": now, "today": today, "films": films, "errors": errors,
        "has_watchlist": watch is not None, "has_seen": bool(seen), "has_tmdb": bool(matcher.key),
        "min_votes": MIN_VOTES, "proba_kezdete": ccfg.get("proba_kezdete"),
        "proba_kulon": ccfg.get("proba_kulon", True) and ccfg.get("proba_aktiv", True),
        "watch_n": len(watch or ()),
    }
    os.makedirs(P("site"), exist_ok=True)
    with open(P("site", "index.html"), "w", encoding="utf-8") as f:
        f.write(render.page(ctx))
    for fn in os.listdir(P("static")):
        shutil.copy(P("static", fn), P("site", fn))
    log(f"Kész: site/index.html ({len(errors)} hibajelzés)")


if __name__ == "__main__":
    main()
