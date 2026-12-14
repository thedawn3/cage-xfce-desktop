// 通过 postMessage JSON-RPC 2.0 与宿主工作台通信（严格遵守无 fetch/WebSocket/form 的沙箱 CSP）。
const waiting = new Map();
let nextId = 1;
let visible = true;
let busy = false;
let overview = null;
let appsCache = [];
let managedCache = { appimages: [], recommended_apt: [] };
let editingId = "";
let activeJobId = "";
let jobPollTimer = null;
let searchDebounceTimer = null;
let activeTab = "apt";
let savedState = {};
const exitIpCache = new Map();

const RPC_TIMEOUT_MS = 65000;

function request(method, params) {
  return new Promise((resolve, reject) => {
    const id = nextId++;
    const timer = window.setTimeout(() => {
      if (waiting.delete(id)) {
        reject(new Error(`请求 ${method} 超时，请稍后重试`));
      }
    }, RPC_TIMEOUT_MS);
    waiting.set(id, { resolve, reject, timer });
    window.parent.postMessage({ jsonrpc: "2.0", id, method, params }, "*");
  });
}

function applyTheme(theme) {
  if (!theme) return;
  const root = document.documentElement;
  if (theme.scheme === "dark" || theme.scheme === "light") {
    root.dataset.scheme = theme.scheme;
  }
  if (theme.tokens && typeof theme.tokens === "object") {
    for (const [k, v] of Object.entries(theme.tokens)) {
      if (typeof v === "string") root.style.setProperty(`--${k}`, v);
    }
  }
}

window.addEventListener("message", (event) => {
  const message = event.data;
  if (event.source !== window.parent || !message || message.jsonrpc !== "2.0") return;
  if (message.method === "ui/themeChanged") {
    applyTheme(message.params);
    return;
  }
  if (message.method === "ui/visibilityChanged") {
    const next = !message.params || message.params.visible !== false;
    const woke = !visible && next;
    visible = next;
    if (!visible) {
      stopJobPolling();
      return;
    }
    if (woke) {
      if (activeJobId && !jobPollTimer) {
        void pollActiveJob();
      }
      if (!busy) {
        void refreshAll(false);
      }
    }
    return;
  }
  const pending = waiting.get(message.id);
  if (!pending) return;
  waiting.delete(message.id);
  window.clearTimeout(pending.timer);
  if (message.error) {
    pending.reject(new Error(message.error.message || "请求失败"));
  } else {
    pending.resolve(message.result);
  }
});

async function callTool(name, args = {}) {
  const res = await request("tools/call", { name, arguments: args });
  if (res?.isError) {
    const msg = res.content?.[0]?.text || "工具执行失败";
    throw new Error(msg);
  }
  if (res?.structuredContent !== undefined) return res.structuredContent;
  const text = res?.content?.[0]?.text;
  if (text) {
    try { return JSON.parse(text); } catch { return { text }; }
  }
  return {};
}

function truncateText(text, maxLen) {
  const firstLine = String(text || "").split(/\r?\n/)[0].trim();
  if (firstLine.length <= maxLen) return firstLine;
  return `${firstLine.slice(0, Math.max(1, maxLen - 1))}…`;
}

async function notify(message, tone = "info") {
  const safeMsg = truncateText(message, 480);
  if (!safeMsg) return;
  try {
    await request("ui/notify", { message: safeMsg, tone });
  } catch {
    // 忽略通知失败
  }
}

async function confirmDialog({ title, message, confirmLabel = "确认", danger = false }) {
  return request("ui/confirm", {
    title: truncateText(title, 180),
    message: truncateText(message, 480),
    confirmLabel,
    danger,
  });
}

function persistState(patch) {
  savedState = { ...savedState, ...patch };
  request("ui/setState", { state: savedState }).catch(() => {});
}

const elVersionBadge = document.getElementById("version-badge");
const elError = document.getElementById("error-banner");
const elDep = document.getElementById("dep-banner");
const elDepText = document.getElementById("dep-banner-text");
const btnInstallDeps = document.getElementById("btn-install-deps");
const elRefresh = document.getElementById("btn-refresh");

const elDefaultDot = document.getElementById("default-dot");
const elDefaultBadge = document.getElementById("default-badge");
const elDefaultKeyringBadge = document.getElementById("default-keyring-badge");
const elDefaultMeta = document.getElementById("default-meta");
const btnDefaultPrimary = document.getElementById("btn-default-primary");
const btnDefaultStop = document.getElementById("btn-default-stop");
const btnDefaultExitIp = document.getElementById("btn-default-exit-ip");
const elDefaultRes = document.getElementById("default-res");
const btnDefaultResize = document.getElementById("btn-default-resize");
const btnDefaultCopy = document.getElementById("btn-default-copy");
const btnDefaultLogs = document.getElementById("btn-default-logs");
const elDefaultExitInfo = document.getElementById("default-exit-info");

const elInstancesCount = document.getElementById("instances-count");
const elInstancesList = document.getElementById("instances-list");
const btnExportConfig = document.getElementById("btn-export-config");
const btnToggleCreate = document.getElementById("btn-toggle-create");
const elCreatePanel = document.getElementById("create-panel");
const elNewName = document.getElementById("new-name");
const elNewNetMode = document.getElementById("new-net-mode");
const elNewProxyWrap = document.getElementById("new-proxy-wrap");
const elNewProxyLabel = document.getElementById("new-proxy-label");
const elNewProxy = document.getElementById("new-proxy");
const btnNewProxyTest = document.getElementById("btn-new-proxy-test");
const elNewProxyHint = document.getElementById("new-proxy-hint");
const elNewRes = document.getElementById("new-res");
const elNewTz = document.getElementById("new-tz");
const elNewLocale = document.getElementById("new-locale");
const btnCancelCreate = document.getElementById("btn-cancel-create");
const btnSubmitCreate = document.getElementById("btn-submit-create");

const elRecommendedList = document.getElementById("recommended-list");
const elAptPackages = document.getElementById("apt-packages");
const btnAptInstall = document.getElementById("btn-apt-install");
const elDebSource = document.getElementById("deb-source");
const btnDebInstall = document.getElementById("btn-deb-install");
const elAppimageSlug = document.getElementById("appimage-slug");
const elAppimageTarget = document.getElementById("appimage-target");
const elAppimageSource = document.getElementById("appimage-source");
const elAppimageNoSandbox = document.getElementById("appimage-nosandbox");
const btnAppimageInstall = document.getElementById("btn-appimage-install");
const elUninstallTarget = document.getElementById("uninstall-target");
const elManagedAppimageList = document.getElementById("managed-appimage-list");
const elAptRemovePkg = document.getElementById("apt-remove-pkg");
const btnAptUninstall = document.getElementById("btn-apt-uninstall");

const elJobBox = document.getElementById("job-box");
const elJobBadge = document.getElementById("job-badge");
const elJobSummary = document.getElementById("job-summary");
const elJobLog = document.getElementById("job-log");
const btnJobClose = document.getElementById("btn-job-close");

const elLogsCard = document.getElementById("logs-card");
const elLogsHeading = document.getElementById("logs-heading");
const elInstanceLogsPre = document.getElementById("instance-logs-pre");
const btnLogsClose = document.getElementById("btn-logs-close");

const elAppsCount = document.getElementById("apps-count");
const elAppsTarget = document.getElementById("apps-target");
const elAppsSearch = document.getElementById("apps-search");
const elAppsAutoWakeHint = document.getElementById("apps-auto-wake-hint");
const elAppsList = document.getElementById("apps-list");

const MODE_LABELS = {
  shared: "共享网络",
  env_proxy: "应用代理",
  netns_proxy: "强隔离代理",
};

const VIA_LABELS = {
  direct: "直连出口",
  proxy: "代理出口",
  proxy_url: "代理出口",
  netns_egress: "强隔离独立出口",
};

const RESOLUTION_PRESETS = ["1280x800", "1440x900", "1920x1080", "2560x1440"];

function setError(message) {
  if (!message) {
    elError.hidden = true;
    elError.textContent = "";
    return;
  }
  elError.hidden = false;
  elError.textContent = message;
}

function setBusy(state) {
  busy = state;
  elRefresh.disabled = state;
  btnInstallDeps.disabled = state;
  btnExportConfig.disabled = state;
  btnSubmitCreate.disabled = state;
  btnAptInstall.disabled = state;
  btnDebInstall.disabled = state;
  btnAppimageInstall.disabled = state;
  btnAptUninstall.disabled = state;
}

function bindEnterKey(inputs, handler) {
  for (const el of inputs) {
    el.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" && !ev.isComposing) {
        ev.preventDefault();
        void handler();
      }
    });
  }
}

function ensureResolutionOption(selectEl, value) {
  if (!value) return;
  const exists = Array.from(selectEl.options).some((opt) => opt.value === value);
  if (!exists) {
    const opt = document.createElement("option");
    opt.value = value;
    opt.textContent = value;
    selectEl.appendChild(opt);
  }
  selectEl.value = value;
}

function syncProxyFieldState(modeSelect, proxyWrap, proxyInput, testBtn, labelEl) {
  const mode = modeSelect.value;
  const isShared = mode === "shared";
  if (proxyWrap) {
    proxyWrap.hidden = isShared;
  }
  proxyInput.disabled = isShared;
  testBtn.disabled = busy || isShared;
  if (labelEl) {
    if (mode === "netns_proxy") {
      labelEl.textContent = "代理地址 *（强隔离必填，支持 http / https / socks5 / socks5h，密码自动打码）";
    } else if (mode === "env_proxy") {
      labelEl.textContent = "代理地址（支持 http / https / socks5 / socks5h，密码自动打码）";
    } else {
      labelEl.textContent = "代理地址（共享网络无需填写）";
    }
  }
}

function formatExitIpLine(res) {
  if (!res) return "";
  if (res.loading) return "正在检测出口 IP 与地域…";
  if (!res.ok) return `出口检测失败：${res.message || "未知错误"}`;
  const parts = [`出口 IP: ${res.ip}`];
  if (res.location) parts.push(`地域: ${res.location}`);
  if (res.org) parts.push(`运营商: ${res.org}`);
  const viaLabel = VIA_LABELS[res.via] || res.via || "";
  if (viaLabel) parts.push(viaLabel);
  if (typeof res.latency_ms === "number") parts.push(`${res.latency_ms} ms`);
  if (res.instance_running === false) parts.push("（按已配置代理预检）");
  return parts.join(" · ");
}

function applyExitLine(el, res) {
  if (!res) {
    el.hidden = true;
    el.textContent = "";
    el.className = "exit-line";
    return;
  }
  el.hidden = false;
  el.textContent = formatExitIpLine(res);
  if (res.loading) {
    el.className = "exit-line";
  } else {
    el.className = `exit-line ${res.ok ? "ok" : "err"}`;
  }
}

async function openDesktopUrl(url) {
  if (!url) return;
  try {
    await request("ui/openUrl", { url });
  } catch (err) {
    setError(`打开内置浏览器失败: ${err.message}`);
    await notify(`打开桌面失败: ${err.message}`, "error");
  }
}

async function copyText(text, successMsg) {
  if (!text) return;
  try {
    await request("ui/copy", { text });
    await notify(successMsg);
  } catch (err) {
    await notify(`复制失败: ${err.message}`, "error");
  }
}

async function testProxyUrl(proxyUrl, hintEl) {
  const url = (proxyUrl || "").trim();
  if (!url) {
    hintEl.className = "hint err";
    hintEl.textContent = "请先填写代理地址再测速。";
    return;
  }
  hintEl.className = "hint";
  hintEl.textContent = "正在测速并检测出口 IP…";
  try {
    const res = await callTool("proxy_test", { proxy_url: url, check_exit_ip: true });
    if (res.ok) {
      hintEl.className = "hint ok";
      const extra = res.exit_ok && res.ip
        ? ` · 出口 ${res.ip}${res.location ? `（${res.location}）` : ""}`
        : (res.exit_error ? ` · 出口提示：${res.exit_error}` : "");
      hintEl.textContent = `${res.message}（${res.proxy}，握手 ${res.latency_ms} ms）${extra}`;
    } else {
      hintEl.className = "hint err";
      hintEl.textContent = `连通失败：${res.message}`;
    }
  } catch (err) {
    hintEl.className = "hint err";
    hintEl.textContent = `测速失败：${err.message}`;
  }
}

async function probeInstanceExitIp(instanceId, displayName) {
  exitIpCache.set(instanceId, { loading: true });
  renderAll();
  try {
    const res = await callTool("instance_exit_ip", { instance_id: instanceId });
    exitIpCache.set(instanceId, res);
    renderAll();
    if (res.ok) {
      await notify(`${displayName} 出口 ${res.ip}${res.location ? `（${res.location}）` : ""}`);
    } else {
      await notify(`${displayName} 出口检测失败: ${res.message}`, "error");
    }
  } catch (err) {
    exitIpCache.set(instanceId, { ok: false, message: err.message });
    renderAll();
    await notify(`出口检测失败: ${err.message}`, "error");
  }
}

async function showInstanceLogs(instanceId, displayName) {
  try {
    const res = await callTool("desktop_logs", { instance_id: instanceId, lines: 50 });
    const logs = res.logs || {};
    const sections = Object.entries(logs).map(([unit, text]) => `=== ${unit} ===\n${text}`);
    elLogsHeading.textContent = `运行日志：${displayName}`;
    elInstanceLogsPre.textContent = sections.length > 0 ? sections.join("\n\n") : "当前暂无日志输出。";
    elLogsCard.hidden = false;
    elLogsCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
  } catch (err) {
    setError(`读取运行日志失败: ${err.message}`);
    await notify(`读取日志失败: ${err.message}`, "error");
  }
}

function buildExportConfigJson() {
  if (!overview) return "";
  const cfg = {
    default: {
      resolution: overview.default?.resolution || "1440x900",
      running: Boolean(overview.default?.running),
    },
    instances: (overview.instances || []).map((inst) => {
      const entry = {
        name: inst.name,
        network_mode: inst.network_mode || "shared",
        resolution: inst.resolution || "1440x900",
        running: Boolean(inst.running),
      };
      if (inst.proxy_url) entry.proxy_url = inst.proxy_url;
      if (inst.timezone) entry.timezone = inst.timezone;
      if (inst.locale) entry.locale = inst.locale;
      return entry;
    }),
  };
  return JSON.stringify(cfg, null, 2);
}

function renderDefaultCard() {
  if (!overview) return;
  const d = overview.default;
  elDefaultDot.className = `status-dot${d.degraded ? " degraded" : d.running ? " running" : ""}`;
  if (d.degraded) {
    elDefaultBadge.className = "badge warn";
    elDefaultBadge.textContent = "异常降级";
  } else {
    elDefaultBadge.className = `badge${d.running ? " ok" : ""}`;
    elDefaultBadge.textContent = d.running ? "运行中" : "已停止";
  }
  elDefaultKeyringBadge.hidden = !(d.running && d.keyring_ready);

  const parts = [`端口 ${d.port}`];
  if (d.display) parts.push(`DISPLAY ${d.display}`);
  if (d.resolution) parts.push(d.resolution);
  elDefaultMeta.textContent = parts.join(" · ");
  ensureResolutionOption(elDefaultRes, d.resolution || "1440x900");

  btnDefaultPrimary.textContent = d.running ? "打开桌面" : "启动并打开";
  btnDefaultPrimary.disabled = busy;
  btnDefaultStop.hidden = !d.running;
  btnDefaultStop.disabled = busy;
  btnDefaultExitIp.disabled = busy;
  btnDefaultResize.disabled = busy || !d.running;
  btnDefaultCopy.disabled = busy || !d.running || !d.url;
  btnDefaultLogs.disabled = busy;
  applyExitLine(elDefaultExitInfo, exitIpCache.get("default"));
}

function renderInstances() {
  if (!overview) return;
  const list = overview.instances || [];
  elInstancesCount.textContent = `${list.length} / ${overview.max_instances || 12}`;
  elInstancesList.innerHTML = "";
  if (list.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "暂无独立桌面，可点击右上角「新建独立桌面」创建带独立数据目录与专属代理的隔离桌面。";
    elInstancesList.appendChild(empty);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const inst of list) {
    const card = document.createElement("div");
    card.className = "instance-item";

    const top = document.createElement("div");
    top.className = "instance-top";

    const titleGroup = document.createElement("div");
    titleGroup.className = "card-title-group";
    const dot = document.createElement("span");
    dot.className = `status-dot${inst.degraded ? " degraded" : inst.running ? " running" : ""}`;
    const nameEl = document.createElement("span");
    nameEl.className = "instance-name";
    nameEl.textContent = inst.name;
    const badge = document.createElement("span");
    if (inst.degraded) {
      badge.className = "badge warn";
      badge.textContent = "异常降级";
    } else {
      badge.className = `badge${inst.running ? " ok" : ""}`;
      badge.textContent = inst.running ? "运行中" : "已停止";
    }
    const modeBadge = document.createElement("span");
    modeBadge.className = `badge${inst.network_mode === "netns_proxy" ? " accent" : " neutral"}`;
    modeBadge.textContent = MODE_LABELS[inst.network_mode] || inst.network_mode;
    titleGroup.append(dot, nameEl, badge, modeBadge);

    if (inst.running && inst.keyring_ready) {
      const krBadge = document.createElement("span");
      krBadge.className = "badge ok";
      krBadge.textContent = "密钥环已解锁";
      titleGroup.appendChild(krBadge);
    }

    const actions = document.createElement("div");
    actions.className = "instance-actions";

    if (inst.running) {
      const openBtn = document.createElement("button");
      openBtn.type = "button";
      openBtn.className = "btn sm primary";
      openBtn.textContent = "打开桌面";
      openBtn.disabled = busy || !inst.url;
      openBtn.addEventListener("click", () => void openDesktopUrl(inst.url));

      const stopBtn = document.createElement("button");
      stopBtn.type = "button";
      stopBtn.className = "btn sm";
      stopBtn.textContent = "停止";
      stopBtn.disabled = busy;
      stopBtn.addEventListener("click", () => void stopInstance(inst));

      const exitBtn = document.createElement("button");
      exitBtn.type = "button";
      exitBtn.className = "btn sm";
      exitBtn.textContent = "出口 IP";
      exitBtn.disabled = busy;
      exitBtn.addEventListener("click", () => void probeInstanceExitIp(inst.id, inst.name));

      actions.append(openBtn, stopBtn, exitBtn);
    } else {
      const startOpenBtn = document.createElement("button");
      startOpenBtn.type = "button";
      startOpenBtn.className = "btn sm primary";
      startOpenBtn.textContent = "启动并打开";
      startOpenBtn.disabled = busy;
      startOpenBtn.addEventListener("click", () => void startAndOpenInstance(inst));

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn sm";
      editBtn.textContent = editingId === inst.id ? "收起配置" : "配置";
      editBtn.disabled = busy;
      editBtn.addEventListener("click", () => {
        editingId = editingId === inst.id ? "" : inst.id;
        renderInstances();
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn sm danger";
      delBtn.textContent = "删除";
      delBtn.disabled = busy;
      delBtn.addEventListener("click", () => void deleteInstance(inst));

      actions.append(startOpenBtn, editBtn, delBtn);
    }

    top.append(titleGroup, actions);

    const meta = document.createElement("div");
    meta.className = "instance-meta";
    const metaItems = [
      `端口 ${inst.port}`,
      inst.resolution || "1440x900",
    ];
    if (inst.proxy_url) metaItems.push(`代理 ${inst.proxy_url}`);
    if (inst.timezone) metaItems.push(`TZ ${inst.timezone}`);
    if (inst.locale) metaItems.push(`LANG ${inst.locale}`);
    for (const text of metaItems) {
      const span = document.createElement("span");
      span.textContent = text;
      meta.appendChild(span);
    }

    card.append(top, meta);

    const exitLine = document.createElement("div");
    exitLine.className = "exit-line";
    applyExitLine(exitLine, exitIpCache.get(inst.id));
    card.appendChild(exitLine);

    const more = document.createElement("details");
    more.className = "more-box";
    const summary = document.createElement("summary");
    summary.textContent = inst.running
      ? "更多操作（分辨率 / 复制 / 日志 / 配置 / 删除）"
      : "更多操作（出口 IP / 日志 / ID）";
    const moreBody = document.createElement("div");
    moreBody.className = "more-body";

    const moreRow = document.createElement("div");
    moreRow.className = "control-row";

    if (inst.running) {
      const resLabel = document.createElement("label");
      resLabel.className = "field-inline";
      const resSpan = document.createElement("span");
      resSpan.textContent = "分辨率";
      const resSel = document.createElement("select");
      for (const preset of RESOLUTION_PRESETS) {
        const opt = document.createElement("option");
        opt.value = preset;
        opt.textContent = preset;
        resSel.appendChild(opt);
      }
      ensureResolutionOption(resSel, inst.resolution || "1440x900");
      resLabel.append(resSpan, resSel);

      const applyResBtn = document.createElement("button");
      applyResBtn.type = "button";
      applyResBtn.className = "btn sm";
      applyResBtn.textContent = "应用尺寸";
      applyResBtn.disabled = busy;
      applyResBtn.addEventListener("click", async () => {
        const [w, h] = resSel.value.split("x").map((n) => parseInt(n, 10));
        await runAction(async () => {
          await callTool("desktop_resize", { instance_id: inst.id, width: w, height: h });
          await notify(`${inst.name} 已切换分辨率为 ${w}x${h}`);
          await refreshOverview();
        });
      });

      const copyBtn = document.createElement("button");
      copyBtn.type = "button";
      copyBtn.className = "btn sm";
      copyBtn.textContent = "复制地址";
      copyBtn.disabled = busy || !inst.url;
      copyBtn.addEventListener("click", () => void copyText(inst.url, "已复制桌面地址"));

      const logsBtn = document.createElement("button");
      logsBtn.type = "button";
      logsBtn.className = "btn sm";
      logsBtn.textContent = "查看日志";
      logsBtn.disabled = busy;
      logsBtn.addEventListener("click", () => void showInstanceLogs(inst.id, inst.name));

      const editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "btn sm";
      editBtn.textContent = editingId === inst.id ? "收起配置" : "配置";
      editBtn.disabled = busy;
      editBtn.addEventListener("click", () => {
        editingId = editingId === inst.id ? "" : inst.id;
        renderInstances();
      });

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "btn sm danger";
      delBtn.textContent = "删除";
      delBtn.disabled = busy;
      delBtn.addEventListener("click", () => void deleteInstance(inst));

      moreRow.append(resLabel, applyResBtn, copyBtn, logsBtn, editBtn, delBtn);
    } else {
      const exitBtn = document.createElement("button");
      exitBtn.type = "button";
      exitBtn.className = "btn sm";
      exitBtn.textContent = "出口 IP 预检";
      exitBtn.disabled = busy;
      exitBtn.addEventListener("click", () => void probeInstanceExitIp(inst.id, inst.name));

      const logsBtn = document.createElement("button");
      logsBtn.type = "button";
      logsBtn.className = "btn sm";
      logsBtn.textContent = "查看日志";
      logsBtn.disabled = busy;
      logsBtn.addEventListener("click", () => void showInstanceLogs(inst.id, inst.name));

      const idSpan = document.createElement("span");
      idSpan.className = "meta-inline";
      idSpan.textContent = `ID: ${inst.id}`;

      moreRow.append(exitBtn, logsBtn, idSpan);
    }

    moreBody.appendChild(moreRow);
    more.append(summary, moreBody);
    card.appendChild(more);

    if (editingId === inst.id) {
      const box = document.createElement("div");
      box.className = "edit-box";

      const fName = document.createElement("label");
      fName.className = "field";
      const fNameLbl = document.createElement("span");
      fNameLbl.textContent = "桌面名称 *";
      const fNameInput = document.createElement("input");
      fNameInput.type = "text";
      fNameInput.value = inst.name;
      fNameInput.maxLength = 64;
      fName.append(fNameLbl, fNameInput);

      const fMode = document.createElement("label");
      fMode.className = "field";
      const fModeLbl = document.createElement("span");
      fModeLbl.textContent = "网络方式（下次启动生效）";
      const fModeSelect = document.createElement("select");
      for (const [val, label] of [
        ["shared", "共享当前网络"],
        ["netns_proxy", "独立代理（防泄露强隔离 · 推荐）"],
        ["env_proxy", "应用级环境变量代理"],
      ]) {
        const opt = document.createElement("option");
        opt.value = val;
        opt.textContent = label;
        fModeSelect.appendChild(opt);
      }
      fModeSelect.value = inst.network_mode || "shared";
      fMode.append(fModeLbl, fModeSelect);

      const fProxyWrap = document.createElement("div");
      fProxyWrap.className = "field field-wide";
      const fProxyLbl = document.createElement("span");
      const fProxyRow = document.createElement("div");
      fProxyRow.className = "input-with-btn";
      const fProxyInput = document.createElement("input");
      fProxyInput.type = "text";
      fProxyInput.value = inst.proxy_url || "";
      fProxyInput.maxLength = 512;
      fProxyInput.placeholder = "例如 socks5h://user:pass@127.0.0.1:1080";
      const fTestBtn = document.createElement("button");
      fTestBtn.type = "button";
      fTestBtn.className = "btn sm";
      fTestBtn.textContent = "测速并查出口";
      const fProxyHint = document.createElement("div");
      fProxyHint.className = "hint";
      fTestBtn.addEventListener("click", () => void testProxyUrl(fProxyInput.value, fProxyHint));
      fProxyRow.append(fProxyInput, fTestBtn);
      fProxyWrap.append(fProxyLbl, fProxyRow, fProxyHint);

      const fRes = document.createElement("label");
      fRes.className = "field";
      const fResLbl = document.createElement("span");
      fResLbl.textContent = "分辨率";
      const fResSelect = document.createElement("select");
      for (const r of RESOLUTION_PRESETS) {
        const opt = document.createElement("option");
        opt.value = r;
        opt.textContent = r;
        fResSelect.appendChild(opt);
      }
      ensureResolutionOption(fResSelect, inst.resolution || "1440x900");
      fRes.append(fResLbl, fResSelect);

      const fTz = document.createElement("label");
      fTz.className = "field";
      const fTzLbl = document.createElement("span");
      fTzLbl.textContent = "时区（TZ）";
      const fTzInput = document.createElement("input");
      fTzInput.type = "text";
      fTzInput.value = inst.timezone || "";
      fTzInput.maxLength = 64;
      fTzInput.placeholder = "留空默认，如 Asia/Tokyo";
      fTz.append(fTzLbl, fTzInput);

      const fLocale = document.createElement("label");
      fLocale.className = "field field-wide";
      const fLocaleLbl = document.createElement("span");
      fLocaleLbl.textContent = "语言（LANG）";
      const fLocaleInput = document.createElement("input");
      fLocaleInput.type = "text";
      fLocaleInput.value = inst.locale || "";
      fLocaleInput.maxLength = 32;
      fLocaleInput.placeholder = "留空默认，如 en_US.UTF-8";
      fLocale.append(fLocaleLbl, fLocaleInput);

      syncProxyFieldState(fModeSelect, fProxyWrap, fProxyInput, fTestBtn, fProxyLbl);
      fModeSelect.addEventListener("change", () => {
        syncProxyFieldState(fModeSelect, fProxyWrap, fProxyInput, fTestBtn, fProxyLbl);
      });

      const fActions = document.createElement("div");
      fActions.className = "form-actions field-wide";
      const saveBtn = document.createElement("button");
      saveBtn.type = "button";
      saveBtn.className = "btn sm primary";
      saveBtn.textContent = "保存配置";
      saveBtn.disabled = busy;
      fActions.appendChild(saveBtn);

      const submitEdit = async () => {
        const nextName = fNameInput.value.trim();
        const nextMode = fModeSelect.value;
        const nextProxy = nextMode === "shared" ? "" : fProxyInput.value.trim();
        if (!nextName) {
          setError("桌面名称不能为空");
          fNameInput.focus();
          return;
        }
        if (nextMode === "netns_proxy" && !nextProxy) {
          setError("强隔离代理模式必须填写代理地址");
          fProxyInput.focus();
          return;
        }
        await runAction(async () => {
          await callTool("instance_update", {
            instance_id: inst.id,
            name: nextName,
            network_mode: nextMode,
            proxy_url: nextProxy,
            resolution: fResSelect.value,
            timezone: fTzInput.value.trim(),
            locale: fLocaleInput.value.trim(),
          });
          editingId = "";
          await notify("桌面配置已更新");
          await refreshOverview();
        });
      };

      saveBtn.addEventListener("click", () => void submitEdit());
      bindEnterKey([fNameInput, fProxyInput, fTzInput, fLocaleInput], submitEdit);

      box.append(fName, fMode, fProxyWrap, fRes, fTz, fLocale, fActions);
      card.appendChild(box);
    }

    frag.appendChild(card);
  }
  elInstancesList.appendChild(frag);
}

function populateInstanceSelectors() {
  if (!overview) return;
  const all = [overview.default, ...(overview.instances || [])];
  for (const sel of [elAppsTarget, elAppimageTarget, elUninstallTarget]) {
    const previous = sel.value || savedState[sel.id] || "default";
    sel.innerHTML = "";
    for (const item of all) {
      const opt = document.createElement("option");
      opt.value = item.id;
      opt.textContent = `${item.name}${item.running ? "（运行中）" : "（未启动）"}`;
      sel.appendChild(opt);
    }
    if (all.some((item) => item.id === previous)) {
      sel.value = previous;
    }
  }
}

function renderManagedApps() {
  elRecommendedList.innerHTML = "";
  const recFrag = document.createDocumentFragment();
  for (const item of managedCache.recommended_apt || []) {
    const card = document.createElement("div");
    card.className = "rec-card";
    const info = document.createElement("div");
    info.className = "rec-info";
    const name = document.createElement("div");
    name.className = "rec-name";
    name.textContent = item.name;
    const desc = document.createElement("div");
    desc.className = "rec-desc";
    desc.textContent = `${item.package} · ${item.description}`;
    info.append(name, desc);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = item.installed ? "btn sm" : "btn sm primary";
    btn.textContent = item.installed ? "已安装" : "安装";
    btn.disabled = busy || item.installed;
    btn.addEventListener("click", () => void submitInstallJob({ kind: "apt", packages: [item.package] }));
    card.append(info, btn);
    recFrag.appendChild(card);
  }
  elRecommendedList.appendChild(recFrag);

  elManagedAppimageList.innerHTML = "";
  const appimages = managedCache.appimages || [];
  if (appimages.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = "当前桌面暂无受管 AppImage 应用";
    elManagedAppimageList.appendChild(empty);
    return;
  }
  const targetId = elUninstallTarget.value || "default";
  const appFrag = document.createDocumentFragment();
  for (const app of appimages) {
    const row = document.createElement("div");
    row.className = "managed-row";
    const info = document.createElement("div");
    info.className = "rec-info";
    const title = document.createElement("div");
    title.className = "rec-name";
    title.textContent = app.slug;
    const sub = document.createElement("div");
    sub.className = "rec-desc";
    sub.textContent = `${app.path}（${Math.max(1, Math.round((app.size_bytes || 0) / 1024))} KB）`;
    info.append(title, sub);

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn sm danger";
    btn.textContent = "卸载";
    btn.disabled = busy;
    btn.addEventListener("click", async () => {
      const ok = await confirmDialog({
        title: `卸载 AppImage「${app.slug}」`,
        message: `将从桌面 ${targetId} 移除该 AppImage 及快捷入口，确认继续？`,
        confirmLabel: "卸载",
        danger: true,
      });
      if (!ok?.confirmed) return;
      await submitUninstallJob({ kind: "appimage", target: app.slug, instance_id: targetId });
    });
    row.append(info, btn);
    appFrag.appendChild(row);
  }
  elManagedAppimageList.appendChild(appFrag);
}

function renderAppsList() {
  const query = elAppsSearch.value.trim().toLowerCase();
  const filtered = query
    ? appsCache.filter((app) =>
        app.name.toLowerCase().includes(query) ||
        app.id.toLowerCase().includes(query) ||
        (app.comment || "").toLowerCase().includes(query))
    : appsCache;
  elAppsCount.textContent = String(filtered.length);
  elAppsList.innerHTML = "";

  const targetId = elAppsTarget.value || "default";
  const all = overview ? [overview.default, ...(overview.instances || [])] : [];
  const targetState = all.find((x) => x.id === targetId);
  elAppsAutoWakeHint.hidden = Boolean(targetState?.running);

  if (filtered.length === 0) {
    const empty = document.createElement("div");
    empty.className = "empty";
    empty.textContent = query ? "没有匹配的应用" : "未发现可用的桌面应用条目";
    elAppsList.appendChild(empty);
    return;
  }

  const frag = document.createDocumentFragment();
  for (const app of filtered) {
    const card = document.createElement("div");
    card.className = "app-card";
    const info = document.createElement("div");
    info.className = "app-info";
    const name = document.createElement("div");
    name.className = "app-name";
    name.textContent = app.name;
    name.title = app.comment ? `${app.name} — ${app.comment}` : app.name;
    const idEl = document.createElement("div");
    idEl.className = "app-id";
    idEl.textContent = app.id;
    info.append(name, idEl);

    const launchBtn = document.createElement("button");
    launchBtn.type = "button";
    launchBtn.className = "btn sm";
    launchBtn.textContent = "启动";
    launchBtn.disabled = busy;
    launchBtn.addEventListener("click", () => void launchApp(targetId, app));

    card.append(info, launchBtn);
    frag.appendChild(card);
  }
  elAppsList.appendChild(frag);
}

function renderAll() {
  if (!overview) return;
  if (overview.version) {
    elVersionBadge.textContent = `纯插件 v${overview.version} · 零改源码`;
  }
  const deps = overview.dependencies;
  const warnings = [];
  if (deps && !deps.ready) {
    warnings.push(`缺少桌面运行依赖：${(deps.missing || []).join(", ")}`);
  }
  if (deps && !deps.netns_ready) {
    warnings.push(`缺少强隔离网络组件：${(deps.netns_missing || []).join(", ")}`);
  }
  if (warnings.length > 0) {
    elDep.hidden = false;
    elDepText.textContent = warnings.join("；");
  } else {
    elDep.hidden = true;
    elDepText.textContent = "";
  }
  syncProxyFieldState(elNewNetMode, elNewProxyWrap, elNewProxy, btnNewProxyTest, elNewProxyLabel);
  renderDefaultCard();
  renderInstances();
  populateInstanceSelectors();
  renderManagedApps();
  renderAppsList();
}

async function runAction(fn) {
  setBusy(true);
  setError("");
  renderAll();
  try {
    await fn();
    return true;
  } catch (err) {
    setError(err.message || "操作失败");
    await notify(err.message || "操作失败", "error");
    return false;
  } finally {
    setBusy(false);
    renderAll();
  }
}

async function refreshOverview() {
  overview = await callTool("desktop_overview", {});
  renderAll();
}

async function refreshApps() {
  const targetId = elAppsTarget.value || "default";
  const res = await callTool("apps_list", { instance_id: targetId });
  appsCache = res.apps || [];
  renderAppsList();
}

async function refreshManaged() {
  const targetId = elUninstallTarget.value || "default";
  managedCache = await callTool("apps_managed", { instance_id: targetId });
  renderManagedApps();
}

async function refreshAll(showError = true) {
  setBusy(true);
  if (showError) setError("");
  try {
    await refreshOverview();
    await Promise.all([refreshApps(), refreshManaged()]);
  } catch (err) {
    if (showError) setError(`读取状态失败: ${err.message}`);
  } finally {
    setBusy(false);
    renderAll();
  }
}

function renderJobStatus(job) {
  elJobBox.hidden = false;
  elJobSummary.textContent = job.summary || `任务 ${job.job_id}`;
  if (job.status === "succeeded") {
    elJobBadge.className = "badge ok";
    elJobBadge.textContent = "已完成";
  } else if (job.status === "failed") {
    elJobBadge.className = "badge err";
    elJobBadge.textContent = "失败";
  } else {
    elJobBadge.className = "badge accent";
    elJobBadge.textContent = "执行中";
  }
  elJobLog.textContent = job.log || (job.error ? `ERROR: ${job.error}` : "正在等待输出…");
  elJobLog.scrollTop = elJobLog.scrollHeight;
}

function stopJobPolling() {
  if (jobPollTimer !== null) {
    window.clearTimeout(jobPollTimer);
    jobPollTimer = null;
  }
}

function attachJob(job) {
  if (!job || !job.job_id) return;
  activeJobId = job.job_id;
  renderJobStatus(job);
  stopJobPolling();
  if (visible && job.status === "running") {
    jobPollTimer = window.setTimeout(() => void pollActiveJob(), 1200);
  }
}

async function pollActiveJob() {
  if (!activeJobId || !visible) return;
  try {
    const job = await callTool("job_status", { job_id: activeJobId, tail_lines: 80 });
    renderJobStatus(job);
    if (job.status === "running") {
      if (visible) {
        jobPollTimer = window.setTimeout(() => void pollActiveJob(), 2000);
      }
    } else {
      stopJobPolling();
      activeJobId = "";
      if (job.status === "succeeded") {
        await notify(`任务完成：${job.summary}`);
      } else {
        await notify(`任务失败：${job.error || job.summary}`, "error");
      }
      await Promise.all([refreshOverview(), refreshApps(), refreshManaged()]);
    }
  } catch (err) {
    stopJobPolling();
    setError(`查询后台任务状态失败: ${err.message}`);
  }
}

async function resumeRunningJobIfAny() {
  try {
    const res = await callTool("jobs_list", { limit: 10 });
    const running = (res.jobs || []).find((j) => j.status === "running");
    if (running) {
      attachJob(running);
      void pollActiveJob();
    }
  } catch {
    // 忽略首次历史任务探测错误
  }
}

async function submitInstallJob(payload) {
  return runAction(async () => {
    const job = await callTool("apps_install", payload);
    attachJob(job);
    await notify(`已提交后台任务：${job.summary}`);
  });
}

async function submitUninstallJob(payload) {
  return runAction(async () => {
    const job = await callTool("apps_uninstall", payload);
    attachJob(job);
    await notify(`已提交卸载任务：${job.summary}`);
  });
}

async function startAndOpenInstance(inst) {
  await runAction(async () => {
    const started = await callTool("desktop_start", {
      instance_id: inst.id,
      resolution: inst.resolution,
    });
    await refreshOverview();
    if (started?.url) {
      await openDesktopUrl(started.url);
    } else {
      await notify(`已启动 ${inst.name}`);
    }
  });
}

async function stopInstance(inst) {
  const confirmRes = await confirmDialog({
    title: `停止「${inst.name}」`,
    message: "停止后该桌面内尚未保存的窗口会话将会关闭，独立代理与隔离网络也会同步停止，确认继续？",
    confirmLabel: "停止",
    danger: true,
  });
  if (!confirmRes?.confirmed) return;
  await runAction(async () => {
    await callTool("desktop_stop", { instance_id: inst.id });
    await notify(`已停止 ${inst.name}`);
    await refreshOverview();
  });
}

async function deleteInstance(inst) {
  const confirmRes = await confirmDialog({
    title: `删除独立桌面「${inst.name}」`,
    message: "将停止该桌面及独立代理并从列表移除（独立 HOME 数据默认保留）。确认删除？",
    confirmLabel: "删除",
    danger: true,
  });
  if (!confirmRes?.confirmed) return;
  const purgeRes = await confirmDialog({
    title: `是否同时清理「${inst.name}」的数据目录？`,
    message: "选择「同时清理数据」将删除该桌面的独立配置与浏览器缓存；取消则仅移除列表项并保留数据。",
    confirmLabel: "同时清理数据",
    danger: true,
  });
  const removeProfile = Boolean(purgeRes?.confirmed);
  await runAction(async () => {
    await callTool("instance_delete", { instance_id: inst.id, remove_profile: removeProfile });
    if (editingId === inst.id) editingId = "";
    exitIpCache.delete(inst.id);
    await notify(removeProfile ? `已删除 ${inst.name} 并清理数据` : `已删除 ${inst.name}`);
    await refreshOverview();
  });
}

async function launchApp(instanceId, app) {
  await runAction(async () => {
    const res = await callTool("desktop_app", {
      action: "launch",
      target: instanceId,
      app: app.id,
      auto_start: true,
    });
    if (res?.auto_started) {
      await refreshOverview();
      await notify(`已自动唤醒桌面并启动 ${app.name}`);
      if (res.desktop_url) {
        await openDesktopUrl(res.desktop_url);
      }
    } else {
      await notify(`已在桌面启动 ${app.name}`);
    }
  });
}

function switchTab(tabName) {
  activeTab = tabName;
  for (const btn of document.querySelectorAll(".tab")) {
    const isActive = btn.dataset.tab === tabName;
    btn.classList.toggle("active", isActive);
    btn.setAttribute("aria-selected", isActive ? "true" : "false");
  }
  for (const panel of document.querySelectorAll(".tab-panel")) {
    panel.hidden = panel.id !== `panel-${tabName}`;
  }
  persistState({ activeTab });
}

elRefresh.addEventListener("click", () => void refreshAll(true));

btnInstallDeps.addEventListener("click", async () => {
  const ok = await confirmDialog({
    title: "一键补齐缺失依赖",
    message: "将通过后台 APT 任务安装缺失的 XFCE4、TigerVNC、websockify、noVNC 与网络隔离依赖，确认继续？",
    confirmLabel: "开始安装",
    danger: false,
  });
  if (!ok?.confirmed) return;
  await runAction(async () => {
    const job = await callTool("deps_install", {});
    attachJob(job);
    await notify("已提交依赖安装后台任务");
  });
});

btnDefaultPrimary.addEventListener("click", async () => {
  if (!overview) return;
  const d = overview.default;
  if (d.running && d.url) {
    await openDesktopUrl(d.url);
    return;
  }
  await runAction(async () => {
    const started = await callTool("desktop_start", {
      instance_id: "default",
      resolution: elDefaultRes.value,
    });
    await refreshOverview();
    if (started?.url) {
      await openDesktopUrl(started.url);
    } else {
      await notify("默认桌面已启动");
    }
  });
});

btnDefaultStop.addEventListener("click", async () => {
  if (!overview?.default?.running) return;
  const confirmRes = await confirmDialog({
    title: "停止默认桌面",
    message: "停止后当前桌面窗口将关闭，确认停止？",
    confirmLabel: "停止",
    danger: true,
  });
  if (!confirmRes?.confirmed) return;
  await runAction(async () => {
    await callTool("desktop_stop", { instance_id: "default" });
    await notify("默认桌面已停止");
    await refreshOverview();
  });
});

btnDefaultCopy.addEventListener("click", () => {
  if (overview?.default?.url) void copyText(overview.default.url, "已复制桌面地址");
});

btnDefaultExitIp.addEventListener("click", () => {
  void probeInstanceExitIp("default", "默认桌面");
});

btnDefaultLogs.addEventListener("click", () => {
  void showInstanceLogs("default", "默认桌面");
});

btnDefaultResize.addEventListener("click", async () => {
  const [w, h] = elDefaultRes.value.split("x").map((n) => parseInt(n, 10));
  await runAction(async () => {
    await callTool("desktop_resize", { instance_id: "default", width: w, height: h });
    await notify(`已切换分辨率为 ${w}x${h}`);
    await refreshOverview();
  });
});

btnExportConfig.addEventListener("click", () => {
  const jsonText = buildExportConfigJson();
  if (!jsonText) return;
  void copyText(jsonText, "已复制声明式配置 JSON（密码已自动打码，可供 desktop_apply / cage-xfce apply 使用）");
});

btnToggleCreate.addEventListener("click", () => {
  elCreatePanel.hidden = !elCreatePanel.hidden;
  if (!elCreatePanel.hidden) {
    if (overview?.settings?.default_resolution) {
      ensureResolutionOption(elNewRes, overview.settings.default_resolution);
    }
    elNewProxyHint.textContent = "";
    syncProxyFieldState(elNewNetMode, elNewProxyWrap, elNewProxy, btnNewProxyTest, elNewProxyLabel);
    elNewName.focus();
  }
});

elNewNetMode.addEventListener("change", () => {
  syncProxyFieldState(elNewNetMode, elNewProxyWrap, elNewProxy, btnNewProxyTest, elNewProxyLabel);
});

btnCancelCreate.addEventListener("click", () => {
  elCreatePanel.hidden = true;
});

btnNewProxyTest.addEventListener("click", () => {
  void testProxyUrl(elNewProxy.value, elNewProxyHint);
});

async function submitCreateInstance() {
  const name = elNewName.value.trim();
  const mode = elNewNetMode.value;
  const proxy = mode === "shared" ? "" : elNewProxy.value.trim();
  if (!name) {
    setError("请填写桌面名称");
    elNewName.focus();
    return;
  }
  if (mode === "netns_proxy" && !proxy) {
    setError("强隔离代理模式必须填写代理地址");
    elNewProxy.focus();
    return;
  }
  const ok = await runAction(async () => {
    await callTool("instance_create", {
      name,
      network_mode: mode,
      proxy_url: proxy,
      resolution: elNewRes.value,
      timezone: elNewTz.value.trim(),
      locale: elNewLocale.value.trim(),
    });
    await notify(`已创建独立桌面 ${name}`);
    await refreshOverview();
  });
  if (ok) {
    elNewName.value = "";
    elNewProxy.value = "";
    elNewTz.value = "";
    elNewLocale.value = "";
    elNewProxyHint.textContent = "";
    elCreatePanel.hidden = true;
  }
}

btnSubmitCreate.addEventListener("click", () => void submitCreateInstance());
bindEnterKey([elNewName, elNewProxy, elNewTz, elNewLocale], submitCreateInstance);

for (const tabBtn of document.querySelectorAll(".tab")) {
  tabBtn.addEventListener("click", () => {
    switchTab(tabBtn.dataset.tab);
  });
}

async function submitAptInstall() {
  const pkgs = elAptPackages.value.trim().split(/[\s,]+/).filter(Boolean);
  if (pkgs.length === 0) {
    setError("请先输入至少一个 Debian 软件包名");
    elAptPackages.focus();
    return;
  }
  const ok = await submitInstallJob({ kind: "apt", packages: pkgs });
  if (ok) elAptPackages.value = "";
}
btnAptInstall.addEventListener("click", () => void submitAptInstall());
bindEnterKey([elAptPackages], submitAptInstall);

async function submitDebInstall() {
  const src = elDebSource.value.trim();
  if (!src) {
    setError("请先输入 .deb 下载链接或本地绝对路径");
    elDebSource.focus();
    return;
  }
  const ok = await submitInstallJob({ kind: "deb", source: src });
  if (ok) elDebSource.value = "";
}
btnDebInstall.addEventListener("click", () => void submitDebInstall());
bindEnterKey([elDebSource], submitDebInstall);

async function submitAppimageInstall() {
  const slug = elAppimageSlug.value.trim();
  const src = elAppimageSource.value.trim();
  const targetId = elAppimageTarget.value || "default";
  if (!slug || !src) {
    setError("请填写应用标识和 AppImage 来源路径或链接");
    if (!slug) elAppimageSlug.focus();
    else elAppimageSource.focus();
    return;
  }
  const ok = await submitInstallJob({
    kind: "appimage",
    name: slug,
    source: src,
    instance_id: targetId,
    no_sandbox: Boolean(elAppimageNoSandbox.checked),
  });
  if (ok) {
    elAppimageSlug.value = "";
    elAppimageSource.value = "";
    elAppimageNoSandbox.checked = false;
  }
}
btnAppimageInstall.addEventListener("click", () => void submitAppimageInstall());
bindEnterKey([elAppimageSlug, elAppimageSource], submitAppimageInstall);

async function submitAptUninstall() {
  const pkg = elAptRemovePkg.value.trim();
  if (!pkg) {
    setError("请输入要卸载的 APT 软件包名");
    elAptRemovePkg.focus();
    return;
  }
  const okConfirm = await confirmDialog({
    title: `卸载 APT 软件包「${pkg}」`,
    message: `确认卸载 ${pkg}？核心桌面与网络隔离依赖及其级联卸载将被自动拦截。`,
    confirmLabel: "卸载",
    danger: true,
  });
  if (!okConfirm?.confirmed) return;
  const ok = await submitUninstallJob({ kind: "apt", target: pkg });
  if (ok) elAptRemovePkg.value = "";
}
btnAptUninstall.addEventListener("click", () => void submitAptUninstall());
bindEnterKey([elAptRemovePkg], submitAptUninstall);

btnJobClose.addEventListener("click", () => {
  elJobBox.hidden = true;
});

btnLogsClose.addEventListener("click", () => {
  elLogsCard.hidden = true;
});

elAppsTarget.addEventListener("change", () => {
  persistState({ "apps-target": elAppsTarget.value });
  void refreshApps();
});

elAppimageTarget.addEventListener("change", () => {
  persistState({ "appimage-target": elAppimageTarget.value });
});

elUninstallTarget.addEventListener("change", () => {
  persistState({ "uninstall-target": elUninstallTarget.value });
  void refreshManaged();
});

elAppsSearch.addEventListener("input", () => {
  if (searchDebounceTimer !== null) {
    window.clearTimeout(searchDebounceTimer);
  }
  searchDebounceTimer = window.setTimeout(() => {
    searchDebounceTimer = null;
    renderAppsList();
  }, 120);
});

async function bootstrap() {
  try {
    const init = await request("ui/initialize", { protocolVersion: 1 });
    applyTheme(init?.theme);
    if (init?.state && typeof init.state === "object") {
      savedState = { ...init.state };
      if (typeof savedState.activeTab === "string") {
        switchTab(savedState.activeTab);
      }
    }
  } catch (err) {
    setError(`初始化插件视图失败: ${err.message}`);
    return;
  }
  await refreshAll(true);
  await resumeRunningJobIfAny();
}

void bootstrap();
