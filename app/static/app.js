const form = document.getElementById("extract-form");
const urlInput = document.getElementById("url-input");
const deepToggle = document.getElementById("deep-toggle");
const browserToggle = document.getElementById("browser-toggle");
const refererInput = document.getElementById("referer-input");
const cookieInput = document.getElementById("cookie-input");
const analyzeBtn = document.getElementById("analyze-btn");
const banner = document.getElementById("status-banner");
const resultSection = document.getElementById("result-section");
const metaThumb = document.getElementById("meta-thumb");
const metaTitle = document.getElementById("meta-title");
const metaSub = document.getElementById("meta-sub");
const metaWarnings = document.getElementById("meta-warnings");
const hostsBox = document.getElementById("hosts-box");
const hostsList = document.getElementById("hosts-list");
const formatsList = document.getElementById("formats-list");
const jobsSection = document.getElementById("jobs-section");
const jobsList = document.getElementById("jobs-list");
const engineBadges = document.getElementById("engine-badges");

const activeJobs = new Map();

async function loadHealth() {
  try {
    const res = await fetch("/health");
    const data = await res.json();
    const badges = [
      { label: "yt-dlp", ok: true },
      { label: "curl_cffi", ok: data.curl_cffi },
      { label: "ffmpeg", ok: data.ffmpeg },
      { label: "Remote Sniffer", ok: data.remote_sniffer },
      { label: "Playwright", ok: data.playwright },
      { label: `TG Bot (${data.telegram_mode})`, ok: data.telegram_enabled },
    ];
    engineBadges.innerHTML = badges
      .map((b) => `<span class="badge ${b.ok ? "ok" : ""}">${b.label}: ${b.ok ? "ON" : "OFF"}</span>`)
      .join("");
  } catch {
    engineBadges.innerHTML = `<span class="badge">Status unavailable</span>`;
  }
}

function showBanner(msg, type = "info") {
  banner.textContent = msg;
  banner.className = `banner ${type}`;
}

function hideBanner() {
  banner.className = "banner hidden";
}

function formatDuration(sec) {
  if (!sec || Number.isNaN(sec)) return "";
  const total = Math.round(sec);
  const m = Math.floor(total / 60);
  const s = total % 60;
  return `${m}:${String(s).padStart(2, "0")}`;
}

function formatSpeed(bps) {
  if (!bps || bps <= 0) return "";
  if (bps >= 1024 * 1024) return ` · ${(bps / (1024 * 1024)).toFixed(1)} MB/s`;
  if (bps >= 1024) return ` · ${Math.round(bps / 1024)} KB/s`;
  return ` · ${Math.round(bps)} B/s`;
}

function renderResult(data) {
  resultSection.classList.remove("hidden");
  metaTitle.textContent = data.title || "Video";
  const parts = [
    `Platform: ${data.platform}`,
    `Extractor: ${data.extractor}`,
    data.uploader ? `By: ${data.uploader}` : "",
    data.duration ? `Duration: ${formatDuration(data.duration)}` : "",
    `${(data.formats || []).length} stream(s)`,
  ].filter(Boolean);
  metaSub.textContent = parts.join(" · ");

  if (data.thumbnail) {
    metaThumb.src = data.thumbnail;
    metaThumb.classList.remove("hidden");
  } else {
    metaThumb.classList.add("hidden");
  }

  if (data.warnings && data.warnings.length > 0 && (!data.formats || data.formats.length === 0)) {
    metaWarnings.textContent = "Notes: " + data.warnings.slice(0, 3).join(" | ");
    metaWarnings.classList.remove("hidden");
  } else {
    metaWarnings.classList.add("hidden");
  }

  if (hostsBox && hostsList) {
    hostsList.innerHTML = "";
    if (data.hosts && data.hosts.length > 0) {
      hostsBox.classList.remove("hidden");
      data.hosts.forEach((h) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn-primary";
        btn.textContent = `Host: ${h.name}`;
        btn.onclick = () => {
          urlInput.value = h.url;
          if (h.referer) refererInput.value = h.referer;
          form.dispatchEvent(new Event("submit"));
        };
        hostsList.appendChild(btn);
      });
    } else {
      hostsBox.classList.add("hidden");
    }
  }

  formatsList.innerHTML = "";
  if (!data.formats || data.formats.length === 0) {
    if (data.hosts && data.hosts.length > 0) {
      showBanner(`Found ${data.hosts.length} third-party host button(s). Pick one above to extract qualities.`, "info");
      return;
    }
    const warnDetail = data.warnings && data.warnings.length > 0 ? ` Details: ${data.warnings.slice(0, 2).join(" | ")}` : "";
    showBanner(`No playable video streams discovered.${warnDetail}`, "error");
    formatsList.innerHTML = `<div class="format-item">No playable video streams discovered. Try enabling Force Headless Browser Sniffer or providing Referer/Cookies.</div>`;
    return;
  }

  data.formats.forEach((fmt) => {
    const row = document.createElement("div");
    row.className = "format-item";

    const meta = document.createElement("div");
    meta.className = "format-meta";
    const titleEl = document.createElement("span");
    titleEl.className = "format-title";
    titleEl.textContent = fmt.label || fmt.quality;
    const noteEl = document.createElement("span");
    noteEl.className = "format-note";
    noteEl.textContent = [fmt.source_engine, fmt.note, fmt.vcodec].filter(Boolean).join(" · ");
    meta.append(titleEl, noteEl);

    const actions = document.createElement("div");
    actions.className = "format-actions";

    const dlBtn = document.createElement("button");
    dlBtn.type = "button";
    dlBtn.className = "btn-primary";
    dlBtn.textContent = "Download MP4";
    dlBtn.onclick = () => startDownload(data, fmt);
    actions.appendChild(dlBtn);

    if (fmt.proxy_url && fmt.protocol === "http") {
      const proxyLink = document.createElement("a");
      proxyLink.className = "btn-link btn-secondary";
      proxyLink.href = `${fmt.proxy_url}&dl=1`;
      proxyLink.textContent = "Proxy Stream";
      actions.appendChild(proxyLink);
    }

    const copyBtn = document.createElement("button");
    copyBtn.type = "button";
    copyBtn.className = "btn-secondary";
    copyBtn.textContent = "Copy URL";
    copyBtn.onclick = async () => {
      await navigator.clipboard.writeText(fmt.url);
      copyBtn.textContent = "Copied!";
      setTimeout(() => (copyBtn.textContent = "Copy URL"), 1400);
    };
    actions.appendChild(copyBtn);

    row.append(meta, actions);
    formatsList.appendChild(row);
  });
}

async function startDownload(extractData, fmt) {
  const res = await fetch("/api/download", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      source_url: extractData.source_url,
      media_url: fmt.url,
      format_id: fmt.format_id,
      title: extractData.title,
      ext: fmt.ext,
      protocol: fmt.protocol,
      headers: fmt.headers || {},
    }),
  });
  const job = await res.json();
  if (!res.ok) {
    showBanner(job.error || "Failed to queue download", "error");
    return;
  }
  activeJobs.set(job.job_id, job);
  renderJobs();
  jobsSection.scrollIntoView({ behavior: "smooth", block: "nearest" });
  pollJob(job.job_id);
}

function pollJob(jobId) {
  let misses = 0;
  const timer = setInterval(async () => {
    try {
      const res = await fetch(`/api/jobs/${jobId}`);
      if (!res.ok) {
        misses += 1;
        if (misses >= 4) {
          clearInterval(timer);
          showBanner(`Could not read status for job ${jobId} (HTTP ${res.status}).`, "error");
        }
        return;
      }
      misses = 0;
      const job = await res.json();
      activeJobs.set(jobId, job);
      renderJobs();
      if (job.status === "done" || job.status === "error" || job.status === "cancelled") {
        clearInterval(timer);
      }
    } catch {
      misses += 1;
      if (misses >= 4) clearInterval(timer);
    }
  }, 1000);
}

function renderJobs() {
  if (activeJobs.size === 0) {
    jobsSection.classList.add("hidden");
    return;
  }
  jobsSection.classList.remove("hidden");
  jobsList.innerHTML = "";
  Array.from(activeJobs.values())
    .reverse()
    .forEach((job) => {
      const item = document.createElement("div");
      item.className = "job-item";

      const info = document.createElement("div");
      info.style.flex = "1";
      const sizeMb = job.file_size
        ? ` (${(job.file_size / (1024 * 1024)).toFixed(1)} MB)`
        : job.downloaded_bytes
          ? ` (${(job.downloaded_bytes / (1024 * 1024)).toFixed(1)} MB)`
          : "";
      const spd = formatSpeed(job.speed_bps);
      const statusText =
        job.status === "error"
          ? `Error: ${job.error}`
          : `${job.status.toUpperCase()} — ${job.progress || 0}%${sizeMb}${spd}`;

      info.innerHTML = `
        <div class="format-title">${escapeHtml(job.title)}</div>
        <div class="format-note">${escapeHtml(statusText)}</div>
        <div class="progress-wrap"><div class="progress-bar" style="width:${job.progress || 0}%"></div></div>
      `;

      const right = document.createElement("div");
      if (job.status === "done" && job.download_token) {
        const a = document.createElement("a");
        a.className = "btn-link btn-success";
        a.href = `/api/files/${job.download_token}`;
        a.textContent = "Save File";
        right.appendChild(a);
      } else if (job.status === "queued" || job.status === "downloading" || job.status === "processing") {
        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn-secondary";
        cancelBtn.textContent = "Cancel";
        cancelBtn.onclick = async () => {
          cancelBtn.disabled = true;
          cancelBtn.textContent = "Cancelling...";
          await fetch(`/api/jobs/${job.job_id}/cancel`, { method: "POST" });
        };
        right.appendChild(cancelBtn);
      }
      item.append(info, right);
      jobsList.appendChild(item);
    });
}

function escapeHtml(text) {
  const div = document.createElement("div");
  div.textContent = text || "";
  return div.innerHTML;
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  hideBanner();
  const url = urlInput.value.trim();
  if (!url) return;

  const headers = {};
  if (refererInput.value.trim()) headers.Referer = refererInput.value.trim();
  if (cookieInput.value.trim()) headers.Cookie = cookieInput.value.trim();

  analyzeBtn.disabled = true;
  analyzeBtn.textContent = "Scanning...";
  showBanner("Running multi-engine extraction (yt-dlp + deep HTML/JS/iframe + HLS)...", "info");

  try {
    const res = await fetch("/api/extract", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        url,
        deep: deepToggle.checked,
        use_browser: browserToggle.checked ? true : null,
        headers,
      }),
    });
    const data = await res.json();
    if (!res.ok) {
      showBanner(data.error || "Extraction failed", "error");
      return;
    }
    hideBanner();
    renderResult(data);
  } catch (err) {
    showBanner(`Network error: ${err.message}`, "error");
  } finally {
    analyzeBtn.disabled = false;
    analyzeBtn.textContent = "Analyze";
  }
});

function setupBookmarklet() {
  const origin = window.location.origin;
  const code = `javascript:(()=>{const u=new Set();const add=x=>{if(x&&/^https?:\\/\\//i.test(x)&&!/(preview|thumb|\\.(jpg|png|gif|webp|svg|css|js)(\\?|$))/i.test(x))u.add(x);};document.querySelectorAll('video,source').forEach(e=>{add(e.currentSrc);add(e.src);add(e.getAttribute('data-src'));});performance.getEntriesByType('resource').forEach(r=>{if(/(\\.m3u8|\\.mpd|\\.mp4|\\.webm|\\.mkv|\\\/get_file\\\/|videoplayback)/i.test(r.name))add(r.name);});const urls=[...u];if(!urls.length){window.open('${origin}/?url='+encodeURIComponent(location.href),'_blank');return;}const p=btoa(unescape(encodeURIComponent(JSON.stringify({page_url:location.href,title:document.title||'Video',cookie:document.cookie||'',urls:urls.slice(0,20)}))));window.open('${origin}/?ingest='+encodeURIComponent(p),'_blank');})();`;
  const link = document.getElementById("bookmarklet-link");
  const copyBtn = document.getElementById("copy-bm-btn");
  if (link) link.href = code;
  if (copyBtn) {
    copyBtn.onclick = async () => {
      await navigator.clipboard.writeText(code);
      copyBtn.textContent = "Copied!";
      setTimeout(() => (copyBtn.textContent = "Copy Bookmarklet Code"), 1500);
    };
  }
}

async function handleQueryBootstrap() {
  const params = new URLSearchParams(window.location.search);
  const ingest = params.get("ingest");
  const preUrl = params.get("url");

  if (ingest) {
    window.history.replaceState({}, document.title, "/");
    showBanner("Importing streams captured from your browser...", "info");
    try {
      const jsonStr = decodeURIComponent(escape(atob(ingest)));
      const payload = JSON.parse(jsonStr);
      const res = await fetch("/api/ingest", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) {
        showBanner(data.error || "Ingest failed", "error");
        return;
      }
      hideBanner();
      renderResult(data);
    } catch (err) {
      showBanner(`Bookmarklet ingest error: ${err.message}`, "error");
    }
    return;
  }

  if (preUrl) {
    urlInput.value = preUrl;
    window.history.replaceState({}, document.title, "/");
    form.dispatchEvent(new Event("submit"));
  }
}

loadHealth();
setupBookmarklet();
handleQueryBootstrap();
