class McpAppBridge {
  constructor(appInfo, appCapabilities = {}) {
    this._appInfo = appInfo;
    this._appCapabilities = appCapabilities;
    this._hostCapabilities = {};
    this._hostContext = null;
    this._nextId = 1;
    this._pending = new Map();
    this._connected = false;
    this._resizeObserver = null;
    this.ontoolinput = null;
    this.ontoolresult = null;
    this.ontoolcancelled = null;
    this.onhostcontextchanged = null;
    this._onMessage = (ev) => this._handleMessage(ev);
  }

  _handleMessage(ev) {
    if (ev.source !== window.parent) return;
    const msg = ev.data;
    if (!msg || typeof msg !== "object" || msg.jsonrpc !== "2.0") return;

    if (msg.id !== undefined && msg.method) {
      if (msg.method === "ping") {
        window.parent.postMessage({ jsonrpc: "2.0", id: msg.id, result: {} }, "*");
      }
      return;
    }

    if (msg.id !== undefined) {
      const slot = this._pending.get(msg.id);
      if (!slot) return;
      this._pending.delete(msg.id);
      if (msg.error) {
        slot.reject(new Error(msg.error.message || JSON.stringify(msg.error)));
      } else {
        slot.resolve(msg.result);
      }
      return;
    }

    const params = msg.params || {};
    if (msg.method === "ui/notifications/tool-input") {
      this.ontoolinput?.(params);
    } else if (msg.method === "ui/notifications/tool-result") {
      this.ontoolresult?.(params);
    } else if (msg.method === "ui/notifications/tool-cancelled") {
      this.ontoolcancelled?.(params);
    } else if (msg.method === "ui/notifications/host-context-changed") {
      this._hostContext = { ...(this._hostContext || {}), ...params };
      this.onhostcontextchanged?.(params);
    }
  }

  _request(method, params) {
    const id = this._nextId++;
    return new Promise((resolve, reject) => {
      this._pending.set(id, { resolve, reject });
      window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
    });
  }

  _notify(method, params = {}) {
    window.parent.postMessage({ jsonrpc: "2.0", method, params }, "*");
  }

  async connect() {
    if (this._connected) return;
    window.addEventListener("message", this._onMessage);
    try {
      const res = await this._request("ui/initialize", {
        appInfo: this._appInfo,
        appCapabilities: this._appCapabilities,
        protocolVersion: "2026-01-26",
      });
      this._hostCapabilities = res?.hostCapabilities || {};
      this._hostContext = res?.hostContext || null;
      this._notify("ui/notifications/initialized", {});
      this._connected = true;
      if (typeof ResizeObserver === "function") {
        let queued = false;
        let lastW = 0;
        let lastH = 0;
        const sendSize = () => {
          if (queued) return;
          queued = true;
          requestAnimationFrame(() => {
            queued = false;
            const w = Math.ceil(window.innerWidth);
            const h = Math.ceil(document.documentElement.scrollHeight);
            if (w !== lastW || h !== lastH) {
              lastW = w;
              lastH = h;
              this._notify("ui/notifications/size-changed", { width: w, height: h });
            }
          });
        };
        sendSize();
        this._resizeObserver = new ResizeObserver(sendSize);
        this._resizeObserver.observe(document.documentElement);
        if (document.body) this._resizeObserver.observe(document.body);
      }
    } catch (err) {
      window.removeEventListener("message", this._onMessage);
      throw err;
    }
  }

  getHostCapabilities() {
    return this._hostCapabilities;
  }

  getHostContext() {
    return this._hostContext;
  }

  callServerTool(params) {
    return this._request("tools/call", params);
  }

  openLink(params) {
    return this._request("ui/open-link", params);
  }

  updateModelContext(params) {
    return this._request("ui/update-model-context", params);
  }

  sendMessage(params) {
    return this._request("ui/message", params);
  }
}

const THEMES = [
  { id: "macos", name: "macOS 深色", source: "Apple HIG 系统色", titlebar: "#252527" },
  { id: "macos-light", name: "macOS 浅色", source: "Apple HIG 浅色", titlebar: "#ECECEE" },
  { id: "graphite", name: "macOS 石墨", source: "Apple HIG · Graphite", titlebar: "#252527" },
  { id: "geist", name: "Geist", source: "Vercel Geist", titlebar: "#0A0A0A" },
  { id: "tokyo-night", name: "Tokyo Night", source: "enkia/tokyo-night", titlebar: "#16161E" },
  { id: "catppuccin", name: "Catppuccin Mocha", source: "catppuccin/catppuccin", titlebar: "#181825" },
  { id: "nord", name: "Nord", source: "nordtheme/nord", titlebar: "#272C36" },
];

const THEME_STORAGE_KEY = "otter_vivado_console_theme";
const LAST_STATE_CACHE_KEY = "otter_vivado_console_last_state_v1";

const RESOURCE_KEYS = {
  lut: ["Slice LUTs", "CLB LUTs"],
  ff: ["Slice Registers", "CLB Registers", "Register as Flip Flop"],
  bram: ["Block RAM Tile"],
  dsp: ["DSPs"],
};

const STATUS_LABELS = {
  running: "运行中",
  queued: "排队中",
  completed: "已完成",
  succeeded: "已成功",
  stage_complete: "阶段完成",
  reached: "已达目标",
  ended: "已结束",
  failed: "失败",
  error: "异常",
  early_error: "提前报错",
  silent_exit: "静默退出",
  stalled: "疑似卡死",
  memory_critical: "内存告急",
  cancelled: "已取消",
  timeout: "等待超时",
  idle: "未启动",
  connected: "已连接",
  busy: "会话忙碌",
  disconnected: "已断开",
  waiting: "等待采样",
  stale: "可能过期",
  unobserved: "未观测",
  unknown: "未知",
};

const WATCH_ALERT_TONES = {
  stalled: "warn",
  memory_critical: "crit",
  early_error: "crit",
  silent_exit: "crit",
};

const app = new McpAppBridge({ name: "Vivado Console", version: "2.1.0" }, {});

const ui = {
  state: null,
  transportMode: "mcp", // "mcp" | "http"
  hostCaps: {},
  theme: "macos",
  manualTheme: false,
  themeMenuOpen: false,
  selectedUid: "",
  selectedRunByProj: {}, // projCardUid -> member item uid
  pendingScrollSelection: false,
  lastSelectionSeq: 0,
  activeTab: "overview", // overview | diagnostics | reports | sessions
  statusFilter: "", // "" | running | completed | failed
  clientFilter: "", // "" | clientSource
  railSearch: "",
  diagSev: "ALL", // ALL | ERROR | CRITICAL WARNING | WARNING
  diagSearch: "",
  reportFilter: "",
  reportPreview: null, // { path, name, total_lines, returned_lines, start_line, truncated, tail, lines, loading, error }
  reportReqId: 0,
  inFlightState: false,
  inFlightPromise: null,
  autoRefresh: true,
  autoNotify: false,
  notifyBaselineReady: false,
  prevItemStates: new Map(),
  notifiedEdges: new Set(),
  connState: "connecting",
  autoTimer: null,
  liveClockTimer: null,
  clockOffsetSec: 0,
  loadedHtmlFp: "",
  loadedWorkerPid: null,
  lastStateEtag: "",
  silentErrStreak: 0,
  reloadingPage: false,
  toastTimer: null,
  localUrlCopied: false,
  localCopyTimer: null,
  copiedServiceUrl: "",
  serviceCopyTimer: null,
  pendingKillPid: null,
  pendingKillTimer: null,
  killingPid: null,
  pendingCleanOrphans: false,
  pendingCleanOrphansTimer: null,
  cleaningOrphans: false,
  cleaningRegistry: false,
  activityShowAll: false,
  hierCache: {}, // path or "dcp:<path>" -> { loading, error, path, name, hier }
  hierView: "tree", // "tree" | "flat"
  hierSort: "lut", // "lut" | "ff" | "bram" | "uram" | "dsp"
  hierBasis: "design", // "design" | "chip"
  hierMaxDepth: 2,
  hierSearch: "",
  hierHideSelf: false,
  hierHotspotOnly: false,
  hierCollapsed: new Set(),
  unifiedMode: "vivado", // "vivado" | "vitis" | "board"
  unifiedTargets: {
    active_id: "local",
    targets: [],
    active_health: null,
    loading: false,
    error: "",
  },
  showAddTargetForm: false,
  newTargetDraft: { id: "", label: "", url: "127.0.0.1:18776", token: "" },
  vitisState: null,
  vitisStateLoadedAt: 0,
  vitisLoading: false,
  vitisError: "",
  vitisBusyAction: "",
  bundleDirInput: "",
  bundle: null,
  bundleList: [],
  bundleSandboxRoot: "",
  bundleLoading: false,
  bundleError: "",
  bundleBusy: "",
  browsingDir: false,
  notesExpanded: false,
  vitisDbgOpen: false,
  hwProbesOpen: true,
  guardianOpen: false,
  guardianBusy: false,
  pinnedBundles: [],
  pinnedBundlesLoaded: false,
  bundleDropActive: false,
  deployModeChoice: "auto",
  fileOverrideOpen: false,
  browsingFileKind: "",
  fileOverrides: { bit: "", ltx: "", app: "" },
  connDetailsOpen: false,
  boardTakeover: false,
  lastDeployed: (() => {
    try {
      const raw = window.localStorage?.getItem("otter_last_deployed_v1");
      return raw ? JSON.parse(raw) : {};
    } catch {
      return {};
    }
  })(),
  lastPersistedEtag: "",
  persistTimer: null,
  vitisDbg: {
    busy: "",
    error: "",
    targetsRaw: "",
    targetsList: [],
    processorFilter: "MicroBlaze*",
    ctrlOutput: "",
    memAddr: "",
    memCount: "4",
    memValue: "",
    memNonIntrusive: false,
    memOutput: "",
  },
  hwProbes: {
    busy: "",
    error: "",
    ltxOverride: "",
    devices: [],
    vios: [],
    ilas: [],
    selectedIla: "",
    trigProbe: "",
    trigOp: "immediate",
    trigValue: "1",
    trigPos: "",
    immediate: true,
    timeoutSec: "15",
    hwManagerAlive: false,
    vioAutoPoll: false,
    captureResult: null,
    waveform: null,
    waveFilter: "",
    viewStart: 0,
    viewEnd: 0,
    cursorA: null,
    cursorB: null,
    hoverSample: null,
    radixBySig: {},
    vioDrafts: {},
  },
  bundleSyncResult: null,
  boardHwHost: "127.0.0.1",
  boardHwPort: "3121",
  boardSessionId: "board-console",
  boardAutoResume: true,
  jtagTerm: {
    connected: false,
    port: null,
    seq: 0,
    text: "",
    truncated: false,
    busy: false,
    error: "",
    pollTimer: null,
    draft: "",
  },
};

function byId(id) {
  return document.getElementById(id);
}

function escapeHtml(value) {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function basename(pathStr) {
  if (!pathStr) return "";
  const parts = String(pathStr).replace(/\\/g, "/").split("/");
  return parts[parts.length - 1] || pathStr;
}

function fmtSlack(val) {
  if (typeof val !== "number" || !Number.isFinite(val)) return "—";
  const sign = val > 0 ? "+" : "";
  return `${sign}${val.toFixed(3)}`;
}

function serverNowSec() {
  return Date.now() / 1000 + (Number.isFinite(ui.clockOffsetSec) ? ui.clockOffsetSec : 0);
}

function fmtDuration(sec) {
  if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "—";
  if (sec < 60) return `${sec.toFixed(1)}s`;
  const tot = Math.round(sec);
  const m = Math.floor(tot / 60);
  const s = tot % 60;
  if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  return `${h}h ${String(m % 60).padStart(2, "0")}m`;
}

function fmtLiveDur(sec, compact = false) {
  if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "—";
  const tot = Math.max(0, Math.floor(sec));
  if (tot < 60) return `${tot}s`;
  const m = Math.floor(tot / 60);
  const s = tot % 60;
  if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  const rm = m % 60;
  if (compact) return `${h}h ${String(rm).padStart(2, "0")}m`;
  return `${h}h ${String(rm).padStart(2, "0")}m ${String(s).padStart(2, "0")}s`;
}

function fmtEtaDur(sec, compact = false) {
  if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "—";
  const tot = Math.round(sec);
  if (tot < 60) return `${tot}s`;
  const m = Math.floor(tot / 60);
  const s = tot % 60;
  if (m < 60) return `${m}m ${String(s).padStart(2, "0")}s`;
  const h = Math.floor(m / 60);
  const rm = m % 60;
  return compact ? `${h}h ${String(rm).padStart(2, "0")}m` : `${h}h ${String(rm).padStart(2, "0")}m`;
}

function itemLiveSince(item) {
  if (!item || statusBucket(item.status) !== "running") return null;
  if (typeof item.startedAt === "number" && Number.isFinite(item.startedAt) && item.startedAt > 1e9) {
    return item.startedAt;
  }
  if (typeof item.buildElapsedSec === "number" && Number.isFinite(item.buildElapsedSec) && item.buildElapsedSec >= 0) {
    return serverNowSec() - item.buildElapsedSec;
  }
  return null;
}

function renderLiveTimer(sinceEpoch, fallbackText, { prefix = "", compact = false } = {}) {
  if (typeof sinceEpoch === "number" && Number.isFinite(sinceEpoch) && sinceEpoch > 0) {
    const cur = Math.max(0, serverNowSec() - sinceEpoch);
    const txt = prefix + fmtLiveDur(cur, compact);
    return `<span class="live-timer mono" data-live-since="${sinceEpoch.toFixed(3)}" data-live-prefix="${escapeHtml(prefix)}" data-live-compact="${compact ? "1" : "0"}">${escapeHtml(txt)}</span>`;
  }
  const fb = fallbackText || "—";
  return `${escapeHtml(prefix + fb)}`;
}

function tickLiveTimers() {
  if (document.hidden) return;
  const nowSec = serverNowSec();
  for (const el of document.querySelectorAll("[data-live-since]")) {
    const since = Number(el.dataset.liveSince);
    if (!Number.isFinite(since) || since <= 0) continue;
    const prefix = el.dataset.livePrefix || "";
    const compact = el.dataset.liveCompact === "1";
    const nextTxt = prefix + fmtLiveDur(Math.max(0, nowSec - since), compact);
    if (el.textContent !== nextTxt) {
      el.textContent = nextTxt;
    }
  }
}

function startLiveClock() {
  if (ui.liveClockTimer) return;
  ui.liveClockTimer = setInterval(tickLiveTimers, 1000);
}

function fmtShortDur(sec) {
  if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "0s";
  const tot = Math.round(sec);
  if (tot < 60) return `${tot}s`;
  if (tot < 3600) return `${Math.max(1, Math.round(tot / 60))}m`;
  return `${(tot / 3600).toFixed(1).replace(/\.0$/, "")}h`;
}

function fmtRange(minSec, maxSec) {
  if (typeof minSec !== "number" || typeof maxSec !== "number") return "—";
  const lo = Math.max(0, Math.min(minSec, maxSec));
  const hi = Math.max(lo, maxSec);
  if (hi < 90) {
    const a = Math.max(1, Math.round(lo));
    const b = Math.max(a, Math.round(hi));
    return a === b ? `${a} 秒` : `${a}–${b} 秒`;
  }
  if (hi < 5400) {
    const a = Math.max(1, Math.round(lo / 60));
    const b = Math.max(a, Math.round(hi / 60));
    return a === b ? `${a} 分钟` : `${a}–${b} 分钟`;
  }
  const a = (lo / 3600).toFixed(1).replace(/\.0$/, "");
  const b = (hi / 3600).toFixed(1).replace(/\.0$/, "");
  return a === b ? `${a} 小时` : `${a}–${b} 小时`;
}

function clientSlug(name) {
  const s = String(name || "").trim().toLowerCase();
  if (!s) return "";
  if (s.includes("codex")) return "codex";
  if (s.includes("workbuddy")) return "workbuddy";
  if (s.includes("codebuddy")) return "codebuddy";
  if (s.includes("antigravity")) return "antigravity";
  if (s.includes("claude")) return "claude";
  if (s.includes("cursor")) return "cursor";
  if (s === "vscode" || s.includes("vs code")) return "vscode";
  if (s === "vivado gui" || s === "gui") return "gui";
  if (s === "终端" || s === "cli") return "terminal";
  return "";
}

function renderClientPill(name) {
  if (!name) return "";
  const slug = clientSlug(name);
  return `<span class="client-pill"${slug ? ` data-client="${slug}"` : ""}>${escapeHtml(name)}</span>`;
}

function etaCurrentStepNumber(eta) {
  const total = Number(eta?.total_steps || eta?.steps?.length || 0);
  if (total <= 0) return 0;
  const done = Number(eta?.completed_steps || 0);
  const hasActive = Boolean(eta?.active_step_id || (eta?.steps || []).some((s) => s.state === "active"));
  return Math.min(total, Math.max(hasActive ? 1 : 0, done + (hasActive ? 1 : 0)));
}

function fmtBytes(size) {
  if (typeof size !== "number" || !Number.isFinite(size)) return "";
  if (size < 1024) return `${size} B`;
  if (size < 1024 * 1024) return `${(size / 1024).toFixed(1)} KB`;
  return `${(size / (1024 * 1024)).toFixed(2)} MB`;
}

function fmtTime(epochSec) {
  if (typeof epochSec !== "number" || !Number.isFinite(epochSec) || epochSec <= 0) return "—";
  try {
    return new Date(epochSec * 1000).toLocaleTimeString("zh-CN", { hour12: false });
  } catch {
    return "—";
  }
}

function fmtRssMb(rssMb) {
  if (typeof rssMb !== "number" || !Number.isFinite(rssMb) || rssMb < 0) return "—";
  if (rssMb >= 1024) return `${(rssMb / 1024).toFixed(2)} GB`;
  return `${Math.round(rssMb)} MB`;
}

function fmtUptime(sec) {
  if (typeof sec !== "number" || !Number.isFinite(sec) || sec < 0) return "—";
  const total = Math.floor(sec);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  return `${String(h).padStart(2, "0")}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

function normPathKey(pathStr) {
  return String(pathStr || "")
    .trim()
    .replace(/\\/g, "/")
    .replace(/\/+$/, "")
    .toLowerCase();
}

function normalizeLogLines(lines) {
  if (!Array.isArray(lines)) return [];
  return lines.map((entry) =>
    typeof entry === "string"
      ? { line: 0, text: entry }
      : { line: entry?.line ?? entry?.lineno ?? 0, text: String(entry?.text || "") }
  );
}

function inferPhasesFromTail(logTail, currentPhase) {
  const re = /^(?:Phase\s+\d+|Starting\s+|Finished\s+|Running\s+|Command:\s+)/i;
  const out = [];
  for (const row of logTail || []) {
    const txt = String(row?.text || "").trim();
    if (re.test(txt)) {
      out.push({ line: row.line || 0, text: txt });
    }
  }
  if (!out.length && currentPhase) {
    out.push({ line: "—", text: currentPhase });
  }
  return out;
}

function statusBucket(status) {
  const s = String(status || "").toLowerCase();
  if (s === "running" || s === "queued" || s === "busy" || s === "waiting") return "running";
  if (
    s === "completed" ||
    s === "succeeded" ||
    s === "connected" ||
    s === "stage_complete" ||
    s === "ended" ||
    s === "reached"
  ) {
    return "completed";
  }
  if (
    s === "failed" ||
    s === "error" ||
    s === "early_error" ||
    s === "silent_exit" ||
    s === "stalled" ||
    s === "memory_critical" ||
    s === "disconnected" ||
    s === "cancelled" ||
    s === "timeout"
  ) {
    return "failed";
  }
  return "other";
}

function pickPrimaryIssues(d) {
  if (!d || typeof d !== "object") return [];
  if (Array.isArray(d.all_issues) && d.all_issues.length) return d.all_issues;
  if (Array.isArray(d.top_issues) && d.top_issues.length) return d.top_issues;
  return [];
}

function ledClass(status, timing) {
  const s = String(status || "").toLowerCase();
  if (s === "stalled" || s === "timeout" || s === "cancelled") return "led-warn";
  const bucket = statusBucket(status);
  if (bucket === "running") return "led-running";
  if (bucket === "failed") return "led-fail";
  if (bucket === "completed") {
    if (timing && timing.parse_status === "ok" && timing.met === false) return "led-warn";
    return "led-ok";
  }
  return "";
}

function showToast(message, kind = "info") {
  const el = byId("toast-banner");
  if (!el) return;
  if (ui.toastTimer) clearTimeout(ui.toastTimer);
  el.textContent = message;
  el.dataset.kind = kind;
  el.hidden = false;
  ui.toastTimer = setTimeout(() => {
    el.hidden = true;
  }, 5000);
}

function setConnState(state, text, detail = "") {
  ui.connState = state;
  const badge = byId("conn-badge");
  if (!badge) return;
  badge.dataset.state = state;
  badge.title = detail ? `${text} ${detail}` : text;
  badge.innerHTML = detail
    ? `<span>${escapeHtml(text)}</span><span class="sb-conn-detail"> ${escapeHtml(detail)}</span>`
    : escapeHtml(text);
}

function getThemeMeta(themeId) {
  return THEMES.find((t) => t.id === themeId) || THEMES[0];
}

function renderThemeMenu() {
  const menu = byId("theme-menu");
  if (!menu) return;
  const itemsHtml = THEMES.map(
    (t) => `
      <button
        type="button"
        role="menuitemradio"
        aria-checked="${ui.theme === t.id ? "true" : "false"}"
        class="menu-item theme-item${ui.theme === t.id ? " checked" : ""}"
        data-theme-id="${escapeHtml(t.id)}"
        title="${escapeHtml(t.name)} · ${escapeHtml(t.source)}"
      >
        <span class="menu-check" aria-hidden="true">${
          ui.theme === t.id
            ? '<svg viewBox="0 0 12 12" width="12" height="12" fill="none"><path d="M2.2 6.4 4.8 9l5-6" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>'
            : ""
        }</span>
        <span class="theme-preview" data-swatch="${escapeHtml(t.id)}" aria-hidden="true"><i></i><i></i><i></i></span>
        <span class="theme-text">
          <span class="theme-name">${escapeHtml(t.name)}</span>
          <span class="theme-source">${escapeHtml(t.source)}</span>
        </span>
      </button>
    `
  ).join("");
  menu.innerHTML = `<div class="menu-label">外观主题</div>${itemsHtml}`;
}

function setThemeMenuOpen(open) {
  ui.themeMenuOpen = Boolean(open);
  const menu = byId("theme-menu");
  const btn = byId("btn-theme");
  if (menu) menu.hidden = !ui.themeMenuOpen;
  if (btn) btn.setAttribute("aria-expanded", ui.themeMenuOpen ? "true" : "false");
}

function applyTheme(themeId, { manual = false } = {}) {
  const meta = getThemeMeta(themeId);
  ui.theme = meta.id;
  if (manual) {
    ui.manualTheme = true;
    if (ui.transportMode === "http") {
      try {
        window.localStorage?.setItem(THEME_STORAGE_KEY, meta.id);
      } catch {
        // 忽略受限存储上下文
      }
    }
  }
  document.documentElement.dataset.theme = meta.id;
  const themeColorMeta = document.querySelector('meta[name="theme-color"]');
  if (themeColorMeta && meta.titlebar) {
    themeColorMeta.setAttribute("content", meta.titlebar);
  }
  const desktopApi = window.pywebview?.api;
  if (desktopApi && typeof desktopApi.set_theme === "function") {
    Promise.resolve(desktopApi.set_theme(meta.id)).catch(() => {});
  }
  const sw = byId("theme-trigger-swatch");
  if (sw) sw.dataset.swatch = meta.id;
  const triggerName = byId("theme-trigger-name");
  if (triggerName) triggerName.textContent = meta.name;
  const sbTheme = byId("sb-theme");
  if (sbTheme) sbTheme.textContent = meta.name;
  renderThemeMenu();
}

function readStoredTheme() {
  try {
    const saved = window.localStorage?.getItem(THEME_STORAGE_KEY) || "";
    if (THEMES.some((t) => t.id === saved)) return saved;
  } catch {
    // ignore
  }
  return "";
}

function extractMonitorTiming(monitor) {
  const reports = Array.isArray(monitor.reports) ? monitor.reports : [];
  let chosen = null;
  let score = -1;
  for (const r of reports) {
    if (r?.freshness === "stale" || r?.freshness === "mismatched") continue;
    const sum = r?.summary;
    if (!sum || sum.kind !== "timing") continue;
    const s = sum.summary || {};
    if (s.parse_status !== "ok") continue;
    const stageScore = sum.source_stage === "post-route" ? 3 : sum.source_stage === "post-place" ? 2 : 1;
    if (stageScore > score) {
      score = stageScore;
      chosen = {
        wns: s.wns,
        tns: s.tns,
        whs: s.whs,
        ths: s.ths,
        met: s.timing_met,
        failing_endpoints: s.failing_endpoints,
        total_endpoints: s.total_endpoints,
        stage: sum.source_stage || "unknown",
        parse_status: "ok",
        source_report: r.name || "",
      };
    }
  }
  return chosen || { wns: null, tns: null, whs: null, ths: null, met: null, stage: "unknown", parse_status: "missing" };
}

function extractMonitorUtil(monitor) {
  const reports = Array.isArray(monitor.reports) ? monitor.reports : [];
  let chosen = null;
  for (const r of reports) {
    if (r?.freshness === "stale" || r?.freshness === "mismatched") continue;
    const sum = r?.summary;
    if (!sum || sum.kind !== "utilization" || !Array.isArray(sum.resources)) continue;
    const map = {};
    for (const row of sum.resources) {
      map[String(row.name || "").toLowerCase()] = row;
    }
    const out = { lut: null, ff: null, bram: null, dsp: null };
    for (const [k, names] of Object.entries(RESOURCE_KEYS)) {
      const hit = names.map((n) => map[n.toLowerCase()]).find(Boolean);
      if (hit) {
        out[k] = { used: hit.used, avail: hit.available, pct: Number(hit.percent || 0) };
      }
    }
    if (Object.values(out).some(Boolean)) {
      chosen = out;
    }
  }
  return chosen || { lut: null, ff: null, bram: null, dsp: null };
}

function extractIssuesFromTail(tailLines) {
  const issues = [];
  const warnItems = [];
  let errors = 0;
  let criticalWarnings = 0;
  let warnings = 0;
  for (const lineObj of tailLines || []) {
    const lineNo = lineObj?.lineno ?? lineObj?.line ?? 0;
    const txt = String(lineObj?.text || "").trim();
    const mId = txt.match(/\[(\w+[\s\-][\w\-]+)\]/);
    const id = mId ? mId[1] : "LOG";
    if (txt.startsWith("ERROR:")) {
      errors += 1;
      issues.push({ severity: "ERROR", id, count: 1, line: lineNo, message: txt });
    } else if (txt.startsWith("CRITICAL WARNING:")) {
      criticalWarnings += 1;
      issues.push({ severity: "CRITICAL WARNING", id, count: 1, line: lineNo, message: txt });
    } else if (txt.startsWith("WARNING:")) {
      warnings += 1;
      warnItems.push({ severity: "WARNING", id, count: 1, line: lineNo, message: txt });
    }
  }
  return {
    errors,
    critical_warnings: criticalWarnings,
    warnings,
    all_issues: issues,
    warning_items: warnItems,
  };
}

function extractMonitorDiagnostics(monitor) {
  const run = monitor.run || {};
  const diag = run.diagnostics || {};
  const parsed = extractIssuesFromTail(run.tail || []);
  return {
    errors: typeof diag.errors === "number" ? diag.errors : parsed.errors,
    critical_warnings:
      typeof diag.critical_warnings === "number"
        ? diag.critical_warnings
        : parsed.critical_warnings,
    warnings: typeof diag.warnings === "number" ? diag.warnings : parsed.warnings,
    all_issues: parsed.all_issues,
    warning_items: parsed.warning_items,
    scope: diag.scope || "",
  };
}

function buildItems(state) {
  const items = [];
  if (!state) return items;

  const localClient =
    String(
      state.client ||
        (state.batch_jobs || []).find((j) => j.is_local_owner === true && j.client)?.client ||
        ""
    ).trim() || "本会话";

  const localRunKeys = new Set();
  const seenUids = new Set();

  for (const mon of state.run_monitors || []) {
    const run = mon.run || {};
    const timing = extractMonitorTiming(mon);
    const utilization = extractMonitorUtil(mon);
    const diagnostics = extractMonitorDiagnostics(mon);
    const status = run.state || mon.connection || "unknown";
    const runDirKey = normPathKey(run.directory);
    const runNameKey = String(mon.run_name || "").trim().toLowerCase();
    if (runDirKey) {
      localRunKeys.add(`${runDirKey}|${runNameKey}`);
    }
    const uid = `run:${mon.session_id}:${mon.run_name}:${mon.target_step}`;
    seenUids.add(uid);
    items.push({
      uid,
      category: "run_monitor",
      categoryLabel: "工程构建",
      kindBadge: mon.target_step || "run",
      clientSource: mon.client || localClient,
      isLocalOwner: true,
      isRemote: false,
      sessionId: mon.session_id || "",
      mode: mon.session_mode || "",
      title: `${mon.run_name} · ${run.top || run.project || mon.session_id}`,
      subtitle: `${mon.session_id} · ${run.status || mon.connection || ""}`,
      status,
      top: run.top || "",
      part: "",
      project: run.project || "",
      version: run.version || "",
      elapsedText: run.elapsed || "—",
      buildElapsedSec:
        typeof mon.pipeline?.build_elapsed_sec === "number" ? mon.pipeline.build_elapsed_sec : null,
      buildElapsedText:
        typeof mon.pipeline?.build_elapsed_sec === "number"
          ? fmtEtaDur(mon.pipeline.build_elapsed_sec)
          : run.elapsed || "—",
      sessionUptimeSec: null,
      toolMeta: mon.tool_meta || null,
      jobRole: "full_build",
      scriptLabel: mon.run_name || "run",
      startedAt: Date.now() / 1000,
      progressPct: typeof run.progress_percent === "number" ? run.progress_percent : null,
      eta: mon.eta || run.eta || null,
      pipeline: mon.pipeline || null,
      timing,
      utilization,
      diagnostics,
      reports: (mon.reports || []).map((r) => ({
        name: r.name,
        path: r.path,
        size: r.size,
        kind: "rpt",
        stage: r.stage,
        freshness: r.freshness,
      })),
      phases: (run.phases || []).map((p) => ({
        line: p.lineno ?? p.line ?? 0,
        text: p.text || "",
      })),
      currentPhase: run.current_phase || "",
      logTail: normalizeLogLines(run.tail),
      outputDir: run.directory || "",
      runsDir: run.directory || "",
      logPath: run.log_path || "",
      xprPath: run.project_file || "",
      monitorUrl: mon.url || mon.local_url || mon.view_url || "",
      raw: mon,
    });
  }

  for (const rr of state.remote_runs || []) {
    const rrDirKey = normPathKey(rr.run_dir);
    const rrNameKey = String(rr.run_name || "").trim().toLowerCase();
    if (rrDirKey && localRunKeys.has(`${rrDirKey}|${rrNameKey}`)) {
      continue;
    }
    const fallbackId = `${rr.owner_pid || 0}:${rr.session_id || ""}:${rr.run_name || rr.run_dir || ""}`;
    const uid = `remote:${rr.entry_id || fallbackId}`;
    if (seenUids.has(uid)) continue;
    seenUids.add(uid);

    const logTail = normalizeLogLines(rr.log_tail);
    const repTiming = extractMonitorTiming({ reports: rr.reports || [] });
    const timing =
      rr.timing && rr.timing.parse_status === "ok"
        ? rr.timing
        : repTiming.parse_status === "ok"
          ? repTiming
          : rr.timing || { wns: null, tns: null, whs: null, ths: null, met: null, parse_status: "missing" };

    const rawUtil = rr.utilization || {};
    const hasDirectUtil = Boolean(rawUtil.lut || rawUtil.ff || rawUtil.bram || rawUtil.dsp);
    const utilization = hasDirectUtil ? rawUtil : extractMonitorUtil({ reports: rr.reports || [] });

    const tailDiag = extractIssuesFromTail(logTail);
    const d = rr.diagnostics || {};
    const primaryIssues = pickPrimaryIssues(d);
    const diagnostics = {
      errors: typeof d.errors === "number" ? d.errors : tailDiag.errors,
      critical_warnings:
        typeof d.critical_warnings === "number" ? d.critical_warnings : tailDiag.critical_warnings,
      warnings: typeof d.warnings === "number" ? d.warnings : tailDiag.warnings,
      all_issues: primaryIssues.length ? primaryIssues : tailDiag.all_issues,
      top_issues: Array.isArray(d.top_issues) ? d.top_issues : [],
      warning_items:
        Array.isArray(d.warning_items) && d.warning_items.length
          ? d.warning_items
          : tailDiag.warning_items,
      scope: d.scope || "",
    };

    const projLabel = rr.project_name || basename(rr.xpr_path) || "";
    const title =
      rr.run_name && projLabel
        ? `${rr.run_name} · ${projLabel}`
        : rr.run_name || projLabel || rr.session_id || rr.entry_id || "远程工程构建";
    const status = rr.status || rr.state || (rr.alive ? "connected" : "disconnected");
    const subtitleParts = [rr.session_id || rr.mode || "session", rr.phase || rr.state || status];
    const phases =
      Array.isArray(rr.phases) && rr.phases.length
        ? rr.phases.map((p) => ({ line: p.lineno ?? p.line ?? 0, text: p.text || "" }))
        : inferPhasesFromTail(logTail, rr.phase || "");

    const buildElSec =
      typeof rr.build_elapsed_sec === "number" && Number.isFinite(rr.build_elapsed_sec)
        ? rr.build_elapsed_sec
        : typeof rr.pipeline?.build_elapsed_sec === "number" && Number.isFinite(rr.pipeline.build_elapsed_sec)
          ? rr.pipeline.build_elapsed_sec
          : null;
    const sessUpSec =
      typeof rr.session_uptime_sec === "number" && Number.isFinite(rr.session_uptime_sec)
        ? rr.session_uptime_sec
        : null;
    const realElapsedText =
      buildElSec !== null
        ? fmtEtaDur(buildElSec)
        : typeof rr.elapsed_sec === "number" && Number.isFinite(rr.elapsed_sec)
          ? fmtDuration(rr.elapsed_sec)
          : "—";

    items.push({
      uid,
      category: "run_monitor",
      categoryLabel: "工程构建",
      kindBadge: rr.target_step || rr.mode || "remote",
      clientSource: rr.client || "外部",
      isLocalOwner: false,
      isRemote: true,
      ownerPid: typeof rr.owner_pid === "number" ? rr.owner_pid : null,
      vivadoPid: typeof rr.vivado_pid === "number" ? rr.vivado_pid : null,
      alive: rr.alive !== false,
      sessionId: rr.session_id || "",
      mode: rr.mode || "",
      port: rr.port ?? null,
      title,
      subtitle: subtitleParts.filter(Boolean).join(" · "),
      status,
      top: rr.top || "",
      part: rr.part || "",
      project: rr.project_name || "",
      version: rr.vivado_version || "",
      toolMeta: rr.tool_meta || null,
      jobRole: "session",
      scriptLabel: `${rr.mode || "GUI"} 会话`,
      elapsedText: realElapsedText,
      buildElapsedSec: buildElSec,
      buildElapsedText: buildElSec !== null ? fmtEtaDur(buildElSec) : realElapsedText,
      sessionUptimeSec: sessUpSec,
      startedAt: rr.updated_at || rr.started_at || 0,
      progressPct:
        typeof rr.progress === "number" && Number.isFinite(rr.progress) ? rr.progress : null,
      eta: rr.eta || null,
      pipeline: rr.pipeline || null,
      timing,
      utilization,
      pblockUtilization: rr.pblock_utilization || null,
      pblockUtilizationSource: rr.pblock_utilization_source || "",
      hierUtilReport: rr.hier_utilization_report || "",
      dcpPath: rr.dcp_path || "",
      diagnostics,
      reports: (rr.reports || []).map((r) => ({
        name: r.name || basename(r.path),
        path: r.path || "",
        size: r.size || 0,
        kind: r.kind || "rpt",
        stage: r.stage || "",
        freshness: r.freshness || "",
      })),
      phases,
      currentPhase: rr.phase || "",
      logTail,
      outputDir: rr.run_dir || rr.runs_dir || "",
      runsDir: rr.runs_dir || rr.run_dir || "",
      logPath: rr.log_path || "",
      xprPath: rr.xpr_path || "",
      monitorUrl: rr.monitor_url || "",
      debugUrl: rr.debug_url || "",
      updatedAt: rr.updated_at || null,
      raw: rr,
    });
  }

  for (const job of state.batch_jobs || []) {
    const isOoc = job.kind === "ooc_synth";
    const isRemoteHost = Boolean(job.is_remote_host);
    const isExt = Boolean(job.external);
    const isLocalOwner = job.is_local_owner !== false;
    const role = job.job_role || (isOoc ? "ooc_synth" : "full_build");
    const scriptLabel =
      job.script_label ||
      (isRemoteHost ? `Linux · ${job.remote_host || "remote"}` : basename(job.tcl_path) || (isOoc ? "OOC 综合" : "Batch Tcl"));
    const pipeBuildEl =
      typeof job.pipeline?.build_elapsed_sec === "number" ? job.pipeline.build_elapsed_sec : null;
    const bestEl =
      pipeBuildEl !== null
        ? pipeBuildEl
        : typeof job.elapsed_sec === "number"
          ? job.elapsed_sec
          : null;
    items.push({
      uid: `job:${job.job_id}`,
      jobId: job.job_id,
      category: "batch_job",
      categoryLabel: isRemoteHost ? "远程 Linux" : isExt ? "外部运行" : "Batch / OOC",
      kindBadge: isRemoteHost
        ? `Linux · ${job.remote_host || "remote"}`
        : isExt
          ? isOoc
            ? "外部 OOC"
            : "外部构建"
          : isOoc
            ? "OOC 综合"
            : role === "aux_script"
              ? "辅助脚本"
              : "工程构建",
      isExternal: isExt,
      isRemoteHost,
      remoteHost: job.remote_host || "",
      remoteHandle: job.remote_handle || "",
      remoteState: job.remote_state || "",
      remoteTarget: job.remote_target || "",
      fetchedDir: job.fetched_dir || "",
      canFetch: Boolean(job.can_fetch),
      clientSource: job.client || (isLocalOwner ? localClient : "外部"),
      isLocalOwner,
      isRemote: !isLocalOwner,
      ownerPid: typeof job.owner_pid === "number" ? job.owner_pid : null,
      vivadoPid: typeof job.pid === "number" ? job.pid : null,
      goal: job.goal || "",
      title: job.top || job.project || basename(job.tcl_path) || job.job_id,
      subtitle: isRemoteHost
        ? `${job.remote_host || "linux"} · ${job.remote_target || "bitstream"} · ${job.remote_state || job.status || ""}`
        : `${job.part || job.project || "未指定 Part"} · ${isExt ? `PID ${job.pid}` : job.job_id}`,
      status: job.status || "unknown",
      top: job.top || "",
      part: job.part || "",
      project: job.project || "",
      version: job.vivado_version || "",
      toolMeta: job.tool_meta || null,
      jobRole: role,
      scriptLabel,
      elapsedText: fmtDuration(job.elapsed_sec),
      buildElapsedSec: bestEl,
      buildElapsedText: bestEl !== null ? fmtDuration(bestEl) : fmtDuration(job.elapsed_sec),
      sessionUptimeSec: null,
      startedAt: job.started_at || job.finished_at || 0,
      progressPct: null,
      eta: job.eta || null,
      pipeline: job.pipeline || null,
      timing: job.timing || { wns: null, tns: null, whs: null, ths: null, met: null, parse_status: "missing" },
      utilization: job.utilization || { lut: null, ff: null, bram: null, dsp: null },
      pblockUtilization: job.pblock_utilization || null,
      pblockUtilizationSource: job.pblock_utilization_source || "",
      hierUtilReport: job.hier_utilization_report || "",
      dcpPath: job.dcp_path || "",
      diagnostics: job.diagnostics || { errors: 0, critical_warnings: 0, warnings: 0, all_issues: [], warning_items: [] },
      forensics: job.forensics || null,
      reports: job.reports || [],
      phases: job.phases || [],
      currentPhase: job.current_phase || "",
      logTail: normalizeLogLines(job.log_tail),
      outputDir: job.output_dir || "",
      runsDir: job.runs_dir || "",
      xprPath: job.xpr_path || "",
      logPath: job.log_path || "",
      tclPath: job.tcl_path || "",
      exitCode: job.exit_code,
      pid: job.pid,
      errorMessage: job.error_message || "",
      raw: job,
    });
  }

  for (const insp of state.inspected_targets || []) {
    const kindLabel = insp.kind === "xpr_project" ? "离线 .xpr" : insp.kind === "runs_dir" ? "离线 .runs" : "离线目录";
    const pipeBuildEl =
      typeof insp.pipeline?.build_elapsed_sec === "number" ? insp.pipeline.build_elapsed_sec : null;
    items.push({
      uid: `inspected:${insp.target_path}`,
      targetPath: insp.target_path,
      category: "inspected",
      categoryLabel: "离线目录",
      kindBadge: kindLabel,
      clientSource: insp.client || "",
      title: insp.project || insp.top || basename(insp.target_path),
      subtitle: `${insp.part || "未识别 Part"} · ${basename(insp.target_path)}`,
      status: insp.status || "unknown",
      top: insp.top || "",
      part: insp.part || "",
      project: insp.project || "",
      version: insp.vivado_version || "",
      toolMeta: insp.tool_meta || null,
      jobRole: "inspected",
      scriptLabel: kindLabel,
      elapsedText: pipeBuildEl !== null ? fmtEtaDur(pipeBuildEl) : insp.inspected_at ? fmtTime(insp.inspected_at) : "—",
      buildElapsedSec: pipeBuildEl,
      buildElapsedText: pipeBuildEl !== null ? fmtEtaDur(pipeBuildEl) : "—",
      sessionUptimeSec: null,
      startedAt: insp.inspected_at || 0,
      progressPct: null,
      eta: insp.eta || null,
      pipeline: insp.pipeline || null,
      timing: insp.timing || { wns: null, tns: null, whs: null, ths: null, met: null, parse_status: "missing" },
      utilization: insp.utilization || { lut: null, ff: null, bram: null, dsp: null },
      pblockUtilization: insp.pblock_utilization || null,
      pblockUtilizationSource: insp.pblock_utilization_source || "",
      hierUtilReport: insp.hier_utilization_report || "",
      dcpPath: insp.dcp_path || "",
      diagnostics: insp.diagnostics || { errors: 0, critical_warnings: 0, warnings: 0, all_issues: [], warning_items: [] },
      reports: insp.reports || [],
      phases: insp.phases || [],
      currentPhase: insp.current_phase || "",
      logTail: normalizeLogLines(insp.log_tail),
      outputDir: insp.output_dir || "",
      runsDir: insp.output_dir || "",
      logPath: insp.log_path || "",
      xprPath: insp.xpr_path || "",
      runs: insp.runs || [],
      raw: insp,
    });
  }

  for (const dbg of state.debug_sessions || []) {
    const hw = dbg.hardware || {};
    const ilas = Array.isArray(hw.ilas) ? hw.ilas.length : 0;
    const vios = Array.isArray(hw.vios) ? hw.vios.length : 0;
    items.push({
      uid: `debug:${dbg.session_id}`,
      category: "debug_session",
      categoryLabel: "硬件调试 / ILA",
      kindBadge: `控制权: ${dbg.control || "manual"}`,
      clientSource: dbg.client || "",
      title: `${dbg.session_id} · ${dbg.selection?.device || "未选器件"}`,
      subtitle: `ILA ${ilas} · VIO ${vios} · rev ${dbg.revision ?? 0}`,
      status: dbg.connection || "unobserved",
      top: "",
      part: hw.part || "",
      project: "",
      version: "",
      elapsedText: dbg.observed_at ? fmtTime(dbg.observed_at) : "—",
      progressPct: null,
      eta: null,
      timing: { wns: null, tns: null, whs: null, ths: null, met: null, parse_status: "missing" },
      utilization: { lut: null, ff: null, bram: null, dsp: null },
      diagnostics: {
        errors: dbg.error ? 1 : 0,
        critical_warnings: 0,
        warnings: 0,
        all_issues: dbg.error ? [{ severity: "ERROR", id: "DEBUG", count: 1, line: 0, message: dbg.error }] : [],
        warning_items: [],
      },
      reports: [],
      phases: [],
      currentPhase: "",
      logTail: [],
      outputDir: "",
      logPath: "",
      raw: dbg,
    });
  }

  return items;
}

function parentDirOf(pathStr) {
  if (!pathStr) return "";
  const clean = String(pathStr).replace(/\\/g, "/").replace(/\/+$/, "");
  const idx = clean.lastIndexOf("/");
  return idx > 0 ? clean.slice(0, idx) : "";
}

function deriveProjectKey(item) {
  if (!item || item.category === "debug_session") return "";
  if (item.category === "batch_job" && item.raw?.kind === "ooc_synth" && !item.xprPath && !item.runsDir) {
    return "";
  }
  if (item.xprPath) return `xpr:${normPathKey(item.xprPath)}`;
  if (item.runsDir) {
    const rdNorm = normPathKey(item.runsDir);
    const m = rdNorm.match(/^(.+)\.runs(?:\/[^/]+)?$/);
    if (m) return `xpr:${m[1]}.xpr`;
  }
  if (item.project) return `name:${String(item.project).trim().toLowerCase()}`;
  return "";
}

function findProjectContext(xprPath, runsDir, state) {
  const map = state?.project_contexts;
  if (!map || typeof map !== "object") return null;
  if (xprPath) {
    const k = normPathKey(parentDirOf(xprPath));
    if (k && map[k]) return map[k];
  }
  if (runsDir) {
    const clean = String(runsDir).replace(/\\/g, "/").replace(/\/+$/, "");
    const idx = clean.toLowerCase().indexOf(".runs");
    const runsBase = idx > 0 ? clean.slice(0, idx + 5) : clean;
    const k = normPathKey(parentDirOf(runsBase));
    if (k && map[k]) return map[k];
  }
  return null;
}

function hasAnyUtil(u) {
  return Boolean(u && (u.lut || u.ff || u.bram || u.dsp || u.uram));
}

function buildWorkbenchCards(rawItems, state) {
  const projMap = new Map();
  const standaloneCards = [];

  for (const item of rawItems) {
    if (item.category === "debug_session") {
      standaloneCards.push({
        uid: item.uid,
        cardGroup: "debug",
        title: item.title,
        subtitle: item.subtitle,
        status: item.status,
        clientSource: item.clientSource,
        part: item.part,
        top: item.top,
        project: item.project,
        version: item.version,
        toolMeta: item.toolMeta || null,
        timing: item.timing,
        eta: item.eta,
        pipeline: item.pipeline,
        elapsedText: item.elapsedText,
        badgeText: "",
        guiLive: false,
        members: [item],
        primaryItem: item,
        projectGroup: null,
      });
      continue;
    }

    const pkey = deriveProjectKey(item);
    if (!pkey) {
      const isOoc = item.category === "batch_job" && item.raw?.kind === "ooc_synth";
      standaloneCards.push({
        uid: item.uid,
        cardGroup: isOoc ? "ooc" : item.category === "inspected" ? "inspected" : "ooc",
        title: item.title,
        subtitle: `${item.toolMeta?.display || (item.version ? `Vivado ${item.version}` : "")}${item.part ? ` · ${item.part}` : ""}`.replace(/^ · /, "") || item.subtitle,
        status: item.status,
        clientSource: item.clientSource,
        part: item.part,
        top: item.top,
        project: item.project,
        version: item.version,
        toolMeta: item.toolMeta || null,
        timing: item.timing,
        eta: item.eta,
        pipeline: item.pipeline,
        elapsedText: item.buildElapsedText || item.elapsedText,
        badgeText: item.isExternal ? (isOoc ? "外部 OOC" : "外部") : isOoc ? "OOC" : item.kindBadge || "",
        guiLive: false,
        members: [item],
        primaryItem: item,
        projectGroup: null,
      });
      continue;
    }

    if (!projMap.has(pkey)) {
      projMap.set(pkey, []);
    }
    projMap.get(pkey).push(item);
  }

  const projectCards = [];
  for (const [pkey, members] of projMap.entries()) {
    const sorted = [...members].sort((a, b) => (b.startedAt || 0) - (a.startedAt || 0));
    const fullBuilds = sorted.filter((m) => m.category === "batch_job" && m.jobRole !== "aux_script");
    const auxScripts = sorted.filter((m) => m.category === "batch_job" && m.jobRole === "aux_script");
    const liveSessions = sorted.filter((m) => m.category === "run_monitor");
    const liveSession = liveSessions.find((m) => m.alive) || liveSessions[0] || null;
    const inspectedItem = sorted.find((m) => m.category === "inspected") || null;

    // Effective Primary View: running > latest full_build > liveSession > inspected > latest aux
    const runningItem = sorted.find((m) => statusBucket(m.status) === "running") || null;
    const primaryItem =
      runningItem ||
      fullBuilds[0] ||
      liveSession ||
      inspectedItem ||
      auxScripts[0] ||
      sorted[0];

    // Merge best project-level metadata across all members
    const bestProj =
      sorted.find((m) => m.project)?.project ||
      basename(sorted.find((m) => m.xprPath)?.xprPath).replace(/\.xpr$/i, "") ||
      primaryItem.title;
    const isCanonicalPart = (p) => {
      const s = String(p || "").trim();
      if (!s) return false;
      if (/^(?:jfm|fmql|fmk|fmp|fms)|_(?:fmk|fmp|jfm)/i.test(s)) return true;
      return /^(?:xc|xq|xa)/i.test(s) && /-\d+[a-z0-9-]*$/i.test(s);
    };
    const bestTop = primaryItem.top || sorted.find((m) => m.top)?.top || "";
    const bestPart =
      (isCanonicalPart(primaryItem.part) ? primaryItem.part : "") ||
      sorted.find((m) => isCanonicalPart(m.part))?.part ||
      primaryItem.part ||
      sorted.find((m) => m.part)?.part ||
      "";
    const bestVer = primaryItem.version || sorted.find((m) => m.version)?.version || "";
    const bestToolMeta =
      sorted.find((m) => m.toolMeta?.version && m.toolMeta?.family && isCanonicalPart(m.toolMeta?.part_canonical || m.part))?.toolMeta ||
      sorted.find((m) => m.toolMeta?.version && m.toolMeta?.family)?.toolMeta ||
      sorted.find((m) => m.toolMeta?.version)?.toolMeta ||
      primaryItem.toolMeta ||
      sorted.find((m) => m.toolMeta)?.toolMeta ||
      null;
    const bestXpr = sorted.find((m) => m.xprPath)?.xprPath || "";
    const bestRuns = sorted.find((m) => m.runsDir)?.runsDir || "";
    const bestClient = primaryItem.clientSource || sorted.find((m) => m.clientSource)?.clientSource || "";
    const projectContext = findProjectContext(bestXpr, bestRuns, state);

    const toolDisp = bestToolMeta?.display || (bestVer ? `Vivado ${bestVer}` : "Vivado");
    const subParts = [toolDisp, bestPart || bestTop].filter(Boolean);
    const guiLive = Boolean(liveSession && liveSession.alive);
    const badgeParts = [];
    if (guiLive) badgeParts.push("GUI");
    if (fullBuilds.length > 0) badgeParts.push(`${fullBuilds.length}构建`);
    else if (auxScripts.length > 0) badgeParts.push(`${auxScripts.length}脚本`);

    const projUid = `proj:${pkey}`;
    projectCards.push({
      uid: projUid,
      cardGroup: "project",
      title: bestProj,
      subtitle: subParts.join(" · ") || primaryItem.subtitle,
      status: primaryItem.status,
      clientSource: bestClient,
      part: bestPart,
      top: bestTop,
      project: bestProj,
      version: bestVer,
      toolMeta: bestToolMeta,
      xprPath: bestXpr,
      runsDir: bestRuns,
      timing: primaryItem.timing,
      eta: primaryItem.eta,
      pipeline: primaryItem.pipeline,
      elapsedText: primaryItem.buildElapsedText || primaryItem.elapsedText || "—",
      badgeText: badgeParts.join(" · "),
      guiLive,
      members: sorted,
      primaryItem,
      projectGroup: {
        projUid,
        projectName: bestProj,
        top: bestTop,
        part: bestPart,
        version: bestVer,
        toolMeta: bestToolMeta,
        xprPath: bestXpr,
        runsDir: bestRuns,
        fullBuilds,
        auxScripts,
        liveSession,
        inspectedItem,
        projectContext,
        primaryRunUid: primaryItem.uid,
      },
    });
  }

  return [...projectCards, ...standaloneCards];
}

function resolveCardItem(card) {
  if (!card) return null;
  const pg = card.projectGroup;
  if (!pg) {
    return {
      ...card.primaryItem,
      _cardUid: card.uid,
      _projectGroup: null,
    };
  }
  const chosenUid = ui.selectedRunByProj[card.uid];
  const base =
    (chosenUid && card.members.find((m) => m.uid === chosenUid)) || card.primaryItem;
  const sessionUptimeSec =
    base.sessionUptimeSec ?? (pg.liveSession?.alive ? pg.liveSession.sessionUptimeSec : null);
  const bestMemberPart =
    base.part && /^(?:xc|xq|xa|jfm|fmql|fmk|fmp)/i.test(base.part) && /-\d/i.test(base.part)
      ? base.part
      : pg.part || base.part;
  const bestMemberTm =
    base.toolMeta?.version && base.toolMeta?.part_canonical === bestMemberPart
      ? base.toolMeta
      : pg.toolMeta || base.toolMeta;
  const fallbackHier =
    base.hierUtilReport ||
    (base.jobRole === "session" ? pg.fullBuilds?.find((b) => b.hierUtilReport)?.hierUtilReport : "") ||
    "";
  const fallbackDcp =
    base.dcpPath ||
    pg.liveSession?.dcpPath ||
    pg.fullBuilds?.find((b) => b.dcpPath)?.dcpPath ||
    "";
  return {
    ...base,
    title: pg.projectName || base.title,
    project: base.project || pg.projectName,
    top: base.top || pg.top,
    part: bestMemberPart,
    version: base.version || pg.version,
    toolMeta: bestMemberTm,
    hierUtilReport: fallbackHier,
    dcpPath: fallbackDcp,
    xprPath: base.xprPath || pg.xprPath,
    runsDir: base.runsDir || pg.runsDir,
    sessionUptimeSec,
    _cardUid: card.uid,
    _activeRunUid: base.uid,
    _projectGroup: pg,
  };
}

function updateSummaryAndStatus(cards) {
  let running = 0;
  let completed = 0;
  let failed = 0;
  for (const card of cards) {
    const b = statusBucket(card.status);
    if (b === "running") running += 1;
    else if (b === "completed") completed += 1;
    else if (b === "failed") failed += 1;
  }
  byId("cnt-all").textContent = String(cards.length);
  byId("cnt-running").textContent = String(running);
  byId("cnt-completed").textContent = String(completed);
  byId("cnt-failed").textContent = String(failed);

  for (const chip of document.querySelectorAll("#summary-chips .filter-chip")) {
    chip.dataset.active = ui.statusFilter === chip.dataset.filter ? "true" : "false";
  }

  renderClientFilters(cards);

  const finishedBatchCount = (ui.state?.batch_jobs || []).filter((j) => j.status !== "running").length;
  const footerActs = byId("sidebar-footer-actions");
  if (footerActs) footerActs.hidden = finishedBatchCount === 0;

  const installsCount = (ui.state?.vivado_installs?.installations || []).length;
  const sessionsCount = (ui.state?.sessions || []).length;
  renderSystemStatusBar(installsCount, sessionsCount);

  renderLocalWebStatus();
  renderBackendReloadPill();
  updateDynamicIsland(cards, { running, completed, failed, installsCount });
}

function renderBackendReloadPill() {
  const btn = byId("btn-reload-backend");
  if (!btn) return;
  const bs = ui.state?.backend_status;
  if (!bs || !bs.code_stale) {
    btn.hidden = true;
    return;
  }
  // 独立常驻 Web 控制台在空闲时自动无感热重启，不在顶栏常驻黄色按钮干扰视图
  if (bs.standalone && bs.auto_reload !== false) {
    if (!bs.busy) {
      btn.hidden = true;
      return;
    }
    btn.hidden = false;
    btn.disabled = true;
    btn.textContent = "待空闲自动更新";
    btn.title = `活跃任务中暂缓自动重启：${bs.busy_reason || ""}`;
    return;
  }
  const canSelfRestart = Boolean(bs.proxy_managed || bs.standalone);
  btn.hidden = false;
  btn.disabled = Boolean(bs.busy || !canSelfRestart);
  btn.textContent = bs.busy
    ? "待空闲重载"
    : bs.standalone
      ? "新版可用 · 重启控制台"
      : bs.proxy_managed
        ? "后端已更新 · 重载"
        : "已更新 · 需刷新MCP";
  btn.title = bs.busy
    ? `活跃任务中暂缓重启：${bs.busy_reason || ""}`
    : bs.standalone
      ? "点击平滑重启独立常驻控制台并加载新版代码（不影响任何 AI 客户端）"
      : bs.proxy_managed
        ? "点击无感热重载 Python 后端（无需重启宿主）"
        : "当前直连模式，刷新一次客户端 MCP 后即可免重启热重载";
}

function renderClientFilters(items) {
  const bar = byId("client-filter-bar");
  if (!bar) return;

  const counts = new Map();
  for (const item of items) {
    if (!item.clientSource) continue;
    counts.set(item.clientSource, (counts.get(item.clientSource) || 0) + 1);
  }
  const clients = [...counts.keys()];
  if (clients.length <= 1) {
    ui.clientFilter = "";
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }

  if (ui.clientFilter && !counts.has(ui.clientFilter)) {
    ui.clientFilter = "";
  }

  const pills = [
    `<button type="button" class="filter-chip client-chip" data-client="" data-active="${ui.clientFilter === "" ? "true" : "false"}">全部来源</button>`,
    ...clients.map(
      (c) =>
        `<button type="button" class="filter-chip client-chip" data-client="${escapeHtml(c)}" data-active="${ui.clientFilter === c ? "true" : "false"}">${escapeHtml(c)} <strong>${counts.get(c)}</strong></button>`
    ),
  ];
  bar.hidden = false;
  bar.innerHTML = pills.join("");
}

function renderSystemStatusBar(installsCount, sessionsCount) {
  const sys = ui.state?.system;
  const sysWrap = byId("sb-sys-wrap");
  const ramFill = byId("sb-ram-fill");
  const ramText = byId("sb-ram-text");
  const orphanBtn = byId("btn-sb-orphans");
  const sbVivado = byId("sb-vivado");

  const hasMem = Boolean(sys && typeof sys.ram_total_gb === "number" && sys.ram_total_gb > 0);
  if (sysWrap && ramFill && ramText && hasMem) {
    const used = Number(sys.ram_used_gb || 0);
    const total = Number(sys.ram_total_gb || 0);
    const avail = Number(sys.ram_avail_gb || 0);
    const pct =
      typeof sys.ram_pct === "number" && Number.isFinite(sys.ram_pct)
        ? sys.ram_pct
        : total > 0
          ? (used / total) * 100
          : 0;
    const vivCount = Number(sys.vivado_count || 0);
    const edaCount = Number(sys.eda_count || 0);
    const totalFmt = Number.isInteger(total) ? String(total) : total.toFixed(1);
    const level = pct >= 85 ? "crit" : pct >= 75 ? "warn" : "normal";

    sysWrap.hidden = false;
    sysWrap.dataset.level = level;
    ramFill.style.width = `${Math.max(0, Math.min(100, pct)).toFixed(1)}%`;
    const conc = ui.state?.concurrency || null;
    const activeProjCount = Number(conc?.active_count || 0);
    const parallelSuffix =
      conc && activeProjCount > 0
        ? conc.can_start_other_project
          ? ` · 其他工程可并行 (-jobs ${conc.recommended_jobs || 2})`
          : " · 内存偏紧暂缓双开"
        : "";
    const fullText = `RAM ${used.toFixed(1)}/${totalFmt} GB (${Math.round(pct)}%) · ${vivCount} Vivado${parallelSuffix}`;
    const compactText = `RAM ${Math.round(pct)}% · ${vivCount}V`;
    ramText.innerHTML = `<span class="sb-ram-full">${escapeHtml(fullText)}</span><span class="sb-ram-compact">${escapeHtml(compactText)}</span>`;
    const concTip = conc?.reason ? ` · ${conc.reason}` : "";
    sysWrap.title = `主机内存 ${used.toFixed(1)} / ${total.toFixed(1)} GB (${pct.toFixed(1)}%) · 可用 ${avail.toFixed(1)} GB · ${vivCount} Vivado / ${edaCount} EDA${concTip}`;
    if (sbVivado) sbVivado.hidden = true;
  } else {
    if (sysWrap) sysWrap.hidden = true;
    if (sbVivado) {
      sbVivado.hidden = false;
      sbVivado.textContent = `${installsCount} 个 Vivado · ${sessionsCount} 个会话`;
    }
  }

  if (orphanBtn) {
    const inv = getCombinedProcessInventory();
    const orphanCount = inv.orphans.length;
    if (orphanCount > 0) {
      orphanBtn.hidden = false;
      orphanBtn.textContent = `${orphanCount} 残留`;
      orphanBtn.title = `发现 ${orphanCount} 个疑似残留 Vivado/Vitis 进程（约 ${Math.round(inv.orphanRamMb)} MB），点击打开体检与一键清理`;
    } else if (inv.managed.length + inv.gui.length > 0) {
      orphanBtn.hidden = false;
      orphanBtn.textContent = `${inv.managed.length + inv.gui.length} 活跃`;
      orphanBtn.title = "点击打开全局 EDA 进程体检面板";
    } else {
      orphanBtn.hidden = true;
    }
  }
  renderOrphanAlertBar();
  if (ui.guardianOpen) renderProcessGuardian();
}

function getCombinedProcessInventory() {
  const byPid = new Map();
  for (const p of ui.state?.system?.eda_processes || []) {
    if (!p || !p.pid) continue;
    const pid = Number(p.pid);
    const tier =
      p.tier ||
      (p.is_orphan
        ? "orphan"
        : p.owner_client === "GUI" || p.owner_client === "Vivado GUI" || p.has_window
          ? "gui"
          : "managed");
    byPid.set(pid, {
      pid,
      name: p.name || "vivado",
      source: "vivado",
      tier,
      client: p.owner_client || (tier === "orphan" ? "无主残留" : "外部"),
      label: p.associated_label || p.mode || "",
      ramMb: Number(p.rss_mb) || 0,
      killable: Boolean(p.killable !== false && tier === "orphan"),
      exePath: p.exe_path || "",
    });
  }
  for (const p of ui.vitisState?.system?.vitis_processes || []) {
    if (!p || !p.pid) continue;
    const pid = Number(p.pid);
    const existing = byPid.get(pid);
    const tier =
      p.tier ||
      (p.is_orphan
        ? "orphan"
        : p.client === "Vitis GUI" || p.has_window
          ? "gui"
          : "managed");
    if (existing) {
      if (existing.tier !== "managed" && tier === "managed") existing.tier = "managed";
      if (!existing.killable && p.killable && tier === "orphan") existing.killable = true;
      continue;
    }
    byPid.set(pid, {
      pid,
      name: p.name || "vitis",
      source: "vitis",
      tier,
      client: p.client || (tier === "orphan" ? "无主残留" : "外部"),
      label: p.workspace_hint || p.role || "",
      ramMb: Number(p.ram_mb) || 0,
      killable: Boolean(p.killable && tier === "orphan"),
      exePath: p.exe_path || "",
    });
  }
  const all = Array.from(byPid.values());
  const orphans = all.filter((x) => x.tier === "orphan" && x.killable);
  const managed = all.filter((x) => x.tier === "managed");
  const gui = all.filter((x) => x.tier === "gui");
  const orphanRamMb = orphans.reduce((a, b) => a + b.ramMb, 0);
  return { all, orphans, managed, gui, orphanRamMb };
}

function getOrphanSummary() {
  const inv = getCombinedProcessInventory();
  return { count: inv.orphans.length, ramMb: inv.orphanRamMb, orphans: inv.orphans };
}

function renderOrphanAlertBar() {
  const bar = byId("orphan-alert-bar");
  if (!bar) return;
  const { count, ramMb } = getOrphanSummary();
  if (count <= 0) {
    bar.hidden = true;
    bar.innerHTML = "";
    return;
  }
  const ramTxt = ramMb >= 1024 ? `${(ramMb / 1024).toFixed(1)} GB` : `${Math.round(ramMb)} MB`;
  const btnLbl = ui.cleaningOrphans
    ? "正在清理…"
    : ui.pendingCleanOrphans
      ? `确认清理这 ${count} 个残留?`
      : "一键清理全部残留";
  bar.hidden = false;
  bar.innerHTML = `
    <div class="orphan-alert-left">
      <span class="led led-warn"></span>
      <span>检测到 <strong>${count}</strong> 个后台疑似残留 Vivado / EDA 进程${ramMb >= 1 ? `（共占约 <strong class="mono">${escapeHtml(ramTxt)}</strong> 内存，长期堆积会拖慢系统）` : ""}</span>
    </div>
    <div class="orphan-alert-acts">
      <button type="button" class="btn sm" id="btn-orphan-bar-view">查看明细</button>
      <button type="button" class="btn sm destructive${ui.pendingCleanOrphans || ui.cleaningOrphans ? " confirming" : ""}" id="btn-orphan-bar-clean"${ui.cleaningOrphans ? " disabled" : ""}>${escapeHtml(btnLbl)}</button>
    </div>
  `;
  byId("btn-orphan-bar-view")?.addEventListener("click", () => {
    ui.activeTab = "sessions";
    renderAll();
  });
  byId("btn-orphan-bar-clean")?.addEventListener("click", handleKillAllOrphansClick);
}

function getLocalWebInfo() {
  const lw = ui.state?.local_web;
  let url =
    lw && lw.running !== false && typeof lw.url === "string" && lw.url
      ? lw.url
      : typeof ui.state?.url === "string"
        ? ui.state.url
        : "";
  let hostPort = lw && typeof lw.host_port === "string" && lw.host_port ? lw.host_port : "";
  if (!url && ui.transportMode === "http" && window.location.hostname === "127.0.0.1") {
    url = `${window.location.origin}/`;
    hostPort = window.location.host;
  }
  if (url && !hostPort) {
    try {
      hostPort = new URL(url).host;
    } catch {
      hostPort = "";
    }
  }
  const running = Boolean(url && (lw ? lw.running !== false : true));
  const standalone = Boolean(lw?.standalone || ui.state?.backend_status?.standalone);
  const sb = byId("sb-transport");
  if (sb && ui.transportMode === "http") {
    sb.textContent = "本机服务";
  }
  return {
    running,
    url: running ? url : "",
    hostPort: running ? hostPort : "",
    sharedHub: Boolean(lw?.shared_hub),
    standalone,
    preferredPort: lw?.preferred_port || null,
    error: lw?.error || "",
  };
}

function collectLocalServices() {
  const info = getLocalWebInfo();
  const seenUrls = new Set();
  const list = [
    {
      id: "console",
      kind: "console",
      title: "Vivado 控制台",
      badge: ui.transportMode === "http" ? "Local Web" : "MCP App",
      sharedHub: info.sharedHub,
      status: info.running ? "completed" : "idle",
      statusLabel: info.running ? "运行中" : "未启动",
      url: info.url,
      error: info.error,
    },
  ];
  if (info.url) seenUrls.add(info.url);

  for (const mon of ui.state?.run_monitors || []) {
    const url = mon?.url || mon?.local_url || mon?.view_url || "";
    if (typeof url === "string" && url.startsWith("http://127.0.0.1:") && !seenUrls.has(url)) {
      seenUrls.add(url);
      list.push({
        id: `mon:${mon.session_id || ""}:${mon.run_name || ""}:${mon.target_step || ""}`,
        kind: "monitor",
        title: `运行观察 · ${mon.run_name || "run"}`,
        badge: `${mon.session_id || "default"} · ${mon.target_step || "monitor"}`,
        status: "completed",
        statusLabel: "运行中",
        url,
        error: "",
      });
    }
  }
  for (const dbg of ui.state?.debug_sessions || []) {
    const url = dbg?.url || dbg?.local_url || dbg?.view_url || "";
    if (typeof url === "string" && url.startsWith("http://127.0.0.1:") && !seenUrls.has(url)) {
      seenUrls.add(url);
      list.push({
        id: `dbg:${dbg.session_id || ""}`,
        kind: "debug",
        title: `硬件调试面板 · ${dbg.session_id || "default"}`,
        badge: "ILA / VIO",
        status: "completed",
        statusLabel: "运行中",
        url,
        error: "",
      });
    }
  }
  for (const rr of ui.state?.remote_runs || []) {
    const monUrl = rr?.monitor_url || "";
    if (typeof monUrl === "string" && monUrl.startsWith("http://127.0.0.1:") && !seenUrls.has(monUrl)) {
      seenUrls.add(monUrl);
      list.push({
        id: `rmon:${rr.entry_id || rr.session_id || ""}`,
        kind: "monitor",
        title: `远程运行观察 · ${rr.run_name || rr.project_name || "run"}`,
        badge: `${rr.client || "外部"} · ${rr.target_step || "monitor"}`,
        status: "completed",
        statusLabel: "运行中",
        url: monUrl,
        error: "",
      });
    }
    const dbgUrl = rr?.debug_url || "";
    if (typeof dbgUrl === "string" && dbgUrl.startsWith("http://127.0.0.1:") && !seenUrls.has(dbgUrl)) {
      seenUrls.add(dbgUrl);
      list.push({
        id: `rdbg:${rr.entry_id || rr.session_id || ""}`,
        kind: "debug",
        title: `远程调试面板 · ${rr.session_id || "default"}`,
        badge: `${rr.client || "外部"} · ILA / VIO`,
        status: "completed",
        statusLabel: "运行中",
        url: dbgUrl,
        error: "",
      });
    }
  }
  return list;
}

function renderLocalWebStatus() {
  const tr = byId("sb-transport");
  const wrap = byId("sb-local-wrap");
  const copyBtn = byId("btn-sb-copy-url");
  const addrEl = byId("sb-local-addr");
  const sharedEl = byId("sb-shared-badge");
  const copiedEl = byId("sb-local-copied");
  const openBtn = byId("btn-sb-open-browser");
  if (!wrap || !copyBtn || !addrEl || !copiedEl || !openBtn) return;

  const info = getLocalWebInfo();
  if (!info.running || !info.hostPort) {
    if (tr) tr.hidden = false;
    wrap.hidden = true;
    openBtn.hidden = true;
    return;
  }

  if (tr) tr.hidden = ui.transportMode === "http";
  wrap.hidden = false;
  addrEl.textContent = info.hostPort;
  if (sharedEl) {
    sharedEl.hidden = !info.sharedHub;
    if (info.sharedHub) {
      sharedEl.title = "当前正共享跨智能体统一本地控制台枢纽";
    }
  }
  copyBtn.title = info.sharedHub
    ? `点击复制 ${info.url}（多智能体共享控制台枢纽）`
    : `点击复制 ${info.url}`;
  copyBtn.dataset.copied = ui.localUrlCopied ? "true" : "false";
  copiedEl.hidden = !ui.localUrlCopied;
  openBtn.hidden = ui.transportMode !== "mcp";
}

function updateDynamicIsland(items, counts) {
  const island = byId("dynamic-island");
  const titleEl = byId("island-title");
  const detailEl = byId("island-detail");
  const meterEl = byId("island-meter");
  const badgeEl = byId("island-badge");
  if (!island || !titleEl || !detailEl || !meterEl || !badgeEl) return;

  const { running, completed, failed, installsCount } = counts;
  const activeItem = items.find((i) => i.uid === ui.selectedUid) || null;
  const runningItems = items.filter((i) => statusBucket(i.status) === "running");
  const failedItems = items.filter((i) => statusBucket(i.status) === "failed");

  island.classList.remove("idle", "online", "running", "alert", "warn");
  island.title = "点击跳转到运行中任务或刷新状态";

  let badgeSource = null;

  if (ui.connState === "error") {
    island.classList.add("alert");
    titleEl.textContent = "同步失败";
    detailEl.textContent = "点击立即重连";
    meterEl.hidden = true;
    meterEl.classList.remove("live");
    badgeEl.hidden = true;
    return;
  }

  if (running > 0) {
    island.classList.add("running");
    const runningClients = [];
    for (const r of runningItems) {
      if (r.clientSource && !runningClients.includes(r.clientSource)) {
        runningClients.push(r.clientSource);
      }
    }
    const runItem =
      (activeItem && statusBucket(activeItem.status) === "running" ? activeItem : null) ||
      runningItems[0];
    titleEl.textContent = `${running} 运行中`;
    if (runningClients.length > 1) {
      detailEl.textContent = runningClients.join("/");
      island.title = runningItems
        .map((r) => `${r.clientSource ? `[${r.clientSource}] ` : ""}${r.title}`)
        .join(" | ");
      if (activeItem && statusBucket(activeItem.status) === "running") {
        badgeSource = activeItem;
      } else {
        badgeSource =
          runningItems.find(
            (r) => r.timing?.parse_status === "ok" && typeof r.timing.wns === "number"
          ) || null;
      }
    } else if (runItem) {
      const prefix =
        runItem.clientSource && runItem.clientSource !== "本会话" ? `${runItem.clientSource} · ` : "";
      detailEl.textContent = `${prefix}${runItem.title}${runItem.currentPhase ? ` · ${runItem.currentPhase}` : ""}`;
      badgeSource = runItem;
    } else {
      detailEl.textContent = `${completed} 完成 · ${failed} 异常`;
    }
    meterEl.hidden = false;
    meterEl.classList.add("live");
  } else if (failed > 0) {
    const alertItem =
      (activeItem && statusBucket(activeItem.status) === "failed" ? activeItem : null) ||
      failedItems.find((i) => WATCH_ALERT_TONES[String(i.status || "").toLowerCase()]) ||
      failedItems[0] ||
      null;
    const alertStatus = String(alertItem?.status || "").toLowerCase();
    const alertTone = WATCH_ALERT_TONES[alertStatus] || "";
    const allWarnOnly =
      failedItems.length > 0 &&
      failedItems.every((i) => {
        const st = String(i.status || "").toLowerCase();
        return st === "stalled" || st === "timeout" || st === "cancelled";
      });
    island.classList.add("alert");
    if (allWarnOnly) island.classList.add("warn");
    titleEl.textContent =
      failed === 1 && alertTone
        ? `1 ${STATUS_LABELS[alertStatus] || "异常"}`
        : `${failed} 异常`;
    if (alertItem) {
      const prefix =
        alertItem.clientSource && alertItem.clientSource !== "本会话"
          ? `${alertItem.clientSource} · `
          : "";
      detailEl.textContent = `${prefix}${alertItem.title}${completed > 0 ? ` · ${completed} 完成` : ""}`;
      badgeSource = alertItem;
    } else {
      detailEl.textContent = completed > 0 ? `${completed} 完成 · 点击刷新` : "检查告警与日志";
      badgeSource = null;
    }
    meterEl.hidden = true;
    meterEl.classList.remove("live");
  } else if (items.length > 0) {
    island.classList.add("online");
    titleEl.textContent = completed > 0 ? `${completed} 完成` : `${items.length} 目标`;
    detailEl.textContent = activeItem ? activeItem.title : "全部就绪";
    badgeSource = activeItem;
    meterEl.hidden = true;
    meterEl.classList.remove("live");
  } else {
    island.classList.add("idle");
    titleEl.textContent = "就绪";
    detailEl.textContent = ui.state
      ? `${installsCount} 个本地 Vivado · 零 Token`
      : "正在连接控制台";
    meterEl.hidden = true;
    meterEl.classList.remove("live");
  }

  const badgeStatus = String(badgeSource?.status || "").toLowerCase();
  const badgeEta = badgeSource?.eta;
  const badgeIsRunning = Boolean(badgeSource && statusBucket(badgeSource.status) === "running");
  if (badgeSource?.timing?.parse_status === "ok" && typeof badgeSource.timing.wns === "number") {
    badgeEl.hidden = false;
    badgeEl.textContent = `WNS ${fmtSlack(badgeSource.timing.wns)}ns`;
    badgeEl.dataset.tone = badgeSource.timing.met ? "ok" : "fail";
  } else if (badgeIsRunning && badgeEta) {
    if (badgeEta.overrun) {
      badgeEl.hidden = false;
      badgeEl.textContent = `超出 +${fmtShortDur(badgeEta.overrun_sec)}`;
      badgeEl.dataset.tone = "warn";
    } else if (badgeEta.has_history && typeof badgeEta.estimated_pct === "number") {
      badgeEl.hidden = false;
      badgeEl.textContent = `~${Math.round(badgeEta.estimated_pct)}%`;
      badgeEl.dataset.tone = "running";
    } else if (Number(badgeEta.total_steps || 0) > 0) {
      badgeEl.hidden = false;
      badgeEl.textContent = `阶段 ${etaCurrentStepNumber(badgeEta)}/${Number(badgeEta.total_steps)}`;
      badgeEl.dataset.tone = "neutral";
    } else {
      badgeEl.hidden = true;
    }
  } else if (running === 0 && failed > 1 && WATCH_ALERT_TONES[badgeStatus]) {
    badgeEl.hidden = false;
    badgeEl.textContent = STATUS_LABELS[badgeStatus] || badgeStatus;
    badgeEl.dataset.tone = WATCH_ALERT_TONES[badgeStatus] === "warn" ? "warn" : "fail";
  } else if (items.length > 0 && running > 0 && completed > 0) {
    badgeEl.hidden = false;
    badgeEl.textContent = `${completed} 完成`;
    badgeEl.dataset.tone = "neutral";
  } else {
    badgeEl.hidden = true;
  }
}

function renderRail(items) {
  const railEl = byId("rail-list");
  if (!railEl) return;

  const query = ui.railSearch.trim().toLowerCase();
  const filtered = items.filter((item) => {
    if (ui.statusFilter && statusBucket(item.status) !== ui.statusFilter) return false;
    if (ui.clientFilter && item.clientSource !== ui.clientFilter) return false;
    if (!query) return true;
    const haystack = `${item.title} ${item.subtitle} ${item.part} ${item.top} ${item.project} ${item.clientSource} ${item.status}`.toLowerCase();
    return haystack.includes(query);
  });

  if (!filtered.length) {
    railEl.innerHTML = `<p class="rail-empty">${items.length ? "没有匹配过滤条件的条目。" : "暂无运行或检视条目。"}</p>`;
    return;
  }

  const groupOrder = [
    ["project", "我的工程"],
    ["ooc", "单模块评估 (OOC)"],
    ["inspected", "离线检视"],
    ["debug", "硬件调试 / ILA"],
  ];

  const titleCounts = new Map();
  for (const it of filtered) {
    const k = String(it.title || "");
    titleCounts.set(k, (titleCounts.get(k) || 0) + 1);
  }
  const wtLabelOf = (it) => {
    const raw = String(it.xprPath || it.runsDir || it.outputDir || "").replace(/\\/g, "/");
    const parts = raw.split("/").filter(Boolean);
    const idx = parts.findIndex((p) => p.toLowerCase() === "04_project" || p.toLowerCase() === "project");
    if (idx > 0) return parts[idx - 1];
    if (parts.length >= 3) return parts[parts.length - 3];
    return "";
  };

  const html = [];
  for (const [grp, label] of groupOrder) {
    const groupItems = filtered.filter((i) => i.cardGroup === grp);
    if (!groupItems.length) continue;
    html.push(`<div class="rail-group">`);
    html.push(`<div class="rail-group-title"><span>${escapeHtml(label)}</span><span>${groupItems.length}</span></div>`);
    html.push(`<div class="rail-cards">`);
    for (const item of groupItems) {
      const selected = item.uid === ui.selectedUid ? "true" : "false";
      const dupTitle = (titleCounts.get(String(item.title || "")) || 0) > 1;
      const wtLabel = dupTitle ? wtLabelOf(item) : "";
      const wtHtml = wtLabel
        ? `<span class="nav-wt-tag mono" title="${escapeHtml(wtLabel)}">${escapeHtml(wtLabel)}</span>`
        : "";
      const sLower = String(item.status || "").toLowerCase();
      const isRunning = statusBucket(item.status) === "running";
      const alertTone = WATCH_ALERT_TONES[sLower] || "";
      const hasTiming = item.timing && item.timing.parse_status === "ok" && typeof item.timing.wns === "number";
      const alertLabel = !hasTiming && alertTone ? STATUS_LABELS[sLower] || "" : "";
      const eta = item.eta;
      let wnsText = hasTiming ? `${fmtSlack(item.timing.wns)}` : alertLabel || "—";
      let metAttr = hasTiming
        ? item.timing.met
          ? "true"
          : "false"
        : alertTone === "warn"
          ? "warn"
          : alertTone === "crit"
            ? "false"
            : "na";
      const pipe = item.pipeline;
      if (!hasTiming && !alertLabel && isRunning) {
        if (eta?.overrun) {
          wnsText = `+${fmtShortDur(eta.overrun_sec)}`;
          metAttr = "warn";
        } else if (typeof pipe?.progress_pct === "number") {
          wnsText = `~${Math.round(pipe.progress_pct)}%`;
          metAttr = "running";
        } else if (eta?.has_history && typeof eta.estimated_pct === "number") {
          wnsText = `~${Math.round(eta.estimated_pct)}%`;
          metAttr = "running";
        } else if (Number(eta?.total_steps || 0) > 0) {
          wnsText = `${Number(eta.completed_steps || 0)}/${Number(eta.total_steps)}`;
          metAttr = "running";
        }
      }
      const led = ledClass(item.status, item.timing);
      const alertAttr = alertTone ? ` data-alert="${escapeHtml(alertTone)}"` : "";
      const liveHint = isRunning && pipe?.headline ? pipe.headline.replace(/^正在执行：/, "") : "";
      const subText = liveHint
        ? liveHint
        : hasTiming && alertTone && STATUS_LABELS[sLower]
          ? `${STATUS_LABELS[sLower]} · ${item.subtitle}`
          : item.subtitle;
      const clientPill = renderClientPill(item.clientSource);
      const countBadge = item.badgeText
        ? `<span class="nav-card-badge"${item.guiLive ? ' data-live="true"' : ""}>${escapeHtml(item.badgeText)}</span>`
        : "";
      const barPct =
        isRunning && typeof pipe?.progress_pct === "number"
          ? pipe.progress_pct
          : isRunning && eta?.has_history && typeof eta.estimated_pct === "number"
            ? eta.estimated_pct
            : null;
      const miniBar =
        barPct !== null
          ? `<span class="nav-card-eta-track"${eta?.overrun ? ' data-overrun="true"' : ""} aria-hidden="true"><span class="nav-card-eta-fill" data-pct="${Math.max(0, Math.min(100, barPct))}"></span></span>`
          : "";
      const railSince = isRunning ? itemLiveSince(item.primaryItem || item) : null;
      const railElapsedHtml = railSince
        ? renderLiveTimer(railSince, item.elapsedText, { compact: true })
        : `<span>${escapeHtml(item.elapsedText)}</span>`;
      html.push(`
        <button type="button" class="nav-card" data-uid="${escapeHtml(item.uid)}" data-selected="${selected}"${alertAttr}>
          <div class="nav-card-top">
            <div class="nav-card-title">
              <span class="led ${led}"></span>
              <span class="name">${escapeHtml(item.title)}</span>
              ${wtHtml}
            </div>
            <span class="wns-pill" data-met="${metAttr}">${escapeHtml(wnsText)}</span>
          </div>
          <div class="nav-card-meta">
            ${clientPill}
            ${countBadge}
            <span class="nav-card-sub">${escapeHtml(subText)}</span>
            ${railElapsedHtml}
          </div>
          ${miniBar}
        </button>
      `);
    }
    html.push(`</div></div>`);
  }
  const nextRailHtml = html.join("");
  if (railEl._lastHtml !== nextRailHtml) {
    const prevScroll = railEl.scrollTop;
    railEl.innerHTML = nextRailHtml;
    railEl._lastHtml = nextRailHtml;
    applyProgressWidths(railEl);
    railEl.scrollTop = prevScroll;
  }
  if (ui.pendingScrollSelection) {
    ui.pendingScrollSelection = false;
    const activeCard = railEl.querySelector('.nav-card[data-selected="true"]');
    if (activeCard && typeof activeCard.scrollIntoView === "function") {
      activeCard.scrollIntoView({ inline: "nearest", block: "nearest" });
    }
  }
}

function renderEmptyState() {
  const emptyEl = byId("empty-stage");
  const detailEl = byId("detail-shell");
  detailEl.hidden = true;
  emptyEl.hidden = false;

  const installs = ui.state?.vivado_installs?.installations || [];
  const selectedVivado = ui.state?.vivado_installs?.selected_path || "";
  const sessions = ui.state?.sessions || [];
  const orphanCount = Number(ui.state?.system?.orphan_count || 0);
  const edaCount = Number(ui.state?.system?.eda_count || 0);

  const installRows = installs.length
    ? installs
        .map(
          (inst) => `
          <tr>
            <td class="mono">${escapeHtml(inst.version_from_path || "unknown")}</td>
            <td class="mono">${escapeHtml(inst.path || "")}${inst.path === selectedVivado ? ' <span class="kind-chip">默认</span>' : ""}</td>
            <td>${escapeHtml((inst.sources || []).join(", "))}</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="3" class="muted">未在默认路径或 PATH 检测到 Vivado 安装。</td></tr>`;

  const procActionBtn =
    orphanCount > 0
      ? `<button type="button" class="btn destructive" id="btn-empty-open-proc">检测到 ${orphanCount} 个疑似残留进程 · 前往处理</button>`
      : `<button type="button" class="btn" id="btn-empty-open-proc">进程与调试面板${edaCount > 0 ? ` (${edaCount} EDA)` : ""}</button>`;

  emptyEl.innerHTML = `
    <div class="empty-hero">
      <div class="empty-art" aria-hidden="true">
        <svg viewBox="0 0 24 24" width="22" height="22" fill="none">
          <rect x="5" y="5" width="14" height="14" rx="2.5" stroke="currentColor" stroke-width="1.6"/>
          <path d="M8 13.5h2l1.2-3.5 1.6 5 1.2-2.5H16" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>
        </svg>
      </div>
      <div>
        <h2>Vivado 控制台已就绪</h2>
        <p>在左下角输入任意 <code>.xpr</code> 工程、<code>.runs</code> 目录或 Batch / OOC 输出目录路径，即可零 Token 查看时序裕量、LUT/FF/BRAM/DSP 资源占用、去重告警和报告原文。其他智能体（Codex / Antigravity / CLI）发起的运行与调试也会实时聚合到此处。</p>
        <div class="empty-hero-actions">${procActionBtn}</div>
      </div>
    </div>

    <div>
      <div class="group-head">
        <span>本机 Vivado 安装（仅路径探测，未启动进程）</span>
        <span class="group-head-sub">${installs.length} 个安装 · ${sessions.length} 个活跃会话</span>
      </div>
      <div class="group">
        <div class="table-wrap">
          <table>
            <thead><tr><th>版本</th><th>可执行路径</th><th>发现来源</th></tr></thead>
            <tbody>${installRows}</tbody>
          </table>
        </div>
      </div>
    </div>
  `;

  byId("btn-empty-open-proc")?.addEventListener("click", () => {
    ui.activeTab = "sessions";
    renderAll();
  });
}

function renderPaneBar(item) {
  const titleEl = byId("pane-title");
  const pillEl = byId("pane-status-pill");
  const clientPillEl = byId("pane-client-pill");
  const metaEl = byId("pane-kind-meta");
  const actsEl = byId("pane-actions");

  if (!item) {
    const orphanCount = Number(ui.state?.system?.orphan_count || 0);
    const vivCount = Number(ui.state?.system?.vivado_count || 0);
    if (titleEl) {
      titleEl.textContent = "主机性能与进程调试";
      titleEl.title = "主机性能与进程调试";
    }
    if (pillEl) {
      pillEl.dataset.status = orphanCount > 0 ? "busy" : "connected";
      pillEl.innerHTML = `<span class="led ${orphanCount > 0 ? "led-warn" : "led-ok"}"></span>${escapeHtml(orphanCount > 0 ? `${orphanCount} 疑似残留` : `${vivCount} Vivado`)}`;
    }
    if (clientPillEl) {
      clientPillEl.hidden = true;
      delete clientPillEl.dataset.client;
    }
    if (metaEl) {
      metaEl.textContent = "无选中构建目标 · 主机进程与本机服务";
    }
    if (actsEl) {
      actsEl.innerHTML = "";
    }
    return;
  }

  const statusText = STATUS_LABELS[item.status] || item.status || "未知";
  const led = ledClass(item.status, item.timing);

  if (titleEl) {
    titleEl.textContent = item.title;
    titleEl.title = item.title;
  }
  if (pillEl) {
    pillEl.dataset.status = item.status || "unknown";
    pillEl.innerHTML = `<span class="led ${led}"></span>${escapeHtml(statusText)}`;
  }
  if (clientPillEl) {
    if (item.clientSource) {
      clientPillEl.hidden = false;
      clientPillEl.textContent = item.clientSource;
      const slug = clientSlug(item.clientSource);
      if (slug) clientPillEl.dataset.client = slug;
      else delete clientPillEl.dataset.client;
    } else {
      clientPillEl.hidden = true;
      delete clientPillEl.dataset.client;
    }
  }
  if (metaEl) {
    const tm = item.toolMeta;
    const toolLabel = tm?.display || (item.version ? `Vivado ${item.version}` : "");
    const parts = [toolLabel, tm?.family || "", item.part || ""];
    if (item.timing?.stage && item.timing.stage !== "unknown") parts.push(item.timing.stage);
    metaEl.textContent = parts.filter(Boolean).join(" · ") || item.kindBadge || "";
  }

  const canCancel =
    item.category === "batch_job" && item.status === "running" && !item.isExternal && !item.isRemoteHost;
  const canKillExt = Boolean(item.isExternal && typeof item.pid === "number" && item.pid > 0);
  const canRemove = item.category === "inspected";
  const isRemoteHostItem = Boolean(item.isRemoteHost && item.remoteHandle);
  const remoteHostsList = Array.isArray(ui.state?.remote_hosts?.hosts)
    ? ui.state.remote_hosts.hosts
    : [];
  const defaultRemoteHost = remoteHostsList.length ? remoteHostsList[0] : null;
  const localProjectForRemote =
    !isRemoteHostItem && defaultRemoteHost
      ? item.xprPath || item._projectGroup?.projectContext?.project_root || ""
      : "";
  const openDirTarget =
    (isRemoteHostItem && item.fetchedDir) ||
    item._projectGroup?.projectContext?.project_root ||
    (item.xprPath ? parentDirOf(item.xprPath) : "") ||
    item.outputDir ||
    "";
  const openDirLabel =
    isRemoteHostItem && item.fetchedDir
      ? "打开产物目录"
      : item.xprPath || item._projectGroup?.projectContext?.project_root
        ? "打开工程目录"
        : "打开输出目录";
  const copyTarget =
    (isRemoteHostItem ? item.fetchedDir || item.remoteHandle : "") ||
    item.xprPath ||
    item.outputDir ||
    item.logPath ||
    item.targetPath ||
    "";
  const isMcp = ui.transportMode === "mcp";
  const canSendMsg = isMcp && Boolean(ui.hostCaps?.message);
  const canUpdateCtx = isMcp && Boolean(ui.hostCaps?.updateModelContext);

  if (actsEl) {
    const extKillPending = canKillExt && ui.pendingKillPid === item.pid;
    const extKilling = canKillExt && ui.killingPid === item.pid;
    const busyRemote = Boolean(ui.remoteBusyHandle && ui.remoteBusyHandle === item.remoteHandle);
    actsEl.innerHTML = `
      ${canCancel ? `<button type="button" class="btn destructive" id="hero-cancel-btn">中止任务</button>` : ""}
      ${canKillExt ? `<button type="button" class="btn destructive${extKillPending || extKilling ? " confirming" : ""}" id="hero-kill-ext-btn"${extKilling ? " disabled" : ""}>${extKilling ? "终止中…" : extKillPending ? "确认终止?" : "终止进程"}</button>` : ""}
      ${isRemoteHostItem ? `<button type="button" class="btn" id="hero-remote-refresh-btn"${busyRemote ? " disabled" : ""}>${busyRemote ? "同步中…" : "刷新远端"}</button>` : ""}
      ${isRemoteHostItem ? `<button type="button" class="btn" id="hero-remote-logs-btn"${busyRemote ? " disabled" : ""}>远端日志</button>` : ""}
      ${isRemoteHostItem && item.canFetch ? `<button type="button" class="btn${item.fetchedDir ? "" : " primary"}" id="hero-remote-fetch-btn"${busyRemote ? " disabled" : ""}>${item.fetchedDir ? "重新取回" : "一键取回产物"}</button>` : ""}
      ${localProjectForRemote ? `<button type="button" class="btn" id="hero-remote-submit-btn" title="${escapeHtml(`提交到 Linux 主机 ${defaultRemoteHost.name} 编译（自动增量）`)}"${ui.remoteSubmitting ? " disabled" : ""}>${ui.remoteSubmitting ? "提交中…" : escapeHtml(`发往 Linux (${defaultRemoteHost.name})`)}</button>` : ""}
      ${canRemove ? `<button type="button" class="btn" id="hero-remove-btn">移除</button>` : ""}
      ${openDirTarget ? `<button type="button" class="btn" id="hero-open-dir-btn" title="${escapeHtml(`在资源管理器打开：${openDirTarget}`)}">${escapeHtml(openDirLabel)}</button>` : ""}
      ${copyTarget ? `<button type="button" class="btn" id="hero-copy-btn" title="${escapeHtml(`复制路径：${copyTarget}`)}">复制路径</button>` : ""}
      ${canUpdateCtx ? `<button type="button" class="btn" id="hero-ctx-btn" title="附加上下文给下次对话">附加上下文</button>` : ""}
      ${canSendMsg ? `<button type="button" class="btn primary" id="hero-ask-btn">发到对话</button>` : ""}
    `;
  }

  if (canCancel) {
    byId("hero-cancel-btn")?.addEventListener("click", () => handleCancelJob(item.jobId));
  }
  if (canKillExt) {
    byId("hero-kill-ext-btn")?.addEventListener("click", () => handleProcKillClick(item.pid));
  }
  if (isRemoteHostItem) {
    byId("hero-remote-refresh-btn")?.addEventListener("click", () => handleRemoteRefresh(item.remoteHandle));
    byId("hero-remote-logs-btn")?.addEventListener("click", () => handleRemoteLogs(item.remoteHandle));
    if (item.canFetch) {
      byId("hero-remote-fetch-btn")?.addEventListener("click", () => handleRemoteFetch(item.remoteHandle));
    }
  }
  if (localProjectForRemote && defaultRemoteHost) {
    byId("hero-remote-submit-btn")?.addEventListener("click", () =>
      handleRemoteSubmit(defaultRemoteHost.name, localProjectForRemote)
    );
  }
  if (canRemove) {
    byId("hero-remove-btn")?.addEventListener("click", () => handleRemoveInspected(item.targetPath));
  }
  if (openDirTarget) {
    byId("hero-open-dir-btn")?.addEventListener("click", () => handleOpenFolder(openDirTarget));
  }
  if (copyTarget) {
    byId("hero-copy-btn")?.addEventListener("click", () => copyText(copyTarget));
  }
  if (canUpdateCtx) {
    byId("hero-ctx-btn")?.addEventListener("click", () => handleAttachContext(item));
  }
  if (canSendMsg) {
    byId("hero-ask-btn")?.addEventListener("click", () => handleSendToChat(item));
  }
}

function applyProgressWidths(container) {
  for (const fill of container.querySelectorAll(".util-bar-fill[data-pct], .live-prog-fill[data-pct]")) {
    fill.style.width = `${fill.dataset.pct}%`;
  }
  for (const seg of container.querySelectorAll(".eta-seg[data-seg-w]")) {
    const w = Number(seg.dataset.segW);
    if (Number.isFinite(w) && w > 0) {
      seg.style.flex = `${w} 1 0%`;
    }
  }
  for (const fill of container.querySelectorAll(".eta-seg-fill[data-fill-pct]")) {
    const p = Number(fill.dataset.fillPct);
    if (Number.isFinite(p)) {
      fill.style.width = `${Math.max(0, Math.min(100, p))}%`;
    }
  }
  for (const bar of container.querySelectorAll(".nav-card-eta-fill[data-pct]")) {
    const p = Number(bar.dataset.pct);
    if (Number.isFinite(p)) {
      bar.style.width = `${Math.max(0, Math.min(100, p))}%`;
    }
  }
  for (const hbar of container.querySelectorAll(".hier-bar-fill[data-pct]")) {
    const p = Number(hbar.dataset.pct);
    if (Number.isFinite(p)) {
      hbar.style.width = `${Math.max(0, Math.min(100, p))}%`;
    }
  }
  for (const dseg of container.querySelectorAll(".hier-dist-seg[data-pct]")) {
    const p = Number(dseg.dataset.pct);
    if (Number.isFinite(p) && p > 0) {
      dseg.style.width = `${Math.max(0.8, Math.min(100, p))}%`;
    }
  }
}

function renderEtaCard(item) {
  const eta = item.eta;
  if (!eta || !Array.isArray(eta.steps) || !eta.steps.length) return "";

  const bucket = statusBucket(item.status);
  const isRunning = bucket === "running";
  const isFailed = bucket === "failed" || eta.steps.some((s) => s.state === "failed");
  const allDone = !isRunning && !isFailed && eta.steps.every((s) => s.state === "done");
  const isCompleted = !isFailed && (bucket === "completed" || allDone);

  const activeStep = eta.steps.find((s) => s.state === "active") || null;
  const failedStep = eta.steps.find((s) => s.state === "failed") || null;
  let titleText = "构建阶段参考";
  if (isRunning) {
    const lbl = eta.active_step_label || activeStep?.label || "";
    const cmd = activeStep?.cmd || eta.active_step_id || "";
    titleText = lbl && cmd && lbl !== cmd ? `${lbl} · ${cmd}` : lbl || cmd || "构建运行中";
  } else if (isFailed) {
    const failName =
      failedStep?.cmd || failedStep?.id || eta.active_step_id || failedStep?.label || eta.active_step_label || "";
    titleText = failName ? `在 ${failName} 阶段中止` : "构建已中止";
  } else if (isCompleted) {
    titleText =
      eta.flow === "synth"
        ? "综合阶段已完成"
        : eta.flow === "impl"
          ? "实现阶段已完成"
          : "脚本阶段已完成";
  } else if (eta.active_step_label || eta.active_step_id) {
    const lbl = eta.active_step_label || "";
    const cmd = eta.active_step_id || "";
    titleText = lbl && cmd && lbl !== cmd ? `${lbl} · ${cmd}` : lbl || cmd;
  }

  const subphaseHtml =
    eta.active_subphase && (isRunning || isFailed)
      ? `<span class="eta-subphase mono" title="${escapeHtml(eta.active_subphase)}">${escapeHtml(eta.active_subphase)}</span>`
      : "";

  const elapsedDisp =
    typeof eta.elapsed_sec === "number" && Number.isFinite(eta.elapsed_sec)
      ? fmtEtaDur(eta.elapsed_sec)
      : item.elapsedText || "—";
  const etaLiveSince =
    isRunning
      ? typeof eta.started_at === "number" && Number.isFinite(eta.started_at) && eta.started_at > 1e9
        ? eta.started_at
        : typeof eta.elapsed_sec === "number" && Number.isFinite(eta.elapsed_sec)
          ? serverNowSec() - eta.elapsed_sec
          : itemLiveSince(item)
      : null;
  const elapsedNodeHtml = etaLiveSince
    ? renderLiveTimer(etaLiveSince, elapsedDisp)
    : escapeHtml(elapsedDisp);
  const hasHistTotal = eta.has_history && typeof eta.hist_total_sec === "number" && Number.isFinite(eta.hist_total_sec);
  const histDisp = hasHistTotal ? fmtEtaDur(eta.hist_total_sec) : "";
  const curStep = etaCurrentStepNumber(eta);
  const totalSteps = Number(eta.total_steps || eta.steps.length || 0);

  let rightHtml = "";
  if (isRunning) {
    if (eta.has_history && eta.overrun) {
      rightHtml = `<span class="eta-badge" data-tone="warn">超出历史基准 +${escapeHtml(fmtEtaDur(eta.overrun_sec || 0))}</span><span>已用 ${elapsedNodeHtml}${histDisp ? ` / 参考 ~${escapeHtml(histDisp)}` : ""}</span>`;
    } else if (eta.has_history) {
      const pctBadge =
        typeof eta.estimated_pct === "number"
          ? `<span class="eta-badge" data-tone="accent">~${Math.round(eta.estimated_pct)}%</span>`
          : totalSteps > 0
            ? `<span class="eta-badge">阶段 ${curStep}/${totalSteps}</span>`
            : "";
      rightHtml = `<span>已用 ${elapsedNodeHtml}${histDisp ? ` / 参考 ~${escapeHtml(histDisp)}` : ""}</span>${pctBadge}`;
    } else {
      rightHtml = `<span>已用 ${elapsedNodeHtml}</span>${totalSteps > 0 ? `<span class="eta-badge">阶段 ${curStep}/${totalSteps}</span>` : ""}`;
    }
  } else if (isFailed) {
    rightHtml = `<span class="eta-badge" data-tone="fail">阶段中止</span><span>已用 ${escapeHtml(elapsedDisp)}${histDisp ? ` / 参考 ~${escapeHtml(histDisp)}` : ""}</span>`;
  } else if (isCompleted) {
    rightHtml = `<span>总耗时 ${escapeHtml(elapsedDisp)}</span>${histDisp ? `<span class="eta-hist-delta"> · 历史参考 ~${escapeHtml(histDisp)}</span>` : ""}`;
  } else {
    rightHtml = `<span>耗时 ${escapeHtml(elapsedDisp)}${histDisp ? ` / 参考 ~${escapeHtml(histDisp)}` : ""}</span>`;
  }

  const segsHtml = [];
  const chipsHtml = [];
  for (const step of eta.steps) {
    const st = step.state || "pending";
    const weight =
      typeof step.weight_pct === "number" && Number.isFinite(step.weight_pct) && step.weight_pct > 0
        ? step.weight_pct
        : Math.round((1000 / eta.steps.length)) / 10;
    const hasActual = typeof step.elapsed_sec === "number" && Number.isFinite(step.elapsed_sec);
    const hasHist = typeof step.hist_sec === "number" && Number.isFinite(step.hist_sec);
    const hasStepPct = typeof step.step_pct === "number" && Number.isFinite(step.step_pct);
    const isIndet = isRunning && st === "active" && (!hasStepPct || !hasHist);

    let fillPct = 0;
    if (st === "done" || st === "failed") {
      fillPct = 100;
    } else if (st === "active") {
      fillPct = isIndet ? 55 : Math.max(8, Math.min(100, step.step_pct));
    }

    let durText = "";
    if (st === "done") {
      durText = hasActual ? fmtEtaDur(step.elapsed_sec, true) : hasHist ? `~${fmtEtaDur(step.hist_sec, true)}` : "";
    } else if (st === "active") {
      if (hasActual && hasHist) durText = `${fmtEtaDur(step.elapsed_sec, true)} / ~${fmtEtaDur(step.hist_sec, true)}`;
      else if (hasActual) durText = fmtEtaDur(step.elapsed_sec, true);
      else if (hasHist) durText = `~${fmtEtaDur(step.hist_sec, true)}`;
      else durText = isRunning ? "进行中" : "";
    } else if (st === "failed") {
      durText = hasActual ? fmtEtaDur(step.elapsed_sec, true) : "中止";
    } else if (hasHist) {
      durText = `~${fmtEtaDur(step.hist_sec, true)}`;
    }

    const lbl = step.label || step.id || "";
    const cmdSuffix = step.cmd && step.cmd !== lbl ? ` (${step.cmd})` : "";
    const segTitle = `${lbl}${cmdSuffix}${durText ? ` · ${durText}` : ""}`;
    segsHtml.push(
      `<div class="eta-seg" data-state="${escapeHtml(st)}"${isIndet ? ' data-indeterminate="true"' : ""} data-seg-w="${escapeHtml(weight)}" title="${escapeHtml(segTitle)}"><span class="eta-seg-fill" data-fill-pct="${fillPct}"></span></div>`
    );

    const icon =
      st === "done"
        ? "✓"
        : st === "active"
          ? isRunning
            ? '<span class="eta-step-dot"></span>'
            : "●"
          : st === "failed"
            ? "✕"
            : "○";
    const overAttr = st === "active" && eta.overrun ? ' data-overrun="true"' : "";
    chipsHtml.push(`
      <span class="eta-step" data-state="${escapeHtml(st)}"${overAttr} title="${escapeHtml(segTitle)}">
        <span class="eta-step-ic" aria-hidden="true">${icon}</span>
        <span class="eta-step-lbl">${escapeHtml(lbl)}</span>
        ${durText ? `<span class="eta-step-dur mono">${escapeHtml(durText)}</span>` : ""}
      </span>
    `);
  }

  let captionText = "";
  const basis = eta.basis ? String(eta.basis) : "";
  if (isRunning) {
    if (eta.has_history && !eta.overrun && typeof eta.remaining_min_sec === "number" && typeof eta.remaining_max_sec === "number") {
      captionText = `参考剩余约 ${fmtRange(eta.remaining_min_sec, eta.remaining_max_sec)}${basis ? ` · ${basis}` : ""}`;
    } else if (eta.has_history && eta.overrun) {
      captionText = `已超出历史参考区间，仍在推进中（Vivado 阶段波动属正常现象）${basis ? ` · ${basis}` : ""}`;
    } else if (eta.has_history) {
      captionText = basis || "正在对照历史耗时基准";
    } else {
      captionText = "首次运行，暂不猜测剩余时间；本次完成后将自动记录分阶段耗时基准";
    }
  } else {
    const sampleNote = eta.sample_count ? ` · 已积累 ${eta.sample_count} 次成功样本` : "";
    captionText = `${basis || "按阶段追踪"}${sampleNote}`;
  }

  return `
    <div class="eta-card">
      <div class="eta-head">
        <div class="eta-head-left">
          <span class="eta-title">${escapeHtml(titleText)}</span>
          ${subphaseHtml}
        </div>
        <div class="eta-head-right mono">${rightHtml}</div>
      </div>
      <div class="eta-seg-bar"${eta.overrun ? ' data-overrun="true"' : ""} aria-label="构建阶段进度">${segsHtml.join("")}</div>
      <p class="eta-caption">${escapeHtml(captionText)}</p>
      <div class="eta-steps">${chipsHtml.join("")}</div>
    </div>
  `;
}

function formatDurationBreakdown(pipe) {
  const bd = pipe?.duration_breakdown;
  if (!bd || typeof bd !== "object") return { text: "", tooltip: "" };
  const parts = [];
  if (typeof bd.synth_sec === "number" && bd.synth_sec > 0) {
    parts.push(`综合 ${fmtDuration(bd.synth_sec)}`);
  }
  if (typeof bd.impl_sec === "number" && bd.impl_sec > 0) {
    parts.push(`布局布线与比特流 ${fmtDuration(bd.impl_sec)}`);
  }
  if (typeof bd.other_sec === "number" && bd.other_sec >= 5) {
    parts.push(`BD/OOC/收尾 ${fmtDuration(bd.other_sec)}`);
  }
  const srcNote =
    bd.timing_source === "wall_clock"
      ? "真实墙钟（启动脚本到结束，含 link_design / DCP / 报告 / XSA）"
      : "Vivado 各 Run 实耗之和（含 link_design / DCP / 报告）";
  const text = parts.length >= 2 ? parts.join(" · ") : "";
  const tooltip = parts.length
    ? `${srcNote}：${parts.join(" + ")}`
    : srcNote;
  return { text, tooltip };
}

function renderPipelineSection(item) {
  const pipe = item.pipeline;
  if (!pipe) return "";
  const stages = Array.isArray(pipe.stages) ? pipe.stages : [];
  const substeps = Array.isArray(pipe.active_substeps) ? pipe.active_substeps : [];
  const subRuns = Array.isArray(pipe.sub_runs) ? pipe.sub_runs : [];
  const prob = pipe.problem || null;
  const ooc = pipe.ooc_summary || null;

  const isRunning = pipe.status === "running";
  const led = isRunning ? "led-running" : pipe.status === "failed" || pipe.status === "cancelled" ? "led-fail" : "led-ok";
  const pctBadge =
    isRunning && typeof pipe.progress_pct === "number"
      ? `<span class="eta-badge" data-tone="accent">~${Math.round(pipe.progress_pct)}%</span>`
      : "";

  const stepperHtml = stages.length
    ? `<div class="pipe-stepper" aria-label="Vivado 构建流程">${stages
        .map((st, idx) => {
          const s = st.state || "not_run";
          const notPlanned = st.planned === false && s === "not_run";
          const dot = s === "done" ? "✓" : s === "failed" ? "✕" : s === "active" ? "●" : s === "pending" ? String(idx + 1) : "—";
          return `
            <div class="pipe-node" data-state="${escapeHtml(s)}"${notPlanned ? ' data-planned="false"' : ""} title="${escapeHtml(`${st.label}: ${st.detail || s}`)}">
              <span class="pipe-dot" aria-hidden="true">${dot}</span>
              <span class="pipe-node-lbl">${escapeHtml(st.label)}</span>
              <span class="pipe-node-det mono">${escapeHtml(st.detail || "")}</span>
            </div>`;
        })
        .join("")}</div>`
    : "";

  let subBoxHtml = "";
  if (ooc && ooc.running > 0) {
    const chips = (ooc.active_names || [])
      .map((n) => `<span class="pipe-chip" data-state="active"><span class="pipe-chip-ic">●</span>${escapeHtml(n)}</span>`)
      .join("");
    subBoxHtml = `
      <div class="pipe-subbox">
        <div class="pipe-sub-head">
          <span>正在并行综合 OOC IP（已完成 ${ooc.done}/${ooc.total} · 活跃 ${ooc.running}）</span>
        </div>
        <div class="pipe-substeps">${chips || '<span class="muted">正在等待 Vivado 子进程汇报…</span>'}</div>
      </div>`;
  } else if (substeps.length) {
    const chips = substeps
      .map((s) => {
        const st = s.state || "pending";
        const ic = st === "done" ? "✓" : st === "active" ? "●" : st === "failed" ? "✕" : "○";
        const dur = typeof s.sec === "number" ? fmtEtaDur(s.sec, true) : "";
        let durHtml = "";
        if (st === "active" && isRunning) {
          const stepSince =
            typeof s.started_at === "number" && Number.isFinite(s.started_at) && s.started_at > 1e9
              ? s.started_at
              : typeof s.sec === "number" && Number.isFinite(s.sec)
                ? serverNowSec() - s.sec
                : null;
          durHtml = stepSince
            ? renderLiveTimer(stepSince, dur, { compact: true })
            : dur
              ? `<span class="mono">${escapeHtml(dur)}</span>`
              : "";
        } else if (dur) {
          durHtml = `<span class="mono">${escapeHtml(dur)}</span>`;
        }
        return `<span class="pipe-chip" data-state="${escapeHtml(st)}"><span class="pipe-chip-ic">${ic}</span><span>${escapeHtml(s.label)}</span>${durHtml}</span>`;
      })
      .join("");
    subBoxHtml = `
      <div class="pipe-subbox">
        <div class="pipe-sub-head">
          <span>当前阶段细步</span>
          ${pipe.active_subphase ? `<span class="mono">${escapeHtml(pipe.active_subphase)}</span>` : ""}
        </div>
        <div class="pipe-substeps">${chips}</div>
      </div>`;
  }

  let probHtml = "";
  if (prob) {
    const codeTag = prob.code ? `[${prob.code}] ` : "";
    const fileTag = prob.file_hint ? ` · ${prob.file_hint}` : "";
    const hexTag = prob.exit_code_hex ? `<span class="pipe-clue-chip">${escapeHtml(prob.exit_code_hex)}</span>` : "";
    const subTag = prob.failed_subphase ? `<span class="pipe-clue-chip">停在 ${escapeHtml(prob.failed_subphase)}</span>` : "";
    const clueChips = [
      hexTag,
      subTag,
      ...(Array.isArray(prob.env_clues) ? prob.env_clues : []).map(
        (c) => `<span class="pipe-clue-chip">${escapeHtml(c)}</span>`
      ),
    ]
      .filter(Boolean)
      .join("");
    const sugs = Array.isArray(prob.suggestions) ? prob.suggestions.filter(Boolean) : [];
    const sugsHtml = sugs.length
      ? `<ul class="pipe-problem-sugs">${sugs.map((s) => `<li>${escapeHtml(s)}</li>`).join("")}</ul>`
      : "";
    probHtml = `
      <div class="pipe-problem" role="alert">
        <div class="pipe-problem-top">
          <span class="pipe-problem-title">⚠ ${escapeHtml(prob.summary || "构建异常")}${escapeHtml(fileTag)}</span>
          <div class="pipe-problem-acts">
            <button type="button" class="btn sm" data-open-diag="1">查看告警 (${escapeHtml(prob.errors ?? 0)}E / ${escapeHtml(prob.critical_warnings ?? 0)}CW)</button>
            ${prob.log_path ? `<button type="button" class="btn sm primary" data-open-log="${escapeHtml(prob.log_path)}">直达出错日志</button>` : ""}
          </div>
        </div>
        <div class="pipe-problem-msg">${escapeHtml(codeTag + (prob.message || ""))}</div>
        ${clueChips ? `<div class="pipe-problem-clues">${clueChips}</div>` : ""}
        ${sugsHtml}
      </div>`;
  }

  let prevCrashHtml = "";
  const projRuns = item._projectGroup?.allRuns || [];
  if (projRuns.length > 1 && item._activeRunUid) {
    const curIdx = projRuns.findIndex((r) => r.uid === item._activeRunUid);
    const prevRun = curIdx >= 0 && curIdx + 1 < projRuns.length ? projRuns[curIdx + 1] : null;
    if (prevRun && statusBucket(prevRun.status) === "failed") {
      const pProb = prevRun.pipeline?.problem || {};
      const pTag = pProb.short_tag || pProb.summary || "上次运行失败";
      const pWhere = pProb.failed_subphase ? `（停在 ${pProb.failed_subphase}）` : "";
      const pGoal = item.goal ? ` → 本次策略：${item.goal}` : "";
      prevCrashHtml = `
        <div class="prev-crash-banner">
          <div class="prev-crash-body">
            <span class="prev-crash-tag">↩ 上次复盘关联</span>
            <span class="mono muted">${escapeHtml(fmtTime(prevRun.startedAt))}</span>
            <span>${escapeHtml(pTag + pWhere + pGoal)}</span>
          </div>
          <button type="button" class="btn sm" data-select-run="${escapeHtml(prevRun.uid)}">查看上次原因</button>
        </div>`;
    }
  }

  let runsHtml = "";
  if (subRuns.length) {
    const runStateLabels = { done: "已完成", active: "运行中", failed: "失败", pending: "待执行", not_run: "未运行" };
    const runStatusMap = { done: "completed", active: "running", failed: "failed", pending: "queued", not_run: "idle" };
    const rows = subRuns
      .map((r) => {
        const st = r.state || "not_run";
        const elTxt = typeof r.elapsed_sec === "number" ? fmtEtaDur(r.elapsed_sec, true) : "—";
        let elCell = escapeHtml(elTxt);
        if (st === "active" && isRunning) {
          const runSince =
            typeof r.started_at === "number" && Number.isFinite(r.started_at) && r.started_at > 1e9
              ? r.started_at
              : typeof r.elapsed_sec === "number" && Number.isFinite(r.elapsed_sec)
                ? serverNowSec() - r.elapsed_sec
                : null;
          if (runSince) {
            elCell = renderLiveTimer(runSince, elTxt, { compact: true });
          }
        }
        const diagTxt = r.errors || r.cw ? `${r.errors || 0}E / ${r.cw || 0}CW` : "—";
        const logBtn = r.log_path
          ? `<button type="button" class="ug-link-btn" data-open-log="${escapeHtml(r.log_path)}">日志</button>`
          : "—";
        const activeRowAttr = st === "active" ? ' data-active="true"' : "";
        return `<tr${activeRowAttr}><td class="mono" title="${escapeHtml(r.name)}">${escapeHtml(r.name)}</td><td class="center"><span class="status-badge" data-status="${runStatusMap[st] || "unknown"}">${escapeHtml(runStateLabels[st] || st)}</span></td><td class="mono" title="${escapeHtml(r.phase || "")}">${escapeHtml(r.phase || "—")}</td><td class="mono num">${elCell}</td><td class="mono num">${escapeHtml(diagTxt)}</td><td class="center">${logBtn}</td></tr>`;
      })
      .join("");
    const openAttr =
      ui.runsDetOpen === false
        ? ""
        : ui.runsDetOpen === true || isRunning || pipe.status === "failed"
          ? " open"
          : "";
    const oocTag = ooc ? `（含 IP OOC ${ooc.done}/${ooc.total}）` : "";
    runsHtml = `
      <details class="pipe-runs-det" id="pipe-runs-det"${openAttr}>
        <summary>Design Runs 明细 · ${subRuns.length} 项${escapeHtml(oocTag)}</summary>
        <div class="table-wrap">
          <table class="pipe-runs-table">
            <colgroup>
              <col class="col-run" /><col class="col-st" /><col class="col-step" />
              <col class="col-el" /><col class="col-diag" /><col class="col-log" />
            </colgroup>
            <thead><tr><th>Run</th><th class="center">状态</th><th>当前步骤</th><th class="num">耗时</th><th class="num">诊断</th><th class="center">日志</th></tr></thead>
            <tbody>${rows}</tbody>
          </table>
        </div>
      </details>`;
  }

  const intentLabel = pipe.intent?.target_label || "";
  const etaRemTxt =
    isRunning &&
    item.eta?.has_history &&
    !item.eta?.overrun &&
    typeof item.eta?.remaining_min_sec === "number" &&
    typeof item.eta?.remaining_max_sec === "number"
      ? `预计剩余 ${fmtRange(item.eta.remaining_min_sec, item.eta.remaining_max_sec)}`
      : "";
  const pipeLiveSince = isRunning ? itemLiveSince(item) : null;
  const durBd = formatDurationBreakdown(pipe);
  const pipeElLabel = isRunning ? "已用 " : "总用时 ";
  const pipeElapsedHtml = pipeLiveSince
    ? renderLiveTimer(pipeLiveSince, item.buildElapsedText || item.elapsedText || "—", { prefix: pipeElLabel })
    : `<span title="${escapeHtml(durBd.tooltip || "本次构建总用时")}">${pipeElLabel}${escapeHtml(item.buildElapsedText || item.elapsedText || "—")}</span>`;
  const durBdHtml =
    !isRunning && durBd.text
      ? `<div class="pipe-dur-breakdown mono" title="${escapeHtml(durBd.tooltip)}">耗时拆解：${escapeHtml(durBd.text)}</div>`
      : "";

  return `
    <div>
      <div class="group-head">
        <span>构建流程 · Vivado Flow</span>
        <span class="group-head-sub">${escapeHtml(intentLabel ? `原计划目标：${intentLabel}` : item.project || item.top || "")}</span>
      </div>
      <div class="group">
        <div class="pipe-card">
          <div class="pipe-head">
            <div>
              <div class="pipe-headline"><span class="led ${led}"></span><span>${escapeHtml(pipe.headline || "构建状态")}</span></div>
              ${pipe.detail ? `<div class="pipe-sub">${escapeHtml(pipe.detail)}</div>` : ""}
              ${durBdHtml}
            </div>
            <div class="pipe-head-right mono">
              ${pctBadge}
              ${etaRemTxt ? `<span class="eta-badge">${escapeHtml(etaRemTxt)}</span>` : ""}
              ${pipeElapsedHtml}
            </div>
          </div>
          ${stepperHtml}
          ${subBoxHtml}
          ${prevCrashHtml}
          ${probHtml}
          ${runsHtml}
        </div>
      </div>
    </div>`;
}

function renderLiveAgentCard(item) {
  if (statusBucket(item.status) !== "running") return "";
  const pipe = item.pipeline || {};
  const eta = item.eta || {};
  const who = item.clientSource || (item.isExternal ? "外部命令行" : "智能体");
  const script = item.scriptLabel || basename(item.tclPath) || "Vivado 批处理";
  const goalTxt = String(item.goal || "").trim();
  const planBase = pipe.intent?.target_label || "正在执行构建脚本";
  const plan = goalTxt ? `${goalTxt}（${planBase}）` : planBase;
  const curStage = (pipe.headline || item.currentPhase || "正在运行…").replace(/^正在执行：/, "");
  const subPhase = pipe.active_subphase || "";
  const curFull = subPhase && !curStage.includes(subPhase) ? `${curStage} · ${subPhase}` : curStage;
  const elTxt = item.buildElapsedText || item.elapsedText || "—";
  const liveSince = itemLiveSince(item);
  const liveElHtml = liveSince ? renderLiveTimer(liveSince, elTxt) : escapeHtml(elTxt);
  const pctNum =
    typeof pipe.progress_pct === "number"
      ? Math.max(2, Math.min(99, Math.round(pipe.progress_pct)))
      : eta.has_history && typeof eta.estimated_pct === "number"
        ? Math.max(2, Math.min(99, Math.round(eta.estimated_pct)))
        : null;
  let timeColLabel = "本次耗时 / 总进度";
  let rightSuffix = pctNum !== null ? ` · 约 ${pctNum}%` : "";
  let rightTitle = "首次运行暂无历史基准，完结后将自动记录阶段耗时";
  if (eta.has_history && !eta.overrun && typeof eta.remaining_min_sec === "number" && typeof eta.remaining_max_sec === "number") {
    timeColLabel = "本次耗时 / 预计剩余";
    rightSuffix = ` · 剩约 ${fmtRange(eta.remaining_min_sec, eta.remaining_max_sec)}`;
    rightTitle = `基于历史样本估算（当前进度 ~${pctNum ?? "?"}%）`;
  } else if (eta.has_history && eta.overrun) {
    timeColLabel = "本次耗时 / 超出基准";
    rightSuffix = ` · +${fmtEtaDur(eta.overrun_sec || 0)}`;
    rightTitle = "已超出历史参考耗时，Vivado 仍在推进中";
  }

  const pipeTail = normalizeLogLines(pipe.live_log_tail);
  const rawTail = pipeTail.length ? pipeTail : item.logTail || [];
  const tailLines = rawTail
    .filter((l) => String(l?.text || "").trim().length > 0)
    .slice(-4);
  const logSource =
    (pipeTail.length && pipe.live_log_source) ||
    (item.logPath ? basename(item.logPath) : "vivado.log");
  const activeRunLog =
    (Array.isArray(pipe.sub_runs)
      ? pipe.sub_runs.find((r) => r.state === "active" && r.log_path)?.log_path
      : "") || item.logPath || "";
  const tailHeadHtml = `
    <div class="live-tail-head">
      <span class="live-tail-src">实时输出 · ${escapeHtml(logSource)}</span>
      ${activeRunLog ? `<button type="button" class="ug-link-btn" data-open-log="${escapeHtml(activeRunLog)}">展开日志</button>` : ""}
    </div>`;
  let tailBodyHtml = "";
  if (tailLines.length) {
    tailBodyHtml = tailLines
      .map(
        (l) =>
          `<div class="live-tail-ln" title="${escapeHtml(l.text || "")}">${escapeHtml(l.text || "")}</div>`
      )
      .join("");
  } else if (pipe.detail || item.currentPhase) {
    const phaseFallback = pipe.detail || item.currentPhase;
    tailBodyHtml = `<div class="live-tail-ln" title="${escapeHtml(phaseFallback)}">${escapeHtml(phaseFallback)}</div>`;
  } else {
    tailBodyHtml = `<div class="live-tail-ln muted">Vivado 进程已启动，正在初始化运行环境…</div>`;
  }
  const tailHtml = `<div class="live-tail-box mono">${tailHeadHtml}<div class="live-tail-lines">${tailBodyHtml}</div></div>`;
  const progBarHtml =
    pctNum !== null
      ? `<div class="live-prog-track" title="总进度 ~${pctNum}%"><div class="live-prog-fill" data-pct="${pctNum}"></div></div>`
      : `<div class="live-prog-track"><div class="live-prog-fill" data-pct="8"></div></div>`;
  const canCancel = item.category === "batch_job" && !item.isExternal && item.jobId;
  const canKillExt = Boolean(item.isExternal && typeof item.pid === "number" && item.pid > 0);
  const stopBtn = canCancel
    ? `<button type="button" class="btn sm destructive" data-live-cancel="${escapeHtml(item.jobId)}">中止本次任务</button>`
    : canKillExt
      ? `<button type="button" class="btn sm destructive" data-live-kill="${escapeHtml(item.pid)}">终止 Vivado 进程</button>`
      : "";

  return `
    <div class="live-agent-card">
      <div class="live-agent-top">
        <div class="live-agent-title">
          <span class="led led-running"></span>
          <span><strong>${escapeHtml(who)}</strong> 正在操控 Vivado 执行 <code class="mono">${escapeHtml(script)}</code></span>
          ${item.vivadoPid ? `<span class="kind-chip mono">PID ${escapeHtml(item.vivadoPid)}</span>` : ""}
        </div>
        <div class="live-agent-acts">
          ${item.logPath ? `<button type="button" class="btn sm" data-open-log="${escapeHtml(item.logPath)}">看完整日志</button>` : ""}
          ${stopBtn}
        </div>
      </div>
      <div class="live-agent-grid">
        <div class="live-kv"><span class="live-k">本次任务目标</span><span class="live-v" title="${escapeHtml(plan)}">${escapeHtml(plan)}</span></div>
        <div class="live-kv"><span class="live-k">当前编译阶段</span><span class="live-v" title="${escapeHtml(curFull)}">${escapeHtml(curFull)}</span></div>
        <div class="live-kv live-kv-right"><span class="live-k">${escapeHtml(timeColLabel)}</span><span class="live-v mono" title="${escapeHtml(rightTitle)}">${liveElHtml}${escapeHtml(rightSuffix)}</span></div>
      </div>
      ${progBarHtml}
      ${tailHtml}
    </div>`;
}

function renderResultVerdictStrip(item) {
  const bucket = statusBucket(item.status);
  const pipe = item.pipeline || {};
  const t = item.timing || {};
  const u = item.utilization || {};
  const d = item.diagnostics || {};
  const arts = item._projectGroup?.projectContext?.artifacts || [];

  // 1. Execution verdict + planned target
  const planLbl = pipe.intent?.target_label || "";
  let execTitle = STATUS_LABELS[item.status] || item.status || "未知";
  let execTone = "na";
  if (bucket === "running") {
    execTitle = pipe.headline || "编译进行中";
    execTone = "running";
  } else if (bucket === "failed") {
    execTitle = pipe.problem?.summary || "构建失败";
    execTone = "fail";
  } else if (bucket === "completed") {
    execTitle = pipe.headline || "执行完成";
    execTone = "ok";
  }
  const goalTxt = String(item.goal || "").trim();
  const execSub = goalTxt
    ? `${goalTxt}${planLbl ? ` · ${planLbl}` : ""}`
    : planLbl
      ? `原计划：${planLbl}`
      : item.scriptLabel || "Vivado 任务";

  // 2. Timing verdict (show live intermediate WNS while routing before final report)
  const timingOk = t.parse_status === "ok" && typeof t.wns === "number";
  const interT = pipe.intermediate_timing || null;
  let tTitle = "暂无时序报告";
  let tSub = "未产出 timing_summary";
  let tTone = "na";
  if (timingOk) {
    tTone = t.met ? "ok" : "fail";
    tTitle = t.met ? `收敛 MET · ${fmtSlack(t.wns)} ns` : `违例 · WNS ${fmtSlack(t.wns)} ns`;
    tSub =
      typeof t.whs === "number"
        ? `Hold WHS ${fmtSlack(t.whs)} ns${typeof t.failing_endpoints === "number" && t.failing_endpoints > 0 ? ` · 失败端点 ${t.failing_endpoints}` : ""}`
        : `阶段 ${t.stage || "unknown"}`;
  } else if (interT && typeof interT.wns === "number") {
    tTone = interT.wns >= 0 ? "ok" : "warn";
    tTitle = `实时中间 WNS ${fmtSlack(interT.wns)} ns`;
    tSub =
      typeof interT.whs === "number"
        ? `中间 Hold ${fmtSlack(interT.whs)} ns · 布线收敛中`
        : "布线中间估测，终值见完结报告";
  }

  // 3. Resource pressure
  const uParts = [];
  let maxPct = -1;
  for (const [k, lbl] of [
    ["lut", "LUT"],
    ["ff", "FF"],
    ["bram", "BRAM"],
    ["dsp", "DSP"],
  ]) {
    if (u[k] && typeof u[k].pct === "number") {
      uParts.push(`${lbl} ${u[k].pct.toFixed(1)}%`);
      if (u[k].pct > maxPct) maxPct = u[k].pct;
    }
  }
  const uTone = maxPct >= 85 ? "fail" : maxPct >= 70 ? "warn" : maxPct >= 0 ? "ok" : "na";
  const uTitle = uParts.length ? uParts.slice(0, 2).join(" · ") : "暂无资源数据";
  const uSub = uParts.length > 2 ? uParts.slice(2).join(" · ") : (uParts.length ? "整片占用正常" : "综合完成后自动显示");

  // 4. Errors + Deliverables
  const errs = Number(d.errors || 0);
  const cws = Number(d.critical_warnings || 0);
  const freshBit = arts.find((a) => (a.kind === "bit" || a.kind === "pdi") && !a.stale);
  const anyBit = arts.find((a) => a.kind === "bit" || a.kind === "pdi");
  const dTone = errs > 0 ? "fail" : cws > 0 ? "warn" : freshBit ? "ok" : "na";
  const dTitle = errs > 0 ? `${errs} 错误 · ${cws} 严重告警` : `0 错误 · ${cws} 严重告警`;
  const dSub = freshBit
    ? `产物就绪：${freshBit.name}`
    : anyBit
      ? `旧产物：${anyBit.name} (早于最新实现)`
      : arts.length
        ? `产物 ${arts.length} 项`
        : "暂未发现 .bit / .xsa";

  return `
    <div class="verdict-strip" aria-label="本次结果结论速览">
      <div class="verdict-card" data-tone="${execTone}">
        <span class="verdict-k">执行结果</span>
        <span class="verdict-v" title="${escapeHtml(execTitle)}">${escapeHtml(execTitle)}</span>
        <span class="verdict-sub" title="${escapeHtml(execSub)}">${escapeHtml(execSub)}</span>
      </div>
      <div class="verdict-card" data-tone="${tTone}">
        <span class="verdict-k">时序判定</span>
        <span class="verdict-v mono">${escapeHtml(tTitle)}</span>
        <span class="verdict-sub mono">${escapeHtml(tSub)}</span>
      </div>
      <div class="verdict-card" data-tone="${uTone}">
        <span class="verdict-k">整片资源</span>
        <span class="verdict-v mono">${escapeHtml(uTitle)}</span>
        <span class="verdict-sub mono">${escapeHtml(uSub)}</span>
      </div>
      <div class="verdict-card" data-tone="${dTone}">
        <span class="verdict-k">告警与交付</span>
        <span class="verdict-v">${escapeHtml(dTitle)}</span>
        <span class="verdict-sub" title="${escapeHtml(dSub)}">${escapeHtml(dSub)}</span>
      </div>
    </div>`;
}

function renderNameplate(item) {
  const tm = item.toolMeta || {};
  const isFmsh = tm.vendor === "Fudan Micro";
  const vendorKey = isFmsh ? "fmsh" : "amd";
  const toolText = tm.display || (item.version ? `Vivado ${item.version}` : "Vivado");
  const vendorPrefix = isFmsh ? "复旦微 · " : "";
  const canonicalPart = tm.part_canonical || item.part || "";
  const dsRef = tm.datasheet_ref || "";
  const partTip = dsRef
    ? `标准器件号（与 Vivado / 芯片手册对齐）：${dsRef}${tm.family ? ` · ${tm.family}` : ""} — 点击复制`
    : "点击复制标准器件号";
  const chips = [
    `<span class="np-pill" data-vendor="${vendorKey}">${escapeHtml(vendorPrefix + toolText)}</span>`,
  ];
  if (tm.family) chips.push(`<span class="np-pill">${escapeHtml(tm.family)}</span>`);
  if (canonicalPart) {
    chips.push(
      `<button type="button" class="np-pill np-pill-copy mono" data-copy-path="${escapeHtml(canonicalPart)}" title="${escapeHtml(partTip)}">${escapeHtml(canonicalPart)}</button>`
    );
  }
  if (item.top) chips.push(`<span class="np-pill mono">顶层 ${escapeHtml(item.top)}</span>`);
  const npLiveSince = itemLiveSince(item);
  const npBd = formatDurationBreakdown(item.pipeline);
  if (npLiveSince) {
    chips.push(
      `<span class="np-pill mono">${renderLiveTimer(npLiveSince, item.buildElapsedText, { prefix: "已用 " })}</span>`
    );
  } else if (item.buildElapsedText && item.buildElapsedText !== "—") {
    chips.push(
      `<span class="np-pill mono" title="${escapeHtml(npBd.tooltip || "本次构建总用时")}">总用时 ${escapeHtml(item.buildElapsedText)}</span>`
    );
  }
  const liveGui = item._projectGroup?.liveSession;
  if (liveGui && liveGui.alive) {
    chips.push(
      `<button type="button" class="np-pill np-gui-live" data-select-run="${escapeHtml(liveGui.uid)}" title="当前已连接到本机运行中的 Vivado GUI（端口 ${escapeHtml(liveGui.port || "—")}），点击查看 GUI 实时状态"><span class="led led-ok"></span>GUI 已连接${liveGui.port ? ` :${escapeHtml(liveGui.port)}` : ""}</button>`
    );
  }

  const pctx = item._projectGroup?.projectContext || null;
  const vitis = pctx?.sibling_vitis || null;
  let linksHtml = "";
  if (vitis) {
    const styleTag =
      vitis.style === "unified"
        ? "Unified"
        : vitis.style === "classic"
          ? "Classic"
          : vitis.style === "standalone_cmake"
            ? "独立 CMake"
            : "目录";
    linksHtml = `
      <div class="nameplate-links">
        <button type="button" class="vitis-pill" data-open-vitis="${escapeHtml(vitis.console_url || "http://127.0.0.1:18766/")}" title="打开 Otter Vitis 控制台 (${escapeHtml(vitis.path)})">Vitis (${escapeHtml(styleTag)}) ↗</button>
        <button type="button" class="btn sm" data-open-folder="${escapeHtml(vitis.path)}" title="打开 Vitis 目录">Vitis 目录</button>
      </div>`;
  }

  return `<div class="nameplate"><div class="nameplate-chips">${chips.join("")}</div>${linksHtml}</div>`;
}

function renderProjectHistorySection(item) {
  const pg = item._projectGroup;
  if (!pg) return "";
  const fullBuilds = pg.fullBuilds || [];
  const auxScripts = pg.auxScripts || [];
  const allRuns = [...fullBuilds, ...auxScripts].sort((a, b) => (b.startedAt || 0) - (a.startedAt || 0));
  if (allRuns.length <= 1) return "";

  // WNS convergence trend (chronological oldest -> newest across builds with valid WNS)
  const timedBuilds = [...fullBuilds]
    .filter((b) => b.timing?.parse_status === "ok" && typeof b.timing.wns === "number")
    .reverse()
    .slice(-8);

  let trendHtml = "";
  if (timedBuilds.length >= 2) {
    const chainHtml = timedBuilds
      .map((b, idx) => {
        const active = b.uid === item._activeRunUid ? "true" : "false";
        const met = b.timing.met ? "true" : "false";
        const arrow = idx > 0 ? `<span class="trend-arrow">→</span>` : "";
        return `${arrow}<button type="button" class="trend-pt" data-select-run="${escapeHtml(b.uid)}" data-met="${met}" data-active="${active}" title="${escapeHtml(`${b.scriptLabel} · ${fmtTime(b.startedAt)} · ${b.elapsedText}`)}">${escapeHtml(fmtSlack(b.timing.wns))} ns</button>`;
      })
      .join("");

    const curIdx = timedBuilds.findIndex((b) => b.uid === item._activeRunUid);
    const refIdx = curIdx >= 1 ? curIdx : timedBuilds.length - 1;
    const curB = timedBuilds[refIdx];
    const prevB = refIdx >= 1 ? timedBuilds[refIdx - 1] : null;
    const deltas = [];
    if (curB && prevB) {
      const dw = curB.timing.wns - prevB.timing.wns;
      const wTone = dw > 0.0005 ? "good" : dw < -0.0005 ? "bad" : "";
      deltas.push(
        `<span class="delta-chip"${wTone ? ` data-tone="${wTone}"` : ""}>ΔWNS ${dw >= 0 ? "+" : ""}${dw.toFixed(3)} ns</span>`
      );
      for (const [k, lbl] of [
        ["lut", "LUT"],
        ["bram", "BRAM"],
        ["dsp", "DSP"],
      ]) {
        const a = curB.utilization?.[k];
        const p = prevB.utilization?.[k];
        if (a && p && typeof a.used === "number" && typeof p.used === "number") {
          const d = a.used - p.used;
          if (d !== 0) {
            deltas.push(`<span class="delta-chip">Δ${lbl} ${d > 0 ? "+" : ""}${d}</span>`);
          }
        }
      }
    }
    trendHtml = `
      <div class="trend-row" title="历次完整实现的 WNS 时序裕量对比：负值表示时序违例，正值表示时序收敛">
        <div class="trend-chain" aria-label="历次编译 WNS 时序变化"><span class="muted">历次 WNS 变化</span>${chainHtml}</div>
        ${deltas.length ? `<div class="delta-strip">${deltas.join("")}</div>` : ""}
      </div>`;
  }

  const visibleRuns = ui.activityShowAll ? allRuns.slice(0, 20) : allRuns.slice(0, 6);
  const rowsHtml = visibleRuns
    .map((b) => {
      const active = b.uid === item._activeRunUid ? "true" : "false";
      const led = ledClass(b.status, b.timing);
      const hasWns = b.timing?.parse_status === "ok" && typeof b.timing.wns === "number";
      const planText =
        b.pipeline?.intent?.target_label ||
        (b.jobRole === "aux_script" ? "工程 / BD / 辅助脚本" : "Vivado 构建脚本");
      const goalSuffix = b.goal ? `${b.goal} · ${planText}` : `计划：${planText}`;
      const resultText =
        statusBucket(b.status) === "running"
          ? b.pipeline?.headline || "运行中"
          : statusBucket(b.status) === "failed"
            ? b.pipeline?.problem?.short_tag || b.pipeline?.problem?.summary || "执行失败"
            : hasWns
              ? `${b.timing.met ? "通过" : "违例"} ${fmtSlack(b.timing.wns)} ns`
              : b.pipeline?.headline?.replace(/^已完成：/, "完成 · ") || STATUS_LABELS[b.status] || "完成";
      const resTone =
        statusBucket(b.status) === "running"
          ? "running"
          : statusBucket(b.status) === "failed"
            ? "fail"
            : hasWns
              ? b.timing.met
                ? "ok"
                : "warn"
              : "ok";
      const clientBadge = b.clientSource ? renderClientPill(b.clientSource) : "";
      const bSince = itemLiveSince(b);
      const bDurHtml = bSince
        ? renderLiveTimer(bSince, b.elapsedText, { compact: true })
        : escapeHtml(b.elapsedText);
      return `
        <button type="button" class="act-row" data-select-run="${escapeHtml(b.uid)}" data-active="${active}" title="${escapeHtml(`${b.scriptLabel} · 原计划：${planText} · 点击切换查看该次执行详情`)}">
          <span class="led ${led}"></span>
          <span class="mono act-time">${escapeHtml(fmtTime(b.startedAt))}</span>
          ${clientBadge}
          <span class="mono act-script">${escapeHtml(b.scriptLabel || "script.tcl")}</span>
          <span class="act-plan">${escapeHtml(goalSuffix)}</span>
          <span class="act-res mono" data-tone="${resTone}">${escapeHtml(resultText)}</span>
          <span class="muted mono act-dur">${bDurHtml}</span>
        </button>`;
    })
    .join("");

  const moreBtn =
    allRuns.length > 6
      ? `<button type="button" class="ug-link-btn act-more-btn" id="btn-toggle-all-activity">${ui.activityShowAll ? "收起到最近 6 条" : `展开全部 ${Math.min(allRuns.length, 20)} 条操作记录`}</button>`
      : "";

  return `
    <div>
      <div class="group-head">
        <span>智能体操作记录 · Agent Activity</span>
        <span class="group-head-sub">共 ${allRuns.length} 次调用 · 点击任意一条查看当次详情与日志</span>
      </div>
      <div class="group">
        <div class="hist-card">
          ${trendHtml}
          <div class="act-list">${rowsHtml}</div>
          ${moreBtn}
        </div>
      </div>
    </div>`;
}

function renderViolatingPathsSection(timing) {
  const paths = Array.isArray(timing?.violating_paths) ? timing.violating_paths : [];
  if (!paths.length) return "";
  const rows = paths
    .map((p) => {
      const clk =
        p.start_clock && p.end_clock
          ? p.start_clock === p.end_clock
            ? p.start_clock
            : `${p.start_clock} → ${p.end_clock}`
          : p.start_clock || p.end_clock || "—";
      const delayTxt = `L${p.levels ?? 0} · logic ${Number(p.logic_delay || 0).toFixed(2)} / route ${Number(p.route_delay || 0).toFixed(2)} ns`;
      return `
        <tr>
          <td class="mono"><span class="run-pill-wns" data-met="false">${escapeHtml(fmtSlack(p.slack))}</span></td>
          <td>
            <div class="vpath-endpoints">${escapeHtml(p.startpoint || "—")} → ${escapeHtml(p.endpoint || "—")}</div>
            ${p.advice ? `<div class="vpath-advice">${escapeHtml(p.advice)}</div>` : ""}
          </td>
          <td class="mono">${escapeHtml(clk)}</td>
          <td class="mono">${escapeHtml(delayTxt)}</td>
          <td><span class="vpath-tag" data-pat="${escapeHtml(p.pattern || "UNKNOWN")}">${escapeHtml(p.pattern || "UNKNOWN")}</span></td>
        </tr>`;
    })
    .join("");
  return `
    <div class="group">
      <div class="table-wrap">
        <table>
          <thead><tr><th>Slack (ns)</th><th>最差违例路径（起点 → 终点）</th><th>时钟域</th><th>层级与延迟</th><th>诊断模式</th></tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </div>`;
}

function renderArtifactsSection(item) {
  const pctx = item._projectGroup?.projectContext;
  const arts = Array.isArray(pctx?.artifacts) ? pctx.artifacts : [];
  if (!arts.length) return "";

  const bitArt = arts.find((x) => /\.(bit|pdi)$/i.test(String(x.path || x.name || "")));
  const bitArtPath = bitArt?.path || "";

  const rows = arts
    .map((a) => {
      const freshLabel = a.stale ? "早于最新 impl_1" : "与最新实现同步";
      const isHandoff = a.kind === "xsa" || a.kind === "hdf" || /\.(xsa|hdf)$/i.test(String(a.path || a.name || ""));
      let sendVitisBtn = "";
      if (isHandoff && a.path) {
        const qs = new URLSearchParams({ handoff: a.path });
        if (bitArtPath) qs.set("bit", bitArtPath);
        const vitisUrl = `http://127.0.0.1:18766/?${qs.toString()}`;
        sendVitisBtn = `<button type="button" class="btn sm primary" data-open-vitis="${escapeHtml(vitisUrl)}" title="跳转到 Vitis 控制台并自动预填硬件更新表单">送入 Vitis ↗</button>`;
      }
      return `
        <div class="art-row">
          <div class="art-left">
            <span class="art-kind" data-kind="${escapeHtml(a.kind)}">${escapeHtml(a.kind)}</span>
            <span class="mono">${escapeHtml(a.name)}</span>
            <span class="kind-chip">${escapeHtml(a.location)}</span>
            <span class="muted mono">${escapeHtml(fmtBytes(a.size))} · ${escapeHtml(fmtTime(a.mtime))}</span>
            <span class="art-fresh" data-stale="${a.stale ? "true" : "false"}">${escapeHtml(freshLabel)}</span>
          </div>
          <div class="art-acts">
            ${sendVitisBtn}
            <button type="button" class="btn sm" data-open-folder="${escapeHtml(a.path)}">定位</button>
            <button type="button" class="btn sm" data-copy-path="${escapeHtml(a.path)}">复制路径</button>
          </div>
        </div>`;
    })
    .join("");

  return `
    <div>
      <div class="group-head">
        <span>交付产物 · Artifacts</span>
        <span class="group-head-sub">${arts.length} 项 (.bit / .ltx / .xsa)</span>
      </div>
      <div class="group">
        <div class="art-list">${rows}</div>
      </div>
    </div>`;
}

function renderOverview(item) {
  const el = byId("tab-panel-overview");
  const hasPipeProblem = Boolean(item.pipeline?.problem);
  const errNote =
    item.errorMessage && !hasPipeProblem
      ? `<div class="toast-banner" data-kind="error">${escapeHtml(item.errorMessage)}</div>`
      : "";

  if (item.category === "debug_session") {
    const dbg = item.raw || {};
    const hw = dbg.hardware || {};
    const ilas = hw.ilas || [];
    const vios = hw.vios || [];
    el.innerHTML = `
      <div class="stack">
        ${errNote}
        <div>
          <div class="group-head">
            <span>调试会话状态</span>
            <span class="group-head-sub">revision ${escapeHtml(dbg.revision ?? 0)}</span>
          </div>
          <div class="group">
            <div class="meta-row"><span class="meta-k">目标 Target</span><span class="meta-v">${escapeHtml(dbg.selection?.target || "—")}</span></div>
            <div class="meta-row"><span class="meta-k">器件 Device</span><span class="meta-v">${escapeHtml(dbg.selection?.device || "—")}</span></div>
            <div class="meta-row"><span class="meta-k">控制权 Control</span><span class="meta-v">${escapeHtml(dbg.control || "manual")}</span></div>
            <div class="meta-row"><span class="meta-k">调试核数量</span><span class="meta-v">ILA ${ilas.length} / VIO ${vios.length}</span></div>
          </div>
        </div>
      </div>
    `;
    return;
  }

  const t = item.timing || {};
  const timingOk = t.parse_status === "ok";
  const tiles = [
    { key: "wns", label: "WNS · Setup 最差", val: timingOk ? t.wns : null },
    { key: "tns", label: "TNS · Setup 总负", val: timingOk ? t.tns : null },
    { key: "whs", label: "WHS · Hold 最差", val: timingOk ? t.whs : null },
    { key: "ths", label: "THS · Hold 总负", val: timingOk ? t.ths : null },
  ];

  const timingHtml = tiles
    .map((tile) => {
      const valid = typeof tile.val === "number" && Number.isFinite(tile.val);
      const tone = valid ? (tile.val < 0 ? "fail" : "ok") : "na";
      return `
        <div class="timing-tile" data-tone="${tone}">
          <span class="timing-label">${escapeHtml(tile.label)}</span>
          <span class="timing-val">${escapeHtml(fmtSlack(tile.val))}${valid ? '<span class="timing-unit">ns</span>' : ""}</span>
        </div>
      `;
    })
    .join("");

  const timingNote =
    t.parse_status === "no_timing_data"
      ? "报告摘要为 NA（无时序约束或无可分析端点）"
      : timingOk
        ? `${t.met ? "时序收敛 (MET)" : "存在时序违例"} · 阶段 ${t.stage || "unknown"}${typeof t.failing_endpoints === "number" ? ` · 失败端点 ${t.failing_endpoints}/${t.total_endpoints ?? "?"}` : ""}`
        : "尚未解析到有效时序报告（未知保持 —，绝不伪造 0）";

  const resMeta = [
    ["lut", "LUT 查找表"],
    ["ff", "FF 寄存器"],
    ["bram", "Block RAM"],
    ["dsp", "DSP 单元"],
  ];
  const util = item.utilization || {};
  if (util.uram && typeof util.uram.pct === "number") {
    resMeta.push(["uram", "UltraRAM"]);
  }
  const hasAnyUtil = resMeta.some(([k]) => util[k] && typeof util[k].pct === "number");
  const utilHtml = resMeta
    .map(([key, label]) => {
      const r = util[key];
      if (!r || typeof r.pct !== "number") {
        return `
          <div class="util-cell">
            <div class="util-row-top">
              <span class="util-name">${escapeHtml(label)}</span>
              <span class="util-nums">—</span>
            </div>
            <div class="util-bar-track"><div class="util-bar-fill" data-pct="0"></div></div>
          </div>
        `;
      }
      const pct = Math.max(0, Math.min(100, Number(r.pct)));
      const level = pct >= 85 ? "crit" : pct >= 70 ? "warn" : "ok";
      return `
        <div class="util-cell">
          <div class="util-row-top">
            <span class="util-name">${escapeHtml(label)}</span>
            <span class="util-nums">${escapeHtml(r.used)} / ${escapeHtml(r.avail)} (${pct.toFixed(2)}%)</span>
          </div>
          <div class="util-bar-track"><div class="util-bar-fill" data-level="${level}" data-pct="${pct}"></div></div>
        </div>
      `;
    })
    .join("");

  const utilSrc = String(item.raw?.utilization_source || "");
  let utilNoteText = "";
  if (!hasAnyUtil) {
    const synthStage = (item.pipeline?.stages || []).find((s) => s.id === "synth");
    if (synthStage && (synthStage.state === "not_run" || synthStage.state === "pending")) {
      utilNoteText = "顶层综合（synth_1）尚未执行完成，因此暂无资源占用报告。";
    } else if (statusBucket(item.status) === "running") {
      utilNoteText = "构建进行中，综合或布局布线产出 utilization 报告后将自动显示。";
    } else {
      utilNoteText = "未在输出目录或关联 .runs 中发现 utilization 报告。";
    }
  } else if (utilSrc.toLowerCase().includes("synth") && item.pipeline?.ooc_summary) {
    utilNoteText = "当前为综合后资源预估（不含 OOC IP 黑盒内部逻辑；最终整片占用以 impl_1 实现报告为准）。";
  }
  const utilNoteHtml = utilNoteText ? `<p class="util-note">${escapeHtml(utilNoteText)}</p>` : "";

  const pb = item.pblockUtilization;
  let pbHtml = "";
  if (pb && typeof pb === "object") {
    const pbItems = [
      ["LUT", pb.lut],
      ["FF", pb.ff],
      ["BRAM", pb.bram],
      ["DSP", pb.dsp],
    ]
      .filter(([, v]) => v && typeof v.pct === "number")
      .map(([lbl, v]) => `<span class="mono">${lbl} ${v.used}/${v.avail} (${Number(v.pct).toFixed(1)}%)</span>`);
    if (pbItems.length) {
      pbHtml = `<div class="util-pblock"><strong>Pblock 局部占用</strong>${pbItems.join("")}</div>`;
    }
  }

  const pipelineSection = renderPipelineSection(item);

  const hasEta = Boolean(item.eta && Array.isArray(item.eta.steps) && item.eta.steps.length);
  const isRunning = statusBucket(item.status) === "running";
  const etaCardHtml = hasEta ? renderEtaCard(item) : "";
  const flowNames = { impl: "Implementation", synth: "Synthesis", batch: "Batch / OOC" };
  const etaStepsCount = Number(item.eta?.total_steps || item.eta?.steps?.length || 0);
  const etaTopSection =
    isRunning && hasEta
      ? `<div>
           <div class="group-head">
             <span>构建进度与耗时参考</span>
             <span class="group-head-sub">${escapeHtml(flowNames[item.eta.flow] || item.eta.flow || "")}${Number.isFinite(etaStepsCount) && etaStepsCount > 0 ? ` · ${etaStepsCount} 阶段` : ""}</span>
           </div>
           <div class="group">${etaCardHtml}</div>
         </div>`
      : "";

  const progressBlock =
    !hasEta && typeof item.progressPct === "number"
      ? `<div class="progress-head-wrap">
           <div class="util-row-top">
             <span class="util-name">Vivado 原生进度</span>
             <span class="util-nums">${item.progressPct}%</span>
           </div>
           <div class="util-bar-track"><div class="util-bar-fill" data-pct="${Math.max(0, Math.min(100, item.progressPct))}"></div></div>
         </div>`
      : "";

  const timelineTopBlock = !isRunning && hasEta ? etaCardHtml : progressBlock;

  const phases = item.phases || [];
  const phaseHtml = phases.length
    ? `<ol class="timeline">${phases
        .slice(-16)
        .map(
          (p) =>
            `<li><span class="timeline-ln">L${escapeHtml(p.line || "?")}</span><span>${escapeHtml(p.text)}</span></li>`
        )
        .join("")}</ol>`
    : `<p class="muted group-pad">暂未观测到 Phase 阶段行。</p>`;

  const runsRows = (item.runs || []).length
    ? `<div>
         <div class="group-head">
           <span>工程 Runs 状态</span>
           <span class="group-head-sub">${item.runs.length} 个</span>
         </div>
         <div class="group">
           <div class="table-wrap">
             <table><thead><tr><th>Run</th><th>状态</th><th>目录</th></tr></thead><tbody>
             ${item.runs
               .map(
                 (r) =>
                   `<tr><td class="mono">${escapeHtml(r.run_id)}</td><td><span class="status-badge" data-status="${escapeHtml(r.status)}">${escapeHtml(STATUS_LABELS[r.status] || r.status)}</span></td><td class="mono">${escapeHtml(r.dir)}</td></tr>`
               )
               .join("")}
             </tbody></table>
           </div>
         </div>
       </div>`
    : "";

  const agentParts = [];
  if (item.clientSource) agentParts.push(item.clientSource);
  if (item.isLocalOwner === true && item.clientSource !== "本会话") agentParts.push("本会话");
  if (item.ownerPid) agentParts.push(`宿主 PID ${item.ownerPid}`);
  if (item.vivadoPid) agentParts.push(`Vivado PID ${item.vivadoPid}`);
  const agentMetaRow = agentParts.length
    ? `<div class="meta-row"><span class="meta-k">来源智能体</span><span class="meta-v">${escapeHtml(agentParts.join(" · "))}</span></div>`
    : "";

  const sessionParts = [item.sessionId, item.mode, item.port ? `port ${item.port}` : ""].filter(Boolean);
  const sessionMetaRow = sessionParts.length
    ? `<div class="meta-row"><span class="meta-k">会话 / 模式</span><span class="meta-v">${escapeHtml(sessionParts.join(" · "))}</span></div>`
    : "";

  const projectMetaRow =
    item.project && !item.top
      ? `<div class="meta-row"><span class="meta-k">所属工程</span><span class="meta-v">${escapeHtml(item.project)}</span></div>`
      : "";

  const nameplateHtml = renderNameplate(item);
  const liveAgentCard = renderLiveAgentCard(item);
  // While actively running with a live pipeline + agent card, skip the empty 4-tile verdict strip
  // (which otherwise duplicates "正在执行..." and 3 empty "暂无..." placeholders).
  const verdictStrip =
    isRunning && liveAgentCard && pipelineSection ? "" : renderResultVerdictStrip(item);
  const guiLiveBanner =
    item.jobRole === "session" && item.alive
      ? `<div class="gui-live-banner" data-alive="true">
           <span class="led led-ok"></span>
           <span>已接入 Vivado GUI 会话${item.port ? ` (port ${escapeHtml(item.port)})` : ""} · 同步展示工程时序、整片与按模块资源、告警及交付产物。</span>
         </div>`
      : "";
  const historySection = renderProjectHistorySection(item);
  const vpathsHtml = renderViolatingPathsSection(t);
  const hierSection = renderHierUtilSection(item);
  const artifactsSection = renderArtifactsSection(item);
  const canonicalPartVal = item.toolMeta?.part_canonical || item.part || "—";
  const datasheetRefVal = item.toolMeta?.datasheet_ref || "";
  const datasheetMetaRow = datasheetRefVal
    ? `<div class="meta-row"><span class="meta-k">手册对照</span><span class="meta-v">${escapeHtml(datasheetRefVal)}${item.toolMeta?.family ? ` · ${escapeHtml(item.toolMeta.family)}` : ""}</span></div>`
    : "";

  const nextOvHtml = `
    <div class="stack">
      ${errNote}
      ${nameplateHtml}
      ${liveAgentCard}
      ${verdictStrip}
      ${guiLiveBanner}
      ${pipelineSection}
      ${!pipelineSection ? etaTopSection : ""}
      ${historySection}

      <div>
        <div class="group-head">
          <span>时序裕量 · Timing</span>
          <span class="group-head-sub">${escapeHtml(t.source_report || "")}</span>
        </div>
        <div class="timing-strip">${timingHtml}</div>
        <p class="timing-caption">${escapeHtml(timingNote)}</p>
        ${vpathsHtml}
      </div>

      <div>
        <div class="group-head">
          <span>资源占用 · Utilization</span>
          <span class="group-head-sub">${escapeHtml(utilSrc)}</span>
        </div>
        <div class="group">
          <div class="util-grid">${utilHtml}</div>
          ${pbHtml}
          ${utilNoteHtml}
        </div>
      </div>

      ${hierSection}

      ${artifactsSection}

      <div>
        <div class="group-head"><span>元数据与路径</span></div>
        <div class="group">
          ${agentMetaRow}
          ${sessionMetaRow}
          ${projectMetaRow}
          <div class="meta-row"><span class="meta-k">Top 模块</span><span class="meta-v">${escapeHtml(item.top || "—")}</span></div>
          <div class="meta-row"><span class="meta-k">标准器件 Part</span><span class="meta-v">${escapeHtml(canonicalPartVal)}</span></div>
          ${datasheetMetaRow}
          <div class="meta-row"><span class="meta-k">工具链版本</span><span class="meta-v">${escapeHtml(item.toolMeta?.display || (item.version ? `Vivado ${item.version}` : "—"))}${item.toolMeta?.vendor === "Fudan Micro" ? " · 复旦微" : ""}</span></div>
          <div class="meta-row"><span class="meta-k">构建耗时 / 状态</span><span class="meta-v">${escapeHtml(item.buildElapsedText || item.elapsedText)}${typeof item.exitCode === "number" ? ` (rc=${item.exitCode})` : ""}</span></div>
          <div class="meta-row"><span class="meta-k">输出目录</span><span class="meta-v">${escapeHtml(item.outputDir || "—")}</span></div>
          <div class="meta-row"><span class="meta-k">主日志路径</span><span class="meta-v">${escapeHtml(item.logPath || "—")}</span></div>
          <div class="meta-row"><span class="meta-k">${item.xprPath ? "工程 .xpr" : "Tcl 脚本"}</span><span class="meta-v">${escapeHtml(item.xprPath || item.tclPath || "—")}</span></div>
        </div>
      </div>

      ${runsRows}

      <div>
        <div class="group-head">
          <span>阶段与进度时间线</span>
          <span class="group-head-sub">${escapeHtml(item.currentPhase || "—")}</span>
        </div>
        <div class="group">
          ${timelineTopBlock}
          ${phaseHtml}
        </div>
      </div>
    </div>
  `;

  if (el._lastHtml === nextOvHtml) return;
  const scrollHost = el.closest(".detail-scroll") || el.parentElement;
  const prevScrollTop = scrollHost ? scrollHost.scrollTop : 0;
  el.innerHTML = nextOvHtml;
  el._lastHtml = nextOvHtml;
  applyProgressWidths(el);
  if (scrollHost) scrollHost.scrollTop = prevScrollTop;

  const runsDet = el.querySelector("#pipe-runs-det");
  if (runsDet) {
    runsDet.addEventListener("toggle", () => {
      ui.runsDetOpen = runsDet.open;
    });
  }

  for (const btn of el.querySelectorAll("[data-select-run]")) {
    btn.addEventListener("click", () => {
      const runUid = btn.dataset.selectRun;
      if (runUid && item._cardUid) {
        ui.selectedRunByProj[item._cardUid] = runUid;
        ui.reportPreview = null;
        ui.reportReqId += 1;
        ui.reportFilter = "";
        renderAll();
      }
    });
  }
  for (const btn of el.querySelectorAll("[data-open-folder]")) {
    btn.addEventListener("click", () => {
      if (btn.dataset.openFolder) void handleOpenFolder(btn.dataset.openFolder);
    });
  }
  for (const btn of el.querySelectorAll("[data-copy-path]")) {
    btn.addEventListener("click", () => {
      if (btn.dataset.copyPath) void copyText(btn.dataset.copyPath);
    });
  }
  for (const btn of el.querySelectorAll("[data-open-vitis]")) {
    btn.addEventListener("click", () => {
      if (btn.dataset.openVitis) void handleOpenLocalUrl(btn.dataset.openVitis, { isConsole: false });
    });
  }
  for (const btn of el.querySelectorAll("[data-open-diag]")) {
    btn.addEventListener("click", () => {
      ui.activeTab = "diagnostics";
      renderAll();
    });
  }
  for (const btn of el.querySelectorAll("[data-open-log]")) {
    btn.addEventListener("click", () => {
      const lp = btn.dataset.openLog;
      if (lp) {
        ui.activeTab = "reports";
        void handleReadReport(lp, 400);
      }
    });
  }
  for (const btn of el.querySelectorAll("[data-live-cancel]")) {
    btn.addEventListener("click", () => {
      if (btn.dataset.liveCancel) void handleCancelJob(btn.dataset.liveCancel);
    });
  }
  for (const btn of el.querySelectorAll("[data-live-kill]")) {
    btn.addEventListener("click", () => {
      const p = Number(btn.dataset.liveKill);
      if (Number.isFinite(p) && p > 0) handleProcKillClick(p);
    });
  }
  byId("btn-toggle-all-activity")?.addEventListener("click", () => {
    ui.activityShowAll = !ui.activityShowAll;
    renderOverview(item);
  });
  bindHierUtilEvents(el, item);
}

function resolveItemHierInfo(item) {
  const direct = String(item.hierUtilReport || item.raw?.hier_utilization_report || "").trim();
  const dcp = String(item.dcpPath || item.raw?.dcp_path || "").trim();
  const dcpKey = dcp ? `dcp:${dcp}` : "";
  const dcpEntry = dcpKey ? ui.hierCache[dcpKey] : null;
  const rptPath = direct || (dcpEntry?.path ? String(dcpEntry.path) : "");
  const entry = (rptPath && ui.hierCache[rptPath]) || dcpEntry || null;
  return { rptPath, dcp, entry };
}

function sortHierTreeRows(rows, metricVal) {
  if (!Array.isArray(rows) || rows.length <= 1) return rows || [];
  const nodes = rows.map((row, idx) => ({ row, idx, children: [] }));
  const roots = [];
  const stack = [];
  for (const node of nodes) {
    const d = Number(node.row.depth || 0);
    if (node.row.is_self) {
      let parent = null;
      for (let i = stack.length - 1; i >= 0; i -= 1) {
        if (Number(stack[i].row.depth || 0) < d) {
          parent = stack[i];
          break;
        }
      }
      if (parent) parent.children.push(node);
      else roots.push(node);
    } else {
      while (stack.length && Number(stack[stack.length - 1].row.depth || 0) >= d) {
        stack.pop();
      }
      if (stack.length) stack[stack.length - 1].children.push(node);
      else roots.push(node);
      stack.push(node);
    }
  }
  const sortChildren = (arr) => {
    arr.sort((a, b) => {
      const diff = metricVal(b.row) - metricVal(a.row);
      if (diff !== 0) return diff;
      const lutDiff = Number(b.row.lut || 0) - Number(a.row.lut || 0);
      if (lutDiff !== 0) return lutDiff;
      return a.idx - b.idx;
    });
    for (const n of arr) {
      if (n.children.length) sortChildren(n.children);
    }
  };
  sortChildren(roots);
  const out = [];
  const walk = (arr) => {
    for (const n of arr) {
      out.push(n.row);
      if (n.children.length) walk(n.children);
    }
  };
  walk(roots);
  return out;
}

function renderHierUtilSection(item) {
  const { rptPath, dcp, entry } = resolveItemHierInfo(item);
  if (!rptPath && !dcp && !entry) return "";

  if (rptPath && !entry) {
    queueMicrotask(() => void handleLoadHierUtil(rptPath));
  }

  const headSub = entry?.hier
    ? `${entry.hier.design || ""} · ${entry.hier.design_state || ""} · ${entry.hier.total_rows || 0} 节点`.replace(/^[ ·]+|[ ·]+$/g, "")
    : rptPath
      ? basename(rptPath)
      : dcp
        ? basename(dcp)
        : "";

  let bodyHtml = "";
  if (entry?.loading) {
    bodyHtml = `<div class="hier-empty"><span class="led led-running"></span><span>${escapeHtml(entry.loadingText || "正在读取按模块资源占用…")}</span></div>`;
  } else if (entry?.error) {
    bodyHtml = `
      <div class="hier-empty">
        <span class="muted">加载失败：${escapeHtml(entry.error)}</span>
        ${rptPath ? `<button type="button" class="btn sm" data-hier-reload="${escapeHtml(rptPath)}">重试读取</button>` : ""}
        ${dcp ? `<button type="button" class="btn sm primary" data-hier-extract="${escapeHtml(dcp)}">从 DCP 重新提取</button>` : ""}
      </div>`;
  } else if (!entry?.hier?.rows?.length) {
    if (rptPath) {
      bodyHtml = `<div class="hier-empty"><span class="led led-running"></span><span>正在解析 ${escapeHtml(basename(rptPath))}…</span></div>`;
    } else if (dcp) {
      bodyHtml = `
        <div class="hier-empty">
          <span class="muted">Vivado 默认仅产出整片汇总；检测到检查点 <code class="mono">${escapeHtml(basename(dcp))}</code>，可一键只读提取按模块资源树与 Top 热点分布（本地缓存，下次秒开，不改动工程）。</span>
          <button type="button" class="btn sm primary" data-hier-extract="${escapeHtml(dcp)}">从 DCP 提取模块资源</button>
        </div>`;
    }
  } else {
    const h = entry.hier;
    const rows = Array.isArray(h.rows) ? h.rows : [];
    const hasUram = Boolean(h.has_uram);
    const sortKey = !hasUram && ui.hierSort === "uram" ? "lut" : ui.hierSort;
    const totals = h.totals || {};
    const chipAvail = Number(item.utilization?.[sortKey]?.avail || 0);
    const hasChipAvail = Number.isFinite(chipAvail) && chipAvail > 0;
    const basis = hasChipAvail && ui.hierBasis === "chip" ? "chip" : "design";
    const designDenom =
      sortKey === "ff"
        ? Number(totals.ff || 0)
        : sortKey === "bram"
          ? Number(totals.bram || 0)
          : sortKey === "uram"
            ? Number(totals.uram || 0)
            : sortKey === "dsp"
              ? Number(totals.dsp || 0)
              : Number(totals.lut || 0);
    const activeDenom = basis === "chip" ? chipAvail : designDenom;
    const metricVal = (r) =>
      sortKey === "ff"
        ? Number(r.ff || 0)
        : sortKey === "bram"
          ? Number(r.bram || 0)
          : sortKey === "uram"
            ? Number(r.uram || 0)
            : sortKey === "dsp"
              ? Number(r.dsp || 0)
              : Number(r.lut || 0);

    // Summary strip (LUT breakdown + BRAM36/18 + FF + DSP)
    const rootRow = rows[0] || {};
    const sumPills = [];
    if (typeof totals.lut === "number") {
      const lutDet =
        rootRow.logic_lut !== undefined
          ? ` (Logic ${rootRow.logic_lut} · LUTRAM ${rootRow.lutram ?? 0} · SRL ${rootRow.srl ?? 0})`
          : "";
      sumPills.push(`<span class="hier-sum-chip mono">LUT <strong>${escapeHtml(totals.lut)}</strong><span class="muted">${escapeHtml(lutDet)}</span></span>`);
    }
    if (typeof totals.ff === "number") {
      sumPills.push(`<span class="hier-sum-chip mono">FF <strong>${escapeHtml(totals.ff)}</strong></span>`);
    }
    if (typeof totals.bram === "number") {
      const brDet =
        rootRow.ramb36 !== undefined
          ? ` (36K×${rootRow.ramb36} · 18K×${rootRow.ramb18 ?? 0})`
          : "";
      sumPills.push(`<span class="hier-sum-chip mono">BRAM <strong>${escapeHtml(totals.bram)}</strong><span class="muted">${escapeHtml(brDet)}</span></span>`);
    }
    if (hasUram && typeof totals.uram === "number") {
      sumPills.push(`<span class="hier-sum-chip mono">URAM <strong>${escapeHtml(totals.uram)}</strong></span>`);
    }
    if (typeof totals.dsp === "number") {
      sumPills.push(`<span class="hier-sum-chip mono">DSP <strong>${escapeHtml(totals.dsp)}</strong></span>`);
    }
    const summaryStripHtml = sumPills.length
      ? `<div class="hier-summary-strip">${sumPills.join("")}</div>`
      : "";

    // Top-5 major consumers (L1 children of root for clean non-overlapping distribution)
    const l1Rows = rows.filter((r) => Number(r.depth || 0) === 1 && metricVal(r) > 0);
    const distPool = l1Rows.length
      ? l1Rows
      : rows.filter((r, idx) => idx > 0 && !r.is_self && metricVal(r) > 0);
    const top5 = [...distPool]
      .sort((a, b) => metricVal(b) - metricVal(a))
      .slice(0, 5);
    let distHtml = "";
    if (top5.length && designDenom > 0) {
      let coveredPct = 0;
      const segs = [];
      const chips = [];
      top5.forEach((r, idx) => {
        const mv = metricVal(r);
        const dpct = Math.min(100, (mv / designDenom) * 100);
        const cpct = hasChipAvail ? Math.min(100, (mv / chipAvail) * 100) : null;
        coveredPct += dpct;
        const isFiltered = ui.hierSearch.trim().toLowerCase() === String(r.instance || "").toLowerCase();
        const chipTip = `${r.path || r.instance} (${r.module || "—"}) · ${sortKey.toUpperCase()} ${mv} · 占本设计 ${dpct.toFixed(1)}%${cpct !== null ? ` · 占整片 ${cpct.toFixed(2)}%` : ""} — 点击筛选该模块`;
        segs.push(
          `<div class="hier-dist-seg" data-slot="${idx}" data-pct="${dpct.toFixed(2)}" title="${escapeHtml(chipTip)}"></div>`
        );
        chips.push(
          `<button type="button" class="hier-dist-chip${isFiltered ? " active" : ""}" data-hier-focus="${escapeHtml(r.instance)}" title="${escapeHtml(chipTip)}">
             <span class="hier-dist-dot" data-slot="${idx}"></span>
             <span class="mono hier-dist-name">${escapeHtml(r.instance)}</span>
             <span class="mono hier-dist-val">${dpct.toFixed(1)}%${cpct !== null ? `<span class="muted"> (片${cpct.toFixed(1)}%)</span>` : ""}</span>
           </button>`
        );
      });
      const restCount = Math.max(0, distPool.length - top5.length);
      const restPct = Math.max(0, 100 - coveredPct);
      if (restPct >= 0.3 && (restCount > 0 || restPct >= 0.5)) {
        const restLabel = restCount > 0 ? `其余 ${restCount} 个模块` : "其余";
        const restChipPct = hasChipAvail ? (restPct / 100) * ((designDenom / chipAvail) * 100) : null;
        segs.push(
          `<div class="hier-dist-seg" data-slot="other" data-pct="${restPct.toFixed(2)}" title="${escapeHtml(`${restLabel}合计 ${restPct.toFixed(1)}%`)}"></div>`
        );
        chips.push(
          `<span class="hier-dist-chip hier-dist-chip-other" title="${escapeHtml(`${restLabel}合计占本设计 ${restPct.toFixed(1)}%`)}">
             <span class="hier-dist-dot" data-slot="other"></span>
             <span class="hier-dist-name">${escapeHtml(restLabel)}</span>
             <span class="mono hier-dist-val">${restPct.toFixed(1)}%${restChipPct !== null ? `<span class="muted"> (片${restChipPct.toFixed(1)}%)</span>` : ""}</span>
           </span>`
        );
      }
      distHtml = `
        <div class="hier-dist-wrap">
          <div class="hier-dist-head">
            <span>Top 模块 ${escapeHtml(sortKey.toUpperCase())} 分布（顶层子模块 · 点击可一键聚焦）</span>
            <span class="mono muted">${escapeHtml(sortKey.toUpperCase())} 总计 ${escapeHtml(designDenom)}${hasChipAvail ? ` / 整片 ${escapeHtml(chipAvail)} (${((designDenom / chipAvail) * 100).toFixed(1)}%)` : ""}</span>
          </div>
          <div class="hier-dist-bar" aria-label="Top 模块资源分布">${segs.join("")}</div>
          <div class="hier-dist-legend">${chips.join("")}</div>
        </div>`;
    }

    const orderedRows = ui.hierView === "tree" ? sortHierTreeRows(rows, metricVal) : rows;

    // Precompute which tree nodes have children
    const hasChild = new Set();
    for (let i = 0; i < orderedRows.length - 1; i += 1) {
      if (!orderedRows[i].is_self && Number(orderedRows[i + 1].depth || 0) > Number(orderedRows[i].depth || 0)) {
        hasChild.add(orderedRows[i].path || orderedRows[i].instance);
      }
    }

    const q = ui.hierSearch.trim().toLowerCase();
    const isHotspot = (r) => {
      if (!ui.hierHotspotOnly || Number(r.depth || 0) === 0 || activeDenom <= 0) return true;
      return (metricVal(r) / activeDenom) * 100 >= 1.0;
    };
    let displayRows = [];
    let matchedCount = 0;
    if (ui.hierView === "flat") {
      const flatAll = orderedRows
        .filter((r, idx) => {
          if (idx === 0 && !q) return false;
          if (ui.hierHideSelf && r.is_self) return false;
          if (!isHotspot(r)) return false;
          if (!q) return true;
          return `${r.instance} ${r.module} ${r.path}`.toLowerCase().includes(q);
        })
        .sort((a, b) => metricVal(b) - metricVal(a) || Number(b.lut || 0) - Number(a.lut || 0));
      matchedCount = flatAll.length;
      displayRows = flatAll.slice(0, 120);
    } else {
      let skipDepth = null;
      const treeAll = [];
      for (const r of orderedRows) {
        const d = Number(r.depth || 0);
        if (skipDepth !== null) {
          if (d > skipDepth) continue;
          skipDepth = null;
        }
        if (ui.hierHideSelf && r.is_self) continue;
        if (!q && d > ui.hierMaxDepth) continue;
        if (!q && !isHotspot(r)) continue;
        if (q && !`${r.instance} ${r.module} ${r.path}`.toLowerCase().includes(q)) continue;
        treeAll.push(r);
        const pKey = r.path || r.instance;
        if (!q && !r.is_self && ui.hierCollapsed.has(pKey)) {
          skipDepth = d;
        }
      }
      matchedCount = treeAll.length;
      displayRows = treeAll.slice(0, 400);
    }

    const sortPills = [
      ["lut", "LUT"],
      ["ff", "FF"],
      ["bram", "BRAM"],
      ...(hasUram ? [["uram", "URAM"]] : []),
      ["dsp", "DSP"],
    ]
      .map(
        ([k, lbl]) =>
          `<button type="button" class="hier-pill${sortKey === k ? " active" : ""}" data-hier-sort="${k}">${lbl}</button>`
      )
      .join("");

    const basisPills = hasChipAvail
      ? `<div class="hier-ctrl-group">
           <span class="hier-ctrl-lbl">基准</span>
           <button type="button" class="hier-pill${basis === "design" ? " active" : ""}" data-hier-basis="design" title="以当前设计总用量为 100%">占设计</button>
           <button type="button" class="hier-pill${basis === "chip" ? " active" : ""}" data-hier-basis="chip" title="以芯片整片总容量为 100%">占整片</button>
         </div>`
      : "";

    const depthPills =
      ui.hierView === "tree"
        ? [
            [1, "L1"],
            [2, "L2"],
            [3, "L3"],
            [4, "L4"],
            [99, "全部"],
          ]
            .map(
              ([d, lbl]) =>
                `<button type="button" class="hier-pill${ui.hierMaxDepth === d ? " active" : ""}" data-hier-depth="${d}">${lbl}</button>`
            )
            .join("")
        : "";

    const trHtml = displayRows.length
      ? displayRows
          .map((r) => {
            const d = Number(r.depth || 0);
            const depthAttr = ui.hierView === "tree" ? Math.min(6, d) : 0;
            const pKey = r.path || r.instance;
            const collapsible = ui.hierView === "tree" && !q && !r.is_self && hasChild.has(pKey);
            const collapsed = collapsible && ui.hierCollapsed.has(pKey);
            const mv = metricVal(r);
            const pct = activeDenom > 0 ? Math.min(100, (mv / activeDenom) * 100) : 0;
            const designPct = designDenom > 0 ? Math.min(100, (mv / designDenom) * 100) : 0;
            const chipPct = hasChipAvail ? Math.min(100, (mv / chipAvail) * 100) : null;
            const pctTip =
              chipPct !== null
                ? `占本设计 ${designPct.toFixed(2)}% · 占整片 ${chipPct.toFixed(2)}% (片容量 ${chipAvail})`
                : `占本设计 ${designPct.toFixed(2)}%`;
            const lutTip = `Logic ${r.logic_lut ?? 0} · LUTRAM ${r.lutram ?? 0} · SRL ${r.srl ?? 0}`;
            const bramTip = `RAMB36 ${r.ramb36 ?? 0} · RAMB18 ${r.ramb18 ?? 0}`;
            const toggleBtn = collapsible
              ? `<button type="button" class="hier-toggle" data-hier-toggle="${escapeHtml(pKey)}" aria-label="展开/折叠">${collapsed ? "▸" : "▾"}</button>`
              : `<span class="hier-toggle-pad"></span>`;
            return `
              <tr class="${r.is_self ? "hier-self-row" : ""}">
                <td class="hier-inst-cell" data-depth="${depthAttr}" title="${escapeHtml(`${r.path || r.instance}（点击复制层级路径）`)}">
                  <div class="hier-inst-wrap">${toggleBtn}<button type="button" class="hier-inst-btn mono" data-copy-path="${escapeHtml(r.path || r.instance)}">${escapeHtml(r.instance)}</button></div>
                </td>
                <td class="hier-mod-cell mono" title="${escapeHtml(r.module)}">${escapeHtml(r.module)}</td>
                <td class="hier-pct-cell" title="${escapeHtml(pctTip)}">
                  <div class="hier-bar-wrap">
                    <div class="hier-bar-track"><div class="hier-bar-fill" data-pct="${pct.toFixed(1)}"></div></div>
                    <span class="mono hier-pct-num">${pct.toFixed(1)}%</span>
                  </div>
                </td>
                <td class="mono num" title="${escapeHtml(lutTip)}">${escapeHtml(r.lut)}</td>
                <td class="mono num">${escapeHtml(r.ff)}</td>
                <td class="mono num" title="${escapeHtml(bramTip)}">${escapeHtml(r.bram)}</td>
                ${hasUram ? `<td class="mono num">${escapeHtml(r.uram)}</td>` : ""}
                <td class="mono num">${escapeHtml(r.dsp)}</td>
              </tr>`;
          })
          .join("")
      : `<tr><td colspan="${hasUram ? 8 : 7}" class="muted">没有匹配当前筛选条件的模块。</td></tr>`;

    bodyHtml = `
      ${summaryStripHtml}
      ${distHtml}
      <div class="hier-toolbar">
        <div class="hier-ctrl-group">
          <button type="button" class="hier-pill${ui.hierView === "tree" ? " active" : ""}" data-hier-view="tree">层级树</button>
          <button type="button" class="hier-pill${ui.hierView === "flat" ? " active" : ""}" data-hier-view="flat">消耗排行</button>
        </div>
        <div class="hier-ctrl-group">
          <span class="hier-ctrl-lbl">指标</span>
          ${sortPills}
        </div>
        ${basisPills}
        ${depthPills ? `<div class="hier-ctrl-group"><span class="hier-ctrl-lbl">深度</span>${depthPills}</div>` : ""}
        <div class="hier-ctrl-group hier-ctrl-right">
          <label class="hier-check" title="仅显示占比 ≥ 1% 的主要资源消耗模块"><input type="checkbox" id="hier-hotspot-only"${ui.hierHotspotOnly ? " checked" : ""} /> 仅看 ≥1%</label>
          <label class="hier-check"><input type="checkbox" id="hier-hide-self"${ui.hierHideSelf ? " checked" : ""} /> 隐藏 (self)</label>
          <input type="search" class="hier-search" id="hier-search-input" placeholder="筛选模块/实例…" value="${escapeHtml(ui.hierSearch)}" />
          ${entry.path ? `<button type="button" class="btn sm" data-open-log="${escapeHtml(entry.path)}">看原文</button>` : ""}
        </div>
      </div>
      <div class="table-wrap hier-table-wrap">
        <table class="hier-table">
          <thead>
            <tr>
              <th>Instance</th>
              <th>Module</th>
              <th>${escapeHtml(sortKey.toUpperCase())} ${basis === "chip" ? "占整片" : "占设计"}</th>
              <th class="num">LUT</th>
              <th class="num">FF</th>
              <th class="num">BRAM</th>
              ${hasUram ? '<th class="num">URAM</th>' : ""}
              <th class="num">DSP</th>
            </tr>
          </thead>
          <tbody>${trHtml}</tbody>
        </table>
      </div>
      ${matchedCount > displayRows.length || h.truncated ? `<div class="hier-table-foot">已按 ${escapeHtml(sortKey.toUpperCase())} 排序展示 ${displayRows.length}${matchedCount > displayRows.length ? ` / ${matchedCount}` : ""} 项${h.truncated ? `（报告共 ${escapeHtml(h.total_rows || rows.length)} 节点，已完整保留所有顶层与热点模块）` : ""}</div>` : ""}
    `;
  }

  return `
    <div>
      <div class="group-head">
        <span>按模块资源 · Utilization by Hierarchy</span>
        <span class="group-head-sub">${escapeHtml(headSub)}</span>
      </div>
      <div class="group">${bodyHtml}</div>
    </div>
  `;
}

function bindHierUtilEvents(el, item) {
  for (const btn of el.querySelectorAll("[data-hier-extract]")) {
    btn.addEventListener("click", () => {
      if (btn.dataset.hierExtract) void handleExtractHierUtil(btn.dataset.hierExtract);
    });
  }
  for (const btn of el.querySelectorAll("[data-hier-reload]")) {
    btn.addEventListener("click", () => {
      if (btn.dataset.hierReload) void handleLoadHierUtil(btn.dataset.hierReload, { force: true });
    });
  }
  for (const btn of el.querySelectorAll("[data-hier-view]")) {
    btn.addEventListener("click", () => {
      ui.hierView = btn.dataset.hierView || "tree";
      renderOverview(item);
    });
  }
  for (const btn of el.querySelectorAll("[data-hier-sort]")) {
    btn.addEventListener("click", () => {
      ui.hierSort = btn.dataset.hierSort || "lut";
      renderOverview(item);
    });
  }
  for (const btn of el.querySelectorAll("[data-hier-basis]")) {
    btn.addEventListener("click", () => {
      ui.hierBasis = btn.dataset.hierBasis === "chip" ? "chip" : "design";
      renderOverview(item);
    });
  }
  for (const btn of el.querySelectorAll("[data-hier-focus]")) {
    btn.addEventListener("click", () => {
      const target = String(btn.dataset.hierFocus || "");
      ui.hierSearch = ui.hierSearch.trim().toLowerCase() === target.toLowerCase() ? "" : target;
      renderOverview(item);
    });
  }
  for (const btn of el.querySelectorAll("[data-hier-depth]")) {
    btn.addEventListener("click", () => {
      const d = Number(btn.dataset.hierDepth);
      if (Number.isFinite(d)) {
        ui.hierMaxDepth = d;
        renderOverview(item);
      }
    });
  }
  for (const btn of el.querySelectorAll("[data-hier-toggle]")) {
    btn.addEventListener("click", () => {
      const k = btn.dataset.hierToggle;
      if (!k) return;
      if (ui.hierCollapsed.has(k)) ui.hierCollapsed.delete(k);
      else ui.hierCollapsed.add(k);
      renderOverview(item);
    });
  }
  const hotCb = el.querySelector("#hier-hotspot-only");
  if (hotCb) {
    hotCb.addEventListener("change", () => {
      ui.hierHotspotOnly = Boolean(hotCb.checked);
      renderOverview(item);
    });
  }
  const hideCb = el.querySelector("#hier-hide-self");
  if (hideCb) {
    hideCb.addEventListener("change", () => {
      ui.hierHideSelf = Boolean(hideCb.checked);
      renderOverview(item);
    });
  }
  const searchEl = el.querySelector("#hier-search-input");
  if (searchEl) {
    searchEl.addEventListener("input", () => {
      const pos = searchEl.selectionStart;
      ui.hierSearch = searchEl.value;
      renderOverview(item);
      const next = byId("hier-search-input");
      if (next) {
        next.focus();
        if (typeof pos === "number") next.setSelectionRange(pos, pos);
      }
    });
  }
}

function renderDiagnostics(item) {
  const el = byId("tab-panel-diagnostics");
  const d = item.diagnostics || {};
  const issues = [...pickPrimaryIssues(d), ...(Array.isArray(d.warning_items) ? d.warning_items : [])];
  const query = ui.diagSearch.trim().toLowerCase();

  const filtered = issues.filter((issue) => {
    if (ui.diagSev !== "ALL" && issue.severity !== ui.diagSev) return false;
    if (!query) return true;
    const hay = `${issue.id} ${issue.category} ${issue.message} ${(issue.files || []).join(" ")}`.toLowerCase();
    return hay.includes(query);
  });

  const sLower = String(item.status || "").toLowerCase();
  const alertTone = WATCH_ALERT_TONES[sLower] || "";
  const alertSev = alertTone === "warn" ? "CRITICAL WARNING" : "ERROR";
  let watchAlertHtml = "";
  if (alertTone && (ui.diagSev === "ALL" || ui.diagSev === alertSev)) {
    const label = STATUS_LABELS[sLower] || item.status;
    const sys = ui.state?.system;
    let msg = item.errorMessage || "";
    if (!msg) {
      if (sLower === "stalled") {
        msg = `运行日志与阶段长时间未推进${item.currentPhase ? `（停留在 ${item.currentPhase}）` : ""}，请检查 Vivado 进程 CPU 占用与日志。`;
      } else if (sLower === "memory_critical") {
        const ramNote =
          sys && typeof sys.ram_pct === "number"
            ? `（当前主机 RAM ${sys.ram_pct.toFixed(1)}%，可用 ${Number(sys.ram_avail_gb || 0).toFixed(1)} GB）`
            : "";
        msg = `主机内存进入高危水位${ramNote}，请留意 OOM 风险并检查并发 EDA 进程。`;
      } else if (sLower === "early_error") {
        msg = "日志中提前检测到致命错误，请核查下方诊断条目与 runme.log 尾部。";
      } else {
        msg = "运行子进程异常退出且未写出正常结束标记，请核查取证与日志。";
      }
    }
    watchAlertHtml = `<div class="group">
      <div class="diag-row" data-sev="${alertSev}">
        <div class="diag-row-head">
          <div class="diag-chips">
            <span class="sev-tag" data-sev="${alertSev}">${escapeHtml(label)}</span>
            <span class="id-tag">WATCH EVENT</span>
          </div>
          ${item.currentPhase ? `<span class="muted">${escapeHtml(item.currentPhase)}</span>` : ""}
        </div>
        <p class="diag-msg">${escapeHtml(msg)}</p>
      </div>
    </div>`;
  }

  const forensics = item.forensics;
  const forensicsHtml = forensics && forensics.silent_exit_suspected
    ? `<div class="group">
         <div class="diag-row" data-sev="ERROR">
           <div class="diag-row-head">
             <div class="diag-chips">
               <span class="sev-tag" data-sev="ERROR">静默退出取证</span>
               <span class="id-tag">Vivado_init.tcl / WER</span>
             </div>
           </div>
           <p class="diag-msg">${escapeHtml(forensics.reason || "子进程非零退出且无标准 ERROR 行")}</p>
           <div class="diag-sug">${escapeHtml(
             (forensics.vivado_init || [])
               .map((f) => `${f.path}: ${f.exists ? (f.max_threads ? `maxThreads=${f.max_threads}` : "未设 maxThreads") : "不存在"}`)
               .join(" | ")
           )}</div>
         </div>
       </div>`
    : "";

  const rowsHtml = filtered.length
    ? `<div class="group diag-list">${filtered
        .map(
          (issue) => `
          <div class="diag-row" data-sev="${escapeHtml(issue.severity)}">
            <div class="diag-row-head">
              <div class="diag-chips">
                <span class="sev-tag" data-sev="${escapeHtml(issue.severity)}">${escapeHtml(issue.severity)}</span>
                <span class="id-tag">[${escapeHtml(issue.id || "UNKNOWN")}]</span>
                ${issue.count > 1 ? `<span class="count-tag">×${escapeHtml(issue.count)}</span>` : ""}
                ${issue.line ? `<span class="muted">L${escapeHtml(issue.line)}</span>` : ""}
              </div>
              <span class="muted">${escapeHtml((issue.files || []).join(", "))}</span>
            </div>
            <p class="diag-msg">${escapeHtml(issue.message || "")}</p>
            ${issue.suggestion && issue.category !== "UNKNOWN" ? `<div class="diag-sug">${escapeHtml(issue.suggestion)}</div>` : ""}
          </div>`
        )
        .join("")}</div>`
    : `<div class="group group-pad"><p class="muted">当前过滤条件下无告警或错误条目。${d.scope ? ` (${escapeHtml(d.scope)})` : ""}</p></div>`;

  const nextDiagHtml = `
    <div class="stack">
      <div class="diag-toolbar">
        <div class="seg seg-sm" role="group" aria-label="严重度筛选">
          <button type="button" class="pill-btn${ui.diagSev === "ALL" ? " active" : ""}" data-sev="ALL">全部 (${issues.length})</button>
          <button type="button" class="pill-btn${ui.diagSev === "ERROR" ? " active" : ""}" data-sev="ERROR">ERROR (${d.errors ?? 0})</button>
          <button type="button" class="pill-btn${ui.diagSev === "CRITICAL WARNING" ? " active" : ""}" data-sev="CRITICAL WARNING">CRITICAL (${d.critical_warnings ?? 0})</button>
          <button type="button" class="pill-btn${ui.diagSev === "WARNING" ? " active" : ""}" data-sev="WARNING">WARNING (${d.warnings ?? 0})</button>
        </div>
        <div class="search-field diag-search-box">
          <svg class="search-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true">
            <circle cx="7" cy="7" r="4.5" stroke="currentColor" stroke-width="1.4"/>
            <path d="m10.5 10.5 3 3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
          </svg>
          <input id="diag-search-input" type="search" value="${escapeHtml(ui.diagSearch)}" placeholder="搜索消息、ID 或文件…" aria-label="搜索诊断条目" />
        </div>
      </div>
      ${watchAlertHtml}
      ${forensicsHtml}
      ${rowsHtml}
    </div>
  `;
  if (el._lastHtml === nextDiagHtml) return;
  const diagScrollHost = el.closest(".detail-scroll") || el.parentElement;
  const diagPrevScroll = diagScrollHost ? diagScrollHost.scrollTop : 0;
  el.innerHTML = nextDiagHtml;
  el._lastHtml = nextDiagHtml;
  if (diagScrollHost) diagScrollHost.scrollTop = diagPrevScroll;

  for (const btn of el.querySelectorAll(".pill-btn")) {
    btn.addEventListener("click", () => {
      ui.diagSev = btn.dataset.sev;
      renderDiagnostics(item);
    });
  }
  const searchEl = byId("diag-search-input");
  if (searchEl) {
    searchEl.addEventListener("input", (ev) => {
      ui.diagSearch = ev.target.value;
      const pos = ev.target.selectionStart;
      renderDiagnostics(item);
      const nextEl = byId("diag-search-input");
      if (nextEl) {
        nextEl.focus({ preventScroll: true });
        if (typeof pos === "number") nextEl.setSelectionRange(pos, pos);
      }
    });
  }
}

function classifyLogLine(text) {
  const s = String(text || "").trimStart();
  if (s.startsWith("ERROR:")) return "err";
  if (s.startsWith("CRITICAL WARNING:")) return "cw";
  return "";
}

function renderReports(item) {
  const el = byId("tab-panel-reports");
  const reports = [...(item.reports || [])];
  if (item.logPath && !reports.some((r) => r.path === item.logPath)) {
    reports.unshift({ name: basename(item.logPath), path: item.logPath, kind: "log", size: 0 });
  }
  if (item.tclPath && !reports.some((r) => r.path === item.tclPath)) {
    reports.push({ name: basename(item.tclPath), path: item.tclPath, kind: "tcl", size: 0 });
  }

  const chipsHtml = reports.length
    ? reports
        .map((r) => {
          const selected = ui.reportPreview?.path === r.path;
          const staleNote = r.freshness === "stale" ? " (过期)" : r.freshness === "mismatched" ? " (不匹配)" : "";
          return `<button type="button" class="rpt-chip" data-rpath="${escapeHtml(r.path)}" data-selected="${selected}">
            <span>${escapeHtml(r.name)}${escapeHtml(staleNote)}</span>
            ${r.size ? `<span class="muted">${escapeHtml(fmtBytes(r.size))}</span>` : ""}
          </button>`;
        })
        .join("")
    : `<p class="muted">当前目标下未发现 .rpt 或 .log 文件。</p>`;

  let viewerTitle = "日志尾部预览";
  let viewerMeta = `${(item.logTail || []).length} 行`;
  let viewerLines = item.logTail || [];
  let isTruncated = false;
  let activePath = "";
  let viewerError = "";
  let isLoading = false;

  if (ui.reportPreview) {
    viewerTitle = ui.reportPreview.name || basename(ui.reportPreview.path);
    activePath = ui.reportPreview.path || "";
    isLoading = Boolean(ui.reportPreview.loading);
    viewerError = ui.reportPreview.error || "";
    if (!isLoading && !viewerError) {
      viewerLines = ui.reportPreview.lines || [];
      isTruncated = Boolean(ui.reportPreview.truncated);
      viewerMeta = `第 ${ui.reportPreview.start_line}–${ui.reportPreview.start_line + viewerLines.length - 1} 行 / 共 ${ui.reportPreview.total_lines} 行${isTruncated ? " (已截断)" : ""}`;
    }
  }

  const kw = ui.reportFilter.trim().toLowerCase();
  const visibleLines = kw
    ? viewerLines.filter((ln) => String(ln.text || "").toLowerCase().includes(kw))
    : viewerLines;

  const linesBody = isLoading
    ? `<div class="terminal-msg">正在按需加载报告正文…</div>`
    : viewerError
      ? `<div class="terminal-msg err">加载失败: ${escapeHtml(viewerError)}</div>`
      : visibleLines.length
        ? visibleLines
            .map(
              (ln) =>
                `<div class="term-line" data-level="${classifyLogLine(ln.text)}"><span class="term-ln">${escapeHtml(ln.line || "")}</span><span class="term-txt">${escapeHtml(ln.text || "")}</span></div>`
            )
            .join("")
        : `<div class="terminal-msg">没有匹配的行或内容为空。</div>`;

  const nextRptHtml = `
    <div class="stack">
      <div>
        <div class="group-head">
          <span>报告与脚本文件</span>
          <span class="group-head-sub">点击文件名按需读取 · 零 Token</span>
        </div>
        <div class="group">
          <div class="report-chips">${chipsHtml}</div>
        </div>
      </div>

      <div class="terminal-box">
        <div class="terminal-header">
          <div class="terminal-title-wrap">
            <span class="terminal-title">${escapeHtml(viewerTitle)}</span>
            <span>${escapeHtml(viewerMeta)}</span>
          </div>
          <div class="terminal-tools">
            <div class="search-field">
              <svg class="search-icon" viewBox="0 0 16 16" width="13" height="13" fill="none" aria-hidden="true">
                <circle cx="7" cy="7" r="4.5" stroke="currentColor" stroke-width="1.4"/>
                <path d="m10.5 10.5 3 3" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/>
              </svg>
              <input id="report-filter-input" type="search" value="${escapeHtml(ui.reportFilter)}" placeholder="行内关键字过滤…" aria-label="过滤报告行" />
            </div>
            ${activePath && isTruncated ? `<button type="button" class="btn" id="btn-load-more-rpt">加载 1500 行</button>` : ""}
          </div>
        </div>
        <div class="terminal-lines">${linesBody}</div>
      </div>
    </div>
  `;
  if (el._lastHtml === nextRptHtml) return;
  const rptScrollHost = el.closest(".detail-scroll") || el.parentElement;
  const rptPrevScroll = rptScrollHost ? rptScrollHost.scrollTop : 0;
  el.innerHTML = nextRptHtml;
  el._lastHtml = nextRptHtml;
  if (rptScrollHost) rptScrollHost.scrollTop = rptPrevScroll;

  for (const btn of el.querySelectorAll(".rpt-chip")) {
    btn.addEventListener("click", () => handleReadReport(btn.dataset.rpath, 300));
  }
  const loadMoreBtn = byId("btn-load-more-rpt");
  if (loadMoreBtn && activePath) {
    loadMoreBtn.addEventListener("click", () => handleReadReport(activePath, 1500));
  }
  const rptFilterEl = byId("report-filter-input");
  if (rptFilterEl) {
    rptFilterEl.addEventListener("input", (ev) => {
      ui.reportFilter = ev.target.value;
      const pos = ev.target.selectionStart;
      renderReports(item);
      const nextEl = byId("report-filter-input");
      if (nextEl) {
        nextEl.focus({ preventScroll: true });
        if (typeof pos === "number") nextEl.setSelectionRange(pos, pos);
      }
    });
  }
}

function renderSessionsTab() {
  const el = byId("tab-panel-sessions");
  const sys = ui.state?.system || null;
  const procs = Array.isArray(sys?.eda_processes) ? sys.eda_processes : [];
  if (ui.pendingKillPid !== null && !procs.some((p) => Number(p.pid) === ui.pendingKillPid)) {
    ui.pendingKillPid = null;
    if (ui.pendingKillTimer) {
      clearTimeout(ui.pendingKillTimer);
      ui.pendingKillTimer = null;
    }
  }

  const sessions = ui.state?.sessions || [];
  const remoteRuns = ui.state?.remote_runs || [];
  const debugs = ui.state?.debug_sessions || [];
  const installs = ui.state?.vivado_installs?.installations || [];
  const selectedVivado = ui.state?.vivado_installs?.selected_path || "";
  const localServices = collectLocalServices();
  const activeServicesCount = localServices.filter((s) => Boolean(s.url)).length;

  const hasSys = Boolean(sys && typeof sys.ram_total_gb === "number" && sys.ram_total_gb > 0);
  const ramUsed = Number(sys?.ram_used_gb || 0);
  const ramTotal = Number(sys?.ram_total_gb || 0);
  const ramAvail = Number(sys?.ram_avail_gb || 0);
  const ramPct =
    typeof sys?.ram_pct === "number" && Number.isFinite(sys.ram_pct)
      ? Math.max(0, Math.min(100, sys.ram_pct))
      : ramTotal > 0
        ? Math.max(0, Math.min(100, (ramUsed / ramTotal) * 100))
        : 0;
  const ramLevel = ramPct >= 85 ? "crit" : ramPct >= 75 ? "warn" : "ok";
  const cpuCount = sys?.cpu_count ?? "—";
  const vivCount = sys?.vivado_count ?? 0;
  const edaCount = sys?.eda_count ?? procs.length;
  const orphanCount = sys?.orphan_count ?? 0;

  const sysOverviewHtml = `
    <div>
      <div class="group-head">
        <span>主机资源概览</span>
        <div class="group-head-actions">
          <span class="group-head-sub">${hasSys ? `可用 ${ramAvail.toFixed(1)} GB · ${cpuCount} 核` : "等待系统遥测"}</span>
          <button type="button" class="btn" id="btn-cleanup-registry"${ui.cleaningRegistry ? " disabled" : ""}>${ui.cleaningRegistry ? "清理中…" : "清理已结束记录"}</button>
        </div>
      </div>
      <div class="group">
        <div class="progress-head-wrap">
          <div class="util-row-top">
            <span class="util-name">主机物理内存</span>
            <span class="util-nums">${hasSys ? `${ramUsed.toFixed(1)} / ${ramTotal.toFixed(1)} GB (${ramPct.toFixed(1)}%) · 可用 ${ramAvail.toFixed(1)} GB` : "—"}</span>
          </div>
          <div class="util-bar-track"><div class="util-bar-fill" data-level="${hasSys ? ramLevel : "ok"}" data-pct="${hasSys ? ramPct.toFixed(1) : "0"}"></div></div>
        </div>
        <div class="sys-stat-grid">
          <div class="sys-stat-cell">
            <span class="sys-stat-k">CPU 逻辑核心</span>
            <span class="sys-stat-v">${escapeHtml(hasSys ? `${cpuCount} 核` : "—")}</span>
          </div>
          <div class="sys-stat-cell">
            <span class="sys-stat-k">Vivado 进程</span>
            <span class="sys-stat-v">${escapeHtml(sys ? `${vivCount} 个` : "—")}</span>
          </div>
          <div class="sys-stat-cell">
            <span class="sys-stat-k">EDA 进程总数</span>
            <span class="sys-stat-v">${escapeHtml(sys ? `${edaCount} 个` : "—")}</span>
          </div>
          <div class="sys-stat-cell">
            <span class="sys-stat-k">疑似残留</span>
            <span class="sys-stat-v" data-tone="${orphanCount > 0 ? "warn" : "ok"}">${escapeHtml(sys ? `${orphanCount} 个` : "—")}</span>
          </div>
        </div>
      </div>
    </div>
  `;

  const conc = ui.state?.concurrency || null;
  const concActive = Array.isArray(conc?.active_projects) ? conc.active_projects : [];
  const concModeLabels = {
    project_write: "工程写入锁",
    project_read: "工程只读",
    checkpoint_read: "DCP 只读报表",
    ooc_isolated: "独立 OOC",
    gui_session: "GUI 会话",
    external_batch: "外部批处理",
  };
  const concBadgeText = !conc
    ? "—"
    : conc.verdict === "idle_clear"
      ? `空闲可启动 · 建议 -jobs ${conc.recommended_jobs || 4}`
      : conc.can_start_other_project
        ? `其他工程可安全并行 · 建议 -jobs ${conc.recommended_jobs || 2}`
        : "内存偏紧 · 暂缓双开";
  const concTone = !conc
    ? "ok"
    : conc.can_start_other_project
      ? "ok"
      : "warn";
  const concRowsHtml = concActive.length
    ? concActive
        .map((item) => {
          const modeLabel = concModeLabels[item.mode] || item.mode || "运行中";
          const pathLabel = item.path_short || item.project_root || "";
          return `
            <div class="proc-row" data-orphan="false">
              <div class="proc-main">
                <div class="proc-title-line">
                  <span class="proc-name mono">${escapeHtml(item.proj || "Vivado")}</span>
                  ${item.client ? renderClientPill(item.client) : ""}
                  <span class="kind-chip">${escapeHtml(modeLabel)}</span>
                  ${item.pid ? `<span class="kind-chip mono">PID ${escapeHtml(item.pid)}</span>` : ""}
                </div>
                <div class="proc-meta-line">
                  ${pathLabel ? `<span class="mono" title="${escapeHtml(item.project_root || pathLabel)}">${escapeHtml(pathLabel)}</span>` : ""}
                  ${item.phase ? `<span>${escapeHtml(item.phase)}</span>` : ""}
                  ${item.job_id ? `<span class="mono">${escapeHtml(item.job_id)}</span>` : ""}
                </div>
              </div>
            </div>
          `;
        })
        .join("")
    : `<p class="muted group-pad">当前无工程写锁占用，任意工程均可以直接启动（同一工程禁止双写，不同工程/worktree/OOC/只读 DCP 可自动并行）。</p>`;
  const concurrencySectionHtml = conc
    ? `
      <div>
        <div class="group-head">
          <span>多线程并发准入与工程锁</span>
          <div class="group-head-actions">
            <span class="group-head-sub" data-tone="${concTone}">${escapeHtml(concBadgeText)}</span>
          </div>
        </div>
        <div class="group">
          ${conc.reason ? `<p class="muted group-pad">${escapeHtml(conc.reason)}${typeof conc.commit_avail_gb === "number" ? `（虚拟提交余量 ${conc.commit_avail_gb.toFixed(1)} GB）` : ""}</p>` : ""}
          ${concRowsHtml}
        </div>
      </div>
    `
    : "";

  const procRowsHtml = procs.length
    ? procs
        .map((proc) => {
          const pid = Number(proc.pid);
          const isOrphan = Boolean(proc.is_orphan);
          const isChildViv = Boolean(proc.is_child_vivado);
          const isExtActive = Boolean(proc.external_active);
          const isPending = ui.pendingKillPid === pid;
          const isKilling = ui.killingPid === pid;
          const clientTag = proc.owner_client ? renderClientPill(proc.owner_client) : "";
          const orphanTag = isOrphan
            ? `<span class="proc-tag" data-tone="orphan">疑似残留</span>`
            : isChildViv
              ? `<span class="kind-chip">子任务</span>`
              : isExtActive
                ? `<span class="proc-tag" data-tone="ext">外部运行中</span>`
                : "";
          const assocTag =
            proc.associated_label && proc.associated_label !== proc.owner_client
              ? `<span class="kind-chip proc-assoc" title="${escapeHtml(proc.associated_label)}">${escapeHtml(proc.associated_label)}</span>`
              : "";
          const killHtml =
            proc.killable !== false
              ? `<button type="button" class="btn destructive${isPending || isKilling ? " confirming" : ""} proc-kill-btn" data-kill-pid="${escapeHtml(pid)}"${isKilling ? " disabled" : ""}>${isKilling ? "终止中…" : isPending ? "确认终止?" : "终止进程"}</button>`
              : `<span class="kind-chip">仅观测</span>`;
          return `
            <div class="proc-row" data-orphan="${isOrphan ? "true" : "false"}">
              <div class="proc-main">
                <div class="proc-title-line">
                  <span class="proc-name mono">${escapeHtml(proc.name || "process")} · PID ${escapeHtml(pid)}</span>
                  ${clientTag}
                  ${orphanTag}
                  ${assocTag}
                </div>
                <div class="proc-meta-line">
                  <span class="mono">内存 ${escapeHtml(fmtRssMb(proc.rss_mb))}</span>
                  <span class="mono">运行时长 ${escapeHtml(fmtUptime(proc.uptime_sec))}</span>
                  ${proc.owner_pid ? `<span class="mono">来源 PID ${escapeHtml(proc.owner_pid)}</span>` : ""}
                  ${proc.command_hint ? `<span class="proc-hint" title="${escapeHtml(proc.command_hint)}">${escapeHtml(proc.command_hint)}</span>` : ""}
                </div>
              </div>
              <div class="proc-actions">${killHtml}</div>
            </div>
          `;
        })
        .join("")
    : `<p class="muted group-pad">当前未检测到运行中的 Vivado / EDA 相关进程。</p>`;

  const localServiceRows = localServices
    .map((svc) => {
      const copied = Boolean(svc.url) && ui.copiedServiceUrl === svc.url;
      const urlHtml = svc.url
        ? `<code class="service-url mono">${escapeHtml(svc.url)}</code>`
        : `<span class="service-url muted">${escapeHtml(svc.error ? `未启动 (${svc.error})` : "尚未启动本机 HTTP 服务")}</span>`;
      const actionsHtml = svc.url
        ? `<button type="button" class="btn" data-copy-service-url="${escapeHtml(svc.url)}">${copied ? "已复制" : "复制地址"}</button>
           <button type="button" class="btn" data-open-service-url="${escapeHtml(svc.url)}" data-service-kind="${escapeHtml(svc.kind)}">浏览器打开</button>`
        : `<button type="button" class="btn" id="btn-ensure-console-web">启动本机服务</button>
           <button type="button" class="btn" data-open-service-url="" data-service-kind="console">浏览器打开</button>`;
      return `
        <div class="service-row">
          <div class="service-main">
            <div class="service-title-line">
              <span class="service-name">${escapeHtml(svc.title)}</span>
              <span class="kind-chip">${escapeHtml(svc.badge)}</span>
              ${svc.sharedHub ? `<span class="kind-chip">多 Agent 共享枢纽</span>` : ""}
              <span class="status-badge" data-status="${escapeHtml(svc.status)}">${escapeHtml(svc.statusLabel)}</span>
            </div>
            ${urlHtml}
          </div>
          <div class="service-actions">${actionsHtml}</div>
        </div>
      `;
    })
    .join("");

  const mergedSessions = [];
  const seenSessKeys = new Set();
  const localClient =
    String(
      ui.state?.client ||
        (ui.state?.batch_jobs || []).find((j) => j.is_local_owner === true && j.client)?.client ||
        ""
    ).trim() || "本会话";

  for (const s of sessions) {
    const key = s.port ? `port:${s.port}` : `local:${s.session_id || ""}`;
    seenSessKeys.add(key);
    mergedSessions.push({
      session_id: s.session_id || "",
      client: localClient,
      mode: s.mode || "",
      status: s.is_alive ? s.state || "ready" : "disconnected",
      statusText: s.state || (s.is_alive ? "ready" : "dead"),
      port: s.port ?? "—",
      version: s.runtime_version || "—",
      detail: s.vivado_path || "—",
    });
  }
  for (const rr of remoteRuns) {
    if (!rr.session_id && !rr.port) continue;
    const key = rr.port ? `port:${rr.port}` : `remote:${rr.owner_pid || 0}:${rr.session_id || ""}`;
    if (seenSessKeys.has(key)) continue;
    seenSessKeys.add(key);
    const st = rr.alive ? rr.state || rr.status || "ready" : rr.status || "disconnected";
    mergedSessions.push({
      session_id: rr.session_id || rr.entry_id || "",
      client: rr.client || "外部",
      mode: rr.mode || "remote",
      status: rr.alive ? st : "disconnected",
      statusText: st,
      port: rr.port ?? "—",
      version: rr.vivado_version || "—",
      detail: `${rr.xpr_path || rr.project_name || "—"}${rr.vivado_pid ? ` (PID ${rr.vivado_pid})` : ""}`,
    });
  }

  const sessRows = mergedSessions.length
    ? mergedSessions
        .map(
          (s) => `
          <tr>
            <td class="mono">${escapeHtml(s.session_id)}</td>
            <td>${renderClientPill(s.client)}</td>
            <td><span class="kind-chip">${escapeHtml(s.mode)}</span></td>
            <td><span class="status-badge" data-status="${escapeHtml(s.status)}">${escapeHtml(s.statusText)}</span></td>
            <td class="mono">${escapeHtml(s.port)}</td>
            <td class="mono">${escapeHtml(s.version)}</td>
            <td class="mono">${escapeHtml(s.detail)}</td>
          </tr>`
        )
        .join("")
    : `<tr><td colspan="7" class="muted">当前没有活跃的 Vivado Tcl / GUI 会话。</td></tr>`;

  const dbgHtml = debugs.length
    ? debugs
        .map((d) => {
          const hw = d.hardware || {};
          const ilas = (hw.ilas || [])
            .map((ila) => `<li><span class="mono">${escapeHtml(ila.name)}</span> · 状态: <strong>${escapeHtml(ila.status || "—")}</strong> · 探针 ${(ila.probes || []).length} 个</li>`)
            .join("");
          const vios = (hw.vios || [])
            .map((vio) => `<li><span class="mono">${escapeHtml(vio.name)}</span> · 探针 ${(vio.probes || []).length} 个</li>`)
            .join("");
          return `
            <div>
              <div class="group-head">
                <span>硬件调试会话: ${escapeHtml(d.session_id)}</span>
                <span class="status-badge" data-status="${escapeHtml(d.connection)}">${escapeHtml(STATUS_LABELS[d.connection] || d.connection)}</span>
              </div>
              <div class="group group-pad">
                <p class="muted">控制权: <code>${escapeHtml(d.control)}</code> · 目标: <code>${escapeHtml(d.selection?.target || "未选")}</code> / <code>${escapeHtml(d.selection?.device || "未选")}</code> · stop_ila=${escapeHtml(String(Boolean(d.capabilities?.stop_ila)))}</p>
                ${ilas ? `<ul class="dbg-list">${ilas}</ul>` : ""}
                ${vios ? `<ul class="dbg-list">${vios}</ul>` : ""}
              </div>
            </div>`;
        })
        .join("")
    : `<div>
         <div class="group-head"><span>硬件调试 / ILA</span></div>
         <div class="group group-pad"><p class="muted">暂无活动的硬件调试 / ILA 面板。</p></div>
       </div>`;

  const instRows = installs.length
    ? installs
        .map((i) => {
          const isFmsh = i.vendor === "Fudan Micro";
          const verText = i.version_from_path || "unknown";
          const varBadge = isFmsh
            ? ` <span class="np-pill" data-vendor="fmsh">复旦微${i.variant ? ` · ${escapeHtml(i.variant)}` : ""}</span>`
            : i.variant
              ? ` <span class="kind-chip">${escapeHtml(i.variant)}</span>`
              : "";
          return `
          <tr>
            <td class="mono">${escapeHtml(verText)}${varBadge}</td>
            <td class="mono">${escapeHtml(i.path || "")}${i.path === selectedVivado ? ' <span class="kind-chip">默认</span>' : ""}</td>
            <td>${escapeHtml((i.sources || []).join(", "))}</td>
          </tr>`;
        })
        .join("")
    : `<tr><td colspan="3" class="muted">未检测到本地 Vivado 安装。</td></tr>`;

  const remHosts = ui.state?.remote_hosts || null;
  const remList = Array.isArray(remHosts?.hosts) ? remHosts.hosts : [];
  const remoteHostsRowsHtml = remList.length
    ? remList
        .map((h) => {
          const probe = h.last_probe || null;
          const probeBadge = !probe
            ? `<span class="kind-chip">未探测</span>`
            : probe.ok
              ? `<span class="kind-chip" data-tone="ok">在线 · ${probe.disk_free_gib ?? "?"} GiB · ${probe.latency_ms ?? 0}ms</span>`
              : `<span class="kind-chip" data-tone="warn">不可达</span>`;
          const versions = (h.vivado_versions || []).join(", ") || "—";
          const transfer = h.has_shared ? `SMB (${h.shared_windows_root || "共享盘"})` : "SSH / SCP";
          const probing = ui.probingRemoteHost === h.name;
          return `
            <div class="proc-row" data-orphan="false">
              <div class="proc-main">
                <div class="proc-title-line">
                  <span class="proc-name mono">${escapeHtml(h.name)}</span>
                  <span class="kind-chip mono">ssh:${escapeHtml(h.ssh_alias || "-")}</span>
                  <span class="kind-chip">Vivado ${escapeHtml(versions)}</span>
                  <span class="kind-chip">-jobs ${escapeHtml(h.max_jobs)} · 队列 ${escapeHtml(h.max_parallel_builds)}</span>
                  ${probeBadge}
                </div>
                <div class="proc-meta-line">
                  <span class="mono">${escapeHtml(h.work_root || "")}</span>
                  <span>${escapeHtml(transfer)}</span>
                  ${probe && !probe.ok && probe.error ? `<span data-tone="warn">${escapeHtml(probe.error)}</span>` : ""}
                </div>
              </div>
              <div class="proc-actions">
                <button type="button" class="btn sm" data-remote-probe="${escapeHtml(h.name)}"${probing ? " disabled" : ""}>${probing ? "探测中…" : "探测主机"}</button>
                <button type="button" class="btn sm" data-remote-sync="${escapeHtml(h.name)}"${probing ? " disabled" : ""}>同步记录</button>
              </div>
            </div>
          `;
        })
        .join("")
    : `<div class="group-pad">
        <p class="muted">尚未配置远程 Linux 编译主机。将示例文件复制为 <span class="mono">${escapeHtml(remHosts?.config_path || "config/remote-hosts.local.json")}</span> 并填入 SSH 别名与 Linux Vivado 路径后，即可在此实时监控远程编译并一键取回 .bit/.xsa。</p>
        ${remHosts?.error ? `<p class="muted" data-tone="warn">配置校验提示：${escapeHtml(remHosts.error)}</p>` : ""}
        <div class="group-head-actions">
          ${remHosts?.config_path ? `<button type="button" class="btn sm" id="btn-copy-remote-cfg">复制配置路径</button>` : ""}
          ${remHosts?.example_path ? `<button type="button" class="btn sm" id="btn-copy-remote-example">复制模板路径</button>` : ""}
        </div>
      </div>`;
  const remoteHostsSectionHtml = `
      <div>
        <div class="group-head">
          <span>远程 Linux 编译主机</span>
          <span class="group-head-sub">${remList.length ? `${remList.length} 台已配置 · 活跃 ${Number(remHosts?.active_builds || 0)} 个` : "未配置"}</span>
        </div>
        <div class="group">${remoteHostsRowsHtml}</div>
      </div>
    `;

  const nextSessHtml = `
    <div class="stack">
      ${sysOverviewHtml}
      ${concurrencySectionHtml}
      ${remoteHostsSectionHtml}

      <div>
        <div class="group-head">
          <span>本机 Vivado / EDA 进程管理</span>
          <span class="group-head-sub">
            ${procs.length} 个活动进程${orphanCount > 0 ? ` · ${orphanCount} 个疑似残留` : ""}
            ${orphanCount > 0 ? ` <button type="button" class="btn sm destructive${ui.pendingCleanOrphans || ui.cleaningOrphans ? " confirming" : ""}" id="btn-sess-clean-orphans"${ui.cleaningOrphans ? " disabled" : ""}>${ui.cleaningOrphans ? "清理中…" : ui.pendingCleanOrphans ? `确认清理 ${orphanCount} 个?` : "一键清理全部残留"}</button>` : ""}
          </span>
        </div>
        <div class="group">${procRowsHtml}</div>
      </div>

      <div>
        <div class="group-head">
          <span>本机服务地址 (127.0.0.1)</span>
          <span class="group-head-sub">${activeServicesCount} 个可用</span>
        </div>
        <div class="group">${localServiceRows}</div>
      </div>

      <div>
        <div class="group-head">
          <span>活跃 Vivado 会话 (Tcl / GUI / External)</span>
          <span class="group-head-sub">${mergedSessions.length} 个</span>
        </div>
        <div class="group">
          <div class="table-wrap">
            <table>
              <thead><tr><th>会话 ID</th><th>来源</th><th>模式</th><th>状态</th><th>端口</th><th>版本</th><th>路径 / PID</th></tr></thead>
              <tbody>${sessRows}</tbody>
            </table>
          </div>
        </div>
      </div>

      ${dbgHtml}

      <div>
        <div class="group-head">
          <span>本机 Vivado 安装探测</span>
          <span class="group-head-sub">${installs.length} 个</span>
        </div>
        <div class="group">
          <div class="table-wrap">
            <table>
              <thead><tr><th>版本</th><th>路径</th><th>来源</th></tr></thead>
              <tbody>${instRows}</tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  `;
  if (el._lastHtml === nextSessHtml) return;
  const sessScrollHost = el.closest(".detail-scroll") || el.parentElement;
  const sessPrevScroll = sessScrollHost ? sessScrollHost.scrollTop : 0;
  el.innerHTML = nextSessHtml;
  el._lastHtml = nextSessHtml;
  if (sessScrollHost) sessScrollHost.scrollTop = sessPrevScroll;

  applyProgressWidths(el);

  byId("btn-cleanup-registry")?.addEventListener("click", handleCleanupStaleRegistry);
  byId("btn-sess-clean-orphans")?.addEventListener("click", handleKillAllOrphansClick);
  for (const btn of el.querySelectorAll("[data-kill-pid]")) {
    btn.addEventListener("click", () => {
      handleProcKillClick(Number(btn.dataset.killPid));
    });
  }
  for (const btn of el.querySelectorAll("[data-copy-service-url]")) {
    btn.addEventListener("click", () => {
      handleCopyLocalUrl(btn.dataset.copyServiceUrl, { source: "service" });
    });
  }
  for (const btn of el.querySelectorAll("[data-open-service-url]")) {
    btn.addEventListener("click", () => {
      handleOpenLocalUrl(btn.dataset.openServiceUrl, {
        isConsole: btn.dataset.serviceKind === "console",
      });
    });
  }
  byId("btn-ensure-console-web")?.addEventListener("click", handleEnsureLocalWeb);
  byId("btn-copy-remote-cfg")?.addEventListener("click", () => {
    const p = ui.state?.remote_hosts?.config_path;
    if (p) copyText(p);
  });
  byId("btn-copy-remote-example")?.addEventListener("click", () => {
    const p = ui.state?.remote_hosts?.example_path;
    if (p) copyText(p);
  });
  for (const btn of el.querySelectorAll("[data-remote-probe]")) {
    btn.addEventListener("click", () => handleRemoteProbe(btn.dataset.remoteProbe));
  }
  for (const btn of el.querySelectorAll("[data-remote-sync]")) {
    btn.addEventListener("click", () => handleRemoteSync(btn.dataset.remoteSync));
  }
}

function updateTabVisibility(item) {
  for (const btn of document.querySelectorAll(".tab-btn")) {
    const active = btn.dataset.tab === ui.activeTab;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  }
  byId("tab-panel-overview").hidden = ui.activeTab !== "overview";
  byId("tab-panel-diagnostics").hidden = ui.activeTab !== "diagnostics";
  byId("tab-panel-reports").hidden = ui.activeTab !== "reports";
  byId("tab-panel-sessions").hidden = ui.activeTab !== "sessions";

  const d = item?.diagnostics || {};
  const issueTotal = (d.errors || 0) + (d.critical_warnings || 0);
  const diagBadge = byId("tab-diag-badge");
  const sLower = String(item?.status || "").toLowerCase();
  const alertTone = WATCH_ALERT_TONES[sLower] || "";
  if (issueTotal === 0 && alertTone) {
    diagBadge.hidden = false;
    diagBadge.textContent = "!";
    diagBadge.dataset.tone = alertTone === "warn" ? "warn" : "danger";
  } else {
    diagBadge.hidden = issueTotal === 0;
    diagBadge.textContent = String(issueTotal);
    diagBadge.dataset.tone = (d.errors || 0) > 0 ? "danger" : "normal";
  }

  const rptCount = (item?.reports || []).length;
  const rptBadge = byId("tab-rpt-badge");
  rptBadge.hidden = rptCount === 0;
  rptBadge.textContent = String(rptCount);

  const orphanCount = Number(ui.state?.system?.orphan_count || 0);
  const edaCount = Number(ui.state?.system?.eda_count || 0);
  const baseCount = (ui.state?.sessions || []).length + (ui.state?.debug_sessions || []).length;
  const sessBadge = byId("tab-sess-badge");
  if (orphanCount > 0) {
    sessBadge.hidden = false;
    sessBadge.textContent = String(baseCount + orphanCount);
    sessBadge.dataset.tone = "warn";
  } else {
    const count = baseCount > 0 ? baseCount : edaCount;
    sessBadge.hidden = count === 0;
    sessBadge.textContent = String(count);
    sessBadge.dataset.tone = "normal";
  }
}

function captureViewportState() {
  const active = document.activeElement;
  const activeId = active && active.id ? active.id : "";
  const canSelect =
    active &&
    typeof active.selectionStart === "number" &&
    typeof active.selectionEnd === "number";
  return {
    activeId,
    selStart: canSelect ? active.selectionStart : null,
    selEnd: canSelect ? active.selectionEnd : null,
    railScroll: byId("rail-list")?.scrollTop ?? 0,
    stageScroll: byId("detail-stage")?.scrollTop ?? 0,
    termScroll: document.querySelector(".terminal-lines")?.scrollTop ?? 0,
    timelineScroll: document.querySelector(".timeline")?.scrollTop ?? 0,
    diagScroll: document.querySelector(".diag-list")?.scrollTop ?? 0,
  };
}

function restoreViewportState(snap) {
  if (!snap) return;
  const rail = byId("rail-list");
  if (rail) rail.scrollTop = snap.railScroll;
  const stage = byId("detail-stage");
  if (stage) stage.scrollTop = snap.stageScroll;
  const term = document.querySelector(".terminal-lines");
  if (term) term.scrollTop = snap.termScroll;
  const timeline = document.querySelector(".timeline");
  if (timeline) timeline.scrollTop = snap.timelineScroll;
  const diag = document.querySelector(".diag-list");
  if (diag) diag.scrollTop = snap.diagScroll;
  if (snap.activeId) {
    const el = byId(snap.activeId);
    if (el && document.activeElement !== el && typeof el.focus === "function") {
      el.focus({ preventScroll: true });
      if (
        snap.selStart !== null &&
        snap.selEnd !== null &&
        typeof el.setSelectionRange === "function"
      ) {
        try {
          el.setSelectionRange(snap.selStart, snap.selEnd);
        } catch {
          // 某些输入控件不支持 setSelectionRange
        }
      }
    }
  }
}

function selectCardForMemberUid(cards, memberUid) {
  if (!memberUid) return false;
  const direct = cards.find((c) => c.uid === memberUid);
  if (direct) {
    ui.selectedUid = direct.uid;
    return true;
  }
  const owner = cards.find((c) => (c.members || []).some((m) => m.uid === memberUid));
  if (owner) {
    ui.selectedUid = owner.uid;
    if (owner.projectGroup) {
      ui.selectedRunByProj[owner.uid] = memberUid;
    }
    return true;
  }
  return false;
}

function renderAll() {
  const activeEl = document.activeElement;
  const activeId = activeEl && activeEl.id ? activeEl.id : "";
  const canSelect =
    activeEl &&
    typeof activeEl.selectionStart === "number" &&
    typeof activeEl.selectionEnd === "number";
  const selStart = canSelect ? activeEl.selectionStart : null;
  const selEnd = canSelect ? activeEl.selectionEnd : null;

  const rawItems = buildItems(ui.state);
  const cards = buildWorkbenchCards(rawItems, ui.state);

  if (cards.length && !cards.some((c) => c.uid === ui.selectedUid)) {
    if (!selectCardForMemberUid(cards, ui.selectedUid)) {
      ui.selectedUid = cards[0].uid;
      ui.reportPreview = null;
      ui.reportReqId += 1;
    }
  } else if (!cards.length) {
    ui.selectedUid = "";
    ui.reportPreview = null;
    ui.reportReqId += 1;
  }

  updateSummaryAndStatus(cards);
  renderRail(cards);

  const activeCard = cards.find((c) => c.uid === ui.selectedUid) || null;
  const activeItem = resolveCardItem(activeCard);
  if (!activeItem && ui.activeTab !== "sessions") {
    renderEmptyState();
  } else {
    byId("empty-stage").hidden = true;
    byId("detail-shell").hidden = false;

    renderPaneBar(activeItem);
    updateTabVisibility(activeItem);

    if (!activeItem || ui.activeTab === "sessions") renderSessionsTab();
    else if (ui.activeTab === "overview") renderOverview(activeItem);
    else if (ui.activeTab === "diagnostics") renderDiagnostics(activeItem);
    else if (ui.activeTab === "reports") renderReports(activeItem);
  }

  if (activeId && document.activeElement?.id !== activeId) {
    const nextEl = byId(activeId);
    if (nextEl && typeof nextEl.focus === "function") {
      nextEl.focus({ preventScroll: true });
      if (selStart !== null && selEnd !== null && typeof nextEl.setSelectionRange === "function") {
        try {
          nextEl.setSelectionRange(selStart, selEnd);
        } catch {
          // ignore non-text inputs
        }
      }
    }
  }
}

function isUserEditingInput() {
  const ae = document.activeElement;
  if (!ae) return false;
  const tag = String(ae.tagName || "").toUpperCase();
  return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || Boolean(ae.isContentEditable);
}

function applyIncomingState(payload) {
  if (!payload || typeof payload !== "object") return;
  ui.silentErrStreak = 0;
  if (typeof payload.server_time === "number" && Number.isFinite(payload.server_time)) {
    ui.clockOffsetSec = payload.server_time - Date.now() / 1000;
  }
  const bs = payload.backend_status || null;
  if (bs) {
    if (!ui.loadedHtmlFp && bs.html_fp) ui.loadedHtmlFp = String(bs.html_fp);
    if (ui.loadedWorkerPid === null && typeof bs.worker_pid === "number") {
      ui.loadedWorkerPid = bs.worker_pid;
    } else if (
      ui.transportMode === "http" &&
      bs.standalone &&
      bs.auto_reload !== false &&
      !ui.reloadingPage
    ) {
      if (bs.html_fp && ui.loadedHtmlFp && String(bs.html_fp) !== ui.loadedHtmlFp) {
        if (!isUserEditingInput()) {
          ui.reloadingPage = true;
          showToast("检测到新版界面，正在自动刷新…", "info");
          setTimeout(() => window.location.reload(), 350);
        }
      } else if (typeof bs.worker_pid === "number" && ui.loadedWorkerPid !== bs.worker_pid) {
        ui.loadedWorkerPid = bs.worker_pid;
        showToast("控制台后台已自动更新至最新版", "success");
      }
    }
  }
  ui.state = payload;
  const seq = typeof payload.selection_seq === "number" ? payload.selection_seq : null;
  const shouldApplySelection = seq === null || seq !== ui.lastSelectionSeq;
  if (seq !== null) {
    ui.lastSelectionSeq = seq;
  }
  if (shouldApplySelection) {
    if (payload.selected_job_id) {
      const nextUid = `job:${payload.selected_job_id}`;
      if (nextUid !== ui.selectedUid) {
        ui.selectedUid = nextUid;
        ui.pendingScrollSelection = true;
        ui.reportPreview = null;
        ui.reportReqId += 1;
      }
    } else if (payload.selected_inspected_path) {
      const nextUid = `inspected:${payload.selected_inspected_path}`;
      if (nextUid !== ui.selectedUid) {
        ui.selectedUid = nextUid;
        ui.pendingScrollSelection = true;
        ui.reportPreview = null;
        ui.reportReqId += 1;
      }
    }
  }
  if (payload.inspect_error) {
    showToast(`路径检视失败: ${payload.inspect_error}`, "error");
  }
  if (ui.pendingUrlJobId) {
    const targetRunUid = `job:${ui.pendingUrlJobId}`;
    const cards = buildWorkbenchCards(buildItems(ui.state), ui.state);
    const matchCard = cards.find(
      (c) => c.uid === targetRunUid || (Array.isArray(c.members) && c.members.some((m) => m.uid === targetRunUid))
    );
    if (matchCard) {
      ui.selectedUid = matchCard.uid;
      if (matchCard.projectGroup) {
        ui.selectedRunByProj[matchCard.uid] = targetRunUid;
      }
      ui.pendingScrollSelection = true;
      ui.pendingUrlJobId = "";
    }
  }
  setConnState("ready", "已同步", fmtTime(payload.server_time));
  if (ui.transportMode === "http" && ui.lastStateEtag !== ui.lastPersistedEtag) {
    const etagSnap = ui.lastStateEtag || "";
    const payloadSnap = payload;
    if (ui.persistTimer) clearTimeout(ui.persistTimer);
    const saveFn = () => {
      ui.persistTimer = null;
      try {
        const compact = JSON.stringify(payloadSnap);
        if (compact.length < 320000) {
          window.localStorage?.setItem(LAST_STATE_CACHE_KEY, compact);
          ui.lastPersistedEtag = etagSnap;
        }
      } catch {
        // ignore storage quota errors
      }
    };
    if (typeof window.requestIdleCallback === "function") {
      ui.persistTimer = window.requestIdleCallback(saveFn, { timeout: 600 });
    } else {
      ui.persistTimer = setTimeout(saveFn, 120);
    }
  }
  renderAll();
  tickLiveTimers();
  processAutoNotify(buildItems(ui.state));
}

function hydrateCachedHttpState() {
  if (ui.state) return;
  try {
    const raw = window.localStorage?.getItem(LAST_STATE_CACHE_KEY);
    if (!raw) return;
    const cached = JSON.parse(raw);
    if (!cached || typeof cached !== "object") return;
    ui.state = cached;
    setConnState("connecting", "同步中");
    renderAll();
    tickLiveTimers();
  } catch {
    // ignore corrupt cache
  }
}

async function transportGetState({ force = false } = {}) {
  if (ui.transportMode === "http") {
    const headers = {};
    if (!force && ui.lastStateEtag) {
      headers["If-None-Match"] = ui.lastStateEtag;
    }
    const resp = await fetch("/api/state", { cache: "no-store", headers });
    if (resp.status === 304) {
      return { __notModified: true };
    }
    const etag = resp.headers?.get?.("ETag") || "";
    const data = await resp.json().catch(() => null);
    if (!resp.ok) {
      throw new Error(data?.error || `HTTP ${resp.status}`);
    }
    if (etag) ui.lastStateEtag = etag;
    return data;
  }
  const res = await app.callServerTool({
    name: "vivado_console_state",
    arguments: {},
  });
  if (res?.isError && !res?.structuredContent) {
    throw new Error(res.content?.[0]?.text || "刷新失败");
  }
  return res?.structuredContent || null;
}

async function transportRunAction(args) {
  if (ui.transportMode === "http") {
    const resp = await fetch("/api/action", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(args),
    });
    const data = await resp.json().catch(() => null);
    if (!resp.ok || data?.error) {
      throw new Error(data?.error || `HTTP ${resp.status}`);
    }
    return data;
  }
  const baseKeys = new Set(["action", "path", "job_id", "report_path", "max_lines", "pid", "force"]);
  const mcpArgs = {};
  const extra = {};
  for (const [k, v] of Object.entries(args || {})) {
    if (baseKeys.has(k)) mcpArgs[k] = v;
    else if (v !== undefined) extra[k] = v;
  }
  if (Object.keys(extra).length) mcpArgs.extra = extra;
  const res = await app.callServerTool({
    name: "vivado_console_action",
    arguments: mcpArgs,
  });
  const sc = res?.structuredContent;
  if (res?.isError || sc?.error) {
    throw new Error(sc?.error || res?.content?.[0]?.text || "操作失败");
  }
  return sc;
}

async function refreshState({ silent = false, force = false } = {}) {
  if (ui.inFlightState) {
    if (!force) return;
    try {
      await ui.inFlightPromise;
    } catch {
      // ignore previous failure
    }
  }
  ui.inFlightState = true;
  const task = (async () => {
    try {
      const state = await transportGetState({ force });
      if (state?.__notModified) {
        ui.silentErrStreak = 0;
        setConnState("ready", "已同步", fmtTime(Date.now() / 1000));
        tickLiveTimers();
      } else if (state) {
        applyIncomingState(state);
      }
    } catch (err) {
      if (silent && ui.transportMode === "http" && ui.silentErrStreak < 2) {
        ui.silentErrStreak += 1;
        setTimeout(() => {
          void refreshState({ silent: true });
        }, 900);
        return;
      }
      if (!silent) {
        showToast(`刷新失败: ${err?.message || String(err)}`, "error");
      }
      setConnState("error", "同步失败");
      updateSummaryAndStatus(buildWorkbenchCards(buildItems(ui.state), ui.state));
    } finally {
      ui.inFlightState = false;
      ui.inFlightPromise = null;
    }
  })();
  ui.inFlightPromise = task;
  await task;
}

async function handleInspectPath(pathValue) {
  const clean = String(pathValue || "").trim();
  if (!clean) {
    showToast("请输入 .xpr 文件、.runs 目录或输出目录路径", "error");
    return;
  }
  const btn = byId("btn-inspect");
  btn.disabled = true;
  try {
    const sc = await transportRunAction({ action: "inspect_path", path: clean });
    if (sc?.state) {
      applyIncomingState(sc.state);
    }
    byId("inspect-input").value = "";
    showToast(`已加载离线检视目标: ${basename(clean)}`, "success");
  } catch (err) {
    showToast(`检视失败: ${err?.message || String(err)}`, "error");
  } finally {
    btn.disabled = false;
  }
}

async function handleRemoveInspected(targetPath) {
  try {
    const sc = await transportRunAction({ action: "remove_inspected", path: targetPath });
    if (sc?.state) {
      applyIncomingState(sc.state);
    }
    showToast("已从离线检视列表移除", "info");
  } catch (err) {
    showToast(`移除失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleOpenFolder(targetPath) {
  try {
    const sc = await transportRunAction({ action: "open_folder", path: targetPath });
    const shown = sc?.opened || targetPath;
    showToast(`已在资源管理器打开：${shown}`, "success");
  } catch (err) {
    showToast(`打开目录失败: ${err?.message || String(err)}`, "error");
  }
}

function handleKillAllOrphansClick() {
  if (ui.cleaningOrphans) return;
  if (!ui.pendingCleanOrphans) {
    if (ui.pendingCleanOrphansTimer) clearTimeout(ui.pendingCleanOrphansTimer);
    ui.pendingCleanOrphans = true;
    ui.pendingCleanOrphansTimer = setTimeout(() => {
      ui.pendingCleanOrphans = false;
      ui.pendingCleanOrphansTimer = null;
      renderOrphanAlertBar();
      if (ui.activeTab === "sessions") renderSessionsTab();
    }, 4500);
    renderOrphanAlertBar();
    if (ui.activeTab === "sessions") renderSessionsTab();
    return;
  }
  if (ui.pendingCleanOrphansTimer) {
    clearTimeout(ui.pendingCleanOrphansTimer);
    ui.pendingCleanOrphansTimer = null;
  }
  ui.pendingCleanOrphans = false;
  void executeKillAllOrphans();
}

async function executeKillAllOrphans() {
  ui.cleaningOrphans = true;
  renderOrphanAlertBar();
  if (ui.activeTab === "sessions") renderSessionsTab();
  try {
    const sc = await transportRunAction({ action: "kill_all_orphans" });
    showToast(sc?.message || "已完成残留进程清理", sc?.ok === false ? "info" : "success");
    if (sc?.state) {
      applyIncomingState(sc.state);
    } else {
      await refreshState({ silent: true, force: true });
    }
  } catch (err) {
    showToast(`批量清理残留失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.cleaningOrphans = false;
    renderOrphanAlertBar();
    if (ui.activeTab === "sessions") renderSessionsTab();
  }
}

async function handleLoadHierUtil(reportPath, { force = false } = {}) {
  if (!reportPath) return;
  const existing = ui.hierCache[reportPath];
  if (!force && existing && (existing.loading || existing.hier)) return;
  ui.hierCache[reportPath] = { loading: true, path: reportPath, loadingText: `正在解析 ${basename(reportPath)}…` };
  renderAll();
  try {
    const sc = await transportRunAction({
      action: "read_hier_utilization",
      report_path: reportPath,
      max_lines: 400,
    });
    ui.hierCache[reportPath] = {
      loading: false,
      path: sc?.path || reportPath,
      name: sc?.name || basename(reportPath),
      hier: sc?.hier || null,
      error: sc?.hier ? "" : "未解析出模块层级数据",
    };
  } catch (err) {
    ui.hierCache[reportPath] = {
      loading: false,
      path: reportPath,
      error: err?.message || String(err),
      hier: null,
    };
  }
  renderAll();
}

async function handleExtractHierUtil(dcpPath) {
  if (!dcpPath) return;
  const key = `dcp:${dcpPath}`;
  if (ui.hierCache[key]?.loading) return;
  ui.hierCache[key] = {
    loading: true,
    loadingText: `正在只读提取 ${basename(dcpPath)} 的模块级资源（约需 10–30 秒）…`,
  };
  renderAll();
  try {
    const sc = await transportRunAction({
      action: "extract_hier_utilization",
      path: dcpPath,
    });
    const entry = {
      loading: false,
      path: sc?.path || "",
      name: sc?.name || basename(dcpPath),
      hier: sc?.hier || null,
      error: sc?.hier ? "" : "提取未产出模块层级数据",
    };
    ui.hierCache[key] = entry;
    if (entry.path) ui.hierCache[entry.path] = entry;
    showToast(
      sc?.from_cache ? "已命中本地模块资源缓存" : "已完成模块级资源提取并缓存",
      "success"
    );
  } catch (err) {
    ui.hierCache[key] = {
      loading: false,
      error: err?.message || String(err),
      hier: null,
    };
    showToast(`提取模块资源失败: ${err?.message || String(err)}`, "error");
  }
  renderAll();
}

async function handleCancelJob(jobId) {
  if (!jobId) return;
  try {
    const sc = await transportRunAction({ action: "cancel_job", job_id: jobId });
    if (sc?.state) {
      applyIncomingState(sc.state);
    }
    showToast(`已取消任务 ${jobId}`, "info");
  } catch (err) {
    showToast(`取消任务失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleRemoteProbe(host) {
  if (!host || ui.probingRemoteHost) return;
  ui.probingRemoteHost = host;
  if (ui.activeTab === "sessions") renderSessionsTab();
  try {
    const sc = await transportRunAction({ action: "remote_probe", host });
    if (sc?.state) applyIncomingState(sc.state);
    const ok = Boolean(sc?.probe?.ok);
    showToast(sc?.message || (ok ? `主机 ${host} 在线` : `主机 ${host} 探测失败`), ok ? "success" : "error");
  } catch (err) {
    showToast(`探测远程主机失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.probingRemoteHost = "";
    if (ui.activeTab === "sessions") renderSessionsTab();
  }
}

async function handleRemoteSync(host) {
  if (!host || ui.probingRemoteHost) return;
  ui.probingRemoteHost = host;
  if (ui.activeTab === "sessions") renderSessionsTab();
  try {
    const sc = await transportRunAction({ action: "remote_refresh", host });
    if (sc?.state) applyIncomingState(sc.state);
    showToast(sc?.message || `已同步 ${host} 远端构建记录`, "success");
  } catch (err) {
    showToast(`同步远端记录失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.probingRemoteHost = "";
    if (ui.activeTab === "sessions") renderSessionsTab();
  }
}

async function handleRemoteSubmit(host, projectPath) {
  if (!host || !projectPath || ui.remoteSubmitting) return;
  ui.remoteSubmitting = true;
  renderAll();
  try {
    const sc = await transportRunAction({
      action: "remote_submit",
      host,
      path: projectPath,
      target: "bitstream",
      reference: "auto",
    });
    if (sc?.state) applyIncomingState(sc.state);
    showToast(sc?.message || `已提交到 Linux 主机 ${host}`, "success");
  } catch (err) {
    showToast(`提交远程编译失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.remoteSubmitting = false;
    renderAll();
  }
}

async function handleRemoteRefresh(handle) {
  if (!handle || ui.remoteBusyHandle) return;
  ui.remoteBusyHandle = handle;
  renderAll();
  try {
    const sc = await transportRunAction({ action: "remote_refresh", handle });
    if (sc?.state) applyIncomingState(sc.state);
    showToast(sc?.message || "已刷新远端构建状态", "info");
  } catch (err) {
    showToast(`刷新远端状态失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.remoteBusyHandle = "";
    renderAll();
  }
}

async function handleRemoteFetch(handle) {
  if (!handle || ui.remoteBusyHandle) return;
  ui.remoteBusyHandle = handle;
  renderAll();
  try {
    const sc = await transportRunAction({ action: "remote_fetch", handle });
    if (sc?.state) applyIncomingState(sc.state);
    showToast(sc?.message || "已取回远端产物", "success");
  } catch (err) {
    showToast(`取回远端产物失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.remoteBusyHandle = "";
    renderAll();
  }
}

async function handleRemoteLogs(handle) {
  if (!handle || ui.remoteBusyHandle) return;
  ui.remoteBusyHandle = handle;
  renderAll();
  try {
    const sc = await transportRunAction({ action: "remote_logs", handle, max_lines: 120 });
    if (sc?.report) {
      ui.reportView = sc.report;
      ui.activeTab = "reports";
      renderAll();
      showToast("已加载远端最新日志", "info");
    }
  } catch (err) {
    showToast(`读取远端日志失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.remoteBusyHandle = "";
    renderAll();
  }
}

async function handleClearFinished() {
  try {
    const sc = await transportRunAction({ action: "clear_finished" });
    if (sc?.state) {
      applyIncomingState(sc.state);
    }
    showToast(`已清理 ${sc?.cleared ?? 0} 条已结束任务记录`, "info");
  } catch (err) {
    showToast(`清理失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleCleanupStaleRegistry() {
  if (ui.cleaningRegistry) return;
  ui.cleaningRegistry = true;
  if (ui.activeTab === "sessions") renderSessionsTab();
  try {
    const sc = await transportRunAction({ action: "cleanup_stale_registry" });
    const removed = Number(sc?.removed_entries ?? 0);
    if (sc?.state) {
      applyIncomingState(sc.state);
    } else {
      await refreshState({ silent: true, force: true });
    }
    showToast(
      removed > 0 ? `已清理 ${removed} 条已结束跨智能体记录` : "暂无需要清理的已结束记录",
      removed > 0 ? "success" : "info"
    );
  } catch (err) {
    showToast(`清理记录失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.cleaningRegistry = false;
    if (ui.activeTab === "sessions") renderSessionsTab();
  }
}

function handleProcKillClick(pid) {
  if (!Number.isFinite(pid) || pid <= 0 || ui.killingPid === pid) return;
  if (ui.pendingKillPid !== pid) {
    if (ui.pendingKillTimer) {
      clearTimeout(ui.pendingKillTimer);
      ui.pendingKillTimer = null;
    }
    ui.pendingKillPid = pid;
    ui.pendingKillTimer = setTimeout(() => {
      if (ui.pendingKillPid === pid) {
        ui.pendingKillPid = null;
        ui.pendingKillTimer = null;
        if (ui.activeTab === "sessions") renderSessionsTab();
      }
    }, 4000);
    if (ui.activeTab === "sessions") renderSessionsTab();
    return;
  }

  if (ui.pendingKillTimer) {
    clearTimeout(ui.pendingKillTimer);
    ui.pendingKillTimer = null;
  }
  ui.pendingKillPid = null;
  executeKillProcess(pid);
}

async function executeKillProcess(pid) {
  ui.killingPid = pid;
  if (ui.activeTab === "sessions") renderSessionsTab();
  try {
    const sc = await transportRunAction({ action: "kill_process", pid });
    const label = sc?.name ? `${sc.name} (PID ${sc.pid ?? pid})` : `PID ${pid}`;
    showToast(sc?.message || `已终止进程 ${label}`, "success");
    if (sc?.state) {
      applyIncomingState(sc.state);
    } else {
      await refreshState({ silent: true, force: true });
    }
  } catch (err) {
    showToast(`终止进程失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.killingPid = null;
    if (ui.activeTab === "sessions") renderSessionsTab();
  }
}

async function handleReadReport(reportPath, maxLines = 300) {
  if (!reportPath) return;
  const reqId = ++ui.reportReqId;
  const targetUid = ui.selectedUid;
  ui.reportPreview = { path: reportPath, name: basename(reportPath), loading: true };
  renderAll();
  try {
    const sc = await transportRunAction({
      action: "read_report",
      report_path: reportPath,
      max_lines: maxLines,
    });
    if (reqId !== ui.reportReqId || targetUid !== ui.selectedUid) return;
    ui.reportPreview = { ...sc.report, loading: false };
  } catch (err) {
    if (reqId !== ui.reportReqId || targetUid !== ui.selectedUid) return;
    ui.reportPreview = {
      path: reportPath,
      name: basename(reportPath),
      loading: false,
      error: err?.message || String(err),
    };
  }
  renderAll();
}

function isClipboardWriteAllowed() {
  try {
    if (typeof document.permissionsPolicy?.allowsFeature === "function") {
      return document.permissionsPolicy.allowsFeature("clipboard-write");
    }
    if (typeof document.featurePolicy?.allowsFeature === "function") {
      return document.featurePolicy.allowsFeature("clipboard-write");
    }
  } catch {
    // ignore
  }
  return ui.transportMode !== "mcp";
}

async function copyWithFallback(text) {
  if (navigator.clipboard?.writeText && isClipboardWriteAllowed()) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // fallback below
    }
  }
  try {
    const ta = document.createElement("textarea");
    ta.className = "sr-copy-input";
    ta.value = text;
    ta.setAttribute("readonly", "");
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    document.body.removeChild(ta);
    return Boolean(ok);
  } catch {
    return false;
  }
}

async function copyText(text) {
  if (await copyWithFallback(text)) {
    showToast("已复制到剪贴板", "success");
    return;
  }
  showToast(`路径: ${text}`, "info");
}

async function handleCopyLocalUrl(url, { source = "status" } = {}) {
  const targetUrl = url || getLocalWebInfo().url;
  if (!targetUrl) return;
  const ok = await copyWithFallback(targetUrl);
  if (source === "status") {
    ui.localUrlCopied = true;
    if (ui.localCopyTimer) clearTimeout(ui.localCopyTimer);
    ui.localCopyTimer = setTimeout(() => {
      ui.localUrlCopied = false;
      renderLocalWebStatus();
    }, 1800);
    renderLocalWebStatus();
  } else {
    ui.copiedServiceUrl = targetUrl;
    if (ui.serviceCopyTimer) clearTimeout(ui.serviceCopyTimer);
    ui.serviceCopyTimer = setTimeout(() => {
      ui.copiedServiceUrl = "";
      if (ui.activeTab === "sessions") renderSessionsTab();
    }, 1800);
    if (ui.activeTab === "sessions") renderSessionsTab();
  }
  showToast(
    ok ? `已复制本机服务地址: ${targetUrl}` : `请手动复制地址: ${targetUrl}`,
    ok ? "success" : "info"
  );
}

async function handleEnsureLocalWeb() {
  if (ui.transportMode !== "mcp") return;
  try {
    const sc = await transportRunAction({ action: "ensure_local_web" });
    if (sc?.local_web) {
      ui.state = { ...(ui.state || {}), local_web: sc.local_web, url: sc.url || sc.local_web.url };
      renderAll();
    }
    if (sc?.url) {
      showToast(`已启动本机服务: ${sc.url}`, "success");
    }
  } catch (err) {
    showToast(`启动本机服务失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleOpenLocalUrl(url, { isConsole = true } = {}) {
  let targetUrl = url || (isConsole ? getLocalWebInfo().url : "");
  if (ui.transportMode === "http") {
    if (!targetUrl) return;
    if (!isConsole && targetUrl.startsWith("http://127.0.0.1:")) {
      try {
        await transportRunAction({ action: "open_companion_console", path: targetUrl });
        showToast("已以独立窗口打开配套控制台", "success");
        return;
      } catch {
        // fallback to window.open below
      }
    }
    window.open(targetUrl, "_blank", "noopener,noreferrer");
    return;
  }

  if (isConsole && !targetUrl) {
    try {
      const sc = await transportRunAction({ action: "ensure_local_web" });
      if (sc?.local_web) {
        ui.state = { ...(ui.state || {}), local_web: sc.local_web, url: sc.url || sc.local_web.url };
        renderLocalWebStatus();
      }
      targetUrl = sc?.url || sc?.local_web?.url || "";
    } catch {
      // fall through to open_local_browser
    }
  }

  if (targetUrl && ui.hostCaps?.openLinks && typeof app.openLink === "function") {
    try {
      const res = await app.openLink({ url: targetUrl });
      if (!res?.isError) return;
    } catch {
      // fall back below
    }
  }

  if (isConsole) {
    try {
      const sc = await transportRunAction({ action: "open_local_browser" });
      if (sc?.local_web) {
        ui.state = { ...(ui.state || {}), local_web: sc.local_web, url: sc.url || sc.local_web.url };
        renderLocalWebStatus();
      }
      const openedUrl = sc?.url || sc?.local_web?.url || targetUrl;
      showToast(`已在浏览器打开: ${openedUrl}`, "success");
    } catch (err) {
      showToast(`打开浏览器失败: ${err?.message || String(err)}`, "error");
    }
    return;
  }

  if (targetUrl) {
    await copyWithFallback(targetUrl);
    showToast(`已复制地址，请在浏览器打开: ${targetUrl}`, "info");
  }
}

function buildCompactContextText(item) {
  const t = item.timing || {};
  const d = item.diagnostics || {};
  const wnsStr = t.parse_status === "ok" ? `${fmtSlack(t.wns)} ns` : "未知";
  return [
    `[Vivado 控制台目标] ${item.title}`,
    `- 状态: ${item.status} | Top: ${item.top || "—"} | Part: ${item.part || "—"}`,
    `- 时序: WNS=${wnsStr} (${t.stage || "unknown"}) | ERROR=${d.errors ?? 0}, CW=${d.critical_warnings ?? 0}`,
    `- 目录: ${item.outputDir || item.targetPath || "—"}`,
  ].join("\n");
}

async function handleAttachContext(item) {
  if (ui.transportMode !== "mcp" || !ui.hostCaps?.updateModelContext) return;
  try {
    await app.updateModelContext({
      content: [{ type: "text", text: buildCompactContextText(item) }],
    });
    showToast("已将当前目标摘要附加上下文", "success");
  } catch (err) {
    showToast(`附加上下文失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleSendToChat(item) {
  if (ui.transportMode !== "mcp" || !ui.hostCaps?.message) return;
  try {
    const text = `请查看我在 Vivado 控制台选中的目标并协助分析：\n${buildCompactContextText(item)}`;
    const res = await app.sendMessage({
      role: "user",
      content: [{ type: "text", text }],
    });
    if (res?.isError) throw new Error("宿主拒绝发送消息");
    showToast("已发送到当前对话", "success");
  } catch (err) {
    showToast(`发送失败: ${err?.message || String(err)}`, "error");
  }
}

function canSendHostMessage() {
  return ui.transportMode === "mcp" && Boolean(ui.hostCaps?.message);
}

const NOTIFY_EDGE_STATES = ["completed", "failed", "stalled", "memory_critical"];

function clearNotifiedEdgesForUid(uid) {
  for (const state of NOTIFY_EDGE_STATES) {
    ui.notifiedEdges.delete(`${uid}:${state}`);
  }
}

function syncAutoNotifyControl() {
  const allowed = canSendHostMessage();
  if (!allowed && (ui.autoNotify || ui.notifyBaselineReady || ui.prevItemStates.size > 0 || ui.notifiedEdges.size > 0)) {
    ui.autoNotify = false;
    ui.notifyBaselineReady = false;
    ui.prevItemStates.clear();
    ui.notifiedEdges.clear();
  }
  const btn = byId("btn-auto-notify");
  if (!btn) return;
  btn.hidden = !allowed;
  btn.classList.toggle("on", allowed && ui.autoNotify);
  btn.setAttribute("aria-pressed", allowed && ui.autoNotify ? "true" : "false");
}

function normalizeNotifyBucket(item) {
  if (!item || (item.category !== "run_monitor" && item.category !== "batch_job")) {
    return "other";
  }
  const s = String(item.status || "").toLowerCase();
  if (s === "stalled") return "stalled";
  if (s === "memory_critical") return "memory_critical";
  if (
    s === "running" ||
    s === "queued" ||
    s === "busy" ||
    s === "waiting" ||
    s === "stage_complete"
  ) {
    return "running";
  }
  if (s === "completed" || s === "succeeded" || s === "reached" || s === "ended") {
    return "completed";
  }
  if (s === "failed" || s === "error" || s === "early_error" || s === "silent_exit") {
    return "failed";
  }
  return "other";
}

function notifyStatusVerb(item, edgeBucket) {
  const s = String(item?.status || "").toLowerCase();
  const map = {
    completed: "已完成",
    succeeded: "已完成",
    reached: "已达目标",
    stage_complete: "阶段完成",
    ended: "已结束",
    failed: "已失败",
    error: "已失败",
    early_error: "已提前报错",
    silent_exit: "已静默退出",
    stalled: "疑似卡死",
    memory_critical: "内存告急",
  };
  return map[s] || STATUS_LABELS[s] || STATUS_LABELS[edgeBucket] || item?.status || "状态变更";
}

function cleanOneLine(text) {
  return String(text || "")
    .replace(/[\r\n]+/g, " ")
    .replace(/\s{2,}/g, " ")
    .trim();
}

function formatAutoNotifyMessage(item, edgeBucket) {
  const subject =
    item.clientSource && item.clientSource !== "本会话"
      ? `${item.clientSource} · ${item.title}`
      : item.title;
  const verb = notifyStatusVerb(item, edgeBucket);
  const t = item.timing || {};
  const u = item.utilization || {};
  const d = item.diagnostics || {};
  const sys = ui.state?.system || {};
  const logOrDir = item.logPath
    ? `，日志：${item.logPath}`
    : item.outputDir
      ? `，目录：${item.outputDir}`
      : "";

  if (edgeBucket === "completed") {
    const parts = [];
    if (t.parse_status === "ok" && typeof t.wns === "number" && Number.isFinite(t.wns)) {
      parts.push(`WNS ${fmtSlack(t.wns)}ns`);
    }
    if (typeof u.lut?.pct === "number" && Number.isFinite(u.lut.pct)) {
      parts.push(`LUT ${u.lut.pct.toFixed(1)}%`);
    }
    if (d.errors > 0) parts.push(`ERR ${d.errors}`);
    if (d.critical_warnings > 0) parts.push(`CW ${d.critical_warnings}`);
    const detail = parts.length ? ` · ${parts.join(" · ")}` : "";
    return cleanOneLine(`[Vivado 控制台] ${subject} ${verb}${detail}${logOrDir}`);
  }

  const details = [];
  if (edgeBucket === "memory_critical" && typeof sys.ram_pct === "number") {
    const used = Number(sys.ram_used_gb || 0).toFixed(1);
    const total = Number(sys.ram_total_gb || 0).toFixed(1);
    details.push(`RAM ${Math.round(sys.ram_pct)}% (${used}/${total}GB)`);
  }
  const phase = cleanOneLine(item.currentPhase || "").slice(0, 64);
  if (phase) {
    const phaseHasErr = /error/i.test(phase);
    details.push(
      edgeBucket === "failed" && d.errors > 0 && !phaseHasErr ? `${phase} ERROR` : phase
    );
  } else if (d.errors > 0) {
    details.push(`ERROR ${d.errors}`);
  }
  if (t.parse_status === "ok" && typeof t.wns === "number" && Number.isFinite(t.wns)) {
    details.push(`WNS ${fmtSlack(t.wns)}ns`);
  }
  if (d.critical_warnings > 0) {
    details.push(`CW ${d.critical_warnings}`);
  }
  if (edgeBucket === "stalled" && item.elapsedText && item.elapsedText !== "—") {
    details.push(`耗时 ${item.elapsedText}`);
  }
  if (!details.length && item.errorMessage) {
    details.push(cleanOneLine(item.errorMessage).slice(0, 80));
  }
  const detailBlock = details.length ? `（${details.join("，")}）` : "";
  return cleanOneLine(`[Vivado 控制台] ${subject} ${verb}${detailBlock}${logOrDir}`);
}

async function sendAutoNotifyMessage(item, edgeBucket, statusVerb) {
  if (!canSendHostMessage()) return;
  const text = formatAutoNotifyMessage(item, edgeBucket);
  try {
    const res = await app.sendMessage({
      role: "user",
      content: [{ type: "text", text }],
    });
    if (res?.isError) throw new Error("宿主拒绝发送消息");
    showToast(
      `已自动唤醒对话: ${item.title} ${statusVerb}`,
      edgeBucket === "completed" ? "success" : "info"
    );
  } catch (err) {
    showToast(`自动唤醒对话失败: ${err?.message || String(err)}`, "error");
  }
}

function processAutoNotify(items) {
  if (!ui.autoNotify || !canSendHostMessage()) return;
  const nextStates = new Map();
  for (const item of items) {
    nextStates.set(item.uid, normalizeNotifyBucket(item));
  }
  if (!ui.notifyBaselineReady) {
    ui.prevItemStates = nextStates;
    ui.notifyBaselineReady = true;
    return;
  }
  const triggers = [];
  for (const item of items) {
    const next = nextStates.get(item.uid);
    if (next === "running") {
      clearNotifiedEdgesForUid(item.uid);
      continue;
    }
    if (
      next !== "completed" &&
      next !== "failed" &&
      next !== "stalled" &&
      next !== "memory_critical"
    ) {
      continue;
    }
    const prev = ui.prevItemStates.get(item.uid);
    if (prev === next) continue;
    const fromActive = prev === "running" || prev === "stalled" || prev === "memory_critical";
    const enteredAlert = (next === "stalled" || next === "memory_critical") && prev !== next;
    if (!fromActive && !enteredAlert) continue;
    const edgeKey = `${item.uid}:${next}`;
    if (ui.notifiedEdges.has(edgeKey)) continue;
    ui.notifiedEdges.add(edgeKey);
    triggers.push({ item, next, verb: notifyStatusVerb(item, next) });
  }
  ui.prevItemStates = nextStates;
  for (const trig of triggers) {
    void sendAutoNotifyMessage(trig.item, trig.next, trig.verb);
  }
}

function toggleAutoNotify() {
  if (!canSendHostMessage()) {
    syncAutoNotifyControl();
    return;
  }
  ui.autoNotify = !ui.autoNotify;
  ui.prevItemStates.clear();
  ui.notifiedEdges.clear();
  if (ui.autoNotify) {
    if (ui.state) {
      for (const item of buildItems(ui.state)) {
        ui.prevItemStates.set(item.uid, normalizeNotifyBucket(item));
      }
      ui.notifyBaselineReady = true;
    } else {
      ui.notifyBaselineReady = false;
    }
    showToast("已开启提醒对话（构建结束或异常时自动发送 1 行摘要）", "info");
  } else {
    ui.notifyBaselineReady = false;
    showToast("已关闭自动提醒对话", "info");
  }
  syncAutoNotifyControl();
}

function hasActiveBuildWork() {
  if (!ui.state) return false;
  const jobs = ui.state.batch_jobs || [];
  if (jobs.some((j) => statusBucket(j.status) === "running")) return true;
  const mons = ui.state.run_monitors || [];
  if (mons.some((m) => statusBucket(m.run?.state || m.connection) === "running")) return true;
  const rrs = ui.state.remote_runs || [];
  if (rrs.some((r) => statusBucket(r.status || r.state) === "running")) return true;
  return false;
}

function scheduleAutoRefresh() {
  if (ui.autoTimer) {
    clearTimeout(ui.autoTimer);
    ui.autoTimer = null;
  }
  if (!ui.autoRefresh || document.hidden) return;
  const delay = hasActiveBuildWork() ? 4000 : 15000;
  ui.autoTimer = setTimeout(async () => {
    ui.autoTimer = null;
    if (!ui.autoRefresh || document.hidden) return;
    await refreshState({ silent: true });
    scheduleAutoRefresh();
  }, delay);
}

function syncAutoRefresh() {
  if (ui.autoTimer) {
    clearTimeout(ui.autoTimer);
    ui.autoTimer = null;
  }
  const btn = byId("btn-auto-refresh");
  if (btn) {
    btn.classList.toggle("on", ui.autoRefresh);
    btn.setAttribute("aria-pressed", ui.autoRefresh ? "true" : "false");
  }
  scheduleAutoRefresh();
}

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    if (ui.autoTimer) {
      clearTimeout(ui.autoTimer);
      ui.autoTimer = null;
    }
    stopJtagPoll();
  } else {
    tickLiveTimers();
    if (ui.autoRefresh) {
      void refreshState({ silent: true }).then(() => scheduleAutoRefresh());
    }
    if (ui.jtagTerm.connected && ui.unifiedMode === "board") {
      scheduleJtagPoll();
    }
  }
});

// ===== 统一工作台：Vitis 固件代理 & Board 部署包 / UU 边端 / JTAG Console =====

function getActiveUnifiedTarget() {
  const list = ui.unifiedTargets.targets || [];
  return (
    list.find((t) => t.id === ui.unifiedTargets.active_id) ||
    list[0] || { id: "local", label: "本机直连 (127.0.0.1:18766)", url: "", mode: "local", builtin: true, has_token: false }
  );
}

async function unifiedFetchJson(url, options = {}) {
  const resp = await fetch(url, {
    cache: "no-store",
    ...options,
    headers: {
      Accept: "application/json",
      ...(options.body ? { "Content-Type": "application/json" } : {}),
      ...(options.headers || {}),
    },
  });
  let data = null;
  try {
    data = await resp.json();
  } catch {
    data = null;
  }
  if (!resp.ok) {
    const err = new Error(data?.error || `HTTP ${resp.status}`);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

function normalizeLoopbackInputUrl(raw) {
  const text = String(raw || "").trim();
  if (!text) return "";
  if (text.includes("://")) return text;
  return `http://${text}`;
}

async function loadUnifiedTargets({ silent = false, render = true } = {}) {
  if (ui.transportMode !== "http") return;
  if (!silent) {
    ui.unifiedTargets.loading = true;
    ui.unifiedTargets.error = "";
    if (render) renderUnifiedActivePane();
  }
  try {
    const data = await unifiedFetchJson("/api/unified/targets");
    ui.unifiedTargets = {
      active_id: data.active_id || "local",
      targets: Array.isArray(data.targets) ? data.targets : [],
      active_health: data.active_health || { online: false },
      loading: false,
      error: "",
    };
  } catch (err) {
    ui.unifiedTargets.loading = false;
    ui.unifiedTargets.error = err?.message || String(err);
  }
  if (render) renderUnifiedActivePane();
}

async function loadVitisState({ silent = false, render = true } = {}) {
  if (ui.transportMode !== "http") return;
  if (!silent) {
    ui.vitisLoading = true;
    ui.vitisError = "";
    if (render) renderUnifiedActivePane();
  }
  try {
    const data = await unifiedFetchJson("/vitis-api/state");
    ui.vitisState = data;
    ui.vitisStateLoadedAt = Date.now();
    ui.vitisLoading = false;
    ui.vitisError = "";
    if (Array.isArray(data?.bundles)) {
      ui.bundleList = data.bundles;
    }
    if (typeof data?.sandbox_root === "string") {
      ui.bundleSandboxRoot = data.sandbox_root;
    }
    if (ui.unifiedTargets.active_health) {
      ui.unifiedTargets.active_health = {
        ...ui.unifiedTargets.active_health,
        online: true,
        field_mode: Boolean(data?.field_mode),
        sandbox_root: data?.sandbox_root || "",
      };
    }
  } catch (err) {
    ui.vitisLoading = false;
    ui.vitisState = null;
    ui.vitisStateLoadedAt = 0;
    ui.vitisError = err?.message || String(err);
    ui.unifiedTargets.active_health = {
      ...(ui.unifiedTargets.active_health || {}),
      online: false,
    };
  }
  if (render) renderUnifiedActivePane();
}

async function callVitisAction(action, payload = {}, { targetId = "" } = {}) {
  const qs = targetId ? `?target=${encodeURIComponent(targetId)}` : "";
  return unifiedFetchJson(`/vitis-api/action${qs}`, {
    method: "POST",
    body: JSON.stringify({ action, payload }),
  });
}

async function handleEnsureLocalVitis() {
  ui.vitisBusyAction = "ensure_local";
  renderUnifiedActivePane();
  try {
    const res = await unifiedFetchJson("/api/unified/targets", {
      method: "POST",
      body: JSON.stringify({ op: "ensure_local" }),
    });
    showToast(res?.already_running ? "本机 Vitis 后端已在线" : "已启动本机 Vitis 后端", "success");
    await loadUnifiedTargets({ silent: true });
    await loadVitisState({ silent: false });
  } catch (err) {
    showToast(`启动 Vitis 后端失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.vitisBusyAction = "";
    renderUnifiedActivePane();
  }
}

async function handleSelectUnifiedTarget(targetId) {
  if (!targetId) return;
  stopJtagPoll();
  ui.jtagTerm.connected = false;
  ui.jtagTerm.port = null;
  ui.bundleSyncResult = null;
  try {
    const data = await unifiedFetchJson("/api/unified/targets", {
      method: "POST",
      body: JSON.stringify({ op: "select", id: targetId }),
    });
    ui.unifiedTargets.active_id = data.active_id || targetId;
    ui.unifiedTargets.targets = Array.isArray(data.targets) ? data.targets : [];
    await loadUnifiedTargets({ silent: true });
    await loadVitisState({ silent: true });
    showToast(`已切换目标：${getActiveUnifiedTarget().label}`, "info");
  } catch (err) {
    showToast(`切换目标失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleSaveUnifiedTarget() {
  const d = ui.newTargetDraft;
  const tid = String(d.id || "").trim();
  const url = normalizeLoopbackInputUrl(d.url);
  if (!tid || !url) {
    showToast("请填写目标 ID 与回环地址（如 127.0.0.1:18776）", "error");
    return;
  }
  try {
    await unifiedFetchJson("/api/unified/targets", {
      method: "POST",
      body: JSON.stringify({
        op: "save",
        id: tid,
        label: String(d.label || tid).trim(),
        url,
        token: String(d.token || "").trim(),
        mode: "field_edge",
      }),
    });
    ui.showAddTargetForm = false;
    ui.newTargetDraft = { id: "", label: "", url: "127.0.0.1:18776", token: "" };
    await handleSelectUnifiedTarget(tid);
  } catch (err) {
    showToast(`保存 UU 边端失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleDeleteUnifiedTarget(targetId) {
  if (!targetId || targetId === "local") return;
  try {
    const data = await unifiedFetchJson("/api/unified/targets", {
      method: "POST",
      body: JSON.stringify({ op: "delete", id: targetId }),
    });
    ui.unifiedTargets.active_id = data.active_id || "local";
    ui.unifiedTargets.targets = Array.isArray(data.targets) ? data.targets : [];
    showToast("已删除该边端目标", "info");
    await loadUnifiedTargets({ silent: true });
    await loadVitisState({ silent: true });
  } catch (err) {
    showToast(`删除目标失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleVitisBuildOrClean(op, ws, comp, compType, ver) {
  const key = `${op}:${ws}:${comp}`;
  ui.vitisBusyAction = key;
  renderUnifiedActivePane();
  try {
    const payload = {
      workspace: ws,
      component: comp,
      component_type: compType || "application",
    };
    if (ver) payload.version = ver;
    await callVitisAction(op === "clean" ? "clean_component" : "build_component", payload);
    showToast(op === "clean" ? `已提交清理：${comp}` : `已提交编译：${comp}`, "success");
    await loadVitisState({ silent: true });
  } catch (err) {
    showToast(`操作失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.vitisBusyAction = "";
    renderUnifiedActivePane();
  }
}

async function handleCancelVitisJob(jobId) {
  if (!jobId) return;
  try {
    await callVitisAction("cancel_job", { job_id: jobId });
    showToast(`已请求取消任务 ${jobId.slice(0, 8)}`, "info");
    await loadVitisState({ silent: true });
  } catch (err) {
    showToast(`取消任务失败: ${err?.message || String(err)}`, "error");
  }
}

async function loadPinnedBundles({ silent = true, render = false } = {}) {
  if (ui.transportMode !== "http") return;
  try {
    const res = await unifiedFetchJson("/api/unified/bundles");
    ui.pinnedBundles = Array.isArray(res?.bundles) ? res.bundles : [];
    ui.pinnedBundlesLoaded = true;
    if (render) renderBoardPane();
  } catch (err) {
    if (!silent) showToast(`读取常用硬件包失败: ${err?.message || String(err)}`, "error");
  }
}

async function pinBundleDir(dirPath) {
  if (!dirPath || ui.transportMode !== "http") return;
  try {
    const res = await unifiedFetchJson("/api/unified/bundles", {
      method: "POST",
      body: JSON.stringify({ op: "pin", bundle_dir: dirPath }),
    });
    if (Array.isArray(res?.bundles)) ui.pinnedBundles = res.bundles;
    ui.pinnedBundlesLoaded = true;
  } catch {
    // Non-fatal
  }
}

async function unpinBundleDir(dirPath) {
  if (!dirPath || ui.transportMode !== "http") return;
  try {
    const res = await unifiedFetchJson("/api/unified/bundles", {
      method: "POST",
      body: JSON.stringify({ op: "unpin", bundle_dir: dirPath }),
    });
    if (Array.isArray(res?.bundles)) ui.pinnedBundles = res.bundles;
    renderBoardPane();
  } catch (err) {
    showToast(`移除收藏失败: ${err?.message || String(err)}`, "error");
  }
}

function bundleFingerprintMap(bundle) {
  const arts = bundle?.artifacts || {};
  const map = {};
  for (const k of ["bitstream", "probes", "elf", "app_bin"]) {
    const a = arts[k];
    if (a && a.exists) map[k] = `${a.name || ""}|${a.size || 0}|${a.mtime || ""}`;
  }
  return map;
}

function recordBundleDeployed(bundle, deployMode) {
  const dir = String(bundle?.bundle_dir || ui.bundleDirInput || "").trim();
  if (!dir) return;
  const key = dir.toLowerCase();
  const prev = ui.lastDeployed[key] || {};
  const cur = bundleFingerprintMap(bundle);
  const next = { ...prev };
  if (deployMode === "program_run" || deployMode === "program_fpga") {
    if (cur.bitstream) next.bitstream = cur.bitstream;
    if (cur.probes) next.probes = cur.probes;
  }
  if (deployMode === "program_run" || deployMode === "reload_app") {
    if (cur.elf) next.elf = cur.elf;
    if (cur.app_bin) next.app_bin = cur.app_bin;
  }
  ui.lastDeployed[key] = next;
  try {
    window.localStorage?.setItem("otter_last_deployed_v1", JSON.stringify(ui.lastDeployed));
  } catch {
    // Ignore quota errors
  }
}

function getArtifactChangedFlags(bundle) {
  const dir = String(bundle?.bundle_dir || ui.bundleDirInput || "").trim().toLowerCase();
  const prev = (dir && ui.lastDeployed[dir]) || {};
  const cur = bundleFingerprintMap(bundle);
  return {
    cur,
    bitChanged: Boolean(cur.bitstream && cur.bitstream !== prev.bitstream),
    ltxChanged: Boolean(cur.probes && cur.probes !== prev.probes),
    elfChanged: Boolean(cur.elf && cur.elf !== prev.elf),
    binChanged: Boolean(cur.app_bin && cur.app_bin !== prev.app_bin),
    everDeployed: Object.keys(prev).length > 0,
  };
}

function computeSmartDeploy(bundle, isField) {
  const arts = bundle?.artifacts || {};
  const ov = !isField ? ui.fileOverrides || {} : {};
  const hasBit = Boolean(ov.bit || arts.bitstream?.exists);
  const hasLtx = Boolean(ov.ltx || arts.probes?.exists);
  const hasSw = Boolean(ov.app || arts.elf?.exists || arts.app_bin?.exists);
  const prefix = isField ? "同步并" : "";
  if (!hasBit && !hasSw) {
    return { mode: "program_run", label: `${prefix}烧录并运行`, hint: "载入含 .bit / .elf / .ltx 的硬件包后自动推荐", autoScan: false };
  }
  const ch = getArtifactChangedFlags(bundle);
  const swChanged = Boolean(ov.app) || ch.elfChanged || ch.binChanged;
  if (hasSw && (!hasBit || (ch.everDeployed && !ch.bitChanged && !ov.bit && swChanged))) {
    return { mode: "reload_app", label: `${prefix}热更新程序 (仅 ELF)`, hint: ov.app ? "已指定外部程序文件，仅重载软件" : "检测到 .bit 未变化，仅重载软件", autoScan: false };
  }
  if (hasBit && hasSw) {
    return { mode: "program_run", label: `${prefix}烧录运行 (BIT + ELF)`, hint: ch.bitChanged || ov.bit ? "将按最新 .bit 与程序下载" : "完整下载比特流与程序", autoScan: hasLtx };
  }
  if (hasBit && hasLtx) {
    return { mode: "program_fpga", label: `${prefix}烧录并挂载探针 (BIT + LTX)`, hint: "下载完成后自动扫描 ILA/VIO", autoScan: true };
  }
  return { mode: "program_fpga", label: `${prefix}烧录 FPGA (.bit)`, hint: "仅下载比特流", autoScan: false };
}

function resolveEffectiveDeploy(bundle, isField) {
  const rawChoice = String(ui.deployModeChoice || "auto");
  const choice = rawChoice === "sync_only" && !isField ? "auto" : rawChoice;
  const prefix = isField ? "同步并" : "";
  const arts = bundle?.artifacts || {};
  const ov = !isField ? ui.fileOverrides || {} : {};
  const hasLtx = Boolean(ov.ltx || arts.probes?.exists);
  if (choice === "auto") {
    return { choice: "auto", ...computeSmartDeploy(bundle, isField) };
  }
  if (choice === "program_run") {
    return {
      choice,
      mode: "program_run",
      autoScan: hasLtx,
      label: `${prefix}烧录并运行 (BIT + ELF)`,
      hint: "按所选模式下载比特流与程序",
    };
  }
  if (choice === "program_ltx") {
    return {
      choice,
      mode: "program_fpga",
      autoScan: true,
      label: `${prefix}烧录并挂载探针 (BIT + LTX)`,
      hint: "下载 .bit 后自动挂载 .ltx 扫描 ILA/VIO",
    };
  }
  if (choice === "program_fpga") {
    return {
      choice,
      mode: "program_fpga",
      autoScan: false,
      label: `${prefix}仅烧录 FPGA (.bit)`,
      hint: "只下载比特流，不动软件与探针",
    };
  }
  if (choice === "reload_app") {
    return {
      choice,
      mode: "reload_app",
      autoScan: false,
      label: `${prefix}仅重载程序 (.elf/.bin)`,
      hint: "保留 FPGA，仅重置核并下载程序",
    };
  }
  return {
    choice: "sync_only",
    mode: "",
    autoScan: false,
    label: "仅增量同步到边端",
    hint: "只将变更文件压缩同步到边端沙箱",
  };
}

function getDeployRequiredFileFields(choice) {
  if (choice === "program_fpga") return ["bit"];
  if (choice === "program_ltx") return ["bit", "ltx"];
  if (choice === "reload_app") return ["app"];
  return ["bit", "app", "ltx"];
}

function getActiveBoardHolders() {
  const fromState = Array.isArray(ui.vitisState?.external_board_holders)
    ? ui.vitisState.external_board_holders
    : [];
  if (fromState.length) return fromState;
  const leases = Array.isArray(ui.vitisState?.board_leases) ? ui.vitisState.board_leases : [];
  return leases.filter((ls) => ls && (ls.kind === "jtag" || ls.kind === "ila") && ls.client !== "Console");
}

function isBoardActionLocked() {
  return getActiveBoardHolders().length > 0 && !ui.boardTakeover;
}

function openProcessGuardian() {
  ui.guardianOpen = true;
  if (ui.transportMode === "http" && !ui.vitisState) {
    void loadVitisState({ silent: true, render: false }).then(() => renderProcessGuardian());
  }
  renderProcessGuardian();
}

function closeProcessGuardian() {
  ui.guardianOpen = false;
  const bg = byId("process-guardian-backdrop");
  const dr = byId("process-guardian-drawer");
  if (bg) bg.hidden = true;
  if (dr) dr.hidden = true;
}

function renderProcessGuardian() {
  const bg = byId("process-guardian-backdrop");
  const dr = byId("process-guardian-drawer");
  if (!bg || !dr) return;
  if (!ui.guardianOpen) {
    bg.hidden = true;
    dr.hidden = true;
    return;
  }
  bg.hidden = false;
  dr.hidden = false;
  const inv = getCombinedProcessInventory();
  const renderRows = (items, allowKill) =>
    items.length
      ? items
          .map(
            (p) => `
        <div class="pg-row">
          <div class="pg-row-main">
            <div><span class="mono"><strong>${escapeHtml(p.name)}</strong> · PID ${escapeHtml(String(p.pid))}</span> <span class="u-badge">${escapeHtml(p.source === "vivado" ? "Vivado" : "Vitis")}</span> <span class="u-badge">${escapeHtml(p.client)}</span></div>
            <div class="pg-row-sub">${escapeHtml([p.label, p.exePath].filter(Boolean).join(" · ") || "—")}</div>
          </div>
          <div class="u-row-tight">
            <span class="mono u-sub">${escapeHtml(p.ramMb >= 1 ? `${Math.round(p.ramMb)} MB` : "—")}</span>
            ${allowKill ? `<button type="button" class="btn" data-pg-act="kill-one" data-src="${escapeHtml(p.source)}" data-pid="${escapeHtml(String(p.pid))}" ${ui.guardianBusy ? "disabled" : ""}>结束</button>` : `<span class="u-badge" data-tone="ok">受保护</span>`}
          </div>
        </div>`
          )
          .join("")
      : `<div class="u-sub">当前无此类进程</div>`;

  dr.innerHTML = `
    <div class="pg-head">
      <div>
        <div class="pg-title">全局 EDA 进程体检与清理（Vivado + Vitis）</div>
        <div class="u-sub">按安装路径严格校验并检测可见窗口，自动保护所有 AI 智能体与手动打开的 GUI</div>
      </div>
      <div class="u-row-tight">
        <button type="button" class="btn" data-pg-act="refresh" ${ui.guardianBusy ? "disabled" : ""}>刷新</button>
        <button type="button" class="btn" data-pg-act="close">关闭</button>
      </div>
    </div>
    <div class="pg-body">
      <div class="pg-tier">
        <div class="pg-tier-head">
          <span><span class="pg-dot" data-tier="orphan"></span>确认残留 / 孤儿进程（${inv.orphans.length} · 约 ${Math.round(inv.orphanRamMb)} MB）</span>
          <button type="button" class="btn danger" data-pg-act="kill-all" ${ui.guardianBusy || !inv.orphans.length ? "disabled" : ""}>${ui.guardianBusy ? "清理中…" : "一键清空全部残留 + 释放锁"}</button>
        </div>
        ${renderRows(inv.orphans, true)}
      </div>
      <div class="pg-tier">
        <div class="pg-tier-head">
          <span><span class="pg-dot" data-tier="managed"></span>智能体受管活跃（${inv.managed.length}）</span>
          <span class="u-sub">WorkBuddy / CodeBuddy / Cursor / Claude / Codex / DSH / Antigravity</span>
        </div>
        ${renderRows(inv.managed, false)}
      </div>
      <div class="pg-tier">
        <div class="pg-tier-head">
          <span><span class="pg-dot" data-tier="gui"></span>手动打开的 GUI 窗口（${inv.gui.length}）</span>
          <span class="u-sub">检测到可见主窗口，默认保护</span>
        </div>
        ${renderRows(inv.gui, false)}
      </div>
    </div>
  `;
}

async function handleUnifiedKillAllOrphans() {
  ui.guardianBusy = true;
  renderProcessGuardian();
  try {
    const res = await unifiedFetchJson("/api/unified/kill-all-orphans", {
      method: "POST",
      body: JSON.stringify({}),
    });
    showToast(res?.message || "清理完成", "success");
    await Promise.all([
      refreshState({ silent: true }),
      loadVitisState({ silent: true, render: false }),
    ]);
  } catch (err) {
    showToast(`清理残留失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.guardianBusy = false;
    renderProcessGuardian();
    renderSystemStatusBar(0, 0);
  }
}

async function handleGuardianKillSingle(source, pid) {
  ui.guardianBusy = true;
  renderProcessGuardian();
  try {
    if (source === "vitis") {
      await callVitisAction("kill_process", { pid: Number(pid) });
    } else {
      await transportRunAction({ action: "kill_process", pid: Number(pid) });
    }
    showToast(`已结束进程 PID ${pid}`, "success");
    await Promise.all([
      refreshState({ silent: true }),
      loadVitisState({ silent: true, render: false }),
    ]);
  } catch (err) {
    showToast(`结束 PID ${pid} 失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.guardianBusy = false;
    renderProcessGuardian();
  }
}

async function handleNativeDropPaths(paths) {
  if (!Array.isArray(paths) || !paths.length) return;
  const first = String(paths[0] || "").trim();
  if (!first) return;
  if (ui.unifiedMode !== "board") setUnifiedMode("board");
  try {
    const res = await unifiedFetchJson("/api/unified/bundles", {
      method: "POST",
      body: JSON.stringify({ op: "resolve_drop", path: first }),
    });
    if (res?.kind === "waveform" && res.path) {
      ui.hwProbesOpen = true;
      await handleHwProbes("load_waveform", { waveform_path: res.path });
      byId("u-hw-probes-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
      return;
    }
    if (res?.kind === "bundle_dir" && res.bundle_dir) {
      if (Array.isArray(res.bundles)) ui.pinnedBundles = res.bundles;
      ui.bundleDirInput = res.bundle_dir;
      await handleInspectBundle(res.bundle_dir, { updateInput: true });
    }
  } catch (err) {
    showToast(`拖入识别失败: ${err?.message || String(err)}`, "error");
  }
}
window.__otterOnNativeDrop = (paths) => {
  void handleNativeDropPaths(paths);
};

async function handleInspectBundle(dirPath, { updateInput = true, autoPin = true } = {}) {
  const targetDir = String(dirPath || ui.bundleDirInput || "").trim();
  if (!targetDir) {
    showToast("请输入硬件包目录路径", "error");
    return;
  }
  if (updateInput) {
    ui.bundleDirInput = targetDir;
  }
  ui.bundleLoading = true;
  ui.bundleError = "";
  renderUnifiedActivePane();
  try {
    const res = await callVitisAction("inspect_bundle", { bundle_dir: targetDir });
    ui.bundle = res?.bundle || null;
    ui.fileOverrides = { bit: "", ltx: "", app: "" };
    ui.bundleLoading = false;
    if (autoPin && ui.bundle?.bundle_dir && getActiveUnifiedTarget().mode !== "field_edge") {
      void pinBundleDir(ui.bundle.bundle_dir).then(() => renderBoardPane());
    }
    showToast(`已载入硬件包：${ui.bundle?.name || basename(targetDir)}`, "success");
  } catch (err) {
    ui.bundleLoading = false;
    ui.bundleError = err?.message || String(err);
  }
  renderUnifiedActivePane();
}

async function handleBrowseBundleDir() {
  if (ui.browsingDir) return;
  ui.browsingDir = true;
  const btn = document.querySelector('[data-u-act="browse-bundle-dir"]');
  const origLabel = btn ? btn.textContent : "浏览…";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "打开中…";
  }
  try {
    const initialDir = String(ui.bundleDirInput || "").trim();
    const dlgTitle = "选择部署包目录 (board_bundle)";
    const apiObj = window.pywebview && window.pywebview.api ? window.pywebview.api : null;
    let res = null;
    if (apiObj && typeof apiObj.pick_folder === "function") {
      res = await apiObj.pick_folder(initialDir, dlgTitle);
    } else {
      res = await unifiedFetchJson("/api/unified/browse-dir", {
        method: "POST",
        body: JSON.stringify({ initial_dir: initialDir, title: dlgTitle }),
      });
    }
    if (res && !res.cancelled && res.path) {
      ui.bundleDirInput = String(res.path);
      const inp = byId("u-bundle-dir");
      if (inp) inp.value = ui.bundleDirInput;
      if (getActiveUnifiedTarget().mode !== "field_edge") {
        await handleInspectBundle(ui.bundleDirInput, { updateInput: true });
      } else {
        showToast(`已选择主力机同步源目录：${basename(ui.bundleDirInput)}`, "info");
      }
    }
  } catch (err) {
    showToast(`打开文件夹选择框失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.browsingDir = false;
    const curBtn = document.querySelector('[data-u-act="browse-bundle-dir"]');
    if (curBtn) {
      curBtn.disabled = false;
      curBtn.textContent = origLabel || "浏览…";
    }
  }
}

async function handleBrowseOverrideFile(kind) {
  if (ui.browsingFileKind) return;
  const metaMap = {
    bit: { title: "选择 FPGA 比特流 (.bit)", filter: "bit" },
    ltx: { title: "选择硬件探针 (.ltx)", filter: "ltx" },
    app: { title: "选择固件程序 (.elf / .bin)", filter: "app" },
  };
  const meta = metaMap[kind];
  if (!meta) return;
  ui.browsingFileKind = kind;
  renderBoardPane();
  try {
    const initialPath = String(
      ui.fileOverrides[kind] || ui.bundle?.bundle_dir || ui.bundleDirInput || ""
    ).trim();
    const apiObj = window.pywebview && window.pywebview.api ? window.pywebview.api : null;
    let res = null;
    if (apiObj && typeof apiObj.pick_file === "function") {
      res = await apiObj.pick_file(initialPath, meta.title, meta.filter);
    } else {
      res = await unifiedFetchJson("/api/unified/browse-file", {
        method: "POST",
        body: JSON.stringify({
          initial_path: initialPath,
          title: meta.title,
          filter_kind: meta.filter,
        }),
      });
    }
    if (res && !res.cancelled && res.path) {
      ui.fileOverrides[kind] = String(res.path);
      if (kind === "ltx") {
        ui.hwProbes.ltxOverride = String(res.path);
      }
      showToast(`已选择 ${meta.filter.toUpperCase()} 文件：${basename(res.path)}`, "info");
    }
  } catch (err) {
    showToast(`打开文件选择框失败: ${err?.message || String(err)}`, "error");
  } finally {
    ui.browsingFileKind = "";
    renderBoardPane();
  }
}

async function handleJtagQuickCmd(cmdText) {
  const cmd = String(cmdText || "").trim();
  if (!cmd) return;
  if (!ui.jtagTerm.connected) {
    ui.jtagTerm.draft = cmd;
    const input = byId("jtag-term-input");
    if (input) input.value = cmd;
    showToast("尚未连接 JTAG Console，已填入命令输入框", "info");
    return;
  }
  try {
    await callVitisAction("jtag_console", {
      op: "send",
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
      text: cmd,
      append_newline: true,
    });
  } catch (err) {
    showToast(`发送快捷命令失败: ${err?.message || String(err)}`, "error");
  }
}

async function handleRefreshSandboxBundles() {
  try {
    const res = await callVitisAction("list_bundles", {});
    ui.bundleList = Array.isArray(res?.bundles) ? res.bundles : [];
    if (res?.sandbox_root) ui.bundleSandboxRoot = String(res.sandbox_root);
    showToast(`沙箱共找到 ${ui.bundleList.length} 个部署包`, "info");
  } catch (err) {
    showToast(`刷新沙箱包失败: ${err?.message || String(err)}`, "error");
  }
  renderUnifiedActivePane();
}

async function handleLocalBundleDeploy(deployMode, { autoScan = false } = {}) {
  const dirPath = String(ui.bundle?.bundle_dir || ui.bundleDirInput || "").trim();
  const ov = ui.fileOverrides || {};
  const bitOv = String(ov.bit || "").trim();
  const ltxOv = String(ov.ltx || "").trim();
  const appOv = String(ov.app || "").trim();
  const hasAnyOverride = Boolean(bitOv || appOv);
  if (!dirPath && !hasAnyOverride) {
    showToast("请先载入硬件包目录，或在「改文件」中指定 .bit / .elf / .bin", "error");
    return;
  }
  if (!dirPath) {
    if (deployMode === "program_fpga" && !bitOv) {
      showToast("仅烧录 FPGA 需要先选择 .bit 文件", "error");
      return;
    }
    if (deployMode === "reload_app" && !appOv) {
      showToast("仅重载程序需要先选择 .elf 或 .bin 文件", "error");
      return;
    }
  }
  ui.bundleBusy = deployMode;
  ui.bundleError = "";
  renderUnifiedActivePane();
  try {
    const payload = {
      bundle_dir: dirPath,
      deploy_mode: deployMode,
      host: String(ui.boardHwHost || "127.0.0.1").trim() || "127.0.0.1",
      port: Number(ui.boardHwPort || 3121) || 3121,
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
      auto_resume: Boolean(ui.boardAutoResume),
    };
    if (bitOv) payload.bit_path = bitOv;
    if (ltxOv) {
      payload.ltx_path = ltxOv;
      ui.hwProbes.ltxOverride = ltxOv;
    }
    if (appOv) {
      if (appOv.toLowerCase().endsWith(".bin")) payload.app_bin_path = appOv;
      else payload.elf_path = appOv;
    }
    const res = await callVitisAction("bundle_deploy", payload);
    if (res?.bundle) ui.bundle = res.bundle;
    if (res?.state) ui.vitisState = res.state;
    if (dirPath) recordBundleDeployed(ui.bundle, deployMode);
    const steps = Array.isArray(res?.steps) ? res.steps.join(" → ") : deployMode;
    showToast(`部署完成：${steps}`, "success");
    if (autoScan && (ltxOv || ui.bundle?.artifacts?.probes?.exists)) {
      void handleHwProbes("scan");
    }
  } catch (err) {
    ui.bundleError = err?.message || String(err);
    showToast(`部署失败: ${ui.bundleError}`, "error");
  } finally {
    ui.bundleBusy = "";
    renderUnifiedActivePane();
  }
}

async function handleFieldSyncBundle(deployMode = "", { autoScan = false } = {}) {
  const dirPath = String(ui.bundleDirInput || "").trim();
  if (!dirPath) {
    showToast("请先填写主力机本机硬件包目录路径（用于增量同步至边端）", "error");
    return;
  }
  const active = getActiveUnifiedTarget();
  ui.bundleBusy = deployMode ? `sync_${deployMode}` : "sync_only";
  ui.bundleError = "";
  renderUnifiedActivePane();
  try {
    const body = {
      bundle_dir: dirPath,
      target_id: active.id,
      deploy_mode: deployMode,
      host: String(ui.boardHwHost || "127.0.0.1").trim() || "127.0.0.1",
      port: Number(ui.boardHwPort || 3121) || 3121,
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
      auto_resume: Boolean(ui.boardAutoResume),
    };
    const res = await unifiedFetchJson("/api/unified/sync-bundle", {
      method: "POST",
      body: JSON.stringify(body),
    });
    ui.bundleSyncResult = res?.sync || null;
    const dBundle = res?.deploy?.bundle || res?.sync?.bundle;
    if (dBundle) ui.bundle = dBundle;
    if (res?.deploy?.state) ui.vitisState = res.deploy.state;
    if (deployMode) recordBundleDeployed(ui.bundle, deployMode);
    const s = res?.sync || {};
    const msg = deployMode
      ? `同步并部署完成（更新 ${(s.synced_files || []).length} / 跳过 ${(s.skipped_files || []).length}）`
      : `增量同步完成（更新 ${(s.synced_files || []).length} / 跳过 ${(s.skipped_files || []).length}）`;
    showToast(msg, "success");
    if (autoScan && ui.bundle?.artifacts?.probes?.exists) {
      void handleHwProbes("scan");
    }
  } catch (err) {
    if (err?.data?.sync) ui.bundleSyncResult = err.data.sync;
    ui.bundleError = err?.message || String(err);
    showToast(`边端同步/部署失败: ${ui.bundleError}`, "error");
  } finally {
    ui.bundleBusy = "";
    renderUnifiedActivePane();
  }
}

function stopJtagPoll() {
  if (ui.jtagTerm.pollTimer) {
    clearTimeout(ui.jtagTerm.pollTimer);
    ui.jtagTerm.pollTimer = null;
  }
}

function updateJtagTermDom() {
  const pre = byId("jtag-term-out");
  if (!pre) return;
  const nearBottom = pre.scrollHeight - pre.scrollTop - pre.clientHeight < 48;
  pre.textContent = ui.jtagTerm.text || (ui.jtagTerm.connected ? "（已连接，等待板端输出…）" : "（未连接 JTAG Console）");
  if (nearBottom) {
    pre.scrollTop = pre.scrollHeight;
  }
}

function scheduleJtagPoll() {
  stopJtagPoll();
  if (!ui.jtagTerm.connected || document.hidden || ui.unifiedMode !== "board") return;
  ui.jtagTerm.pollTimer = setTimeout(async () => {
    ui.jtagTerm.pollTimer = null;
    if (!ui.jtagTerm.connected || document.hidden) return;
    try {
      const res = await callVitisAction("jtag_console", {
        op: "read",
        session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
        since_seq: ui.jtagTerm.seq,
      });
      if (typeof res?.connected === "boolean" && !res.connected) {
        ui.jtagTerm.connected = false;
        ui.jtagTerm.port = null;
        renderUnifiedActivePane();
        return;
      }
      if (typeof res?.seq === "number") ui.jtagTerm.seq = res.seq;
      if (res?.text) {
        ui.jtagTerm.text += res.text;
        if (ui.jtagTerm.text.length > 65536) {
          ui.jtagTerm.text = ui.jtagTerm.text.slice(-65536);
        }
        updateJtagTermDom();
      }
    } catch (err) {
      ui.jtagTerm.error = err?.message || String(err);
    }
    scheduleJtagPoll();
  }, 500);
}

async function handleJtagOpen() {
  ui.jtagTerm.busy = true;
  ui.jtagTerm.error = "";
  renderUnifiedActivePane();
  try {
    const res = await callVitisAction("jtag_console", {
      op: "open",
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
      host: String(ui.boardHwHost || "127.0.0.1").trim() || "127.0.0.1",
      port: Number(ui.boardHwPort || 3121) || 3121,
    });
    ui.jtagTerm.connected = true;
    ui.jtagTerm.port = res?.port || null;
    ui.jtagTerm.seq = 0;
    showToast(`JTAG Console 已连接（socket ${res?.port ?? "?"}）`, "success");
    renderUnifiedActivePane();
    scheduleJtagPoll();
  } catch (err) {
    ui.jtagTerm.error = err?.message || String(err);
    showToast(`连接 JTAG Console 失败: ${ui.jtagTerm.error}`, "error");
    renderUnifiedActivePane();
  } finally {
    ui.jtagTerm.busy = false;
  }
}

async function handleJtagClose() {
  stopJtagPoll();
  try {
    await callVitisAction("jtag_console", {
      op: "close",
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
    });
  } catch {
    // Ignore close errors when already disconnected
  }
  ui.jtagTerm.connected = false;
  ui.jtagTerm.port = null;
  showToast("JTAG Console 已断开", "info");
  renderUnifiedActivePane();
}

async function handleJtagSend() {
  const input = byId("jtag-term-input");
  const text = input ? input.value : ui.jtagTerm.draft;
  if (!ui.jtagTerm.connected) {
    showToast("请先连接 JTAG Console", "error");
    return;
  }
  try {
    await callVitisAction("jtag_console", {
      op: "send",
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
      text: String(text ?? ""),
      append_newline: true,
    });
    ui.jtagTerm.draft = "";
    if (input) input.value = "";
  } catch (err) {
    showToast(`发送失败: ${err?.message || String(err)}`, "error");
  }
}

function handleJtagExport() {
  const blob = new Blob([ui.jtagTerm.text || ""], { type: "text/plain;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `jtag_console_${new Date().toISOString().replace(/[:.]/g, "-")}.log`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

function setUnifiedMode(mode) {
  const next = ["vivado", "vitis", "board"].includes(mode) ? mode : "vivado";
  if (next !== "vivado" && ui.transportMode !== "http") {
    showToast("请在独立 Local Web 控制台中使用统一 Vitis / Board 模式", "info");
    return;
  }
  ui.unifiedMode = next;
  const vivadoMain = byId("workspace-main");
  const vitisPane = byId("vitis-workspace-pane");
  const boardPane = byId("board-workspace-pane");
  if (vivadoMain) vivadoMain.hidden = next !== "vivado";
  if (vitisPane) vitisPane.hidden = next !== "vitis";
  if (boardPane) boardPane.hidden = next !== "board";
  for (const btn of document.querySelectorAll(".unified-mode-btn")) {
    const active = btn.dataset.unifiedMode === next;
    btn.classList.toggle("active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  }
  if (next === "vivado") {
    stopJtagPoll();
    stopVioAutoPoll();
    return;
  }
  const hasFreshCache = Boolean(ui.vitisState) && Date.now() - ui.vitisStateLoadedAt < 5000;
  if (next === "board" && !ui.pinnedBundlesLoaded) {
    void loadPinnedBundles({ silent: true, render: true });
  }
  renderUnifiedActivePane();
  if (next === "board" && ui.jtagTerm.connected) {
    scheduleJtagPoll();
  } else {
    stopJtagPoll();
  }
  if (next === "board" && ui.hwProbes.vioAutoPoll) {
    startVioAutoPoll();
  } else {
    stopVioAutoPoll();
  }
  if (hasFreshCache) {
    return;
  }
  void Promise.all([
    loadUnifiedTargets({ silent: true, render: false }),
    loadVitisState({ silent: Boolean(ui.vitisState), render: false }),
  ]).then(() => {
    if (ui.unifiedMode === next) renderUnifiedActivePane();
  });
}

async function handleJtagProbeTargets() {
  ui.vitisDbg.busy = "probe";
  ui.vitisDbg.error = "";
  renderBoardPane();
  try {
    const res = await callVitisAction("jtag_probe_targets", {
      host: String(ui.boardHwHost || "127.0.0.1").trim() || "127.0.0.1",
      port: Number(ui.boardHwPort || 3121) || 3121,
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
    });
    const rawT = res?.targets;
    ui.vitisDbg.targetsList = Array.isArray(rawT) ? rawT : [];
    ui.vitisDbg.targetsRaw =
      typeof res?.targets_raw === "string"
        ? res.targets_raw
        : typeof rawT === "string"
          ? rawT
          : "";
    showToast(
      res?.message || `已扫描到 ${ui.vitisDbg.targetsList.length} 个 JTAG 目标`,
      "success"
    );
  } catch (err) {
    ui.vitisDbg.error = err?.message || String(err);
    showToast(`扫描 JTAG 失败: ${ui.vitisDbg.error}`, "error");
  } finally {
    ui.vitisDbg.busy = "";
    renderBoardPane();
  }
}

const JTAG_CTRL_LABELS = {
  stop: "暂停核",
  resume: "继续运行",
  reset_proc: "复位核",
  reset_sys: "系统复位",
  state: "核状态 / PC",
  registers: "CPU 寄存器",
};

async function handleJtagTargetCtrl(op) {
  const opLabel = JTAG_CTRL_LABELS[op] || op;
  ui.vitisDbg.busy = op;
  ui.vitisDbg.error = "";
  renderBoardPane();
  try {
    const res = await callVitisAction("jtag_target_control", {
      op,
      processor_filter: String(ui.vitisDbg.processorFilter || "").trim(),
      host: String(ui.boardHwHost || "127.0.0.1").trim() || "127.0.0.1",
      port: Number(ui.boardHwPort || 3121) || 3121,
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
    });
    ui.vitisDbg.ctrlOutput = String(res?.output || `（已完成：${opLabel}）`);
    showToast(`已完成：${opLabel}`, "success");
  } catch (err) {
    ui.vitisDbg.error = err?.message || String(err);
    showToast(`${opLabel}失败: ${ui.vitisDbg.error}`, "error");
  } finally {
    ui.vitisDbg.busy = "";
    renderBoardPane();
  }
}

async function handleJtagMemory(op) {
  const addr = String(ui.vitisDbg.memAddr || "").trim();
  if (!addr) {
    ui.vitisDbg.error = "请先填写起始地址（十六进制，例如 0x40000000）。";
    showToast(ui.vitisDbg.error, "error");
    renderBoardPane();
    return;
  }
  const writeVal = String(ui.vitisDbg.memValue || "").trim();
  if (op === "write" && !writeVal) {
    ui.vitisDbg.error = "请先填写要写入的十六进制数值（例如 0x00000001）。";
    showToast(ui.vitisDbg.error, "error");
    renderBoardPane();
    return;
  }
  ui.vitisDbg.busy = `mem_${op}`;
  ui.vitisDbg.error = "";
  renderBoardPane();
  try {
    const payload = {
      op,
      address: addr,
      count: Math.max(1, Math.min(Number(ui.vitisDbg.memCount || 4) || 4, 256)),
      force: true,
      non_intrusive: Boolean(ui.vitisDbg.memNonIntrusive),
      processor_filter: String(ui.vitisDbg.processorFilter || "").trim(),
      host: String(ui.boardHwHost || "127.0.0.1").trim() || "127.0.0.1",
      port: Number(ui.boardHwPort || 3121) || 3121,
      session_id: String(ui.boardSessionId || "board-console").trim() || "board-console",
    };
    if (op === "write") payload.value = writeVal;
    const res = await callVitisAction("jtag_memory", payload);
    ui.vitisDbg.memOutput = String(res?.output || `（已完成内存${op === "write" ? "写入" : "读取"}）`);
    showToast(`内存${op === "write" ? "写入" : "读取"}完成`, "success");
  } catch (err) {
    ui.vitisDbg.error = err?.message || String(err);
    showToast(`内存操作失败: ${ui.vitisDbg.error}`, "error");
  } finally {
    ui.vitisDbg.busy = "";
    renderBoardPane();
  }
}

let _vioPollTimer = null;
function stopVioAutoPoll() {
  if (_vioPollTimer) {
    clearInterval(_vioPollTimer);
    _vioPollTimer = null;
  }
}
function startVioAutoPoll() {
  stopVioAutoPoll();
  _vioPollTimer = setInterval(() => {
    if (
      ui.unifiedMode !== "board" ||
      !ui.hwProbes.vioAutoPoll ||
      ui.hwProbes.busy ||
      isBoardActionLocked() ||
      !ui.hwProbes.vios.length
    ) {
      return;
    }
    void handleHwProbes("vio_read", {}, { silent: true });
  }, 1500);
}

function setWaveformData(wf) {
  ui.hwProbes.waveform = wf || null;
  if (wf && wf.total_samples > 0) {
    const n = wf.total_samples;
    if (wf.trigger_sample !== null && wf.trigger_sample !== undefined && n > 64) {
      const half = Math.max(16, Math.min(64, Math.floor(n / 4)));
      ui.hwProbes.viewStart = Math.max(0, wf.trigger_sample - half);
      ui.hwProbes.viewEnd = Math.min(n - 1, ui.hwProbes.viewStart + half * 2);
      ui.hwProbes.cursorA = wf.trigger_sample;
    } else {
      ui.hwProbes.viewStart = 0;
      ui.hwProbes.viewEnd = Math.max(1, n - 1);
      ui.hwProbes.cursorA = wf.trigger_sample ?? 0;
    }
    ui.hwProbes.cursorB = null;
  }
}

async function handleHwProbes(op, extra = {}, { silent = false } = {}) {
  if (!silent) {
    ui.hwProbes.busy = op;
    ui.hwProbes.error = "";
    renderBoardPane();
  }
  try {
    const payload = {
      op,
      host: String(ui.boardHwHost || "127.0.0.1").trim() || "127.0.0.1",
      port: Number(ui.boardHwPort || 3121) || 3121,
      ...extra,
    };
    const ltxOv = String(ui.hwProbes.ltxOverride || "").trim();
    if (ltxOv) payload.ltx_path = ltxOv;
    else if (ui.bundle?.bundle_dir) payload.bundle_dir = ui.bundle.bundle_dir;
    const res = await callVitisAction("hw_probes", payload);
    if (typeof res?.hw_manager_alive === "boolean") {
      ui.hwProbes.hwManagerAlive = res.hw_manager_alive;
    }
    if (op === "close") {
      ui.hwProbes.hwManagerAlive = false;
      stopVioAutoPoll();
      ui.hwProbes.vioAutoPoll = false;
      if (!silent) showToast("已释放常驻 vivado_lab 会话", "info");
    } else if (op === "ila_capture" || op === "load_waveform" || op === "latest_capture") {
      ui.hwProbes.captureResult = res;
      if (res?.waveform) setWaveformData(res.waveform);
      if (!silent) {
        const who = res?.client && res.client !== "Console" ? `[${res.client}] ` : "";
        showToast(`${who}已加载波形（${res?.summary?.total_samples || 0} 采样点）`, "success");
      }
    } else {
      ui.hwProbes.devices = Array.isArray(res?.devices) ? res.devices : [];
      ui.hwProbes.vios = Array.isArray(res?.vios) ? res.vios : [];
      ui.hwProbes.ilas = Array.isArray(res?.ilas) ? res.ilas : [];
      if (!ui.hwProbes.selectedIla && ui.hwProbes.ilas.length) {
        ui.hwProbes.selectedIla = ui.hwProbes.ilas[0].name || "";
      }
      if (!silent) {
        showToast(
          op === "vio_write"
            ? "VIO 已写入并回读"
            : `已扫描 ${ui.hwProbes.vios.length} 个 VIO / ${ui.hwProbes.ilas.length} 个 ILA`,
          "success"
        );
      }
    }
  } catch (err) {
    ui.hwProbes.error = err?.message || String(err);
    if (!silent) showToast(`硬件探针操作失败: ${ui.hwProbes.error}`, "error");
  } finally {
    if (!silent) ui.hwProbes.busy = "";
    renderBoardPane();
  }
}

const RADIX_ORDER = ["HEX", "DEC", "SINT", "BIN", "ANA"];
function parseWaveInt(rawVal, width) {
  const s = String(rawVal || "").trim();
  if (!s || /[xzXZ]/.test(s)) return null;
  try {
    if (width <= 1) return s === "1" ? 1n : 0n;
    if (/^[01]+$/.test(s) && s.length > 4 && width === s.length) {
      return BigInt(`0b${s}`);
    }
    return BigInt(`0x${s.replace(/^0x/i, "")}`);
  } catch {
    return null;
  }
}
function formatWaveVal(rawVal, width, radix) {
  const s = String(rawVal ?? "").trim();
  if (!s) return "—";
  if (/[xzXZ]/.test(s)) return s.toUpperCase();
  if (radix === "BIN") {
    const n = parseWaveInt(s, width);
    return n !== null ? n.toString(2).padStart(Math.min(width, 16), "0") : s;
  }
  if (radix === "DEC" || radix === "ANA") {
    const n = parseWaveInt(s, width);
    return n !== null ? n.toString(10) : s;
  }
  if (radix === "SINT") {
    const n = parseWaveInt(s, width);
    if (n === null) return s;
    const bw = BigInt(Math.max(1, Math.min(width, 64)));
    const signBit = 1n << (bw - 1n);
    const signed = n >= signBit ? n - (1n << bw) : n;
    return signed.toString(10);
  }
  return width > 1 ? `0x${s.replace(/^0x/i, "").toUpperCase()}` : s;
}
function valueAtSample(changes, sampleIdx) {
  if (!Array.isArray(changes) || !changes.length) return "";
  let lo = 0;
  let hi = changes.length - 1;
  let ans = 0;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (Number(changes[mid][0]) <= sampleIdx) {
      ans = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return String(changes[ans][1] ?? "");
}

function getFilteredWaveSignals() {
  const wf = ui.hwProbes.waveform;
  if (!wf || !Array.isArray(wf.signals)) return [];
  const q = String(ui.hwProbes.waveFilter || "").trim().toLowerCase();
  if (!q) return wf.signals;
  return wf.signals.filter((s) => String(s.name || "").toLowerCase().includes(q));
}

function drawIlaCanvas() {
  const canvas = byId("u-ila-canvas");
  if (!canvas) return;
  const wf = ui.hwProbes.waveform;
  const sigs = getFilteredWaveSignals();
  if (!wf || !sigs.length || !wf.total_samples) return;

  const styles = getComputedStyle(document.documentElement);
  const cv = (k, fb) => styles.getPropertyValue(k).trim() || fb;
  const colBg = cv("--log", "#19191B");
  const colLabelBg = cv("--sidebar", "#252527");
  const colGrid = cv("--hairline", "rgba(255,255,255,0.08)");
  const colText = cv("--label", "#EBEBF5");
  const colMuted = cv("--label-3", "rgba(235,235,245,0.58)");
  const colBit = cv("--green", "#30D158");
  const colBus = cv("--rx", "#64D2FF");
  const colTrig = cv("--red", "#FF453A");
  const colCurA = cv("--accent", "#54A8FF");
  const colCurB = cv("--tx", "#FF9F0A");

  const LABEL_W = 220;
  const RULER_H = 26;
  const ROW_H = 38;
  const width = Math.max(480, Math.floor(canvas.clientWidth || canvas.parentElement?.clientWidth || 720));
  const height = RULER_H + sigs.length * ROW_H + 8;
  const dpr = Math.max(1, window.devicePixelRatio || 1);
  if (canvas.width !== Math.floor(width * dpr) || canvas.height !== Math.floor(height * dpr)) {
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
  }
  canvas.style.height = `${height}px`;
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

  const waveW = Math.max(120, width - LABEL_W);
  const nTot = Math.max(1, wf.total_samples);
  const vStart = Math.max(0, Math.min(nTot - 1, Number(ui.hwProbes.viewStart) || 0));
  const vEnd = Math.max(vStart + 1, Math.min(nTot, Number(ui.hwProbes.viewEnd) || nTot - 1) + 0.0001);
  const span = Math.max(1, vEnd - vStart);
  const xOf = (idx) => LABEL_W + ((idx - vStart) / span) * waveW;

  ctx.fillStyle = colBg;
  ctx.fillRect(0, 0, width, height);
  ctx.fillStyle = colLabelBg;
  ctx.fillRect(0, 0, LABEL_W, height);

  // Ruler
  ctx.strokeStyle = colGrid;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(0, RULER_H);
  ctx.lineTo(width, RULER_H);
  ctx.stroke();

  const targetTicks = Math.max(4, Math.min(12, Math.floor(waveW / 75)));
  const rawStep = span / targetTicks;
  const pow = Math.pow(10, Math.floor(Math.log10(Math.max(1, rawStep))));
  const step = [1, 2, 5, 10].map((m) => m * pow).find((s) => s >= rawStep) || Math.ceil(rawStep);
  ctx.font = '10.5px "JetBrains Mono Variable", Consolas, monospace';
  ctx.fillStyle = colMuted;
  for (let t = Math.ceil(vStart / step) * step; t <= vEnd; t += step) {
    const x = Math.round(xOf(t)) + 0.5;
    if (x < LABEL_W || x > width) continue;
    ctx.strokeStyle = colGrid;
    ctx.beginPath();
    ctx.moveTo(x, RULER_H - 6);
    ctx.lineTo(x, height);
    ctx.stroke();
    ctx.fillText(String(t), x + 3, 17);
  }
  ctx.fillStyle = colMuted;
  ctx.fillText("信号 / 游标值", 10, 17);

  const curIdx = ui.hwProbes.hoverSample ?? ui.hwProbes.cursorA ?? wf.trigger_sample ?? 0;
  canvas._radixHits = [];
  canvas._waveMeta = { LABEL_W, waveW, vStart, span, nTot };

  sigs.forEach((sig, rowIdx) => {
    const yTop = RULER_H + rowIdx * ROW_H;
    const yMid = yTop + ROW_H / 2;
    const yHigh = yTop + 9;
    const yLow = yTop + ROW_H - 9;
    const radix = ui.hwProbes.radixBySig[sig.name] || (sig.is_bus ? sig.radix || "HEX" : "BIN");
    const chs = Array.isArray(sig.changes) ? sig.changes : [];

    // Row divider
    ctx.strokeStyle = colGrid;
    ctx.beginPath();
    ctx.moveTo(0, yTop + ROW_H);
    ctx.lineTo(width, yTop + ROW_H);
    ctx.stroke();

    // Label column
    const shortName = String(sig.name || "").split("/").pop();
    ctx.font = '11px "JetBrains Mono Variable", Consolas, monospace';
    ctx.fillStyle = colText;
    ctx.fillText(shortName.length > 22 ? `…${shortName.slice(-21)}` : shortName, 8, yTop + 15);
    const valStr = formatWaveVal(valueAtSample(chs, curIdx), sig.width || 1, radix);
    ctx.fillStyle = colMuted;
    ctx.font = '10px "JetBrains Mono Variable", Consolas, monospace';
    ctx.fillText(valStr.length > 22 ? `${valStr.slice(0, 21)}…` : valStr, 8, yTop + 30);

    // Clickable radix pill
    const pillW = 34;
    const pillH = 16;
    const pillX = LABEL_W - pillW - 6;
    const pillY = yTop + 11;
    ctx.fillStyle = "rgba(128,128,128,0.18)";
    ctx.fillRect(pillX, pillY, pillW, pillH);
    ctx.strokeStyle = colGrid;
    ctx.strokeRect(pillX + 0.5, pillY + 0.5, pillW - 1, pillH - 1);
    ctx.fillStyle = sig.is_bus ? colBus : colMuted;
    ctx.font = '9.5px "JetBrains Mono Variable", Consolas, monospace';
    ctx.fillText(radix === "SINT" ? "INT" : radix, pillX + 5, pillY + 11);
    canvas._radixHits.push({ x: pillX, y: pillY, w: pillW, h: pillH, name: sig.name, isBus: sig.is_bus });

    // Clip to wave area
    ctx.save();
    ctx.beginPath();
    ctx.rect(LABEL_W, yTop, waveW, ROW_H);
    ctx.clip();

    if (radix === "ANA" && sig.is_bus) {
      let minV = Infinity;
      let maxV = -Infinity;
      for (const [, rv] of chs) {
        const bv = parseWaveInt(rv, sig.width || 1);
        if (bv !== null) {
          const fv = Number(bv);
          if (fv < minV) minV = fv;
          if (fv > maxV) maxV = fv;
        }
      }
      const range = maxV > minV ? maxV - minV : 1;
      ctx.strokeStyle = colBus;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < chs.length; i++) {
        const t0 = Number(chs[i][0]);
        const t1 = i + 1 < chs.length ? Number(chs[i + 1][0]) : nTot;
        const bv = parseWaveInt(chs[i][1], sig.width || 1);
        if (bv === null) continue;
        const py = yLow - ((Number(bv) - minV) / range) * (yLow - yHigh);
        const px0 = xOf(t0);
        const px1 = xOf(t1);
        if (!started) {
          ctx.moveTo(px0, py);
          started = true;
        } else {
          ctx.lineTo(px0, py);
        }
        ctx.lineTo(px1, py);
      }
      ctx.stroke();
    } else if (!sig.is_bus) {
      ctx.lineWidth = 1.7;
      for (let i = 0; i < chs.length; i++) {
        const t0 = Number(chs[i][0]);
        const t1 = i + 1 < chs.length ? Number(chs[i + 1][0]) : nTot;
        const v = String(chs[i][1] || "0").toUpperCase();
        const px0 = xOf(t0);
        const px1 = xOf(t1);
        if (px1 < LABEL_W || px0 > width) continue;
        const isXz = v !== "0" && v !== "1";
        ctx.strokeStyle = isXz ? colTrig : colBit;
        const py = v === "1" ? yHigh : isXz ? yMid : yLow;
        if (i > 0) {
          const prevV = String(chs[i - 1][1] || "0").toUpperCase();
          const prevY = prevV === "1" ? yHigh : prevV !== "0" ? yMid : yLow;
          ctx.beginPath();
          ctx.moveTo(px0, prevY);
          ctx.lineTo(px0, py);
          ctx.stroke();
        }
        ctx.beginPath();
        ctx.moveTo(Math.max(LABEL_W, px0), py);
        ctx.lineTo(Math.min(width, px1), py);
        ctx.stroke();
      }
    } else {
      ctx.lineWidth = 1.25;
      ctx.font = '10.5px "JetBrains Mono Variable", Consolas, monospace';
      for (let i = 0; i < chs.length; i++) {
        const t0 = Number(chs[i][0]);
        const t1 = i + 1 < chs.length ? Number(chs[i + 1][0]) : nTot;
        const px0 = xOf(t0);
        const px1 = xOf(t1);
        if (px1 < LABEL_W || px0 > width) continue;
        const segW = px1 - px0;
        const slant = Math.min(4, segW / 4);
        ctx.strokeStyle = /[xzXZ]/.test(String(chs[i][1])) ? colTrig : colBus;
        ctx.beginPath();
        ctx.moveTo(px0, yMid);
        ctx.lineTo(px0 + slant, yHigh);
        ctx.lineTo(Math.max(px0 + slant, px1 - slant), yHigh);
        ctx.lineTo(px1, yMid);
        ctx.lineTo(Math.max(px0 + slant, px1 - slant), yLow);
        ctx.lineTo(px0 + slant, yLow);
        ctx.closePath();
        ctx.stroke();
        if (segW >= 34) {
          const txt = formatWaveVal(chs[i][1], sig.width || 8, radix);
          const clipped = txt.length * 6.5 > segW - 10 ? txt.slice(0, Math.max(1, Math.floor((segW - 12) / 6.5))) : txt;
          ctx.fillStyle = colText;
          ctx.fillText(clipped, Math.max(LABEL_W + 4, px0 + 6), yMid + 3.5);
        }
      }
    }
    ctx.restore();
  });

  // Trigger marker
  if (wf.trigger_sample !== null && wf.trigger_sample !== undefined) {
    const tx = Math.round(xOf(wf.trigger_sample)) + 0.5;
    if (tx >= LABEL_W && tx <= width) {
      ctx.save();
      ctx.strokeStyle = colTrig;
      ctx.setLineDash([4, 3]);
      ctx.lineWidth = 1.4;
      ctx.beginPath();
      ctx.moveTo(tx, RULER_H);
      ctx.lineTo(tx, height);
      ctx.stroke();
      ctx.fillStyle = colTrig;
      ctx.font = 'bold 10.5px sans-serif';
      ctx.fillText("★T", tx + 2, 13);
      ctx.restore();
    }
  }

  // Cursors A & B & Hover
  const drawCursor = (sample, color, tag) => {
    if (sample === null || sample === undefined) return;
    const cx = Math.round(xOf(sample)) + 0.5;
    if (cx < LABEL_W || cx > width) return;
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.5;
    ctx.beginPath();
    ctx.moveTo(cx, RULER_H);
    ctx.lineTo(cx, height);
    ctx.stroke();
    ctx.fillStyle = color;
    ctx.fillRect(cx - 6, 2, 12, 12);
    ctx.fillStyle = "#111";
    ctx.font = 'bold 9px monospace';
    ctx.fillText(tag, cx - 3, 11);
  };
  drawCursor(ui.hwProbes.cursorA, colCurA, "A");
  drawCursor(ui.hwProbes.cursorB, colCurB, "B");
  if (ui.hwProbes.hoverSample !== null && ui.hwProbes.hoverSample !== undefined) {
    const hx = Math.round(xOf(ui.hwProbes.hoverSample)) + 0.5;
    if (hx >= LABEL_W && hx <= width) {
      ctx.strokeStyle = "rgba(255,255,255,0.22)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(hx, RULER_H);
      ctx.lineTo(hx, height);
      ctx.stroke();
    }
  }
}

function bindIlaCanvasEvents() {
  const canvas = byId("u-ila-canvas");
  if (!canvas || canvas.__ilaBound) return;
  canvas.__ilaBound = true;
  let dragging = false;
  let dragStartX = 0;
  let dragMoved = false;
  let origStart = 0;
  let origEnd = 0;

  canvas.addEventListener("wheel", (ev) => {
    const meta = canvas._waveMeta;
    if (!meta || ev.offsetX < meta.LABEL_W) return;
    ev.preventDefault();
    const frac = Math.max(0, Math.min(1, (ev.offsetX - meta.LABEL_W) / meta.waveW));
    const anchor = meta.vStart + frac * meta.span;
    const factor = ev.deltaY < 0 ? 0.72 : 1.38;
    const nextSpan = Math.max(8, Math.min(meta.nTot, meta.span * factor));
    ui.hwProbes.viewStart = Math.max(0, Math.min(meta.nTot - nextSpan, anchor - frac * nextSpan));
    ui.hwProbes.viewEnd = Math.min(meta.nTot - 1, ui.hwProbes.viewStart + nextSpan);
    drawIlaCanvas();
  }, { passive: false });

  canvas.addEventListener("pointerdown", (ev) => {
    const meta = canvas._waveMeta;
    if (!meta || ev.button !== 0) return;
    dragging = true;
    dragStartX = ev.offsetX;
    dragMoved = false;
    origStart = Number(ui.hwProbes.viewStart) || 0;
    origEnd = Number(ui.hwProbes.viewEnd) || meta.nTot - 1;
  });

  canvas.addEventListener("pointermove", (ev) => {
    const meta = canvas._waveMeta;
    if (!meta) return;
    if (dragging && ev.offsetX >= meta.LABEL_W) {
      const dx = ev.offsetX - dragStartX;
      if (Math.abs(dx) > 4) {
        dragMoved = true;
        const deltaS = (dx / meta.waveW) * (origEnd - origStart);
        const span = Math.max(8, origEnd - origStart);
        ui.hwProbes.viewStart = Math.max(0, Math.min(meta.nTot - span, origStart - deltaS));
        ui.hwProbes.viewEnd = Math.min(meta.nTot - 1, ui.hwProbes.viewStart + span);
        drawIlaCanvas();
        return;
      }
    }
    if (ev.offsetX >= meta.LABEL_W) {
      const s = Math.max(0, Math.min(meta.nTot - 1, Math.round(meta.vStart + ((ev.offsetX - meta.LABEL_W) / meta.waveW) * meta.span)));
      ui.hwProbes.hoverSample = s;
      drawIlaCanvas();
    }
  });

  const endDrag = (ev) => {
    if (!dragging) return;
    dragging = false;
    const meta = canvas._waveMeta;
    if (dragMoved || !meta) return;
    const hit = (canvas._radixHits || []).find(
      (h) => ev.offsetX >= h.x && ev.offsetX <= h.x + h.w && ev.offsetY >= h.y && ev.offsetY <= h.y + h.h
    );
    if (hit) {
      const cur = ui.hwProbes.radixBySig[hit.name] || (hit.isBus ? "HEX" : "BIN");
      const idx = RADIX_ORDER.indexOf(cur);
      ui.hwProbes.radixBySig[hit.name] = RADIX_ORDER[(idx + 1) % RADIX_ORDER.length];
      drawIlaCanvas();
      return;
    }
    if (ev.offsetX >= meta.LABEL_W) {
      const s = Math.max(0, Math.min(meta.nTot - 1, Math.round(meta.vStart + ((ev.offsetX - meta.LABEL_W) / meta.waveW) * meta.span)));
      if (ev.shiftKey) ui.hwProbes.cursorB = s;
      else ui.hwProbes.cursorA = s;
      renderBoardPane();
    }
  };
  canvas.addEventListener("pointerup", endDrag);
  canvas.addEventListener("pointerleave", () => {
    dragging = false;
    if (ui.hwProbes.hoverSample !== null) {
      ui.hwProbes.hoverSample = null;
      drawIlaCanvas();
    }
  });
}

function setPaneHtmlIfChanged(host, html) {
  if (!host || host.__lastHtml === html) return false;
  const detailsEl = host.querySelector(".u-notes-details");
  if (detailsEl) {
    ui.notesExpanded = Boolean(detailsEl.open);
  }
  const vDbgDet = host.querySelector("#u-vitis-dbg-det");
  if (vDbgDet) ui.vitisDbgOpen = Boolean(vDbgDet.open);
  const connDet = host.querySelector("#u-conn-det");
  if (connDet) ui.connDetailsOpen = Boolean(connDet.open);
  const prevScroll = host.scrollTop;
  host.__lastHtml = html;
  host.innerHTML = html;
  host.scrollTop = prevScroll;
  return true;
}

function renderUnifiedActivePane() {
  if (ui.unifiedMode === "vitis") renderVitisPane();
  else if (ui.unifiedMode === "board") renderBoardPane();
}

function renderTargetStatusStrip() {
  const active = getActiveUnifiedTarget();
  const health = ui.unifiedTargets.active_health || {};
  const online = Boolean(health.online);
  const modeBadge = active.mode === "field_edge" ? "UU 边端" : "本机直连";
  const fieldBadge = health.field_mode ? '<span class="u-badge" data-tone="accent">Field Agent</span>' : "";
  const startBtn =
    !online && active.id === "local"
      ? `<button type="button" class="btn primary" data-u-act="ensure-local" ${ui.vitisBusyAction === "ensure_local" ? "disabled" : ""}>${ui.vitisBusyAction === "ensure_local" ? "启动中…" : "启动本机 Vitis 后端"}</button>`
      : "";
  return `
    <div class="u-row u-between">
      <div class="u-row-tight">
        <span class="u-dot" data-online="${online ? "true" : "false"}"></span>
        <strong>${escapeHtml(active.label)}</strong>
        <span class="u-badge" data-tone="${online ? "ok" : "fail"}">${online ? "在线" : "离线"}</span>
        <span class="u-badge">${escapeHtml(modeBadge)}</span>
        ${fieldBadge}
        ${active.url ? `<span class="u-sub mono">${escapeHtml(active.url)}</span>` : ""}
      </div>
      <div class="u-row-tight">
        ${startBtn}
        <button type="button" class="btn" data-u-act="refresh-vitis">${ui.vitisLoading ? "刷新中…" : "刷新状态"}</button>
      </div>
    </div>
  `;
}

function renderVitisPane() {
  const host = byId("vitis-workspace-pane");
  if (!host) return;
  const st = ui.vitisState;
  const online = Boolean(st) && !ui.vitisError;
  if (!online) {
    const active = getActiveUnifiedTarget();
    const tip =
      active.id === "local"
        ? "当前未检测到本机 Vitis 后端（127.0.0.1:18766）。点击上方「启动本机 Vitis 后端」即可在后台自动拉起，无需另开窗口。"
        : "无法连接所选 UU 边端服务。请确认出差笔记本已运行 `otter-vitis field-agent --port 18766 --token auto`，且 UU 远程已配置端口映射。";
    host.innerHTML = `
      <section class="u-card">
        <div class="u-card-head"><span class="u-card-title">Vitis 固件工作区</span></div>
        ${renderTargetStatusStrip()}
        <div class="u-banner" data-tone="${ui.vitisError ? "fail" : ""}">${escapeHtml(ui.vitisError || "等待连接 Vitis 后端")}</div>
        <div class="u-muted">${escapeHtml(tip)}</div>
      </section>
    `;
    return;
  }

  const installs = Array.isArray(st.installations) ? st.installations : [];
  const workspaces = Array.isArray(st.workspaces) ? st.workspaces : [];
  const jobs = Array.isArray(st.jobs) ? st.jobs : [];
  const sessions = Array.isArray(st.debug_sessions) ? st.debug_sessions : [];

  const installRows = installs.length
    ? installs
        .map((it) => {
          const isLab = it.api_style === "vivado_lab_xsdb";
          return `
            <tr>
              <td class="mono-cell">${escapeHtml(it.version || "—")}</td>
              <td><span class="u-badge" data-tone="${isLab ? "accent" : "ok"}">${escapeHtml(it.api_style || "—")}</span></td>
              <td class="mono-cell">${escapeHtml(it.root || "—")}</td>
            </tr>
          `;
        })
        .join("")
    : `<tr><td colspan="3" class="u-sub">未发现 Vitis / Vivado Lab 安装</td></tr>`;

  const wsHtml = workspaces.length
    ? workspaces
        .map((ws) => {
          const comps = Array.isArray(ws.components) ? ws.components : [];
          const compRows = comps.length
            ? comps
                .map((c) => {
                  const busyKey = `${ws.workspace}:${c.name}`;
                  const isBusy = ui.vitisBusyAction.endsWith(busyKey);
                  return `
                    <div class="u-comp-row">
                      <div class="u-row-tight">
                        <strong>${escapeHtml(c.name || "—")}</strong>
                        <span class="u-badge">${escapeHtml(c.type || "component")}</span>
                        ${c.platform ? `<span class="u-sub">${escapeHtml(c.platform)}</span>` : ""}
                      </div>
                      <div class="u-row-tight">
                        <button type="button" class="btn primary" data-u-act="vitis-build" data-ws="${escapeHtml(ws.workspace || "")}" data-comp="${escapeHtml(c.name || "")}" data-type="${escapeHtml(c.type || "application")}" data-ver="${escapeHtml(ws.preferred_version || "")}" ${isBusy ? "disabled" : ""}>Build</button>
                        <button type="button" class="btn" data-u-act="vitis-clean" data-ws="${escapeHtml(ws.workspace || "")}" data-comp="${escapeHtml(c.name || "")}" data-type="${escapeHtml(c.type || "application")}" data-ver="${escapeHtml(ws.preferred_version || "")}" ${isBusy ? "disabled" : ""}>Clean</button>
                      </div>
                    </div>
                  `;
                })
                .join("")
            : `<div class="u-sub">无组件记录</div>`;
          return `
            <div class="u-ws-item">
              <div class="u-card-head">
                <div class="u-row-tight">
                  <strong>${escapeHtml(ws.label || basename(ws.workspace || ""))}</strong>
                  <span class="u-badge">${escapeHtml(ws.style || "unknown")}</span>
                  ${ws.preferred_version ? `<span class="u-badge" data-tone="accent">${escapeHtml(ws.preferred_version)}</span>` : ""}
                </div>
                <span class="u-sub mono">${escapeHtml(ws.workspace || "")}</span>
              </div>
              ${compRows}
            </div>
          `;
        })
        .join("")
    : `<div class="u-empty">暂无已固定或近期使用的 Vitis 工作区</div>`;

  const jobRows = jobs.length
    ? jobs
        .slice(0, 12)
        .map((j) => {
          const jState = String(j.state || "").toUpperCase();
          const tone = jState === "PASSED" || jState === "COMPLETED" ? "ok" : jState === "RUNNING" ? "accent" : jState.includes("FAIL") ? "fail" : "";
          const cancelBtn =
            jState === "RUNNING"
              ? `<button type="button" class="btn" data-u-act="vitis-cancel" data-job="${escapeHtml(j.job_id || "")}">取消</button>`
              : "—";
          return `
            <tr>
              <td class="mono-cell">${escapeHtml(String(j.job_id || "").slice(0, 10))}</td>
              <td><span class="u-badge" data-tone="${tone}">${escapeHtml(jState || "—")}</span></td>
              <td>${escapeHtml(j.action || "—")}</td>
              <td class="mono-cell">${escapeHtml(j.component || "—")}</td>
              <td>${escapeHtml(j.progress?.phase || j.progress?.step || "—")}</td>
              <td>${cancelBtn}</td>
            </tr>
          `;
        })
        .join("")
    : `<tr><td colspan="6" class="u-sub">暂无编译任务</td></tr>`;

  const sessRows = sessions.length
    ? sessions
        .slice(0, 10)
        .map((s) => {
          const alive = s.liveness === "alive";
          return `
            <tr>
              <td class="mono-cell">${escapeHtml(s.session_id || "—")}</td>
              <td><span class="u-badge" data-tone="${alive ? "ok" : ""}">${escapeHtml(s.bringup_state || s.liveness || "—")}</span></td>
              <td>${escapeHtml(s.worker_kind || "—")}</td>
              <td>${escapeHtml(s.soc_family || "—")}</td>
              <td class="mono-cell">${s.connected_host ? escapeHtml(`${s.connected_host}:${s.connected_port || 3121}`) : "—"}</td>
            </tr>
          `;
        })
        .join("")
    : `<tr><td colspan="5" class="u-sub">暂无调试会话</td></tr>`;

  setPaneHtmlIfChanged(
    host,
    `
    <section class="u-card">
      <div class="u-card-head">
        <span class="u-card-title">Vitis 固件后端</span>
        <button type="button" class="btn" data-u-act="goto-board">前往 Board 部署与调试 →</button>
      </div>
      ${renderTargetStatusStrip()}
    </section>

    <section class="u-card">
      <div class="u-card-head"><span class="u-card-title">已发现工具链（含 Vivado Lab Edition）</span></div>
      <div class="u-table-wrap">
        <table class="u-table">
          <thead><tr><th>版本</th><th>后端类型</th><th>安装路径</th></tr></thead>
          <tbody>${installRows}</tbody>
        </table>
      </div>
    </section>

    <section class="u-card">
      <div class="u-card-head"><span class="u-card-title">工作区与固件组件</span></div>
      ${wsHtml}
    </section>

    <section class="u-card">
      <div class="u-card-head"><span class="u-card-title">构建任务（最近 12 条）</span></div>
      <div class="u-table-wrap">
        <table class="u-table">
          <thead><tr><th>ID</th><th>状态</th><th>操作</th><th>组件</th><th>阶段</th><th>操作</th></tr></thead>
          <tbody>${jobRows}</tbody>
        </table>
      </div>
    </section>

    <section class="u-card">
      <div class="u-card-head"><span class="u-card-title">调试会话</span></div>
      <div class="u-table-wrap">
        <table class="u-table">
          <thead><tr><th>Session</th><th>状态</th><th>Worker</th><th>SoC</th><th>hw_server</th></tr></thead>
          <tbody>${sessRows}</tbody>
        </table>
      </div>
    </section>
  `
  );
}

function renderBoardPane() {
  const host = byId("board-workspace-pane");
  if (!host) return;
  const targets = ui.unifiedTargets.targets || [];
  const active = getActiveUnifiedTarget();
  const isField = active.mode === "field_edge";
  const health = ui.unifiedTargets.active_health || {};
  const online = Boolean(health.online);
  const holders = getActiveBoardHolders();
  const hasHolders = holders.length > 0;
  const locked = hasHolders && !ui.boardTakeover;
  if (!hasHolders && ui.boardTakeover) ui.boardTakeover = false;

  const lockBanner = hasHolders
    ? `
      <div class="u-lock-banner" data-takeover="${ui.boardTakeover ? "true" : "false"}">
        <div class="u-lock-head">
          <div>
            <strong>${ui.boardTakeover ? "⚡ 已手动接管板卡" : `🔒 ${escapeHtml(holders[0].client)} 正在使用板卡`}</strong>
            <span class="u-sub"> · ${escapeHtml(holders.map((h) => `${h.client}(${h.target}${h.label ? ` · ${h.label}` : ""})`).join(" / "))}${ui.boardTakeover ? " — 操作完毕请交还围观" : " — 当前为安全围观模式（写入已锁定防打架）"}</span>
          </div>
          <button type="button" class="btn${ui.boardTakeover ? "" : " primary"}" data-u-act="toggle-takeover">${ui.boardTakeover ? "交还围观" : "接管板卡"}</button>
        </div>
        ${
          holders.flatMap((h) => h.recent_events || []).length
            ? `<div class="u-lock-events">${holders
                .flatMap((h) => (h.recent_events || []).map((e) => `<span class="u-lock-chip">${escapeHtml(h.client)}: ${escapeHtml(e.op || "")} ${escapeHtml(e.detail || "")}</span>`))
                .slice(-6)
                .join("")}</div>`
            : ""
        }
      </div>
    `
    : "";

  const targetOptions = targets
    .map(
      (t) =>
        `<option value="${escapeHtml(t.id)}" ${t.id === active.id ? "selected" : ""}>${escapeHtml(t.label)} [${t.mode === "field_edge" ? "UU 边端" : "本机"}]</option>`
    )
    .join("");

  const addFormHtml = ui.showAddTargetForm
    ? `
      <div class="u-add-form">
        <div class="u-grid-4">
          <div class="u-field">
            <label class="u-label" for="u-tgt-id">目标 ID</label>
            <input id="u-tgt-id" class="text-field mono" type="text" value="${escapeHtml(ui.newTargetDraft.id)}" placeholder="laptop-uu" />
          </div>
          <div class="u-field">
            <label class="u-label" for="u-tgt-label">显示名称</label>
            <input id="u-tgt-label" class="text-field" type="text" value="${escapeHtml(ui.newTargetDraft.label)}" placeholder="出差笔记本 (UU)" />
          </div>
          <div class="u-field">
            <label class="u-label" for="u-tgt-url">回环映射地址</label>
            <input id="u-tgt-url" class="text-field mono" type="text" value="${escapeHtml(ui.newTargetDraft.url)}" placeholder="127.0.0.1:18776" />
          </div>
          <div class="u-field">
            <label class="u-label" for="u-tgt-token">配对 Token</label>
            <input id="u-tgt-token" class="text-field mono" type="password" value="${escapeHtml(ui.newTargetDraft.token)}" placeholder="field-agent 打印的 token" />
          </div>
        </div>
        <div class="u-row">
          <button type="button" class="btn primary" data-u-act="save-target">保存并切换</button>
          <button type="button" class="btn" data-u-act="cancel-add-target">取消</button>
          <span class="u-sub">仅允许回环地址（127.0.0.1 / localhost），Token 仅本机保存且不回显。</span>
        </div>
      </div>
    `
    : "";

  const curDirKey = String(ui.bundle?.bundle_dir || ui.bundleDirInput || "").toLowerCase();
  const pinnedPills = (ui.pinnedBundles || [])
    .map((b) => {
      const isAct = String(b.bundle_dir || "").toLowerCase() === curDirKey;
      return `<span class="u-pin-chip" data-active="${isAct ? "true" : "false"}"><button type="button" class="u-pin-btn" data-u-act="pick-bundle" data-dir="${escapeHtml(b.bundle_dir)}" title="${escapeHtml(b.bundle_dir)}">${escapeHtml(b.label || basename(b.bundle_dir))}${b.exists === false ? " (缺失)" : ""}</button><button type="button" class="u-pin-x" data-u-act="unpin-bundle" data-dir="${escapeHtml(b.bundle_dir)}" title="移除收藏">×</button></span>`;
    })
    .join("");
  const sandboxPills = (ui.bundleList || [])
    .map(
      (b) =>
        `<button type="button" class="u-pill" data-u-act="pick-bundle" data-dir="${escapeHtml(b.bundle_dir || "")}" title="${escapeHtml(b.bundle_dir || "")}">${escapeHtml(b.name || basename(b.bundle_dir || ""))}</button>`
    )
    .join("");

  const arts = ui.bundle?.artifacts || {};
  const chFlags = ui.bundle ? getArtifactChangedFlags(ui.bundle) : null;
  const artDefs = [
    ["bitstream", "FPGA (.bit)", chFlags?.bitChanged],
    ["probes", "探针 (.ltx)", chFlags?.ltxChanged],
    ["elf", "程序 (.elf)", chFlags?.elfChanged],
    ["app_bin", "裸程序 (.bin)", chFlags?.binChanged],
    ["qspi_image", "QSPI 镜像", false],
  ];
  const artChips = ui.bundle
    ? `<div class="u-art-grid">${artDefs
        .map(([k, label, changed]) => {
          const item = arts[k];
          if (!item || !item.exists) return "";
          const badge = changed
            ? `<span class="u-badge" data-tone="warn">已更新</span>`
            : chFlags?.everDeployed
              ? `<span class="u-badge" data-tone="ok">未变更</span>`
              : `<span class="u-badge">就绪</span>`;
          return `<div class="u-art-chip"><div class="u-art-top"><span>${escapeHtml(label)}</span>${badge}</div><div class="u-art-name" title="${escapeHtml(item.relative_path || item.name || "")}">${escapeHtml(item.name || item.relative_path || "—")}</div><div class="u-sub mono">${escapeHtml(fmtBytes(item.size))}${item.mtime ? ` · ${escapeHtml(fmtTime(item.mtime))}` : ""}</div></div>`;
        })
        .filter(Boolean)
        .join("") || `<div class="u-sub">未在该目录自动发现 .bit/.ltx/.elf/.bin 产物</div>`}</div>`
    : `<div class="u-sub">拖入硬件包文件夹（或点击上方常用包 / 浏览添加），一个文件夹即代表一套板卡版本。</div>`;

  const ts = ui.bundle?.test_status || null;
  const tsVerdict = String(ts?.verdict || "").toUpperCase();
  const tsTone = tsVerdict === "PASS" ? "ok" : tsVerdict === "PARTIAL" || tsVerdict === "WARN" ? "warn" : tsVerdict === "FAIL" ? "fail" : "";
  const tgtInfo = ui.bundle?.target || {};
  const bundleMeta = ui.bundle
    ? `<div class="u-row-tight">
        ${ui.bundle.device ? `<span class="u-badge mono">${escapeHtml(ui.bundle.device)}</span>` : ""}
        <span class="u-badge">目标核: ${escapeHtml(tgtInfo.processor_filter || "MicroBlaze*")}</span>
        ${ts?.verdict ? `<span class="u-badge" data-tone="${tsTone}" title="${escapeHtml(ts.summary || "")}">测试: ${escapeHtml(ts.verdict)}</span>` : ""}
        ${Number(ui.bundle?.ignored_count || 0) > 0 ? `<span class="u-badge">已忽略 ${Number(ui.bundle.ignored_count)} 项</span>` : ""}
      </div>`
    : "";

  const notesObj = ui.bundle?.notes || null;
  const notesParts = [];
  if (ts?.summary || ts?.tested_at || ts?.board) {
    notesParts.push(`<div class="u-muted">${escapeHtml([ts.board, ts.tested_at, ts.summary].filter(Boolean).join(" · "))}</div>`);
  }
  if (notesObj?.text) {
    notesParts.push(`<pre class="u-notes-body">${escapeHtml(notesObj.text)}</pre>`);
  }
  const notesHtml = notesParts.length
    ? `<details class="u-notes-details"${ui.notesExpanded ? " open" : ""}><summary class="u-notes-summary">出包说明与测试记录${notesObj?.name ? ` · ${escapeHtml(notesObj.name)}` : ""}</summary>${notesParts.join("")}</details>`
    : "";

  const cmds = Array.isArray(ui.bundle?.commands) ? ui.bundle.commands : [];
  const quickCmdBar = cmds.length
    ? `<div class="u-cmd-bar"><span class="u-sub">快捷命令：</span>${cmds
        .map(
          (c) =>
            `<button type="button" class="u-cmd-chip" data-u-act="jtag-quick-cmd" data-cmd="${escapeHtml(c.cmd)}" title="${escapeHtml(c.desc ? `${c.cmd} — ${c.desc}` : c.cmd)}">${escapeHtml(c.label || c.cmd)}</button>`
        )
        .join("")}</div>`
    : "";

  const eff = resolveEffectiveDeploy(ui.bundle, isField);
  const busy = Boolean(ui.bundleBusy);
  const disDeploy = busy || locked;
  const reqFields = getDeployRequiredFileFields(eff.choice);
  const fieldMissingInBundle = (k) => {
    if (k === "bit") return !arts.bitstream?.exists;
    if (k === "ltx") return !arts.probes?.exists;
    if (k === "app") return !(arts.elf?.exists || arts.app_bin?.exists);
    return false;
  };
  const autoShowFiles =
    !isField &&
    eff.choice !== "auto" &&
    (!ui.bundle || reqFields.some((k) => fieldMissingInBundle(k) && !ui.fileOverrides[k]));
  const fileBoxVisible = !isField && (ui.fileOverrideOpen || autoShowFiles);
  const ovDefs = {
    bit: { label: ".bit 比特流", def: arts.bitstream?.name || "" },
    ltx: { label: ".ltx 探针", def: arts.probes?.name || "" },
    app: { label: ".elf / .bin 程序", def: arts.elf?.name || arts.app_bin?.name || "" },
  };
  const fileOverrideHtml = fileBoxVisible
    ? `<div class="u-file-override-box">${reqFields
        .map((k) => {
          const meta = ovDefs[k];
          const val = String(ui.fileOverrides[k] || "");
          const ph = meta.def ? `包内默认：${meta.def}` : `选择或输入 ${meta.label} 路径`;
          return `<div class="u-file-override-row">
            <label class="u-file-override-lbl" for="u-ov-${k}">${escapeHtml(meta.label)}</label>
            <input id="u-ov-${k}" class="text-field mono u-grow" type="text" value="${escapeHtml(val)}" placeholder="${escapeHtml(ph)}" />
            <button type="button" class="btn" data-u-act="browse-override-file" data-kind="${k}" ${ui.browsingFileKind ? "disabled" : ""}>${ui.browsingFileKind === k ? "打开中…" : "浏览…"}</button>
            ${val ? `<button type="button" class="btn" data-u-act="clear-override-file" data-kind="${k}" title="恢复使用包内默认">×</button>` : ""}
          </div>`;
        })
        .join("")}</div>`
    : "";

  const sr = ui.bundleSyncResult;
  const syncCard = sr
    ? `<div class="u-sync-summary"><div><strong>最近增量同步：</strong>更新 ${(sr.synced_files || []).length} 个文件，跳过 ${(sr.skipped_files || []).length} 个 · ${escapeHtml(fmtBytes(sr.raw_bytes || 0))} → ${escapeHtml(fmtBytes(sr.compressed_bytes || 0))} · ${escapeHtml(String(sr.elapsed_sec ?? 0))}s</div></div>`
    : "";

  const startLocalBtn =
    !online && active.id === "local"
      ? `<button type="button" class="btn primary" data-u-act="ensure-local">启动本机后端</button>`
      : "";

  // VIO & ILA Workbench Card (prominent!)
  const hp = ui.hwProbes;
  const latestCap = ui.vitisState?.latest_capture || null;
  const hwAlive = Boolean(hp.hwManagerAlive || ui.vitisState?.hw_manager_alive);
  const vioCards = hp.vios.length
    ? `<div class="u-vio-grid">${hp.vios
        .map((v) => {
          const probes = Array.isArray(v.probes) ? v.probes : [];
          return `<div class="u-vio-card"><div class="u-row-tight"><strong>${escapeHtml(v.name || "VIO")}</strong></div>${probes
            .map((p) => {
              const isOut = String(p.direction || "").toUpperCase() === "OUTPUT";
              const w = Number(p.width ?? 1);
              const dKey = `${v.name}::${p.name}`;
              const rawVal = String(p.value ?? "0");
              if (isOut && w === 1) {
                const isOn = rawVal === "1" || rawVal.toLowerCase() === "1'b1" || rawVal.toLowerCase() === "0x1";
                return `<div class="u-vio-row"><span class="u-vio-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name.split("/").pop())}</span><button type="button" class="u-toggle" data-on="${isOn ? "true" : "false"}" data-u-act="vio-toggle" data-vio="${escapeHtml(v.name)}" data-probe="${escapeHtml(p.name)}" data-next="${isOn ? "0" : "1"}" ${hp.busy || locked ? "disabled" : ""} aria-label="${escapeHtml(p.name)}"></button></div>`;
              }
              if (isOut) {
                const draft = hp.vioDrafts[dKey] ?? rawVal;
                return `<div class="u-vio-row"><span class="u-vio-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name.split("/").pop())} (${w}b)</span><div class="u-row-tight"><input class="text-field mono u-w-88" data-vio-key="${escapeHtml(dKey)}" data-vio="${escapeHtml(v.name)}" data-probe="${escapeHtml(p.name)}" type="text" value="${escapeHtml(String(draft))}" /><button type="button" class="btn" data-u-act="vio-write" data-vio="${escapeHtml(v.name)}" data-probe="${escapeHtml(p.name)}" data-key="${escapeHtml(dKey)}" ${hp.busy || locked ? "disabled" : ""}>写</button></div></div>`;
              }
              return `<div class="u-vio-row"><span class="u-vio-name" title="${escapeHtml(p.name)}">${escapeHtml(p.name.split("/").pop())}</span><span class="u-badge mono">${escapeHtml(rawVal || "—")}</span></div>`;
            })
            .join("")}</div>`;
        })
        .join("")}</div>`
    : "";

  const activeIlaObj = hp.ilas.find((il) => il.name === hp.selectedIla) || hp.ilas[0] || null;
  const ilaOpts = hp.ilas
    .map((il) => `<option value="${escapeHtml(il.name)}" ${il.name === (activeIlaObj?.name || "") ? "selected" : ""}>${escapeHtml(il.name)}${il.depth ? ` (${il.depth}点)` : ""}</option>`)
    .join("");
  const probeList = Array.isArray(activeIlaObj?.probes) ? activeIlaObj.probes : [];
  const probeOpts = probeList
    .map((p) => `<option value="${escapeHtml(p.name)}" ${p.name === hp.trigProbe ? "selected" : ""}>${escapeHtml(p.name.split("/").pop())} (${p.width || 1}b)</option>`)
    .join("");
  const wf = hp.waveform;
  const curDelta =
    hp.cursorA !== null && hp.cursorB !== null
      ? `Δ = ${hp.cursorB - hp.cursorA >= 0 ? "+" : ""}${hp.cursorB - hp.cursorA} 拍`
      : "Shift+点击设 B";
  const ilaWaveArea = wf && wf.total_samples > 0
    ? `
      <div class="u-ila-toolbar">
        <div class="u-row-tight">
          <input id="u-wave-filter" class="text-field u-w-140" type="search" value="${escapeHtml(hp.waveFilter)}" placeholder="筛选信号名…" />
          <button type="button" class="btn" data-u-act="wave-zoom" data-dir="in">放大 +</button>
          <button type="button" class="btn" data-u-act="wave-zoom" data-dir="out">缩小 -</button>
          <button type="button" class="btn" data-u-act="wave-fit">全部</button>
          <button type="button" class="btn" data-u-act="wave-trig">跳到触发 ★</button>
        </div>
        <div class="u-ila-cursors">
          <span>${escapeHtml(hp.captureResult?.ila_name || "")} · ${wf.total_samples} 点</span>
          <span>A: ${hp.cursorA ?? "—"}</span>
          <span>B: ${hp.cursorB ?? "—"}</span>
          <span>${escapeHtml(curDelta)}</span>
        </div>
      </div>
      <div class="u-ila-shell"><canvas id="u-ila-canvas" class="u-ila-canvas"></canvas></div>
    `
    : `<div class="u-ila-shell"><div class="u-ila-empty">点击「触发抓波」或直接将 .csv / .vcd 波形文件拖入窗口即可在 Canvas 中交互查看（滚轮缩放 · 拖拽平移 · A/B 双游标 · 点击进制 pill 切换 HEX/DEC/INT/BIN/模拟曲线）</div></div>`;

  const hwProbesCard = `
    <section id="u-hw-probes-card" class="u-card">
      <div class="u-card-head">
        <div class="u-row-tight">
          <span class="u-card-title">ILA 波形与 VIO 看板</span>
          <span class="u-badge" data-tone="${hwAlive ? "ok" : ""}">${hwAlive ? "vivado_lab 常驻就绪" : "按需常驻启动"}</span>
          ${latestCap ? `<button type="button" class="u-pill u-agent-wave-pill" data-u-act="hp-latest-cap" title="来源：${escapeHtml(latestCap.client || "本机")} · ${escapeHtml(latestCap.file_path || "")}">载入上次抓波 · ${escapeHtml(latestCap.ila_name || basename(latestCap.file_path || "") || "波形")}</button>` : ""}
        </div>
        <div class="u-row-tight">
          <button type="button" class="btn" data-u-act="hp-scan" ${hp.busy || locked ? "disabled" : ""}>${hp.busy === "scan" ? "扫描中…" : "扫描 ILA / VIO"}</button>
          <button type="button" class="btn" data-u-act="hp-vio-read" ${hp.busy || locked ? "disabled" : ""}>刷新 VIO</button>
          <label class="u-check"><input id="u-vio-auto" type="checkbox" ${hp.vioAutoPoll ? "checked" : ""} /><span>自动刷新</span></label>
          ${hwAlive ? `<button type="button" class="btn" data-u-act="hp-close" ${hp.busy ? "disabled" : ""}>释放</button>` : ""}
        </div>
      </div>
      ${hp.error ? `<div class="u-banner" data-tone="fail">${escapeHtml(hp.error)}</div>` : ""}
      ${vioCards}
      <div class="u-row">
        <div class="u-field u-w-180">
          <label class="u-label" for="u-ila-select">ILA 核</label>
          <select id="u-ila-select" class="u-select" aria-label="选择 ILA 核">${ilaOpts || '<option value="">(自动首个 ILA)</option>'}</select>
        </div>
        <div class="u-field u-w-180">
          <label class="u-label" for="u-ila-probe-sel">触发探针</label>
          ${probeOpts ? `<select id="u-ila-probe-sel" class="u-select" aria-label="选择触发探针"><option value="">(不指定 / 立即抓)</option>${probeOpts}</select>` : `<input id="u-ila-probe" class="text-field mono" type="text" value="${escapeHtml(hp.trigProbe)}" placeholder="先扫描或手填探针名" />`}
        </div>
        <div class="u-field u-w-140">
          <label class="u-label" for="u-ila-op">触发条件</label>
          <select id="u-ila-op" class="u-select" aria-label="触发条件">
            <option value="immediate" ${hp.trigOp === "immediate" ? "selected" : ""}>立即触发</option>
            <option value="rising" ${hp.trigOp === "rising" ? "selected" : ""}>上升沿 ↑</option>
            <option value="falling" ${hp.trigOp === "falling" ? "selected" : ""}>下降沿 ↓</option>
            <option value="both" ${hp.trigOp === "both" ? "selected" : ""}>任意边沿 ↕</option>
            <option value="eq" ${hp.trigOp === "eq" ? "selected" : ""}>等于 ==</option>
            <option value="neq" ${hp.trigOp === "neq" ? "selected" : ""}>不等于 !=</option>
          </select>
        </div>
        ${hp.trigOp === "eq" || hp.trigOp === "neq" ? `<div class="u-field u-w-88"><label class="u-label" for="u-ila-val">比较值</label><input id="u-ila-val" class="text-field mono" type="text" value="${escapeHtml(hp.trigValue)}" placeholder="1" /></div>` : ""}
        <button type="button" class="btn primary u-check-offset" data-u-act="hp-ila-cap" ${hp.busy || locked ? "disabled" : ""}>${hp.busy === "ila_capture" ? "抓取中…" : "触发抓波"}</button>
      </div>
      ${ilaWaveArea}
    </section>
  `;

  // Collapsed Advanced Low-Level Diagnostics (hidden from daily surface)
  const vd = ui.vitisDbg;
  const targetPickRows = vd.targetsList.length
    ? `<div class="u-sub">点击任意目标行即可填入「目标核」：</div><div class="u-table-wrap"><table class="u-table"><thead><tr><th>ID</th><th>目标名称</th><th>状态</th><th>类型</th></tr></thead><tbody>${vd.targetsList
        .map((t) => {
          const tObj = typeof t === "object" && t ? t : null;
          const tName = tObj ? tObj.name || tObj.target || JSON.stringify(tObj) : String(t);
          const tFilter = tObj ? tObj.suggested_filter || tObj.base_name || tName : tName;
          const tId = tObj ? tObj.target_id ?? tObj.id ?? "—" : "—";
          const tState = tObj ? tObj.state || "—" : "—";
          const tKind = tObj ? (tObj.is_processor ? "处理器" : tObj.is_init_target ? "初始化核" : "其他") : "其他";
          return `<tr class="u-target-pick" data-u-act="pick-jtag-target" data-filter="${escapeHtml(tFilter)}"><td class="mono-cell">${escapeHtml(String(tId))}</td><td class="mono-cell">${escapeHtml(tName)}</td><td>${escapeHtml(String(tState))}</td><td>${escapeHtml(tKind)}</td></tr>`;
        })
        .join("")}</tbody></table></div>`
    : vd.targetsRaw
      ? `<pre class="u-debug-out">${escapeHtml(vd.targetsRaw)}</pre>`
      : "";

  const vitisDbgCard = `
    <details id="u-vitis-dbg-det" class="u-debug-details"${ui.vitisDbgOpen ? " open" : ""}>
      <summary class="u-debug-summary">底层诊断工具（高级 · 手动排查 JTAG / CPU / 寄存器时展开）</summary>
      ${vd.error ? `<div class="u-banner" data-tone="fail">${escapeHtml(vd.error)}</div>` : ""}
      <div class="u-row">
        <button type="button" class="btn u-check-offset" data-u-act="jtag-probe" ${vd.busy || locked ? "disabled" : ""}>${vd.busy === "probe" ? "扫描中…" : "扫描 JTAG 链路"}</button>
        <div class="u-field u-w-220">
          <label class="u-label" for="u-dbg-filter">目标核</label>
          <input id="u-dbg-filter" class="text-field mono" type="text" value="${escapeHtml(vd.processorFilter)}" placeholder="如 MicroBlaze*" />
        </div>
        <button type="button" class="btn u-check-offset" data-u-act="jtag-ctrl" data-op="stop" ${vd.busy || locked ? "disabled" : ""}>暂停核</button>
        <button type="button" class="btn u-check-offset" data-u-act="jtag-ctrl" data-op="resume" ${vd.busy || locked ? "disabled" : ""}>继续运行</button>
        <button type="button" class="btn u-check-offset" data-u-act="jtag-ctrl" data-op="reset_proc" ${vd.busy || locked ? "disabled" : ""}>复位核</button>
        <button type="button" class="btn u-check-offset" data-u-act="jtag-ctrl" data-op="state" ${vd.busy || locked ? "disabled" : ""}>核状态 / PC</button>
        <button type="button" class="btn u-check-offset" data-u-act="jtag-ctrl" data-op="registers" ${vd.busy || locked ? "disabled" : ""}>CPU 寄存器</button>
      </div>
      ${targetPickRows}
      ${vd.ctrlOutput ? `<pre class="u-debug-out">${escapeHtml(vd.ctrlOutput)}</pre>` : ""}
      <div class="u-row">
        <div class="u-field u-w-150">
          <label class="u-label" for="u-mem-addr">起始地址 (十六进制)</label>
          <input id="u-mem-addr" class="text-field mono" type="text" value="${escapeHtml(vd.memAddr)}" placeholder="如 0x40000000" />
        </div>
        <div class="u-field u-w-88">
          <label class="u-label" for="u-mem-count">读取字数 (32位)</label>
          <input id="u-mem-count" class="text-field mono" type="text" value="${escapeHtml(vd.memCount)}" placeholder="4" />
        </div>
        <div class="u-field u-w-120">
          <label class="u-label" for="u-mem-val">写入值</label>
          <input id="u-mem-val" class="text-field mono" type="text" value="${escapeHtml(vd.memValue)}" placeholder="如 0x1" />
        </div>
        <label class="u-check u-check-offset"><input id="u-mem-ni" type="checkbox" ${vd.memNonIntrusive ? "checked" : ""} /><span>DAP 非侵入读</span></label>
        <button type="button" class="btn u-check-offset" data-u-act="jtag-mem" data-op="read" ${vd.busy || locked ? "disabled" : ""}>读取内存</button>
        <button type="button" class="btn u-check-offset" data-u-act="jtag-mem" data-op="write" ${vd.busy || locked ? "disabled" : ""}>写入内存</button>
      </div>
      <div class="u-field">
        <label class="u-label" for="u-ltx-override">手动覆盖 .ltx 探针路径（留空自动取当前硬件包）</label>
        <input id="u-ltx-override" class="text-field mono" type="text" value="${escapeHtml(hp.ltxOverride)}" placeholder="可选覆盖 .ltx 绝对路径" />
      </div>
      ${vd.memOutput ? `<pre class="u-debug-out">${escapeHtml(vd.memOutput)}</pre>` : ""}
    </details>
  `;

  const boardHtml = `
    ${lockBanner}
    <section class="u-card">
      <div class="u-card-head">
        <span class="u-card-title">目标与硬件包</span>
        <div class="u-row-tight">
          <span class="u-dot" data-online="${online ? "true" : "false"}"></span>
          <span class="u-badge" data-tone="${online ? "ok" : "fail"}">${online ? "在线" : "离线"}</span>
          ${health.field_mode ? '<span class="u-badge" data-tone="accent">边端</span>' : ""}
          ${startLocalBtn}
          <button type="button" class="btn" data-u-act="refresh-targets">探测</button>
        </div>
      </div>

      <div class="u-row">
        <select id="u-target-select" class="u-select u-grow" aria-label="选择部署目标">${targetOptions}</select>
        <button type="button" class="btn" data-u-act="toggle-add-target">+ 添加 UU 边端</button>
        ${!active.builtin ? `<button type="button" class="btn" data-u-act="delete-target" data-id="${escapeHtml(active.id)}">删除</button>` : ""}
      </div>
      ${addFormHtml}

      <details id="u-conn-det" class="u-conn-details"${ui.connDetailsOpen ? " open" : ""}>
        <summary class="u-conn-summary">连接参数：${escapeHtml(ui.boardHwHost)}:${escapeHtml(ui.boardHwPort)} · ${escapeHtml(ui.boardSessionId)}${ui.boardAutoResume ? " · 下载后自动运行" : ""}</summary>
        <div class="u-row u-conn-body">
          <div class="u-field u-w-150"><label class="u-label" for="u-hw-host">hw_server 地址</label><input id="u-hw-host" class="text-field mono" type="text" value="${escapeHtml(ui.boardHwHost)}" /></div>
          <div class="u-field u-w-88"><label class="u-label" for="u-hw-port">端口</label><input id="u-hw-port" class="text-field mono" type="text" value="${escapeHtml(ui.boardHwPort)}" /></div>
          <div class="u-field u-w-150"><label class="u-label" for="u-hw-sid">Session ID</label><input id="u-hw-sid" class="text-field mono" type="text" value="${escapeHtml(ui.boardSessionId)}" /></div>
          <label class="u-check u-check-offset"><input id="u-auto-resume" type="checkbox" ${ui.boardAutoResume ? "checked" : ""} /><span>下载后自动运行</span></label>
        </div>
      </details>

      <div id="u-drop-zone" class="u-drop-zone" data-active="${ui.bundleDropActive ? "true" : "false"}">
        将硬件包文件夹、<code>.bit</code> / <code>.elf</code> / <code>.ltx</code> 或 <code>.csv</code> / <code>.vcd</code> 波形拖到此处
      </div>

      <div class="u-row">
        <input id="u-bundle-dir" class="text-field mono u-grow" type="text" value="${escapeHtml(ui.bundleDirInput)}" placeholder="输入或拖入硬件包目录（一个文件夹一套 .bit/.ltx/.elf）" />
        <button type="button" class="btn" data-u-act="browse-bundle-dir" ${ui.browsingDir ? "disabled" : ""}>${ui.browsingDir ? "打开中…" : "+ 浏览添加"}</button>
        <button type="button" class="btn" data-u-act="inspect-bundle" ${ui.bundleLoading ? "disabled" : ""}>${ui.bundleLoading ? "载入中…" : "载入"}</button>
        ${isField ? `<button type="button" class="btn" data-u-act="refresh-bundles">沙箱</button>` : ""}
      </div>
      ${pinnedPills ? `<div class="u-pill-list">${pinnedPills}</div>` : ""}
      ${sandboxPills ? `<div class="u-pill-list"><span class="u-sub">远端沙箱：</span>${sandboxPills}</div>` : ""}
      ${ui.bundleError ? `<div class="u-banner" data-tone="fail">${escapeHtml(ui.bundleError)}</div>` : ""}
      ${bundleMeta}
      ${artChips}
      ${notesHtml}
      <div class="u-row">
        <select id="u-deploy-mode" class="u-select u-deploy-select" aria-label="选择下载组合">
          <option value="auto" ${eff.choice === "auto" ? "selected" : ""}>自动模式</option>
          <option value="program_run" ${eff.choice === "program_run" ? "selected" : ""}>全量烧录并运行 (.bit + .elf)</option>
          <option value="program_ltx" ${eff.choice === "program_ltx" ? "selected" : ""}>烧录并挂载探针 (.bit + .ltx)</option>
          <option value="program_fpga" ${eff.choice === "program_fpga" ? "selected" : ""}>仅烧录 FPGA (.bit)</option>
          <option value="reload_app" ${eff.choice === "reload_app" ? "selected" : ""}>仅重载程序 (.elf / .bin)</option>
          ${isField ? `<option value="sync_only" ${eff.choice === "sync_only" ? "selected" : ""}>仅增量同步到边端</option>` : ""}
        </select>
        <button type="button" class="btn primary" data-u-act="run-deploy" ${disDeploy ? "disabled" : ""} title="${escapeHtml(locked ? "智能体正在使用板卡，请先点击顶部「接管板卡」" : eff.hint)}">${busy ? "执行中…" : escapeHtml(eff.label)}</button>
        ${!isField ? `<button type="button" class="btn" data-u-act="toggle-file-overrides">${fileBoxVisible ? "收起文件" : "改文件"}</button>` : ""}
        <span class="u-sub">${escapeHtml(eff.hint)}</span>
      </div>
      ${fileOverrideHtml}
      ${syncCard}
    </section>

    <section class="u-card">
      <div class="u-card-head">
        <div class="u-row-tight">
          <span class="u-card-title">JTAG 虚拟串口终端</span>
          <span class="u-badge" data-tone="${ui.jtagTerm.connected ? "ok" : ""}">${ui.jtagTerm.connected ? `已连接 · socket ${escapeHtml(String(ui.jtagTerm.port ?? "—"))}` : "未连接"}</span>
        </div>
        <div class="u-row-tight">
          ${ui.jtagTerm.connected ? `<button type="button" class="btn" data-u-act="jtag-close">断开</button>` : `<button type="button" class="btn primary" data-u-act="jtag-open" ${ui.jtagTerm.busy || locked ? "disabled" : ""}>连接终端</button>`}
          <button type="button" class="btn" data-u-act="jtag-clear">清空</button>
          <button type="button" class="btn" data-u-act="jtag-export">导出日志</button>
        </div>
      </div>
      ${ui.jtagTerm.error ? `<div class="u-banner" data-tone="fail">${escapeHtml(ui.jtagTerm.error)}</div>` : ""}
      ${quickCmdBar}
      <pre id="jtag-term-out" class="u-term u-term-lg"></pre>
      <div class="u-term-input-row">
        <input id="jtag-term-input" class="text-field mono u-grow" type="text" value="${escapeHtml(ui.jtagTerm.draft)}" placeholder="输入命令后按 Enter 发送至 JTAG UART / MDM 终端…" />
        <button type="button" class="btn primary" data-u-act="jtag-send">发送</button>
      </div>
    </section>
    ${hwProbesCard}
    ${vitisDbgCard}
  `;
  setPaneHtmlIfChanged(host, boardHtml);
  updateJtagTermDom();
  bindIlaCanvasEvents();
  drawIlaCanvas();
}

function bindUnifiedEvents() {
  byId("unified-mode-switch")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-unified-mode]");
    if (!btn) return;
    setUnifiedMode(btn.dataset.unifiedMode || "vivado");
  });

  const handlePaneClick = (ev) => {
    const el = ev.target.closest("[data-u-act]");
    if (!el) return;
    const act = el.dataset.uAct;
    if (act === "ensure-local") void handleEnsureLocalVitis();
    else if (act === "refresh-vitis") void loadVitisState({ silent: false });
    else if (act === "refresh-targets") {
      void loadUnifiedTargets({ silent: false }).then(() => loadVitisState({ silent: true }));
    } else if (act === "goto-board") setUnifiedMode("board");
    else if (act === "toggle-takeover") {
      ui.boardTakeover = !ui.boardTakeover;
      renderBoardPane();
    } else if (act === "run-deploy") {
      const isF = getActiveUnifiedTarget().mode === "field_edge";
      const effNow = resolveEffectiveDeploy(ui.bundle, isF);
      if (isF) void handleFieldSyncBundle(effNow.mode, { autoScan: effNow.autoScan });
      else void handleLocalBundleDeploy(effNow.mode, { autoScan: effNow.autoScan });
    } else if (act === "toggle-file-overrides") {
      ui.fileOverrideOpen = !ui.fileOverrideOpen;
      renderBoardPane();
    } else if (act === "browse-override-file") {
      void handleBrowseOverrideFile(el.dataset.kind || "");
    } else if (act === "clear-override-file") {
      const k = el.dataset.kind || "";
      if (k && Object.prototype.hasOwnProperty.call(ui.fileOverrides, k)) {
        ui.fileOverrides[k] = "";
        if (k === "ltx") ui.hwProbes.ltxOverride = "";
        renderBoardPane();
      }
    } else if (act === "unpin-bundle") {
      void unpinBundleDir(el.dataset.dir || "");
    } else if (act === "open-hw-probes") {
      byId("u-hw-probes-card")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    } else if (act === "vitis-build" || act === "vitis-clean") {
      void handleVitisBuildOrClean(
        act === "vitis-clean" ? "clean" : "build",
        el.dataset.ws || "",
        el.dataset.comp || "",
        el.dataset.type || "application",
        el.dataset.ver || ""
      );
    } else if (act === "vitis-cancel") {
      void handleCancelVitisJob(el.dataset.job || "");
    } else if (act === "toggle-add-target") {
      ui.showAddTargetForm = !ui.showAddTargetForm;
      renderBoardPane();
    } else if (act === "cancel-add-target") {
      ui.showAddTargetForm = false;
      renderBoardPane();
    } else if (act === "save-target") void handleSaveUnifiedTarget();
    else if (act === "delete-target") void handleDeleteUnifiedTarget(el.dataset.id || "");
    else if (act === "browse-bundle-dir") void handleBrowseBundleDir();
    else if (act === "inspect-bundle") void handleInspectBundle(byId("u-bundle-dir")?.value || ui.bundleDirInput, { updateInput: getActiveUnifiedTarget().mode !== "field_edge" });
    else if (act === "pick-bundle") void handleInspectBundle(el.dataset.dir || "", { updateInput: getActiveUnifiedTarget().mode !== "field_edge" });
    else if (act === "refresh-bundles") void handleRefreshSandboxBundles();
    else if (act === "local-deploy") void handleLocalBundleDeploy(el.dataset.mode || "program_run", { autoScan: el.dataset.autoscan === "1" });
    else if (act === "sync-deploy") void handleFieldSyncBundle(el.dataset.mode || "", { autoScan: el.dataset.autoscan === "1" });
    else if (act === "jtag-open") void handleJtagOpen();
    else if (act === "jtag-close") void handleJtagClose();
    else if (act === "jtag-send") void handleJtagSend();
    else if (act === "jtag-quick-cmd") void handleJtagQuickCmd(el.dataset.cmd || "");
    else if (act === "jtag-probe") void handleJtagProbeTargets();
    else if (act === "pick-jtag-target") {
      ui.vitisDbg.processorFilter = el.dataset.filter || "";
      renderBoardPane();
    } else if (act === "jtag-ctrl") void handleJtagTargetCtrl(el.dataset.op || "state");
    else if (act === "jtag-mem") void handleJtagMemory(el.dataset.op || "read");
    else if (act === "hp-scan") void handleHwProbes("scan");
    else if (act === "hp-vio-read") void handleHwProbes("vio_read");
    else if (act === "hp-close") void handleHwProbes("close");
    else if (act === "hp-latest-cap") void handleHwProbes("latest_capture");
    else if (act === "vio-toggle") {
      void handleHwProbes("vio_write", {
        vio_name: el.dataset.vio || "",
        probe_name: el.dataset.probe || "",
        value: el.dataset.next || "0",
      });
    } else if (act === "vio-write") {
      const k = el.dataset.key || "";
      const v = ui.hwProbes.vioDrafts[k] ?? "0";
      void handleHwProbes("vio_write", {
        vio_name: el.dataset.vio || "",
        probe_name: el.dataset.probe || "",
        value: String(v),
      });
    } else if (act === "hp-ila-cap") {
      const isImm = ui.hwProbes.trigOp === "immediate" || !ui.hwProbes.trigProbe;
      void handleHwProbes("ila_capture", {
        ila_name: ui.hwProbes.selectedIla || "",
        probe_name: ui.hwProbes.trigProbe || "",
        value: ui.hwProbes.trigValue || "",
        trigger_op: ui.hwProbes.trigOp || "immediate",
        immediate: isImm,
        timeout_sec: Math.max(3, Math.min(Number(ui.hwProbes.timeoutSec || 15) || 15, 30)),
      });
    } else if (act === "wave-zoom" && ui.hwProbes.waveform) {
      const n = ui.hwProbes.waveform.total_samples;
      const vs = Number(ui.hwProbes.viewStart) || 0;
      const ve = Number(ui.hwProbes.viewEnd) || n - 1;
      const center = (vs + ve) / 2;
      const factor = el.dataset.dir === "in" ? 0.65 : 1.5;
      const nextSpan = Math.max(8, Math.min(n, (ve - vs) * factor));
      ui.hwProbes.viewStart = Math.max(0, Math.min(n - nextSpan, center - nextSpan / 2));
      ui.hwProbes.viewEnd = Math.min(n - 1, ui.hwProbes.viewStart + nextSpan);
      drawIlaCanvas();
    } else if (act === "wave-fit" && ui.hwProbes.waveform) {
      ui.hwProbes.viewStart = 0;
      ui.hwProbes.viewEnd = Math.max(1, ui.hwProbes.waveform.total_samples - 1);
      drawIlaCanvas();
    } else if (act === "wave-trig" && ui.hwProbes.waveform) {
      const wf = ui.hwProbes.waveform;
      const n = wf.total_samples;
      const t = wf.trigger_sample ?? Math.floor(n / 2);
      const half = Math.max(16, Math.min(64, Math.floor((ui.hwProbes.viewEnd - ui.hwProbes.viewStart) / 2) || 40));
      ui.hwProbes.viewStart = Math.max(0, t - half);
      ui.hwProbes.viewEnd = Math.min(n - 1, ui.hwProbes.viewStart + half * 2);
      ui.hwProbes.cursorA = t;
      renderBoardPane();
    }
    else if (act === "jtag-clear") {
      ui.jtagTerm.text = "";
      updateJtagTermDom();
    } else if (act === "jtag-export") handleJtagExport();
  };

  byId("vitis-workspace-pane")?.addEventListener("click", handlePaneClick);
  const boardPane = byId("board-workspace-pane");
  boardPane?.addEventListener("click", handlePaneClick);
  boardPane?.addEventListener("dragover", (ev) => {
    if (ev.target?.closest("#u-drop-zone") || ev.target?.closest("#u-hw-probes-card")) {
      ev.preventDefault();
      const dz = byId("u-drop-zone");
      if (dz) dz.dataset.active = "true";
    }
  });
  boardPane?.addEventListener("dragleave", () => {
    const dz = byId("u-drop-zone");
    if (dz) dz.dataset.active = "false";
  });
  boardPane?.addEventListener("drop", (ev) => {
    const dz = byId("u-drop-zone");
    if (dz) dz.dataset.active = "false";
    const files = Array.from(ev.dataTransfer?.files || []);
    if (files.length && files[0].path) {
      ev.preventDefault();
      void handleNativeDropPaths([files[0].path]);
    }
  });
  boardPane?.addEventListener("change", (ev) => {
    const id = ev.target?.id;
    if (id === "u-target-select") void handleSelectUnifiedTarget(ev.target.value);
    else if (id === "u-deploy-mode") {
      ui.deployModeChoice = ev.target.value || "auto";
      renderBoardPane();
    }
    else if (id === "u-auto-resume") ui.boardAutoResume = Boolean(ev.target.checked);
    else if (id === "u-mem-ni") ui.vitisDbg.memNonIntrusive = Boolean(ev.target.checked);
    else if (id === "u-ila-select") {
      ui.hwProbes.selectedIla = ev.target.value;
      renderBoardPane();
    } else if (id === "u-ila-probe-sel") ui.hwProbes.trigProbe = ev.target.value;
    else if (id === "u-ila-op") {
      ui.hwProbes.trigOp = ev.target.value;
      ui.hwProbes.immediate = ev.target.value === "immediate";
      renderBoardPane();
    } else if (id === "u-vio-auto") {
      ui.hwProbes.vioAutoPoll = Boolean(ev.target.checked);
      if (ui.hwProbes.vioAutoPoll) startVioAutoPoll();
      else stopVioAutoPoll();
    }
  });
  boardPane?.addEventListener("input", (ev) => {
    const id = ev.target?.id;
    if (ev.target?.dataset?.vioKey) {
      ui.hwProbes.vioDrafts[ev.target.dataset.vioKey] = ev.target.value;
      return;
    }
    if (id === "u-bundle-dir") ui.bundleDirInput = ev.target.value;
    else if (id === "u-ov-bit") ui.fileOverrides.bit = ev.target.value;
    else if (id === "u-ov-ltx") {
      ui.fileOverrides.ltx = ev.target.value;
      ui.hwProbes.ltxOverride = ev.target.value;
    } else if (id === "u-ov-app") ui.fileOverrides.app = ev.target.value;
    else if (id === "u-hw-host") ui.boardHwHost = ev.target.value;
    else if (id === "u-hw-port") ui.boardHwPort = ev.target.value;
    else if (id === "u-hw-sid") ui.boardSessionId = ev.target.value;
    else if (id === "u-tgt-id") ui.newTargetDraft.id = ev.target.value;
    else if (id === "u-tgt-label") ui.newTargetDraft.label = ev.target.value;
    else if (id === "u-tgt-url") ui.newTargetDraft.url = ev.target.value;
    else if (id === "u-tgt-token") ui.newTargetDraft.token = ev.target.value;
    else if (id === "jtag-term-input") ui.jtagTerm.draft = ev.target.value;
    else if (id === "u-dbg-filter") ui.vitisDbg.processorFilter = ev.target.value;
    else if (id === "u-mem-addr") ui.vitisDbg.memAddr = ev.target.value;
    else if (id === "u-mem-count") ui.vitisDbg.memCount = ev.target.value;
    else if (id === "u-mem-val") ui.vitisDbg.memValue = ev.target.value;
    else if (id === "u-ltx-override") ui.hwProbes.ltxOverride = ev.target.value;
    else if (id === "u-ila-probe") ui.hwProbes.trigProbe = ev.target.value;
    else if (id === "u-ila-val") ui.hwProbes.trigValue = ev.target.value;
    else if (id === "u-wave-filter") {
      ui.hwProbes.waveFilter = ev.target.value;
      drawIlaCanvas();
    }
  });
  boardPane?.addEventListener("keydown", (ev) => {
    if (ev.key !== "Enter") return;
    const id = ev.target?.id;
    if (id === "u-bundle-dir") {
      ev.preventDefault();
      void handleInspectBundle(ev.target.value);
    } else if (id === "jtag-term-input") {
      ev.preventDefault();
      void handleJtagSend();
    } else if (ev.target?.dataset?.vioKey) {
      ev.preventDefault();
      void handleHwProbes("vio_write", {
        vio_name: ev.target.dataset.vio || "",
        probe_name: ev.target.dataset.probe || "",
        value: String(ev.target.value || "0"),
      });
    }
  });

  byId("process-guardian-backdrop")?.addEventListener("click", closeProcessGuardian);
  byId("process-guardian-drawer")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-pg-act]");
    if (!btn) return;
    const act = btn.dataset.pgAct;
    if (act === "close") closeProcessGuardian();
    else if (act === "refresh") {
      void Promise.all([
        refreshState({ silent: true }),
        loadVitisState({ silent: true, render: false }),
      ]).then(() => renderProcessGuardian());
    } else if (act === "kill-all") void handleUnifiedKillAllOrphans();
    else if (act === "kill-one") void handleGuardianKillSingle(btn.dataset.src || "vivado", btn.dataset.pid || 0);
  });
}

function bindEvents() {
  byId("btn-inspect").addEventListener("click", () => {
    handleInspectPath(byId("inspect-input").value);
  });
  byId("inspect-input").addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") {
      ev.preventDefault();
      handleInspectPath(ev.target.value);
    }
  });

  byId("btn-refresh").addEventListener("click", () => refreshState({ silent: false }));
  byId("btn-reload-backend")?.addEventListener("click", async () => {
    try {
      const sc = await transportRunAction({ action: "reload_backend" });
      showToast(sc?.message || "已请求热重载后端", sc?.requested ? "success" : "info");
      if (sc?.requested) {
        setTimeout(() => {
          void refreshState({ silent: false });
        }, 1500);
      }
    } catch (err) {
      showToast(`热重载失败: ${err?.message || String(err)}`, "error");
    }
  });
  byId("btn-clear-finished")?.addEventListener("click", handleClearFinished);
  byId("btn-sb-copy-url")?.addEventListener("click", () => handleCopyLocalUrl("", { source: "status" }));
  byId("btn-sb-open-browser")?.addEventListener("click", () => handleOpenLocalUrl("", { isConsole: true }));
  bindUnifiedEvents();
  byId("btn-sb-orphans")?.addEventListener("click", () => {
    openProcessGuardian();
  });
  byId("btn-auto-notify")?.addEventListener("click", toggleAutoNotify);
  byId("btn-auto-refresh").addEventListener("click", () => {
    ui.autoRefresh = !ui.autoRefresh;
    syncAutoRefresh();
  });

  byId("dynamic-island")?.addEventListener("click", () => {
    const cards = buildWorkbenchCards(buildItems(ui.state), ui.state);
    const runningCard = cards.find((i) => statusBucket(i.status) === "running" && i.uid !== ui.selectedUid);
    if (runningCard) {
      ui.selectedUid = runningCard.uid;
      if (ui.activeTab === "sessions") ui.activeTab = "overview";
      ui.pendingScrollSelection = true;
      ui.reportPreview = null;
      ui.reportReqId += 1;
      ui.reportFilter = "";
      renderAll();
      return;
    }
    refreshState({ silent: false });
  });

  byId("btn-theme")?.addEventListener("click", (ev) => {
    ev.stopPropagation();
    setThemeMenuOpen(!ui.themeMenuOpen);
  });

  byId("theme-menu")?.addEventListener("click", (ev) => {
    const btn = ev.target.closest("[data-theme-id]");
    if (!btn) return;
    applyTheme(btn.dataset.themeId, { manual: true });
    setThemeMenuOpen(false);
  });

  document.addEventListener("click", (ev) => {
    if (!ui.themeMenuOpen) return;
    if (!ev.target.closest("#theme-menu-wrap")) {
      setThemeMenuOpen(false);
    }
  });

  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" && ui.themeMenuOpen) {
      setThemeMenuOpen(false);
    }
  });

  byId("rail-search").addEventListener("input", (ev) => {
    ui.railSearch = ev.target.value;
    renderRail(buildWorkbenchCards(buildItems(ui.state), ui.state));
  });

  for (const chip of document.querySelectorAll("#summary-chips .filter-chip")) {
    chip.addEventListener("click", () => {
      ui.statusFilter = chip.dataset.filter || "";
      renderAll();
    });
  }

  byId("client-filter-bar")?.addEventListener("click", (ev) => {
    const chip = ev.target.closest("[data-client]");
    if (!chip) return;
    ui.clientFilter = chip.dataset.client || "";
    renderAll();
  });

  byId("rail-list").addEventListener("click", (ev) => {
    const card = ev.target.closest(".nav-card");
    if (!card) return;
    const uid = card.dataset.uid;
    if (uid && uid !== ui.selectedUid) {
      ui.selectedUid = uid;
      ui.reportPreview = null;
      ui.reportReqId += 1;
      ui.reportFilter = "";
      renderAll();
    }
  });

  for (const btn of document.querySelectorAll(".tab-btn")) {
    btn.addEventListener("click", () => {
      ui.activeTab = btn.dataset.tab;
      renderAll();
    });
  }
}

function applyHostCtx(ctx) {
  if (!ctx || ui.manualTheme) return;
  if (ctx.theme === "light") {
    applyTheme("macos-light", { manual: false });
  } else if (ctx.theme === "dark") {
    applyTheme("macos", { manual: false });
  }
}

// 必须在 connect() 之前注册 MCP App 处理器，避免错过初始 toolinput / toolresult
app.ontoolinput = (params) => {
  const args = params?.arguments || {};
  if (args.job_id) ui.selectedUid = `job:${args.job_id}`;
  if (args.inspect_path) ui.selectedUid = `inspected:${args.inspect_path}`;
  setConnState("connecting", "加载中");
};

app.ontoolresult = (result) => {
  if (result?.structuredContent) {
    applyIncomingState(result.structuredContent);
  }
};

app.ontoolcancelled = () => {
  setConnState("error", "已取消");
};

app.onhostcontextchanged = (ctx) => {
  applyHostCtx(ctx);
};

function setTransportMode(mode) {
  ui.transportMode = mode;
  const sb = byId("sb-transport");
  if (sb) sb.textContent = mode === "http" ? "本机服务" : "MCP 嵌入";
  renderLocalWebStatus();
  syncAutoNotifyControl();
}

function mountBrandMascot() {
  const titleEl = document.querySelector(".app-title");
  if (!titleEl || titleEl.querySelector(".brand-mascot")) return;
  const svg = titleEl.querySelector("svg");
  if (!svg) return;
  const img = document.createElement("img");
  img.className = "brand-mascot";
  img.src = "/icon.png";
  img.alt = "Otter Vivado";
  img.width = 24;
  img.height = 24;
  img.addEventListener("load", () => {
    if (svg.parentNode === titleEl) svg.replaceWith(img);
  });
}

function bindDesktopTitlebar() {
  const setMaxClass = (flag) => {
    document.documentElement.classList.toggle("desktop-maximized", Boolean(flag));
  };
  window.__otterDesktopMax = setMaxClass;
  const getApi = () => (window.pywebview && window.pywebview.api ? window.pywebview.api : null);
  const qsDesktop = (() => {
    try {
      return new URLSearchParams(window.location.search || "").get("desktop") === "1";
    } catch {
      return false;
    }
  })();
  if (qsDesktop) {
    document.documentElement.classList.add("desktop-frameless");
  }
  const syncDesktopState = () => {
    const apiObj = getApi();
    if (!apiObj) return;
    document.documentElement.classList.add("desktop-frameless");
    if (typeof apiObj.is_maximized === "function") {
      Promise.resolve(apiObj.is_maximized()).then(setMaxClass).catch(() => {});
    }
    if (typeof apiObj.set_theme === "function") {
      Promise.resolve(apiObj.set_theme(ui.theme)).catch(() => {});
    }
  };
  syncDesktopState();
  window.addEventListener("pywebviewready", syncDesktopState);

  byId("win-min-btn")?.addEventListener("click", () => {
    const apiObj = getApi();
    if (apiObj && typeof apiObj.minimize === "function") apiObj.minimize();
  });
  byId("win-max-btn")?.addEventListener("click", () => {
    const apiObj = getApi();
    if (apiObj && typeof apiObj.toggle_maximize === "function") {
      Promise.resolve(apiObj.toggle_maximize()).then(setMaxClass).catch(() => {});
    }
  });
  byId("win-close-btn")?.addEventListener("click", () => {
    const apiObj = getApi();
    if (apiObj && typeof apiObj.close === "function") apiObj.close();
  });

  const titlebar = document.querySelector(".titlebar");
  const noDragSelector = "button, input, select, option, textarea, a, .link-island, .menu-wrap, .menu, .win-controls";
  titlebar?.addEventListener("mousedown", (ev) => {
    if (ev.button !== 0) return;
    if (!document.documentElement.classList.contains("desktop-frameless")) return;
    if (ev.target && typeof ev.target.closest === "function" && ev.target.closest(noDragSelector)) return;
    const apiObj = getApi();
    if (!apiObj) return;
    ev.preventDefault();
    if (ev.detail === 2 && typeof apiObj.toggle_maximize === "function") {
      Promise.resolve(apiObj.toggle_maximize()).then(setMaxClass).catch(() => {});
    } else if (typeof apiObj.start_drag === "function") {
      apiObj.start_drag();
    }
  });

  for (const edgeEl of document.querySelectorAll(".win-resize-edge")) {
    edgeEl.addEventListener("mousedown", (ev) => {
      if (ev.button !== 0) return;
      const apiObj = getApi();
      if (!apiObj || typeof apiObj.start_resize !== "function") return;
      ev.preventDefault();
      apiObj.start_resize(edgeEl.dataset.resize || "");
    });
  }
}

async function initHttpMode() {
  setTransportMode("http");
  mountBrandMascot();
  bindDesktopTitlebar();
  ui.hostCaps = {};
  syncAutoNotifyControl();
  const stored = readStoredTheme();
  if (stored) {
    applyTheme(stored, { manual: true });
  } else {
    applyTheme("macos", { manual: false });
  }
  try {
    const qs = new URLSearchParams(window.location.search || "");
    const qJob = (qs.get("job") || "").trim();
    if (qJob) {
      ui.pendingUrlJobId = qJob;
      ui.selectedUid = `job:${qJob}`;
    }
    const qTab = (qs.get("tab") || "").trim();
    if (["overview", "diagnostics", "reports", "sessions"].includes(qTab)) {
      ui.activeTab = qTab;
    }
    const qMode = (qs.get("mode") || "").trim();
    if (["vivado", "vitis", "board"].includes(qMode)) {
      ui.unifiedMode = qMode;
    }
  } catch {
    // Ignore malformed query string
  }
  hydrateCachedHttpState();
  await refreshState({ silent: Boolean(ui.state), force: true });
  if (ui.unifiedMode !== "vivado") {
    setUnifiedMode(ui.unifiedMode);
  } else {
    setTimeout(() => {
      void loadUnifiedTargets({ silent: true, render: false }).then(() => {
        if (ui.unifiedTargets.active_health?.online && !ui.vitisState) {
          void loadVitisState({ silent: true, render: false });
        }
      });
    }, 600);
  }
  syncAutoRefresh();
}

async function init() {
  applyTheme("macos", { manual: false });
  syncAutoNotifyControl();
  bindEvents();
  startLiveClock();

  const isEmbedded = (() => {
    try {
      return window.parent !== window;
    } catch {
      return true;
    }
  })();

  const isLoopbackHttp =
    (window.location.protocol === "http:" || window.location.protocol === "https:") &&
    window.location.hostname === "127.0.0.1";

  if (!isEmbedded) {
    await initHttpMode();
    return;
  }

  try {
    if (isLoopbackHttp) {
      await Promise.race([
        app.connect(),
        new Promise((_, reject) => setTimeout(() => reject(new Error("MCP handshake timeout")), 1200)),
      ]);
    } else {
      await app.connect();
    }
    ui.hostCaps = app.getHostCapabilities() || {};
    setTransportMode("mcp");
    applyHostCtx(app.getHostContext());
    if (!ui.state) {
      await refreshState({ silent: true });
    } else {
      renderAll();
    }
    syncAutoRefresh();
  } catch (err) {
    if (isLoopbackHttp) {
      await initHttpMode();
      return;
    }
    setConnState("error", "连接失败");
    showToast(`MCP App 握手失败: ${err?.message || String(err)}`, "error");
    renderEmptyState();
  }
}

init();
