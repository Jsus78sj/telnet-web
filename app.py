#!/usr/bin/env python3
"""TELNET Web - a browser front-end for the TELNET site-mirroring engine.

Run:  python app.py            (then open http://127.0.0.1:8000)
Env:  PORT, HOST, TELNET_WEB_DATA, MAX_CONCURRENT
"""

import logging
import os
import re
import shutil
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from types import SimpleNamespace

from flask import (
    Flask, abort, jsonify, render_template, request, send_file, send_from_directory,
)

from telnet_engine import SKIP_GROUPS, UA_PRESETS, VERSION, Telnet, human, safe_seg

APP_VERSION = "1.0.0"
BUILD_STAMP = "2026-12-14 06:45 IST"

ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

BASE_DIR = Path(os.environ.get("TELNET_WEB_DATA", Path.home() / ".telnet_web")).resolve()
JOBS_DIR = BASE_DIR / "jobs"
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "2"))
MAX_RUNTIME_SEC = 30 * 60
KEEP_JOBS = 30

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("telnet-web")

# On Android (APK build) the templates/static folders are copied out of the
# APK's assets to a real directory; TELNET_WEB_ROOT points at it.
_WEB_ROOT = os.environ.get("TELNET_WEB_ROOT")
if _WEB_ROOT:
    app = Flask(__name__,
                template_folder=os.path.join(_WEB_ROOT, "templates"),
                static_folder=os.path.join(_WEB_ROOT, "static"))
else:
    app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 1 * 1024 * 1024

jobs = {}
jobs_lock = threading.RLock()


# ─────────────────────────────  options  ─────────────────────────────

DEFAULTS = {
    "depth": 3, "max_pages": 1000, "skip": [], "subdomains": False,
    "cdn": True, "files": False, "sitemap": False, "crawl": True,
    "no_sitemap": False, "maps": True, "guess": True, "vendor": False,
    "threads": 16, "delay": 0.0, "polite": False, "ua": "mobile",
    "include": None, "exclude": None, "max_size": 50, "cookie": None,
    "auth": None, "proxy": None, "insecure": False, "header": [],
    "robots": False, "timeout": 25, "retries": 2, "max_variants": 3,
}

INT_RANGES = {
    "depth": (0, 10), "max_pages": (1, 50000), "threads": (1, 64),
    "timeout": (5, 120), "retries": (0, 5), "max_variants": (1, 10),
}
FLOAT_RANGES = {"delay": (0.0, 10.0), "max_size": (0.1, 2048.0)}
BOOLS = {"subdomains", "cdn", "files", "sitemap", "crawl", "no_sitemap",
         "maps", "guess", "vendor", "polite", "insecure", "robots"}
TEXTS = {"ua", "include", "exclude", "cookie", "auth", "proxy"}

PRESETS = {
    "quick": {"depth": 1, "max_pages": 100},
    "normal": {"depth": 3, "max_pages": 1000},
    "full": {"depth": 6, "max_pages": 5000, "subdomains": True, "files": True},
    "maps": {"depth": 1, "max_pages": 60, "skip": ["images", "fonts", "media"]},
}


def validate_url(raw):
    url = (raw or "").strip()
    if not url:
        raise ValueError("اكتب رابط الموقع أولًا.")
    if " " in url:
        raise ValueError("الرابط يحتوي مسافة، تحقق منه.")
    if "://" not in url:
        url = "https://" + url
    from urllib.parse import urlparse
    p = urlparse(url)
    if p.scheme not in ("http", "https"):
        raise ValueError("الرابط يجب أن يبدأ بـ http:// أو https://")
    if not p.netloc or "." not in p.netloc:
        raise ValueError(f"رابط غير صالح: {raw}")
    return url


def parse_options(data):
    data = data or {}
    opts = dict(DEFAULTS)
    opts["header"] = []

    preset = data.get("preset")
    if preset:
        if preset not in PRESETS:
            raise ValueError(f"إعداد غير معروف: {preset}")
        opts.update(PRESETS[preset])

    for k in INT_RANGES:
        if data.get(k) in (None, ""):
            continue
        try:
            v = int(data[k])
        except (TypeError, ValueError):
            raise ValueError(f"{k} يجب أن يكون رقمًا صحيحًا.")
        lo, hi = INT_RANGES[k]
        if not lo <= v <= hi:
            raise ValueError(f"{k} يجب أن يكون بين {lo} و {hi}.")
        opts[k] = v

    for k in FLOAT_RANGES:
        if data.get(k) in (None, ""):
            continue
        try:
            v = float(data[k])
        except (TypeError, ValueError):
            raise ValueError(f"{k} يجب أن يكون رقمًا.")
        lo, hi = FLOAT_RANGES[k]
        if not lo <= v <= hi:
            raise ValueError(f"{k} يجب أن يكون بين {lo} و {hi}.")
        opts[k] = v

    for k in BOOLS:
        if k in data and data[k] is not None:
            opts[k] = bool(data[k])

    for k in TEXTS:
        v = data.get(k)
        if isinstance(v, str):
            v = v.strip()
            opts[k] = v or None

    skip = data.get("skip")
    if isinstance(skip, str):
        skip = [s.strip() for s in skip.split(",") if s.strip()]
    if isinstance(skip, list):
        bad = [s for s in skip if s not in SKIP_GROUPS]
        if bad:
            raise ValueError(f"مجموعات التخطي المتاحة: {', '.join(SKIP_GROUPS)} (وجد: {', '.join(bad)})")
        opts["skip"] = list(dict.fromkeys(skip))

    if opts["ua"] not in UA_PRESETS:
        opts["ua"] = str(opts["ua"])

    for k in ("include", "exclude"):
        if opts[k]:
            try:
                re.compile(opts[k])
            except re.error as e:
                raise ValueError(f"تعبير {k} غير صالح: {e}")

    if opts["auth"] and ":" not in opts["auth"]:
        raise ValueError("auth يجب أن يكون بصيغة user:password")

    if opts["max_size"] <= 0:
        raise ValueError("max_size يجب أن يكون أكبر من صفر.")
    return opts


def build_args(job):
    o = job.options
    return SimpleNamespace(
        url=job.url, name=None, out=str(job.dir), track=False,
        max_size=o["max_size"], include=o["include"], exclude=o["exclude"],
        skip=o["skip"], ua=o["ua"], delay=o["delay"], polite=o["polite"],
        header=o["header"], cookie=o["cookie"], auth=o["auth"], proxy=o["proxy"],
        insecure=o["insecure"], threads=o["threads"], subdomains=o["subdomains"],
        cdn=o["cdn"], files=o["files"], depth=o["depth"], max_pages=o["max_pages"],
        max_variants=o["max_variants"], sitemap=o["sitemap"], crawl=o["crawl"],
        no_sitemap=o["no_sitemap"], maps=o["maps"], guess=o["guess"],
        vendor=o["vendor"], resume=False, quiet=False, zip=True, serve=None,
        robots=o["robots"], timeout=o["timeout"], retries=o["retries"],
    )


# ─────────────────────────────  jobs  ─────────────────────────────

class Job:
    def __init__(self, url, options):
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.options = options
        self.dir = JOBS_DIR / self.id
        self.dir.mkdir(parents=True, exist_ok=True)
        self.stop_event = threading.Event()
        self.status = "queued"
        self.error = None
        self.stats = {}
        self.zip_path = None
        self.site_dir = None
        self.created = time.time()
        self.finished = None
        self.logs = deque(maxlen=600)
        self._lock = threading.Lock()
        self.thread = None

    def push(self, line):
        clean = ANSI_RE.sub("", str(line))
        with self._lock:
            t = round(time.time() - self.created, 1)
            for part in clean.splitlines():
                part = part.rstrip()
                if part:
                    self.logs.append({"t": t, "m": part[:300]})

    def snapshot(self, since=0):
        with self._lock:
            return [x for x in self.logs if x["t"] >= since]

    def cancel(self):
        self.stop_event.set()

    def as_dict(self, since=0):
        return {
            "id": self.id, "url": self.url, "status": self.status,
            "error": self.error, "stats": self.stats,
            "elapsed": int((self.finished or time.time()) - self.created),
            "logs": self.snapshot(since),
            "has_zip": bool(self.zip_path and os.path.isfile(self.zip_path)),
            "has_site": bool(self.site_dir and os.path.isdir(self.site_dir)),
            "options": {k: self.options[k] for k in ("depth", "max_pages", "threads", "skip")},
        }


def running_count():
    with jobs_lock:
        return sum(1 for j in jobs.values() if j.status in ("queued", "running"))


def worker(job):
    try:
        job.status = "running"
        args = build_args(job)
        eng = Telnet(args)
        eng.stop = job.stop_event
        job.site_dir = eng.site

        def hook(msg, force=False):
            job.push(msg)

        eng.log = hook

        deadline = time.time() + MAX_RUNTIME_SEC
        watchdog = threading.Timer(MAX_RUNTIME_SEC, job.cancel)
        watchdog.daemon = True
        watchdog.start()
        try:
            eng.run()
        finally:
            watchdog.cancel()

        if not eng.pages:
            job.error = "لم يتم تحميل أي صفحة. تحقق من الرابط أو من اتصال الشبكة."
            job.status = "error"
            return

        zpath = eng.root + ".zip"
        if not os.path.isfile(zpath):
            zpath = shutil.make_archive(eng.root, "zip", eng.root)
        job.zip_path = zpath
        job.stats = {
            "pages": len(eng.pages),
            "files": len(eng.unique_files()),
            "size": human(eng.total_bytes()),
            "failed": len(eng.failures),
            "sources": len(eng.src_files),
            "secs": int(time.time() - eng.t0),
            "cancelled": job.stop_event.is_set(),
            "timed_out": time.time() > deadline,
        }
        job.status = "cancelled" if job.stop_event.is_set() else "done"
        job.push("✔ انتهى — {} صفحة، {} ملف".format(job.stats["pages"], job.stats["files"]))
    except Exception as e:
        log.exception("job %s failed", job.id)
        job.error = f"{type(e).__name__}: {e}"
        job.status = "error"
        job.push(f"[!] {job.error}")
    finally:
        job.finished = time.time()


def start_job(url, options):
    job = Job(url, options)
    with jobs_lock:
        jobs[job.id] = job
        trim_jobs()
    t = threading.Thread(target=worker, args=(job,), daemon=True, name=f"job-{job.id}")
    job.thread = t
    t.start()
    return job


def trim_jobs():
    finished = sorted((j for j in jobs.values() if j.status not in ("queued", "running")),
                      key=lambda j: j.created)
    while len(finished) > KEEP_JOBS:
        old = finished.pop(0)
        jobs.pop(old.id, None)
        shutil.rmtree(old.dir, ignore_errors=True)


def get_job(job_id):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        abort(404, description="المهمة غير موجودة أو انتهت صلاحيتها.")
    return job


# ─────────────────────────────  routes  ─────────────────────────────

@app.route("/")
def index():
    return render_template("index.html", version=APP_VERSION,
                           engine_version=VERSION, build=BUILD_STAMP)


@app.route("/api/meta")
def api_meta():
    return jsonify({
        "app_version": APP_VERSION, "engine_version": VERSION, "build": BUILD_STAMP,
        "defaults": DEFAULTS, "presets": PRESETS,
        "skip_groups": list(SKIP_GROUPS), "user_agents": list(UA_PRESETS),
        "max_concurrent": MAX_CONCURRENT, "running": running_count(),
    })


@app.route("/api/scrape", methods=["POST"])
def api_scrape():
    data = request.get_json(silent=True) or {}
    try:
        url = validate_url(data.get("url"))
        options = parse_options(data)
    except ValueError as e:
        return jsonify({"error": str(e)}), 400

    if running_count() >= MAX_CONCURRENT:
        return jsonify({"error": f"يوجد {MAX_CONCURRENT} عمليات قيد التشغيل. انتظر انتهاء واحدة."}), 429

    job = start_job(url, options)
    return jsonify({"id": job.id, "url": job.url}), 202


@app.route("/api/jobs")
def api_jobs():
    with jobs_lock:
        items = [j.as_dict() | {"logs": []} for j in jobs.values()]
    items.sort(key=lambda x: x["elapsed"])
    return jsonify({"jobs": items, "running": running_count(), "max_concurrent": MAX_CONCURRENT})


@app.route("/api/jobs/<job_id>")
def api_job(job_id):
    job = get_job(job_id)
    since = request.args.get("since", type=float, default=0.0)
    return jsonify(job.as_dict(since))


@app.route("/api/jobs/<job_id>/cancel", methods=["POST"])
def api_cancel(job_id):
    job = get_job(job_id)
    if job.status in ("queued", "running"):
        job.cancel()
        job.push("[!] طلب الإيقاف — يُنهي الملفات الحالية ثم يحزم ما تم.")
    return jsonify({"id": job.id, "status": job.status})


@app.route("/api/jobs/<job_id>/download")
def api_download(job_id):
    job = get_job(job_id)
    if not (job.zip_path and os.path.isfile(job.zip_path)):
        abort(404, description="الملف المضغوط غير جاهز بعد.")
    name = f"telnet-{safe_seg(job.url.split('//')[-1].split('/')[0])}-{job.id}.zip"
    return send_file(job.zip_path, as_attachment=True, download_name=name,
                     mimetype="application/zip")


@app.route("/api/jobs/<job_id>/preview/")
@app.route("/api/jobs/<job_id>/preview/<path:sub>")
def api_preview(job_id, sub=""):
    job = get_job(job_id)
    if not (job.site_dir and os.path.isdir(job.site_dir)):
        abort(404, description="لا توجد نسخة معاينة بعد.")
    if not sub:
        sub = "index.html"
        if not os.path.isfile(os.path.join(job.site_dir, sub)):
            for cand in ("index.htm", "home.html"):
                if os.path.isfile(os.path.join(job.site_dir, cand)):
                    sub = cand
                    break
            else:
                return render_template("preview_missing.html", job_id=job.id), 404
    return send_from_directory(job.site_dir, sub)


@app.errorhandler(404)
def not_found(e):
    if request.path.startswith("/api/"):
        return jsonify({"error": getattr(e, "description", "غير موجود")}), 404
    return getattr(e, "description", "غير موجود"), 404


@app.errorhandler(500)
def server_error(e):
    return jsonify({"error": "خطأ داخلي في الخادم"}), 500


def boot():
    JOBS_DIR.mkdir(parents=True, exist_ok=True)
    for d in JOBS_DIR.iterdir():
        if d.is_dir():
            shutil.rmtree(d, ignore_errors=True)
        else:
            d.unlink(missing_ok=True)


if __name__ == "__main__":
    boot()
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    log.info("TELNET Web %s (engine %s) on http://%s:%s", APP_VERSION, VERSION, host, port)
    app.run(host=host, port=port, threaded=True, debug=False)
