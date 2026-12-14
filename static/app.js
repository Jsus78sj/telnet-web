/* TELNET Web front-end */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const form = $("scrape-form");
  const goBtn = $("go");
  const cancelBtn = $("cancel");
  const statusText = $("status-text");
  const dot = $("dot");
  const consoleEl = $("console");
  const statsEl = $("stats");
  const dl = $("download");
  const preview = $("preview");

  let preset = "normal";
  let currentId = null;
  let timer = null;
  let lastT = 0;

  const STATUS_AR = {
    queued: "في الانتظار",
    running: "جارٍ النسخ",
    done: "تم",
    cancelled: "أُوقف",
    error: "خطأ",
  };

  // ── presets ────────────────────────────────────────────────
  $("presets").addEventListener("click", (e) => {
    const b = e.target.closest(".chip");
    if (!b) return;
    preset = b.dataset.preset;
    document.querySelectorAll(".chip").forEach((c) => c.classList.toggle("is-on", c === b));
    applyPreset(preset);
  });

  const PRESET_VALUES = {
    normal: { depth: 3, max_pages: 1000, subdomains: false, files: false, skip: [] },
    quick: { depth: 1, max_pages: 100, subdomains: false, files: false, skip: [] },
    full: { depth: 6, max_pages: 5000, subdomains: true, files: true, skip: [] },
    maps: { depth: 1, max_pages: 60, subdomains: false, files: false, skip: ["images", "fonts", "media"] },
  };

  function applyPreset(name) {
    const p = PRESET_VALUES[name];
    if (!p) return;
    $("depth").value = p.depth;
    $("max_pages").value = p.max_pages;
    $("subdomains").checked = p.subdomains;
    $("files").checked = p.files;
    document.querySelectorAll(".skip").forEach((c) => { c.checked = p.skip.includes(c.value); });
  }

  // ── meta ───────────────────────────────────────────────────
  fetch("/api/meta")
    .then((r) => r.json())
    .then((m) => {
      const sel = $("ua");
      sel.innerHTML = "";
      (m.user_agents || ["mobile"]).forEach((ua) => {
        const o = document.createElement("option");
        o.value = ua;
        o.textContent = ua;
        sel.appendChild(o);
      });
      sel.value = "mobile";
    })
    .catch(() => {});

  // ── helpers ────────────────────────────────────────────────
  function payload() {
    const num = (id) => ($(id).value === "" ? null : Number($(id).value));
    const txt = (id) => ($(id).value.trim() || null);
    return {
      url: $("url").value.trim(),
      preset,
      depth: num("depth"),
      max_pages: num("max_pages"),
      threads: num("threads"),
      delay: num("delay"),
      max_size: num("max_size"),
      timeout: num("timeout"),
      retries: num("retries"),
      ua: $("ua").value || "mobile",
      skip: [...document.querySelectorAll(".skip")].filter((c) => c.checked).map((c) => c.value),
      subdomains: $("subdomains").checked,
      files: $("files").checked,
      cdn: $("cdn").checked,
      maps: $("maps").checked,
      guess: $("guess").checked,
      sitemap: $("sitemap").checked,
      crawl: $("crawl").checked,
      polite: $("polite").checked,
      robots: $("robots").checked,
      insecure: $("insecure").checked,
      include: txt("include"),
      exclude: txt("exclude"),
      cookie: txt("cookie"),
      auth: txt("auth"),
      proxy: txt("proxy"),
    };
  }

  function setStatus(status, extra) {
    statusText.textContent = extra || STATUS_AR[status] || status;
    dot.className = "dot " + (status === "running" || status === "queued" ? "run"
      : status === "done" ? "done" : status === "error" ? "error" : "");
    const active = status === "running" || status === "queued";
    cancelBtn.hidden = !active;
    goBtn.disabled = active;
  }

  function renderStats(s) {
    if (!s || !Object.keys(s).length) { statsEl.hidden = true; return; }
    const items = [
      ["صفحات", s.pages], ["ملفات", s.files], ["الحجم", s.size],
      ["فشل", s.failed], ["ملفات مصدر", s.sources], ["ثواني", s.secs],
    ];
    statsEl.innerHTML = items
      .filter(([, v]) => v !== undefined && v !== null)
      .map(([k, v]) => `<div class="stat"><b>${v}</b><span>${k}</span></div>`)
      .join("");
    statsEl.hidden = false;
  }

  function appendLogs(logs) {
    if (!logs || !logs.length) return;
    const atBottom = consoleEl.scrollTop + consoleEl.clientHeight >= consoleEl.scrollHeight - 24;
    const frag = document.createDocumentFragment();
    logs.forEach((l) => {
      lastT = Math.max(lastT, l.t);
      const div = document.createElement("div");
      div.textContent = `[${String(l.t).padStart(6)}s] ${l.m}`;
      frag.appendChild(div);
    });
    consoleEl.appendChild(frag);
    if (atBottom) consoleEl.scrollTop = consoleEl.scrollHeight;
  }

  // ── polling ────────────────────────────────────────────────
  function stopPolling() {
    if (timer) { clearInterval(timer); timer = null; }
  }

  async function poll() {
    if (!currentId) return;
    let data;
    try {
      const r = await fetch(`/api/jobs/${currentId}?since=${lastT}`);
      if (!r.ok) throw new Error("HTTP " + r.status);
      data = await r.json();
    } catch (e) {
      setStatus("error", "انقطع الاتصال بالخادم");
      stopPolling();
      return;
    }

    appendLogs(data.logs);
    renderStats(data.stats);
    setStatus(data.status, data.status === "error" ? (data.error || "خطأ") : null);

    if (data.has_zip) {
      dl.hidden = false;
      dl.href = `/api/jobs/${currentId}/download`;
    }
    if (data.has_site) {
      preview.hidden = false;
      preview.href = `/api/jobs/${currentId}/preview/`;
    }

    if (["done", "error", "cancelled"].includes(data.status)) {
      stopPolling();
      goBtn.disabled = false;
    }
  }

  // ── submit ─────────────────────────────────────────────────
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    const body = payload();
    if (!body.url) return;

    stopPolling();
    currentId = null;
    lastT = 0;
    consoleEl.textContent = "";
    statsEl.hidden = true;
    dl.hidden = true;
    preview.hidden = true;
    setStatus("running", "جارٍ التحضير…");
    goBtn.disabled = true;

    try {
      const r = await fetch("/api/scrape", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(body),
      });
      const data = await r.json();
      if (!r.ok) throw new Error(data.error || "تعذّر بدء العملية");
      currentId = data.id;
      setStatus("running");
      timer = setInterval(poll, 1200);
      poll();
    } catch (err) {
      setStatus("error", err.message);
      goBtn.disabled = false;
    }
  });

  cancelBtn.addEventListener("click", async () => {
    if (!currentId) return;
    cancelBtn.disabled = true;
    try {
      await fetch(`/api/jobs/${currentId}/cancel`, { method: "POST" });
    } finally {
      cancelBtn.disabled = false;
    }
  });
})();
