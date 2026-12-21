"""port.hu tartalék: ugyanaz a JSON, amit a port.hu/tv oldal JavaScriptje kér le."""
import json
import re
import urllib.parse
from datetime import datetime

from musortv import BUD, fetch

KID_DESC = re.compile(r"animációs|családi|mese|rajzfilm|bábfilm", re.I)


def slug_original(title, url):
    """A port.hu film-URL-je "<magyar-cím>-<eredeti-cím>" alakú (pl. zootropolisz-allati-nagy-balhe-zootopia):
    a magyar cím szavai után maradó rész az eredeti cím, ha van."""
    from textnorm import norm
    m = re.search(r"/adatlap/film/[^/]+/([a-z0-9-]+)/", url or "")
    if not m:
        return ""
    words = m.group(1).split("-")
    hu = norm(title).split()
    j = 1 if words and words[0] in ("a", "az") and (not hu or hu[0] != words[0]) else 0
    if not hu or words[j:j + len(hu)] != hu:
        return ""
    return " ".join(words[j + len(hu):])


def day(port_ids, d):
    """{port_id: [esemény, ...]} az adott napra; a mezők a musortv.parse()-éval egyeznek."""
    q = [("channel_id[]", p) for p in port_ids] + [
        ("i_datetime_from", f"{d:%Y-%m-%d}"), ("i_datetime_to", f"{d:%Y-%m-%d}")]
    data = json.loads(fetch("https://port.hu/tvapi?" + urllib.parse.urlencode(q)))
    out = {}
    for block in data.values():
        for ch in block.get("channels", []):
            evs = out.setdefault(ch["id"], [])
            for p in ch.get("programs", []):
                start = datetime.fromisoformat(p["start_datetime"]).astimezone(BUD)
                desc = p.get("short_description") or ""
                cat = (p.get("restriction") or {}).get("category") or ""
                url = p.get("film_url") or ""
                if "/sorozat/" in url or cat == "filmsorozat":
                    desc = (desc + " sorozat").strip()
                elif "gyermek" in cat and not KID_DESC.search(desc):
                    desc = ("mese " + desc).strip()
                evs.append({
                    "start": start.isoformat(),
                    "title": p.get("title", "").strip(),
                    "desc": desc,
                    "url": "https://port.hu" + url if url else "",
                    "channel_name": ch["id"],
                    "alt": slug_original(p.get("title", ""), url),
                })
    return out
