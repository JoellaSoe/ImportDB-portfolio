# generate_image_updates_spapi.py
import csv, os, sys, time, re

from app import amazon_api  # your existing instance

INPUT_CSV = os.environ.get("ASIN_CSV", "C:/Users/impor/Downloads/i.csv")
OUT_SQL   = os.environ.get("OUT_SQL", "update_productinfo_images.sql")
OUT_CSV   = os.environ.get("OUT_CSV", "asin_image_urls_spapi.csv")

MARKETPLACE_IDS = [
    "A1PA6795UKMFR9",  # DE
    "A13V1IB3VIYZZH",  # FR
    "APJ6JRA9NG5V4",   # IT
    "A1RKKUPIHCS9HS",  # ES
    "A1F83G8C2ARO7P",  # UK
    "A1805IZSGTT6HS",  # NL
    "A2NODRKZP88ZB9",  # SE
    "A1C3SOZRARQ6R3",  # PL
]

SLEEP_BETWEEN = float(os.environ.get("SLEEP_BETWEEN", "0.15"))
THUMB_RE = re.compile(r"\._SL\d+_.jpg$", re.IGNORECASE)

def load_asins(path):
    asins = []
    with open(path, newline='', encoding='utf-8') as f:
        r = csv.DictReader(f)
        if 'ASIN' not in r.fieldnames:
            raise ValueError(f"CSV needs ASIN column, got {r.fieldnames}")
        for row in r:
            a = (row.get('ASIN') or '').strip().upper()
            if not a or a in ("N.A.", "NA", "N/A", "NULL", "NONE"):
                continue
            asins.append(a)
    return asins

def is_thumbnail(link: str) -> bool:
    return bool(link) and bool(THUMB_RE.search(link))

def area(img) -> int:
    try:
        return int(img.get('width', 0)) * int(img.get('height', 0))
    except Exception:
        return 0

def flatten_images(maybe_payload):
    """
    Accepts either:
      {'asin': '...', 'images': [ {'marketplaceId': '...', 'images': [..]}, ... ]}
    OR
      {'payload': { ... same as above ... }}
    Returns a flat list of image dicts with 'variant','link','height','width','marketplaceId'.
    """
    payload = maybe_payload.get('payload', maybe_payload) if isinstance(maybe_payload, dict) else {}
    result = []
    for mp in payload.get('images', []) or []:
        mpid = mp.get('marketplaceId')
        for img in mp.get('images', []) or []:
            d = dict(img)
            d['marketplaceId'] = mpid
            result.append(d)
    return result

def pick_best(flat_imgs):
    if not flat_imgs:
        return None
    # dedupe identical links
    seen = {}
    for i in flat_imgs:
        link = i.get('link')
        if not link:
            continue
        if link not in seen or area(i) > area(seen[link]):
            seen[link] = i
    imgs = list(seen.values())

    mains = [i for i in imgs if str(i.get('variant','')).upper() == 'MAIN']
    mains_nonthumb = [i for i in mains if not is_thumbnail(i.get('link',''))]
    if mains_nonthumb:
        return max(mains_nonthumb, key=area).get('link')
    if mains:
        return max(mains, key=area).get('link')

    nonthumb = [i for i in imgs if not is_thumbnail(i.get('link',''))]
    pool = nonthumb if nonthumb else imgs
    return max(pool, key=area).get('link')

def fetch_image_url(asin):
    params = {
        "marketplaceIds": ",".join(MARKETPLACE_IDS),
        "includedData": "images",
    }
    try:
        data = amazon_api.get(f"catalog/2020-12-01/items/{asin}", params=params)
    except Exception as e:
        sys.stderr.write(f"[WARN] {asin}: {e}\n")
        return None
    flat = flatten_images(data)
    return pick_best(flat)

def sql_quote(s):
    return s.replace("'", "''")

def main():
    asins = load_asins(INPUT_CSV)
    total = len(asins)
    print(f"Loaded {total} ASINs from {INPUT_CSV}")

    rows = []
    for i, asin in enumerate(asins, 1):
        url = fetch_image_url(asin)
        print(f"[{i}/{total}] {asin}: {'OK' if url else 'NO IMAGE'}")
        rows.append((asin, url))
        time.sleep(SLEEP_BETWEEN)

    with open(OUT_CSV, "w", newline='', encoding='utf-8') as f:
        w = csv.writer(f)
        w.writerow(["ASIN","ImageURL"])
        for asin, url in rows:
            w.writerow([asin, url or ""])

    with open(OUT_SQL, "w", encoding="utf-8") as f:
        for asin, url in rows:
            if url:
                f.write(f"UPDATE ProductInfo SET Image = '{sql_quote(url)}' WHERE ASIN = '{sql_quote(asin)}';\n")

    missing = sum(1 for _, u in rows if not u)
    print(f"\nDone. Wrote SQL → {OUT_SQL}. Missing images: {missing}. Also wrote {OUT_CSV}.")

if __name__ == "__main__":
    main()
