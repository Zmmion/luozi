/* 落子 Luozi — 长文本对话面板（v0.6）.
 *
 * 独立于 app.js 与实时语音会话：自己恢复历史、发送消息、解析流式 NDJSON。
 * 不依赖“开始实时监听”，也不改动 app.js 的任何状态。
 *
 * 后端契约：
 *   GET  /api/chat            -> { messages:[{role,content,ts?}], model, busy, max_tokens? }
 *   POST /api/chat            { text } -> application/x-ndjson，逐行：
 *        { type:"start", model? }
 *        { type:"delta", text }
 *        { type:"done", message:{role:"assistant",content,ts?}, history_len? }
 *        { type:"error", message }
 *   POST /api/chat/reset      -> { ok:true }
 *   POST /api/chat/insert     { text } -> { ok:true, message? } | { ok:false, error? }
 *
 * 安全：用户输入与模型输出一律用 textContent 写入 DOM，绝不拼接 HTML。
 * 所有网络失败 / 非 200 / 非流式 JSON 错误都会转成可读的中文提示。
 */
(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);

  const els = {
    panel: $("chatPanel"),
    model: $("chatModel"),
    status: $("chatStatus"),
    statusText: $("chatStatusText"),
    messages: $("chatMessages"),
    thread: $("chatThread"),
    empty: $("chatEmpty"),
    scrollBtn: $("chatScrollBtn"),
    notice: $("chatNotice"),
    noticeIcon: $("chatNoticeIcon"),
    noticeText: $("chatNoticeText"),
    noticeRetry: $("chatNoticeRetry"),
    noticeClose: $("chatNoticeClose"),
    form: $("chatForm"),
    input: $("chatInput"),
    count: $("chatCount"),
    sendBtn: $("chatSendBtn"),
    resetBtn: $("chatResetBtn"),
    stopBtn: $("chatStopBtn"),
    jumpBtn: $("chatJumpBtn"),
  };

  // 如果页面还是旧缓存（没有聊天面板），直接静默退出，绝不影响 app.js。
  if (!els.panel || !els.messages || !els.thread || !els.input || !els.form || !els.sendBtn) return;

  const ENDPOINTS = { chat: "/api/chat", reset: "/api/chat/reset", insert: "/api/chat/insert" };
  const STICK_THRESHOLD = 76;          // 距底部多少像素内视为“跟随最新内容”
  const SCROLL_BTN_THRESHOLD = 150;    // 离开底部多远时显示“回到底部”
  const INPUT_MIN_H = 78;
  const INPUT_MAX_H = 190;
  const RESET_ARM_MS = 4200;

  const state = {
    messages: [],          // [{ role, content, ts(ms)|null, streaming?, interrupted?, stopped?, empty?, emptyText? }]
    model: "",
    maxTokens: null,
    loading: true,         // 首次 GET /api/chat 进行中
    loadSeq: 0,
    loadError: false,
    busy: false,           // 本页 POST /api/chat 正在流式生成
    remoteBusy: false,     // 后端 busy=true（另一标签页 / 尚未收尾的请求）
    resetBusy: false,
    insertBusy: false,
    stopRequested: false,
    resetArmed: false,
    resetArmTimer: null,
    resetNoticeToken: 0,
    abort: null,
    current: null,         // 当前流式回复的上下文
    stick: true,           // 是否自动跟随到底部
    lastAutoTop: 0,        // 最近一次程序化滚动到的 scrollTop（区分“内容变长”与“用户向上滚”）
    lastClientH: 0,        // 上一次看到的可视高度（区分“提示条/窗口改变高度”与“用户向上滚”）
    pollTimer: null,
    pollFailures: 0,
    remoteNoticeToken: 0,
    noticeToken: 0,
    noticeTimer: null,
    noticeKind: "",
    statusMode: "loading",
  };

  // ------------------------------------------------------------------ helpers
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function prefersReducedMotion() {
    try { return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches); } catch (_) { return false; }
  }

  function pad2(n) { return n < 10 ? "0" + n : String(n); }

  /** 兼容秒 / 毫秒时间戳，统一成毫秒；非法值返回 null。 */
  function normalizeTs(value) {
    const n = typeof value === "number" ? value : (typeof value === "string" && value.trim() ? Number(value) : NaN);
    if (!Number.isFinite(n) || n <= 0) return null;
    if (n >= 1e11) return n;           // 毫秒（2001 年以后）
    if (n >= 1e8) return n * 1000;     // 秒
    return null;
  }

  function timeHM(ms) {
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "";
    const now = new Date();
    const sameDay = d.getFullYear() === now.getFullYear() && d.getMonth() === now.getMonth() && d.getDate() === now.getDate();
    const hm = pad2(d.getHours()) + ":" + pad2(d.getMinutes());
    return sameDay ? hm : (pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " + hm);
  }

  function fullTime(ms) {
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "";
    return d.getFullYear() + "-" + pad2(d.getMonth() + 1) + "-" + pad2(d.getDate()) + " " +
      pad2(d.getHours()) + ":" + pad2(d.getMinutes()) + ":" + pad2(d.getSeconds());
  }

  /** 去掉可能的 API Key / Bearer 片段，避免把密钥回显到页面提示里。 */
  function redact(text) {
    return String(text == null ? "" : text)
      .replace(/\bsk-[A-Za-z0-9_-]{6,}\b/g, "sk-***")
      .replace(/(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}/gi, "$1***");
  }

  function cleanDetail(value, max) {
    const limit = max || 240;
    let text = "";
    if (typeof value === "string") text = value;
    else if (value && typeof value === "object") {
      try { text = JSON.stringify(value); } catch (_) { text = ""; }
    } else if (value !== undefined && value !== null) text = String(value);
    text = redact(text).replace(/\s+/g, " ").trim();
    return text.length > limit ? text.slice(0, limit - 1) + "…" : text;
  }

  function extractErrorDetail(data, raw) {
    if (typeof data === "string") return cleanDetail(data);
    if (data && typeof data === "object") {
      const keys = ["error", "message", "detail", "msg", "error_message"];
      for (const key of keys) {
        const value = data[key];
        if (typeof value === "string" && value.trim()) return cleanDetail(value);
        if (value && typeof value === "object") {
          if (typeof value.message === "string" && value.message.trim()) return cleanDetail(value.message);
          return cleanDetail(value);
        }
      }
    }
    return cleanDetail(raw || "");
  }

  class ChatUiError extends Error {
    constructor(message, status) {
      super(message);
      this.name = "ChatUiError";
      this.httpStatus = Number(status) || 0;
    }
  }

  function httpErrorMessage(status, detail) {
    const d = cleanDetail(detail || "");
    let base;
    if (status === 401) base = "未配置有效的 API Key 或鉴权失败（401）。请检查 DASHSCOPE_API_KEY 后重启服务。";
    else if (status === 403) base = "无权访问长文本模型（403）。请检查 API Key 权限与模型开通情况。";
    else if (status === 404) base = "后端未提供该接口（404）。请确认服务版本已包含长文本对话功能。";
    else if (status === 409) base = "上一条回复仍在生成中（409），请稍候再试。";
    else if (status === 413) base = "提交的文本过长（413），请精简后重试。";
    else if (status === 422) base = "请求格式不被后端接受（422）。";
    else if (status === 429) base = "请求过于频繁或额度不足（429），请稍后重试。";
    else if (status >= 500) base = "后端服务暂时不可用（" + status + "），请稍后重试。";
    else base = "请求失败（HTTP " + status + "）。";
    return d ? base + " 后端信息：" + d : base;
  }

  function humanizeServerError(raw) {
    let m = cleanDetail(raw);
    if (!m) return "模型生成失败，请稍后重试。";
    const lower = m.toLowerCase();
    const has401 = /(^|\D)401(\D|$)/.test(m) || /unauthori[sz]ed|invalid[ _-]?api[ _-]?key|incorrect api key/.test(lower);
    if (has401) {
      const mentionsKey = /api[ _-]?key|密钥/i.test(m);
      const alreadyExplained = /未配置|无效|鉴权失败/.test(m);
      if (!mentionsKey || !alreadyExplained) return "未配置有效的 API Key 或鉴权失败（401）：" + m;
      return m;
    }
    const keyish = /api[ _-]?key|密钥|dashscope/.test(lower);
    if (keyish && /(未配置|缺少|为空|missing|not set|not configured|empty)/.test(lower) && !/未配置|缺少/.test(m)) {
      return "未配置有效的 API Key：" + m;
    }
    return m;
  }

  function describeError(err, fallback) {
    if (!err) return fallback || "发生未知错误，请稍后重试。";
    if (err.name === "ChatUiError") return err.message;
    if (err.code === "TIMEOUT" || err.name === "TimeoutError") {
      const s = err.timeoutMs ? Math.round(err.timeoutMs / 1000) + " 秒" : "限定时间";
      return "请求超时（" + s + "），后端可能未响应或正在启动，请稍后重试。";
    }
    if (err.name === "AbortError") return "请求已取消。";
    const msg = String(err.message || "");
    if (err.name === "TypeError" || /failed to fetch|networkerror|load failed|network|fetch/i.test(msg)) {
      return "无法连接后端服务（网络错误）。请确认落子服务仍在运行、页面地址与端口正确后重试。";
    }
    if (msg && msg !== "[object Object]") return cleanDetail(msg);
    return fallback || "发生未知错误，请稍后重试。";
  }

  async function readErrorResponse(res) {
    let raw = "";
    try { raw = await res.text(); } catch (_) { raw = ""; }
    let detail = "";
    if (raw) {
      try {
        const parsed = JSON.parse(raw);
        detail = extractErrorDetail(parsed, "");
      } catch (_) {
        const ct = String(res.headers.get("content-type") || "").toLowerCase();
        if (!ct.includes("html")) detail = cleanDetail(raw);
      }
    }
    return httpErrorMessage(res.status, detail);
  }

  /** fetch + 超时；超时会抛出带 code=TIMEOUT 的错误。 */
  async function requestWithTimeout(url, options, timeoutMs) {
    const controller = new AbortController();
    const limit = timeoutMs || 15000;
    let timedOut = false;
    const timer = setTimeout(() => {
      timedOut = true;
      try { controller.abort(); } catch (_) { /* ignore */ }
    }, limit);
    try {
      return await fetch(url, Object.assign({ cache: "no-store" }, options || {}, { signal: controller.signal }));
    } catch (err) {
      if (timedOut) {
        const e = new Error("timeout");
        e.code = "TIMEOUT";
        e.timeoutMs = limit;
        throw e;
      }
      throw err;
    } finally {
      clearTimeout(timer);
    }
  }

  // ----------------------------------------------------------- status & model
  function setModel(name) {
    if (typeof name === "string" && name.trim()) state.model = name.trim();
    const m = state.model;
    if (!els.model) return;
    els.model.textContent = m || "模型 —";
    els.model.title = m ? ("当前长文本模型：" + m) : "尚未获取到长文本模型名";
    els.model.classList.toggle("known", !!m);
  }

  function setStatus(mode, text) {
    state.statusMode = mode;
    if (!els.status) return;
    els.status.className = "chatStatus " + mode;
    if (els.statusText) els.statusText.textContent = text;
  }

  // -------------------------------------------------------------- message DOM
  function buildMessageEl(msg, index) {
    const isUser = msg.role === "user";
    const article = el("article", "chatMsg " + (isUser ? "user" : "assistant"));
    article.dataset.role = msg.role;
    article.dataset.index = String(index);

    const meta = el("div", "chatMsgMeta");
    meta.appendChild(el("span", "chatMsgRole", isUser ? "你" : "落子"));
    const timeEl = el("span", "chatMsgTime");
    meta.appendChild(timeEl);
    const badge = isUser ? null : el("span", "chatMsgBadge");
    if (badge) { badge.hidden = true; meta.appendChild(badge); }
    article.appendChild(meta);

    const body = el("div", "chatMsgBody");
    article.appendChild(body);

    let actions = null;
    let copyBtn = null;
    let insertBtn = null;
    if (!isUser) {
      actions = el("div", "chatMsgActions");
      copyBtn = el("button", "chatMsgBtn chatCopyBtn", "复制");
      copyBtn.type = "button";
      copyBtn.dataset.action = "copy";
      copyBtn.title = "复制这条回复的完整文本";
      copyBtn.setAttribute("aria-label", "复制这条回复");
      insertBtn = el("button", "chatMsgBtn chatInsertBtn", "插入当前窗口");
      insertBtn.type = "button";
      insertBtn.dataset.action = "insert";
      insertBtn.title = "把这条回复写入当前窗口（POST /api/chat/insert）";
      insertBtn.setAttribute("aria-label", "把这条回复插入当前窗口");
      actions.appendChild(copyBtn);
      actions.appendChild(insertBtn);
      article.appendChild(actions);
    }
    return { article, meta, body, timeEl, badge, actions, copyBtn, insertBtn };
  }

  function syncMessageEl(refs, msg) {
    const { article, body, timeEl, badge, actions } = refs;
    const streaming = !!msg.streaming;
    const thinking = streaming && !msg.content;
    article.classList.toggle("is-streaming", streaming);
    article.classList.toggle("is-thinking", thinking);
    article.classList.toggle("is-interrupted", !!msg.interrupted);
    article.classList.toggle("is-empty", !!msg.empty);

    if (msg.role === "user") body.textContent = msg.content || "";
    else if (msg.empty) body.textContent = msg.emptyText || "（模型未返回内容，请稍后重试）";
    else if (thinking) body.textContent = "思考中…";
    else body.textContent = msg.content || "";

    if (timeEl) {
      const t = msg.ts ? timeHM(msg.ts) : "";
      timeEl.textContent = t;
      timeEl.hidden = !t;
      timeEl.title = msg.ts ? fullTime(msg.ts) : "";
    }
    if (badge) {
      if (streaming && msg.content) {
        badge.hidden = false;
        badge.className = "chatMsgBadge writing";
        badge.textContent = "正在生成…";
      } else if (msg.interrupted) {
        badge.hidden = false;
        badge.className = "chatMsgBadge interrupted";
        badge.textContent = msg.stopped ? "已停止" : "已中断";
      } else {
        badge.hidden = true;
        badge.className = "chatMsgBadge";
        badge.textContent = "";
      }
    }
    if (actions) actions.hidden = !!msg.empty;
  }

  function appendMessageEl(msg, index) {
    const refs = buildMessageEl(msg, index);
    syncMessageEl(refs, msg);
    els.thread.appendChild(refs.article);
    els.empty.hidden = true;
    return refs;
  }

  function renderAllMessages() {
    els.thread.replaceChildren();
    state.messages.forEach((msg, i) => {
      const refs = buildMessageEl(msg, i);
      syncMessageEl(refs, msg);
      els.thread.appendChild(refs.article);
    });
    els.empty.hidden = state.messages.length > 0;
    updateControls();
  }

  // --------------------------------------------------------------- notice bar
  function hideNotice() {
    clearTimeout(state.noticeTimer);
    state.noticeTimer = null;
    state.noticeToken = 0;
    state.noticeKind = "";
    if (!els.notice) return;
    els.notice.hidden = true;
    if (els.noticeRetry) { els.noticeRetry.hidden = true; els.noticeRetry.onclick = null; }
  }

  /**
   * kind: "error" | "warning" | "success" | "info"
   * opts: { retry: fn, retryLabel: string, autoHide: ms }
   * 返回本条提示的 token（用于只隐藏属于自己的提示）。
   */
  function showNotice(kind, text, opts) {
    if (!els.notice) return 0;
    const options = opts || {};
    const token = ++state.noticeToken;
    state.noticeKind = kind;
    clearTimeout(state.noticeTimer);
    state.noticeTimer = null;
    els.notice.hidden = false;
    els.notice.className = "chatNotice " + kind;
    els.notice.setAttribute("role", kind === "error" || kind === "warning" ? "alert" : "status");
    if (els.noticeIcon) {
      els.noticeIcon.textContent = kind === "success" ? "✓" : kind === "info" ? "i" : "!";
    }
    if (els.noticeText) els.noticeText.textContent = text;
    if (els.noticeRetry) {
      if (typeof options.retry === "function") {
        els.noticeRetry.hidden = false;
        els.noticeRetry.textContent = options.retryLabel || "重试";
        els.noticeRetry.onclick = () => { if (state.noticeToken === token) options.retry(); };
      } else {
        els.noticeRetry.hidden = true;
        els.noticeRetry.onclick = null;
      }
    }
    if (options.autoHide) {
      state.noticeTimer = setTimeout(() => {
        if (state.noticeToken === token) hideNotice();
      }, options.autoHide);
    }
    if (state.stick) scrollToBottom();
    return token;
  }

  // ------------------------------------------------------------ input & buttons
  function controlsLocked() {
    return state.loading || state.busy || state.remoteBusy || state.resetBusy || state.insertBusy;
  }

  function updateControls() {
    const locked = controlsLocked();
    const hasText = els.input.value.trim().length > 0;

    if (els.sendBtn) {
      const sendDisabled = locked || !hasText;
      els.sendBtn.disabled = sendDisabled;
      els.sendBtn.classList.toggle("is-busy", state.busy || state.remoteBusy || state.insertBusy);
      els.sendBtn.textContent = state.busy ? "生成中…" : (state.remoteBusy ? "生成中…" : (state.loading ? "加载中…" : (state.insertBusy ? "插入中…" : "发送")));
      els.sendBtn.title = state.busy ? "正在生成回复，请稍候；可点击「停止生成」" : "";
    }

    const resetDisabled = state.loading || state.busy || state.remoteBusy || state.resetBusy || state.insertBusy;
    if (els.resetBtn) {
      if (resetDisabled && state.resetArmed) {
        clearResetArm();
        if (state.noticeToken && state.noticeToken === state.resetNoticeToken) hideNotice();
        state.resetNoticeToken = 0;
      }
      els.resetBtn.disabled = resetDisabled;
      els.resetBtn.classList.toggle("is-armed", state.resetArmed);
      els.resetBtn.textContent = state.resetBusy ? "清空中…" : (state.resetArmed ? "确认清空？" : "清空 / 新对话");
      els.resetBtn.title = state.resetArmed
        ? "再次点击确认清空全部对话记录（不可恢复）"
        : "清空当前对话并开始新对话";
    }

    if (els.stopBtn) {
      els.stopBtn.hidden = !state.busy;
      els.stopBtn.disabled = !state.busy || state.stopRequested;
      els.stopBtn.textContent = state.stopRequested ? "停止中…" : "停止生成";
    }

    if (els.thread) {
      for (const btn of els.thread.querySelectorAll(".chatMsgBtn")) {
        const msgEl = btn.closest(".chatMsg");
        const streaming = msgEl ? msgEl.classList.contains("is-streaming") : false;
        const empty = msgEl ? msgEl.classList.contains("is-empty") : false;
        if (btn.dataset.action === "insert") {
          btn.disabled = locked || streaming || empty || btn.dataset.busy === "1";
        } else if (btn.dataset.action === "copy") {
          btn.disabled = streaming || empty || btn.dataset.busy === "1";
        }
      }
    }

    if (els.jumpBtn) {
      const busyNow = state.busy || state.remoteBusy;
      els.jumpBtn.classList.toggle("is-busy", busyNow);
      els.jumpBtn.setAttribute("aria-busy", busyNow ? "true" : "false");
      els.jumpBtn.title = busyNow ? "长文本对话正在生成，点击查看" : "跳到长文本对话";
    }
  }

  function autoGrow() {
    const ta = els.input;
    if (!ta) return;
    ta.style.height = "auto";
    const h = Math.max(INPUT_MIN_H, Math.min(INPUT_MAX_H, ta.scrollHeight || INPUT_MIN_H));
    ta.style.height = h + "px";
    ta.style.overflowY = (ta.scrollHeight || 0) > INPUT_MAX_H ? "auto" : "hidden";
  }

  function updateInputUI() {
    const n = els.input.value.length;
    if (els.count) {
      els.count.textContent = (n ? n.toLocaleString("zh-CN") : "0") + " 字";
      els.count.classList.toggle("has-text", n > 0);
    }
    autoGrow();
    updateControls();
  }

  // ------------------------------------------------------------------ scrolling
  let scrollState = { raf: 0 };

  function nearBottom() {
    const m = els.messages;
    return m.scrollHeight - m.scrollTop - m.clientHeight <= STICK_THRESHOLD;
  }

  function updateScrollBtn() {
    if (!els.scrollBtn) return;
    const m = els.messages;
    const far = (m.scrollHeight - m.scrollTop - m.clientHeight) > SCROLL_BTN_THRESHOLD;
    const busy = state.busy || state.remoteBusy;
    const show = far && !state.loading;
    els.scrollBtn.hidden = !show;
    els.scrollBtn.classList.toggle("busy", show && busy);
    els.scrollBtn.textContent = show && busy ? "↓ 回到底部（生成中）" : "↓ 回到底部";
  }

  function scrollToBottom(force) {
    if (force) state.stick = true;
    if (scrollState.raf) return;
    scrollState.raf = requestAnimationFrame(() => {
      scrollState.raf = 0;
      if (state.stick) {
        els.messages.scrollTop = els.messages.scrollHeight;
        state.lastAutoTop = els.messages.scrollTop;
      }
      state.lastClientH = els.messages.clientHeight;
      updateScrollBtn();
    });
  }

  function onMessagesScroll() {
    const m = els.messages;
    const top = m.scrollTop;
    const height = m.clientHeight;
    // 提示条出现/消失、窗口缩放会改变可视高度并让 scrollTop 被浏览器夹紧；
    // 这不是用户想离开底部，不能因此取消自动跟随。
    const viewportGrew = height > state.lastClientH + 0.5;
    state.lastClientH = height;
    if (state.stick) {
      // 生成过程中内容变长会让“距底部”瞬间变大，但这并不是用户想离开底部。
      // 只有用户真的把滚动位置往回拉（scrollTop 小于上次自动滚到的位置）才取消跟随。
      if (top + 2 < state.lastAutoTop && !(viewportGrew && nearBottom())) state.stick = false;
      else scrollToBottom();
    } else if (nearBottom()) {
      state.stick = true;
      scrollToBottom();
    }
    updateScrollBtn();
  }

  // ------------------------------------------------------------------ notice/arm
  function clearResetArm() {
    state.resetArmed = false;
    clearTimeout(state.resetArmTimer);
    state.resetArmTimer = null;
  }

  function hideResetNoticeIfOwned() {
    if (state.noticeToken && state.noticeToken === state.resetNoticeToken) hideNotice();
    state.resetNoticeToken = 0;
  }

  function armReset() {
    if (controlsLocked()) return;
    state.resetArmed = true;
    clearTimeout(state.resetArmTimer);
    state.resetArmTimer = setTimeout(() => {
      if (!state.resetArmed) return;
      clearResetArm();
      hideResetNoticeIfOwned();
      updateControls();
    }, RESET_ARM_MS);
    updateControls();
    state.resetNoticeToken = showNotice("info", "再次点击「确认清空？」将清空全部对话记录，且不可恢复。", { autoHide: RESET_ARM_MS });
  }

  function disarmReset(options) {
    const keepNotice = !!(options && options.keepNotice);
    const wasArmed = state.resetArmed;
    clearResetArm();
    if (wasArmed && !keepNotice) hideResetNoticeIfOwned();
    state.resetNoticeToken = 0;
    if (wasArmed) updateControls();
  }

  // ------------------------------------------------------------------ rendering
  function normalizeMessages(list) {
    if (!Array.isArray(list)) return [];
    const out = [];
    for (const raw of list) {
      if (!raw || typeof raw !== "object") continue;
      const role = raw.role === "user" || raw.role === "assistant" ? raw.role : null;
      if (!role) continue;
      const content = typeof raw.content === "string" ? raw.content : "";
      if (!content.trim()) continue;
      out.push({ role, content, ts: normalizeTs(raw.ts) });
    }
    return out;
  }

  // ------------------------------------------------------------------ history
  async function loadHistory() {
    const seq = ++state.loadSeq;
    state.loading = true;
    state.loadError = false;
    setStatus("loading", "读取对话…");
    updateControls();
    try {
      const res = await requestWithTimeout(ENDPOINTS.chat, { method: "GET", headers: { "Accept": "application/json" } }, 12000);
      if (seq !== state.loadSeq) return false;
      if (!res.ok) throw new ChatUiError(await readErrorResponse(res), res.status);
      let data;
      try { data = await res.json(); } catch (_) { throw new ChatUiError("后端返回的历史数据不是合法 JSON，请检查 /api/chat 的实现。", res.status); }
      if (seq !== state.loadSeq) return false;
      if (!data || typeof data !== "object" || Array.isArray(data)) {
        throw new ChatUiError("后端返回的历史数据格式不正确（应为包含 messages 的对象）。", res.status);
      }
      if (state.busy || state.current) {
        // 慢的历史请求晚到：不要覆盖正在进行的流式对话。
        state.loading = false;
        updateControls();
        return false;
      }
      state.messages = normalizeMessages(data.messages);
      state.loading = false;
      if (typeof data.model === "string" && data.model.trim()) setModel(data.model);
      if (typeof data.max_tokens === "number" && Number.isFinite(data.max_tokens)) state.maxTokens = data.max_tokens;
      state.remoteBusy = !!data.busy;
      state.stick = true;
      renderAllMessages();
      if (state.remoteBusy) {
        state.pollFailures = 0;
        setStatus("generating", "生成中…");
        state.remoteNoticeToken = showNotice("info", "后端仍在生成上一条回复，完成后会自动刷新对话。");
        scheduleBusyPoll();
      } else {
        state.remoteNoticeToken = 0;
        setStatus("ready", "就绪");
        hideNotice();
      }
      scrollToBottom(true);
      updateControls();
      return true;
    } catch (err) {
      if (seq !== state.loadSeq) return false;
      state.loading = false;
      state.loadError = true;
      setStatus("error", "历史未加载");
      showNotice("error", "无法恢复历史对话：" + describeError(err), { retry: () => loadHistory(), retryLabel: "重试加载" });
      updateControls();
      return false;
    }
  }

  // ------------------------------------------------------- remote busy polling
  function scheduleBusyPoll() {
    clearTimeout(state.pollTimer);
    state.pollTimer = setTimeout(pollBusyState, 2200);
  }

  async function pollBusyState() {
    state.pollTimer = null;
    if (!state.remoteBusy || state.busy || state.loading || state.current) return;
    try {
      const res = await requestWithTimeout(ENDPOINTS.chat, { method: "GET", headers: { "Accept": "application/json" } }, 10000);
      if (!state.remoteBusy || state.busy) return;
      if (!res.ok) throw new ChatUiError(await readErrorResponse(res), res.status);
      let data;
      try { data = await res.json(); } catch (_) { throw new ChatUiError("后端返回了无法解析的状态数据。", res.status); }
      if (!data || typeof data !== "object" || Array.isArray(data)) throw new ChatUiError("后端返回了无法识别的状态数据。", res.status);
      if (!state.remoteBusy || state.busy) return;
      if (Array.isArray(data.messages) && !state.current) {
        state.messages = normalizeMessages(data.messages);
        renderAllMessages();
        if (state.stick) scrollToBottom(true);
      }
      if (typeof data.model === "string" && data.model.trim()) setModel(data.model);
      if (typeof data.max_tokens === "number" && Number.isFinite(data.max_tokens)) state.maxTokens = data.max_tokens;
      state.pollFailures = 0;
      state.remoteBusy = !!data.busy;
      if (state.remoteBusy) {
        setStatus("generating", "生成中…");
        updateControls();
        scheduleBusyPoll();
      } else {
        setStatus("ready", "就绪");
        if (state.noticeToken && state.noticeToken === state.remoteNoticeToken) hideNotice();
        state.remoteNoticeToken = 0;
        scrollToBottom();
        updateControls();
      }
    } catch (err) {
      if (!state.remoteBusy || state.busy) return;
      state.pollFailures += 1;
      if (state.pollFailures >= 3) {
        state.remoteBusy = false;
        setStatus("error", "状态未知");
        showNotice("error", "无法获取后端生成状态：" + describeError(err), {
          retry: () => {
            state.remoteBusy = true;
            state.pollFailures = 0;
            setStatus("generating", "生成中…");
            updateControls();
            scheduleBusyPoll();
          },
          retryLabel: "重试查询",
        });
        updateControls();
      } else {
        scheduleBusyPoll();
      }
    }
  }

  function beginRemoteBusy(message) {
    state.remoteBusy = true;
    state.pollFailures = 0;
    setStatus("generating", "生成中…");
    state.remoteNoticeToken = showNotice("info", message || "上一条回复仍在生成中，完成后会自动刷新对话。");
    updateControls();
    scheduleBusyPoll();
  }

  // ------------------------------------------------------------- NDJSON parser
  /**
   * 逐块读取 res.body，跨 chunk 保留行缓冲；兼容 \r\n、最后一行没有换行、
   * 非流式 JSON（Content-Type: application/json）与极端环境下的 res.text() 回退。
   */
  async function consumeNdjson(res, processEvent) {
    const handleLine = (rawLine) => {
      let text = String(rawLine == null ? "" : rawLine).replace(/\r$/, "").trim();
      if (!text) return;
      // 防御性兼容 SSE 风格的 "data:" 前缀与 [DONE]；标准 NDJSON 行以 { 开头，不受影响。
      if (text.slice(0, 5) === "data:") text = text.slice(5).trim();
      if (!text || text === "[DONE]") return;
      let event;
      try { event = JSON.parse(text); } catch (_) { return; } // 忽略心跳 / 无法解析的残行，避免整段回答丢失
      if (event && typeof event === "object") processEvent(event);
    };

    if (!res.body || typeof res.body.getReader !== "function" || typeof TextDecoder === "undefined") {
      const all = await res.text();
      all.split(/\r?\n/).forEach(handleLine);
      return;
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    try {
      while (true) {
        const step = await reader.read();
        if (step.done) break;
        buffer += decoder.decode(step.value || new Uint8Array(0), { stream: true });
        let nl = buffer.indexOf("\n");
        while (nl >= 0) {
          handleLine(buffer.slice(0, nl));
          buffer = buffer.slice(nl + 1);
          nl = buffer.indexOf("\n");
        }
      }
      buffer += decoder.decode();
      if (buffer.trim()) handleLine(buffer); // 最后一行可能没有换行符
    } finally {
      try { reader.releaseLock(); } catch (_) { /* ignore */ }
    }
  }

  // ---------------------------------------------------------- stream event logic
  function handleStreamEvent(raw, ctx) {
    if (!raw || typeof raw !== "object") return;
    const type = typeof raw.type === "string" ? raw.type : "";
    const isCurrent = state.current === ctx;

    if (type === "start") {
      if (typeof raw.model === "string" && raw.model.trim()) setModel(raw.model);
      if (!ctx.started) {
        ctx.started = true;
        const ts = normalizeTs(raw.ts);
        if (ts) ctx.assistantMsg.ts = ts;
        if (isCurrent) setStatus("generating", "正在生成…");
      }
      return;
    }

    if (type === "delta") {
      let piece = "";
      if (typeof raw.text === "string") piece = raw.text;
      else if (typeof raw.content === "string") piece = raw.content;
      if (!piece) return;
      ctx.started = true;
      ctx.content += piece;
      ctx.assistantMsg.content = ctx.content;
      if (isCurrent) {
        syncMessageEl(ctx.aRefs, ctx.assistantMsg);
        setStatus("generating", "正在生成… " + ctx.content.length.toLocaleString("zh-CN") + " 字");
        if (state.stick) scrollToBottom();
      }
      return;
    }

    if (type === "done") {
      ctx.doneSeen = true;
      if (typeof raw.model === "string" && raw.model.trim()) setModel(raw.model);
      const finalMsg = raw.message && typeof raw.message === "object" ? raw.message : null;
      if (finalMsg && typeof finalMsg.content === "string" && finalMsg.content.length > 0) {
        // 以 done.message.content 为准；若后端漏传/为空则保留已流式收到的内容。
        ctx.content = finalMsg.content;
      }
      ctx.assistantMsg.content = ctx.content;
      if (finalMsg && finalMsg.ts !== undefined) {
        const ts = normalizeTs(finalMsg.ts);
        if (ts) ctx.assistantMsg.ts = ts;
      }
      if (typeof raw.history_len === "number") ctx.historyLen = raw.history_len;
      return;
    }

    if (type === "error") {
      ctx.errorSeen = true;
      ctx.errorMessage = humanizeServerError(raw.message !== undefined ? raw.message : (raw.error !== undefined ? raw.error : raw.detail));
      return;
    }
    // 未知事件类型：忽略，保证前向兼容。
  }

  // -------------------------------------------------------------- clipboard/copy
  async function copyText(text) {
    try {
      if (window.isSecureContext && navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
        await navigator.clipboard.writeText(text);
        return true;
      }
    } catch (_) { /* 回退到 execCommand */ }
    try {
      const ta = document.createElement("textarea");
      ta.value = text;
      ta.setAttribute("readonly", "");
      ta.setAttribute("aria-hidden", "true");
      ta.style.position = "fixed";
      ta.style.left = "-9999px";
      ta.style.top = "0";
      ta.style.opacity = "0";
      document.body.appendChild(ta);
      try { ta.focus({ preventScroll: true }); } catch (_) { ta.focus(); }
      ta.select();
      try { ta.setSelectionRange(0, text.length); } catch (_) { /* ignore */ }
      let ok = false;
      try { ok = document.execCommand("copy"); } catch (_) { ok = false; }
      ta.remove();
      return !!ok;
    } catch (_) {
      return false;
    }
  }

  function flashButton(btn, text, cls, revertMs, revertText) {
    if (!btn) return;
    clearTimeout(btn._chatFlashTimer);
    btn.classList.remove("is-ok", "is-fail");
    if (cls) btn.classList.add(cls);
    btn.textContent = text;
    btn._chatFlashTimer = setTimeout(() => {
      if (!btn.isConnected) return;
      btn.classList.remove("is-ok", "is-fail");
      btn.textContent = revertText;
      updateControls();
    }, revertMs || 1800);
  }

  async function handleCopy(msg, btn) {
    if (!msg || !msg.content || !btn || btn.dataset.busy === "1") return;
    btn.dataset.busy = "1";
    btn.textContent = "复制中…";
    updateControls();
    let ok = false;
    try { ok = await copyText(msg.content); } catch (_) { ok = false; }
    delete btn.dataset.busy;
    if (ok) {
      flashButton(btn, "已复制 ✓", "is-ok", 1900, "复制");
      showNotice("success", "已复制 " + msg.content.length.toLocaleString("zh-CN") + " 字到剪贴板。", { autoHide: 2400 });
    } else {
      flashButton(btn, "复制失败", "is-fail", 2200, "复制");
      showNotice("error", "复制失败。请手动选中回复文本后按 Ctrl+C，或检查浏览器剪贴板权限。", {
        retry: () => handleCopy(msg, btn),
        retryLabel: "重试复制",
      });
    }
    updateControls();
  }

  // ------------------------------------------------------------- insert to window
  async function handleInsert(msg, btn) {
    if (!msg || !msg.content || !btn) return;
    if (btn.dataset.busy === "1" || state.insertBusy || controlsLocked()) return;
    const article = btn.closest(".chatMsg");
    if (article && article.classList.contains("is-streaming")) return;

    state.insertBusy = true;
    btn.dataset.busy = "1";
    btn.textContent = "插入中…";
    updateControls();
    try {
      const res = await requestWithTimeout(ENDPOINTS.insert, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: JSON.stringify({ text: msg.content }),
      }, 60000);
      if (!res.ok) throw new ChatUiError(await readErrorResponse(res), res.status);
      let data = null;
      let parseOk = false;
      try { data = await res.json(); parseOk = true; } catch (_) { parseOk = false; }
      if (parseOk && data && typeof data === "object") {
        const failed = data.ok === false || (data.ok !== true && !!data.error);
        if (failed) {
          throw new ChatUiError("插入失败：" + (extractErrorDetail(data, "") || "后端未说明原因。"), res.status);
        }
      }
      const detail = parseOk && data && typeof data === "object" ? cleanDetail(data.message || data.msg || "", 160) : "";
      delete btn.dataset.busy;
      flashButton(btn, "已插入 ✓", "is-ok", 2200, "插入当前窗口");
      showNotice("success", detail || ("已插入当前窗口（" + msg.content.length.toLocaleString("zh-CN") + " 字）。"), { autoHide: 3200 });
    } catch (err) {
      delete btn.dataset.busy;
      flashButton(btn, "插入失败", "is-fail", 2400, "插入当前窗口");
      const message = err && err.name === "ChatUiError" ? err.message : describeError(err);
      showNotice("error", "插入当前窗口失败：" + message, {
        retry: () => handleInsert(msg, btn),
        retryLabel: "重试插入",
      });
    } finally {
      state.insertBusy = false;
      updateControls();
    }
  }

  // -------------------------------------------------------------- reset (2-step)
  async function doReset() {
    if (controlsLocked() || state.busy) return;
    state.resetBusy = true;
    state.remoteBusy = false;
    clearTimeout(state.pollTimer);
    state.pollTimer = null;
    state.remoteNoticeToken = 0;
    setStatus("loading", "正在清空…");
    updateControls();
    try {
      const res = await requestWithTimeout(ENDPOINTS.reset, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/json" },
        body: "{}",
      }, 20000);
      if (!res.ok) throw new ChatUiError(await readErrorResponse(res), res.status);
      let data = null;
      let parseOk = false;
      try { data = await res.json(); parseOk = true; } catch (_) { parseOk = false; }
      if (parseOk && data && typeof data === "object" && data.ok === false) {
        throw new ChatUiError("清空失败：" + (extractErrorDetail(data, "") || "后端未说明原因。"), res.status);
      }
      state.messages = [];
      state.historyLen = 0;
      renderAllMessages();
      hideNotice();
      setStatus("ready", "就绪");
      showNotice("success", "已清空全部对话记录，可以开始新对话了。", { autoHide: 2800 });
      scrollToBottom(true);
      try { els.input.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
    } catch (err) {
      setStatus("error", "清空失败");
      showNotice("error", "清空对话失败：" + (err && err.name === "ChatUiError" ? err.message : describeError(err)), {
        retry: () => doReset(),
        retryLabel: "重试清空",
      });
    } finally {
      state.resetBusy = false;
      updateControls();
    }
  }

  function onResetClick() {
    if (controlsLocked() || state.busy) return;
    if (state.resetArmed) {
      clearResetArm();
      hideResetNoticeIfOwned();
      state.resetNoticeToken = 0;
      updateControls();
      doReset();
      return;
    }
    armReset();
  }

  // ------------------------------------------------------------------- sending
  function restoreComposerText(text) {
    if (els.input.value.trim()) return false;
    els.input.value = text;
    updateInputUI();
    return true;
  }

  function removeAssistantBubble(msg) {
    const i = state.messages.indexOf(msg);
    if (i >= 0) state.messages.splice(i, 1);
    renderAllMessages();
  }

  function finalizeSend(ctx, outcome, errorMessage, httpStatus) {
    const msg = ctx.assistantMsg;
    state.busy = false;
    state.stopRequested = false;
    state.abort = null;
    state.current = null;

    const rollback = () => {
      state.messages = state.messages.filter((m) => m !== msg && m !== ctx.userMsg);
      renderAllMessages();
      return restoreComposerText(ctx.text);
    };

    if (outcome === "done") {
      msg.streaming = false;
      msg.interrupted = false;
      msg.empty = false;
      msg.content = ctx.content;
      syncMessageEl(ctx.aRefs, msg);
      setStatus("ready", "就绪");
      scrollToBottom();
    } else if (outcome === "empty") {
      msg.streaming = false;
      msg.interrupted = false;
      msg.empty = true;
      msg.content = "";
      msg.emptyText = ctx.doneSeen ? "（模型未返回内容，请稍后重试）" : "（连接结束，但没有收到任何回复）";
      syncMessageEl(ctx.aRefs, msg);
      setStatus("error", "空回复");
      showNotice("error", ctx.doneSeen ? "模型返回了空内容，请稍后重试。" : "连接已结束，但没有收到任何回复，请稍后重试。");
      scrollToBottom();
    } else if (outcome === "server-error") {
      msg.streaming = false;
      msg.stopped = false;
      if (ctx.content) {
        msg.interrupted = true;
        msg.empty = false;
        msg.content = ctx.content;
      } else {
        msg.interrupted = false;
        msg.empty = true;
        msg.content = "";
        msg.emptyText = "（生成失败，未收到回复）";
      }
      syncMessageEl(ctx.aRefs, msg);
      setStatus("error", "生成失败");
      showNotice("error", "生成失败：" + (errorMessage || "模型返回了错误，请稍后重试。"));
      scrollToBottom();
    } else if (outcome === "interrupted") {
      msg.streaming = false;
      msg.stopped = false;
      msg.interrupted = true;
      msg.empty = false;
      msg.content = ctx.content;
      syncMessageEl(ctx.aRefs, msg);
      setStatus("error", "回答不完整");
      showNotice("warning", "连接提前结束，当前回答可能不完整（已保留已生成的内容，可复制后重试）。");
      scrollToBottom();
    } else if (outcome === "network-mid") {
      msg.streaming = false;
      msg.stopped = false;
      if (ctx.content) {
        msg.interrupted = true;
        msg.empty = false;
        msg.content = ctx.content;
        syncMessageEl(ctx.aRefs, msg);
        setStatus("error", "连接中断");
        showNotice("error", "连接中断：" + (errorMessage || "网络异常") + " 已保留已生成的内容，可复制后重试。");
      } else {
        msg.interrupted = false;
        msg.empty = true;
        msg.content = "";
        msg.emptyText = "（连接中断，未收到回复）";
        syncMessageEl(ctx.aRefs, msg);
        setStatus("error", "连接中断");
        showNotice("error", "连接中断：" + (errorMessage || "网络异常"));
      }
      scrollToBottom();
    } else if (outcome === "stopped" || outcome === "aborted") {
      if (ctx.content) {
        msg.streaming = false;
        msg.interrupted = true;
        msg.stopped = true;
        msg.empty = false;
        msg.content = ctx.content;
        syncMessageEl(ctx.aRefs, msg);
        setStatus("ready", "就绪");
        showNotice("info", "已停止生成，已保留输出内容（" + ctx.content.length.toLocaleString("zh-CN") + " 字），可复制或插入。", { autoHide: 3600 });
        scrollToBottom();
      } else {
        removeAssistantBubble(msg);
        setStatus("ready", "就绪");
        showNotice("info", "已停止生成。", { autoHide: 2600 });
        scrollToBottom();
      }
    } else if (outcome === "busy") {
      const restored = rollback();
      beginRemoteBusy("上一条回复仍在生成中，完成后会自动刷新对话。" + (restored ? " 你刚才输入的内容已恢复到输入框，可稍后重试。" : ""));
      scrollToBottom();
    } else {
      // http-error / network-error / bad-response：请求没有产生可用的流，回滚乐观消息并还原输入。
      const restored = rollback();
      setStatus("error", "发送失败");
      const base = errorMessage || (httpStatus ? httpErrorMessage(httpStatus, "") : "发送失败，请稍后重试。");
      const hint = restored ? "（输入内容已保留，可修改后重试）" : "（输入框里已有新的草稿，未覆盖；请手动恢复刚才的内容）";
      const opts = restored ? { retry: () => sendMessage(), retryLabel: "重试发送" } : {};
      showNotice("error", base + hint, opts);
      scrollToBottom();
    }

    updateControls();
    updateScrollBtn();
  }

  async function sendMessage() {
    if (controlsLocked() || state.busy) return;
    const text = els.input.value;
    if (!text.trim()) return;

    clearResetArm();
    state.resetNoticeToken = 0;
    hideNotice();
    state.loadError = false;

    // 乐观地先显示“你”的消息与“思考中…”占位；失败时再回滚并把文本放回输入框。
    const userMsg = { role: "user", content: text, ts: Date.now() };
    state.messages.push(userMsg);
    appendMessageEl(userMsg, state.messages.length - 1);
    const assistantMsg = { role: "assistant", content: "", ts: Date.now(), streaming: true };
    state.messages.push(assistantMsg);
    const assistantIndex = state.messages.length - 1;
    const aRefs = appendMessageEl(assistantMsg, assistantIndex);
    const ctx = {
      text,
      userMsg,
      assistantMsg,
      assistantIndex,
      aRefs,
      content: "",
      started: false,
      doneSeen: false,
      errorSeen: false,
      errorMessage: "",
      historyLen: null,
    };

    state.current = ctx;
    state.busy = true;
    state.stopRequested = false;
    state.stick = true;
    els.input.value = "";
    updateInputUI();
    updateControls();
    setStatus("generating", "思考中…");
    scrollToBottom(true);

    const controller = new AbortController();
    state.abort = controller;
    let outcome = "done";
    let errorMessage = "";
    let httpStatus = 0;

    try {
      const res = await fetch(ENDPOINTS.chat, {
        method: "POST",
        headers: { "Content-Type": "application/json", "Accept": "application/x-ndjson, application/json" },
        body: JSON.stringify({ text }),
        signal: controller.signal,
        cache: "no-store",
      });
      if (!res.ok) {
        httpStatus = res.status;
        throw new ChatUiError(await readErrorResponse(res), res.status);
      }

      const contentType = String(res.headers.get("content-type") || "").toLowerCase();
      const isNdjson = contentType.includes("ndjson");
      const isJson = contentType.includes("json") && !isNdjson;
      const processEvent = (rawEvent) => handleStreamEvent(rawEvent, ctx);

      if (isJson) {
        // 非流式 JSON：可能是单个事件、事件数组，或 {ok:false,error} 形式的错误。
        // 也容忍“Content-Type 标成 JSON、正文其实是 NDJSON”的后端实现。
        const bodyText = await res.text();
        let data = null;
        let parsedWhole = true;
        try {
          data = JSON.parse(bodyText);
        } catch (_) {
          parsedWhole = false;
        }
        if (!parsedWhole) {
          let parsedAny = false;
          for (const line of bodyText.split(/\r?\n/)) {
            const trimmed = line.replace(/\r$/, "").trim();
            if (!trimmed) continue;
            try {
              const ev = JSON.parse(trimmed);
              if (ev && typeof ev === "object") { processEvent(ev); parsedAny = true; }
            } catch (_) { /* 忽略非 JSON 行 */ }
          }
          if (!parsedAny) throw new ChatUiError("后端返回了无法解析的 JSON 响应，请稍后重试。", res.status);
        } else if (Array.isArray(data)) {
          for (const item of data) processEvent(item);
        } else if (data && typeof data === "object") {
          if (typeof data.type === "string") {
            processEvent(data);
          } else if (data.message && typeof data.message === "object" && typeof data.message.content === "string") {
            processEvent(Object.assign({}, data, { type: "done" }));
          } else if (data.ok === false || data.error || typeof data.message === "string") {
            throw new ChatUiError(humanizeServerError(extractErrorDetail(data, bodyText)), res.status);
          } else {
            throw new ChatUiError("后端返回了非预期的 JSON 响应（既不是流式事件，也不是有效回复）。", res.status);
          }
        } else {
          throw new ChatUiError("后端返回了非预期的 JSON 响应。", res.status);
        }
      } else {
        await consumeNdjson(res, processEvent);
      }

      if (ctx.errorSeen) {
        outcome = "server-error";
        errorMessage = ctx.errorMessage;
      } else if (ctx.doneSeen) {
        outcome = ctx.content ? "done" : "empty";
      } else if (ctx.content) {
        outcome = "interrupted";
        errorMessage = "连接提前结束。";
      } else {
        outcome = "empty";
        errorMessage = "连接已结束，但没有收到任何回复。";
      }
    } catch (err) {
      if (err && err.name === "AbortError") {
        outcome = state.stopRequested ? "stopped" : "aborted";
      } else if (err && err.name === "ChatUiError") {
        errorMessage = err.message;
        httpStatus = err.httpStatus || httpStatus;
        if (httpStatus === 409) outcome = "busy";
        else outcome = "bad-response";
      } else {
        errorMessage = describeError(err);
        outcome = ctx.content ? "network-mid" : "network-error";
      }
    }

    finalizeSend(ctx, outcome, errorMessage, httpStatus);
  }

  function stopGeneration() {
    if (!state.busy || state.stopRequested) return;
    state.stopRequested = true;
    setStatus("generating", "正在停止…");
    updateControls();
    if (state.abort) {
      try { state.abort.abort(); } catch (_) { /* ignore */ }
    }
  }

  // -------------------------------------------------------------------- events
  function jumpToChat() {
    try {
      els.panel.scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "start" });
    } catch (_) {
      try { els.panel.scrollIntoView(); } catch (__) { /* ignore */ }
    }
    try { els.input.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
  }

  function onThreadClick(event) {
    const target = event.target;
    if (!target || typeof target.closest !== "function") return;
    const btn = target.closest("button[data-action]");
    if (!btn || btn.disabled || !els.thread.contains(btn)) return;
    const article = btn.closest(".chatMsg");
    if (!article) return;
    const index = Number(article.dataset.index);
    const msg = state.messages[index];
    if (!msg || msg.role !== "assistant") return;
    if (btn.dataset.action === "copy") handleCopy(msg, btn);
    else if (btn.dataset.action === "insert") handleInsert(msg, btn);
  }

  function onEmptyClick(event) {
    const target = event.target;
    if (!target || typeof target.closest !== "function") return;
    const btn = target.closest("[data-sample]");
    if (!btn) return;
    const sample = btn.getAttribute("data-sample") || "";
    if (!sample) return;
    els.input.value = sample;
    updateInputUI();
    try { els.input.focus({ preventScroll: true }); } catch (_) { /* ignore */ }
    try {
      els.input.setSelectionRange(sample.length, sample.length);
      els.input.scrollTop = els.input.scrollHeight;
    } catch (_) { /* ignore */ }
  }

  function bindEvents() {
    els.form.addEventListener("submit", (e) => {
      e.preventDefault();
      sendMessage();
    });

    els.input.addEventListener("input", updateInputUI);
    els.input.addEventListener("keydown", (e) => {
      if (e.key !== "Enter") return;
      if (e.isComposing || e.keyCode === 229) return; // 输入法组词中不发送
      if (!(e.ctrlKey || e.metaKey)) return;
      e.preventDefault();
      if (e.repeat) return;
      if (controlsLocked() || state.busy) {
        if (state.busy && !state.stopRequested) {
          showNotice("info", "正在生成回复，请稍候再发送；可点击「停止生成」。", { autoHide: 2000 });
        }
        return;
      }
      sendMessage();
    });

    els.messages.addEventListener("scroll", onMessagesScroll, { passive: true });
    els.thread.addEventListener("click", onThreadClick);
    if (els.scrollBtn) {
      els.scrollBtn.addEventListener("click", () => {
        state.stick = true;
        els.messages.scrollTop = els.messages.scrollHeight;
        state.lastAutoTop = els.messages.scrollTop;
        updateScrollBtn();
      });
    }
    if (els.resetBtn) els.resetBtn.addEventListener("click", onResetClick);
    if (els.stopBtn) els.stopBtn.addEventListener("click", stopGeneration);
    if (els.noticeClose) els.noticeClose.addEventListener("click", hideNotice);
    if (els.jumpBtn) els.jumpBtn.addEventListener("click", jumpToChat);
    if (els.empty) els.empty.addEventListener("click", onEmptyClick);

    window.addEventListener("resize", () => {
      if (state.stick) scrollToBottom();
      updateScrollBtn();
    });
  }

  function init() {
    bindEvents();
    state.lastClientH = els.messages.clientHeight;
    updateInputUI();
    setStatus("loading", "读取对话…");
    setModel("");
    updateControls();
    loadHistory();
  }

  init();
})();
