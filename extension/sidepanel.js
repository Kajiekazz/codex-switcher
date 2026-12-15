// Side panel UI for Codex Switcher.
//
// Same 5 endpoints as the old Tampermonkey panel (/api/status, /api/quota,
// /api/snapshots, /api/accounts/import, /api/switch) plus a badge refresh ping
// to the service worker. Extension pages carry host permissions, so this file
// talks to 127.0.0.1 directly instead of going through the worker, which keeps
// the panel working while the MV3 worker is asleep.

const REFRESH_MS = 15000;
const QUOTA_POLL_MS = 1000;
// Theme follows the dashboard over SSE; the poll is only the fallback (and a
// slow safety net while the stream is healthy). 2 s polling is what made the
// panel look "one beat behind" the click.
const THEME_REFRESH_MS = 2000;
const THEME_SAFETY_MS = 30000;

const $ = (selector) => document.querySelector(selector);

let switchState = { switching: {}, current: null, snapshots: [] };
let panelClosed = false, panelGeneration = 0;
const panelReads = new Set();
let statusFlight = null, snapshotsFlight = null, quotaFlight = null, themeFlight = null;
let quotaTimer = null, quotaAgain = false, quotaForceAgain = false;
let quotaIdentity = null, quotaIdentityVersion = 0, quotaWaiting = null, quotaLast = null;
let badgeSample = "";

function panelVisible() { return !panelClosed && !document.hidden; }

function clearQuotaTimer() {
  if (quotaTimer !== null) clearTimeout(quotaTimer);
  quotaTimer = null;
}

function stopThemeStream() {
  if (themeSource) themeSource.close();
  themeSource = null;
  themeStreamLive = false;
}

function invalidatePanelReads() {
  panelGeneration++;
  clearQuotaTimer();
  quotaIdentityVersion++;
  quotaWaiting = null;
  for (const controller of panelReads) controller.abort();
}

function suspendPanel() {
  invalidatePanelReads();
  stopThemeStream();
}

function panelVisibilityChanged() {
  if (!panelVisible()) suspendPanel();
  else { startThemeStream(); refresh(); }
}

// The header badge follows the shipped manifest so it can never drift from
// chrome://extensions. Falls back to the static text when opened outside Chrome.
(function stampVersion() {
  const badge = document.getElementById("ver");
  if (!badge) return;
  try {
    const version = chrome.runtime.getManifest().version;
    if (version) badge.textContent = "v" + version;
  } catch (_) {
    /* not running as an extension */
  }
})();

async function api(method, path, body, timeoutMs) {
  const controller = new AbortController();
  const timer = setTimeout(() => { CodexLocalService.connectionFailed(); controller.abort(); }, timeoutMs || 8000);
  if (method === "GET") panelReads.add(controller);
  let response, text;
  try {
    response = await CodexLocalService.fetch(path, {
      method,
      headers: body === undefined ? {} : { "Content-Type": "application/json" },
      body: body === undefined ? undefined : JSON.stringify(body),
      signal: controller.signal,
      cache: "no-store",
    });
    text = await response.text();
  } catch (error) {
    throw new Error(error && error.name === "AbortError" ? "本地服务超时" :
      method === "GET" ? "本地服务未连接，请检查连接设置" : "连接中断，操作结果未确认，请先刷新核对后再操作");
  } finally {
    clearTimeout(timer);
    panelReads.delete(controller);
  }
  let data = {};
  try { data = text ? JSON.parse(text) : {}; }
  catch (_) { data = { raw: text }; }
  if (!response.ok) {
    const err = new Error(data.message || "HTTP " + response.status);
    err.data = data;
    err.status = response.status;
    throw err;
  }
  return data;
}

const apiGet = (path, timeoutMs) => api("GET", path, undefined, timeoutMs);
const apiPost = (path, body, timeoutMs) => api("POST", path, body, timeoutMs);

// The side panel runs on chrome-extension://, a different origin from the
// dashboard, so localStorage cannot be shared. The dashboard pushes its theme
// to /api/theme and this reads it back — i.e. the panel always looks like the
// main panel. `auto` defers to the OS.
const SYSTEM_DARK = window.matchMedia("(prefers-color-scheme: dark)");
const THEME_CACHE_KEY = "codex-sidepanel-theme";

function applyThemeName(name) {
  const dark = name === "dark" || (name === "auto" && SYSTEM_DARK.matches);
  const root = document.documentElement;
  if (root.classList.contains("dark") !== dark) {
    root.classList.toggle("dark", dark);
  }
  root.dataset.theme = name || "";
  try {
    localStorage.setItem(THEME_CACHE_KEY, name || "");
  } catch (_) {
    /* private mode: the head bootstrap just starts light */
  }
}

async function syncTheme() {
  if (!panelVisible()) return;
  if (themeFlight) return themeFlight;
  const generation = panelGeneration;
  themeFlight = (async () => {
    try {
      const payload = await apiGet("/api/theme", 4000);
      if (panelVisible() && generation === panelGeneration) { applyThemeState(payload); startThemeStream(); }
    } catch (_) {
      /* service offline: keep the current class instead of flashing */
    } finally {
      themeFlight = null;
      if (generation !== panelGeneration && panelVisible()) syncTheme();
    }
  })();
  return themeFlight;
}

function applyThemeState(payload) {
  const theme = (payload && payload.theme) || "light";
  const root = document.documentElement;
  if (root.dataset.theme === theme && root.classList.contains("dark") ===
      (theme === "dark" || (theme === "auto" && SYSTEM_DARK.matches))) {
    return;
  }
  applyThemeName(theme);
}

// Server-sent events from the local service: the moment the dashboard saves a
// theme, every open side panel repaints (< 50 ms on localhost). EventSource
// reconnects by itself; `themeStreamLive` only decides whether the fallback
// poll runs often or rarely.
let themeStreamLive = false;
let themeSource = null;
let themeStartFlight = null;

function startThemeStream() {
  if (!panelVisible() || themeSource || typeof EventSource === "undefined") return;
  if (themeStartFlight) return themeStartFlight;
  themeStartFlight = (async () => {
    try {
      const address = await CodexLocalService.resolve();
      if (!panelVisible() || themeSource) return;
      const source = themeSource = new EventSource(address + "/api/theme/events");
      source.onopen = () => { if (themeSource === source) themeStreamLive = true; };
      source.onmessage = event => {
        if (themeSource !== source || !panelVisible()) return;
        try { applyThemeState(JSON.parse(event.data)); } catch (_) {}
      };
      source.onerror = () => {
        // Close the old endpoint instead of reconnecting to it indefinitely.
        // The fallback theme read will discover a moved service if necessary.
        if (themeSource === source) stopThemeStream();
      };
    } catch (_) {
      themeStreamLive = false;
    } finally {
      themeStartFlight = null;
    }
  })();
  return themeStartFlight;
}

CodexLocalService.onChange(address => {
  $("#serviceCurrent").textContent = "当前连接：" + address;
  stopThemeStream();
  startThemeStream();
});

SYSTEM_DARK.addEventListener("change", () => {
  if (document.documentElement.dataset.theme === "auto") applyThemeName("auto");
});

function setConn(ok, text) {
  $("#dot").classList.toggle("online", !!ok);
  $("#dot").classList.toggle("offline", !ok);
  $("#conn").textContent = text;
}

function barColor(remaining) {
  if (remaining === null || remaining === undefined) return "";
  if (remaining < 20) return "bad";
  if (remaining < 50) return "warn";
  return "";
}

function fmtReset(epochSeconds) {
  if (!epochSeconds) return "";
  const when = new Date(epochSeconds * 1000);
  const diffMinutes = Math.round((when.getTime() - Date.now()) / 60000);
  const clock = when.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (diffMinutes <= 0) return "即将重置";
  if (diffMinutes < 60) return `${diffMinutes} 分钟后重置（${clock}）`;
  if (diffMinutes < 60 * 36) return `${Math.round(diffMinutes / 60)} 小时后重置（${clock}）`;
  return `${Math.round(diffMinutes / 1440)} 天后重置`;
}

function profileRef(profile) {
  return profile.profile_id || profile.email || "";
}

function planLabel(plan) {
  const value = typeof plan === "string" ? plan.trim() : "";
  const labels = {
    free: "Free", go: "Go", plus: "Plus", pro: "Pro (More)", prolite: "Pro", promax: "Pro (Max)",
    team: "Team", business: "Business",
    self_serve_business_prolite: "Business（ProLite）",
    self_serve_business_usage_based: "Business（按量）",
    ent26: "Enterprise", enterprise: "Enterprise", hc: "Enterprise",
    enterprise_cbp_automation: "Enterprise (Automation)",
    enterprise_cbp_usage_based: "Enterprise CBP Usage Based",
    edu: "Edu", education: "Edu", edu_plus: "Edu Plus", edu_pro: "Edu Pro"
  };
  const key = value.toLowerCase();
  return Object.prototype.hasOwnProperty.call(labels, key) ? labels[key] : value || "—";
}

function profileIdentityType(profile = {}) {
  if (profile.identity_type === "team" || profile.identity_type === "personal") return profile.identity_type;
  // Compatibility with services that predate the explicit identity field.
  return ["team", "business", "enterprise", "edu", "education", "self_serve_business_prolite",
    "self_serve_business_usage_based", "ent26", "enterprise_cbp_automation", "enterprise_cbp_usage_based"]
    .includes(String(profile.plan || "").trim().toLowerCase()) ? "team" : "personal";
}

function workspaceLabel(profile) {
  const workspace = profile.workspace_id || profile.account_id;
  const team = profileIdentityType(profile) === "team";
  return profile.workspace_name || (team ? "Team 工作区" : "个人空间") +
    (workspace ? " · " + String(workspace).slice(0, 8) : "");
}

function isCurrentProfile(profile, current) {
  if (typeof profile.is_current === "boolean") return profile.is_current;
  if (profile.profile_id && current.profile_id) return profile.profile_id === current.profile_id;
  if ((profile.workspace_id || profile.account_id || "") !== (current.workspace_id || current.account_id || "")) return false;
  if (profile.user_id && current.user_id) return profile.user_id === current.user_id;
  return !!profile.email && String(profile.email).toLowerCase() === String(current.email || "").toLowerCase();
}

function renderStatus(status) {
  setConn(true, "本地服务在线");
  const auth = status.auth || {};
  const sw = status.switching || {};
  if (auth.logged_in) {
    const who = auth.name || "";
    $("#account").textContent = (who || auth.email || "未知账号") + (auth.plan ? " · " + planLabel(auth.plan) : "") +
      " · " + workspaceLabel(auth);
    const mail = $("#accountMail");
    mail.textContent = auth.name ? auth.email || "" : "";
    mail.hidden = !auth.name;
    $("#account").title = auth.account_id || "";
  } else {
    $("#account").textContent = "未检测到已登录账号";
    $("#accountMail").textContent = "";
    $("#account").title = "";
  }
  const badge = $("#switchBadge");
  badge.textContent = sw.enabled ? "可切换账号" : "暂不可切换";
  badge.className = "badge" + (sw.enabled ? " ok" : "");
  badge.title = sw.message || "";
  const total = status.accounts ? status.accounts.total : 0;
  $("#poolBadge").textContent = "账号池 " + total + " 个";
}

function renderQuota(payload) {
  const quota = payload.quota || {};
  const five = quota.primary_window || null;
  const week = quota.secondary_window || null;

  const paint = (label, win, barEl, textEl) => {
    if (!win || typeof win.used_percent !== "number") {
      barEl.style.width = "0%";
      barEl.className = "";
      textEl.textContent = "—";
      return null;
    }
    const remaining = Math.max(0, Math.min(100, 100 - win.used_percent));
    // The bar fills with what is LEFT, so a full bar always means "plenty".
    barEl.style.width = remaining + "%";
    barEl.className = barColor(remaining);
    textEl.textContent = `剩 ${remaining}% · ${fmtReset(win.reset_at)}`;
    return remaining;
  };

  const fiveLeft = paint("5h", five, $("#bar5h"), $("#quota5h"));
  const weekLeft = paint("7d", week, $("#bar7d"), $("#quota7d"));

  const hint = $("#quotaHint");
  const credits = quota.reset_credits || {};
  const creditText = credits.known === false
    ? ""
    : Number(credits.applicable_available_count || credits.available_count || 0) > 0
      ? ` · 重置券 ${Number(credits.applicable_available_count || credits.available_count)} 张`
      : "";
  if (quota.pending && !quota.ok) {
    hint.textContent = "正在读取额度…";
  } else if (!quota.ok) {
    hint.textContent = "额度不可用" + (quota.error ? "（" + quota.error + "）" : "") + "，徽章显示 ?";
  } else if (quota.limit_reached) {
    hint.textContent = "当前额度已用尽，可切换到有额度的账号。" + creditText;
  } else if (fiveLeft !== null) {
    hint.textContent = `主窗口剩余 ${fiveLeft}%（显示于工具栏徽章）` + (weekLeft === null ? "" : `，次窗口剩余 ${weekLeft}%`) + creditText;
  } else {
    hint.textContent = "工具栏徽章显示主窗口剩余额度。" + creditText;
  }
  const sample = Date.parse(quota.fetched_at || "");
  if (Number.isFinite(sample)) hint.textContent += " · 更新于 " + new Date(sample).toLocaleTimeString();
  if (quota.pending || quota.refreshing) hint.textContent += quota.ok ? " · 正在更新" : "";
  else if (quota.refresh_error) hint.textContent += " · 更新失败，保留上次结果";
  else if (quota.stale && quota.ok) hint.textContent += " · 上次结果";
}

function quotaMatchesCurrent(quota) {
  if (!quotaIdentity || !quotaIdentity.logged_in) return false;
  if (quota.profile_id && quotaIdentity.profile_id) return quota.profile_id === quotaIdentity.profile_id;
  return isCurrentProfile(quota, quotaIdentity);
}

function acceptQuota(payload) {
  if (!panelVisible()) return;
  let quota = payload.quota || {};
  if (!quotaIdentity) { quotaWaiting = payload; return; }
  if (!quotaMatchesCurrent(quota)) { refreshStatus(); return; }
  const sample = Date.parse(quota.fetched_at || "");
  const previous = Date.parse(quotaLast && quotaLast.fetched_at || "");
  // Cache reads preserve the upstream sample timestamp; a late older sample
  // cannot replace a newer value for the same identity.
  if (Number.isFinite(sample) && Number.isFinite(previous) && sample < previous) return;
  if (quota.pending && !quota.ok && !quota.fetched_at && quotaLast && quotaLast.ok) {
    quota = { ...quotaLast, pending: true, refreshing: quota.refreshing, stale: true };
  }
  quotaLast = quota;
  renderQuota({ ...payload, quota });
  const badgeKey = profileRef(quotaIdentity) + ":" + (quota.fetched_at || "");
  if (quota.ok && quota.fetched_at && badgeKey !== badgeSample) {
    badgeSample = badgeKey;
    pingBadge();
  }
  clearQuotaTimer();
  if (quota.pending || quota.refreshing) {
    quotaTimer = setTimeout(() => { quotaTimer = null; refreshQuota(); }, QUOTA_POLL_MS);
  }
}

function setQuotaIdentity(auth) {
  const previous = quotaIdentity;
  quotaIdentity = auth || {};
  if (!previous || !isCurrentProfile(quotaIdentity, previous) || !!previous.logged_in !== !!quotaIdentity.logged_in) {
    quotaIdentityVersion++;
    quotaLast = null;
    clearQuotaTimer();
    renderQuota({ quota: { ok: false, pending: !!quotaIdentity.logged_in,
      error: quotaIdentity.logged_in ? null : "not_logged_in" } });
    const waiting = quotaWaiting;
    quotaWaiting = null;
    if (waiting && quotaMatchesCurrent(waiting.quota || {})) acceptQuota(waiting);
    else if (quotaIdentity.logged_in) {
      if (quotaFlight) quotaAgain = true;
      else refreshQuota();
    }
  }
}

async function refreshQuota(force = false) {
  if (!panelVisible()) return;
  if (quotaFlight) {
    if (force === true) { quotaAgain = true; quotaForceAgain = true; }
    return quotaFlight;
  }
  clearQuotaTimer();
  const version = quotaIdentityVersion;
  const requestedIdentity = quotaIdentity;
  quotaFlight = (async () => {
    try {
      const payload = await apiGet("/api/quota?background=1" + (force === true ? "&force=1" : ""));
      if (!panelVisible()) return;
      if (version !== quotaIdentityVersion && quotaIdentity) {
        if (!requestedIdentity && quotaMatchesCurrent(payload.quota || {})) {
          if (!quotaForceAgain) quotaAgain = false;
        } else {
          quotaAgain = !!quotaIdentity.logged_in;
          return;
        }
      }
      acceptQuota(payload);
    } catch (_) {
      if (panelVisible() && version === quotaIdentityVersion) {
        if (quotaLast && quotaLast.ok) renderQuota({ quota: { ...quotaLast, pending: false, refreshing: false, refresh_error: { error: "network_error" } } });
        else $("#quotaHint").textContent = "额度读取失败，可点击刷新重试。";
      }
    } finally {
      quotaFlight = null;
      if (quotaAgain && panelVisible()) {
        const retryForce = quotaForceAgain;
        quotaAgain = false;
        quotaForceAgain = false;
        refreshQuota(retryForce);
      }
    }
  })();
  return quotaFlight;
}

function updateSwitchButton() {
  const enabled = !!(switchState.switching && switchState.switching.enabled);
  $("#switchBtn").disabled = !enabled || !$("#switchTarget").value || !$("#switchConfirm").checked;
}

function renderSwitch(data) {
  switchState = data || { switching: {}, current: null, snapshots: [] };
  const sw = switchState.switching || {};
  const current = switchState.current || {};
  const snapshots = (switchState.snapshots || []).filter(
    (item) => item.email && item.in_pool !== false && !item.identity_error && !isCurrentProfile(item, current)
  );
  const enabled = !!sw.enabled;
  const toggle = $("#switchToggle");
  toggle.disabled = !enabled;
  toggle.title = sw.message || "";
  const previous = $("#switchTarget").value;
  const select = $("#switchTarget");
  select.textContent = "";
  if (!snapshots.length) {
    select.appendChild(new Option(enabled ? "暂无已授权账号" : "暂不可切换", ""));
  } else {
    snapshots.forEach((item) => {
      const label =
        (item.name ? item.name + " · " : "") +
        (item.email_masked || item.email) +
        (item.plan ? " · " + planLabel(item.plan) : "") +
        " · " + workspaceLabel(item) +
        (item.expired ? " · 凭据过期" : "");
      select.appendChild(new Option(label, profileRef(item)));
    });
    if (snapshots.some((item) => profileRef(item) === previous)) select.value = previous;
  }
  if (previous && previous !== select.value) $("#switchConfirm").checked = false;
  const badge = $("#switchBadge");
  badge.textContent = enabled ? "可切换账号" : "暂不可切换";
  badge.className = "badge" + (enabled ? " ok" : "");
  badge.title = sw.message || "";
  updateSwitchButton();
}

async function refreshSnapshots() {
  if (!panelVisible()) return;
  if (snapshotsFlight) return snapshotsFlight;
  const generation = panelGeneration;
  snapshotsFlight = (async () => {
    try {
      const data = await apiGet("/api/snapshots");
      if (panelVisible() && generation === panelGeneration) renderSwitch(data);
    } catch (_) {
      /* the switch select simply keeps its previous options */
    } finally {
      snapshotsFlight = null;
      if (generation !== panelGeneration && panelVisible()) refreshSnapshots();
    }
  })();
  return snapshotsFlight;
}

function pingBadge() {
  try {
    chrome.runtime.sendMessage({ type: "cs-refresh-badge" }, () => {
      void chrome.runtime.lastError;
    });
  } catch (_) {
    /* worker asleep or extension reloaded; the 1-minute alarm covers it */
  }
}

async function refreshStatus() {
  if (!panelVisible()) return;
  if (statusFlight) return statusFlight;
  const generation = panelGeneration;
  statusFlight = (async () => {
    try {
      const status = await apiGet("/api/status");
      if (!status?.auth || typeof status.auth !== "object") throw new Error("本地状态不完整");
      if (!panelVisible() || generation !== panelGeneration) return;
      renderStatus(status);
      setQuotaIdentity(status.auth);
    } catch (error) {
      if (!panelVisible() || generation !== panelGeneration) return;
      const online = await CodexLocalService.isResponsive();
      if (!panelVisible() || generation !== panelGeneration) return;
      $("#switchConfirm").checked = false;
      updateSwitchButton();
      if (online) {
        setConn(true, "服务在线，状态暂未刷新");
        return;
      }
      setConn(false, error.message || "本地服务离线");
      $("#account").textContent = "请打开 Codex Switcher";
      $("#accountMail").textContent = "";
      $("#poolBadge").textContent = "账号池 —";
      $("#switchBadge").textContent = "切号状态未知";
      $("#switchBadge").className = "badge plain";
    } finally {
      statusFlight = null;
      if (generation !== panelGeneration && panelVisible()) refreshStatus();
    }
  })();
  return statusFlight;
}

async function refresh(force = false) {
  if (!panelVisible()) return;
  // Each endpoint paints when it arrives. A slow quota or account cannot
  // hold the current identity, switch targets, or theme behind it.
  return Promise.allSettled([syncTheme(), refreshStatus(), refreshSnapshots(), refreshQuota(force === true)]);
}

async function doSwitch() {
  const email = $("#switchTarget").value;
  const profile = (switchState.snapshots || []).find(item => profileRef(item) === email);
  const label = profile ? (profile.email_masked || profile.email) + " · " + workspaceLabel(profile) : email;
  const msg = $("#switchMsg");
  if (!email) {
    msg.className = "msg bad";
    msg.textContent = "先选择目标账号";
    return;
  }
  if (!$("#switchConfirm").checked) {
    msg.className = "msg bad";
    msg.textContent = "先勾选确认";
    return;
  }
  if (
    !window.confirm(
      "确认切换到以下账号或工作区？\n" +
        label +
        "\n\n桌面端重启后使用新账号。若已开启切号后重启，正在运行的会话和工具命令会中断。"
    )
  ) {
    return;
  }
  msg.className = "msg";
  msg.textContent = "切换中…";
  $("#switchBtn").disabled = true;
  try {
    const data = await apiPost("/api/switch", {
      ...(profile && profile.profile_id ? { profile_id: profile.profile_id } : { email }), confirm: true,
    }, 30000);
    const sw = data.switch || {};
    msg.className = "msg ok";
    msg.textContent =
      "已切换：" + (sw.previous_email || "—") + " → " + sw.target_email +
      (sw.target_profile_id ? " · " + workspaceLabel({ workspace_name: sw.target_workspace_name,
        account_id: sw.target_account_id, plan: sw.target_plan }) : "") +
      (sw.warning ? "\n" + sw.warning : "");
    $("#switchConfirm").checked = false;
    invalidatePanelReads();
    quotaIdentity = null;
    quotaLast = null;
    await refresh();
  } catch (error) {
    msg.className = "msg bad";
    msg.textContent =
      "切换失败：" + (error.message || "未知错误") +
      (error.data && error.data.detail ? "\n" + error.data.detail : "");
  } finally {
    updateSwitchButton();
  }
}

async function doImport() {
  const text = $("#importText").value;
  const msg = $("#importMsg");
  if (!text.trim()) {
    msg.className = "msg bad";
    msg.textContent = "先粘贴账号。";
    return;
  }
  msg.className = "msg";
  msg.textContent = "导入中…";
  try {
    const identity_type = $("#importIdentity").value || "personal";
    const result = await apiPost("/api/accounts/import", { text, identity_type }, 60000);
    msg.className = "msg ok";
    msg.textContent =
      "导入完成：新增 " + result.inserted + "，更新 " + result.updated +
      (result.errors && result.errors.length ? "，错误 " + result.errors.length : "") +
      (result.login_queued && result.login_queued.length
        ? "\n已自动排队登录 " + result.login_queued.length + " 个"
        : "");
    await refresh();
  } catch (error) {
    msg.className = "msg bad";
    msg.textContent = "导入失败：" + (error.message || "未知错误");
  }
}

$("#refreshBtn").addEventListener("click", () => refresh(true));
$("#importToggle").addEventListener("click", () => {
  const box = $("#importBox");
  box.hidden = !box.hidden;
  if (!box.hidden) $("#importText").focus();
});
$("#importCancel").addEventListener("click", () => {
  $("#importBox").hidden = true;
  $("#importMsg").textContent = "";
});
$("#importBtn").addEventListener("click", doImport);
$("#switchToggle").addEventListener("click", () => {
  const box = $("#switchBox");
  box.hidden = !box.hidden;
  if (!box.hidden) refreshSnapshots();
});
$("#switchCancel").addEventListener("click", () => {
  $("#switchBox").hidden = true;
  $("#switchMsg").textContent = "";
});
$("#switchBtn").addEventListener("click", doSwitch);
$("#switchTarget").addEventListener("change", () => {
  $("#switchConfirm").checked = false;
  updateSwitchButton();
});
$("#switchConfirm").addEventListener("change", updateSwitchButton);
$("#dashboardBtn").addEventListener("click", async () => {
  try { chrome.tabs.create({ url: await CodexLocalService.resolve() + "/" }); }
  catch (error) { setConn(false, error.message); }
});

async function connectService() {
  const button = $("#serviceConnect"), message = $("#serviceMsg");
  button.disabled = true;
  message.className = "msg";
  message.textContent = "正在连接…";
  suspendPanel();
  try {
    const address = await CodexLocalService.setAddress($("#serviceAddress").value);
    quotaIdentity = null; quotaLast = null; badgeSample = "";
    message.className = "msg ok";
    message.textContent = "已连接 " + address;
    await refresh();
  } catch (error) {
    message.className = "msg bad";
    message.textContent = error.message || "连接失败";
    setConn(false, "未连接");
  } finally { button.disabled = false; }
}

$("#serviceConnect").addEventListener("click", connectService);

async function initConnectionSettings() {
  const settings = await CodexLocalService.settings();
  $("#serviceAddress").value = settings.address;
  $("#serviceCurrent").textContent = settings.current ? "最近连接：" + settings.current : "自动查找本地服务";
}

async function initNotifyToggle() {
  try {
    const stored = await chrome.storage.local.get({ notify_on_exhausted: true });
    $("#notifyToggle").checked = !!stored.notify_on_exhausted;
  } catch (_) {
    $("#notifyToggle").checked = true;
  }
  $("#notifyToggle").addEventListener("change", (event) => {
    try {
      chrome.runtime.sendMessage(
        { type: "cs-set-notify", enabled: event.target.checked },
        () => void chrome.runtime.lastError
      );
    } catch (_) {}
  });
}

initNotifyToggle();
initConnectionSettings();
syncTheme();
startThemeStream();
refresh();
setInterval(refresh, REFRESH_MS);
// Push first, poll second: when the stream is up this timer is a slow safety
// net; when it is down (service restart) the panel falls back to 2 s polling.
setInterval(() => {
  if (!themeStreamLive) syncTheme();
}, THEME_REFRESH_MS);
setInterval(() => {
  if (themeStreamLive) syncTheme();
}, THEME_SAFETY_MS);
document.addEventListener("visibilitychange", panelVisibilityChanged);
window.addEventListener("pagehide", () => { panelClosed = true; suspendPanel(); });
