/* 落子 Luozi — browser client.
   All model-generated text is inserted with textContent, never innerHTML. */

(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const els = {
    statusPill: $("statusPill"), statusText: $("statusText"),
    startBtn: $("startBtn"), startBtnLabel: $("startBtnLabel"), stopBtn: $("stopBtn"), muteBtn: $("muteBtn"),
    goalText: $("goalText"), micBadge: $("micBadge"), waveBars: $("waveBars"), voiceStage: document.querySelector(".voiceStage"),
    activityDot: $("activityDot"), voiceStateText: $("voiceStateText"),
    livePhrase: $("livePhrase"), transcriptList: $("transcriptList"), transcriptCount: $("transcriptCount"),
    textForm: $("textForm"), textInput: $("textInput"), sendBtn: $("sendBtn"),
    planEmpty: $("planEmpty"), planContent: $("planContent"), planRevBadge: $("planRevBadge"),
    planGoalText: $("planGoalText"), planNote: $("planNote"), planSteps: $("planSteps"),
    predictionCard: $("predictionCard"), confidenceWrap: $("confidenceWrap"), confidenceValue: $("confidenceValue"),
    confidenceBar: $("confidenceBar"), predictionAction: $("predictionAction"), predictionTarget: $("predictionTarget"),
    predictionReason: $("predictionReason"),
    screenFrame: $("screenFrame"), screenImg: $("screenImg"), liveRibbon: $("liveRibbon"), frameBadge: $("frameBadge"),
    frameMeta: $("frameMeta"), frameSentMeta: $("frameSentMeta"),
    latencyValue: $("latencyValue"), tokensValue: $("tokensValue"), audioSecValue: $("audioSecValue"), framesValue: $("framesValue"),
    eventLog: $("eventLog"), toast: $("toast"), privacyState: $("privacyState"),
    privacyNote: document.querySelector(".privacyNote"),
  };

  const PHASE = {
    idle:       { label: "待机", short: "未连接", voice: "等待开始", dot: "" },
    connecting: { label: "连接中", short: "连接中", voice: "正在连接实时模型…", dot: "think" },
    listening:  { label: "监听中", short: "麦克风已就绪", voice: "正在听你说…", dot: "live" },
    thinking:   { label: "思考中", short: "持续监听中", voice: "听到了，正在理解…", dot: "think" },
    planning:   { label: "生成计划", short: "持续监听中", voice: "正在整理可视化计划…", dot: "think" },
    executing:  { label: "自动执行中", short: "正在操作鼠标键盘", voice: "正在操作鼠标键盘…", dot: "live" },
speaking:   { label: "回答中", short: "持续监听中", voice: "落子 正在回答…", dot: "live" },
    error:      { label: "连接异常", short: "连接异常", voice: "连接异常", dot: "err" },
    stopped:    { label: "已停止", short: "未连接", voice: "已停止", dot: "" },
  };
  const ACTIVE = new Set(["connecting", "listening", "thinking", "planning", "executing", "speaking"]);
  const ACTIVE_RUN = new Set(["listening", "thinking", "planning", "executing", "speaking"]);
  const DEFAULT_GOAL = "还没有任务。点击“开始实时监听”，然后直接说出你想做的事。";

  const state = {
    status: { phase: "idle", muted: false, usage: {}, framesSent: 0, audioSeconds: 0, firstResponseMs: null, latencyMs: null },
    transcripts: [],
    actions: [],
    plan: null,
    prediction: null,
    frameMeta: {},
    hasFrame: false,
    level: 0,
    wsConnected: false,
    lastPhase: null,
  };
  let ws = null;
  let reconnectTimer = null;
  let toastTimer = null;
  let lastEsc = 0;

  // Build waveform bars
  const BAR_COUNT = 31;
  for (let i = 0; i < BAR_COUNT; i++) {
    const bar = document.createElement("i");
    els.waveBars.appendChild(bar);
  }
  const bars = [...els.waveBars.children];

  function timeText(ts) {
    if (!ts) return "--:--:--";
    const d = new Date(ts * 1000);
    return d.toLocaleTimeString("zh-CN", { hour12: false });
  }
  function nowText() { return timeText(Date.now() / 1000); }
  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function short(text, n = 54) {
    const s = String(text || "").replace(/\s+/g, " ").trim();
    return s.length > n ? s.slice(0, n - 1) + "…" : s;
  }
  function send(payload) {
    if (ws && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(payload));
  }
  function showToast(message, ms = 5200) {
    els.toast.textContent = message;
    els.toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.remove("show"), ms);
  }

  // --------------------------------------------------------------- event log
  function addEvent(text) {
    const item = el("span", "eventItem newest");
    item.appendChild(el("i"));
    item.appendChild(el("time", "", nowText()));
    item.appendChild(el("span", "", text));
    [...els.eventLog.children].forEach((x) => x.classList.remove("newest"));
    els.eventLog.appendChild(item);
    while (els.eventLog.children.length > 12) els.eventLog.firstElementChild.remove();
    els.eventLog.scrollLeft = els.eventLog.scrollWidth;
  }

  // ------------------------------------------------------------------ status
  function active() { return ACTIVE.has(state.status.phase); }
  function running() { return ACTIVE_RUN.has(state.status.phase); }

  function renderStatus() {
    const s = state.status;
    const info = PHASE[s.phase] || PHASE.idle;
    const phase = PHASE[s.phase] ? s.phase : "idle";
    els.statusPill.className = "statusPill " + phase;
    els.statusText.textContent = info.label;

    const isConnecting = s.phase === "connecting";
    const isActive = ACTIVE.has(s.phase);
    els.startBtn.disabled = isActive;
    els.stopBtn.disabled = !isActive;
    els.muteBtn.disabled = !running();
    els.muteBtn.textContent = s.muted ? "恢复监听" : "静音";
    els.startBtnLabel.textContent = isConnecting ? "连接中…" : (s.phase === "stopped" || s.phase === "error" ? "重新开始" : (isActive ? "实时监听运行中" : "开始实时监听"));

    els.textInput.disabled = !running();
    els.sendBtn.disabled = !running();

    let shortText = info.short;
    if (s.muted && running()) shortText = "已静音";
    if (s.testAudio && running()) shortText = "测试音频流";
    els.micBadge.textContent = shortText;
    els.micBadge.style.color = s.phase === "error" ? "var(--red)" : (s.muted ? "var(--amber)" : "");

    let voiceText = info.voice;
    if (s.muted && running()) voiceText = "已静音 · 模型会话仍在";
    if (s.testAudio && s.phase === "listening") voiceText = "正在播放测试音频…";
    els.voiceStateText.textContent = voiceText;
    els.activityDot.className = "activityDot " + (s.muted ? "" : info.dot);
    const waveActive = running() && !s.muted;
    els.voiceStage.classList.toggle("active", waveActive);

    const goal = state.plan ? state.plan.goal : DEFAULT_GOAL;
    els.goalText.textContent = goal;
    els.goalText.classList.toggle("active", !!state.plan);

    const first = s.firstResponseMs ?? s.latencyMs;
    els.latencyValue.textContent = Number.isFinite(first) ? Math.round(first) : "--";
    els.tokensValue.textContent = (s.usage && s.usage.total) ? Number(s.usage.total).toLocaleString("zh-CN") : "0";
    els.audioSecValue.textContent = Number(s.audioSeconds || 0).toFixed(1);
    els.framesValue.textContent = Number(s.framesSent || 0).toLocaleString("zh-CN");

    els.liveRibbon.hidden = !(running() && state.wsConnected);
    if (s.phase === "error" && s.lastError) els.frameMeta.title = s.lastError;
    const sharing = running();
    els.privacyState.textContent = sharing
      ? (s.phase === "executing" ? "正在自动执行鼠标键盘操作" : (s.muted ? "麦克风已静音 · 屏幕共享中" : "正在持续共享"))
      : "已停止共享";
    els.privacyNote.classList.toggle("stopped", !sharing);
  }

  // -------------------------------------------------------------- transcripts
  function upsertTranscript(t) {
    const i = state.transcripts.findIndex((x) => x.id === t.id);
    if (i >= 0) state.transcripts[i] = { ...state.transcripts[i], ...t };
    else state.transcripts.push({ ...t });
  }

  function renderTranscripts() {
    const list = els.transcriptList;
    const stick = list.scrollHeight - list.scrollTop - list.clientHeight < 90;
    const items = state.transcripts.slice(-50);
    list.replaceChildren();
    if (!items.length) {
      list.appendChild(el("div", "inlineEmpty", "开始监听后，你的语音转写和模型回复会实时出现在这里。"));
    } else {
      for (const t of items) {
        if (!t.text && t.final) continue;
        const box = el("div", "msg " + (t.role === "user" ? "user" : "assistant") + (t.final ? "" : " partial"));
        const meta = el("div", "msgMeta");
meta.appendChild(el("span", "msgRole", t.role === "user" ? (t.source === "typed" ? "你 · 文字" : "你 · 语音") : "落子"));
        meta.appendChild(el("span", "", timeText(t.ts)));
        box.appendChild(meta);
        box.appendChild(el("div", "msgText", t.text || "…"));
        list.appendChild(box);
      }
    }
    if (stick) list.scrollTop = list.scrollHeight;
    els.transcriptCount.textContent = state.transcripts.length + " 条";

    const userItems = state.transcripts.filter((x) => x.role === "user");
    const latest = userItems[userItems.length - 1];
    if (latest && latest.text) {
      els.livePhrase.textContent = latest.text;
      els.livePhrase.classList.remove("mutedText");
    } else {
      els.livePhrase.textContent = "还没有听到语音";
      els.livePhrase.classList.add("mutedText");
    }
  }

  // ---------------------------------------------------------------- plan view
  function renderPlan() {
    const p = state.plan;
    els.planEmpty.hidden = !!p;
    els.planContent.hidden = !p;
    els.planRevBadge.textContent = p ? `v${p.rev} · ${p.steps.length} 步` : "尚未生成";
    if (!p) { els.planSteps.replaceChildren(); return; }

    els.planGoalText.textContent = p.goal;
    if (p.note) { els.planNote.hidden = false; els.planNote.textContent = "注意：" + p.note; }
    else { els.planNote.hidden = true; els.planNote.textContent = ""; }

    let nextIndex = 0;
    if (state.prediction && p.steps.length) {
      const action = (state.prediction.action || "").toLowerCase();
      const match = p.steps.findIndex((s) => {
        const title = (s.title || "").toLowerCase();
        return title && (action.includes(title) || title.includes(action) || (s.detail && action.includes(s.detail.toLowerCase())));
      });
      if (match >= 0) nextIndex = match;
      else if (state.prediction.action) nextIndex = 0;
    }

    els.planSteps.replaceChildren();
    const statusLabel = { planned: "待执行", active: "执行中", done: "已完成", skipped: "已跳过" };
    p.steps.forEach((step, index) => {
      const status = step.status || "planned";
      const isNext = index === nextIndex && !!state.prediction && status === "planned";
      const row = el("div", "step" + (isNext ? " next" : "") + (status === "active" ? " active" : "") + (status === "done" ? " done" : ""));
      row.appendChild(el("div", "stepNum", String(step.n || index + 1)));
      const body = el("div", "stepBody");
      body.appendChild(el("div", "stepTitle", step.title || ""));
      if (step.detail) body.appendChild(el("div", "stepDetail", step.detail));
      row.appendChild(body);
      row.appendChild(el("div", "stepTag", status === "active" ? "执行中" : (status === "done" ? "已完成" : (isNext ? "预测下一步" : statusLabel[status] || "待执行"))));
      els.planSteps.appendChild(row);
    });
  }

  function renderPrediction() {
    const pr = state.prediction;
    if (!pr) {
      els.predictionCard.classList.add("empty");
      els.confidenceWrap.hidden = true;
      els.predictionAction.textContent = "等待模型预测";
      els.predictionTarget.hidden = true;
      els.predictionReason.textContent = "模型会在生成计划后给出最可能的下一步。";
      return;
    }
    els.predictionCard.classList.remove("empty");
    els.predictionAction.textContent = pr.action || "下一步";
    if (pr.target) { els.predictionTarget.hidden = false; els.predictionTarget.textContent = pr.target; }
    else els.predictionTarget.hidden = true;
    els.predictionReason.textContent = pr.reason || "来自实时模型的下一步操作预测。";
    const conf = Math.max(0, Math.min(1, Number(pr.confidence) || 0));
    els.confidenceWrap.hidden = false;
    els.confidenceValue.textContent = Math.round(conf * 100) + "%";
    els.confidenceBar.style.width = Math.round(conf * 100) + "%";
  }

  // ------------------------------------------------------------------ screen
  function renderFrameMeta() {
    const m = state.frameMeta || {};
    if (!state.hasFrame) {
      els.frameBadge.textContent = "未开始";
      els.frameMeta.textContent = "等待屏幕捕获";
      els.frameSentMeta.textContent = "";
      return;
    }
    if (!running()) {
      els.frameBadge.textContent = "已停止";
      els.frameMeta.textContent = `${m.width || "?"} × ${m.height || "?"} · ${timeText(m.ts)}`;
      els.frameSentMeta.textContent = "会话已停止，保留最后一次画面";
      return;
    }
    els.frameBadge.textContent = m.sent ? "模型已收到" : "实时捕获";
    els.frameMeta.textContent = `${m.width || "?"} × ${m.height || "?"} · ${timeText(m.ts)}`;
    els.frameSentMeta.textContent = m.sent ? "已送入千问实时模型" : "已显示，等待首段音频后送入模型";
  }

  function setFrame(jpeg) {
    if (!jpeg) return;
    state.hasFrame = true;
    els.screenImg.src = "data:image/jpeg;base64," + jpeg;
    els.screenFrame.classList.add("hasFrame");
    renderFrameMeta();
  }

  function renderAll() {
    renderStatus();
    renderTranscripts();
    renderPlan();
    renderPrediction();
    renderFrameMeta();
  }

  // ------------------------------------------------------------- ws messages
  function handleMessage(msg) {
    switch (msg.type) {
      case "snapshot":
        state.status = msg.status || state.status;
        state.transcripts = Array.isArray(msg.transcripts) ? msg.transcripts.slice() : [];
        state.actions = Array.isArray(msg.actions) ? msg.actions.slice() : [];
        state.plan = msg.plan || null;
        state.prediction = msg.prediction || null;
        state.frameMeta = msg.frameMeta || {};
        state.hasFrame = false;
        els.screenFrame.classList.remove("hasFrame");
        els.screenImg.removeAttribute("src");
        if (msg.lastFrame) setFrame(msg.lastFrame);
        renderAll();
        break;
      case "status": {
        const prev = state.status.phase;
        state.status = msg.status || state.status;
        if (state.status.phase !== prev) {
          const p = state.status.phase;
          if (p === "connecting") addEvent("正在连接千问实时模型…");
          else if (p === "listening" && prev === "connecting") addEvent("实时会话已连接，开始持续监听");
          else if (p === "thinking") addEvent("检测到语音结束，正在理解…");
          else if (p === "planning") addEvent("正在生成可视化计划…");
          else if (p === "executing") addEvent("开始执行鼠标键盘操作");
          else if (p === "stopped") addEvent("实时会话已停止");
          else if (p === "error") addEvent("连接异常，请查看提示");
          else if (p === "listening" && (prev === "speaking" || prev === "thinking" || prev === "planning")) {
            if (prev !== "thinking") addEvent("本轮回答完成，继续监听中");
          }
        }
        renderStatus();
        renderFrameMeta();
        break;
      }
      case "reset":
        state.transcripts = [];
        state.actions = [];
        state.plan = null;
        state.prediction = null;
        state.hasFrame = false;
        state.frameMeta = {};
        state.status.firstResponseMs = null;
        state.status.latencyMs = null;
        els.screenFrame.classList.remove("hasFrame");
        els.screenImg.removeAttribute("src");
        renderAll();
        addEvent("已开启新的实时会话");
        break;
      case "transcript": {
        upsertTranscript(msg);
        renderTranscripts();
        if (msg.final && msg.role === "user" && msg.text) addEvent("识别语音：" + short(msg.text, 38));
if (msg.final && msg.role === "assistant" && msg.text) addEvent("落子 回复：" + short(msg.text, 38));
        break;
      }
      case "plan":
        state.plan = msg.plan || null;
        state.prediction = msg.prediction || null;
        if (state.plan) addEvent(`计划 v${state.plan.rev} 已生成 · ${state.plan.steps.length} 个步骤`);
        renderPlan();
        renderPrediction();
        renderStatus();
        break;
      case "prediction":
        state.prediction = msg.prediction || null;
        if (state.prediction) addEvent("下一步预测：" + short(state.prediction.action, 38));
        renderPlan();
        renderPrediction();
        break;
      case "action": {
        const a = msg.action || {};
        if (a.name !== "finish") {
          state.actions.push(a);
          const detail = a.ok ? a.detail : ("执行失败：" + (a.detail || ""));
          addEvent("执行 " + a.name + "：" + short(detail, 42));
        }
        break;
      }
      case "finished":
        addEvent("任务完成：" + short(msg.summary || "", 44));
        showToast("任务完成：" + (msg.summary || "已完成"), 4200);
        break;
      case "frame":
        state.frameMeta = { width: msg.width, height: msg.height, ts: msg.ts, sent: false };
        setFrame(msg.jpeg);
        break;
      case "frame_meta":
        state.frameMeta = { ...state.frameMeta, ...msg };
        renderFrameMeta();
        break;
      case "level":
        state.level = Number(msg.value) || 0;
        break;
      case "activity":
        els.activityDot.classList.toggle("live", !!msg.active && !state.status.muted);
        break;
      case "error":
showToast("落子：" + (msg.message || "发生错误"));
        addEvent("错误：" + short(msg.message, 46));
        break;
      case "pong":
        break;
      default:
        break;
    }
  }

  // -------------------------------------------------------------- connection
  function connect() {
    clearTimeout(reconnectTimer);
    const proto = location.protocol === "https:" ? "wss:" : "ws:";
    try { if (ws) ws.close(); } catch (_) {}
    ws = new WebSocket(proto + "//" + location.host + "/ws");
    ws.onopen = () => {
      state.wsConnected = true;
      renderStatus();
    };
    ws.onmessage = (event) => {
      try { handleMessage(JSON.parse(event.data)); } catch (err) { console.error("event error", err); }
    };
    ws.onclose = () => {
      state.wsConnected = false;
      renderStatus();
      reconnectTimer = setTimeout(connect, 1500);
    };
    ws.onerror = () => { /* onclose follows and reconnects */ };
  }

  // ---------------------------------------------------------------- controls
  els.startBtn.addEventListener("click", () => {
    els.startBtn.disabled = true;
    els.startBtnLabel.textContent = "正在启动…";
    send({ type: "start" });
  });
  els.stopBtn.addEventListener("click", () => send({ type: "stop" }));
  els.muteBtn.addEventListener("click", () => send({ type: "mute", value: !state.status.muted }));
  els.textForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = els.textInput.value.trim();
    if (!text) return;
    if (!running()) { showToast("请先开始实时监听。"); return; }
    send({ type: "text", text });
    els.textInput.value = "";
  });
  window.addEventListener("keydown", (e) => {
    if (e.key !== "Escape") return;
    const now = Date.now();
    if (now - lastEsc < 1000 && running()) send({ type: "stop" });
    lastEsc = now;
  });

  // ------------------------------------------------------------- animation
  function animate(t) {
    const s = state.status;
    const isWave = running() && !s.muted;
    const n = bars.length;
    for (let i = 0; i < n; i++) {
      const center = Math.cos(((i - (n - 1) / 2) / (n / 2)) * Math.PI / 2);
      const wobble = 0.5 + 0.5 * Math.sin(t / 170 + i * 0.7);
      const gentle = 0.055 + 0.025 * Math.sin(t / 600 + i * 0.4);
      const amp = isWave ? Math.min(1, 0.075 + state.level * (0.32 + 0.7 * wobble) * center + 0.025 * center) : gentle;
      bars[i].style.transform = `scaleY(${Math.max(0.035, amp).toFixed(3)})`;
    }
    requestAnimationFrame(animate);
  }
  requestAnimationFrame(animate);

  renderAll();
  addEvent("控制台就绪，等待开始");
  connect();
})();
