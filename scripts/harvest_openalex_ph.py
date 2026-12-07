#!/usr/bin/env python3
"""
Harvest scholarly works with at least one Philippine-affiliated author from
OpenAlex, writing one gzipped JSONL shard per publication year.

Examples:
  python scripts/harvest_openalex_ph.py --year 2023 --out-dir data/raw
  python scripts/harvest_openalex_ph.py --year 2023 --max-records 200   # test run

Environment (optional):
  OPENALEX_MAILTO   contact email, used for OpenAlex's polite pool
  OPENALEX_API_KEY  OpenAlex API key, if you have one
"""
import argparse
import gzip
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

API_URL = "https://api.openalex.org/works"
PER_PAGE = 200
MAX_RETRIES = 6
USER_AGENT = "ph-works-harvester/1.0"
SELECT = ",".join([
    "id", "doi", "title", "publication_year", "publication_date", "type",
    "language", "authorships", "primary_location", "open_access",
    "cited_by_count", "abstract_inverted_index",
])


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def get_json(params):
    url = f"{API_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    for attempt in range(MAX_RETRIES):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            retryable = e.code in (429, 500, 502, 503, 504)
            if not retryable or attempt == MAX_RETRIES - 1:
                raise
            wait = min(5 * 2 ** attempt, 300)
            log(f"HTTP {e.code}; retrying in {wait}s")
        except (urllib.error.URLError, TimeoutError):
            if attempt == MAX_RETRIES - 1:
                raise
            wait = min(5 * 2 ** attempt, 300)
            log(f"network error; retrying in {wait}s")
        time.sleep(wait)


def rebuild_abstract(inverted_index):
    """OpenAlex stores abstracts as {word: [positions]}; rebuild the text."""
    if not inverted_index:
        return None
    words = {}
    for word, positions in inverted_index.items():
        for pos in positions:
            words[pos] = word
    return " ".join(words[i] for i in sorted(words))


def normalize(work):
    authors = []
    for a in work.get("authorships") or []:
        author = a.get("author") or {}
        insts = a.get("institutions") or []
        authors.append({
            "name": author.get("display_name"),
            "orcid": author.get("orcid"),
            "position": a.get("author_position"),
            "institutions": [i["display_name"] for i in insts if i.get("display_name")],
            "country_codes": sorted({i["country_code"] for i in insts if i.get("country_code")}),
        })

    loc = work.get("primary_location") or {}
    src = loc.get("source") or {}
    oa = work.get("open_access") or {}
    return {
        "openalex_id": work.get("id"),
        "doi": work.get("doi"),
        "title": work.get("title"),
        "year": work.get("publication_year"),
        "publication_date": work.get("publication_date"),
        "type": work.get("type"),
        "language": work.get("language"),
        "source_name": src.get("display_name"),
        "source_issn_l": src.get("issn_l"),
        "landing_page_url": loc.get("landing_page_url"),
        "license": loc.get("license"),
        "is_oa": oa.get("is_oa"),
        "oa_url": oa.get("oa_url"),
        "cited_by_count": work.get("cited_by_count"),
        "abstract": rebuild_abstract(work.get("abstract_inverted_index")),
        "authors": authors,
    }


def harvest_year(year, out_dir, max_records, force):
    os.makedirs(out_dir, exist_ok=True)
    out_path = os.path.join(out_dir, f"ph_works_{year}.jsonl.gz")
    meta_path = os.path.join(out_dir, f"ph_works_{year}.meta.json")
    tmp_path = out_path + ".partial"

    if os.path.exists(out_path) and not force:
        log(f"{year}: already harvested, skipping (use --force to redo)")
        return None

    filt = f"authorships.institutions.country_code:PH,publication_year:{year}"
    mailto = os.environ.get("OPENALEX_MAILTO", "")
    api_key = os.environ.get("OPENALEX_API_KEY", "")

    started = datetime.now(timezone.utc)
    cursor, count, total = "*", 0, None

    with gzip.open(tmp_path, "wt", encoding="utf-8") as fh:
        while cursor:
            params = {
                "filter": filt,
                "per-page": PER_PAGE,
                "cursor": cursor,
                "select": SELECT,
            }
            if mailto:
                params["mailto"] = mailto
            if api_key:
                params["api_key"] = api_key

            data = get_json(params)
            if total is None:
                total = data.get("meta", {}).get("count")
                log(f"{year}: OpenAlex reports {total} works")

            for work in data.get("results", []):
                fh.write(json.dumps(normalize(work), ensure_ascii=False) + "\n")
                count += 1
                if max_records and count >= max_records:
                    break

            log(f"{year}: {count}/{total}")
            if max_records and count >= max_records:
                break
            cursor = data.get("meta", {}).get("next_cursor")
            time.sleep(0.1)  # be polite

    os.replace(tmp_path, out_path)
    meta = {
        "year": year,
        "records": count,
        "reported_total": total,
        "filter": filt,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "source": "OpenAlex (CC0 metadata)",
        "truncated_by_max_records": bool(max_records and count >= max_records),
    }
    with open(meta_path, "w", encoding="utf-8") as fh:
        json.dump(meta, fh, indent=2)
    log(f"{year}: wrote {count} records to {out_path}")
    return meta


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--year", type=int, help="single publication year")
    ap.add_argument("--year-from", type=int)
    ap.add_argument("--year-to", type=int)
    ap.add_argument("--out-dir", default="data/raw")
    ap.add_argument("--max-records", type=int, default=0, help="0 = no limit (for testing)")
    ap.add_argument("--force", action="store_true", help="re-harvest existing years")
    args = ap.parse_args()

    if args.year:
        years = [args.year]
    elif args.year_from and args.year_to:
        years = list(range(args.year_from, args.year_to + 1))
    else:
        ap.error("give --year, or both --year-from and --year-to")

    for y in years:
        harvest_year(y, args.out_dir, args.max_records, args.force)


if __name__ == "__main__":
    main()
