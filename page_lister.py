#!/usr/bin/env python3
"""
Page lister - crawls every website in sites.xlsx and lists ALL pages.

Output (folder ./reports):
  all_pages_YYYY-MM-DD.csv        one row per page found (URL, title, status, how it was found ...)
  pages_per_site_YYYY-MM-DD.csv   total number of pages per website + GRAND TOTAL row

Email (OFF by default):
    python page_lister.py --email                      # after a successful run, e-mail the CSV to premshaw.ai@gmail.com and rajnandni.ai@gmail.com
    python page_lister.py --site 1 --email             # TEST: crawl only site 1 and send the e-mail (subject starts with [TEST])
    python page_lister.py --recheck --email            # re-check issue rows, remove working rows, then e-mail updated reports
    python page_lister.py --test-email                 # only check the e-mail login, no crawling
  Needs two environment variables (see the message printed if they are missing):
    EMAIL_USER          the Gmail address that sends the mail
    EMAIL_APP_PASSWORD  a Gmail "App password" (not the normal password)

Usage:
    python page_lister.py
    python page_lister.py --site 12 13       # only these site numbers
    python page_lister.py --http             # fast plain-HTTP mode (no browser) - e.g. for a small Linux server
  Default mode = a real browser (Python's own Chromium first, then Edge): runs JavaScript and uses this PC's network.
  One-time:  python -m playwright install chromium
"""
from __future__ import annotations

import argparse
import asyncio
import csv
import html as html_lib
import logging
import os
import random
import re
import smtplib
import ssl
import socket
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from email.message import EmailMessage
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urldefrag, urljoin, urlparse

import zipfile

import httpx
import yaml
from openpyxl import load_workbook

ROOT = Path(__file__).resolve().parent
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 PageLister/1.0")

DEFAULTS = {
    "input_file": "sites.xlsx",       # sites.xlsx also works (if this file is missing the other one is used)
    "output_dir": "reports",
    "max_pages_per_site": 5000,
    "site_concurrency": 8,
    "max_connections": 60,
    "host_delay": 0.3,                # seconds a connection to one server rests after each request (--gentle sets 0.4)
    "home_retry_waits": [10, 30],     # seconds to wait before another try when a start page does not answer
    "per_host": 1,                   # requests to ONE SERVER (ip address) at the same time - sites on the same
                                     # hosting share this limit, so a firewall does not see a flood
    "transient_retries": 3,          # extra tries when a server times out or answers 429/503 (waits 5 s, 15 s, 40 s)
    "ip_fail_limit": 5,              # after this many requests in a row that fail even after retries, a server is
    "ip_block_seconds": 120,         # left alone for this long (it is probably blocking this machine)
    "timeout_seconds": 25,
    "retries": 1,
    "min_gap_min": 1.0,               # min seconds between two hits to the same server
    "min_gap_max": 2.0,               # max seconds (random 1-2 s so it does not look robotic)
    "use_sitemap": True,
    "drop_query_strings": True,
    "exclude_url_patterns": [r"/cdn-cgi/"],      # Cloudflare helper links - not real pages
    "social_hosts": ["facebook.com", "fb.com", "instagram.com", "linkedin.com", "x.com", "twitter.com",
                     "wa.me", "whatsapp.com", "t.me"],       # answer 400/403/429 to scripts but open in a browser
    "email_to": "premshaw.ai@gmail.com, rajnandni.ai@gmail.com",   # --email recipients (several: separate with commas)
                                                                    # override: --email-to a@x.com  or  EMAIL_TO in config.env
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 587,
    "site_timeout_seconds": 1200,   # a stuck site is cut off after this and its partial list is kept
    "browser_goto_timeout_ms": 45000,       # --browser: give up on a page after this
    "browser_idle_wait_ms": 6000,           # --browser: max wait for the page to go quiet
    "browser_scroll_pause": 0.7,            # --browser: pause after scrolling (lazy menus / lists)
    "browser_probe_parallel": 10,           # --browser: tabs used only for opening external links
    "probe_goto_timeout_ms": 30000,
    "probe_load_wait_ms": 8000,
    "probe_settle_seconds": 0.8,
    "block_hosts": [                        # trackers / ads: never needed to find links, they keep pages "busy"
        "google-analytics.com", "googletagmanager.com", "doubleclick.net", "googlesyndication.com",
        "facebook.net", "hotjar.com", "clarity.ms", "taboola.com", "bat.bing.com", "analytics.tiktok.com",
        "snap.licdn.com", "px.ads.linkedin.com", "connect.facebook.net", "static.hotjar.com",
    ],
    "browser_site_concurrency": 3,    # --browser: sites crawled at the same time
    "browser_pages_parallel": 6,      # --browser: browser tabs open at the same time
    "ignore_external_patterns": [     # share buttons etc. - not real outgoing links
        r"linkedin\.com/sharing/", r"(x|twitter)\.com/intent/", r"facebook\.com/sharer",
        r"wa\.me/\?text", r"api\.whatsapp\.com/send", r"pinterest\.com/pin/create", r"t\.me/share",
        r"linkedin\.com/shareArticle",
    ],
}

SKIP_EXT = (".pdf", ".zip", ".rar", ".jpg", ".jpeg", ".png", ".gif", ".webp", ".svg", ".ico", ".avif",
            ".mp4", ".mp3", ".mov", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".css",
            ".js", ".xml", ".txt", ".json", ".woff", ".woff2", ".ttf", ".apk", ".exe")
NON_HTTP = ("mailto:", "tel:", "javascript:", "data:", "sms:", "whatsapp:", "tg:", "skype:", "blob:", "#")

log = logging.getLogger("pages")


class PageParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self.anchors = [], []          # anchors = [(href, link text)]
        self.base, self.title, self._in_title = None, "", False
        self._cur = None

    def _close(self):
        href, parts = self._cur
        self._cur = None
        self.anchors.append((href, re.sub(r"\s+", " ", " ".join(parts)).strip()[:120]))

    def handle_starttag(self, tag, attrs):
        a = {k: v for k, v in attrs if v}
        if tag in ("a", "area") and a.get("href"):
            self.links.append(a["href"])
            if tag == "a":
                if self._cur is not None:
                    self._close()
                self._cur = [a["href"], []]
            else:
                self.anchors.append((a["href"], a.get("alt", "")))
        elif tag == "img" and self._cur is not None:
            self._cur[1].append(a.get("alt") or "[image]")
        elif tag == "base" and a.get("href"):
            self.base = a["href"]
        elif tag == "title" and not self.title:
            self._in_title = True

    def handle_endtag(self, tag):
        if tag == "a" and self._cur is not None:
            self._close()
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data
        if self._cur is not None:
            self._cur[1].append(data)


def load_config(path: Path) -> dict:
    cfg = dict(DEFAULTS)
    if path.exists():
        user = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if "input_file" in user:
            cfg["input_file"] = user["input_file"]
        cfg.update(user.get("page_lister") or {})
        for key in ("exclude_url_patterns", "ignore_external_patterns"):      # keep the built-in patterns too
            cfg[key] = list(dict.fromkeys(list(DEFAULTS[key]) + list(cfg.get(key) or [])))
    return cfg


def _sites_from_rows(rows) -> list[dict]:
    """rows = list of lists (cell values). Needs a header row containing 'Website URL'."""
    header_row, cols = None, {}
    for r, row in enumerate(rows[:10]):
        vals = [str(c).strip() if c is not None else "" for c in row]
        if "Website URL" in vals:
            header_row, cols = r, {v: i for i, v in enumerate(vals) if v}
            break
    if header_row is None:
        sys.exit("Could not find a 'Website URL' header in the input file (columns: #, Website Name, Website URL).")
    sites = []
    for n, row in enumerate(rows[header_row + 1:], start=1):
        row = list(row) + [None] * (len(cols) + 2)
        url = row[cols["Website URL"]]
        if not url or not str(url).strip().startswith("http"):
            continue
        idx = row[cols["#"]] if "#" in cols and row[cols["#"]] not in (None, "") else n
        name = row[cols["Website Name"]] if "Website Name" in cols else str(url)
        sites.append({"id": str(idx).strip().split(".")[0], "name": str(name).strip(), "url": str(url).strip()})
    return sites


def read_sites(path: Path) -> list[dict]:
    """Read the site list from sites.csv or sites.xlsx (if the named file is missing, the other one is tried)."""
    if not path.exists():
        alt = path.with_suffix(".csv" if path.suffix.lower() == ".xlsx" else ".xlsx")
        if alt.exists():
            path = alt
        else:
            sys.exit(f"Site list not found: {path}  (put sites.csv or sites.xlsx next to page_lister.py)")
    if path.suffix.lower() == ".csv":
        text = path.read_text(encoding="utf-8-sig")
        first = text.splitlines()[0] if text else ""
        delim = max((",", "\t", ";"), key=first.count)          # Excel "copy" gives tabs, "save as CSV" gives commas
        return _sites_from_rows(list(csv.reader(text.splitlines(), delimiter=delim)))
    wb = load_workbook(path, data_only=True)
    ws = wb["Sites"] if "Sites" in wb.sheetnames else wb.worksheets[0]
    return _sites_from_rows([list(r) for r in ws.iter_rows(values_only=True)])


def host_key(u: str) -> str:
    h = urlparse(u).netloc.lower()
    return h[4:] if h.startswith("www.") else h


def resolve(raw: str, base: str):
    raw = (raw or "").strip()
    if not raw or raw.lower().startswith(NON_HTTP):
        return None
    try:
        u, _ = urldefrag(urljoin(base, raw))
    except ValueError:
        return None
    p = urlparse(u)
    if p.scheme not in ("http", "https") or not p.netloc:
        return None
    return u.replace(" ", "%20")


def norm_page(u: str, drop_query: bool) -> str:
    p = urlparse(u)
    path = p.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    q = "" if drop_query else p.query
    return f"{p.scheme}://{p.netloc.lower()}{path}" + (f"?{q}" if q else "")


# ----------------------------------------------------------------------------------------------- "Found At"
# Describes WHERE on a page a link sits (menu / footer / article body, how far down, under which heading,
# italic / bold, hidden or not ...), so a link in the report can be found by eye.
VOID_TAGS = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source",
             "track", "wbr"}
BLOCK_TAGS = {"p", "div", "li", "ul", "ol", "section", "article", "main", "header", "footer", "nav", "aside",
              "blockquote", "h1", "h2", "h3", "h4", "h5", "h6", "table", "tr", "td", "th", "form", "figure",
              "figcaption", "br", "hr", "dl", "dt", "dd", "pre", "body"}
HEAD_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
BOLD_TAGS = {"b", "strong"}
ITALIC_TAGS = {"i", "em"}
REGION_TAGS = {"nav": "navigation menu", "footer": "footer", "header": "header", "aside": "sidebar",
               "article": "article body", "main": "main content area", "form": "form"}
REGION_WORDS = [("breadcrumb", "breadcrumb"), ("footer", "footer"), ("sidebar", "sidebar"),
                ("widget", "sidebar widget"), ("comment", "comments section"), ("menu", "menu"),
                ("navbar", "navigation menu"), ("related", "related-posts block"),
                ("entry-content", "article body"), ("post-content", "article body"),
                ("blog-content", "article body"), ("article-content", "article body")]
HIDDEN_STYLE = re.compile(r"display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(px)?\s*(;|$)|"
                          r"opacity\s*:\s*0\s*(;|$)|(left|top|text-indent)\s*:\s*-\d{3,}", re.I)
HIDDEN_CLASS = re.compile(r"(^|[\s:])(hidden|sr-only|screen-reader-text|visually-hidden|d-none|invisible)($|[\s:])",
                          re.I)


class LinkLocator(HTMLParser):
    """Reads a page once and records, for every <a href>, where on the page it is."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack: list = []                 # open elements [(tag, attrs)]
        self.total = 0                        # visible characters seen so far (to say "x % down the page")
        self.block, self.block_n, self.bold_n = "", 0, 0
        self.block_head = self.block_link = False
        self.label, self.label_id = "", 0     # nearest heading / bold line above
        self.anchors: list[dict] = []
        self.cur = None

    # -- helpers
    def _flush_block(self):
        t = " ".join(self.block.split())
        if t and self.block_n and self.bold_n >= self.block_n and len(t) <= 100 and \
                (self.block_head or not self.block_link):
            self.label, self.label_id = t, self.label_id + 1
        self.block, self.block_n, self.bold_n, self.block_head, self.block_link = "", 0, 0, False, False

    def _region(self) -> str:
        for tag, a in reversed(self.stack):
            if tag in ("a", "html", "body"):
                continue
            cls = (a.get("class", "") + " " + a.get("id", "")).lower()
            for word, name in REGION_WORDS:
                if word in cls:
                    return name
            if tag in REGION_TAGS:
                return REGION_TAGS[tag]
        return "page body"

    def _hidden(self) -> str:
        for tag, a in self.stack:
            if tag in ("noscript", "template"):
                return f"inside a <{tag}> block"
            if "hidden" in a:
                return "HTML 'hidden' attribute"
            st = a.get("style", "")
            if st and HIDDEN_STYLE.search(st):
                return f"inline style '{st[:40]}'"
            cls = a.get("class", "")
            if cls and HIDDEN_CLASS.search(cls):
                return f"CSS class '{cls[:30]}'"
        return ""

    def _start_anchor(self, a: dict):
        tags = {t for t, _ in self.stack}
        fmt = set()
        if tags & ITALIC_TAGS:
            fmt.add("italic")
        if tags & BOLD_TAGS:
            fmt.add("bold")
        if tags & HEAD_TAGS:
            fmt.add("heading")
        self.anchors.append({"href": a["href"], "text": "", "offset": self.total,
                             "before": " ".join(self.block.split())[-45:], "label": self.label,
                             "label_id": self.label_id, "region": self._region(), "hidden": self._hidden(),
                             "fmt": fmt})
        self.cur = len(self.anchors) - 1
        self.block_link = True

    def _end_anchor(self):
        if self.cur is not None:
            a = self.anchors[self.cur]
            a["text"] = " ".join(a["text"].split())[:80] or "[no text]"
        self.cur = None

    # -- parser callbacks
    def handle_starttag(self, tag, attrs):
        a = {k: (v or "") for k, v in attrs}
        if tag in BLOCK_TAGS:
            self._flush_block()
        if tag == "img" and self.cur is not None:
            self.anchors[self.cur]["text"] += f" [image: {a.get('alt')}] " if a.get("alt") else " [image] "
        if tag in VOID_TAGS:
            return
        self.stack.append((tag, a))
        if tag == "a" and a.get("href"):
            if self.cur is not None:
                self._end_anchor()
            self._start_anchor(a)
        elif self.cur is not None:
            if tag in ITALIC_TAGS:
                self.anchors[self.cur]["fmt"].add("italic")
            elif tag in BOLD_TAGS:
                self.anchors[self.cur]["fmt"].add("bold")

    def handle_endtag(self, tag):
        if tag in VOID_TAGS:
            return
        if tag == "a" and self.cur is not None:
            self._end_anchor()
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break
        if tag in BLOCK_TAGS:
            self._flush_block()

    def handle_data(self, data):
        if self.stack and self.stack[-1][0] in ("script", "style"):
            return
        t = re.sub(r"\s+", " ", data)
        n = len(t.replace(" ", ""))
        if not n:
            if self.block and not self.block.endswith(" "):
                self.block += " "
            return
        tags = [x[0] for x in self.stack]
        is_head = any(x in HEAD_TAGS for x in tags)
        is_bold = is_head or any(x in BOLD_TAGS for x in tags)
        self.block += t
        self.block_n += n
        self.total += n
        if is_bold:
            self.bold_n += n
        if is_head:
            self.block_head = True
        if self.cur is not None:
            self.anchors[self.cur]["text"] += t
            self.block_link = True


def locate_map(html: str, base: str) -> dict:
    """{resolved link url: [info, ...]} for every <a href> of the page (info says where on the page it sits)"""
    lp = LinkLocator()
    try:
        lp.feed(html)
        lp.close()
    except Exception:
        pass
    lp._end_anchor()
    groups: dict = defaultdict(int)
    for a in lp.anchors:
        groups[(a["label_id"], a["region"])] += 1
    seq: dict = defaultdict(int)
    out: dict = {}
    for a in lp.anchors:
        key = (a["label_id"], a["region"])
        seq[key] += 1
        a["k"], a["n"] = seq[key], groups[key]
        a["pct"] = round(100 * a["offset"] / lp.total) if lp.total else 0
        t = resolve(a["href"], base)
        if t:
            out.setdefault(t, []).append(a)
    return out


def _where_one(a: dict) -> str:
    pct = a["pct"]
    pos = ("at the very top" if pct < 8 else "in the upper part" if pct < 35 else "in the middle" if pct < 65
           else "in the lower part" if pct < 88 else "at the very bottom")
    s = f"In the {a['region']}, {pos} (~{pct}% down the page text)"
    ref = []
    if a["before"]:
        ref.append(f"right after the text '{a['before'][-40:].strip()}'")
    if a["label"]:
        ref.append(f"under the heading / bold line '{a['label'][:50]}'")
    if ref:
        s += ", " + ", ".join(ref)
    kind = (" ".join(sorted(a["fmt"])) + " link") if a["fmt"] else "plain link"
    s += f", {kind} " + (f"#{a['k']} of {a['n']} in that section" if a["n"] > 1 else "(the only link in that section)")
    s += f", link text '{a['text'][:60]}'"
    if a["hidden"]:
        s = f"HIDDEN - visitors cannot see this link ({a['hidden']}). " + s
    return s


def describe_where(items) -> str:
    """one readable sentence: where on the page a link is (first visible place; other places are listed after it)"""
    if not items:
        return ""
    first = next((a for a in items if not a["hidden"]), items[0])
    s = _where_one(first)
    others = [a for a in items if a is not first]
    if others:
        regs = list(dict.fromkeys(("HIDDEN " if a["hidden"] else "") + a["region"] for a in others))
        s += f"  [also on this page: {', '.join(regs[:4])}]"
    return s



def classify_error(e: Exception) -> str:
    m = str(e).lower()
    if isinstance(e, httpx.ConnectTimeout):
        return "Timeout (could not connect)"       # the server never answered: blocked IP, firewall or site down
    if isinstance(e, httpx.ReadTimeout):
        return "Timeout (no data received)"        # connected, but the page never arrived: slow server
    if isinstance(e, httpx.TimeoutException) or "timeout" in m:
        return "Timeout"
    if "err_cert" in m or "err_ssl" in m:
        return "SSL Error"
    if "err_name_not_resolved" in m:
        return "DNS Error"
    if "err_connection" in m or "err_internet" in m or "err_proxy" in m or "err_tunnel" in m:
        return "Connection Error"
    if isinstance(e, httpx.TooManyRedirects):
        return "Redirect Loop"
    if "certificate" in m or "ssl" in m:
        return "SSL Error"
    if "getaddrinfo" in m or "name or service" in m or "nodename" in m:
        return "DNS Error"
    if isinstance(e, (httpx.ConnectError, httpx.RemoteProtocolError, httpx.ReadError)):
        return "Connection Error"
    return type(e).__name__


class HostGate:
    """Makes sure two requests to the same host start at least min_gap_min..min_gap_max seconds apart."""

    def __init__(self, lo, hi):
        self.lo, self.hi = lo, hi
        self.next_at: dict[str, float] = {}
        self.lock = asyncio.Lock()

    async def wait(self, url):
        host = urlparse(url).hostname or ""
        loop = asyncio.get_running_loop()
        async with self.lock:                       # reserve a time slot
            now = loop.time()
            slot = max(now, self.next_at.get(host, 0))
            self.next_at[host] = slot + random.uniform(self.lo, self.hi)
        if slot > now:
            await asyncio.sleep(slot - now)


class Fetcher:
    """HTTP fetcher that is polite to servers: limits are per SERVER (ip address), so many sites on the same hosting
    share them. When a server times out or answers 429/503 it is given a rest and tried again; when it keeps failing
    it is left alone for a while instead of being hammered (that is what gets a crawler blocked)."""
    WAITS = (5, 15, 40)

    def __init__(self, client, cfg):
        self.client, self.cfg = client, cfg
        self.gsem = asyncio.Semaphore(cfg["max_connections"])
        self.ip_of: dict[str, str] = {}
        self.ip_sems: dict[str, asyncio.Semaphore] = {}
        self.cool_until: dict[str, float] = {}
        self.recent_fail: dict[str, int] = defaultdict(int)
        self.strikes: dict[str, int] = defaultdict(int)
        self.blocked_until: dict[str, float] = {}
        self.gate = HostGate(cfg["min_gap_min"], cfg["min_gap_max"])

    async def _slot(self, url):
        host = urlparse(url).hostname or ""
        ip = self.ip_of.get(host)
        if ip is None:
            try:
                infos = await asyncio.get_running_loop().getaddrinfo(
                    host, None, type=socket.SOCK_STREAM, family=socket.AF_INET if self.cfg.get("ipv4_only") else 0)
                ip = infos[0][4][0]
            except Exception:
                ip = host
            self.ip_of[host] = ip
        sem = self.ip_sems.get(ip)
        if sem is None:
            sem = self.ip_sems[ip] = asyncio.Semaphore(self.cfg["per_host"])
        return ip, sem

    async def probe(self, url):
        """just check that the URL opens (no body is read, nothing is filled in or submitted)"""
        return await self.get(url, body=False)

    async def get(self, url, body=True, tries=None):
        """returns dict(status, error, ctype, text, final).  tries = number of attempts (default: 1 + transient_retries)"""
        out = {"status": None, "error": "Unknown", "ctype": "", "text": "", "final": url}
        ip, sem = await self._slot(url)
        loop = asyncio.get_running_loop()
        attempts = tries or (self.cfg["transient_retries"] + 1)
        for attempt in range(attempts):
            if self.blocked_until.get(ip, 0) > loop.time():          # this server is being left alone for now
                return {"status": None, "error": "Timeout (server not answering - skipped)", "ctype": "",
                        "text": "", "final": url}
            pause = self.cool_until.get(ip, 0) - loop.time()
            if pause > 0:
                await asyncio.sleep(pause)
            retry_after, rate_limited = None, False
            try:
                async with self.gsem, sem:
                    await self.gate.wait(url)
                    r = await self.client.send(self.client.build_request("GET", url), stream=True,
                                               follow_redirects=True)
                    try:
                        out = {"status": r.status_code, "error": None,
                               "ctype": r.headers.get("content-type", "").lower(),
                               "text": "", "final": str(r.url)}
                        ra = r.headers.get("retry-after", "")
                        retry_after = float(ra) if ra.strip().isdigit() else None
                        if body and r.status_code < 400 and ("html" in out["ctype"] or not out["ctype"]):
                            raw = await r.aread()
                            if len(raw) < 8_000_000:
                                out["text"] = raw.decode(r.encoding or "utf-8", errors="ignore")
                    finally:
                        await r.aclose()
                    if self.cfg.get("host_delay"):
                        await asyncio.sleep(self.cfg["host_delay"])
                st = out["status"]
                if st in (429, 503):
                    rate_limited = True
                elif st >= 500:                                       # 500/502/504: one quick second try
                    if attempt == 0:
                        await asyncio.sleep(2)
                        continue
                    return out
                else:
                    self.recent_fail[ip] = 0
                    self.strikes[ip] = 0
                    return out
            except Exception as e:  # noqa
                err = classify_error(e)
                out = {"status": None, "error": err, "ctype": "", "text": "", "final": url}
                if not (err.startswith("Timeout") or err == "Connection Error"):
                    return out                                        # DNS / SSL: trying again will not help
            # a transient failure: wait, and rest the whole server when it keeps happening
            self.recent_fail[ip] += 1
            wait = min(retry_after or self.WAITS[min(attempt, len(self.WAITS) - 1)], 90)
            if attempt < attempts - 1:
                if rate_limited or self.recent_fail[ip] >= 3:
                    self.cool_until[ip] = max(self.cool_until.get(ip, 0), loop.time() + wait)
                else:
                    await asyncio.sleep(wait)
                continue
            self.strikes[ip] += 1                                     # out of tries for this URL
            if self.strikes[ip] >= self.cfg["ip_fail_limit"]:
                self.blocked_until[ip] = loop.time() + self.cfg["ip_block_seconds"]
                self.strikes[ip] = 0
                log.warning("Server %s keeps failing - leaving it alone for %ss (it may be blocking this machine)",
                            ip, self.cfg["ip_block_seconds"])
            return out
        return out

    async def text(self, url):
        try:
            ip, sem = await self._slot(url)
            async with self.gsem, sem:
                await self.gate.wait(url)
                r = await self.client.get(url, follow_redirects=True)
                return r.text if r.status_code == 200 else ""
        except Exception:
            return ""


async def sitemap_urls(f: Fetcher, home: str) -> list[str]:
    out = []

    async def walk(u, depth):
        txt = await f.text(u)
        for loc in re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", txt):
            loc = loc.replace("&amp;", "&")
            if loc.lower().endswith(".xml") and depth < 2:
                await walk(loc, depth + 1)
            else:
                out.append(loc)

    await walk(urljoin(home, "/sitemap.xml"), 0)
    return out


def trailing_slash_variant(url: str) -> str:
    parsed = urlparse(url)
    if parsed.path and not parsed.path.endswith("/"):
        return parsed._replace(path=parsed.path + "/").geturl()
    return ""


def path_fallback_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.")
    if host == "kopema.in" and parsed.path.rstrip("/").lower() == "/contact":
        return parsed._replace(path="/contact-us", params="", query="", fragment="").geturl()
    return ""


async def fetch_page(f: Fetcher, url: str, tries=None) -> dict:
    result = await f.get(url, tries=tries)
    if result["error"] or result["status"] is None or result["status"] >= 400:
        alternate = trailing_slash_variant(url)
        if alternate:
            slash_result = await f.get(alternate, tries=tries)
            if not slash_result["error"] and slash_result["status"] is not None and slash_result["status"] < 400:
                return slash_result
        alternate = path_fallback_url(url)
        if alternate:
            alternate_result = await f.get(alternate, tries=tries)
            if not alternate_result["error"] and alternate_result["status"] is not None and alternate_result["status"] < 400:
                return alternate_result
    return result


async def crawl_site(site: dict, f: Fetcher, cfg: dict, rows: dict | None = None,
                     ext: dict | None = None) -> list[dict]:
    dq = cfg["drop_query_strings"]
    home = norm_page(resolve(site["url"], site["url"]), dq)
    host = host_key(home)
    hp = urlparse(home)
    excl = [re.compile(p) for p in cfg["exclude_url_patterns"]]
    ext_excl = [re.compile(p) for p in cfg["ignore_external_patterns"]]

    def canon(u: str) -> str:
        """same scheme / host spelling as the site entry (http vs https, www vs non-www), keep the path as is"""
        p = urlparse(u)
        if host_key(u) != host:
            return u
        return f"{hp.scheme}://{hp.netloc}{p.path or '/'}" + (f"?{p.query}" if p.query and not dq else "")

    def N(u: str) -> str:
        return norm_page(canon(u), dq)

    info: dict[str, dict] = {}          # url -> {"via": set, "depth": int|None}
    rows = {} if rows is None else rows
    ext = {} if ext is None else ext        # external url -> {text, first, pages}
    queue: list[str] = []

    def is_page(u):
        return host_key(u) == host and not urlparse(u).path.lower().endswith(SKIP_EXT)

    def discover(u, via, depth, src="", where=""):
        d = info.get(u)
        if d is None:
            info[u] = {"via": {via}, "depth": depth, "from": src,      # "from" = the page that links to it
                       "where": where}                                 # "where" = the spot on that page
            queue.append(u)
        else:
            d["via"].add(via)
            if not d.get("where") and where:
                d["where"] = where
            if depth is not None and (d["depth"] is None or depth < d["depth"]):
                d["depth"] = depth

    discover(home, "home", 0, "(start page)", "Start page of the site")
    sitemap_pending: list[str] = []
    if cfg["use_sitemap"]:
        for u in await sitemap_urls(f, home):
            u = resolve(u, home)
            if u and is_page(u) and not any(p.search(u) for p in excl):
                sitemap_pending.append(N(u))

    # a site's firewall may need a moment: retry the start page (waits 10 s, then 30 s) before the crawl begins
    warm_failed = False
    for wait in cfg["home_retry_waits"]:
        warm = await f.get(home, body=False, tries=1)
        if not warm["error"] and warm["status"] and warm["status"] < 500:
            warm_failed = False
            break
        warm_failed = True
        if warm["error"] and warm["error"].endswith("skipped)"):      # the server is being left alone: do not wait
            break
        log.warning("#%s %s: start page not answering (%s) - trying again in %ss", site["id"], site["name"],
                    warm["error"] or f"HTTP {warm['status']}", wait)
        await asyncio.sleep(wait)

    capped = False
    while queue or sitemap_pending:
        if not queue:            # pages reachable by links come first; sitemap-only pages are added last
            for u in sitemap_pending:
                discover(u, "sitemap", None, "sitemap.xml", "Listed in sitemap.xml only - no page on the site links to it")
            sitemap_pending = []
            continue
        if len(rows) >= cfg["max_pages_per_site"]:
            capped = True
            break
        batch = queue[: cfg["max_pages_per_site"] - len(rows)]
        del queue[: len(batch)]
        results = await asyncio.gather(*(fetch_page(f, u, tries=(1 if warm_failed else None)) for u in batch))
        warm_failed = False                       # only the very first batch (the start page) is tried just once
        for url, res in zip(batch, results):
            d = info[url]
            final = N(res["final"]) if res["final"] else url
            row = {"Site #": site["id"], "Site Name": site["name"], "Site URL": site["url"],
                   "Page URL": (canon(res["final"]) if res["final"] and final == url else url),
                   "_key": url, "Page Title": "", "HTTP Status": res["status"] or res["error"],
                   "Counted": "No", "Found Via": "+".join(sorted(d["via"])),
                   "Depth": d["depth"] if d["depth"] is not None else "", "Redirects To": "",
                   "Content Type": res["ctype"].split(";")[0],
                   "_anchors": 0, "_len": len(res["text"]), "_ctype": res["ctype"]}
            rows[url] = row
            if res["error"]:
                row["Counted"] = "No (error)"
                continue
            if res["status"] >= 400:
                row["Counted"] = "No (error)"
                continue
            if final != url:                       # redirected somewhere else
                row["Redirects To"] = final
                row["Counted"] = "No (redirect)"
                if host_key(final) == host and is_page(final) and final not in info:
                    discover(final, "redirect", d["depth"], row["Page URL"], f"Redirect target of {row['Page URL']}")
                continue
            if res["text"] == "" and res["ctype"] and "html" not in res["ctype"]:
                row["Counted"] = "No (not a page)"
                continue
            row["Counted"] = "Yes"
            p = PageParser()
            try:
                p.feed(res["text"])
            except Exception:
                pass
            row["Page Title"] = re.sub(r"\s+", " ", p.title).strip()
            row["_anchors"] = len(p.anchors)
            base = resolve(p.base, url) if p.base else url
            base = base or url
            nxt = (d["depth"] + 1) if d["depth"] is not None else None
            try:                                   # where on this page every link sits (for the "Found At" column)
                ctxmap = locate_map(res["text"], base)
            except Exception:
                ctxmap = {}
            for raw, text in p.anchors:
                t = resolve(raw, base)
                if not t or any(x.search(t) for x in excl):
                    continue
                if is_page(t):
                    discover(N(t), "link", nxt, row["Page URL"], describe_where(ctxmap.get(t)))
                elif host_key(t) != host and not any(x.search(t) for x in ext_excl):   # another site / subdomain
                    e = ext.get(t)
                    if e is None:
                        ext[t] = {"text": text, "first": row["Page URL"], "pages": {row["Page URL"]},
                                  "where": describe_where(ctxmap.get(t))}
                    else:
                        e["pages"].add(row["Page URL"])
                        if not e["text"] and text:
                            e["text"] = text
    for r in rows.values():                        # refresh "found via" / depth after later discoveries
        d = info[r["_key"]]
        r["Found Via"] = "+".join(sorted(d["via"]))
        r["Found On"] = d.get("from", "")
        r["Found At"] = d.get("where", "")
        r["Depth"] = d["depth"] if d["depth"] is not None else ""
    if capped:
        log.warning("#%s %s hit the page cap (%d)", site["id"], site["name"], cfg["max_pages_per_site"])
    out = list(rows.values())
    if capped and out:
        out[0]["_capped"] = True
    return out


class BrowserFetcher:
    """Same interface as Fetcher, but pages are loaded in a real browser (Microsoft Edge). The browser uses the
    company proxy / sign-in of this PC and runs JavaScript, so menus built by scripts are found too."""

    def __init__(self, context, cfg):
        self.ctx, self.cfg = context, cfg
        self.sem = asyncio.Semaphore(cfg["browser_pages_parallel"])          # tabs that crawl pages
        self.psem = asyncio.Semaphore(cfg["browser_probe_parallel"])         # tabs that open external links
        self.gate = HostGate(cfg["min_gap_min"], cfg["min_gap_max"])         # 1-2 s between hits to one host

    async def probe(self, url):
        """Open a link / form in the browser and report how it loaded. Nothing is filled in or clicked."""
        out = {}
        for attempt in range(2):
            out = {"status": None, "error": None, "title": "", "body": "", "final": url}
            await self.gate.wait(url)
            async with self.psem:
                page = await self.ctx.new_page()
                responses = []

                def record_response(response):
                    responses.append((response.url, response.status))

                page.on("response", record_response)
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.cfg["probe_goto_timeout_ms"])
                    out["status"] = resp.status if resp else None
                    out["final"] = urldefrag(page.url)[0]
                    await asyncio.sleep(self.cfg["probe_settle_seconds"])

                    parsed_url = urlparse(url)
                    if (
                        (parsed_url.hostname or "").lower().removeprefix("www.") == "milltowndental.com"
                        and parsed_url.path.rstrip("/").lower() == "/blog/why-should-i-use-fluoride"
                    ):
                        await page.wait_for_timeout(10000)
                        out["final"] = urldefrag(page.url)[0]
                        final_host = (urlparse(out["final"]).hostname or "").lower().removeprefix("www.")
                        final_path = urlparse(out["final"]).path.rstrip("/").lower() or "/"
                        if final_host == "milltowndental.com" and final_path == "/":
                            out["status"] = 200

                    if urlparse(url).hostname == "forms.gle":
                        google_responses = [
                            status for response_url, status in responses
                            if urlparse(response_url).hostname == "docs.google.com"
                            and "/forms/" in urlparse(response_url).path
                        ]
                        if google_responses:
                            out["status"] = google_responses[-1]
                    if out["status"] and out["status"] < 400:
                        try:
                            await page.wait_for_load_state("load", timeout=self.cfg["probe_load_wait_ms"])
                        except Exception:
                            pass
                        await asyncio.sleep(self.cfg["probe_settle_seconds"])
                        out["title"] = (await page.title()) or ""
                        out["body"] = await page.evaluate(
                            "() => (document.body ? document.body.innerText : '').slice(0, 800)")
                except Exception as e:  # noqa
                    if "download is starting" in str(e).lower():          # a file link (PDF etc.) - it does open
                        out["status"] = 200
                    else:
                        out["error"] = classify_error(e)
                finally:
                    await page.close()
            if not out["error"] or out["error"] in ("DNS Error", "SSL Error"):
                break
            await asyncio.sleep(1)
        return out

    async def get(self, url, body=True, tries=None):
        out = {"status": None, "error": "Unknown", "ctype": "", "text": "", "final": url}
        for attempt in range(self.cfg["retries"] + 1):
            await self.gate.wait(url)
            async with self.sem:
                page = await self.ctx.new_page()
                try:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.cfg["browser_goto_timeout_ms"])
                    status = resp.status if resp else None
                    ctype = (resp.headers.get("content-type", "") if resp else "").lower()
                    out = {"status": status, "error": None, "ctype": ctype, "text": "",
                           "final": urldefrag(page.url)[0]}
                    if body and status and status < 400 and ("html" in ctype or not ctype):
                        try:
                            await page.wait_for_load_state("networkidle", timeout=self.cfg["browser_idle_wait_ms"])
                        except Exception:
                            pass
                        try:                                   # trigger lazily loaded project lists / menus
                            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                            await asyncio.sleep(self.cfg["browser_scroll_pause"])
                        except Exception:
                            pass
                        out["text"] = await page.content()      # the page AFTER JavaScript ran
                    return out
                except Exception as e:  # noqa
                    if "download is starting" in str(e).lower():          # a file link (PDF etc.) - it does open
                        return {"status": 200, "error": None, "ctype": "application/octet-stream",
                                "text": "", "final": url}
                    out = {"status": None, "error": classify_error(e), "ctype": "", "text": "", "final": url}
                finally:
                    await page.close()
            await asyncio.sleep(1)
        return out

    async def text(self, url):
        await self.gate.wait(url)
        async with self.sem:
            page = await self.ctx.new_page()
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                return (await resp.text()) if resp and resp.status == 200 else ""
            except Exception:
                return ""
            finally:
                await page.close()


async def start_browser(insecure: bool, show: bool = False, engine: str = "auto", block_hosts=(), proxy: str | None = None):
    """Start a browser. Default order: Python's own Chromium, then the installed Microsoft Edge (managed PCs often block one of them)."""
    from playwright.async_api import async_playwright
    pw = await async_playwright().start()
    safe = ["--disable-gpu", "--disable-extensions", "--no-first-run", "--no-default-browser-check",
            "--disable-features=msEdgeStartupBoost,msEdgeSync"]
    edge = [
        ("Edge in the background", dict(channel="msedge", headless=True)),
        ("Edge in the background, safe flags", dict(channel="msedge", headless=True, args=safe)),
        ("Edge with a window (moved off-screen)",
         dict(channel="msedge", headless=False, args=safe + ["--window-position=-2400,0"])),
    ]
    own = [("Python's own Chromium (Playwright)", dict(headless=True)),
           ("Python's own Chromium with a window", dict(headless=False))]
    if show:
        edge = [("Edge with a visible window", dict(channel="msedge", headless=False, args=safe))]
        own = [("Python's own Chromium with a window", dict(headless=False))]
    attempts = {"edge": edge, "chromium": own}.get(engine, own + edge)       # auto = Python's own Chromium first, then Edge
    browser, used, errors = None, None, []
    for label, opts in attempts:
        try:
            browser = await pw.chromium.launch(**opts)
            used = label
            break
        except Exception as e:  # noqa
            errors.append(f"- {label}: {' '.join(str(e).split())[:600]}")
            log.warning("Could not start %s - trying the next way...", label)
    if browser is None:
        await pw.stop()
        sys.exit("No browser could be started by the script:\n" + "\n".join(errors) +
                 "\n\nTry: 1) save your work, then close ALL Edge windows and background Edge processes:"
                 "  taskkill /F /IM msedge.exe /T   2) for Python's own browser run once:"
                 "  python -m playwright install chromium   then:  python page_lister.py --engine chromium"
                 "   3) If it still fails, send me the text above.")
    ctx_opts: dict = {"user_agent": UA, "viewport": {"width": 1366, "height": 768},
                      "ignore_https_errors": insecure}
    if proxy:
        ctx_opts["proxy"] = {"server": proxy}
    ctx = await browser.new_context(**ctx_opts)

    async def block_heavy(route):                        # images/fonts/video/trackers are not needed to find links
        req = route.request
        if req.resource_type in ("image", "media", "font") or any(h in req.url for h in block_hosts):
            await route.abort()
        else:
            await route.continue_()

    await ctx.route("**/*", block_heavy)
    return pw, browser, ctx, used


async def public_ip(client) -> str:
    """the internet address this machine uses (what a website's firewall sees)"""
    try:
        r = await client.get("https://checkip.amazonaws.com", timeout=6)
        ip = r.text.strip()
        return ip if re.fullmatch(r"[0-9a-fA-F:.]{3,45}", ip) else ""
    except Exception:
        return ""


def tls_verify(insecure: bool):
    """Use the Windows certificate store when available (needed behind company proxies)."""
    if insecure:
        return False, "certificate verification OFF (--insecure)"
    try:
        import ssl
        import truststore
        return truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT), "using the operating system certificate store"
    except Exception:
        return True, "using the default (certifi) certificates - 'pip install truststore' if you get SSL errors"


def detect_proxy(explicit: str | None, test_url: str):
    """Python does not use the proxy a browser uses unless told to. Look for it."""
    if explicit:
        return explicit, "from --proxy"
    try:                                           # reads Windows Internet Options / environment variables
        from urllib.request import getproxies
        px = getproxies()
        p = px.get("https") or px.get("http")
        if p:
            return (p if "://" in p else "http://" + p), "Windows/system proxy settings"
    except Exception:
        pass
    try:                                           # automatic configuration script (PAC), needs: pip install pypac
        from pypac import get_pac
        pac = get_pac()
        if pac:
            host = urlparse(test_url).netloc
            for part in pac.find_proxy_for_url(test_url, host).split(";"):
                part = part.strip()
                if part.upper().startswith("PROXY "):
                    return "http://" + part[6:].strip(), "proxy auto-config (PAC) script"
    except Exception:
        pass
    return None, "none found (direct connection)"


def diagnose(site: dict, rows: list[dict]) -> str:
    """Explain why a site produced so few pages."""
    h = rows[0] if rows else {}
    st = h.get("HTTP Status")
    if st in (None, "Script Error"):
        return "no response data"
    if not isinstance(st, int):
        hints = {"SSL Error": "TLS/certificate problem (company proxy?) -> run: pip install truststore  (or use --insecure)",
                 "DNS Error": "the site name cannot be resolved from this network",
                 "Timeout": ("no answer from the site. If it opens in your browser, the browser is going through a proxy "
                     "that this script is not using -> see the 'Proxy:' line above, try --proxy http://host:port, "
                     "or run without --http (the default browser mode)"),
                 "Connection Error": "connection refused/reset (firewall or proxy blocking)"}
        hint = hints.get(st) or next((v for k, v in hints.items() if st.startswith(k)), "")
        if st == "Timeout (could not connect)":
            hint = ("this server could not even connect to the site. Typical causes: the site's firewall temporarily "
                    "blocked this server's IP address after many requests (wait 15-30 minutes and try again), or the "
                    "site is down. Check from the server:  curl -I -m 15 <site url>")
        return f"homepage could not be loaded: {st}. {hint}".strip()
    if st >= 400:
        return f"homepage returned HTTP {st} (site or proxy is blocking this script) -> pages cannot be discovered here"
    if h.get("Redirects To"):
        return f"homepage redirects to {h['Redirects To']}"
    if h.get("_anchors", 0) == 0:
        return (f"homepage loaded (HTTP {st}, {h.get('_len', 0)} chars of HTML) but contains 0 links in its HTML "
                f"-> the menu is built by JavaScript. Run without --http (the default browser mode)")
    return (f"homepage loaded (HTTP {st}) with {h.get('_anchors')} links but none lead to other pages of this site")


class LiveCsv:
    """Appends rows to the CSV as soon as each site finishes, so the file can be watched in real time."""

    def __init__(self, path: Path, cols: list[str]):
        self.cols, self.pending, self.count, self.warned = cols, [], 0, False
        self.path = path
        try:
            self._create()
        except PermissionError:
            self.path = path.with_name(f"{path.stem}_{datetime.now():%H%M%S}.csv")
            log.warning("%s is open in Excel - writing to %s instead", path.name, self.path.name)
            self._create()

    def _create(self):
        with open(self.path, "w", newline="", encoding="utf-8-sig") as fh:
            csv.DictWriter(fh, fieldnames=self.cols).writeheader()

    def add(self, rows: list[dict]):
        self.pending.extend(rows)
        try:
            with open(self.path, "a", newline="", encoding="utf-8") as fh:
                csv.DictWriter(fh, fieldnames=self.cols, extrasaction="ignore").writerows(self.pending)
            self.count += len(self.pending)
            self.pending = []
            self.warned = False
        except PermissionError:
            if not self.warned:
                log.warning("CSV is locked (open in Excel?) - rows are kept in memory and will be saved when it "
                            "is closed. Tip: view it in Notepad/VS Code, or open a COPY in Excel.")
                self.warned = True


COLS = ["Site #", "Site Name", "Site URL", "Page URL", "Status"]
TRACE_COLS = COLS + ["Found On", "Found At", "Redirects To"]          # only with --trace

SOFT_ERROR_RE = re.compile(r"\b(404|403|502|503)\b|page not found|not found|access denied|forbidden|"
                           r"bad gateway|service unavailable", re.I)


def soft_error(title: str) -> bool:
    """page answered 200 but its title says it is an error page"""
    return bool(SOFT_ERROR_RE.search(title or ""))


BOT_BLOCK_CODES = (401, 403, 429, 999)          # "automated tools not welcome" - the page itself opens in a browser
SOCIAL_HOSTS = ("facebook.com", "fb.com", "instagram.com", "linkedin.com", "x.com", "twitter.com",
                "wa.me", "whatsapp.com", "t.me")
SOCIAL_OK_CODES = (400, 401, 403, 429, 999)     # social sites answer these (Facebook: 400) to anything but a browser


def apply_status_config(cfg: dict):
    """take the social-site list from config.yaml (page_lister: social_hosts: [...])"""
    global SOCIAL_HOSTS
    SOCIAL_HOSTS = tuple(cfg.get("social_hosts") or SOCIAL_HOSTS)


def status_text(res: dict, internal: bool, requested: str = "") -> str:
    """Human readable result of opening a URL (nothing is filled in or submitted). `requested` = the URL (optional)."""
    st, err = res.get("status"), res.get("error")
    final = res.get("final", "")
    if st is not None and st >= 400 and final:
        source = urlparse(requested)
        destination = urlparse(final)
        source_host = (source.hostname or "").lower().removeprefix("www.")
        final_host = (destination.hostname or "").lower().removeprefix("www.")
        if source.scheme == "http" and destination.scheme == "https" and source_host == final_host:
            return f"OK (redirects to {final})"
    if (
        host_key(requested) == "forms.gle"
        and host_key(final) == "docs.google.com"
        and "/forms/" in urlparse(final).path
    ):
        return f"OK (redirects to {final})"
    if err:
        return f"Not loading - {err}"
    if st is None:
        return "Not loading - no response"
    if st >= 400:
        if not internal:
            host = host_key(requested) if requested else ""
            if st in BOT_BLOCK_CODES:           # e.g. Cloudflare / news sites: 403, rate limits: 429
                return f"OK (HTTP {st}: the site blocks automated checks - not verified)"
            if st in SOCIAL_OK_CODES and any(host == h or host.endswith("." + h) for h in SOCIAL_HOSTS):
                return f"OK (HTTP {st}: {host} does not answer automated checks - not verified)"
        return f"Not loading - HTTP {st} {httpx.codes.get_reason_phrase(st)}".strip()
    title = res.get("title", "")
    if soft_error(title):
        return f"Not loading - page shows '{title[:50]}'"
    body = (res.get("body") or "").lower()
    if "no longer accepting responses" in body:
        return "Form opens but is closed - not accepting responses"
    if "file you have requested does not exist" in body:
        return "Not loading - form does not exist"
    return "OK"


def row_status(r: dict) -> str:
    exception_status = ok_exception_status(r.get("Page URL", ""), r.get("Found On", ""), r.get("Found At", ""))
    if exception_status:
        return exception_status
    st = r.get("HTTP Status")
    redirects = r.get("Redirects To", "")
    if redirects:
        source = urlparse(r.get("Page URL", ""))
        destination = urlparse(redirects)
        source_host = (source.hostname or "").lower().removeprefix("www.")
        final_host = (destination.hostname or "").lower().removeprefix("www.")
        if source.scheme == "http" and destination.scheme == "https" and source_host == final_host:
            return f"OK (redirects to {redirects})"
        final_host = (urlparse(redirects).hostname or "").lower()
        if (
            (urlparse(r.get("Page URL", "")).hostname or "").lower() == "forms.gle"
            and final_host == "docs.google.com"
            and "/forms/" in urlparse(redirects).path
        ):
            return f"OK (redirects to {redirects})"
    if isinstance(st, int):
        if st >= 400:
            return f"Not loading - HTTP {st} {httpx.codes.get_reason_phrase(st)}".strip()
        if soft_error(r.get("Page Title", "")):
            return f"Not loading - page shows '{r['Page Title'][:50]}'"
        if r.get("Redirects To"):
            return f"OK (redirects to {r['Redirects To']})"
        return "OK"
    return f"Not loading - {st}"


def _hidden_link_exception(page_url: str, found_on: str, found_at: str) -> str:
    return "OK (hidden link; ignored)" if found_at.startswith("HIDDEN -") else ""


def _sitemap_only_exception(page_url: str, found_on: str, found_at: str) -> str:
    return "OK (sitemap-only page; no page links to it)" if found_on == "sitemap.xml" else ""


def _rera_karnataka_exception(page_url: str, found_on: str, found_at: str) -> str:
    host = (urlparse(page_url).hostname or "").lower().removeprefix("www.")
    if host == "rera.karnataka.gov.in":
        return "OK (Karnataka RERA portal; exception)"
    return ""


def _vamsiram_external_link_exception(page_url: str, found_on: str, found_at: str) -> str:
    page_host = (urlparse(found_on).hostname or "").lower().removeprefix("www.")
    host = (urlparse(page_url).hostname or "").lower().removeprefix("www.")
    path = urlparse(found_on).path.rstrip("/").lower()
    if page_host == "vamsirambuilders.com":
        if host == "abflussreinigung-wien.com" and path == "/jyothi-granules":
            return "OK (known external-link exception; ignored)"
        if host == "ghostwriterdoktorarbeit.de" and path == "/urban-farming-high-rise-buildings":
            return "OK (known external-link exception; ignored)"
    return ""


def _indiamedtoday_external_link_exception(page_url: str, found_on: str, found_at: str) -> str:
    source_host = (urlparse(found_on).hostname or "").lower().removeprefix("www.")
    source_path = urlparse(found_on).path.rstrip("/").lower()
    link_host = (urlparse(page_url).hostname or "").lower().removeprefix("www.")
    link_path = urlparse(page_url).path.rstrip("/").lower()
    if (
        source_host == "indiamedtoday.com"
        and source_path == "/biocon-announces-approval-for-biosimilar-pertuzumab-in-brazil-through-local-partner-bionovis"
        and link_host == "biocon.com"
        and link_path in {
            "/biocon-gets-u-s-fda-approval-for-pebrilzo-pertuzumab-qcay-injection-a-biosimilar-to-perjeta-expanding-its-oncology-portfolio",
            "/biocons-pertuzumab-gets-marketing-authorization-in-eu-first-biosimilar-approved-under-new-tailored-clinical-approach",
        }
    ):
        return "OK (known external-link exception; ignored)"
    if (
        source_host == "indiamedtoday.com"
        and source_path == "/zydus-launches-worlds-first-nivolumab-biosimilar-tishtha-in-india-at-one-fourth-the-cost"
        and link_host == "whalesbook.com"
        and link_path == "/news/english/healthcarebiotech/zydus-lifesciences-launches-worlds-first-nivolumab-biosimilar-in-india-bolstering-oncology-access/6971c2a413e7582881bcc112"
    ):
        return "OK (known external-link exception; ignored)"
    return ""


OK_EXCEPTION_RULES = (
    _hidden_link_exception,
    _sitemap_only_exception,
    _rera_karnataka_exception,
    _vamsiram_external_link_exception,
    _indiamedtoday_external_link_exception,
)


def ok_exception_status(page_url: str, found_on: str, found_at: str) -> str:
    for rule in OK_EXCEPTION_RULES:
        status = rule(str(page_url or ""), str(found_on or ""), str(found_at or ""))
        if status:
            return status
    return ""


def row_status_sort_key(row: dict) -> int:
    """Order a site report as: NOT OK, OK with an exception, then remaining rows."""
    status = str(row.get("Status") or "").strip()
    if status.startswith("OK ("):
        return 1
    if status.startswith("OK") or status.startswith("Not checked"):
        return 2
    return 0


def build_site_rows(site: dict, rows: list[dict], ext: dict) -> list[dict]:
    """Pages in crawl (menu) order. Right after the page where an external link was first found, that
    external link is listed with the PAGE it was found on in the 'Site URL' column."""
    by_page: dict[str, list] = {}
    for url, e in ext.items():
        by_page.setdefault(e["first"], []).append(url)
    out = []

    def line(site_url, page_url, status, found_on="", redirects="", found_at=""):
        return {"Site #": site["id"], "Site Name": site["name"], "Site URL": site_url,
                "Page URL": page_url, "Status": status, "Found On": found_on, "Found At": found_at,
                "Redirects To": redirects}

    for r in rows:
        out.append(line(site["url"], r["Page URL"], row_status(r), r.get("Found On", ""), r.get("Redirects To", ""),
                        r.get("Found At", "")))
        for u in by_page.pop(r["Page URL"], []):
            status = ok_exception_status(u, r["Page URL"], ext[u].get("where", "")) or ext[u].get("status", "")
            out.append(line(r["Page URL"], u, status, r["Page URL"],
                            found_at=ext[u].get("where", "")))
    for first, urls in by_page.items():          # links whose source page is not in the list (rare)
        for u in urls:
            status = ok_exception_status(u, first, ext[u].get("where", "")) or ext[u].get("status", "")
            out.append(line(first, u, status, first, found_at=ext[u].get("where", "")))
    return sorted(out, key=row_status_sort_key)


def write_site_file(folder: Path, site: dict, rows: list[dict], cols: list[str] = COLS):
    name = re.sub(r"[^A-Za-z0-9]+", "-", site["name"]).strip("-")[:40] or "site"
    path = folder / f"{site['id']}_{name}.csv"
    try:
        with open(path, "w", newline="", encoding="utf-8-sig") as fh:
            w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
            w.writeheader()
            w.writerows(rows)
    except PermissionError:
        log.warning("%s is open in Excel - could not update it", path.name)


ISSUE_COLS = COLS + ["Type", "Checked At", "Found On", "Found At"]


def issue_rows_from(final_rows: list[dict], sites: list[dict]) -> list[dict]:
    """Every row whose Status is not OK (Not loading / Check manually / Form closed ...). 'Not checked' is skipped."""
    site_url = {s["id"]: s["url"] for s in sites}
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    out = []
    for r in final_rows:
        st = r["Status"]
        if st.startswith("OK") or st.startswith("Not checked"):
            continue
        typ = "Page" if host_key(r["Page URL"]) == host_key(site_url.get(r["Site #"], "")) else "External link"
        out.append({**r, "Type": typ, "Checked At": stamp})
    return out


def _write_issue_csv(path: Path, rows: list[dict]) -> Path:
    try:
        fh = open(path, "w", newline="", encoding="utf-8-sig")
    except PermissionError:                                   # open in Excel
        path = path.with_name(f"{path.stem}_{datetime.now():%H%M%S}.csv")
        fh = open(path, "w", newline="", encoding="utf-8-sig")
    with fh:
        w = csv.DictWriter(fh, fieldnames=ISSUE_COLS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    return path


def rewrite_sorted(live: "LiveCsv", cols: list[str], rows: list[dict]) -> Path:
    tmp = live.path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    try:
        os.replace(tmp, live.path)
        return live.path
    except PermissionError:
        alt = live.path.with_name(live.path.stem + "_sorted.csv")
        os.replace(tmp, alt)
        log.warning("%s is open in Excel - sorted copy saved as %s", live.path.name, alt.name)
        return alt


def rewrite_fixed_csv(path: Path, cols: list[str], rows: list[dict]) -> Path:
    """Overwrite the named recheck report; repeated runs replace, rather than append."""
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    try:
        os.replace(tmp, path)
    except PermissionError:
        alt = path.with_name(path.stem + "_updated.csv")
        os.replace(tmp, alt)
        log.warning("%s is open in Excel - recheck copy saved as %s", path.name, alt.name)
        return alt
    return path


def read_recheck_working(path: Path) -> set[tuple[str, str]]:
    """Read recheck CSV rows that passed and return (Site #, Page URL) keys."""
    if not path.exists():
        return set()
    text = path.read_text(encoding="utf-8-sig")
    reader = csv.DictReader(text.splitlines(), delimiter=",")
    working = set()
    for r in reader:
        if (r.get("Result") or "").strip().upper() == "WORKING":
            sid = (r.get("Site #") or "").strip()
            url = (r.get("Page URL") or "").strip()
            if sid and url:
                working.add((sid, url))
    return working


def _csv_row_count(path: Path) -> int:
    if not path.exists():
        return 0
    text = path.read_text(encoding="utf-8-sig")
    return sum(1 for _ in csv.DictReader(text.splitlines(), delimiter=","))


def run_recheck(args, issue_path: Path) -> tuple[set[tuple[str, str]], list[Path]]:
    """Run recheck.py and return its working-row keys plus generated report paths."""
    cmd = [sys.executable, str(ROOT / "recheck.py"), "--input", str(issue_path)]
    if args.site:
        cmd += ["--site", *[str(s) for s in args.site]]
    cmd += ["--engine", args.engine]
    if args.proxy:
        cmd += ["--proxy", args.proxy]
    if args.show_browser:
        cmd.append("--show-browser")

    log.info("Rechecking %d issue row(s) with recheck.py", _csv_row_count(issue_path))
    result = subprocess.run(cmd, cwd=ROOT)
    if result.returncode != 0:
        raise RuntimeError(f"recheck.py exited with status {result.returncode}")

    day = datetime.now().strftime("%Y-%m-%d")
    all_path = issue_path.parent / f"recheck_{day}.csv"
    bad_path = issue_path.parent / f"recheck_still_failing_{day}.csv"
    if not all_path.exists():
        raise RuntimeError(f"recheck.py did not create {all_path}")
    return read_recheck_working(all_path), [all_path, bad_path] if bad_path.exists() else [all_path]


# ----------------------------------------------------------------------------------------------- e-mail
EMAIL_HELP = """
E-mail is switched on (--email / --test-email) but the login is not set. Set two environment variables:

  EMAIL_USER           the Gmail address that SENDS the mail (it can be premshaw.ai@gmail.com itself)
  EMAIL_APP_PASSWORD   a Gmail 'App password' - NOT the normal password.
                       Create it at https://myaccount.google.com/apppasswords (2-Step Verification must be on)

Windows PowerShell (this window only):
  $env:EMAIL_USER = "premshaw.ai@gmail.com"
  $env:EMAIL_APP_PASSWORD = "abcd efgh ijkl mnop"
Windows (permanent, open a new window afterwards):
  setx EMAIL_USER "premshaw.ai@gmail.com"
  setx EMAIL_APP_PASSWORD "abcdefghijklmnop"
Linux / AWS server, for this terminal only:
  export EMAIL_USER="premshaw.ai@gmail.com"
  export EMAIL_APP_PASSWORD="abcdefghijklmnop"
Linux / AWS server, saved (read automatically, also by the run-at-boot service): put the same two lines,
  without the word export, in a file named config.env in the same folder as page_lister.py, then:  chmod 600 config.env
Optional: EMAIL_TO (recipients, default premshaw.ai@gmail.com and rajnandni.ai@gmail.com), SMTP_HOST, SMTP_PORT.

No Gmail password at all? Python only hands the mail to a mail server, so you need a server that accepts it.
If your company IT gives you an internal SMTP relay that needs no login, set (config.env or export):
  SMTP_HOST=smtp-relay.yourcompany.com
  SMTP_PORT=25
  EMAIL_FROM=you@yourcompany.com
and leave EMAIL_USER / EMAIL_APP_PASSWORD empty. (If that relay does need a login, set those two as well.)
"""


def load_env_file(path: Path):
    """Read KEY="value" lines from config.env (next to this script) into the environment.
    Variables that are already set in the terminal win. This lets  python page_lister.py --email  work on a
    Linux server without typing  export ...  every time."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key, val = key.strip().removeprefix("export ").strip(), val.strip()
        if val[:1] in ("\"", "'"):
            end = val.find(val[0], 1)
            val = val[1:end] if end != -1 else val[1:]    # quoted value (a missing closing quote is tolerated)
        else:
            val = val.split(" #")[0].strip().strip("\"'")   # unquoted: drop a trailing comment and stray quotes
        if key and key not in os.environ:
            os.environ[key] = val


def email_settings(cfg: dict, args) -> dict:
    user = os.environ.get("EMAIL_USER", "").strip()
    pwd = os.environ.get("EMAIL_APP_PASSWORD", "").replace(" ", "").strip().strip("\"'")
    to = args.email_to or os.environ.get("EMAIL_TO") or cfg["email_to"]
    host = os.environ.get("SMTP_HOST", cfg["smtp_host"])
    return {"user": user, "pwd": pwd, "from": os.environ.get("EMAIL_FROM", user or "page-lister@localhost"),
            "to": [t.strip() for t in re.split(r"[;,]", to) if t.strip()],
            "host": host, "custom_host": host != cfg["smtp_host"], "debug": bool(getattr(args, "email_debug", False)),
            "port": int(os.environ.get("SMTP_PORT", cfg["smtp_port"]))}


def send_email(es: dict, subject: str, body: str, attachments: list[Path], html: str | None = None) -> str:
    """Send a plain-text e-mail with CSV files attached. Returns a note about attachments that were skipped."""
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = es["from"], ", ".join(es["to"]), subject
    note, total, files = "", 0, []
    for p in attachments:
        data = Path(p).read_bytes()
        total += len(data)
        if total > 20_000_000:                      # Gmail's limit is 25 MB
            note = f"{Path(p).name} was NOT attached (over the 20 MB limit) - it is on the machine that ran the script."
            continue
        files.append((Path(p).name, data))
    msg.set_content(body + (("\n\n" + note) if note else ""))      # body first, then the attachments
    if html:
        msg.add_alternative(html.replace("</body>", f"<p>{html_lib.escape(note)}</p></body>") if note else html,
                            subtype="html")
    for name, data in files:
        if name.lower().endswith(".zip"):
            msg.add_attachment(data, maintype="application", subtype="zip", filename=name)
        else:
            msg.add_attachment(data, maintype="text", subtype="csv", filename=name)
    try:
        import truststore
        ctx = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)      # company proxies: use the OS certificate store
    except Exception:
        ctx = ssl.create_default_context()

    def only_plain(srv):
        """smtplib tries AUTH PLAIN and then AUTH LOGIN. When the password is wrong Gmail drops the connection after
        the first try, and the real answer (535 BadCredentials) gets hidden. Use PLAIN only."""
        if "auth" in getattr(srv, "esmtp_features", {}):
            srv.esmtp_features["auth"] = "PLAIN"

    def deliver(port: int):
        if port == 465:
            with smtplib.SMTP_SSL(es["host"], port, timeout=60, context=ctx) as srv:
                if es["debug"]:
                    srv.set_debuglevel(1)
                if es["user"] and es["pwd"]:
                    only_plain(srv)
                    srv.login(es["user"], es["pwd"])
                srv.send_message(msg)
        else:
            with smtplib.SMTP(es["host"], port, timeout=60) as srv:
                if es["debug"]:
                    srv.set_debuglevel(1)
                srv.ehlo()
                if srv.has_extn("starttls"):                  # encrypt when the server supports it
                    srv.starttls(context=ctx)
                    srv.ehlo()
                if es["user"] and es["pwd"]:                  # a company relay inside the network may need no login
                    only_plain(srv)
                    srv.login(es["user"], es["pwd"])
                srv.send_message(msg)

    network_errors = (smtplib.SMTPServerDisconnected, smtplib.SMTPConnectError, ConnectionError, TimeoutError)
    try:
        deliver(es["port"])
    except network_errors as first:                           # login errors are NOT retried
        if es["port"] == 587 and not es["custom_host"]:
            log.warning("Port 587 failed (%s) - trying port 465 (SSL) ...", first)
            try:
                deliver(465)
            except Exception as second:  # noqa
                raise RuntimeError(f"port 587: {first} | port 465: {second}") from second
        else:
            raise
    return note


def email_error_hint(e: Exception) -> str:
    m = str(e)
    ml = m.lower()
    if "534" in m or "535" in m or "application-specific" in ml or "badcredentials" in ml:
        return ("Gmail refused the login. Use an App password (https://myaccount.google.com/apppasswords), "
                "not the normal password, and check EMAIL_USER is the same account.")
    if "unexpectedly closed" in ml or "disconnected" in ml or "421" in m or "closed the connection" in ml:
        return ("The mail server accepted the connection and then closed it (ports 587 and 465 were both tried). Likely: "
                "1) a firewall / proxy cuts SMTP traffic - on AWS check the instance Security group OUTBOUND rules "
                "(allow all, or TCP 587 and 465) and the subnet's network ACL; 2) the server's IP address is refused "
                "(some mail servers reject cloud addresses). Run again with  --email-debug  to see the conversation "
                "(do not share the AUTH line). Alternative: send the files with S3 / Amazon SES instead.")
    if isinstance(e, (TimeoutError, ConnectionError, OSError)) or "timed out" in ml:
        return ("Could not reach the mail server (smtp.gmail.com port 587/465). Company networks often block it - "
                "it normally works from home or from an AWS server whose Security group allows outbound traffic.")
    return "See the error above."


def is_issue(status: str) -> bool:
    return status.startswith("Not loading") or status.startswith("Form opens but is closed")


def summarize_sites(outcomes, notes: dict) -> list[dict]:
    """One row per site that was run: Status OK / ISSUES / CHECK, what the issue is, and a short description."""
    out = []
    for site, rows, secs, ext in outcomes:
        bad_p = sum(is_issue(row_status(r)) for r in rows)
        est = [e.get("status", "") for e in ext.values()]
        bad_e = sum(is_issue(x) for x in est)
        manual = sum(x.startswith("Check manually") for x in est)
        note = notes.get(site["id"], "").strip()
        parts = []
        if bad_p:
            parts.append(f"{bad_p} page{'s' if bad_p != 1 else ''}")
        if bad_e:
            parts.append(f"{bad_e} external link{'s' if bad_e != 1 else ''}")
        issue = f"{' + '.join(parts)} with issues" if parts else "NO Issue"
        desc = f"{len(rows)} page{'s' if len(rows) != 1 else ''} and {len(ext)} external link{'s' if len(ext) != 1 else ''} checked"
        if manual:
            desc += f"; {manual} link{'s' if manual != 1 else ''} to check manually (site blocks automated checks)"
        if note:
            desc += f"; {note}"
        status = "ISSUES" if parts else ("CHECK" if (manual or note) else "OK")
        out.append({"id": site["id"], "name": site["name"], "url": site["url"], "status": status,
                    "issue": issue, "desc": desc})
    return out


def render_email_table(summary: list[dict], head: list[str], attach_name: str, footer: str | None = None):
    """returns (plain_text, html) - same table as the original sheet: #, Website Name, URL, Status, Issue, Description"""
    esc = html_lib.escape
    text = list(head) + [""]
    w = max([len(r["name"]) for r in summary] + [12])
    text.append(f"{'#':>3}  {'Website Name':<{w}}  {'Status':<6}  Issue / Description")
    for r in summary:
        text.append(f"{r['id']:>3}  {r['name']:<{w}}  {r['status']:<6}  {r['issue']}  ({r['desc']})")
    footer = footer or "Details of every page and link are in the attached CSV"
    text += ["", f"{footer}: {attach_name}"]

    th = "padding:6px 10px;background:#1F4E78;color:#ffffff;border:1px solid #999999;text-align:left;font-weight:bold"
    td = "padding:6px 10px;border:1px solid #bbbbbb;vertical-align:top"
    fill = {"OK": "#C6EFCE", "ISSUES": "#FFC7CE", "CHECK": "#FFEB9C"}
    rows = []
    for r in summary:
        rows.append(
            f"<tr><td style='{td}'>{esc(r['id'])}</td><td style='{td}'>{esc(r['name'])}</td>"
            f"<td style='{td}'><a href='{esc(r['url'])}'>{esc(r['url'])}</a></td>"
            f"<td style='{td};background:{fill[r['status']]};font-weight:bold;text-align:center'>{r['status']}</td>"
            f"<td style='{td}'>{esc(r['issue'])}</td><td style='{td}'>{esc(r['desc'])}</td></tr>")
    html = ("<html><body style='font-family:Calibri,Arial,sans-serif;font-size:14px'>"
            + "".join(f"<p style='margin:2px 0'>{esc(h)}</p>" for h in head)
            + "<br><table style='border-collapse:collapse;font-size:13px'>"
              f"<tr><th style='{th}'>#</th><th style='{th}'>Website Name</th><th style='{th}'>Website URL</th>"
              f"<th style='{th}'>Status</th><th style='{th}'>Issue</th><th style='{th}'>Description</th></tr>"
            + "".join(rows) + "</table>"
            f"<p>{esc(footer)}: <b>{esc(attach_name)}</b></p>"
            "</body></html>")
    return "\n".join(text), html


def merge_all_pages_csv(root_csv: Path, new_rows: list[dict], cols: list[str]) -> int:
    """Append rows from new_rows whose (Site #, Page URL) pair is not already in root_csv.
    Existing rows are never removed or updated — only new pages are added.
    Returns the number of rows added."""
    existing: set[tuple[str, str]] = set()
    if root_csv.exists():
        try:
            with open(root_csv, newline="", encoding="utf-8-sig") as fh:
                for r in csv.DictReader(fh):
                    sid = str(r.get("Site #") or "").strip()
                    url = str(r.get("Page URL") or "").strip()
                    if sid and url:
                        existing.add((sid, url))
        except Exception as exc:
            log.warning("Could not read %s for merge: %s — skipping merge", root_csv.name, exc)
            return 0

    to_add = [r for r in new_rows
              if (str(r.get("Site #") or "").strip(),
                  str(r.get("Page URL") or "").strip()) not in existing]
    if not to_add:
        return 0

    first_write = not root_csv.exists()
    with open(root_csv, "w" if first_write else "a",
              newline="", encoding="utf-8-sig" if first_write else "utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        if first_write:
            w.writeheader()
        w.writerows(to_add)
    return len(to_add)


async def amain(args):
    cfg = load_config(ROOT / args.config)
    apply_status_config(cfg)
    out_dir = ROOT / cfg["output_dir"]
    out_dir.mkdir(exist_ok=True)
    day = datetime.now().strftime("%Y-%m-%d")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s",
                        handlers=[logging.StreamHandler(),
                                  logging.FileHandler(out_dir / f"pages_{day}.log", encoding="utf-8")])
    logging.getLogger("httpx").setLevel(logging.WARNING)

    es = None
    if args.email or args.test_email:
        es = email_settings(cfg, args)
        if not es["custom_host"] and (not es["user"] or not es["pwd"]):      # Gmail always needs a login
            cfgfile = ROOT / "config.env"
            miss = [k for k, v in (("EMAIL_USER", es["user"]), ("EMAIL_APP_PASSWORD", es["pwd"])) if not v]
            sys.exit(f"\nWhat the script found: config.env {'EXISTS' if cfgfile.exists() else 'NOT FOUND'} at "
                     f"{cfgfile}\nStill missing: {', '.join(miss)}\n" + EMAIL_HELP)
    if es is not None and not es["custom_host"] and len(es["pwd"]) != 16:
        log.warning("EMAIL_APP_PASSWORD has %d characters, but a Google app password has exactly 16 letters "
                    "(spaces and quotes do not count). Check config.env - the closing quote, no extra characters.",
                    len(es["pwd"]))
    if args.test_email:                             # just check the e-mail login - no crawling
        try:
            send_email(es, "Page lister - test e-mail",
                       f"This is a test e-mail from page_lister.py, sent {datetime.now():%Y-%m-%d %H:%M}.\n"
                       "If you can read this, the e-mail settings work.", [])
            log.info("Test e-mail sent to %s", ", ".join(es["to"]))
        except Exception as e:  # noqa
            log.error("Test e-mail FAILED: %s\n%s", e, email_error_hint(e))
        return
    if args.gentle:                                 # for sites whose firewall blocks fast crawlers
        cfg.update({"per_host": 2, "host_delay": 0.4, "max_connections": 30, "site_concurrency": 4})
        log.info("GENTLE mode: 2 requests at a time to one site, 0.4 s rest after each")
    if args.fast:                                   # more tabs at once, shorter waits
        cfg.update({"browser_pages_parallel": 14, "browser_probe_parallel": 14, "browser_site_concurrency": 12,
                    "browser_goto_timeout_ms": 25000, "browser_idle_wait_ms": 2500, "browser_scroll_pause": 0.3,
                    "probe_goto_timeout_ms": 20000, "probe_load_wait_ms": 3000, "probe_settle_seconds": 0.3,
                    "site_concurrency": 16, "max_connections": 120, "per_host": 6, "timeout_seconds": 15})
        log.info("FAST mode: 14 page tabs + 14 link tabs, 12 sites at once, shorter waits")
    sites = read_sites(ROOT / (args.input or cfg["input_file"]))
    if args.site:
        wanted = {str(s) for s in args.site}
        sites = [s for s in sites if s["id"] in wanted]
    log.info("Listing pages and external links of %d site(s)...", len(sites))

    cols = TRACE_COLS if args.trace else COLS
    tag = "_test" if args.site else ""          # a run for chosen sites never overwrites the files of a full run
    by_site = out_dir / f"by_site_{day}{tag}"
    by_site.mkdir(exist_ok=True)
    live = LiveCsv(out_dir / f"all_pages_{day}{tag}.csv", cols)
    if args.site:
        log.info("TEST RUN (--site): only site(s) %s are checked. Files get the ending _test so nothing from a "
                 "full run is overwritten. For all sites run without --site.", ", ".join(map(str, args.site)))
    log.info("Combined file (grows after every site, sorted at the end): %s", live.path)
    log.info("One file per site: %s", by_site)

    t0 = time.monotonic()
    active: dict[str, dict] = {}
    notes: dict[str, str] = {}
    done = [0]

    async def heartbeat():
        while True:
            await asyncio.sleep(30)
            if active:
                running = "  ".join(f"#{k}({len(v)})" for k, v in active.items())
                log.info("... %.1f min | finished %d/%d sites | rows saved: %d | now crawling (pages so far): %s",
                         (time.monotonic() - t0) / 60, done[0], len(sites), live.count, running)

    cleanup = []
    if args.browser:
        first_url = sites[0]["url"] if sites else "https://example.com"
        proxy, pwhy = detect_proxy(args.proxy, first_url)
        if proxy:
            log.info("Browser proxy: %s (%s)", proxy, pwhy)
        pw, browser, bctx, used = await start_browser(args.insecure, args.show_browser, args.engine,
                                                      cfg["block_hosts"], proxy)
        log.info("Mode: BROWSER (%s) - uses this PC's proxy/sign-in and runs JavaScript", used)
        fetcher = BrowserFetcher(bctx, cfg)
        site_conc = cfg["browser_site_concurrency"]
        cleanup = [browser.close, pw.stop]
    else:
        timeout = httpx.Timeout(cfg["timeout_seconds"], connect=10, pool=None)
        limits = httpx.Limits(max_connections=cfg["max_connections"], max_keepalive_connections=40)
        verify, how = tls_verify(args.insecure)
        log.info("Mode: HTTP (fast). TLS: %s", how)
        first_url = sites[0]["url"] if sites else "https://example.com"
        proxy, pwhy = detect_proxy(args.proxy, first_url)
        log.info("Proxy: %s (%s)", proxy or "-", pwhy)
        if args.ipv4:                                # some servers have IPv6 addresses they cannot actually use
            cfg["ipv4_only"] = True
            transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0", verify=verify, limits=limits, proxy=proxy)
            client = httpx.AsyncClient(transport=transport, headers={"User-Agent": UA, "Accept": "text/html,*/*"},
                                       timeout=timeout)
            log.info("IPv4 only")
        else:
            client = httpx.AsyncClient(headers={"User-Agent": UA, "Accept": "text/html,*/*"}, timeout=timeout,
                                       limits=limits, verify=verify, proxy=proxy)
        ip = await public_ip(client)
        if ip:
            log.info("This machine's public IP address: %s  (if a site blocks it, give this address to the website host)", ip)
        fetcher = Fetcher(client, cfg)
        site_conc = cfg["site_concurrency"]
        cleanup = [client.aclose]

    hb = asyncio.create_task(heartbeat())
    sem = asyncio.Semaphore(site_conc)
    probe_cache: dict[str, asyncio.Future] = {}

    async def ext_status(url: str) -> str:
        """open an external link (once for the whole run) and report whether it loads"""
        if url not in probe_cache:
            probe_cache[url] = asyncio.ensure_future(fetcher.probe(url))
        return status_text(await probe_cache[url], internal=False, requested=url)

    async def run(site):
        async with sem:
            ts = time.monotonic()
            holder: dict[str, dict] = {}
            ext: dict[str, dict] = {}
            active[site["id"]] = holder
            rows = None
            try:
                rows = await asyncio.wait_for(crawl_site(site, fetcher, cfg, holder, ext),
                                              cfg["site_timeout_seconds"])
            except asyncio.TimeoutError:
                notes[site["id"]] = "TIMED OUT (partial list)"
                log.warning("#%s %s timed out after %ss - keeping the %d pages found so far",
                            site["id"], site["name"], cfg["site_timeout_seconds"], len(holder))
            except Exception:  # noqa
                notes[site["id"]] = "ERROR"
                log.exception("Site %s crashed", site["id"])
            if rows is None:
                rows = list(holder.values())
            if not rows:
                rows = [{"Page URL": site["url"], "HTTP Status": "Script Error"}]
            if any(r.get("_capped") for r in rows):
                notes[site["id"]] = "PAGE CAP HIT"
            active.pop(site["id"], None)
            if len([r for r in rows if "_key" in r]) <= 3:
                log.warning("#%s %s: only %d page(s) found. Reason: %s", site["id"], site["name"], len(rows),
                            diagnose(site, rows))
            if ext and args.no_check_external:
                for e in ext.values():
                    e["status"] = "Not checked"
            elif ext:                                         # are the external links / forms opening?
                results = await asyncio.gather(*(ext_status(u) for u in ext))
                for u, st in zip(list(ext), results):
                    ext[u]["status"] = st
            site_lines = build_site_rows(site, rows, ext)
            write_site_file(by_site, site, site_lines, cols)
            live.add(site_lines)
            done[0] += 1
            log.info("[%d/%d] #%-3s %-34s -> %d pages, %d external links (%.1fs)%s", done[0], len(sites),
                     site["id"], site["name"][:34], len(rows), len(ext), time.monotonic() - ts,
                     f"  <-- {notes[site['id']]}" if site["id"] in notes else "")
            return site, rows, time.monotonic() - ts, ext

    try:
        outcomes = await asyncio.gather(*(run(s) for s in sites))
    finally:
        hb.cancel()
        for fn in cleanup:
            try:
                await fn()
            except Exception:
                pass

    # sites whose start page never answered: tell the user clearly, with the command to try again later
    unreachable = sorted((site["id"] for site, rows, secs, ext in outcomes
                          if rows and not isinstance(rows[0].get("HTTP Status"), int)),
                         key=lambda x: int(x) if x.isdigit() else 9999)
    for sid_ in unreachable:
        notes.setdefault(sid_, "start page not reachable - run this site again later")
    if unreachable:
        log.warning("%d site(s) could not be reached: %s. The server of a site is probably blocking this machine for "
                    "a while (too many requests). Try again later with:  python page_lister.py --site %s",
                    len(unreachable), " ".join(unreachable), " ".join(unreachable))

    # final tidy rewrite: sorted by Site # (the live files are in completion order)
    def sid(o):
        return int(o[0]["id"]) if str(o[0]["id"]).isdigit() else 9999

    final_rows, total, total_ext = [], 0, 0
    for site, rows, secs, ext in sorted(outcomes, key=sid):
        final_rows.extend(build_site_rows(site, rows, ext))
        total += len(rows)
        total_ext += len(ext)
    p1 = rewrite_sorted(live, cols, final_rows)

    # Merge newly discovered pages into the persistent all_pages.csv (never removes rows)
    all_pages_csv = ROOT / "all_pages.csv"
    n_added = merge_all_pages_csv(all_pages_csv, final_rows, cols)
    if n_added:
        log.info("all_pages.csv: %d new page(s) added → %s", n_added, all_pages_csv)
    else:
        log.info("all_pages.csv: no new pages found (file unchanged)")

    # rows that are NOT OK -> a separate file (for a later re-check script). The *_latest file is only
    # refreshed by a run over ALL sites, so a one-site test never overwrites it.
    issue_rows = issue_rows_from(final_rows, sites)
    issues_path = _write_issue_csv(out_dir / (f"issues_{day}_test.csv" if args.site else f"issues_{day}.csv"), issue_rows)
    if not args.site:
        _write_issue_csv(out_dir / "issues_latest.csv", issue_rows)

    recheck_paths: list[Path] = []
    recheck_summary = ""
    if args.recheck:
        if not issue_rows:
            log.info("Recheck: no NOT OK issue rows; skipping recheck.py")
            recheck_summary = "Recheck: no issue rows to check"
            recheck_all_path = out_dir / f"all_pages_{day}{tag}_recheck.csv"
            p1_recheck = rewrite_fixed_csv(recheck_all_path, cols, final_rows)
            recheck_issue_path = out_dir / f"issues_{day}{tag}_recheck.csv"
            recheck_issue_path = _write_issue_csv(recheck_issue_path, issue_rows)
            recheck_latest_path = out_dir / "issues_latest_recheck.csv"
            _write_issue_csv(recheck_latest_path, issue_rows)
        else:
            try:
                working, recheck_paths = run_recheck(args, issues_path)
                recheck_outcomes = outcomes
                if working:
                    recheck_summary = f"Recheck: {len(working)} working row(s) resolved"
                    updated_outcomes = []
                    for site, rows, secs, ext in outcomes:
                        filtered_rows = [
                            r for r in rows
                            if (str(site["id"]), str(r["Page URL"])) not in working
                        ]
                        filtered_ext = {
                            u: e for u, e in ext.items()
                            if (str(site["id"]), str(u)) not in working
                        }
                        updated_outcomes.append((site, filtered_rows, secs, filtered_ext))
                    recheck_outcomes = updated_outcomes
                    log.info("Recheck resolved %d working row(s); created fixed recheck report CSV files", len(working))
                else:
                    log.info("Recheck found no working rows; issue and all-pages CSV files were unchanged")
                    recheck_summary = "Recheck: no working rows found"

                recheck_final_rows = []
                for site, rows, secs, ext in sorted(recheck_outcomes, key=sid):
                    recheck_final_rows.extend(build_site_rows(site, rows, ext))
                recheck_all_path = out_dir / f"all_pages_{day}{tag}_recheck.csv"
                p1_recheck = rewrite_fixed_csv(recheck_all_path, cols, recheck_final_rows)
                recheck_issue_rows = issue_rows_from(recheck_final_rows, sites)
                recheck_issue_path = out_dir / f"issues_{day}{tag}_recheck.csv"
                recheck_issue_path = _write_issue_csv(recheck_issue_path, recheck_issue_rows)
                recheck_latest_path = out_dir / "issues_latest_recheck.csv"
                _write_issue_csv(recheck_latest_path, recheck_issue_rows)

                outcomes = recheck_outcomes
                final_rows = recheck_final_rows
                issue_rows = recheck_issue_rows
                p1 = p1_recheck
                issues_path = recheck_issue_path
            except Exception as e:  # noqa
                log.error("Recheck FAILED: %s - original crawl CSV files and issue report were kept", e)
                recheck_summary = f"Recheck failed: {e}"

    total = sum(len(rows) for site, rows, secs, ext in outcomes)
    total_ext = sum(len(ext) for site, rows, secs, ext in outcomes)
    bad = sum(1 for r in final_rows if r["Status"].startswith("Not loading"))
    manual = sum(1 for r in final_rows if r["Status"].startswith("Check manually"))
    log.info("DONE in %.1f min | %d sites | TOTAL pages: %d | TOTAL external links: %d",
             (time.monotonic() - t0) / 60, len(sites), total, total_ext)
    log.info("Rows NOT loading: %d | rows to check manually (bot-blocked): %d | see the Status column", bad, manual)
    for k, v in notes.items():
        log.warning("Site #%s: %s", k, v)
    log.info("Combined file: %s", p1)
    log.info("Per-site files: %s", by_site)
    log.info("Not-OK rows only (%d): %s%s", len(issue_rows), issues_path,
             "" if args.site else f"   (also saved as {out_dir / 'issues_latest.csv'})")

    if es is not None:                              # --email: the run finished, so send the report
        zip_path = out_dir / f"by_site_{day}{tag}.zip"
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as zf:
            for f in sorted(by_site.glob("*.csv")):
                zf.write(f, f.name)
        log.info("Zipped per-site files: %s (%d files)", zip_path.name, len(list(by_site.glob("*.csv"))))

        summary = summarize_sites(sorted(outcomes, key=sid), notes)
        n_ok = sum(r["status"] == "OK" for r in summary)
        n_iss = sum(r["status"] == "ISSUES" for r in summary)
        n_chk = sum(r["status"] == "CHECK" for r in summary)
        mins = (time.monotonic() - t0) / 60
        head = [f"Website check finished on {datetime.now():%Y-%m-%d %H:%M} "
                f"({'TEST run - ' if args.site else ''}{'browser' if args.browser else 'HTTP'} mode, {mins:.1f} min).",
                f"Sites checked: {len(summary)}   |   OK: {n_ok}   |   With issues: {n_iss}   |   To check: {n_chk}"]
        if recheck_summary:
            head.append(recheck_summary)
        if unreachable:
            head.append(f"Not reachable (probably blocking this server for a while): site(s) {' '.join(unreachable)}. "
                        f"Run again later:  python page_lister.py --site {' '.join(unreachable)}")
        attachment_parts = [
            f"{Path(p1).name} (all rows)",
            f"{Path(issues_path).name} ({len(issue_rows)} rows that are not OK)",
            f"{zip_path.name} (per-site CSVs)",
        ]
        recheck_latest_path = out_dir / "issues_latest_recheck.csv"
        if args.recheck and recheck_latest_path.exists():
            attachment_parts.append(recheck_latest_path.name)
        attachment_parts.extend(Path(p).name for p in recheck_paths)
        text_body, html_body = render_email_table(
            summary, head, "  +  ".join(attachment_parts),
            footer="Attached")
        prefix = "[TEST] " if args.site else ""
        subject = (f"{prefix}Website check {day}: {n_ok}/{len(summary)} sites OK"
                   + (f", {n_iss} with issues" if n_iss else "") + (f", {n_chk} to check" if n_chk else ""))
        if recheck_summary.startswith("Recheck:") and "working row(s) resolved" in recheck_summary:
            subject += f", recheck updated"
        try:
            attachments = [Path(p1), Path(issues_path), zip_path] + recheck_paths
            if args.recheck and recheck_latest_path.exists() and recheck_latest_path not in attachments:
                attachments.append(recheck_latest_path)
            send_email(es, subject, text_body, attachments, html=html_body)
            log.info("E-mail sent to %s (attached %s)", ", ".join(es["to"]),
                     ", ".join(Path(p).name for p in attachments))
        except Exception as e:  # noqa
            log.error("E-mail FAILED (the CSV files are saved, nothing is lost): %s\n%s", e, email_error_hint(e))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.yaml")
    ap.add_argument("--input")
    ap.add_argument("--site", nargs="*")
    ap.add_argument("--http", action="store_true",
                    help="use the fast plain-HTTP mode instead of the browser (no JavaScript; for servers without a browser)")
    ap.add_argument("--browser", action="store_true", help="(default - kept so old commands still work)")
    ap.add_argument("--proxy", help="e.g. http://proxy.company.com:8080 (the same proxy your browser uses)")
    ap.add_argument("--insecure", action="store_true", help="do not verify SSL certificates")
    ap.add_argument("--engine", choices=["auto", "edge", "chromium"], default="auto",
                    help="browser for --browser: edge = installed Microsoft Edge, chromium = Python's own browser "
                         "(needs: python -m playwright install chromium), auto = Python's own Chromium first, then Edge")
    ap.add_argument("--show-browser", action="store_true", help="open Edge with a visible window (if background mode fails)")
    ap.add_argument("--fast", action="store_true",
                    help="more tabs at once and shorter waits (needs a PC with ~8 GB free RAM)")
    ap.add_argument("--email", action="store_true",
                    help="after a successful run, e-mail the combined CSV (default: OFF). "
                         "Test with one site:  --site 1 --email")
    ap.add_argument("--email-to", help="recipients (default premshaw.ai@gmail.com, rajnandni.ai@gmail.com); several: a@x.com,b@y.com")
    ap.add_argument("--email-debug", action="store_true",
                    help="print the conversation with the mail server (use it to find why sending fails)")
    ap.add_argument("--test-email", action="store_true", help="send a short test e-mail and exit (no crawling)")
    ap.add_argument("--ipv4", action="store_true",
                    help="connect over IPv4 only (try this when 'could not connect' happens but curl -4 works)")
    ap.add_argument("--gentle", action="store_true",
                    help="slow and polite (2 requests at a time per site, short rests) - use it when a site's firewall blocks you")
    ap.add_argument("--trace", action="store_true",
                    help="add the columns 'Found On' (page that links to it) and 'Redirects To' to the CSV files")
    ap.add_argument("--no-check-external", action="store_true", help="do not open external links/forms (faster)")
    ap.add_argument("--recheck", action="store_true",
                    help="after creating the issue CSV, run recheck.py and remove working rows from the reports")
    ap.add_argument("--with-status", action="store_true", help=argparse.SUPPRESS)   # (Status is always included now)
    load_env_file(ROOT / "config.env")
    args = ap.parse_args()
    args.browser = not args.http                  # the browser (Python's own Chromium, then Edge) is the default mode
    asyncio.run(amain(args))


if __name__ == "__main__":
    main()