#!/usr/bin/env python3
"""
Zero-configuration crawler for Philippine research outputs.

Starts from seed URLs in sources/seeds.txt. It crawls each seed host, and it
follows links to any other host ending in ".ph" (e.g. *.edu.ph, *.gov.ph), so
new repositories and journals are found without being listed by hand. Any page
that publishes scholarly metadata (citation_* or DC.* meta tags) is recorded.

Politeness: robots.txt is checked for every URL, Crawl-delay is honored, the
User-Agent identifies the bot, and there are caps on pages per host, hosts,
depth, and total run time. Pages with noindex are not recorded; pages with
nofollow are not followed.

Output (data/raw/scraped/):
  <host>.jsonl.gz   one file per host that yielded records (metadata only, no PDFs)
  _summary.json     hosts, page counts, record counts, errors, stop reason

Stdlib only.
Usage:
  python scripts/scrape_ph_sources.py                       # full run (default budget)
  python scripts/scrape_ph_sources.py --minutes 30 --max-pages-per-host 100   # quick test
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
from collections import deque
from datetime import datetime, timezone
from html.parser import HTMLParser

USER_AGENT = "PHResearchIndexBot/1.0 (+https://github.com/aice09/philippine-research-index)"
DISCOVERY_SUFFIX = ".ph"          # hosts discovered by link must end with this
MAX_BYTES = 3_000_000             # read at most ~3 MB per page
MAX_CRAWL_DELAY = 30.0
SKIP_EXT = (".pdf", ".jpg", ".jpeg", ".png", ".gif", ".svg", ".ico", ".css", ".js",
            ".zip", ".gz", ".tar", ".rar", ".7z", ".doc", ".docx", ".xls", ".xlsx",
            ".ppt", ".pptx", ".mp3", ".mp4", ".avi", ".mov", ".xml", ".json", ".rdf",
            ".bib", ".ris", ".enw", ".epub")
SKIP_PATH = ("login", "logout", "signin", "signout", "register", "password", "admin",
             "bitstream", "download", "export", "feed", "rss", "cart", "mailto")
SKIP_QUERY = ("sort=", "order=", "rpp=", "format=", "export", "login", "download")


def log(msg):
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", file=sys.stderr, flush=True)


def normalize(url):
    """Return a canonical absolute http(s) URL without fragment, or None."""
    try:
        p = urllib.parse.urlsplit(url)
        if p.scheme not in ("http", "https") or not p.hostname:
            return None
        netloc = p.hostname
        if p.port and p.port != (443 if p.scheme == "https" else 80):
            netloc = f"{p.hostname}:{p.port}"
        return urllib.parse.urlunsplit((p.scheme, netloc, p.path or "/", p.query, ""))
    except ValueError:
        return None


def wanted(url):
    """Filter out files, auth/admin pages, and common crawler traps."""
    p = urllib.parse.urlsplit(url)
    path, query = p.path.lower(), p.query.lower()
    if path.endswith(SKIP_EXT):
        return False
    if any(hint in path for hint in SKIP_PATH):
        return False
    if any(hint in query for hint in SKIP_QUERY):
        return False
    return True


def read_seeds(path):
    seeds = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "://" not in line:
                line = "https://" + line
            n = normalize(line)
            if n:
                seeds.append(n)
    return seeds


def http_get(url, timeout, max_bytes):
    """Return (content_type, final_url, body). Raises on HTTP errors and network errors."""
    req = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ctype = resp.headers.get("Content-Type", "")
        body = resp.read(max_bytes)
        return ctype, resp.geturl(), body


class Host:
    def __init__(self, name, scheme):
        self.name = name
        self.scheme = scheme
        self.robots = None
        self.disallowed = False
        self.delay = 2.0
        self.next_ok = 0.0
        self.pages = 0
        self.records = 0
        self.errors = 0


def load_robots(host):
    rp = urllib.robotparser.RobotFileParser()
    try:
        _, _, body = http_get(f"{host.scheme}://{host.name}/robots.txt", 15, 500_000)
        rp.parse(body.decode("utf-8", errors="replace").splitlines())
    except urllib.error.HTTPError as e:
        if e.code in (404, 410):
            rp.allow_all = True          # no robots.txt: nothing is disallowed
        else:
            host.disallowed = True       # 401/403/5xx: do not crawl this host
    except Exception as e:
        log(f"{host.name}: robots.txt unreachable ({e}); skipping host")
        host.disallowed = True
    host.robots = rp
    if not host.disallowed:
        d = rp.crawl_delay(USER_AGENT)
        if d:
            host.delay = min(max(float(d), host.delay), MAX_CRAWL_DELAY)


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.meta = []      # (lowercased name, content) for citation_* and dc.* tags
        self.robots = ""    # content of <meta name="robots">, lowercased

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        elif tag == "meta":
            name = (a.get("name") or "").strip().lower()
            content = (a.get("content") or "").strip()
            if name == "robots":
                self.robots = content.lower()
            elif content and name.startswith(("citation_", "dc.", "dcterms.")):
                self.meta.append((name, content))


def extract_record(url, meta):
    def vals(*names):
        return [c for n, c in meta if n in names]

    def first(*names):
        v = vals(*names)
        return v[0] if v else None

    title = first("citation_title", "dc.title", "dcterms.title")
    authors = vals("citation_author", "dc.contributor.author", "dc.creator", "dcterms.creator")
    doi = first("citation_doi", "dc.identifier.doi")
    date = first("citation_publication_date", "citation_date", "citation_online_date",
                 "dc.date.issued", "dcterms.issued")
    # A real work record has a title plus at least one of author, DOI, or date.
    # This filters out site-level pages that only carry a site name in DC.title.
    if not title or not (authors or doi or date):
        return None
    return {
        "url": url,
        "title": title,
        "authors": authors,
        "date": date,
        "doi": doi,
        "journal": first("citation_journal_title", "citation_conference_title"),
        "publisher": first("citation_publisher", "dc.publisher"),
        "abstract": first("citation_abstract", "dc.description.abstract", "dc.description"),
        "language": first("citation_language", "dc.language.iso", "dc.language"),
        "pdf_url": first("citation_pdf_url"),
        "scraped_at": datetime.now(timezone.utc).isoformat(),
    }


def record_key(rec):
    if rec["doi"]:
        return "doi:" + rec["doi"].lower().replace("doi:", "").strip()
    t = re.sub(r"\W+", " ", rec["title"].lower()).strip()
    return f"title:{t}|{rec['date'] or ''}"


def crawl(args):
    started = datetime.now(timezone.utc)
    deadline = time.monotonic() + args.minutes * 60
    hosts, queued, seen_keys = {}, set(), set()
    queue, writers = deque(), {}
    seed_hosts = set()
    stop_reason = "queue empty"

    for seed in read_seeds(args.seeds):
        h = urllib.parse.urlsplit(seed).hostname
        seed_hosts.add(h)
        hosts.setdefault(h, Host(h, urllib.parse.urlsplit(seed).scheme))
        queued.add(seed)
        queue.append((seed, 0))
    log(f"{len(seed_hosts)} seed hosts, time budget {args.minutes} min")

    try:
        while queue:
            if time.monotonic() >= deadline:
                stop_reason = "time budget reached"
                break
            url, depth = queue.popleft()
            host = hosts[urllib.parse.urlsplit(url).hostname]

            if host.robots is None:
                load_robots(host)
                if host.disallowed:
                    log(f"{host.name}: disallowed or inaccessible; skipped")
            if host.disallowed or host.pages >= args.max_pages_per_host:
                continue
            if not host.robots.can_fetch(USER_AGENT, url):
                continue

            pause = host.next_ok - time.monotonic()
            if pause > 0:
                time.sleep(pause)
            host.next_ok = time.monotonic() + host.delay

            try:
                ctype, final, body = http_get(url, 30, MAX_BYTES)
            except Exception as e:
                host.errors += 1
                log(f"{host.name}: fetch failed {url}: {e}")
                continue
            host.pages += 1
            if "html" not in ctype.lower():
                continue

            pp = PageParser()
            try:
                pp.feed(body.decode("utf-8", errors="replace"))
            except Exception:
                continue

            if "noindex" not in pp.robots:
                rec = extract_record(final, pp.meta)
                if rec:
                    key = record_key(rec)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        rec["source_host"] = host.name
                        if host.name not in writers:
                            writers[host.name] = gzip.open(
                                os.path.join(args.out_dir, f"{host.name}.jsonl.gz"),
                                "wt", encoding="utf-8")
                        writers[host.name].write(json.dumps(rec, ensure_ascii=False) + "\n")
                        host.records += 1

            if "nofollow" in pp.robots or depth >= args.max_depth:
                continue
            for href in pp.links:
                nu = normalize(urllib.parse.urljoin(final, href))
                if not nu or nu in queued or not wanted(nu):
                    continue
                h = urllib.parse.urlsplit(nu).hostname
                if h not in hosts:
                    # Auto-discovery: only new .ph hosts, up to the host cap.
                    if not h.endswith(DISCOVERY_SUFFIX) or len(hosts) >= args.max_hosts:
                        continue
                    hosts[h] = Host(h, urllib.parse.urlsplit(nu).scheme)
                    log(f"discovered new host: {h}")
                queued.add(nu)
                queue.append((nu, depth + 1))

            if len(queued) % 500 == 0:
                log(f"progress: {len(queued)} queued, {len(seen_keys)} records, {len(hosts)} hosts")
    except Exception as e:
        stop_reason = f"error: {e}"
        log(f"stopped on error: {e}")
    finally:
        for w in writers.values():
            w.close()

    summary = {
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "stop_reason": stop_reason,
        "hosts_seen": len(hosts),
        "records_total": len(seen_keys),
        "hosts": {
            h.name: {
                "seed": h.name in seed_hosts,
                "pages": h.pages,
                "records": h.records,
                "errors": h.errors,
                "robots_disallowed": h.disallowed,
            }
            for h in hosts.values() if h.pages or h.disallowed
        },
    }
    with open(os.path.join(args.out_dir, "_summary.json"), "w", encoding="utf-8") as fh:
        json.dump(summary, fh, indent=2)
    log(f"done: {len(seen_keys)} records from {len(hosts)} hosts ({stop_reason})")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", default="sources/seeds.txt")
    ap.add_argument("--out-dir", default="data/raw/scraped")
    ap.add_argument("--minutes", type=int, default=300, help="total run time budget")
    ap.add_argument("--max-pages-per-host", type=int, default=3000)
    ap.add_argument("--max-hosts", type=int, default=400)
    ap.add_argument("--max-depth", type=int, default=8)
    args = ap.parse_args()

    os.makedirs(args.out_dir, exist_ok=True)
    # Fresh crawl each run: remove previous output so stale hosts don't linger.
    for f in os.listdir(args.out_dir):
        if f.endswith(".jsonl.gz") or f == "_summary.json":
            os.remove(os.path.join(args.out_dir, f))
    crawl(args)


if __name__ == "__main__":
    main()
