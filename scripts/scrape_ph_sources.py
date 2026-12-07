#!/usr/bin/env python3
"""
Polite metadata scraper for Philippine repositories, journals, and agency sites.

Works with any site that publishes Google Scholar-style <meta name="citation_*">
or <meta name="DC.*"> tags on its record pages (common in DSpace, EPrints,
OJS/PKP journals, and many institutional repositories).

For each enabled source in sources/sources.json:
  1. Read list pages (list_url with {page}) and collect record links matching link_regex.
  2. Check robots.txt before every request. Disallowed URLs are skipped.
  3. Fetch each record page with a delay and read its metadata tags.
  4. Write data/raw/scraped/<source_id>.jsonl.gz (metadata only, no PDFs).

Stdlib only.
Usage:
  python scripts/scrape_ph_sources.py                 # all enabled sources
  python scripts/scrape_ph_sources.py --source my-id  # one source, even if disabled
"""
import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import urllib.robotparser
from datetime import datetime, timezone
from html.parser import HTMLParser

USER_AGENT = "PHResearchIndexBot/1.0 (+https://github.com/aice09/philippine-research-index)"
_robots = {}


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


class LinkCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = dict(attrs).get("href")
            if href:
                self.links.append(href)


class MetaCollector(HTMLParser):
    def __init__(self):
        super().__init__()
        self.meta = []  # list of (lowercased name, content)

    def handle_starttag(self, tag, attrs):
        if tag == "meta":
            a = dict(attrs)
            name = (a.get("name") or "").strip().lower()
            content = (a.get("content") or "").strip()
            if content and name.startswith(("citation_", "dc.")):
                self.meta.append((name, content))


def allowed(url):
    """True only if robots.txt exists (or is unreachable -> False) and allows this URL."""
    p = urllib.parse.urlparse(url)
    base = f"{p.scheme}://{p.netloc}"
    if base not in _robots:
        rp = urllib.robotparser.RobotFileParser()
        rp.set_url(base + "/robots.txt")
        try:
            rp.read()
            _robots[base] = rp
        except Exception as e:
            log(f"robots.txt unreadable for {base} ({e}); skipping this host")
            _robots[base] = None
    rp = _robots[base]
    return rp is not None and rp.can_fetch(USER_AGENT, url)


def fetch(url, delay, timeout=30):
    time.sleep(delay)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        if "html" not in resp.headers.get("Content-Type", ""):
            return None
        return resp.read().decode("utf-8", errors="replace")


def parse_record(url, html, source_id):
    mc = MetaCollector()
    mc.feed(html)

    def vals(*names):
        return [c for n, c in mc.meta if n in names]

    def first(*names):
        v = vals(*names)
        return v[0] if v else None

    title = first("citation_title", "dc.title")
    if not title:
        return None
    return {
        "source_id": source_id,
        "url": url,
        "title": title,
        "authors": vals("citation_author", "dc.contributor.author", "dc.creator"),
        "date": first("citation_publication_date", "citation_date", "dc.date.issued"),
        "doi": first("citation_doi", "dc.identifier.doi"),
        "journal": first("citation_journal_title", "citation_conference_title"),
        "abstract": first("citation_abstract", "dc.description.abstract", "dc.description"),
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }


def crawl_source(src, out_dir):
    sid = src["id"]
    delay = float(src.get("delay_seconds", 2))
    max_pages = int(src.get("max_list_pages", 50))
    max_items = int(src.get("max_items", 5000))
    link_re = re.compile(src["link_regex"])

    seen, records = set(), []
    log(f"{sid}: starting")
    for page in range(1, max_pages + 1):
        if len(records) >= max_items:
            break
        list_url = src["list_url"].format(page=page)
        if not allowed(list_url):
            log(f"{sid}: robots.txt disallows or blocks {list_url}; stopping source")
            break
        try:
            html = fetch(list_url, delay)
        except Exception as e:
            log(f"{sid}: list page {page} failed: {e}")
            break
        if not html:
            break

        lc = LinkCollector()
        lc.feed(html)
        detail_urls = []
        for href in lc.links:
            url = urllib.parse.urljoin(list_url, href).split("#")[0]
            if url in seen or not link_re.search(url):
                continue
            seen.add(url)
            detail_urls.append(url)
        if not detail_urls:
            log(f"{sid}: page {page} had no new record links; stopping")
            break

        for url in detail_urls:
            if len(records) >= max_items:
                break
            if not allowed(url):
                continue
            try:
                rec_html = fetch(url, delay)
            except Exception as e:
                log(f"{sid}: {url} failed: {e}")
                continue
            if not rec_html:
                continue
            rec = parse_record(url, rec_html, sid)
            if rec:
                records.append(rec)
        log(f"{sid}: page {page} done, {len(records)} records so far")

    out_path = os.path.join(out_dir, f"{sid}.jsonl.gz")
    with gzip.open(out_path, "wt", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    log(f"{sid}: wrote {len(records)} records to {out_path}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sources", default="sources/sources.json")
    ap.add_argument("--source", help="run only this source id (runs even if disabled)")
    ap.add_argument("--out-dir", default="data/raw/scraped")
    args = ap.parse_args()

    with open(args.sources, encoding="utf-8") as fh:
        sources = json.load(fh)
    if args.source:
        sources = [s for s in sources if s["id"] == args.source]
    else:
        sources = [s for s in sources if s.get("enabled")]
    if not sources:
        log("no sources to run")
        return

    os.makedirs(args.out_dir, exist_ok=True)
    for src in sources:
        try:
            crawl_source(src, args.out_dir)
        except Exception as e:
            log(f"{src.get('id')}: failed: {e}")


if __name__ == "__main__":
    main()
