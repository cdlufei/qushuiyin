/* 解析去水印 · 本地工作台前端（无框架依赖） */
(function () {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const PLATFORM_LABELS = {
    douyin: "抖音", kuaishou: "快手", weixin: "视频号", xiaohongshu: "小红书",
    bilibili: "B站", weibo: "微博", toutiao: "头条", tiktok: "TikTok",
    youtube: "YouTube", unknown: "未知平台"
  };
  const PLATFORM_RULES = [
    ["weixin", ["channels.weixin.qq.com", "weixin.qq.com/sph/", "weixin.qq.com/s/"]],
    ["xiaohongshu", ["xiaohongshu.com", "xhslink.com", "xhslink.cn", "xhscdn.com"]],
    ["douyin", ["douyin.com", "iesdouyin.com", "douyin.cn"]],
    ["kuaishou", ["kuaishou.com", "kuaishou.cn", "chenzhongtech.com", "gifshow.com"]],
    ["bilibili", ["bilibili.com", "b23.tv"]],
    ["weibo", ["weibo.com", "weibo.cn"]],
    ["toutiao", ["toutiao.com", "ixigua.com"]],
    ["tiktok", ["tiktok.com"]],
    ["youtube", ["youtube.com", "youtu.be"]]
  ];
  const URL_RE = /https?:\/\/[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+/gi;
  const IS_WECHAT = /MicroMessenger/i.test(navigator.userAgent || "");
  const IS_MOBILE = /Android|iPhone|iPad|iPod|Mobile/i.test(navigator.userAgent || "") || IS_WECHAT;
  // WorkBuddy App 内置 WebView 禁止文件下载，需引导到系统浏览器
  const IN_WORKBUDDY = /workbuddy\.host/i.test(location.hostname) || /WorkBuddy/i.test(navigator.userAgent || "");

  let config = null;
  let lastClip = "";
  let clipTimer = null;
  let autoSaved = new Set();
  let currentResult = null;
  let selectedVideo = 0;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, (c) => ({
      "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
    }[c]));
  }

  async function api(path, data, method) {
    const opt = { method: method || (data ? "POST" : "GET"), headers: {} };
    if (data) {
      opt.headers["Content-Type"] = "application/json";
      opt.body = JSON.stringify(data);
    }
    const r = await fetch(path, opt);
    return r.json();
  }

  let toastTimer;
  function toast(msg, type) {
    const el = $("toast");
    el.textContent = msg;
    el.className = "toast" + (type ? " " + type : "");
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { el.hidden = true; }, 3600);
  }

  function extractUrls(text) {
    const out = [], seen = new Set();
    for (const raw of (text || "").match(URL_RE) || []) {
      const u = raw.replace(/[.,;:!?)\]}>，。！？；：】》]+$/, "");
      if (!seen.has(u)) { seen.add(u); out.push(u); }
    }
    return out;
  }

  function detectPlatform(url) {
    const u = (url || "").toLowerCase();
    for (const [name, kws] of PLATFORM_RULES) {
      if (kws.some((k) => u.includes(k))) return name;
    }
    return "unknown";
  }

  function formatSize(n) {
    n = Number(n || 0);
    if (!n) return "";
    const units = ["B", "KB", "MB", "GB"];
    let i = 0;
    while (n >= 1024 && i < 3) { n /= 1024; i++; }
    return n.toFixed(1) + units[i];
  }

  function proxyUrl(url, platform, download, filename) {
    const q = new URLSearchParams({ url, platform: platform || "" });
    if (download) { q.set("download", "1"); q.set("filename", filename || "media.mp4"); }
    return "/api/proxy?" + q.toString();
  }

  function updateDetected() {
    const text = $("urlInput").value;
    const urls = extractUrls(text);
    const plats = [...new Set(urls.map(detectPlatform))];
    $("detectedTags").innerHTML = plats.map((p) =>
      `<span class="tag">${esc(PLATFORM_LABELS[p] || p)}</span>`).join("");
    document.querySelectorAll("#platformPills .pill").forEach((el) => {
      el.classList.toggle("active", plats.includes(el.dataset.p));
    });
    $("urlCount").textContent = urls.length
      ? `识别到 ${urls.length} 条链接` + (urls.length > 1 ? "（建议点「批量解析」）" : "")
      : "等待输入…";
    return urls;
  }

  // ---------------------------------------------------------------- 解析

  function parseText(batch) {
    const urls = extractUrls($("urlInput").value);
    if (!urls.length) { toast("请先粘贴分享链接", "error"); return; }
    const btn = batch ? $("btnBatch") : $("btnParse");
    btn.disabled = true;
    const old = btn.textContent;
    btn.textContent = "解析中…";
    const done = () => { btn.disabled = false; btn.textContent = old; };

    if (batch || urls.length > 1) {
      api("/api/batch", { text: $("urlInput").value })
        .then((res) => {
          if (!res.ok) { toast(res.error || "解析失败", "error"); return; }
          renderBatch(res.items);
          const ok = res.items.filter((x) => x.ok).length;
          toast(`批量解析完成：成功 ${ok} / ${res.items.length}`, ok ? "success" : "error");
          if (config && config.auto_save_local) autoSaveBatch(res.items);
        })
        .catch((e) => toast("请求失败：" + e.message, "error"))
        .finally(done);
    } else {
      api("/api/parse", { url: urls[0] })
        .then((res) => {
          if (res.ok) {
            currentResult = res;
            selectedVideo = 0;
            renderResult(res);
            toast(`解析成功 · ${res.engine_name || res.engine}`, "success");
            if (config && config.auto_save_local) autoSaveOne(res);
          } else {
            renderError(res);
            toast(res.error || "解析失败，可在引擎设置中补充上游", "error");
          }
          loadHistory();
        })
        .catch((e) => toast("请求失败：" + e.message, "error"))
        .finally(done);
    }
  }

  function autoSaveOne(res) {
    const key = res.raw_url;
    const v = res.result.videos && res.result.videos[0];
    if (!v || autoSaved.has(key)) return;
    autoSaved.add(key);
    downloadMedia({
      url: v.url, platform: res.platform, title: res.result.title,
      author: res.result.author, kind: "video", ext: "mp4",
      history_id: res.history_id, silent: true
    });
  }

  function autoSaveBatch(items) {
    items.filter((x) => x && x.ok).forEach((x) => autoSaveOne(x));
  }

  // ---------------------------------------------------------------- 结果渲染

  function renderError(res) {
    $("emptyState").hidden = true;
    const errs = (res.errors || []).map((e) =>
      `<div><code>${esc(e.engine)}</code> · ${esc(e.error)}</div>`).join("");
    const isWeixin = res.platform === "weixin";
    $("resultContent").innerHTML = `
      <div class="card result-card">
        <div class="result-top">
          <div class="result-badge"><span class="badge-dot" style="background:var(--danger)"></span>解析失败</div>
          <div class="result-meta-right">${esc(PLATFORM_LABELS[res.platform] || res.platform)} · ${res.elapsed || 0}s</div>
        </div>
        <div class="error-box">
          ${res.error ? `<div class="error-title">${esc(res.error)}</div>` : `<div class="error-title">所有解析引擎均未返回有效结果</div>`}
          <div class="error-list">${errs || "<div>请检查链接是否完整、作品是否公开，或在「引擎设置」中配置自建上游。</div>"}</div>
          <div class="action-row">
            <button class="btn btn-sm btn-outline" id="retryBtn">重新解析</button>
            ${isWeixin ? `<button class="btn btn-sm btn-primary" id="configYuanbaoBtn">配置视频号 Cookie</button>` : ""}
            <button class="btn btn-sm btn-ghost" id="openSettingsFromErr">引擎设置</button>
          </div>
        </div>
      </div>`;
    $("retryBtn").onclick = () => parseText(false);
    $("openSettingsFromErr").onclick = () => openSettings("engines");
    if ($("configYuanbaoBtn")) $("configYuanbaoBtn").onclick = () => openSettings("network");
  }

  function renderResult(item) {
    $("emptyState").hidden = true;
    const r = item.result;
    const p = item.platform;
    const videos = r.videos || [];
    const images = r.images || [];
    const v = videos[selectedVideo] || videos[0];
    const title = r.title || r.desc || "（无标题）";
    const color = { douyin: "#161823", kuaishou: "#ff4906", weixin: "#07c160", xiaohongshu: "#ff2442" }[p] || "#2563eb";
    const sizeLabel = r.size_label || formatSize(r.size) || (v ? formatSize(v.size) : "");

    let preview = "";
    if (v) {
      preview = `
        <div class="preview-box">
          <span class="preview-badge">无水印预览</span>
          <video id="previewVideo" controls playsinline preload="metadata"
            poster="${esc(r.cover || "")}"
            src="${esc(proxyUrl(v.url, p))}"></video>
        </div>`;
    } else if (r.cover || images[0]) {
      preview = `<div class="preview-box"><img src="${esc(proxyUrl(r.cover || images[0], p))}" alt="封面" /></div>`;
    } else {
      preview = `<div class="preview-box"><span class="muted" style="color:#94a3b8">无预览</span></div>`;
    }

    const variants = videos.length > 1 ? `
      <div class="section-label">画质 / 备用线路（${videos.length}）</div>
      <div class="variant-list">
        ${videos.map((x, i) => `<button class="variant ${i === selectedVideo ? "active" : ""}" data-i="${i}">${esc(x.label || "线路" + (i + 1))}</button>`).join("")}
      </div>` : "";

    const gallery = images.length ? `
      <div class="section-label">图集原图（${images.length} 张）</div>
      <div class="gallery">
        ${images.map((u) => `<div class="gallery-item"><img src="${esc(proxyUrl(u, p))}" data-full="${esc(u)}" alt="图集" /><a href="${esc(proxyUrl(u, p, true, "image.jpg"))}">下载原图</a></div>`).join("")}
      </div>` : "";

    const actions = [];
    if (v) {
      if (IS_MOBILE) {
        actions.push(`<button class="btn btn-primary" id="btnSaveVideo">⬇ 保存到手机</button>`);
      } else {
        actions.push(`<button class="btn btn-primary" id="btnSaveVideo">⬇ 保存到本地</button>`);
        actions.push(`<a class="btn btn-outline" href="${esc(proxyUrl(v.url, p, true, title + ".mp4"))}">浏览器下载</a>`);
      }
    }
    if (r.cover) actions.push(`<button class="btn btn-outline" id="btnSaveCover">${IS_MOBILE ? "保存封面" : "下载封面"}</button>`);
    if (r.music && r.music.url) actions.push(`<button class="btn btn-outline" id="btnSaveMusic">${IS_MOBILE ? "保存音乐" : "下载背景音乐"}</button>`);
    if (images.length > 1) actions.push(`<button class="btn btn-outline" id="btnSaveGallery">下载全部图集</button>`);
    actions.push(`<button class="btn btn-ghost" id="btnCopyDirect">复制直链</button>`);
    actions.push(`<button class="btn btn-ghost" id="btnReParse">重新解析</button>`);

    $("resultContent").innerHTML = `
      <div class="result-card">
        <div class="result-top">
          <div class="result-badge"><span class="badge-dot" style="background:${color}"></span>${esc(PLATFORM_LABELS[p] || p)} · ${esc(r.type === "image" ? "图文" : "无水印视频")}</div>
          <div class="result-meta-right">
            <span>引擎：${esc(item.engine_name || "")}</span>
            <span>耗时：${item.elapsed || 0}s</span>
            ${r.duration ? `<span>时长：${Number(r.duration).toFixed(0)}s</span>` : ""}
          </div>
        </div>
        <div class="result-body">
          ${preview}
          <div class="result-info">
            ${r.notice ? `<div class="notice-box">${esc(r.notice)} <button class="btn btn-sm btn-ghost" id="noticeCfgBtn">去配置</button></div>` : ""}
            ${IS_MOBILE ? `<div class="mobile-tip">${IN_WORKBUDDY
              ? "当前在 <b>WorkBuddy 内置浏览器</b>中，禁止直接下载；请点右上角 <b>⋯</b> → <b>在浏览器打开</b>，或在就绪弹窗中复制下载链接到系统浏览器打开"
              : IS_WECHAT
              ? "微信内不能直接保存视频，请点右上角 <b>⋯</b> → <b>在浏览器打开</b>，再点「保存到手机」"
              : "点「保存到手机」后在弹窗中点下载；若提示「没有下载权限」，请点右上角 <b>⋯</b> → <b>在浏览器打开</b> 或复制下载链接"}</div>` : ""}
            <h3 class="result-title">${esc(title || "视频号作品信息")}</h3>
            ${r.desc && r.desc !== title ? `<p class="result-desc">${esc(r.desc)}</p>` : ""}
            <div class="kv-row">
              ${r.author ? `<span class="kv">作者：${esc(r.author)}</span>` : ""}
              ${sizeLabel ? `<span class="kv">大小：${esc(sizeLabel)}</span>` : ""}
              ${r.publish_time ? `<span class="kv">${esc(r.publish_time)}</span>` : ""}
              ${videos.length > 1 ? `<span class="kv">${videos.length} 条线路</span>` : ""}
            </div>
            ${variants}
            ${gallery}
            <div class="action-row">${actions.join("")}</div>
          </div>
        </div>
      </div>`;

    document.querySelectorAll(".variant").forEach((el) => {
      el.onclick = () => {
        selectedVideo = Number(el.dataset.i);
        renderResult(item);
      };
    });

    if ($("btnSaveVideo")) $("btnSaveVideo").onclick = (e) => {
      const opt = {
        url: v.url, platform: p, title, author: r.author,
        history_id: item.history_id, kind: "video", ext: "mp4"
      };
      IS_MOBILE ? saveToPhone(opt, e.currentTarget) : downloadMedia(opt);
    };
    if ($("btnSaveCover")) $("btnSaveCover").onclick = (e) => {
      const opt = { url: r.cover, platform: p, title, author: r.author, kind: "cover", ext: "jpg" };
      IS_MOBILE ? saveToPhone(opt, e.currentTarget) : downloadMedia(opt);
    };
    if ($("btnSaveMusic")) $("btnSaveMusic").onclick = (e) => {
      const opt = { url: r.music.url, platform: p, title, author: r.author, kind: "music", ext: "mp3" };
      IS_MOBILE ? saveToPhone(opt, e.currentTarget) : downloadMedia(opt);
    };
    if ($("btnSaveGallery")) $("btnSaveGallery").onclick = () => downloadImages({
      urls: images, platform: p, title, history_id: item.history_id
    });
    if ($("btnCopyDirect")) $("btnCopyDirect").onclick = () => {
      copyText(v ? v.url : (images[0] || r.cover || ""))
        .then(() => toast("无水印直链已复制", "success"))
        .catch(() => toast("复制失败，请手动复制", "error"));
    };
    if ($("btnReParse")) $("btnReParse").onclick = () => parseText(false);
    if ($("noticeCfgBtn")) $("noticeCfgBtn").onclick = () => openSettings("network");
    document.querySelectorAll(".gallery-item img").forEach((img) => {
      img.onclick = () => window.open(img.dataset.full, "_blank");
    });
  }

  function renderBatch(items) {
    $("emptyState").hidden = true;
    const html = items.map((x, idx) => {
      const r = x.result;
      const p = x.platform;
      const title = r ? (r.title || r.desc || "（无标题）") : "解析失败";
      const v = r && r.videos && r.videos[0];
      return `<div class="batch-item">
        <div class="batch-head">
          <div class="batch-title">#${idx + 1} ${esc(PLATFORM_LABELS[p] || p)} · ${esc(title)}</div>
          <span class="tag">${x.ok ? (r && r.type === "image" ? "图文" : "成功") : "失败"}</span>
        </div>
        <div class="batch-url">${esc(x.raw_url || "")}</div>
        ${x.ok ? `<div class="batch-actions">
          ${v ? `<button class="btn btn-sm btn-primary" data-act="save" data-i="${idx}">⬇ ${IS_MOBILE ? "保存到手机" : "保存到本地"}</button>` : ""}
          ${r && r.images && r.images.length ? `<button class="btn btn-sm btn-outline" data-act="gallery" data-i="${idx}">下载图集</button>` : ""}
          <button class="btn btn-sm btn-ghost" data-act="view" data-i="${idx}">查看预览</button>
        </div>` : `<div class="error-list">${(x.errors || []).slice(0, 2).map((e) => esc(e.engine + ": " + e.error)).join("") || esc(x.error || "未知错误")}</div>`}
      </div>`;
    }).join("");
    $("resultContent").innerHTML = `<div class="batch-list">${html}</div>`;
    document.querySelectorAll("[data-act]").forEach((btn) => {
      const item = items[Number(btn.dataset.i)];
      const r = item.result;
      if (btn.dataset.act === "save") btn.onclick = (e) => {
        const opt = {
          url: r.videos[0].url, platform: item.platform, title: r.title, author: r.author,
          history_id: item.history_id, kind: "video", ext: "mp4"
        };
        IS_MOBILE ? saveToPhone(opt, e.currentTarget) : downloadMedia(opt);
      };
      if (btn.dataset.act === "gallery") btn.onclick = () => downloadImages({
        urls: r.images, platform: item.platform, title: r.title, history_id: item.history_id
      });
      if (btn.dataset.act === "view") btn.onclick = () => {
        currentResult = item; selectedVideo = 0; renderResult(item);
        window.scrollTo({ top: 0, behavior: "smooth" });
      };
    });
  }

  // ---------------------------------------------------------------- 下载

  async function downloadMedia(opt) {
    try {
      const res = await api("/api/download", opt);
      if (!res.ok) { toast(res.error || "保存失败", "error"); return; }
      if (!opt.silent) toast(`已保存：${res.filename}（${res.size_label}）`, "success");
      loadHistory();
    } catch (e) {
      toast("保存失败：" + e.message, "error");
    }
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text);
    }
    // 局域网 http 下 navigator.clipboard 不可用，回退到 execCommand
    return new Promise((resolve, reject) => {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.style.cssText = "position:fixed;left:-9999px;top:0;opacity:0;";
      document.body.appendChild(ta);
      ta.select();
      try {
        document.execCommand("copy") ? resolve() : reject(new Error("copy failed"));
      } catch (e) { reject(e); }
      ta.remove();
    });
  }

  function showPhoneDownloadPanel(res) {
    let m = $("phoneDownloadModal");
    if (!m) {
      m = document.createElement("div");
      m.className = "modal mask";
      m.id = "phoneDownloadModal";
      m.hidden = true;
      m.innerHTML = `
        <div class="modal-panel phone-dl-panel">
          <div class="modal-head">
            <div class="modal-title">视频已就绪</div>
            <button class="btn btn-sm btn-ghost" id="btnClosePhoneDl" type="button">✕</button>
          </div>
          <div class="modal-body">
            <div class="pane-desc" id="phoneDlInfo"></div>
            <div class="phone-dl-actions">
              <a class="btn btn-primary full" id="phoneDlLink" href="#">⬇ 点此下载到手机</a>
              <button class="btn btn-outline full" id="btnCopyPhoneDl" type="button">📋 复制下载链接</button>
            </div>
            <div class="phone-dl-url" id="phoneDlUrl"></div>
            <div class="mobile-tip" id="phoneDlTip" style="margin-top:12px"></div>
          </div>
        </div>`;
      document.body.appendChild(m);
      $("btnClosePhoneDl").onclick = () => { m.hidden = true; };
      $("btnCopyPhoneDl").onclick = () => {
        const full = location.origin + $("phoneDlLink").getAttribute("href");
        copyText(full)
          .then(() => toast("下载链接已复制，粘贴到浏览器打开即可保存", "success"))
          .catch(() => toast("复制失败，请长按上方链接手动复制", "error"));
      };
      m.addEventListener("click", (e) => { if (e.target === m) m.hidden = true; });
    }
    $("phoneDlInfo").textContent = `${res.filename}（${res.size_label}）已处理完成`;
    $("phoneDlLink").setAttribute("href", res.download_url);
    $("phoneDlLink").setAttribute("download", res.filename);
    $("phoneDlUrl").textContent = location.origin + res.download_url;
    if (IN_WORKBUDDY) {
      $("btnCopyPhoneDl").className = "btn btn-primary full";
      $("btnCopyPhoneDl").textContent = "📋 复制下载链接（推荐）";
      $("phoneDlLink").className = "btn btn-outline full";
      $("phoneDlLink").textContent = "⬇ 直接下载（当前环境可能无权限）";
      $("phoneDlTip").innerHTML = "当前是在 <b>WorkBuddy 内置浏览器</b>中打开，它禁止直接下载文件，所以才会提示「没有下载权限」。<br>请点右上角 <b>⋯</b> → <b>在浏览器打开</b>，或点上方<b>复制下载链接</b>，粘贴到手机系统浏览器 / 下载器打开即可保存。链接 30 分钟内有效。";
    } else {
      $("btnCopyPhoneDl").className = "btn btn-outline full";
      $("btnCopyPhoneDl").textContent = "📋 复制下载链接";
      $("phoneDlLink").className = "btn btn-primary full";
      $("phoneDlLink").textContent = "⬇ 点此下载到手机";
      $("phoneDlTip").innerHTML = "若提示<b>「没有下载权限」</b>：请点右上角 <b>⋯</b> → <b>在浏览器打开</b> 后再点下载；或复制上方链接，粘贴到系统浏览器 / 下载器打开。下载链接 30 分钟内有效。";
    }
    m.hidden = false;
  }

  async function saveToPhone(opt, btn) {
    const old = btn ? btn.textContent : "";
    if (btn) { btn.disabled = true; btn.textContent = "准备文件…"; }
    try {
      const res = await api("/api/prepare_download", opt);
      if (!res.ok) { toast(res.error || "准备失败", "error"); return; }
      // 不自动触发下载：由用户手势点击面板按钮，避免 WebView 拦截并误报「已开始下载」
      showPhoneDownloadPanel(res);
      loadHistory();
    } catch (e) {
      toast("下载失败：" + e.message, "error");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = old; }
    }
  }

  async function downloadImages(opt) {
    if (IS_MOBILE) {
      opt.urls.forEach((u, i) => {
        setTimeout(() => {
          const a = document.createElement("a");
          a.href = proxyUrl(u, opt.platform, true, `image_${i + 1}.jpg`);
          a.download = `image_${i + 1}.jpg`;
          document.body.appendChild(a);
          a.click();
          a.remove();
        }, i * 250);
      });
      toast(`已触发 ${opt.urls.length} 张图片下载`, "success");
      return;
    }
    try {
      const res = await api("/api/download_images", opt);
      if (!res.ok) { toast(res.error || "图集保存失败", "error"); return; }
      toast(`已保存 ${res.count} 张图片到 ${res.folder}`, "success");
    } catch (e) {
      toast("图集保存失败：" + e.message, "error");
    }
  }

  async function openFolder(path) {
    const q = new URLSearchParams({ path: path || "" });
    const res = await api("/api/open_folder?" + q.toString());
    if (!res.ok) toast(res.error || "打开失败", "error");
  }

  // ---------------------------------------------------------------- 历史与配置

  async function loadHistory() {
    const res = await api("/api/history?limit=40");
    if (!res.ok) return;
    const items = res.items || [];
    if (!items.length) { $("historyList").innerHTML = '<div class="muted">暂无记录</div>'; return; }
    $("historyList").innerHTML = items.map((it) => `
      <div class="history-item" data-id="${it.id}">
        <div class="history-title">${esc(it.title || it.raw_url)}</div>
        <div class="history-sub">
          <span>${esc(PLATFORM_LABELS[it.platform] || it.platform)}${it.downloaded ? " · 已保存" : ""}</span>
          <span>${esc(it.created_at.slice(5))}</span>
        </div>
      </div>`).join("");
    document.querySelectorAll(".history-item").forEach((el) => {
      el.onclick = () => {
        const it = items.find((x) => String(x.id) === el.dataset.id);
        if (!it) return;
        currentResult = {
          ok: true, platform: it.platform, raw_url: it.raw_url,
          result: it.result || {}, engine_name: it.engine, elapsed: 0, history_id: it.id
        };
        selectedVideo = 0;
        renderResult(currentResult);
      };
    });
  }

  async function loadConfig() {
    const res = await api("/api/config");
    if (!res.ok) return;
    config = res.config;
    $("autoSaveSwitch").checked = !!config.auto_save_local;
    $("clipboardSwitch").checked = !!config.auto_clipboard;
    $("templateInput").value = config.filename_template || "";
    $("downloadDir").textContent = config.download_dir || "";
    const enabled = (config.engines || []).filter((e) => e.enabled !== false).length;
    $("engineSummary").textContent = `共 ${(config.engines || []).length} 个引擎，已启用 ${enabled} 个，按顺序故障转移`;
    $("engineList").innerHTML = (config.engines || []).filter((e) => e.enabled !== false).map((e) =>
      `<div class="engine-row"><span class="ename">${esc(e.name || e.id)}</span>
        <span class="engine-state" data-engine="${esc(e.id)}">待检测</span></div>`).join("");
    if (config.auto_clipboard) startClipboard();
  }

  async function checkEngines() {
    const btn = $("btnCheckEngines");
    btn.disabled = true; btn.textContent = "检测中…";
    try {
      const res = await api("/api/check_engines", {});
      const byId = {};
      (res.items || []).forEach((x) => { byId[x.id] = x; });
      document.querySelectorAll(".engine-state").forEach((el) => {
        const x = byId[el.dataset.engine];
        if (!x) return;
        el.className = "engine-state " + x.status;
        el.textContent = x.status === "ok" ? `${x.ms}ms` : (x.status === "local" ? "内置" : "不可用");
        el.title = x.error || "";
      });
      toast("引擎连通性检测完成", "success");
    } catch (e) { toast("检测失败：" + e.message, "error"); }
    finally { btn.disabled = false; btn.textContent = "检测"; }
  }

  // ---------------------------------------------------------------- 设置弹窗

  function openSettings(tab) {
    renderSettings();
    const target = tab || "engines";
    document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === target));
    document.querySelectorAll(".tab-pane").forEach((p) => { p.hidden = p.id !== "tab-" + target; });
    $("settingsModal").hidden = false;
  }
  function closeSettings() { $("settingsModal").hidden = true; }

  function renderSettings() {
    $("engineEditList").innerHTML = (config.engines || []).map((e, i) => `
      <div class="engine-edit-row" data-i="${i}">
        <input type="checkbox" class="e-enabled" ${e.enabled !== false ? "checked" : ""} />
        <input type="text" class="e-name" value="${esc(e.name || "")}" placeholder="引擎名称" />
        <input type="number" class="e-prio" value="${esc(e.priority != null ? e.priority : 50)}" min="1" max="999" />
        <button class="btn btn-sm btn-danger e-del" type="button">删除</button>
        <input type="text" class="e-platforms u" value="${esc((e.platforms || []).join(","))}" placeholder="适用平台：douyin,kuaishou,weixin,xiaohongshu 或 *" />
        <input type="text" class="e-url u" value="${esc(e.url || "")}" placeholder="接口地址模板（内置本地解析留空）" />
      </div>`).join("");
    document.querySelectorAll(".engine-edit-row .e-del").forEach((btn) => {
      btn.onclick = () => { btn.closest(".engine-edit-row").remove(); };
    });

    $("proxyInput").value = config.proxy || "";
    $("dirInput").value = config.download_dir || "";
    $("portInput").value = config.port || 8765;
    const labels = {
      douyin: "抖音", kuaishou: "快手", weixin: "视频号", xiaohongshu: "小红书",
      yuanbao: "腾讯元宝 Cookie（视频号无水印直链必需）"
    };
    $("cookieFields").innerHTML = `<div class="cookie-grid">` + Object.keys(labels).map((k) => `
      <div class="field"><label>${labels[k]}</label>
        <input type="text" class="cookie-input" data-p="${k}" value="${esc((config.cookies || {})[k] || "")}"
          placeholder="${k === "yuanbao" ? "hy_user=...; hy_token=...（建议闲置小号）" : "可选，仅遇风控时填写"}" />
      </div>`).join("") + `</div>`;
  }

  async function saveSettings() {
    const engines = [...document.querySelectorAll(".engine-edit-row")].map((row) => ({
      id: row.querySelector(".e-name").value.trim().toLowerCase().replace(/\s+/g, "_") || "custom_" + Math.random().toString(36).slice(2, 7),
      name: row.querySelector(".e-name").value.trim() || "自定义引擎",
      priority: Number(row.querySelector(".e-prio").value) || 50,
      platforms: row.querySelector(".e-platforms").value.split(",").map((x) => x.trim()).filter(Boolean),
      url: row.querySelector(".e-url").value.trim(),
      enabled: row.querySelector(".e-enabled").checked,
    }));
    const cookies = {};
    document.querySelectorAll(".cookie-input").forEach((el) => { cookies[el.dataset.p] = el.value.trim(); });
    const next = {
      engines, cookies,
      proxy: $("proxyInput").value.trim(),
      download_dir: $("dirInput").value.trim(),
      port: Number($("portInput").value) || 8765,
    };
    const res = await api("/api/config", { config: next });
    if (!res.ok) { toast(res.error || "保存失败", "error"); return; }
    await loadConfig();
    closeSettings();
    toast("设置已保存", "success");
  }

  // ---------------------------------------------------------------- 剪贴板监听

  function startClipboard() {
    if (clipTimer) return;
    lastClip = "";
    clipTimer = setInterval(async () => {
      try {
        const text = await navigator.clipboard.readText();
        if (!text || text === lastClip) return;
        lastClip = text;
        const urls = extractUrls(text);
        if (!urls.length) return;
        $("urlInput").value = text;
        updateDetected();
        if (config && config.auto_clipboard) parseText(false);
      } catch (e) {
        $("clipHint").textContent = "浏览器未授权读取剪贴板，请点击「读取当前剪贴板」授权";
      }
    }, 2000);
  }

  function stopClipboard() {
    if (clipTimer) { clearInterval(clipTimer); clipTimer = null; }
    $("clipHint").textContent = "开启后，在任意 App 复制链接即自动识别并解析";
  }

  // ---------------------------------------------------------------- 事件绑定

  $("urlInput").addEventListener("input", updateDetected);
  $("urlInput").addEventListener("paste", () => setTimeout(updateDetected, 50));
  $("btnParse").onclick = () => parseText(false);
  $("btnBatch").onclick = () => parseText(true);
  $("btnClear").onclick = () => {
    $("urlInput").value = "";
    updateDetected();
    currentResult = null;
    $("resultContent").innerHTML = "";
    $("emptyState").hidden = false;
  };
  $("btnSettings").onclick = openSettings;
  $("btnGotoSettings").onclick = openSettings;
  $("btnCloseSettings").onclick = closeSettings;
  $("btnCancelSettings").onclick = closeSettings;
  $("btnSaveSettings").onclick = saveSettings;
  $("btnCheckEngines").onclick = checkEngines;
  $("btnRefreshHistory").onclick = loadHistory;
  $("btnOpenDir").onclick = () => openFolder(config && config.download_dir);
  $("btnAddEngine").onclick = () => {
    const div = document.createElement("div");
    div.className = "engine-edit-row";
    div.innerHTML = `
      <input type="checkbox" class="e-enabled" checked />
      <input type="text" class="e-name" placeholder="新引擎名称" />
      <input type="number" class="e-prio" value="60" min="1" max="999" />
      <button class="btn btn-sm btn-danger e-del" type="button">删除</button>
      <input type="text" class="e-platforms u" value="*" placeholder="平台或 *" />
      <input type="text" class="e-url u" placeholder="https://your-api/parse?url={url}" />`;
    div.querySelector(".e-del").onclick = () => div.remove();
    $("engineEditList").appendChild(div);
  };

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.onclick = () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t === tab));
      document.querySelectorAll(".tab-pane").forEach((p) => { p.hidden = p.id !== "tab-" + tab.dataset.tab; });
    };
  });

  $("autoSaveSwitch").onchange = (e) => {
    api("/api/config", { config: { auto_save_local: e.target.checked } }).then(() => {
      config.auto_save_local = e.target.checked;
      toast(e.target.checked ? "已开启自动保存本地" : "已关闭自动保存本地");
    });
  };
  $("templateInput").onchange = (e) => {
    api("/api/config", { config: { filename_template: e.target.value.trim() } }).then(() => toast("命名模板已更新"));
  };
  $("clipboardSwitch").onchange = async (e) => {
    if (e.target.checked) {
      try {
        await navigator.clipboard.readText();
        await api("/api/config", { config: { auto_clipboard: true } });
        config.auto_clipboard = true;
        startClipboard();
        toast("剪贴板监听已开启", "success");
      } catch (err) {
        e.target.checked = false;
        toast("需要浏览器授权剪贴板读取权限，请点击「读取当前剪贴板」", "error");
      }
    } else {
      await api("/api/config", { config: { auto_clipboard: false } });
      config.auto_clipboard = false;
      stopClipboard();
      toast("剪贴板监听已关闭");
    }
  };
  $("btnReadClip").onclick = async () => {
    try {
      const text = await navigator.clipboard.readText();
      if (!text) { toast("剪贴板为空", "error"); return; }
      lastClip = text;
      $("urlInput").value = text;
      updateDetected();
      toast("已读取剪贴板内容", "success");
      if (config && config.auto_clipboard) parseText(false);
    } catch (e) {
      toast("无法读取剪贴板，请在地址栏左侧授权剪贴板权限", "error");
    }
  };

  // 启动
  api("/api/health").then((res) => {
    $("statusDot").className = "status-dot " + (res.ok ? "ok" : "bad");
    $("statusText").textContent = res.ok ? "本地服务运行中" : "服务异常";
  }).catch(() => {
    $("statusDot").className = "status-dot bad";
    $("statusText").textContent = "服务未连接";
  });
  loadConfig();
  loadHistory();
})();
