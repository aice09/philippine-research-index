#!/usr/bin/env python3
"""
Filter OpenAlex works snapshot part files for Philippine-affiliated works.

Each input is a gzipped JSONL file where every line is one work. Output is
appended to <out-dir>/ph_works_<year>.jsonl.gz, so you can run this once per
downloaded file. Appending creates extra gzip members, which gzip and Python's
gzip module read as one continuous file.

Usage:
  python scripts/filter_snapshot_ph.py --out-dir out part1.gz part2.gz
"""
import argparse
import gzip
import json
import os
import sys
from datetime import datetime, timezone


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def rebuild_abstract(inverted_index):
    if not inverted_index:
        return None
    words = {}
    for word, positions in inverted_index.items():
        for pos in positions:
            words[pos] = word
    return " ".join(words[i] for i in sorted(words))


def is_ph(work):
    for a in work.get("authorships") or []:
        for inst in a.get("institutions") or []:
            if inst.get("country_code") == "PH":
                return True
    return False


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


def filter_files(paths, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    writers = {}
    stats = {"lines": 0, "ph": 0, "bad_json": 0}
    try:
        for path in paths:
            log(f"reading {path}")
            with gzip.open(path, "rb") as fh:
                for line in fh:
                    stats["lines"] += 1
                    # Cheap pre-check on raw bytes before parsing JSON.
                    if b'"PH"' not in line:
                        continue
                    try:
                        work = json.loads(line)
                    except json.JSONDecodeError:
                        stats["bad_json"] += 1
                        continue
                    if not is_ph(work):
                        continue
                    year = work.get("publication_year") or "unknown"
                    if year not in writers:
                        out_path = os.path.join(out_dir, f"ph_works_{year}.jsonl.gz")
                        writers[year] = gzip.open(out_path, "at", encoding="utf-8")
                    writers[year].write(json.dumps(normalize(work), ensure_ascii=False) + "\n")
                    stats["ph"] += 1
    finally:
        for w in writers.values():
            w.close()
    log(f"done: {stats}")
    return stats


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("inputs", nargs="+", help="gzipped OpenAlex snapshot part files")
    ap.add_argument("--out-dir", default="out")
    args = ap.parse_args()
    filter_files(args.inputs, args.out_dir)


if __name__ == "__main__":
    main()
