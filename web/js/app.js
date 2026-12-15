import { escapeHtml, formatInlineMarkdown, renderCleanMarkdown } from "./markdown.js";
import { closeActiveCustomSelect, enhanceCustomSelects } from "./custom-select.js";
import { renderInteractiveMermaid } from "./mermaid-renderer.js";

const state = {
  view: "discover",
  inputMode: "requirement",
  discoverResults: [],
  discoverRefFilter: "",
  currentRequirement: "",
  libraryRepos: [],
  selectedCompare: new Set(),
  currentComparison: null,
  activeDrawerRepo: null,
  activeDrawerTab: "overview",
  activeFilePreview: null,
  fileTreeQuery: "",
  attachedFiles: new Set(),
  qaHistory: [],
  repoAnalysisHistory: [],
  readmeRawMode: false,
  diagramRawMode: false,
  diagramMode: "architecture",
  activeCodeGraph: null,
  isBuildingGraph: false,
  isLoadingSlice: false,
  activeGraphSlice: null,
  isStreaming: false,
  abortController: null,
  config: null,
  mcpInfo: null,
  libraryReqSeq: 0,
  lastFocusedEl: null,
};

const DEFAULT_TAGS = ["待验证", "核心复用", "架构参考", "已选用"];

const PROVIDER_PRESETS = {
  openai: { base: "https://api.openai.com/v1", model: "gpt-4o-mini" },
  deepseek: { base: "https://api.deepseek.com/v1", model: "deepseek-chat" },
  dashscope: { base: "https://dashscope.aliyuncs.com/compatible-mode/v1", model: "qwen-plus" },
  openrouter: { base: "https://openrouter.ai/api/v1", model: "openai/gpt-4o-mini" },
  ollama: { base: "http://localhost:11434/v1", model: "qwen2.5:14b" },
};

const $ = (id) => document.getElementById(id);

function formatStars(num) {
  if (num >= 1000) return `${(num / 1000).toFixed(1)}k`;
  return String(num);
}

function debounce(fn, waitMs) {
  let timer = null;
  return (...args) => {
    clearTimeout(timer);
    timer = setTimeout(() => fn(...args), waitMs);
  };
}

let toastTimer = null;
function showToast(msg) {
  const el = $("toast");
  el.textContent = msg;
  el.classList.remove("is-hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("is-hidden"), 2800);
}

function showError(msg) {
  const el = $("error-banner");
  if (!msg) {
    el.classList.add("is-hidden");
    el.textContent = "";
    return;
  }
  el.textContent = msg;
  el.classList.remove("is-hidden");
}

function showFallbackNotice(msg) {
  const el = $("fallback-banner");
  if (!msg) {
    el.classList.add("is-hidden");
    el.textContent = "";
    return;
  }
  el.textContent = msg;
  el.classList.remove("is-hidden");
}

function encodeRepoPath(fullName) {
  const [owner, repo] = fullName.split("/");
  return `${encodeURIComponent(owner)}/${encodeURIComponent(repo)}`;
}

async function copyTextToClipboard(text, successMsg = "已复制到剪贴板") {
  try {
    await navigator.clipboard.writeText(text);
    showToast(successMsg);
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    showToast(successMsg);
  }
}

function syncBodyScrollLock() {
  const drawerOpen = !$("drawer-backdrop").classList.contains("is-hidden");
  const modalOpen = !$("settings-backdrop").classList.contains("is-hidden");
  document.body.classList.toggle("is-modal-open", drawerOpen || modalOpen);
}

// ---- Navigation ----
function switchView(viewName) {
  state.view = viewName;
  document.querySelectorAll(".nav-link").forEach((btn) => {
    btn.classList.toggle("is-active", btn.dataset.view === viewName);
  });
  document.querySelectorAll(".view").forEach((sec) => {
    sec.classList.toggle("is-active", sec.id === `view-${viewName}`);
  });
  if (viewName === "library") {
    loadLibrary();
  } else if (viewName === "compare") {
    renderCompareSelection();
    loadCompareQuickPick();
    loadPastComparisons();
  }
}

function switchInputMode(mode) {
  state.inputMode = mode;
  document.querySelectorAll(".segment-btn").forEach((btn) => {
    const active = btn.dataset.inputMode === mode;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", active ? "true" : "false");
  });
  $("discover-form").classList.toggle("is-hidden", mode !== "requirement");
  $("direct-form").classList.toggle("is-hidden", mode !== "direct");
}

// ---- Health, Stats & Settings ----
async function refreshLibraryCount() {
  try {
    const resp = await fetch("/api/stats");
    if (!resp.ok) return;
    const stats = await resp.json();
    $("library-count").textContent = String(stats.library_count ?? 0);
  } catch {
    // ignore
  }
}

async function loadSystemStatus(refreshQuota = false) {
  try {
    const url = refreshQuota ? "/api/health?refresh_quota=true" : "/api/health";
    const resp = await fetch(url);
    if (!resp.ok) return;
    const data = await resp.json();
    state.config = data.config;
    state.mcpInfo = data.mcp || null;

    if (data.stats && typeof data.stats.library_count === "number") {
      $("library-count").textContent = String(data.stats.library_count);
    }

    const indicator = $("mode-indicator");
    const label = $("mode-label");
    if (data.config.analysis_mode === "llm") {
      indicator.classList.add("is-llm");
      label.textContent = `AI 深度模式 (${data.config.llm_model})`;
    } else {
      indicator.classList.remove("is-llm");
      label.textContent = "规则分析模式";
    }

    const rl = data.github_rate_limit || {};
    const box = $("rate-limit-box");
    if (rl.core_remaining !== null && rl.core_remaining !== undefined) {
      box.innerHTML = `GitHub API 剩余额度：核心请求 <strong>${rl.core_remaining}/${rl.core_limit}</strong>，搜索请求 <strong>${rl.search_remaining ?? "-"}/${rl.search_limit ?? "-"}</strong>（README 与依赖文件优先走免额度通道）`;
    } else {
      box.textContent = "暂无法获取 GitHub API 剩余额度，请检查网络或配置 Token。";
    }
  } catch {
    $("mode-label").textContent = "连接中";
  }
}

async function openSettingsModal() {
  state.lastFocusedEl = document.activeElement;
  $("settings-backdrop").classList.remove("is-hidden");
  $("settings-test-result").classList.add("is-hidden");
  const mcpUrlEl = $("mcp-http-url");
  if (mcpUrlEl) mcpUrlEl.textContent = `${window.location.origin}/mcp`;
  syncBodyScrollLock();
  $("settings-close").focus();

  loadSystemStatus(true);
  try {
    const resp = await fetch("/api/settings");
    const cfg = await resp.json();
    $("cfg-github-token").value = "";
    $("cfg-llm-key").value = "";
    $("cfg-llm-base").value = cfg.llm_api_base || "https://api.openai.com/v1";
    $("cfg-llm-model").value = cfg.llm_model || "gpt-4o-mini";
    $("hint-github-token").textContent = cfg.has_github_token
      ? `已保存：${cfg.github_token_preview}（留空保持不变，输入 clear 清空）`
      : "未配置 Token，当前匿名访问每小时限 60 次核心请求";
    $("hint-llm-key").textContent = cfg.has_llm_api_key
      ? `已保存：${cfg.llm_api_key_preview}（留空保持不变，输入 clear 清空）`
      : cfg.analysis_mode === "llm"
        ? "当前为本地 Ollama 免密钥模式，可直接运行 AI 深度分析"
        : "未配置 API Key，当前使用内置规则分析模式";
  } catch {
    showToast("读取设置失败");
  }
}

function closeSettingsModal() {
  if ($("settings-backdrop").classList.contains("is-hidden")) return;
  $("settings-backdrop").classList.add("is-hidden");
  syncBodyScrollLock();
  if (state.lastFocusedEl && typeof state.lastFocusedEl.focus === "function") {
    state.lastFocusedEl.focus();
  }
}

async function testSettingsConnection() {
  const btn = $("settings-test-btn");
  const box = $("settings-test-result");
  btn.disabled = true;
  btn.textContent = "测试中";
  box.classList.remove("is-hidden");
  box.textContent = "正在检测 GitHub 与大模型接口连通性";

  const payload = {
    llm_api_base: $("cfg-llm-base").value.trim() || null,
    llm_model: $("cfg-llm-model").value.trim() || null,
  };
  const ghVal = $("cfg-github-token").value.trim();
  if (ghVal) payload.github_token = ghVal;
  const keyVal = $("cfg-llm-key").value.trim();
  if (keyVal) payload.llm_api_key = keyVal;

  try {
    const resp = await fetch("/api/settings/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "测试接口返回异常");

    const ghCls = data.github_ok ? "test-line-ok" : "test-line-err";
    const llmCls = data.llm_ok === true ? "test-line-ok" : data.llm_ok === false ? "test-line-err" : "test-line-info";
    box.innerHTML = `
      <div class="${ghCls}">GitHub：${escapeHtml(data.github_message)}</div>
      <div class="${llmCls}">大模型：${escapeHtml(data.llm_message)}</div>
    `;
  } catch (err) {
    box.innerHTML = `<div class="test-line-err">测试失败：${escapeHtml(err.message)}</div>`;
  } finally {
    btn.disabled = false;
    btn.textContent = "测试连接";
  }
}

async function saveSettings(e) {
  e.preventDefault();
  const payload = {
    llm_api_base: $("cfg-llm-base").value.trim(),
    llm_model: $("cfg-llm-model").value.trim(),
  };
  const ghVal = $("cfg-github-token").value.trim();
  if (ghVal) {
    payload.github_token = ghVal.toLowerCase() === "clear" ? "" : ghVal;
  }
  const keyVal = $("cfg-llm-key").value.trim();
  if (keyVal) {
    payload.llm_api_key = keyVal.toLowerCase() === "clear" ? "" : keyVal;
  }

  const btn = $("settings-save");
  btn.disabled = true;
  try {
    const resp = await fetch("/api/settings", {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    if (!resp.ok) {
      let msg = "保存配置失败";
      try {
        const errData = await resp.json();
        if (errData && errData.detail) msg = String(errData.detail);
      } catch {
        // ignore
      }
      throw new Error(msg);
    }
    await loadSystemStatus(true);
    closeSettingsModal();
    showToast("配置已保存");
  } catch (err) {
    showToast(err.message || "保存配置失败");
  } finally {
    btn.disabled = false;
  }
}

// ---- Sessions History ----
async function loadRecentSessions() {
  try {
    const resp = await fetch("/api/sessions?limit=6");
    if (!resp.ok) return;
    const sessions = await resp.json();
    const strip = $("history-strip");
    const list = $("history-list");
    if (!sessions.length) {
      strip.classList.add("is-hidden");
      return;
    }
    strip.classList.remove("is-hidden");
    list.innerHTML = sessions
      .map(
        (s) => `
          <div class="history-item-row">
            <button type="button" class="history-item-btn" data-session-id="${escapeHtml(s.id)}" title="${escapeHtml(s.requirement)}">
              <span class="history-item-text">${escapeHtml(s.requirement)}</span>
              <span class="history-item-count">${s.repo_count}</span>
            </button>
            <button type="button" class="history-delete-btn" data-del-session="${escapeHtml(s.id)}" aria-label="删除历史记录" title="删除该记录">&times;</button>
          </div>
        `
      )
      .join("");

    list.querySelectorAll(".history-item-btn").forEach((btn) => {
      btn.addEventListener("click", () => loadSessionDetail(btn.dataset.sessionId));
    });
    list.querySelectorAll(".history-delete-btn").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        if (btn.disabled) return;
        btn.disabled = true;
        try {
          const id = btn.dataset.delSession;
          const delResp = await fetch(`/api/sessions/${encodeURIComponent(id)}`, { method: "DELETE" });
          if (delResp.ok) {
            showToast("已删除历史调研记录");
            loadRecentSessions();
          } else {
            showToast("删除历史记录失败");
          }
        } catch {
          showToast("删除历史记录失败");
        } finally {
          btn.disabled = false;
        }
      });
    });
  } catch {
    // ignore
  }
}

async function loadSessionDetail(sessionId) {
  showError("");
  showFallbackNotice("");
  try {
    const resp = await fetch(`/api/sessions/${encodeURIComponent(sessionId)}`);
    if (!resp.ok) throw new Error("读取历史调研失败");
    const data = await resp.json();
    state.currentRequirement = data.requirement;
    state.discoverResults = data.results || [];
    state.discoverRefFilter = "";
    syncRefFilterButtons();
    $("requirement-input").value = data.requirement;
    renderQueries(data.planned_queries || []);
    $("progress-panel").classList.add("is-hidden");
    renderDiscoverResults();
    window.scrollTo({ top: 0, behavior: "smooth" });
    showToast(`已载入 ${state.discoverResults.length} 个候选项目`);
  } catch (err) {
    showError(err.message);
  }
}

// ---- Streaming Discovery ----
function renderQueries(queries) {
  const bar = $("queries-bar");
  const tags = $("queries-tags");
  if (!queries || !queries.length) {
    bar.classList.add("is-hidden");
    return;
  }
  bar.classList.remove("is-hidden");
  tags.innerHTML = queries.map((q) => `<span class="query-tag">${escapeHtml(q)}</span>`).join("");
}

function stopDiscoverStream() {
  if (state.abortController) {
    state.abortController.abort();
    state.abortController = null;
    $("progress-spinner").classList.add("is-hidden");
    $("btn-stop-discover").classList.add("is-hidden");
    $("progress-message").textContent = `已停止检索，保留已分析的 ${state.discoverResults.length} 个项目`;
    showToast("已停止检索");
  }
}

function syncRefFilterButtons() {
  document.querySelectorAll("#results-ref-filters .filter-pill").forEach((btn) => {
    btn.classList.toggle("is-active", (btn.dataset.refFilter || "") === state.discoverRefFilter);
  });
}

async function handleDiscoverSubmit(e) {
  if (e) e.preventDefault();
  if (state.isStreaming) return;
  const requirement = $("requirement-input").value.trim();
  if (requirement.length < 2) {
    showError("请先在左侧输入你的需求或希望参考的功能场景。");
    return;
  }

  showError("");
  showFallbackNotice("");
  state.isStreaming = true;
  state.discoverResults = [];
  state.discoverRefFilter = "";
  syncRefFilterButtons();
  state.currentRequirement = requirement;
  state.abortController = new AbortController();

  const btn = $("btn-start-discover");
  btn.disabled = true;
  btn.textContent = "分析中";

  $("discover-welcome").classList.add("is-hidden");
  $("progress-panel").classList.remove("is-hidden");
  $("progress-spinner").classList.remove("is-hidden");
  $("btn-stop-discover").classList.remove("is-hidden");
  $("progress-message").textContent = "正在拆解需求并生成 GitHub 检索词";
  $("progress-counter").textContent = "";
  $("progress-fill").style.width = "10%";
  $("queries-bar").classList.add("is-hidden");
  $("results-section").classList.add("is-hidden");
  $("results-grid").innerHTML = "";

  const updatedVal = $("filter-updated-days").value;
  const payload = {
    requirement,
    language: $("filter-language").value || null,
    min_stars: Number($("filter-min-stars").value || 0),
    limit: Number($("filter-limit").value || 6),
    sort_by: $("filter-sort").value || "best-match",
    include_archived: false,
    exclude_awesome: $("filter-exclude-awesome").checked,
    updated_within_days: updatedVal ? Number(updatedVal) : null,
    use_cache: true,
    cache_ttl_hours: 24,
  };

  try {
    const resp = await fetch("/api/discover/stream", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
      signal: state.abortController.signal,
    });

    if (!resp.ok || !resp.body) {
      let msg = "检索请求失败";
      try {
        const errData = await resp.json();
        if (typeof errData.detail === "string") {
          msg = errData.detail;
        } else if (Array.isArray(errData.detail) && errData.detail.length) {
          msg = errData.detail.map((d) => d.msg || "").filter(Boolean).join("；") || msg;
        }
      } catch {
        const text = await resp.text().catch(() => "");
        if (text) msg = text;
      }
      throw new Error(msg);
    }

    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";

    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const chunks = buffer.split("\n\n");
      buffer = chunks.pop() || "";

      for (const chunk of chunks) {
        const lines = chunk.split("\n");
        let eventName = "message";
        let dataStr = "";
        for (const line of lines) {
          if (line.startsWith("event:")) eventName = line.slice(6).trim();
          if (line.startsWith("data:")) dataStr += line.slice(5).trim();
        }
        if (!dataStr) continue;
        let evtData;
        try {
          evtData = JSON.parse(dataStr);
        } catch {
          continue;
        }
        handleStreamEvent(eventName, evtData);
      }
    }
  } catch (err) {
    if (err.name !== "AbortError") {
      showError(err.message || "检索连接中断，请检查网络后重试。");
    }
  } finally {
    state.isStreaming = false;
    state.abortController = null;
    btn.disabled = false;
    btn.textContent = "分析候选项目";
    $("progress-spinner").classList.add("is-hidden");
    $("btn-stop-discover").classList.add("is-hidden");
    loadRecentSessions();
    refreshLibraryCount();
  }
}

function handleStreamEvent(eventName, data) {
  if (eventName === "stage") {
    $("progress-message").textContent = data.message || "处理中";
    if (data.step === "crawling") {
      $("progress-fill").style.width = "25%";
      $("progress-counter").textContent = `0/${data.total}`;
    }
  } else if (eventName === "queries") {
    $("progress-message").textContent = data.message;
    $("progress-fill").style.width = "18%";
    renderQueries(data.queries || []);
  } else if (eventName === "fallback_warning") {
    showFallbackNotice(data.message || "大模型接口不可用，已自动切回规则分析模式");
  } else if (eventName === "repo_result") {
    state.discoverResults.push(data.item);
    const pct = Math.min(95, Math.round(25 + (data.completed / Math.max(1, data.total)) * 70));
    $("progress-fill").style.width = `${pct}%`;
    $("progress-counter").textContent = `${data.completed}/${data.total}`;
    $("progress-message").textContent = `已完成 ${data.item.repo.full_name}（匹配度 ${data.item.analysis.match_score}）`;
    renderDiscoverResults();
  } else if (eventName === "warning") {
    $("progress-counter").textContent = `${data.completed}/${data.total}`;
  } else if (eventName === "done") {
    $("progress-fill").style.width = "100%";
    $("progress-message").textContent = data.message || "分析完成";
    $("progress-spinner").classList.add("is-hidden");
    $("btn-stop-discover").classList.add("is-hidden");
    if (!state.discoverResults.length) {
      showError(data.message || "未检索到满足条件的仓库，建议调低最低 Stars 或放宽活跃时间。");
    } else {
      renderDiscoverResults();
    }
  } else if (eventName === "error") {
    showError(data.message || "检索过程中出现异常");
    $("progress-panel").classList.add("is-hidden");
  }
}

// ---- Direct Repo URL Analysis ----
async function handleDirectSubmit(e) {
  e.preventDefault();
  if (state.isStreaming) {
    showToast("请先停止当前正在进行的检索任务");
    return;
  }
  const raw = $("direct-repos-input").value.trim();
  const repos = raw
    .split(/[\n,;]+/)
    .map((s) => s.trim())
    .filter(Boolean);
  if (!repos.length) {
    showError("请输入至少一个 GitHub 仓库地址或 owner/repo。");
    return;
  }

  showError("");
  showFallbackNotice("");
  const btn = $("btn-start-direct");
  btn.disabled = true;
  btn.textContent = "分析中";
  $("discover-welcome").classList.add("is-hidden");
  $("progress-panel").classList.remove("is-hidden");
  $("progress-spinner").classList.remove("is-hidden");
  $("btn-stop-discover").classList.add("is-hidden");
  $("progress-message").textContent = `正在并发抓取并分析 ${repos.length} 个指定仓库`;
  $("progress-fill").style.width = "45%";
  $("queries-bar").classList.add("is-hidden");

  const requirement =
    $("direct-requirement-input").value.trim() ||
    "全面评估该开源项目的核心功能、可复用业务模块与架构设计";

  try {
    const resp = await fetch("/api/analyze-urls", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        repos,
        requirement,
        force_refresh: $("direct-force-refresh").checked,
      }),
    });
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.detail || "指定仓库分析失败");
    }

    const skippedHeader = resp.headers.get("X-RepoScout-Skipped");
    if (skippedHeader) {
      try {
        const skippedItems = JSON.parse(decodeURIComponent(skippedHeader));
        if (Array.isArray(skippedItems) && skippedItems.length) {
          showFallbackNotice(`部分条目已跳过：${skippedItems.join("、")}`);
        }
      } catch {
        // ignore malformed header
      }
    }

    state.currentRequirement = requirement;
    state.discoverResults = data;
    state.discoverRefFilter = "";
    syncRefFilterButtons();
    const fb = data.find((d) => d.analysis && d.analysis.fallback_reason);
    if (fb && !skippedHeader) showFallbackNotice(fb.analysis.fallback_reason);
    $("progress-fill").style.width = "100%";
    $("progress-message").textContent = `已完成 ${data.length} 个指定仓库的分析`;
    $("progress-spinner").classList.add("is-hidden");
    renderDiscoverResults();
    refreshLibraryCount();
  } catch (err) {
    showError(err.message);
    $("progress-panel").classList.add("is-hidden");
  } finally {
    btn.disabled = false;
    btn.textContent = "分析指定仓库";
  }
}

// ---- Batch Export ----
async function exportBatch(format) {
  if (!state.discoverResults.length) return;
  const sorted = sortRepos(state.discoverResults, $("results-sort-select").value);
  const filtered = state.discoverRefFilter
    ? sorted.filter((it) => it.analysis.reference_type === state.discoverRefFilter)
    : sorted;
  const exportItems = filtered.length ? filtered : sorted;
  try {
    const resp = await fetch("/api/export/batch", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        requirement: state.currentRequirement,
        format,
        items: exportItems,
      }),
    });
    if (!resp.ok) throw new Error("导出失败");
    const text = await resp.text();
    const ext = format === "markdown" ? "md" : format;
    const mime =
      format === "csv"
        ? "text/csv;charset=utf-8"
        : format === "json"
          ? "application/json;charset=utf-8"
          : "text/markdown;charset=utf-8";
    downloadTextFile(`reposcout_results.${ext}`, text, mime);
    showToast(`已导出 ${format.toUpperCase()} 文件`);
  } catch (err) {
    showToast(err.message);
  }
}

// ---- Dossier Ledger Rendering ----
function sortRepos(list, sortKey) {
  const copy = [...list];
  if (sortKey === "health") {
    copy.sort((a, b) => b.health.total_score - a.health.total_score || b.analysis.match_score - a.analysis.match_score);
  } else if (sortKey === "stars") {
    copy.sort((a, b) => b.repo.stars - a.repo.stars);
  } else {
    copy.sort((a, b) => b.analysis.match_score - a.analysis.match_score || b.health.total_score - a.health.total_score);
  }
  return copy;
}

function renderDiscoverResults() {
  const section = $("results-section");
  const welcome = $("discover-welcome");
  const grid = $("results-grid");
  if (!state.discoverResults.length) {
    section.classList.add("is-hidden");
    if (!state.isStreaming) welcome.classList.remove("is-hidden");
    return;
  }
  welcome.classList.add("is-hidden");
  section.classList.remove("is-hidden");

  const sortKey = $("results-sort-select").value;
  const allSorted = sortRepos(state.discoverResults, sortKey);
  const filtered = state.discoverRefFilter
    ? allSorted.filter((it) => it.analysis.reference_type === state.discoverRefFilter)
    : allSorted;

  const avgMatch = Math.round(
    allSorted.reduce((sum, it) => sum + it.analysis.match_score, 0) / allSorted.length
  );
  const maxHealth = Math.max(...allSorted.map((it) => it.health.total_score));
  $("results-metrics").innerHTML = `<span>均分 <strong>${avgMatch}</strong></span><span>最高健康度 <strong>${maxHealth}</strong></span>`;

  const reqPreview = state.currentRequirement.slice(0, 56) + (state.currentRequirement.length > 56 ? "…" : "");
  const countText = state.discoverRefFilter
    ? `筛选显示 ${filtered.length}/${allSorted.length} 个项目`
    : `共 ${allSorted.length} 个候选项目`;
  $("results-subtitle").textContent = `${countText}，围绕「${reqPreview}」评估`;

  if (!filtered.length) {
    grid.innerHTML = `<div class="empty-block" style="margin-top:12px;"><h3>当前定位分类下暂无项目</h3><p>点击上方「全部」查看本轮全部 ${allSorted.length} 个分析结果。</p></div>`;
    return;
  }

  grid.innerHTML = filtered.map((item) => createDossierRowHtml(item, false)).join("");
  bindRowEvents(grid, filtered);
}

function createDossierRowHtml(item, showDelete) {
  const r = item.repo;
  const h = item.health;
  const a = item.analysis;
  const isSelected = state.selectedCompare.has(r.full_name);

  const scoreTone = a.match_score >= 78 ? "is-high" : a.match_score < 60 ? "is-low" : "";
  const healthTone =
    h.grade === "优秀" || h.grade === "良好"
      ? "is-good"
      : h.grade === "一般"
        ? "is-mid"
        : "is-bad";

  const modulesHtml = (a.reusable_modules || [])
    .slice(0, 2)
    .map(
      (m) =>
        `<li><strong>${escapeHtml(m.name)}</strong>${m.path_hint ? ` <code>${escapeHtml(m.path_hint)}</code>` : ""}：${escapeHtml(m.business_scenario)}</li>`
    )
    .join("");

  const stackTags = (a.architecture.tech_stack || [])
    .slice(0, 4)
    .map((t) => `<span class="stack-chip">${escapeHtml(t)}</span>`)
    .join("");

  const userTagsHtml = (item.user_tags || [])
    .slice(0, 3)
    .map((t) => `<span class="user-tag">${escapeHtml(t)}</span>`)
    .join("");

  const pushedText = h.days_since_push !== null ? `${h.days_since_push} 天前更新` : "近期更新";
  const extScorecard = h.external && h.external.scorecard ? h.external.scorecard : null;
  const extOd = h.external && h.external.opendigger ? h.external.opendigger : null;
  const extMetaHtml = [
    extScorecard ? `<span class="ext-pill">Scorecard ${extScorecard.score.toFixed(1)}/10</span>` : "",
    extOd && extOd.bus_factor !== null && extOd.bus_factor !== undefined
      ? `<span class="ext-pill">Bus Factor ${extOd.bus_factor}</span>`
      : "",
  ]
    .filter(Boolean)
    .join("");

  return `
    <article class="dossier-row ${isSelected ? "is-selected" : ""}" data-full-name="${escapeHtml(r.full_name)}">
      <div class="score-ledger" title="与当前需求的匹配度">
        <span class="score-figure ${scoreTone}">${a.match_score}</span>
        <span class="score-caption">匹配度</span>
        <div class="score-meter" aria-hidden="true">
          <div class="score-meter-bar" style="width:${a.match_score}%"></div>
        </div>
      </div>

      <div class="dossier-main">
        <div class="dossier-top">
          <div class="dossier-ident">
            <div class="repo-title-line">
              <a class="repo-link" href="${escapeHtml(r.html_url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(r.full_name)}</a>
              <span class="ref-tag">${escapeHtml(a.reference_type)}</span>
              <span class="health-tag ${healthTone}">健康度 ${h.total_score}（${escapeHtml(h.grade)}）</span>
              ${userTagsHtml}
            </div>
            <p class="repo-oneliner">${escapeHtml(a.one_liner)}</p>
          </div>
          <button type="button" class="btn btn-outline btn-xs js-open-drawer" data-repo="${escapeHtml(r.full_name)}">查看报告</button>
        </div>

        <p class="dossier-summary">${escapeHtml(a.match_summary)}</p>

        ${
          modulesHtml
            ? `<div class="dossier-modules">
                <div class="dossier-modules-label">可借鉴模块</div>
                <ul>${modulesHtml}</ul>
              </div>`
            : ""
        }

        <div class="dossier-bottom">
          <div class="meta-strip">
            <span>Stars ${formatStars(r.stars)}</span>
            <span>Forks ${formatStars(r.forks)}</span>
            <span>${escapeHtml(h.license_type)}</span>
            <span>${escapeHtml(pushedText)}</span>
            ${extMetaHtml}
            ${item.user_note ? `<span>已写笔记</span>` : ""}
            ${stackTags ? `<span class="meta-stack">${stackTags}</span>` : ""}
          </div>

          <div class="dossier-actions">
            <label class="check-inline">
              <input type="checkbox" class="js-compare-toggle" data-repo="${escapeHtml(r.full_name)}" ${isSelected ? "checked" : ""} />
              <span>对比</span>
            </label>
            <button type="button" class="btn btn-ghost btn-xs js-bookmark-btn" data-repo="${escapeHtml(r.full_name)}" data-bookmarked="${item.bookmarked ? "1" : "0"}">
              ${item.bookmarked ? "已收藏" : "收藏"}
            </button>
            ${
              showDelete
                ? `<button type="button" class="btn btn-ghost btn-xs js-delete-btn" data-repo="${escapeHtml(r.full_name)}">移除</button>`
                : ""
            }
          </div>
        </div>
      </div>
    </article>
  `;
}

function bindRowEvents(container, items) {
  const byName = new Map(items.map((it) => [it.repo.full_name, it]));

  container.querySelectorAll(".js-open-drawer").forEach((btn) => {
    btn.addEventListener("click", () => {
      const item = byName.get(btn.dataset.repo);
      if (item) openDrawer(item);
    });
  });

  container.querySelectorAll(".js-compare-toggle").forEach((cb) => {
    cb.addEventListener("change", () => {
      toggleCompareSelection(cb.dataset.repo, cb.checked);
    });
  });

  container.querySelectorAll(".js-bookmark-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const fullName = btn.dataset.repo;
      const nextVal = btn.dataset.bookmarked !== "1";
      btn.disabled = true;
      try {
        await toggleBookmark(fullName, nextVal);
      } finally {
        btn.disabled = false;
      }
    });
  });

  container.querySelectorAll(".js-delete-btn").forEach((btn) => {
    btn.addEventListener("click", async () => {
      if (btn.disabled) return;
      const fullName = btn.dataset.repo;
      btn.disabled = true;
      try {
        const resp = await fetch(`/api/repos/${encodeRepoPath(fullName)}`, { method: "DELETE" });
        if (resp.ok) {
          state.selectedCompare.delete(fullName);
          state.discoverResults = state.discoverResults.filter((it) => it.repo.full_name !== fullName);
          if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === fullName) {
            closeDrawer();
          }
          updateCompareTray();
          loadLibrary();
          refreshLibraryCount();
          showToast(`已移除 ${fullName}`);
        } else {
          showToast("移除项目失败");
        }
      } catch {
        showToast("移除项目失败");
      } finally {
        btn.disabled = false;
      }
    });
  });
}

function syncItemAcrossState(updated) {
  const fn = updated.repo.full_name;
  for (const list of [state.discoverResults, state.libraryRepos]) {
    const idx = list.findIndex((it) => it.repo.full_name === fn);
    if (idx >= 0) list[idx] = updated;
  }
  if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === fn) {
    state.activeDrawerRepo = updated;
  }
}

async function toggleBookmark(fullName, bookmarked) {
  const resp = await fetch(`/api/repos/${encodeRepoPath(fullName)}/bookmark`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ bookmarked }),
  });
  if (!resp.ok) {
    showToast("更新收藏失败");
    return;
  }
  for (const list of [state.discoverResults, state.libraryRepos]) {
    const found = list.find((it) => it.repo.full_name === fullName);
    if (found) found.bookmarked = bookmarked;
  }
  if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === fullName) {
    state.activeDrawerRepo.bookmarked = bookmarked;
    $("drawer-btn-bookmark").textContent = bookmarked ? "已收藏" : "收藏";
  }
  renderDiscoverResults();
  if (state.view === "library") loadLibrary();
  showToast(bookmarked ? `已收藏 ${fullName}` : `已取消收藏 ${fullName}`);
}

// ---- Library View ----
async function loadLibrary() {
  const reqSeq = ++state.libraryReqSeq;
  const q = $("library-search").value.trim();
  const lang = $("library-lang-filter").value;
  const tag = $("library-tag-filter").value;
  const sortBy = $("library-sort-filter").value || "updated";
  const bookmarkedOnly = $("library-bookmarked-only").checked;
  const params = new URLSearchParams();
  if (q) params.set("q", q);
  if (lang) params.set("language", lang);
  if (tag) params.set("tag", tag);
  if (sortBy && sortBy !== "updated") params.set("sort_by", sortBy);
  if (bookmarkedOnly) params.set("bookmarked_only", "true");

  try {
    const resp = await fetch(`/api/repos?${params.toString()}`);
    if (!resp.ok || reqSeq !== state.libraryReqSeq) return;
    const items = await resp.json();
    if (reqSeq !== state.libraryReqSeq) return;
    state.libraryRepos = items;
    if (!q && !lang && !tag && !bookmarkedOnly) {
      $("library-count").textContent = String(items.length);
    }

    const grid = $("library-grid");
    const empty = $("library-empty");
    if (!items.length) {
      grid.innerHTML = "";
      empty.classList.remove("is-hidden");
      return;
    }
    empty.classList.add("is-hidden");
    grid.innerHTML = items.map((item) => createDossierRowHtml(item, true)).join("");
    bindRowEvents(grid, items);
  } catch {
    if (reqSeq === state.libraryReqSeq) {
      showToast("加载项目库失败");
    }
  }
}

const debouncedLoadLibrary = debounce(loadLibrary, 220);

// ---- Drawer Deep Dive ----
async function openDrawer(item) {
  state.lastFocusedEl = document.activeElement;
  state.activeDrawerRepo = item;
  state.activeDrawerTab = "overview";
  state.activeFilePreview = null;
  state.fileTreeQuery = "";
  state.attachedFiles = new Set();
  state.qaHistory = [];
  state.repoAnalysisHistory = [];
  state.readmeRawMode = false;
  state.diagramRawMode = false;
  state.diagramMode = "architecture";
  state.activeCodeGraph = null;
  state.isBuildingGraph = false;
  state.isLoadingSlice = false;
  state.activeGraphSlice = null;

  const targetFullName = item.repo.full_name;
  $("drawer-title").textContent = targetFullName;
  $("drawer-subtitle").textContent = item.analysis.one_liner;
  $("drawer-link-github").href = item.repo.html_url;
  $("drawer-btn-bookmark").textContent = item.bookmarked ? "已收藏" : "收藏";
  $("drawer-btn-compare").textContent = state.selectedCompare.has(targetFullName) ? "已选对比" : "对比";

  document.querySelectorAll(".drawer-tab").forEach((t) => {
    const active = t.dataset.drawerTab === "overview";
    t.classList.toggle("is-active", active);
    t.setAttribute("aria-selected", active ? "true" : "false");
  });
  renderDrawerBody({ resetScroll: true });
  $("drawer-backdrop").classList.remove("is-hidden");
  const drawerBody = $("drawer-body");
  if (drawerBody) drawerBody.scrollTop = 0;
  syncBodyScrollLock();
  $("drawer-close").focus();

  const repoPath = encodeRepoPath(targetFullName);
  Promise.allSettled([
    fetch(`/api/repos/${repoPath}/history`).then((r) => (r.ok ? r.json() : null)),
    fetch(`/api/repos/${repoPath}/graph`).then((r) => (r.ok ? r.json() : null)),
  ]).then(([histRes, graphRes]) => {
    if (!state.activeDrawerRepo || state.activeDrawerRepo.repo.full_name !== targetFullName) return;
    if (histRes.status === "fulfilled" && Array.isArray(histRes.value)) {
      state.repoAnalysisHistory = histRes.value;
      if (state.activeDrawerTab === "ask") renderDrawerBody();
    }
    if (graphRes.status === "fulfilled" && graphRes.value && graphRes.value.exists && graphRes.value.graph) {
      state.activeCodeGraph = graphRes.value.graph;
      if (state.activeDrawerTab === "architecture") renderDrawerBody();
    }
  });
}

function navigateToRepoPath(targetPath) {
  const item = state.activeDrawerRepo;
  if (!item) return;
  const target = String(targetPath || "").trim().replace(/^\.\//, "");
  if (!target || target === "/") {
    switchDrawerTab("architecture");
    return;
  }
  const treePaths = item.repo.tree_paths || [];
  const exactFile = treePaths.find((p) => !p.endsWith("/") && p === target);
  if (exactFile) {
    state.fileTreeQuery = "";
    if (state.activeDrawerTab !== "architecture") {
      switchDrawerTab("architecture");
    }
    previewRepoFile(exactFile).then(() => {
      const viewer = document.querySelector(".source-viewer");
      if (viewer) viewer.scrollIntoView({ behavior: "smooth", block: "nearest" });
    });
  } else {
    state.fileTreeQuery = target.replace(/^\/+|\/+$/g, "");
    if (state.activeDrawerTab !== "architecture") {
      switchDrawerTab("architecture");
    } else {
      renderDrawerBody();
    }
    const treeEl = document.querySelector(".file-tree-list");
    if (treeEl) treeEl.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }
}

async function buildCodeGraph(forceRefresh = false) {
  const item = state.activeDrawerRepo;
  if (!item || state.isBuildingGraph) return;
  const targetFullName = item.repo.full_name;
  state.isBuildingGraph = true;
  state.activeGraphSlice = null;
  renderDrawerBody();
  try {
    const resp = await fetch(`/api/repos/${encodeRepoPath(targetFullName)}/graph`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force_refresh: forceRefresh, max_files: 24 }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "构建代码图谱失败");
    if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === targetFullName) {
      state.activeCodeGraph = data;
      showToast(`代码图谱已就绪（${data.file_count} 文件 / ${data.symbol_count} 符号 / ${data.edge_count} 条依赖）`);
    }
  } catch (err) {
    showToast(err.message || "构建代码图谱失败");
  } finally {
    state.isBuildingGraph = false;
    if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === targetFullName) {
      renderDrawerBody();
    }
  }
}

async function loadExtractionSlice(targetPath) {
  const item = state.activeDrawerRepo;
  if (!item || state.isLoadingSlice) return;
  const targetFullName = item.repo.full_name;
  state.isLoadingSlice = true;
  try {
    const resp = await fetch(
      `/api/repos/${encodeRepoPath(targetFullName)}/graph/slice?path=${encodeURIComponent(targetPath)}`
    );
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "计算抽取依赖失败");
    if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === targetFullName) {
      state.activeGraphSlice = data;
      renderDrawerBody();
      const sliceCard = document.querySelector(".slice-result-card");
      if (sliceCard) sliceCard.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  } catch (err) {
    showToast(err.message || "抽取分析失败");
  } finally {
    state.isLoadingSlice = false;
  }
}

function renderMiniSparkBars(points, barColor = "#2563eb") {
  if (!Array.isArray(points) || !points.length) {
    return `<div class="spark-empty">暂无月度趋势</div>`;
  }
  const maxVal = Math.max(...points.map((p) => Number(p.value) || 0), 1);
  const count = points.length;
  const width = 180;
  const height = 44;
  const gap = 6;
  const barW = Math.max(12, Math.floor((width - gap * (count - 1)) / count));
  const barsSvg = points
    .map((pt, idx) => {
      const val = Number(pt.value) || 0;
      const barH = Math.max(4, Math.round((val / maxVal) * (height - 8)));
      const x = idx * (barW + gap);
      const y = height - barH;
      return `<g><title>${escapeHtml(pt.month)}: ${val}</title><rect x="${x}" y="${y}" width="${barW}" height="${barH}" rx="3" fill="${barColor}" opacity="${idx === count - 1 ? "1" : "0.42"}"/></g>`;
    })
    .join("");
  const firstMonth = points[0].month.slice(2);
  const lastMonth = points[count - 1].month.slice(2);
  return `
    <div class="spark-wrap">
      <svg class="spark-svg" viewBox="0 0 ${count * barW + (count - 1) * gap} ${height}" aria-hidden="true">${barsSvg}</svg>
      <div class="spark-axis"><span>${escapeHtml(firstMonth)}</span><span>${escapeHtml(lastMonth)}</span></div>
    </div>
  `;
}

function closeDrawer() {
  if ($("drawer-backdrop").classList.contains("is-hidden")) return;
  $("drawer-backdrop").classList.add("is-hidden");
  state.activeDrawerRepo = null;
  syncBodyScrollLock();
  if (state.lastFocusedEl && typeof state.lastFocusedEl.focus === "function") {
    state.lastFocusedEl.focus();
  }
}

function switchDrawerTab(tabName) {
  state.activeDrawerTab = tabName;
  document.querySelectorAll(".drawer-tab").forEach((t) => {
    const active = t.dataset.drawerTab === tabName;
    t.classList.toggle("is-active", active);
    t.setAttribute("aria-selected", active ? "true" : "false");
  });
  renderDrawerBody({ resetScroll: true });
}

async function refreshActiveRepo() {
  const item = state.activeDrawerRepo;
  if (!item) return;
  const targetFullName = item.repo.full_name;
  const btn = $("drawer-btn-refresh");
  btn.disabled = true;
  btn.textContent = "刷新中";
  try {
    const resp = await fetch(`/api/repos/${encodeRepoPath(targetFullName)}/refresh`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ requirement: item.requirement || state.currentRequirement || "" }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "刷新数据失败");
    syncItemAcrossState(data);
    if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === targetFullName) {
      state.activeGraphSlice = null;
      $("drawer-subtitle").textContent = data.analysis.one_liner;
      renderDrawerBody();
    }
    renderDiscoverResults();
    if (state.view === "library") loadLibrary();
    showToast(`已刷新 ${data.repo.full_name}`);
  } catch (err) {
    showToast(err.message);
  } finally {
    btn.disabled = false;
    btn.textContent = "刷新数据";
  }
}

async function copyActiveRepoMarkdown() {
  if (!state.activeDrawerRepo) return;
  const fullName = state.activeDrawerRepo.repo.full_name;
  try {
    const resp = await fetch(`/api/repos/${encodeRepoPath(fullName)}/markdown`);
    if (!resp.ok) throw new Error("获取 Markdown 失败");
    const md = await resp.text();
    await copyTextToClipboard(md, "已复制项目调研 Markdown");
  } catch (err) {
    showToast(err.message);
  }
}

async function previewRepoFile(filePath) {
  const item = state.activeDrawerRepo;
  if (!item) return;
  const targetFullName = item.repo.full_name;
  state.activeFilePreview = { path: filePath, loading: true, content: "", truncated: false, error: "" };
  renderDrawerBody();

  try {
    const resp = await fetch(
      `/api/repos/${encodeRepoPath(targetFullName)}/file?path=${encodeURIComponent(filePath)}`
    );
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "读取文件失败");
    if (!state.activeDrawerRepo || state.activeDrawerRepo.repo.full_name !== targetFullName) return;
    if (!state.activeFilePreview || state.activeFilePreview.path !== filePath) return;
    state.activeFilePreview = {
      path: data.path,
      loading: false,
      content: data.content,
      truncated: data.truncated,
      source: data.source,
      error: "",
    };
  } catch (err) {
    if (!state.activeDrawerRepo || state.activeDrawerRepo.repo.full_name !== targetFullName) return;
    state.activeFilePreview = {
      path: filePath,
      loading: false,
      content: "",
      truncated: false,
      error: err.message,
    };
  }
  renderDrawerBody();
}

function renderNumberedSource(content) {
  const lines = String(content || "").split(/\r?\n/);
  return `<div class="source-lines">${lines
    .map(
      (line, idx) =>
        `<div class="source-line"><span class="source-line-num">${idx + 1}</span><span class="source-line-code">${escapeHtml(line) || " "}</span></div>`
    )
    .join("")}</div>`;
}

function renderDrawerBody(options = {}) {
  const item = state.activeDrawerRepo;
  if (!item) return;
  const r = item.repo;
  const h = item.health;
  const a = item.analysis;
  const body = $("drawer-body");
  const prevScroll = options.resetScroll ? 0 : body.scrollTop;

  if (state.activeDrawerTab === "overview") {
    const modulesHtml = (a.reusable_modules || [])
      .map(
        (m) => `
          <div class="module-item">
            <div class="module-item-head">
              <strong>${escapeHtml(m.name)}</strong>
              ${
                m.path_hint
                  ? `<button type="button" class="path-jump-btn js-jump-path" data-path="${escapeHtml(m.path_hint)}" title="在源码树中定位该路径">${escapeHtml(m.path_hint)}</button>`
                  : ""
              }
            </div>
            <p><strong>业务场景：</strong>${escapeHtml(m.business_scenario)}</p>
            <p><strong>借鉴方式：</strong>${escapeHtml(m.how_to_reference)}</p>
          </div>
        `
      )
      .join("");

    const healthTone = h.grade === "优秀" || h.grade === "良好" ? "is-good" : h.grade === "一般" ? "is-mid" : "is-bad";
    body.innerHTML = `
      <div class="meta-strip">
        <span class="ref-tag">匹配度 ${a.match_score}/100（${escapeHtml(a.reference_type)}）</span>
        <span class="health-tag ${healthTone}">健康度 ${h.total_score}/100（${escapeHtml(h.grade)}）</span>
        <span>${a.analysis_mode === "llm" ? "AI 深度模式" : "规则分析模式"}</span>
      </div>

      ${a.fallback_reason ? `<div class="banner banner-warn">${escapeHtml(a.fallback_reason)}</div>` : ""}

      <div class="detail-block">
        <h3>需求匹配结论</h3>
        <p>${escapeHtml(a.match_summary)}</p>
      </div>

      <div class="detail-block">
        <h3>可复用业务模块</h3>
        ${modulesHtml || "<p>暂无模块拆解信息。</p>"}
      </div>

      <div class="detail-block">
        <h3>核心功能清单</h3>
        <ul class="detail-list">
          ${(a.core_features || []).map((f) => `<li>${escapeHtml(f)}</li>`).join("")}
        </ul>
      </div>

      <div class="detail-block">
        <h3>采用与二次开发风险</h3>
        <ul class="detail-list">
          ${(a.adoption_risks || []).map((rk) => `<li>${escapeHtml(rk)}</li>`).join("") || "<li>未发现明显阻断性风险。</li>"}
        </ul>
      </div>
    `;

    body.querySelectorAll(".js-jump-path").forEach((btn) => {
      btn.addEventListener("click", () => navigateToRepoPath(btn.dataset.path));
    });
  } else if (state.activeDrawerTab === "architecture") {
    const arch = a.architecture;
    const langEntries = Object.entries(r.languages || {});
    const totalBytes = langEntries.reduce((acc, [, v]) => acc + v, 0) || 1;
    const langText = langEntries
      .slice(0, 6)
      .map(([k, v]) => `${k} ${((v / totalBytes) * 100).toFixed(1)}%`)
      .join(" / ");

    const cg = state.activeCodeGraph;
    const hasDepDiagram = Boolean(cg && cg.mermaid_dependency);
    const activeDiagramMode = state.diagramMode === "dependency" && hasDepDiagram ? "dependency" : "architecture";
    const activeDiagramCode =
      activeDiagramMode === "dependency" ? cg.mermaid_dependency : arch.mermaid_diagram || "";
    const activeNodePaths =
      activeDiagramMode === "dependency" ? cg.mermaid_node_paths || {} : arch.diagram_node_paths || {};

    const nodePathChips = Object.entries(arch.diagram_node_paths || {})
      .slice(0, 8)
      .map(
        ([, p]) =>
          `<button type="button" class="path-jump-btn js-diagram-jump" data-path="${escapeHtml(p)}">${escapeHtml(p)}</button>`
      )
      .join("");

    let codeGraphHtml = "";
    if (state.isBuildingGraph) {
      codeGraphHtml = `
        <div class="code-graph-card">
          <div class="progress-status">
            <span class="spinner"></span>
            <span>正在通过 raw 通道免额度拉取核心源码并运行 Tree-sitter AST 图谱解析...</span>
          </div>
        </div>
      `;
    } else if (!cg) {
      codeGraphHtml = `
        <div class="code-graph-card code-graph-empty">
          <div>
            <strong>AST 模块依赖图谱（Tree-sitter + 本地 SQLite）</strong>
            <p class="pane-sub" style="margin-top:4px;">按需解析仓库核心源码的类/函数符号与跨文件导入依赖，自动划分模块边界并计算模块抽取依赖切片（不消耗 GitHub API 额度）。</p>
          </div>
          <button type="button" class="btn btn-primary btn-xs" id="btn-build-graph">构建代码图谱</button>
        </div>
      `;
    } else {
      const communitiesHtml = (cg.communities || [])
        .slice(0, 6)
        .map(
          (comm) => `
            <div class="community-card">
              <div class="community-head">
                <div class="community-title">
                  <code>${escapeHtml(comm.name)}</code>
                  <span class="tree-count">${comm.files.length} 文件</span>
                </div>
                <div class="community-actions">
                  <span class="cohesion-pill" title="社区内部边占比（越高表示模块越独立、越易单独抽取）">独立度 ${comm.cohesion_score}%</span>
                  <button type="button" class="btn btn-outline btn-xs js-slice-target" data-path="${escapeHtml(comm.name)}">抽取分析</button>
                </div>
              </div>
              ${
                comm.key_symbols && comm.key_symbols.length
                  ? `<div class="symbol-strip">${comm.key_symbols.map((s) => `<span class="stack-chip">${escapeHtml(s)}</span>`).join("")}</div>`
                  : ""
              }
            </div>
          `
        )
        .join("");

      const hubsHtml = (cg.hub_files || [])
        .slice(0, 6)
        .map(
          (fp) =>
            `<button type="button" class="path-jump-btn js-slice-target" data-path="${escapeHtml(fp)}" title="点击分析该文件的抽取依赖边界">${escapeHtml(fp)}</button>`
        )
        .join("");

      let sliceHtml = "";
      if (state.activeGraphSlice) {
        const sl = state.activeGraphSlice;
        sliceHtml = `
          <div class="slice-result-card">
            <div class="slice-header">
              <strong>模块抽取影响分析：<code>${escapeHtml(sl.target_path)}</code></strong>
              ${
                sl.recommended_bundle && sl.recommended_bundle.length
                  ? `<button type="button" class="btn btn-primary btn-xs" id="btn-attach-slice-bundle">附加核心文件到 AI 追问 (${sl.recommended_bundle.length})</button>`
                  : ""
              }
            </div>
            <p class="slice-summary">${formatInlineMarkdown(sl.summary)}</p>
            <div class="slice-cols">
              <div>
                <div class="slice-col-label">需一并带走的底层依赖 (${(sl.dependencies || []).length})</div>
                <div class="slice-file-chips">
                  ${
                    (sl.dependencies || []).length
                      ? sl.dependencies
                          .slice(0, 8)
                          .map((d) => `<button type="button" class="path-jump-btn js-diagram-jump" data-path="${escapeHtml(d)}">${escapeHtml(d)}</button>`)
                          .join("")
                      : `<span class="tree-count">无内部依赖</span>`
                  }
                </div>
              </div>
              <div>
                <div class="slice-col-label">上游调用入口 (${(sl.dependents || []).length})</div>
                <div class="slice-file-chips">
                  ${
                    (sl.dependents || []).length
                      ? sl.dependents
                          .slice(0, 8)
                          .map((d) => `<button type="button" class="path-jump-btn js-diagram-jump" data-path="${escapeHtml(d)}">${escapeHtml(d)}</button>`)
                          .join("")
                      : `<span class="tree-count">无上游引用</span>`
                  }
                </div>
              </div>
            </div>
          </div>
        `;
      }

      codeGraphHtml = `
        <div class="code-graph-card">
          <div class="code-graph-head">
            <div class="code-graph-stats">
              <span class="ref-tag">${escapeHtml(cg.parser_engine)}</span>
              <span><strong>${cg.file_count}</strong> 文件</span>
              <span><strong>${cg.symbol_count}</strong> 符号</span>
              <span><strong>${cg.edge_count}</strong> 依赖边</span>
            </div>
            <button type="button" class="btn btn-outline btn-xs" id="btn-rebuild-graph">重建图谱</button>
          </div>
          ${
            hubsHtml
              ? `<div class="hub-row"><span class="queries-label">核心枢纽文件（点击查抽取边界）：</span><div class="slice-file-chips">${hubsHtml}</div></div>`
              : ""
          }
          <div class="community-grid">${communitiesHtml || "<div class='tree-count'>暂未提取到跨文件社区结构。</div>"}</div>
          ${sliceHtml}
        </div>
      `;
    }

    const qLower = state.fileTreeQuery.trim().toLowerCase();
    const allPaths = r.tree_paths || [];
    const filteredPaths = qLower
      ? allPaths.filter((p) => p.toLowerCase().includes(qLower))
      : allPaths;

    const treeHtml = filteredPaths
      .map((path) => {
        const isDir = path.endsWith("/");
        if (isDir) {
          return `<div class="tree-row is-dir"><span>${escapeHtml(path)}</span></div>`;
        }
        const isActive = state.activeFilePreview && state.activeFilePreview.path === path;
        const isAttached = state.attachedFiles.has(path);
        return `
          <div class="tree-row ${isActive ? "is-active-file" : ""}">
            <button type="button" class="tree-file-btn js-preview-file" data-path="${escapeHtml(path)}">${escapeHtml(path)}</button>
            <button type="button" class="btn btn-ghost btn-xs js-attach-file" data-path="${escapeHtml(path)}">
              ${isAttached ? "已附加" : "附加追问"}
            </button>
          </div>
        `;
      })
      .join("");

    let viewerHtml = "";
    if (state.activeFilePreview) {
      const fp = state.activeFilePreview;
      const isAttached = state.attachedFiles.has(fp.path);
      viewerHtml = `
        <div class="source-viewer">
          <div class="source-viewer-bar">
            <span class="source-viewer-path">${escapeHtml(fp.path)}${fp.truncated ? "（已截断）" : ""}</span>
            <div class="pane-actions">
              ${
                !fp.loading && !fp.error && fp.content
                  ? `<button type="button" class="btn btn-outline btn-xs" id="btn-copy-source">复制代码</button>`
                  : ""
              }
              <button type="button" class="btn btn-outline btn-xs js-attach-file" data-path="${escapeHtml(fp.path)}">
                ${isAttached ? "已附加追问" : "附加到 AI 追问"}
              </button>
              <button type="button" class="btn btn-primary btn-xs" id="btn-jump-to-ask">前往追问</button>
            </div>
          </div>
          ${
            fp.loading
              ? `<div class="source-viewer-status">正在读取文件内容</div>`
              : fp.error
                ? `<div class="source-viewer-status is-err">${escapeHtml(fp.error)}</div>`
                : `<div class="source-viewer-code">${renderNumberedSource(fp.content)}</div>`
          }
        </div>
      `;
    }

    body.innerHTML = `
      <div class="detail-block">
        <h3>架构模式</h3>
        <p><strong>${escapeHtml(arch.pattern)}</strong></p>
        ${langText ? `<p style="margin-top:6px;font-size:12.5px;">语言占比：${escapeHtml(langText)}</p>` : ""}
      </div>

      ${
        activeDiagramCode
          ? `<div class="detail-block">
              <div class="diagram-toolbar">
                <h3 style="margin:0;">${activeDiagramMode === "dependency" ? "AST 模块依赖图" : "交互式架构图"}${Object.keys(activeNodePaths).length ? `<span class="diagram-hint">点击节点直达源码</span>` : ""}</h3>
                <div class="pane-actions">
                  ${
                    hasDepDiagram
                      ? `<button type="button" class="btn btn-outline btn-xs" id="btn-switch-diagram-mode">
                          ${activeDiagramMode === "dependency" ? "切换分层架构图" : "切换 AST 依赖图"}
                        </button>`
                      : ""
                  }
                  <button type="button" class="btn btn-outline btn-xs" id="btn-toggle-diagram-raw">
                    ${state.diagramRawMode ? "可视化视图" : "Mermaid 源码"}
                  </button>
                  <button type="button" class="btn btn-outline btn-xs" id="btn-copy-mermaid">复制 Mermaid</button>
                </div>
              </div>
              <div class="diagram-card">
                ${
                  state.diagramRawMode
                    ? `<pre class="diagram-code-pre">${escapeHtml(activeDiagramCode)}</pre>`
                    : `<div class="mermaid-canvas" id="drawer-mermaid-canvas"></div>`
                }
                ${
                  nodePathChips && activeDiagramMode === "architecture"
                    ? `<div class="diagram-node-bar"><span class="queries-label">模块直达：</span><div class="slice-file-chips">${nodePathChips}</div></div>`
                    : ""
                }
              </div>
            </div>`
          : ""
      }

      <div class="detail-block">
        <h3>模块依赖图谱与抽取边界</h3>
        ${codeGraphHtml}
      </div>

      <div class="detail-block">
        <h3>技术栈</h3>
        <div class="meta-stack">
          ${(arch.tech_stack || []).map((t) => `<span class="stack-chip">${escapeHtml(t)}</span>`).join("") || "<span class='stack-chip'>未知</span>"}
        </div>
      </div>

      <div class="detail-block">
        <div class="tree-header-row">
          <h3 style="margin:0;">目录树与源码预览</h3>
          <span class="tree-count">${filteredPaths.length}/${allPaths.length} 项</span>
        </div>
        <div class="tree-search-row">
          <input type="search" id="file-tree-filter" class="text-input tree-search-input" value="${escapeHtml(state.fileTreeQuery)}" placeholder="按路径或文件名快速筛选，例如 auth、service、main.py" />
        </div>
        <div class="file-tree-list">${treeHtml || "<div style='color:var(--ink-muted);padding:6px;'>没有匹配的目录或文件</div>"}</div>
        ${viewerHtml}
      </div>

      <div class="detail-block">
        <h3>架构优势与取舍</h3>
        <ul class="detail-list">
          ${(arch.strengths || []).map((s) => `<li><strong>优势：</strong>${escapeHtml(s)}</li>`).join("")}
          ${(arch.tradeoffs || []).map((t) => `<li><strong>取舍：</strong>${escapeHtml(t)}</li>`).join("")}
        </ul>
      </div>
    `;

    if (activeDiagramCode && !state.diagramRawMode) {
      const canvas = $("drawer-mermaid-canvas");
      renderInteractiveMermaid(canvas, activeDiagramCode, activeNodePaths, (targetPath) => {
        navigateToRepoPath(targetPath);
      });
    }

    const toggleRawBtn = $("btn-toggle-diagram-raw");
    if (toggleRawBtn) {
      toggleRawBtn.addEventListener("click", () => {
        state.diagramRawMode = !state.diagramRawMode;
        renderDrawerBody();
      });
    }

    const switchModeBtn = $("btn-switch-diagram-mode");
    if (switchModeBtn) {
      switchModeBtn.addEventListener("click", () => {
        state.diagramMode = state.diagramMode === "dependency" ? "architecture" : "dependency";
        renderDrawerBody();
      });
    }

    const copyMermaidBtn = $("btn-copy-mermaid");
    if (copyMermaidBtn && activeDiagramCode) {
      copyMermaidBtn.addEventListener("click", () => {
        copyTextToClipboard(activeDiagramCode, "已复制 Mermaid 架构图代码");
      });
    }

    const buildBtn = $("btn-build-graph");
    if (buildBtn) buildBtn.addEventListener("click", () => buildCodeGraph(false));

    const rebuildBtn = $("btn-rebuild-graph");
    if (rebuildBtn) rebuildBtn.addEventListener("click", () => buildCodeGraph(true));

    body.querySelectorAll(".js-slice-target").forEach((btn) => {
      btn.addEventListener("click", () => loadExtractionSlice(btn.dataset.path));
    });

    body.querySelectorAll(".js-diagram-jump").forEach((btn) => {
      btn.addEventListener("click", () => navigateToRepoPath(btn.dataset.path));
    });

    const attachBundleBtn = $("btn-attach-slice-bundle");
    if (attachBundleBtn && state.activeGraphSlice) {
      attachBundleBtn.addEventListener("click", () => {
        const bundle = state.activeGraphSlice.recommended_bundle || [];
        state.attachedFiles = new Set(bundle.slice(0, 4));
        showToast(`已附加 ${state.attachedFiles.size} 个依赖文件到 AI 追问`);
        switchDrawerTab("ask");
      });
    }

    const filterInput = $("file-tree-filter");
    if (filterInput) {
      filterInput.addEventListener("input", () => {
        const pos = filterInput.selectionStart;
        state.fileTreeQuery = filterInput.value;
        renderDrawerBody();
        const nextInput = $("file-tree-filter");
        if (nextInput) {
          nextInput.focus();
          if (typeof pos === "number") nextInput.setSelectionRange(pos, pos);
        }
      });
    }

    body.querySelectorAll(".js-preview-file").forEach((btn) => {
      btn.addEventListener("click", () => previewRepoFile(btn.dataset.path));
    });
    body.querySelectorAll(".js-attach-file").forEach((btn) => {
      btn.addEventListener("click", () => {
        const p = btn.dataset.path;
        if (state.attachedFiles.has(p)) {
          state.attachedFiles.delete(p);
        } else {
          if (state.attachedFiles.size >= 4) {
            showToast("最多同时附加 4 个源码文件");
            return;
          }
          state.attachedFiles.add(p);
        }
        renderDrawerBody();
      });
    });

    const copySrcBtn = $("btn-copy-source");
    if (copySrcBtn && state.activeFilePreview) {
      copySrcBtn.addEventListener("click", () => {
        copyTextToClipboard(state.activeFilePreview.content, "已复制源码内容");
      });
    }

    const jumpBtn = $("btn-jump-to-ask");
    if (jumpBtn) {
      jumpBtn.addEventListener("click", () => switchDrawerTab("ask"));
    }
  } else if (state.activeDrawerTab === "ask") {
    const attachedArr = Array.from(state.attachedFiles);
    const attachedHtml = attachedArr.length
      ? attachedArr
          .map(
            (p) =>
              `<span class="selected-chip">${escapeHtml(p)} <button type="button" class="js-unattach-file" data-path="${escapeHtml(p)}" aria-label="移除">&times;</button></span>`
          )
          .join("")
      : `<span>未附加特定源码文件（可在「技术栈与源码浏览」中点选最多 4 个代码文件）</span>`;

    const qaHtml = state.qaHistory
      .map(
        (qa) => `
          <div class="ask-answer-card">
            <div style="font-weight:600;margin-bottom:6px;">问：${escapeHtml(qa.question)}</div>
            ${
              qa.referenced_files && qa.referenced_files.length
                ? `<div style="font-size:11.5px;color:var(--ink-muted);margin-bottom:6px;">参考源码：${qa.referenced_files.map((f) => `<code>${escapeHtml(f)}</code>`).join(" ")}</div>`
                : ""
            }
            <div class="markdown-body" style="background:transparent;border:none;padding:0;">${renderCleanMarkdown(qa.answer)}</div>
          </div>
        `
      )
      .join("");

    const currentTags = new Set(item.user_tags || []);
    const tagsHtml = DEFAULT_TAGS.map(
      (tag) =>
        `<button type="button" class="tag-toggle-chip js-tag-toggle ${currentTags.has(tag) ? "is-on" : ""}" data-tag="${escapeHtml(tag)}">${escapeHtml(tag)}</button>`
    ).join("");

    const historyHtml = state.repoAnalysisHistory
      .slice(0, 6)
      .map(
        (entry) => `
          <div class="history-entry">
            <div style="display:flex;justify-content:space-between;gap:8px;margin-bottom:4px;">
              <strong>匹配度 ${entry.analysis.match_score}/100（${escapeHtml(entry.analysis.reference_type)}）</strong>
              <span style="color:var(--ink-muted);font-family:var(--font-mono);font-size:11px;">${escapeHtml(entry.created_at.slice(0, 16).replace("T", " "))}</span>
            </div>
            <div style="color:var(--ink-secondary);">需求视角：${escapeHtml(entry.requirement)}</div>
          </div>
        `
      )
      .join("");

    body.innerHTML = `
      <div class="detail-block">
        <h3>针对该仓库提问</h3>
        <div class="ask-box">
          <div class="attached-files-row">${attachedHtml}</div>
          <textarea id="drawer-ask-input" rows="2" placeholder="例如：核心任务调度是怎么实现的？如果要单独抽取它的权限模块，需要依赖哪些文件？（Ctrl/Cmd+Enter 发送）"></textarea>
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;">
            <div class="preset-list">
              <button type="button" class="preset-btn js-ask-preset" data-q="核心业务模块是如何分层的？如果只想借鉴核心流程，应该先看哪几个文件？">先看哪些核心文件</button>
              <button type="button" class="preset-btn js-ask-preset" data-q="这个项目二次开发和私有化部署的难点或坑主要在哪里？">二次开发难点</button>
            </div>
            <button type="button" class="btn btn-primary btn-xs" id="btn-drawer-ask">发送提问</button>
          </div>
        </div>
        ${qaHtml}
      </div>

      <div class="detail-block">
        <h3>个人调研笔记与状态标签</h3>
        <div class="notes-card">
          <div class="tag-toggle-row">${tagsHtml}</div>
          <textarea id="drawer-note-input" rows="3" placeholder="记录你对这个项目的调研结论、准备借鉴的模块或待验证项">${escapeHtml(item.user_note || "")}</textarea>
          <div style="display:flex;justify-content:flex-end;">
            <button type="button" class="btn btn-outline btn-xs" id="btn-save-notes">保存笔记与标签</button>
          </div>
        </div>
      </div>

      <div class="detail-block">
        <h3>历史多视角评估记录（${state.repoAnalysisHistory.length} 条）</h3>
        ${historyHtml || "<p>暂无历史记录。</p>"}
      </div>
    `;

    body.querySelectorAll(".js-unattach-file").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.attachedFiles.delete(btn.dataset.path);
        renderDrawerBody();
      });
    });

    body.querySelectorAll(".js-ask-preset").forEach((btn) => {
      btn.addEventListener("click", () => {
        $("drawer-ask-input").value = btn.dataset.q;
        $("drawer-ask-input").focus();
      });
    });

    const sendAsk = async () => {
      const q = $("drawer-ask-input").value.trim();
      if (q.length < 2) return;
      const askBtn = $("btn-drawer-ask");
      const targetFullName = item.repo.full_name;
      askBtn.disabled = true;
      askBtn.textContent = "分析中";
      try {
        const resp = await fetch(`/api/repos/${encodeRepoPath(targetFullName)}/ask`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            question: q,
            file_paths: Array.from(state.attachedFiles),
          }),
        });
        const data = await resp.json();
        if (!resp.ok) throw new Error(data.detail || "提问失败");
        if (state.activeDrawerRepo && state.activeDrawerRepo.repo.full_name === targetFullName) {
          state.qaHistory.unshift(data);
          renderDrawerBody();
        }
        if (data.fallback_reason) showToast(data.fallback_reason);
      } catch (err) {
        showToast(err.message);
      } finally {
        const b = $("btn-drawer-ask");
        if (b) {
          b.disabled = false;
          b.textContent = "发送提问";
        }
      }
    };

    $("btn-drawer-ask").addEventListener("click", sendAsk);
    $("drawer-ask-input").addEventListener("keydown", (ev) => {
      if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
        ev.preventDefault();
        sendAsk();
      }
    });

    body.querySelectorAll(".js-tag-toggle").forEach((btn) => {
      btn.addEventListener("click", () => btn.classList.toggle("is-on"));
    });

    $("btn-save-notes").addEventListener("click", async () => {
      const noteText = $("drawer-note-input").value.trim();
      const selectedTags = Array.from(body.querySelectorAll(".js-tag-toggle.is-on")).map((b) => b.dataset.tag);
      const resp = await fetch(`/api/repos/${encodeRepoPath(item.repo.full_name)}/notes`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ user_note: noteText, user_tags: selectedTags }),
      });
      if (!resp.ok) {
        showToast("保存失败");
        return;
      }
      item.user_note = noteText;
      item.user_tags = selectedTags;
      syncItemAcrossState(item);
      renderDiscoverResults();
      if (state.view === "library") loadLibrary();
      showToast("笔记与标签已保存");
    });
  } else if (state.activeDrawerTab === "health") {
    const sub = h.sub_scores;
    const bars = [
      { label: "开发活跃度", val: sub.activity },
      { label: "社区影响力", val: sub.community },
      { label: "工程与维护", val: sub.maintenance },
      { label: "文档与合规治理", val: sub.governance },
    ];
    const ext = h.external || null;
    const sc = ext && ext.scorecard ? ext.scorecard : null;
    const od = ext && ext.opendigger ? ext.opendigger : null;

    let externalHtml = "";
    if (sc || od) {
      const scHtml = sc
        ? `
          <div class="ext-card">
            <div class="ext-card-head">
              <div>
                <div class="ext-card-kicker">OpenSSF Scorecard</div>
                <div class="ext-big-num">${sc.score.toFixed(1)}<span>/10</span></div>
              </div>
              <div class="ext-card-meta">
                ${sc.date ? `<span>检测于 ${escapeHtml(sc.date)}</span>` : ""}
                ${
                  sc.source_url
                    ? `<a class="link-btn" href="${escapeHtml(sc.source_url)}" target="_blank" rel="noopener noreferrer">查看完整报告</a>`
                    : ""
                }
              </div>
            </div>
            ${
              sc.checks && sc.checks.length
                ? `<div class="scorecard-checks-grid">
                    ${sc.checks
                      .map((chk) => {
                        const tone = chk.score >= 7 ? "is-good" : chk.score >= 4 ? "is-mid" : "is-bad";
                        return `
                          <div class="sc-check-item" title="${escapeHtml(chk.reason || chk.name)}">
                            <span class="sc-check-name">${escapeHtml(chk.name)}</span>
                            <span class="sc-check-score ${tone}">${chk.score}/10</span>
                          </div>
                        `;
                      })
                      .join("")}
                  </div>`
                : ""
            }
          </div>
        `
        : "";

      const odHtml = od
        ? `
          <div class="ext-card">
            <div class="ext-card-head">
              <div>
                <div class="ext-card-kicker">OpenDigger 生态指标${od.latest_month ? ` · ${escapeHtml(od.latest_month)}` : ""}</div>
                <div class="od-metrics-row">
                  <div class="od-metric">
                    <span class="od-label">OpenRank</span>
                    <strong>${od.openrank !== null && od.openrank !== undefined ? od.openrank.toFixed(1) : "-"}</strong>
                  </div>
                  <div class="od-metric">
                    <span class="od-label">Bus Factor（巴士系数）</span>
                    <strong>${od.bus_factor !== null && od.bus_factor !== undefined ? od.bus_factor : "-"}</strong>
                  </div>
                </div>
              </div>
            </div>
            <div class="od-trends-grid">
              <div>
                <div class="slice-col-label">近 6 个月 OpenRank 趋势</div>
                ${renderMiniSparkBars(od.openrank_trend || [], "#2563eb")}
              </div>
              <div>
                <div class="slice-col-label">近 6 个月 Bus Factor 趋势</div>
                ${renderMiniSparkBars(od.bus_factor_trend || [], "#059669")}
              </div>
            </div>
          </div>
        `
        : "";

      externalHtml = `
        <div class="detail-block">
          <h3>外部权威安全与生态指标（零 GitHub API 额度）</h3>
          <div class="ext-metrics-stack">
            ${scHtml}
            ${odHtml}
          </div>
        </div>
      `;
    } else {
      externalHtml = `
        <div class="detail-block">
          <h3>外部权威安全与生态指标</h3>
          <div class="ext-empty-note">
            当前仓库暂未被 OpenSSF Scorecard / OpenDigger 公开收录，或为历史缓存记录；可点击顶部「刷新数据」重新拉取。
          </div>
        </div>
      `;
    }

    body.innerHTML = `
      <div class="detail-block">
        <h3>综合健康度 ${h.total_score}/100（${escapeHtml(h.grade)}）</h3>
        <div class="meta-strip" style="margin-top:8px;">
          <span>Stars ${r.stars.toLocaleString()}</span>
          <span>Forks ${r.forks.toLocaleString()}</span>
          <span>Open Issues ${r.open_issues}</span>
          <span>月均增星 +${h.stars_per_month}</span>
          <span>近 30 天提交 ${r.recent_commits_30d}</span>
          <span>开源协议 ${escapeHtml(h.license_type)}</span>
        </div>
      </div>

      <div class="health-bars">
        ${bars
          .map(
            (b) => `
              <div class="health-bar-item">
                <div class="health-bar-head">
                  <span>${b.label}</span>
                  <span>${b.val}/25</span>
                </div>
                <div class="progress-track">
                  <div class="progress-fill" style="width:${Math.round((b.val / 25) * 100)}%"></div>
                </div>
              </div>
            `
          )
          .join("")}
      </div>

      ${externalHtml}

      <div class="detail-block">
        <h3>正向健康信号</h3>
        <ul class="detail-list">
          ${(h.signals || []).map((s) => `<li>${escapeHtml(s)}</li>`).join("") || "<li>暂无明显正向信号</li>"}
        </ul>
      </div>

      <div class="detail-block">
        <h3>风险与注意点</h3>
        <ul class="detail-list">
          ${(h.warnings || []).map((w) => `<li>${escapeHtml(w)}</li>`).join("") || "<li>未检测到明显维护或协议告警</li>"}
        </ul>
      </div>
    `;
  } else {
    body.innerHTML = `
      <div class="detail-block">
        <div class="readme-toolbar">
          <h3 style="margin:0;">README 摘要</h3>
          <button type="button" class="btn btn-outline btn-xs" id="btn-toggle-readme-mode">
            ${state.readmeRawMode ? "切换排版视图" : "查看原始 Markdown"}
          </button>
        </div>
        ${
          state.readmeRawMode
            ? `<pre class="readme-pre">${escapeHtml(r.readme_excerpt || "该仓库未提供 README 或抓取为空。")}</pre>`
            : `<div class="markdown-body">${renderCleanMarkdown(r.readme_excerpt)}</div>`
        }
      </div>
    `;
    $("btn-toggle-readme-mode").addEventListener("click", () => {
      state.readmeRawMode = !state.readmeRawMode;
      renderDrawerBody();
    });
  }
  body.scrollTop = prevScroll;
}

// ---- Compare Selection & Matrix ----
function toggleCompareSelection(fullName, checked) {
  if (checked) {
    if (state.selectedCompare.size >= 5) {
      showToast("单次最多支持横向对比 5 个项目");
      renderDiscoverResults();
      if (state.view === "library") loadLibrary();
      return;
    }
    state.selectedCompare.add(fullName);
  } else {
    state.selectedCompare.delete(fullName);
  }
  updateCompareTray();
  renderCompareSelection();
  syncRowSelectionStyles();
  if (state.view === "compare") {
    renderCompareQuickPickList();
  }
}

function syncRowSelectionStyles() {
  document.querySelectorAll(".dossier-row").forEach((row) => {
    const name = row.dataset.fullName;
    const selected = state.selectedCompare.has(name);
    row.classList.toggle("is-selected", selected);
    const cb = row.querySelector(".js-compare-toggle");
    if (cb) cb.checked = selected;
  });
  if (state.activeDrawerRepo) {
    $("drawer-btn-compare").textContent = state.selectedCompare.has(state.activeDrawerRepo.repo.full_name)
      ? "已选对比"
      : "对比";
  }
}

function updateCompareTray() {
  const count = state.selectedCompare.size;
  $("compare-count").textContent = String(count);
  const tray = $("compare-tray");
  const isVisible = count > 0 && state.view !== "compare";
  if (!isVisible) {
    tray.classList.add("is-hidden");
  } else {
    tray.classList.remove("is-hidden");
    $("tray-count-text").textContent = `已选 ${count} 个对比项目`;
    $("btn-tray-go").disabled = count < 2;
  }
  document.body.classList.toggle("has-compare-dock", isVisible);
}

function renderCompareSelection() {
  const chips = $("compare-selected-chips");
  const names = Array.from(state.selectedCompare);
  $("btn-run-compare").disabled = names.length < 2;

  if (!names.length) {
    chips.innerHTML = `<span style="font-size:12.5px;color:var(--ink-muted);">尚未选择项目。可在下方快速点选项目库中的仓库，或在「需求探索」「项目库」勾选「对比」。</span>`;
    return;
  }
  chips.innerHTML = names
    .map(
      (n) =>
        `<span class="selected-chip">${escapeHtml(n)} <button type="button" data-remove-compare="${escapeHtml(n)}" aria-label="移除">&times;</button></span>`
    )
    .join("");
  chips.querySelectorAll("button[data-remove-compare]").forEach((btn) => {
    btn.addEventListener("click", () => {
      toggleCompareSelection(btn.dataset.removeCompare, false);
    });
  });
}

async function loadCompareQuickPick() {
  try {
    const resp = await fetch("/api/repos?limit=12");
    if (!resp.ok) return;
    state.libraryRepos = await resp.json();
    renderCompareQuickPickList();
  } catch {
    // ignore
  }
}

function renderCompareQuickPickList() {
  const block = $("compare-quick-pick");
  const list = $("compare-quick-pick-list");
  const candidates = (state.libraryRepos || []).filter((it) => !state.selectedCompare.has(it.repo.full_name));
  if (!candidates.length) {
    block.classList.add("is-hidden");
    return;
  }
  block.classList.remove("is-hidden");
  list.innerHTML = candidates
    .slice(0, 8)
    .map(
      (it) =>
        `<button type="button" class="preset-btn js-quick-pick-repo" data-repo="${escapeHtml(it.repo.full_name)}">+ ${escapeHtml(it.repo.full_name)}</button>`
    )
    .join("");
  list.querySelectorAll(".js-quick-pick-repo").forEach((btn) => {
    btn.addEventListener("click", () => toggleCompareSelection(btn.dataset.repo, true));
  });
}

function findBestWinnersForRow(row, names) {
  const dim = row.dimension || "";
  const isExternal = dim.includes("权威安全");
  if (!dim.includes("匹配度") && !dim.includes("健康度") && !dim.includes("社区规模") && !isExternal) {
    return new Set();
  }
  let maxVal = -1;
  const scores = new Map();
  for (const name of names) {
    const text = String((row.values && row.values[name]) || "");
    let match = null;
    if (dim.includes("社区规模")) {
      match = text.match(/★\s*([\d,]+)/);
    } else if (isExternal) {
      match = text.match(/Scorecard\s+([\d.]+)\s*\/\s*10/i);
    } else {
      match = text.match(/(\d+)\s*\/\s*100/);
    }
    if (match) {
      const val = Number(match[1].replaceAll(",", ""));
      if (!Number.isNaN(val)) {
        scores.set(name, val);
        if (val > maxVal) maxVal = val;
      }
    }
  }
  const winners = new Set();
  if (maxVal > 0) {
    for (const [name, val] of scores.entries()) {
      if (val === maxVal) winners.add(name);
    }
  }
  return winners.size < names.length ? winners : new Set();
}

async function runComparison() {
  const names = Array.from(state.selectedCompare);
  if (names.length < 2) return;

  const req = $("compare-requirement-input").value.trim() || state.currentRequirement || "";
  $("compare-loading").classList.remove("is-hidden");
  $("btn-run-compare").disabled = true;

  try {
    const resp = await fetch("/api/compare", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ repo_full_names: names, requirement: req }),
    });
    const data = await resp.json();
    if (!resp.ok) throw new Error(data.detail || "对比生成失败");
    state.currentComparison = data;
    renderComparisonReport(data);
    loadPastComparisons();
    showToast(data.fallback_reason || "对比矩阵已生成");
  } catch (err) {
    showToast(err.message);
  } finally {
    $("compare-loading").classList.add("is-hidden");
    $("btn-run-compare").disabled = state.selectedCompare.size < 2;
  }
}

function renderComparisonReport(report) {
  state.currentComparison = report;
  const container = $("compare-result");
  container.classList.remove("is-hidden");
  $("btn-export-compare-md").classList.remove("is-hidden");
  $("btn-copy-compare-md").classList.remove("is-hidden");

  const names = report.repo_full_names || [];
  const bestForHtml = names
    .map(
      (n) => `
        <div class="best-for-card">
          <h4>${escapeHtml(n)}</h4>
          <p>${escapeHtml((report.best_for && report.best_for[n]) || "-")}</p>
        </div>
      `
    )
    .join("");

  const headCols = names.map((n) => `<th>${escapeHtml(n)}</th>`).join("");
  const bodyRows = (report.matrix || [])
    .map((row) => {
      const winners = findBestWinnersForRow(row, names);
      const tds = names
        .map((n) => {
          const cls = winners.has(n) ? ' class="matrix-cell-best"' : "";
          return `<td${cls}>${escapeHtml(row.values[n] || "-")}</td>`;
        })
        .join("");
      return `<tr><th>${escapeHtml(row.dimension)}</th>${tds}</tr>`;
    })
    .join("");

  container.innerHTML = `
    ${
      report.fallback_reason
        ? `<div class="banner banner-warn" style="margin-bottom:14px;">${escapeHtml(report.fallback_reason)}</div>`
        : ""
    }
    <div class="recommendation-box">
      <h3>综合选型与借鉴建议</h3>
      <p>${formatInlineMarkdown(report.recommendation)}</p>
    </div>

    <div class="best-for-grid">${bestForHtml}</div>

    <div class="matrix-wrap">
      <table class="matrix-table">
        <thead>
          <tr>
            <th>对比维度</th>
            ${headCols}
          </tr>
        </thead>
        <tbody>
          ${bodyRows}
        </tbody>
      </table>
    </div>
  `;
}

async function loadPastComparisons() {
  try {
    const resp = await fetch("/api/comparisons?limit=8");
    if (!resp.ok) return;
    const items = await resp.json();
    const sec = $("past-comparisons-section");
    const list = $("past-comparisons-list");
    if (!items.length) {
      sec.classList.add("is-hidden");
      return;
    }
    sec.classList.remove("is-hidden");
    list.innerHTML = items
      .map(
        (c, idx) => `
          <div class="history-card-wrap">
            <button type="button" class="history-card" data-cmp-idx="${idx}">
              <div style="font-family:var(--font-mono);font-size:12px;font-weight:600;margin-bottom:5px;padding-right:18px;">
                ${escapeHtml(c.repo_full_names.join(" vs "))}
              </div>
              <div style="font-size:12px;color:var(--ink-secondary);">
                ${escapeHtml((c.requirement || "多项目综合对比").slice(0, 64))}
              </div>
            </button>
            <button type="button" class="history-card-del" data-del-cmp="${escapeHtml(c.id)}" aria-label="删除对比记录" title="删除该对比记录">&times;</button>
          </div>
        `
      )
      .join("");

    list.querySelectorAll(".history-card").forEach((btn) => {
      btn.addEventListener("click", () => {
        const item = items[Number(btn.dataset.cmpIdx)];
        if (item) renderComparisonReport(item);
      });
    });
    list.querySelectorAll(".history-card-del").forEach((btn) => {
      btn.addEventListener("click", async (ev) => {
        ev.stopPropagation();
        if (btn.disabled) return;
        btn.disabled = true;
        try {
          const cid = btn.dataset.delCmp;
          const delResp = await fetch(`/api/comparisons/${encodeURIComponent(cid)}`, { method: "DELETE" });
          if (delResp.ok) {
            if (state.currentComparison && state.currentComparison.id === cid) {
              state.currentComparison = null;
              $("compare-result").classList.add("is-hidden");
              $("compare-result").innerHTML = "";
              $("btn-export-compare-md").classList.add("is-hidden");
              $("btn-copy-compare-md").classList.add("is-hidden");
            }
            showToast("已删除对比记录");
            loadPastComparisons();
          } else {
            showToast("删除对比记录失败");
          }
        } catch {
          showToast("删除对比记录失败");
        } finally {
          btn.disabled = false;
        }
      });
    });
  } catch {
    // ignore
  }
}

async function fetchCurrentComparisonMarkdown() {
  if (!state.currentComparison) return null;
  const resp = await fetch("/api/compare/markdown", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(state.currentComparison),
  });
  if (!resp.ok) {
    showToast("生成对比 Markdown 失败");
    return null;
  }
  return await resp.text();
}

async function exportCurrentComparisonMarkdown() {
  const text = await fetchCurrentComparisonMarkdown();
  if (!text) return;
  downloadTextFile(`comparison_${state.currentComparison.id}.md`, text);
  showToast("对比报告已导出");
}

async function copyCurrentComparisonMarkdown() {
  const text = await fetchCurrentComparisonMarkdown();
  if (!text) return;
  await copyTextToClipboard(text, "已复制对比报告 Markdown");
}

function downloadTextFile(filename, content, mime = "text/markdown;charset=utf-8") {
  const blob = new Blob([content], { type: mime });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

// ---- Wire Events ----
function init() {
  $("brand-home").addEventListener("click", () => {
    switchView("discover");
    updateCompareTray();
  });
  document.querySelectorAll(".nav-link").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchView(btn.dataset.view);
      updateCompareTray();
    });
  });

  document.querySelectorAll(".segment-btn").forEach((btn) => {
    btn.addEventListener("click", () => switchInputMode(btn.dataset.inputMode));
  });

  document.querySelectorAll(".preset-btn[data-preset]").forEach((chip) => {
    chip.addEventListener("click", () => {
      $("requirement-input").value = chip.dataset.preset;
      $("requirement-input").focus();
    });
  });

  $("btn-fill-direct-sample").addEventListener("click", () => {
    $("direct-repos-input").value = "fastapi/fastapi\nlanggenius/dify\ninfiniflow/ragflow";
    $("direct-repos-input").focus();
  });

  document.querySelectorAll(".js-quick-run").forEach((btn) => {
    btn.addEventListener("click", () => {
      switchInputMode("requirement");
      $("requirement-input").value = btn.dataset.preset;
      handleDiscoverSubmit();
    });
  });

  document.querySelectorAll(".preset-btn[data-provider]").forEach((chip) => {
    chip.addEventListener("click", () => {
      const p = PROVIDER_PRESETS[chip.dataset.provider];
      if (p) {
        $("cfg-llm-base").value = p.base;
        $("cfg-llm-model").value = p.model;
      }
    });
  });

  $("discover-form").addEventListener("submit", handleDiscoverSubmit);
  $("requirement-input").addEventListener("keydown", (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
      ev.preventDefault();
      handleDiscoverSubmit();
    }
  });
  $("btn-stop-discover").addEventListener("click", stopDiscoverStream);

  $("direct-form").addEventListener("submit", handleDirectSubmit);
  $("direct-repos-input").addEventListener("keydown", (ev) => {
    if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") {
      ev.preventDefault();
      $("direct-form").requestSubmit();
    }
  });

  $("results-sort-select").addEventListener("change", renderDiscoverResults);
  document.querySelectorAll("#results-ref-filters .filter-pill").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.discoverRefFilter = btn.dataset.refFilter || "";
      syncRefFilterButtons();
      renderDiscoverResults();
    });
  });

  $("btn-export-batch-md").addEventListener("click", () => exportBatch("markdown"));
  $("btn-export-batch-csv").addEventListener("click", () => exportBatch("csv"));
  $("btn-export-batch-json").addEventListener("click", () => exportBatch("json"));

  $("library-search").addEventListener("input", debouncedLoadLibrary);
  $("library-lang-filter").addEventListener("change", loadLibrary);
  $("library-tag-filter").addEventListener("change", loadLibrary);
  $("library-sort-filter").addEventListener("change", loadLibrary);
  $("library-bookmarked-only").addEventListener("change", loadLibrary);
  $("btn-refresh-library").addEventListener("click", loadLibrary);

  $("btn-tray-clear").addEventListener("click", () => {
    state.selectedCompare.clear();
    updateCompareTray();
    syncRowSelectionStyles();
  });
  $("btn-tray-go").addEventListener("click", () => {
    switchView("compare");
    updateCompareTray();
    if (state.selectedCompare.size >= 2) {
      runComparison();
    }
  });
  $("btn-run-compare").addEventListener("click", runComparison);
  $("btn-copy-compare-md").addEventListener("click", copyCurrentComparisonMarkdown);
  $("btn-export-compare-md").addEventListener("click", exportCurrentComparisonMarkdown);

  $("drawer-close").addEventListener("click", closeDrawer);
  $("drawer-backdrop").addEventListener("click", (e) => {
    if (e.target === $("drawer-backdrop")) closeDrawer();
  });
  document.querySelectorAll(".drawer-tab").forEach((tab) => {
    tab.addEventListener("click", () => switchDrawerTab(tab.dataset.drawerTab));
  });
  $("drawer-btn-bookmark").addEventListener("click", () => {
    if (!state.activeDrawerRepo) return;
    toggleBookmark(state.activeDrawerRepo.repo.full_name, !state.activeDrawerRepo.bookmarked);
  });
  $("drawer-btn-compare").addEventListener("click", () => {
    if (!state.activeDrawerRepo) return;
    const name = state.activeDrawerRepo.repo.full_name;
    toggleCompareSelection(name, !state.selectedCompare.has(name));
  });
  $("drawer-btn-refresh").addEventListener("click", refreshActiveRepo);
  $("drawer-btn-copy-md").addEventListener("click", copyActiveRepoMarkdown);
  $("drawer-btn-export").addEventListener("click", () => {
    if (!state.activeDrawerRepo) return;
    const fullName = state.activeDrawerRepo.repo.full_name;
    window.open(`/api/repos/${encodeRepoPath(fullName)}/markdown`, "_blank");
  });

  $("btn-open-settings").addEventListener("click", openSettingsModal);
  $("settings-close").addEventListener("click", closeSettingsModal);
  $("settings-cancel").addEventListener("click", closeSettingsModal);
  $("settings-backdrop").addEventListener("click", (e) => {
    if (e.target === $("settings-backdrop")) closeSettingsModal();
  });
  $("settings-test-btn").addEventListener("click", testSettingsConnection);
  $("settings-form").addEventListener("submit", saveSettings);

  const copyMcpHttpBtn = $("btn-copy-mcp-http");
  if (copyMcpHttpBtn) {
    copyMcpHttpBtn.addEventListener("click", () => {
      const snippet = JSON.stringify(
        {
          mcpServers: {
            reposcout: {
              url: `${window.location.origin}/mcp`,
            },
          },
        },
        null,
        2
      );
      copyTextToClipboard(snippet, "已复制 HTTP MCP 配置 JSON");
    });
  }

  const copyMcpStdioBtn = $("btn-copy-mcp-stdio");
  if (copyMcpStdioBtn) {
    copyMcpStdioBtn.addEventListener("click", () => {
      const snippet = JSON.stringify(
        {
          mcpServers: {
            reposcout: {
              command: "python3",
              args: ["-m", "app.mcp_server"],
              cwd: (state.mcpInfo && state.mcpInfo.project_root) || "/path/to/RepoScout",
            },
          },
        },
        null,
        2
      );
      copyTextToClipboard(snippet, "已复制 Stdio MCP 配置 JSON");
    });
  }

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (closeActiveCustomSelect(true)) return;
      if (!$("settings-backdrop").classList.contains("is-hidden")) {
        closeSettingsModal();
        return;
      }
      if (!$("drawer-backdrop").classList.contains("is-hidden")) {
        closeDrawer();
      }
    }
  });

  enhanceCustomSelects();
  loadSystemStatus();
  loadRecentSessions();
}

document.addEventListener("DOMContentLoaded", init);
