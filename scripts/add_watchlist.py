"""Új IMDb-listatételek felvétele a data/watchlist.csv-be, a titkok frissítése és az oldal újraépítése.

    python scripts/add_watchlist.py <a lista teljes darabszáma> tt0123456 tt0234567 ...

Az azonosítók az IMDb-lista "hozzáadás szerint csökkenő" első oldaláról jönnek; a már meglévőket
kihagyja. Ha a felvétel után a darabszám nem egyezik az IMDb-n láthatóval, semmit nem ír.
"""
import csv
import datetime
import os
import re
import sys

import set_secrets

CSV = os.path.join(set_secrets.ROOT, "data", "watchlist.csv")


def main():
    total = int(sys.argv[1].replace(",", ""))
    ids = list(dict.fromkeys(a for a in sys.argv[2:] if re.fullmatch(r"tt\d{7,9}", a)))
    with open(CSV, encoding="utf-8-sig", newline="") as f:
        r = csv.DictReader(f)
        fields, rows = r.fieldnames, list(r)
    have = {x["Const"] for x in rows}
    new = [t for t in ids if t not in have]
    if len(have) + len(new) != total:
        sys.exit(f"ELTÉRÉS: helyben {len(have)}, új {len(new)}, az IMDb-n {total} -- nem írtam semmit "
                 "(törölt tétel, vagy több az új, mint amennyi az első oldalon van); teljes export kell")
    if not new:
        print(f"nincs új tétel ({total})")
        return
    today = datetime.date.today().isoformat()
    rows += [{**dict.fromkeys(fields, ""), "Const": t, "Created": today} for t in new]
    tmp = CSV + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fields)
        w.writeheader()
        w.writerows(rows)
    os.replace(tmp, CSV)
    set_secrets.main()
    st, _ = set_secrets.api(set_secrets.token(), "/actions/workflows/build.yml/dispatches", {"ref": "main"}, "POST")
    print(f"{len(new)} új tétel, összesen {total}; újraépítés indítva ({st}): {' '.join(new)}")


if __name__ == "__main__":
    main()
