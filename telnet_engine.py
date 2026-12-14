"""TELNET engine - website mirroring core (extracted from Extracting_sites.py).

Only the crawling / rewriting / packaging engine lives here. The Telegram
front-end from the original script was removed; the web app in app.py drives
this engine instead.
"""
import asyncio
import base64
import functools
import gzip
import hashlib
import html as htmllib
import http.server
import json
import logging
import os
import random
import re
import shlex
import shutil
import socketserver
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urljoin, urlparse, unquote, urldefrag, quote

try:
    import requests
    from bs4 import BeautifulSoup
except ImportError:
    sys.exit("[!] Missing packages. Run:  pip install requests beautifulsoup4")

try:
    import lxml 
    PARSER = "lxml"
except ImportError:
    PARSER = "html.parser"

try:
    import urllib3
    urllib3.disable_warnings()
except Exception:
    pass



VERSION = "1.0"

UA_PRESETS = {
    "mobile": "Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Mobile Safari/537.36",
    "chrome": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36",
    "firefox": "Mozilla/5.0 (X11; Linux x86_64; rv:125.0) Gecko/20100101 Firefox/125.0",
}

CSS_URL_RE = re.compile(r'url\(\s*([\'"]?)(.*?)\1\s*\)', re.I)
CSS_IMPORT_RE = re.compile(r'@import\s+([\'"])(.*?)\1', re.I)
JS_IMPORT_RE = re.compile(r'''(?:import\(\s*|from\s+|import\s+)["'](\.{0,2}/[^"']+)["']''')
JS_ASSET_RE = re.compile(
    r'''["'`]((?:https?:)?//[^"'`\s]+?\.(?:png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|eot|mp4|webm|mp3|ogg|json|css|js)'''
    r'''(?:\?[^"'`\s]*)?|\.{0,2}/[^"'`\s]+?\.(?:png|jpe?g|gif|svg|webp|avif|ico|woff2?|ttf|otf|eot|mp4|webm|mp3|ogg|json|css|js)'''
    r'''(?:\?[^"'`\s]*)?)["'`]''', re.I)
CHUNK_RE = re.compile(
    r'''(?:["'`]|chunk-)([a-zA-Z0-9_\-]{4,60}\.(?:[0-9a-f]{8,20}\.)?(?:chunk\.)?js)["'`]''')

DOC_EXTS = {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".7z", ".tar", ".gz",
            ".apk", ".exe", ".dmg", ".csv", ".txt", ".rtf", ".odt", ".epub", ".iso"}
SKIP_GROUPS = {
    "images": {".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif", ".svg", ".ico", ".bmp"},
    "fonts": {".woff", ".woff2", ".ttf", ".otf", ".eot"},
    "media": {".mp4", ".webm", ".mp3", ".ogg", ".wav", ".m4a", ".mov"},
}
MEDIA_EXTS = SKIP_GROUPS["images"] | SKIP_GROUPS["fonts"] | SKIP_GROUPS["media"]
LINK_ASSET_RELS = {"stylesheet", "icon", "shortcut", "apple-touch-icon", "apple-touch-icon-precomposed",
                   "manifest", "preload", "prefetch", "modulepreload", "mask-icon", "apple-touch-startup-image"}
EXT_BY_CT = {
    "text/css": ".css", "application/javascript": ".js", "text/javascript": ".js", "application/x-javascript": ".js",
    "application/json": ".json", "application/manifest+json": ".json", "text/xml": ".xml", "application/xml": ".xml",
    "image/png": ".png", "image/jpeg": ".jpg", "image/gif": ".gif", "image/webp": ".webp", "image/avif": ".avif",
    "image/svg+xml": ".svg", "image/x-icon": ".ico", "image/vnd.microsoft.icon": ".ico", "font/woff2": ".woff2",
    "font/woff": ".woff", "font/ttf": ".ttf", "application/pdf": ".pdf", "text/plain": ".txt",
    "video/mp4": ".mp4", "audio/mpeg": ".mp3",
}

C_ON = sys.stdout.isatty()


def col(code, s):
    return f"\033[{code}m{s}\033[0m" if C_ON else str(s)


def md5(s):
    return hashlib.md5(s.encode("utf-8", "ignore")).hexdigest()


def human(n):
    n = float(n)
    for u in ("B", "KB", "MB", "GB"):
        if n < 1024 or u == "GB":
            return f"{n:.0f} {u}" if u == "B" else f"{n:.1f} {u}"
        n /= 1024


def norm_host(h):
    h = (h or "").lower().split("@")[-1].split(":")[0]
    return h[4:] if h.startswith("www.") else h


def norm_url(u):
    try:
        if not u:
            return None
        u, _ = urldefrag(u.strip())
        p = urlparse(u)
        if p.scheme not in ("http", "https") or not p.netloc:
            return None
        return p._replace(netloc=p.netloc.lower(), path=p.path or "/").geturl()
    except ValueError:
        return None


def join(base, href):
    try:
        return urljoin(base, href.strip())
    except ValueError:
        return None


def key(u):
    p = urlparse(u)
    path = re.sub(r"/index\.(?:html?|php)$", "/", p.path or "/", flags=re.I)
    return (norm_host(p.netloc), path, p.query)


def safe_seg(s):
    s = re.sub(r'[<>:"|?*\\\x00-\x1f]', "_", s).rstrip(" .") or "_"
    if len(s.encode("utf-8")) > 120:
        b, e = os.path.splitext(s)
        s = b[:40] + "_" + md5(s)[:8] + e[:10]
    return s


def decode_bytes(data, content_type=""):
    if data[:3] == b"\xef\xbb\xbf":
        return data[3:].decode("utf-8", "replace")
    enc = None
    m = re.search(r"charset=([\w\-]+)", content_type or "", re.I)
    if m:
        enc = m.group(1)
    else:
        m = re.search(rb'charset=["\']?([\w\-]+)', data[:4096], re.I)
        if m:
            enc = m.group(1).decode("ascii", "ignore")
    for e in ([enc] if enc else []) + ["utf-8"]:
        try:
            return data.decode(e)
        except Exception:
            continue
    return data.decode("utf-8", "replace")


def default_out():
    for p in ("/sdcard/websites", "/storage/emulated/0/websites"):
        parent = os.path.dirname(p)
        if os.path.isdir(parent) and os.access(parent, os.W_OK):
            return p
    return os.path.join(os.path.expanduser("~"), "websites")


def tree_text(files):
    root = {}
    for path, size in files.items():
        node, parts, ok = root, path.split("/"), True
        for x in parts[:-1]:
            nxt = node.setdefault(x, {})
            if not isinstance(nxt, dict):
                ok = False
                break
            node = nxt
        if ok and not isinstance(node.get(parts[-1]), dict):
            node[parts[-1]] = size
    lines = []

    def walk(node, prefix):
        items = sorted(node.items(), key=lambda kv: (not isinstance(kv[1], dict), kv[0].lower()))
        for i, (name, v) in enumerate(items):
            last = i == len(items) - 1
            branch = "└── " if last else "├── "
            if isinstance(v, dict):
                lines.append(prefix + branch + name + "/")
                walk(v, prefix + ("    " if last else "│   "))
            else:
                lines.append(f"{prefix}{branch}{name}  ({human(v)})")
    walk(root, "")
    return lines


class RateLimiter:
    def __init__(self, delay, polite):
        self.delay = delay or 0.0
        self.polite = polite
        self.lock = threading.Lock()
        self.next = 0.0

    def wait(self):
        gap = self.delay + (random.uniform(0.3, 1.0) if self.polite else 0.0)
        if not gap:
            return
        with self.lock:
            now = time.monotonic()
            t = max(now, self.next)
            self.next = t + gap
        if t > now:
            time.sleep(t - now)


class Resp:
    __slots__ = ("url", "final", "status", "ctype", "headers", "body", "elapsed", "cached")

    def __init__(self, **kw):
        for k in self.__slots__:
            setattr(self, k, kw.get(k))


def is_map_body(resp):
    b = resp.body
    if b is None:
        return True
    return b.lstrip()[:1] == b"{" and (b'"mappings"' in b or b'"sources"' in b)


class Telnet:
    def __init__(self, a):
        self.a = a
        url = a.url if "://" in a.url else "https://" + a.url
        self.start = norm_url(url) or url
        p = urlparse(self.start)
        self.host = norm_host(p.netloc)
        self.name = a.name or safe_seg(self.host)
        self.stamp = datetime.now().strftime("%Y-%m-%d_%H%M")
        self.base = os.path.join(a.out, self.name)
        self.root = os.path.join(self.base, self.stamp) if a.track else self.base
        self.site = os.path.join(self.root, "site")
        self.source_site = os.path.join(self.site, "source")
        self.source_dirs = {
            "page": os.path.join(self.source_site, "html"),
            "css": os.path.join(self.source_site, "css"),
            "js": os.path.join(self.source_site, "js"),
        }
        self.src = os.path.join(self.root, "sources")
        self.data = os.path.join(self.root, ".data")
        self.raw = os.path.join(self.data, "raw")
        self.max_size = int(a.max_size * 1048576)
        self.inc = re.compile(a.include) if a.include else None
        self.exc = re.compile(a.exclude) if a.exclude else None
        self.ua = UA_PRESETS.get(a.ua, a.ua)
        self.skip_exts = set()
        for g in a.skip:
            self.skip_exts |= SKIP_GROUPS[g]

        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.limiter = RateLimiter(a.delay, a.polite)
        self.robots = None
        self.t0 = time.time()

        s = requests.Session()
        s.headers.update({
            "User-Agent": self.ua,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9,ar;q=0.8",
            "Accept-Encoding": "gzip, deflate",
        })
        for h in a.header or []:
            if ":" in h:
                k, v = h.split(":", 1)
                s.headers[k.strip()] = v.strip()
        if a.cookie:
            s.headers["Cookie"] = a.cookie
        if a.auth and ":" in a.auth:
            s.auth = tuple(a.auth.split(":", 1))
        if a.proxy:
            s.proxies = {"http": a.proxy, "https": a.proxy}
        s.verify = not a.insecure
        ad = requests.adapters.HTTPAdapter(pool_connections=a.threads, pool_maxsize=a.threads * 2, max_retries=0)
        s.mount("http://", ad)
        s.mount("https://", ad)
        self.s = s

        self.prev = {}
        self.manifest = {}
        self.key2rel = {}
        self.used_paths = {}
        self.seen_pages = set()
        self.query_variants = Counter()
        self.page_count = 0
        self.pages = []
        self._page_links = set()
        self._level1 = []
        self.asset_refs = {}
        self.asset_tried = set()
        self.file_links = {}
        self.failures = []
        self.robots_sitemaps = []
        self.counter = 0

        self.map_urls = set()
        self.map_miss = 0
        self.map_stats = []
        self.src_seen = {}
        self.src_files = {}
        self.names_only = {}

    def log(self, msg, force=False):
        if self.a.quiet and not force:
            return
        with self.lock:
            print(msg, flush=True)

    def fail(self, url, reason, referer=None, silent=False):
        if silent:
            return
        with self.lock:
            self.failures.append({"url": url, "reason": reason, "referer": referer})

    def in_scope(self, u):
        h = norm_host(urlparse(u).netloc)
        ok = h == self.host or (self.a.subdomains and h.endswith("." + self.host))
        if not ok:
            return False
        if self.inc and not self.inc.search(u):
            return False
        if self.exc and self.exc.search(u):
            return False
        return True

    def is_primary(self, u):
        return norm_host(urlparse(u).netloc) == self.host

    def wanted_asset(self, u):
        ext = os.path.splitext(urlparse(u).path)[1].lower()
        if ext in self.skip_exts:
            return False
        if not self.a.cdn and not self.is_primary(u) and not self.in_scope(u):
            return False
        return True

    def assign_path(self, url, ctype):
        p = urlparse(url)
        path = unquote(p.path) or "/"
        ct = (ctype or "").split(";")[0].strip().lower()
        if path.endswith("/"):
            path += "index.html"
        segs = [safe_seg(s) for s in path.split("/") if s not in ("", ".", "..")] or ["index.html"]
        name = segs[-1]
        ext = os.path.splitext(name)[1].lower()
        if ct in ("text/html", "application/xhtml+xml"):
            if ext not in (".html", ".htm"):
                name += ".html"
        elif not ext and ct in EXT_BY_CT:
            name += EXT_BY_CT[ct]
        if p.query:
            b, e = os.path.splitext(name)
            name = f"{b}_{md5(p.query)[:8]}{e}"
        segs[-1] = name
        rel = "/".join(segs)
        if not self.is_primary(url):
            rel = f"_cdn/{safe_seg(p.netloc.replace(':', '_'))}/{rel}"
        with self.lock:
            owner = self.used_paths.get(rel.lower())
            if owner and owner != url:
                b, e = os.path.splitext(rel)
                rel = f"{b}_{md5(url)[:6]}{e}"
            self.used_paths[rel.lower()] = url
        return rel

    def write(self, rel, data, base):
        path = os.path.join(base, rel)
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data if isinstance(data, (bytes, bytearray)) else data.encode("utf-8"))
            return True
        except OSError as e:
            self.fail(rel, f"write error: {e}")
            return False

    @staticmethod
    def rel_link(from_rel, to_rel):
        r = os.path.relpath(to_rel, os.path.dirname(from_rel) or ".").replace(os.sep, "/")
        return quote(r, safe="/")

    def request(self, url, referer=None, silent=False):
        a = self.a
        if self.stop.is_set():
            return None
        if self.robots is not None and not self.robots.can_fetch(self.ua, url):
            self.fail(url, "blocked by robots.txt", referer, silent)
            return None
        last = "error"
        for attempt in range(a.retries + 1):
            if self.stop.is_set():
                return None
            self.limiter.wait()
            try:
                t0 = time.time()
                r = self.s.get(url, headers={"Referer": referer} if referer else None, timeout=a.timeout,
                               stream=True, allow_redirects=True)
                st = r.status_code
                if st in (429, 500, 502, 503, 504) and attempt < a.retries:
                    ra = r.headers.get("Retry-After", "")
                    r.close()
                    last = f"HTTP {st}"
                    time.sleep(min(int(ra) if ra.isdigit() else 2 ** attempt, 30))
                    continue
                cl = r.headers.get("Content-Length", "")
                if cl.isdigit() and int(cl) > self.max_size:
                    r.close()
                    self.fail(url, f"too large ({human(int(cl))})", referer, silent)
                    return None
                buf = bytearray()
                for chunk in r.iter_content(65536):
                    buf += chunk
                    if len(buf) > self.max_size:
                        break
                final = norm_url(r.url) or r.url
                headers = dict(r.headers)
                r.close()
                if len(buf) > self.max_size:
                    self.fail(url, "too large", referer, silent)
                    return None
                if st >= 400:
                    self.fail(url, f"HTTP {st}", referer, silent)
                    return None
                return Resp(url=url, final=final, status=st,
                            ctype=headers.get("Content-Type", "").split(";")[0].strip().lower(),
                            headers=headers, body=bytes(buf), elapsed=time.time() - t0, cached=False)
            except requests.RequestException as e:
                last = type(e).__name__
                time.sleep(min(0.5 * 2 ** attempt, 8))
        self.fail(url, last, referer, silent)
        return None

    def get(self, url, referer=None, silent=False):
        ent = self.prev.get(url)
        if ent:
            kind = ent["kind"]
            path = os.path.join(self.raw if kind in ("page", "css") else self.site, ent["rel"])
            if os.path.isfile(path):
                body = None
                if kind in ("page", "css", "js", "map"):
                    with open(path, "rb") as f:
                        body = f.read()
                return Resp(url=url, final=ent["final"], status=ent["status"], ctype=ent["ctype"],
                            headers={"Content-Type": ent.get("ct", "")}, body=body,
                            elapsed=(ent.get("ms") or 0) / 1000.0, cached=True)
        return self.request(url, referer, silent)

    @staticmethod
    def kind_of(ct, url, body):
        ext = os.path.splitext(urlparse(url).path)[1].lower()
        if ext == ".map":
            return "map"
        if "html" in ct or (not ct and body and re.search(rb"<(?:!doctype html|html)", body[:2048], re.I)):
            return "page"
        if ct == "text/css" or ext == ".css":
            return "css"
        if "javascript" in ct or "ecmascript" in ct or ext in (".js", ".mjs"):
            return "js"
        return "asset"

    def store(self, url, referer=None, as_page=False, silent=False, check=None):
        resp = self.get(url, referer, silent)
        if not resp:
            return None
        if check and not check(resp):
            return None
        final = resp.final
        if as_page and not self.in_scope(final):
            return None
        ct = resp.ctype
        kind = self.kind_of(ct, final, resp.body)
        if kind == "page" and not self.in_scope(final) and not as_page:
            kind = "asset"
        k = key(final)
        with self.lock:
            rel = self.key2rel.get(k)
        if rel is None:
            rel = self.assign_path(final, "text/html" if kind == "page" else ct)
        with self.lock:
            self.key2rel[k] = rel
            self.key2rel[key(url)] = rel
        if resp.body is not None:
            if kind in ("page", "css"):
                self.write(rel, resp.body, self.raw)
            self.save_source_copy(rel, resp.body, kind)
            if not resp.cached or not os.path.isfile(os.path.join(self.site, rel)):
                self.write(rel, resp.body, self.site)
            size = len(resp.body)
            sha = hashlib.sha256(resp.body).hexdigest()
        else:
            size = self.prev[url]["size"]
            sha = self.prev[url].get("sha256")
        ent = {"rel": rel, "final": final, "status": resp.status, "ctype": ct, "kind": kind, "size": size,
               "sha256": sha, "ms": int(resp.elapsed * 1000), "ct": resp.headers.get("Content-Type", "")}
        with self.lock:
            self.manifest[url] = ent
            self.manifest[final] = ent
            self.counter += 1
            if self.counter % 40 == 0:
                self.log(col("90", f"    ... {self.counter} files, {human(self.total_bytes())}"))
            if self.counter % 150 == 0:
                self.save_manifest()
        return resp, rel, kind

    def total_bytes(self):
        seen, tot = set(), 0
        for e in list(self.manifest.values()):
            if e["rel"] not in seen:
                seen.add(e["rel"])
                tot += e["size"]
        return tot

    def save_manifest(self):
        try:
            os.makedirs(self.data, exist_ok=True)
            with open(os.path.join(self.data, "manifest.json"), "w", encoding="utf-8") as f:
                json.dump(self.manifest, f)
        except OSError:
            pass

    def pmap(self, fn, items):
        results = []
        ex = ThreadPoolExecutor(self.a.threads)
        futs = [ex.submit(self._safe, fn, i) for i in items]
        try:
            for f in as_completed(futs):
                results.append(f.result())
        except KeyboardInterrupt:
            self.stop.set()
            for f in futs:
                f.cancel()
            ex.shutdown(wait=False, cancel_futures=True)
            raise
        ex.shutdown(wait=True)
        return results

    def _safe(self, fn, item):
        if self.stop.is_set():
            return None
        try:
            return fn(item)
        except Exception as e:
            self.fail(str(item)[:120], f"internal error: {type(e).__name__}: {e}")
            return None

    def prefetch_meta(self):
        for path in ("/robots.txt", "/favicon.ico"):
            r = self.store(join(self.start, path), silent=True)
            if path == "/robots.txt" and r and r[0].body:
                text = decode_bytes(r[0].body)
                for line in text.splitlines():
                    line = line.split("#")[0].strip()
                    if line.lower().startswith("sitemap:"):
                        self.robots_sitemaps.append(line[8:].strip())
                if self.a.robots:
                    from urllib.robotparser import RobotFileParser
                    rp = RobotFileParser()
                    rp.parse(text.splitlines())
                    self.robots = rp

    def sitemap_urls(self):
        if self.a.no_sitemap:
            return []
        queue = list(dict.fromkeys(self.robots_sitemaps +
                                   [join(self.start, "/sitemap.xml"), join(self.start, "/sitemap_index.xml")]))
        seen, urls, n = set(), [], 0
        while queue and n < 50:
            sm = queue.pop(0)
            if sm in seen:
                continue
            seen.add(sm)
            n += 1
            r = self.store(sm, silent=True)
            if not r or r[0].body is None:
                continue
            body = r[0].body
            if body[:2] == b"\x1f\x8b":
                try:
                    body = gzip.decompress(body)
                except Exception:
                    continue
            text = decode_bytes(body)
            locs = [htmllib.unescape(x.strip()) for x in re.findall(r"<loc>\s*(.*?)\s*</loc>", text, re.S)]
            if "<sitemapindex" in text:
                queue.extend(locs)
            else:
                urls.extend(locs)
        out = [nu for nu in (norm_url(u) for u in urls[:50000]) if nu and self.in_scope(nu)]
        if out:
            self.log(col("36", f"[+] sitemap: {len(out)} URLs"))
        return out

    def mark_page(self, u):
        k = key(u)
        with self.lock:
            if k in self.seen_pages:
                return False
            if k[2]:
                qk = (k[0], k[1])
                self.query_variants[qk] += 1
                if self.query_variants[qk] > self.a.max_variants:
                    return False
            self.seen_pages.add(k)
            return True

    def crawl(self):
        self.log(col("1;36", "\n[+] Target page"))
        if not self.mark_page(self.start):
            return
        res = self.pmap(self.do_page, [(self.start, 0, None)])
        # do_page() marks every link it returns as seen; keep those links here so
        # crawl_links() can fetch them instead of finding them already marked.
        self._level1 = [x for r in res if r for x in r]

    def crawl_links(self):
        frontier = list(self._level1) or [(u, 1, self.start) for u in list(self._page_links)
                                          if self.in_scope(u) and self.mark_page(u)]
        depth = 1
        while frontier and depth <= self.a.depth and not self.stop.is_set():
            self.log(col("1;36", f"\n[+] HTML Level {depth}  ({len(frontier)} pages)"))
            res = self.pmap(self.do_page, frontier)
            frontier = [x for r in res if r for x in r]
            depth += 1

    def do_page(self, item):
        url, depth, ref = item
        with self.lock:
            if self.page_count >= self.a.max_pages:
                return []
            self.page_count += 1
        r = self.store(url, ref, as_page=True)
        if not r:
            return []
        resp, rel, kind = r
        final = resp.final
        if kind != "page":
            self.queue_assets(self.process_asset(resp, rel, kind, final))
            return []
        text = decode_bytes(resp.body, resp.headers.get("Content-Type", "")) if resp.body is not None else ""
        self.log(f"  {col('32', resp.status)}  {human(len(resp.body or b'')):>8}  {final}")
        if not text:
            return []
        links = self.process_page(final, rel, depth, text)
        return [(u, depth + 1, final) for u in links if self.in_scope(u) and self.mark_page(u)]

    def process_page(self, url, rel, depth, text):
        soup = BeautifulSoup(text, PARSER)
        links, assets, files, _ = self.extract(url, soup)
        title = soup.title.get_text(" ", strip=True)[:80] if soup.title else ""
        with self.lock:
            self.pages.append({"url": url, "rel": rel, "title": title, "depth": depth})
            self._page_links.update(links)
            for u in assets:
                self.asset_refs.setdefault(u, url)
            if self.a.files:
                for u in files:
                    self.file_links.setdefault(u, url)
        return links

    def extract(self, base_url, soup):
        base = base_url
        bt = soup.find("base", href=True)
        if bt:
            base = join(base_url, bt["href"]) or base_url
        links, assets, files = set(), set(), set()

        def add_link(h):
            h = (h or "").strip()
            if not h or h.startswith(("#", "javascript:", "data:", "about:", "blob:", "mailto:", "tel:")):
                return
            u = norm_url(join(base, h))
            if not u:
                return
            ext = os.path.splitext(urlparse(u).path)[1].lower()
            if ext in DOC_EXTS:
                files.add(u)
            elif ext in MEDIA_EXTS:
                assets.add(u)
            else:
                links.add(u)

        def add_asset(h):
            h = (h or "").strip()
            if not h or h.startswith(("data:", "#", "javascript:", "about:", "blob:")):
                return
            u = norm_url(join(base, h))
            if u:
                assets.add(u)

        for el in soup.find_all(["a", "area"], href=True):
            add_link(el["href"])
        for el in soup.find_all(["iframe", "frame"], src=True):
            add_link(el["src"])
        for el in soup.find_all("link", href=True):
            rels = {x.lower() for x in (el.get("rel") or [])}
            if rels & LINK_ASSET_RELS:
                add_asset(el["href"])
            elif rels & {"next", "prev", "alternate"}:
                add_link(el["href"])
        for tag, attr in (("script", "src"), ("img", "src"), ("img", "data-src"), ("img", "data-lazy-src"),
                          ("img", "data-original"), ("source", "src"), ("video", "src"), ("video", "poster"),
                          ("audio", "src"), ("track", "src"), ("embed", "src"), ("input", "src"), ("object", "data")):
            for el in soup.find_all(tag, attrs={attr: True}):
                add_asset(el[attr])
        for el in soup.find_all(["img", "source"]):
            for at in ("srcset", "data-srcset"):
                if el.get(at):
                    for part in el[at].split(","):
                        bits = part.strip().split()
                        if bits:
                            add_asset(bits[0])
        for el in soup.find_all("meta"):
            nm = (el.get("property") or el.get("name") or "").lower()
            if nm in ("og:image", "twitter:image", "msapplication-tileimage", "og:video") and el.get("content"):
                add_asset(el["content"])
            if (el.get("http-equiv") or "").lower() == "refresh" and el.get("content"):
                m = re.search(r"url\s*=\s*['\"]?([^'\";]+)", el["content"], re.I)
                if m:
                    add_link(m.group(1))
        for el in soup.find_all(style=True):
            for m in CSS_URL_RE.findall(el["style"]):
                add_asset(m[1])
        for st in soup.find_all("style"):
            for m in CSS_URL_RE.findall(st.get_text()):
                add_asset(m[1])
        return links, assets, files, base

    def queue_assets(self, new):
        with self.lock:
            for u, ref in new:
                self.asset_refs.setdefault(u, ref)

    def find_maps(self, text, final, headers, bundle):
        out = []
        if not self.a.maps:
            return out
        i = text.rfind("sourceMappingURL=")
        ref = None
        if i >= 0:
            m = re.match(r"[^\s*]+", text[i + 17:])
            ref = m.group(0) if m else None
        hdr = {k.lower(): v for k, v in (headers or {}).items()}
        ref = ref or hdr.get("sourcemap") or hdr.get("x-sourcemap")
        if ref:
            if ref.startswith("data:"):
                head, _, payload = ref.partition(",")
                try:
                    data = base64.b64decode(payload + "=" * (-len(payload) % 4)) if ";base64" in head \
                        else unquote(payload).encode("utf-8")
                    self.extract_map(os.path.basename(bundle) + " (inline map)", data)
                except Exception:
                    pass
            else:
                u = norm_url(join(final, ref))
                if u:
                    out.append((u, final))
        elif self.a.guess and self.is_primary(final):
            p = urlparse(final)
            if p.path.lower().endswith((".js", ".mjs", ".css")):
                out.append((p._replace(path=p.path + ".map", query="").geturl(), final))
        with self.lock:
            for u, _ in out:
                self.map_urls.add(u)
        return out

    def process_asset(self, resp, rel, kind, final):
        new = []
        body = resp.body
        if body is None:
            return new
        ctf = resp.headers.get("Content-Type", "") if resp.headers else ""
        if kind == "css":
            text = decode_bytes(body, ctf)
            for m in CSS_URL_RE.findall(text):
                if m[1] and not m[1].startswith(("data:", "#")):
                    u = norm_url(join(final, m[1]))
                    if u:
                        new.append((u, final))
            for m in CSS_IMPORT_RE.findall(text):
                u = norm_url(join(final, m[1]))
                if u:
                    new.append((u, final))
            new += self.find_maps(text, final, resp.headers, rel)
        elif kind == "js":
            text = decode_bytes(body, ctf)
            new += self.find_maps(text, final, resp.headers, rel)
            for m in CHUNK_RE.finditer(text):
                u = norm_url(join(final, m.group(1)))
                if u and self.is_primary(u):
                    new.append((u, final))
            for m in JS_IMPORT_RE.finditer(text):
                u = norm_url(join(final, m.group(1)))
                if u and self.is_primary(u):
                    new.append((u, final))
            for m in JS_ASSET_RE.finditer(text):
                v = m.group(1)
                u = norm_url(join(final if v.startswith(".") else self.start, v))
                if u and self.is_primary(u):
                    new.append((u, final))
        elif kind == "map":
            self.extract_map(os.path.basename(rel), body)
        return new

    def do_asset(self, item):
        url, ref = item
        if not self.wanted_asset(url):
            return []
        is_map = url in self.map_urls
        r = self.store(url, ref, silent=is_map, check=is_map_body if is_map else None)
        if not r:
            if is_map:
                with self.lock:
                    self.map_miss += 1
            return []
        resp, rel, kind = r
        return self.process_asset(resp, rel, kind, resp.final)

    def save_source_copy(self, rel, body, kind):
        if kind not in self.source_dirs or body is None:
            return
        target = os.path.join(self.source_dirs[kind], rel)
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with open(target, "wb") as f:
                f.write(body)
        except OSError:
            pass

    def asset_phase(self):
        rounds = 0
        while rounds < 8 and not self.stop.is_set():
            with self.lock:
                batch = []
                for u, ref in list(self.asset_refs.items()):
                    if u in self.asset_tried or key(u) in self.key2rel or not self.wanted_asset(u):
                        continue
                    self.asset_tried.add(u)
                    batch.append((u, ref))
            if not batch:
                break
            rounds += 1
            self.log(col("1;36", f"\n[+] Linked assets, round {rounds}: {len(batch)} files"))
            for new in self.pmap(self.do_asset, batch):
                if new:
                    self.queue_assets(new)
        if self.a.sitemap and not self.a.no_sitemap and not self.stop.is_set():
            self.log(col("1;36", "\n[+] Optional sitemap discovery"))
            seeds = [u for u in self.sitemap_urls() if self.mark_page(u)]
            if seeds:
                self.pmap(self.do_page, [(u, 0, None) for u in seeds[:self.a.max_pages]])
        if self.a.files and not self.stop.is_set():
            files = [(u, r) for u, r in self.file_links.items() if key(u) not in self.key2rel
                     and (self.a.cdn or self.in_scope(u))]
            if files:
                self.log(col("1;36", f"\n[+] Documents: {len(files)} files"))
                self.pmap(self.do_asset, files)

    @staticmethod
    def clean_src(src):
        s = str(src).replace("\\", "/")
        s = re.sub(r"^webpack(?:-internal)?://[^/]*/", "", s)
        s = re.sub(r"^[A-Za-z][A-Za-z0-9+.\-]*://", "", s)
        s = re.sub(r"\?.*$", "", s)
        parts = [safe_seg(x) for x in s.split("/") if x not in ("", ".", "..")]
        if not parts or parts[0] in ("webpack", "webpack-internal"):
            return []
        return parts

    def extract_map(self, bundle, body):
        try:
            j = json.loads(decode_bytes(body))
        except Exception:
            return
        if not isinstance(j, dict):
            return
        objs = [s["map"] for s in j.get("sections", []) if isinstance(s, dict) and isinstance(s.get("map"), dict)] or [j]
        total = got = nocode = vendor = 0
        names = []
        for m in objs:
            sources = m.get("sources") or []
            contents = m.get("sourcesContent") or []
            for i, name in enumerate(sources):
                parts = self.clean_src(name)
                if not parts:
                    continue
                total += 1
                if "node_modules" in parts and not self.a.vendor:
                    vendor += 1
                    continue
                code = contents[i] if i < len(contents) else None
                if not isinstance(code, str):
                    nocode += 1
                    names.append("/".join(parts))
                    continue
                rel = "/".join(parts)
                h = md5(code)
                with self.lock:
                    old = self.src_seen.get(rel.lower())
                    if old == h:
                        continue
                    if old:
                        b, e = os.path.splitext(rel)
                        rel = f"{b}.{h[:6]}{e}"
                    self.src_seen[rel.lower()] = h
                if self.write(rel, code, self.src):
                    with self.lock:
                        self.src_files[rel] = len(code.encode("utf-8", "ignore"))
                    got += 1
        with self.lock:
            self.map_stats.append({"map": bundle, "total": total, "recovered": got,
                                   "no_code": nocode, "vendor_skipped": vendor})
            if names:
                self.names_only[bundle] = names
        if got:
            self.log(col("35", f"    map {bundle}: {got} original files recovered"))
        elif nocode:
            self.log(col("33", f"    map {bundle}: has file names only (no code inside)"))

    def css_rewrite(self, text, base_url, my_rel):
        def sub(m):
            raw = m.group(2).strip()
            if not raw or raw.startswith(("data:", "#")):
                return m.group(0)
            u, frag = urldefrag(join(base_url, raw) or raw)
            nu = norm_url(u)
            rel = self.key2rel.get(key(nu)) if nu else None
            if rel:
                return f'url("{self.rel_link(my_rel, rel)}{"#" + frag if frag else ""}")'
            return f'url("{join(base_url, raw) or raw}")'

        def sub2(m):
            nu = norm_url(join(base_url, m.group(2)))
            rel = self.key2rel.get(key(nu)) if nu else None
            return f'@import "{self.rel_link(my_rel, rel)}"' if rel else m.group(0)
        return CSS_IMPORT_RE.sub(sub2, CSS_URL_RE.sub(sub, text))

    def html_rewrite(self, text, url, my_rel):
        soup = BeautifulSoup(text, PARSER)
        base = url
        bt = soup.find("base", href=True)
        if bt:
            base = join(url, bt["href"]) or url
            bt.decompose()

        def conv(val):
            v = (val or "").strip()
            if not v or v.startswith(("#", "data:", "javascript:", "mailto:", "tel:", "about:", "blob:")):
                return val
            full = join(base, v)
            if not full:
                return val
            u, frag = urldefrag(full)
            nu = norm_url(u)
            rel = self.key2rel.get(key(nu)) if nu else None
            if rel:
                return self.rel_link(my_rel, rel) + ("#" + frag if frag else "")
            return full

        table = [("a", "href"), ("area", "href"), ("link", "href"), ("script", "src"), ("img", "src"),
                 ("img", "data-src"), ("img", "data-lazy-src"), ("img", "data-original"), ("source", "src"),
                 ("video", "src"), ("video", "poster"), ("audio", "src"), ("track", "src"), ("iframe", "src"),
                 ("frame", "src"), ("embed", "src"), ("input", "src"), ("object", "data"), ("form", "action")]
        for tag, at in table:
            for el in soup.find_all(tag, attrs={at: True}):
                el[at] = conv(el[at])
                if tag in ("link", "script"):
                    el.attrs.pop("integrity", None)
                    el.attrs.pop("crossorigin", None)
        for el in soup.find_all(["img", "source"]):
            for at in ("srcset", "data-srcset"):
                if el.get(at):
                    parts = []
                    for p in el[at].split(","):
                        bits = p.strip().split()
                        if bits:
                            bits[0] = conv(bits[0])
                            parts.append(" ".join(bits))
                    el[at] = ", ".join(parts)
        for el in soup.find_all("meta"):
            nm = (el.get("property") or el.get("name") or "").lower()
            if nm in ("og:image", "twitter:image", "msapplication-tileimage") and el.get("content"):
                el["content"] = conv(el["content"])
        for el in soup.find_all(style=True):
            el["style"] = self.css_rewrite(el["style"], base, my_rel)
        for st in soup.find_all("style"):
            if st.string:
                st.string = self.css_rewrite(st.string, base, my_rel)
        for m in soup.find_all("meta"):
            if m.get("charset") or (m.get("http-equiv") or "").lower() == "content-type":
                m.decompose()
        head = soup.find("head")
        if head is None and soup.find("html") is not None:
            head = soup.new_tag("head")
            soup.find("html").insert(0, head)
        if head is not None:
            head.insert(0, soup.new_tag("meta", charset="utf-8"))
        return str(soup)

    def rewrite_all(self):
        seen, done = set(), 0
        for ent in list(self.manifest.values()):
            rel = ent["rel"]
            if rel in seen or ent["kind"] not in ("page", "css"):
                continue
            seen.add(rel)
            rawp = os.path.join(self.raw, rel)
            if not os.path.isfile(rawp):
                continue
            with open(rawp, "rb") as f:
                text = decode_bytes(f.read(), ent.get("ct", ""))
            try:
                out = self.html_rewrite(text, ent["final"], rel) if ent["kind"] == "page" \
                    else self.css_rewrite(text, ent["final"], rel)
            except Exception as e:
                self.fail(rel, f"rewrite error: {e}")
                continue
            self.write(rel, out.encode("utf-8"), self.site)
            done += 1
        self.log(f"    {done} pages/styles made offline-ready")

    def unique_files(self):
        out = {}
        for e in self.manifest.values():
            out[e["rel"]] = e
        return out

    def write_pages_txt(self):
        pages = sorted(self.pages, key=lambda p: (urlparse(p["url"]).path, urlparse(p["url"]).query))
        rows = []
        for p in pages:
            u = urlparse(p["url"])
            path = (u.path or "/") + ("?" + u.query if u.query else "")
            if not self.is_primary(p["url"]):
                path = u.netloc + path
            rows.append((path, "site/" + p["rel"], p["title"]))
        w = min(max([len(r[0]) for r in rows] + [10]), 55)
        lines = [f"PAGES of {self.host}   ({len(rows)})", "page  ->  saved as   # title", "=" * 60]
        for path, rel, title in rows:
            lines.append(f"{path:<{w}}  ->  {rel}" + (f"   # {title}" if title else ""))
        self.write("pages.txt", "\n".join(lines) + "\n", self.root)

    def write_failed_txt(self):
        if not self.failures:
            return
        lines = [f"FAILED ({len(self.failures)})", "reason  |  url  |  found on", "=" * 60]
        for f in self.failures:
            lines.append(f"{f['reason']}  |  {f['url']}" + (f"  |  {f['referer']}" if f["referer"] else ""))
        self.write("failed.txt", "\n".join(lines) + "\n", self.root)

    def write_sources_index(self):
        if not self.src_files and not self.names_only:
            return
        L = []
        if self.src_files:
            exts = Counter(os.path.splitext(p)[1].lower() or "(none)" for p in self.src_files)
            L += [f"ORIGINAL SOURCE CODE of {self.host}",
                  f"{len(self.src_files)} files rebuilt from {len([m for m in self.map_stats if m['recovered']])} source map(s)",
                  "types: " + "  ".join(f"{e} x{n}" for e, n in exts.most_common(8)), "=" * 60, ""]
            L += tree_text(self.src_files)
            L.append("")
        vend = sum(m["vendor_skipped"] for m in self.map_stats)
        if vend:
            L.append(f"(skipped {vend} files from node_modules; use --vendor to include them)")
        L += ["", "MAPS", "-" * 60]
        for m in self.map_stats:
            L.append(f"{m['map']}: {m['recovered']} recovered / {m['total']} listed"
                     + (f" / {m['no_code']} without code" if m["no_code"] else ""))
        self.write("_index.txt", "\n".join(L) + "\n", self.src)
        if self.names_only:
            N = ["Maps that list file names but do NOT contain the code.",
                 "Still useful: it shows how the original project was organised.", "=" * 60]
            for b, names in self.names_only.items():
                N += ["", f"[{b}]"] + sorted(set(names))
            self.write("_names_only.txt", "\n".join(N) + "\n", self.src)

    def write_changes(self):
        prevs = []
        if os.path.isdir(self.base):
            prevs = sorted(d for d in os.listdir(self.base)
                           if re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{4}", d) and d != self.stamp)
        if not prevs:
            self.write("changes.txt", f"First snapshot ({self.stamp}). Nothing to compare yet.\n", self.root)
            return None
        mp = os.path.join(self.base, prevs[-1], ".data", "manifest.json")
        try:
            with open(mp, encoding="utf-8") as f:
                old = {e["rel"]: e.get("sha256") for e in json.load(f).values()}
        except Exception:
            self.write("changes.txt", f"Previous snapshot {prevs[-1]} has no data to compare.\n", self.root)
            return None
        new = {rel: e.get("sha256") for rel, e in self.unique_files().items()}
        added = sorted(set(new) - set(old))
        removed = sorted(set(old) - set(new))
        changed = sorted(r for r in set(new) & set(old) if new[r] != old[r])
        L = [f"CHANGES   {prevs[-1]}  ->  {self.stamp}",
             f"added {len(added)}   changed {len(changed)}   removed {len(removed)}", "=" * 60]
        for title, items in (("ADDED", added), ("CHANGED", changed), ("REMOVED", removed)):
            if items:
                L += ["", f"{title} ({len(items)})"] + ["  " + x for x in items]
        if not (added or changed or removed):
            L.append("\nNo difference.")
        self.write("changes.txt", "\n".join(L) + "\n", self.root)
        return len(added), len(changed), len(removed)

    def write_readme(self, st, ch):
        home = self.key2rel.get(key(self.start), "index.html")
        has_src = bool(self.src_files)
        L = [f"TELNET   -   {self.start}",
             f"{datetime.now():%Y-%m-%d %H:%M}", "=" * 60, "",
             "كيف أفتح الموقع؟ / How to open",
             f"  site/{home}",
             f"  أو: python -m http.server --directory site", "",
             "وش داخل المجلد؟ / What is inside", "",
             "  site/         نسخة الرابط المطلوب تشتغل بدون إنترنت",
             "  site/source/  HTML و CSS و JS الخام كما تم تحميلها",
             "  site/_cdn/    ملفات جت من مواقع ثانية (خطوط، مكتبات)"]
        if has_src:
            L.append(f"  sources/      الكود الأصلي من ملفات .map  ({len(self.src_files)} ملف)  <- ابدأ من _index.txt")
        elif self.names_only:
            L.append("  sources/      أسماء الملفات فقط (الـmap ما فيه كود)  <- _names_only.txt")
        L.append("  pages.txt     كل الصفحات ووين انحفظت")
        if self.failures:
            L.append(f"  failed.txt    {len(self.failures)} ملف ما انحمّل وسبب كل واحد")
        if ch is not None:
            L.append(f"  changes.txt   التغييرات: +{ch[0]}  ~{ch[1]}  -{ch[2]}")
        L += ["", "الأرقام / Numbers", "",
              f"  pages {st['pages']}   files {st['files']}   size {st['size']}   time {st['secs']}s"]
        if not has_src and not self.names_only:
            L.append("  source maps: ما لقينا (الموقع ما ينشر الكود الأصلي)")
        if self.map_miss:
            L.append(f"  maps referenced/guessed but unavailable: {self.map_miss}")
        L += ["", "ملاحظة: .data/ مجلد داخلي للأداة، تجاهله.", ""]
        self.write("README.txt", "\n".join(L), self.root)

    def pick_scheme(self):
        if "://" in self.a.url:
            return
        try:
            self.s.get(self.start, timeout=8, stream=True).close()
        except requests.RequestException:
            alt = "http://" + self.start[len("https://"):]
            try:
                self.s.get(alt, timeout=8, stream=True).close()
                self.start = alt
                self.log(col("33", "[*] https failed, using http"))
            except requests.RequestException:
                pass

    def run(self):
        a = self.a
        for d in (self.site, self.raw, self.source_site, *self.source_dirs.values()):
            os.makedirs(d, exist_ok=True)
        if a.resume and not a.track:
            mp = os.path.join(self.data, "manifest.json")
            if os.path.isfile(mp):
                try:
                    with open(mp, encoding="utf-8") as f:
                        self.prev = json.load(f)
                    self.log(col("33", f"[*] Resume: {len(self.prev)} files already saved"))
                except Exception:
                    pass
        self.pick_scheme()
        self.log(col("1;32", f"TELNET {VERSION}") + f"   depth={a.depth}  pages<={a.max_pages}  threads={a.threads}")
        self.log(f"[*] Target : {self.start}\n[*] Output : {self.root}")
        finished = True
        try:
            if a.sitemap:
                self.prefetch_meta()
            self.crawl()
            if a.crawl:
                self.crawl_links()
            if not self.pages:
                return
            self.asset_phase()
        except KeyboardInterrupt:
            finished = False
            self.stop.set()
            self.log(col("33", "\n[!] Stopped. Finishing with what we have (continue later with --resume)"), True)
        self.stop.clear()
        self.log(col("1;36", "\n[+] Making the copy work offline ..."))
        self.rewrite_all()
        self.save_manifest()

        st = {"pages": len(self.pages), "files": len(self.unique_files()), "size": human(self.total_bytes()),
              "secs": int(time.time() - self.t0)}
        self.write_pages_txt()
        self.write_failed_txt()
        self.write_sources_index()
        ch = self.write_changes() if a.track else None
        self.write_readme(st, ch)
        if finished:
            shutil.rmtree(self.raw, ignore_errors=True)
        if a.zip:
            self.log(f"[+] Zip: {shutil.make_archive(self.root, 'zip', self.root)}")

        home = self.key2rel.get(key(self.start), "index.html")
        self.log(col("1;32", "\n✔ Done") + f"   pages {st['pages']} · files {st['files']} · {st['size']} · "
                 f"failed {len(self.failures)} · {st['secs']}s", True)
        if self.src_files:
            self.log(col("35", f"  ✦ original source: {len(self.src_files)} files  ->  {self.src}"), True)
        elif self.names_only:
            self.log(col("33", "  ✦ maps found but only file names inside  ->  sources/_names_only.txt"), True)
        self.log(f"  site   : {os.path.join(self.site, home)}\n  start  : {os.path.join(self.root, 'README.txt')}", True)
        if a.serve:
            self.serve(a.serve)

    def serve(self, port):
        class Quiet(http.server.SimpleHTTPRequestHandler):
            def log_message(self, *args):
                pass
        handler = functools.partial(Quiet, directory=self.site)
        socketserver.ThreadingTCPServer.allow_reuse_address = True
        try:
            with socketserver.ThreadingTCPServer(("127.0.0.1", port), handler) as httpd:
                print(col("1;32", f"\n[serve] http://127.0.0.1:{port}/    (Ctrl+C to stop)"))
                httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        except OSError as e:
            print(f"[!] Could not start server: {e}")
