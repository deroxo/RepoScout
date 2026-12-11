(() => {
  const state = {
    view: "discover",
    inputMode: "requirement",
    discoverResults: [],
    currentRequirement: "",
    libraryRepos: [],
    selectedCompare: new Set(),
    currentComparison: null,
    activeDrawerRepo: null,
    activeDrawerTab: "overview",
    activeFilePreview: null,
    attachedFiles: new Set(),
    qaHistory: [],
    repoAnalysisHistory: [],
    readmeRawMode: false,
    isStreaming: false,
    abortController: null,
    config: null,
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

  function escapeHtml(str) {
    return String(str ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function formatInlineMarkdown(str) {
    let out = escapeHtml(str);
    out = out.replace(/`([^`]+)`/g, "<code>$1</code>");
    out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
    out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^)]+)\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>');
    return out;
  }

  function renderCleanMarkdown(raw) {
    if (!raw || !raw.trim()) {
      return "<p>该仓库未提供 README 或抓取为空。</p>";
    }
    let text = raw
      .replace(/<!--[\s\S]*?-->/g, "")
      .replace(/<img[^>]*>/gi, "")
      .replace(/<\/?(div|p|span|center|picture|source|a|br|hr|table|tr|td|th|thead|tbody|details|summary)[^>]*>/gi, "\n")
      .replace(/\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)/g, "")
      .replace(/!\[[^\]]*\]\([^)]*\)/g, "");

    const lines = text.split(/\r?\n/);
    const out = [];
    let inCode = false;
    let codeBuf = [];
    let inList = false;

    const closeList = () => {
      if (inList) {
        out.push("</ul>");
        inList = false;
      }
    };

    for (const rawLine of lines) {
      const line = rawLine.trimEnd();
      if (line.trim().startsWith("```")) {
        closeList();
        if (inCode) {
          out.push(`<pre><code>${escapeHtml(codeBuf.join("\n"))}</code></pre>`);
          codeBuf = [];
          inCode = false;
        } else {
          inCode = true;
        }
        continue;
      }
      if (inCode) {
        codeBuf.push(rawLine);
        continue;
      }

      const trimmed = line.trim();
      if (!trimmed) {
        closeList();
        continue;
      }

      const heading = trimmed.match(/^(#{1,4})\s+(.+)$/);
      if (heading) {
        closeList();
        const level = heading[1].length;
        out.push(`<h${level}>${formatInlineMarkdown(heading[2])}</h${level}>`);
        continue;
      }

      if (trimmed.startsWith(">")) {
        closeList();
        out.push(`<blockquote>${formatInlineMarkdown(trimmed.replace(/^>\s*/, ""))}</blockquote>`);
        continue;
      }

      const bullet = trimmed.match(/^[-*•]\s+(.+)$/);
      if (bullet) {
        if (!inList) {
          out.push("<ul>");
          inList = true;
        }
        out.push(`<li>${formatInlineMarkdown(bullet[1])}</li>`);
        continue;
      }

      closeList();
      out.push(`<p>${formatInlineMarkdown(trimmed)}</p>`);
    }

    if (inCode && codeBuf.length) {
      out.push(`<pre><code>${escapeHtml(codeBuf.join("\n"))}</code></pre>`);
    }
    closeList();
    return out.join("") || "<p>README 内容为空。</p>";
  }

  function formatStars(num) {
    if (num >= 1000) return `${(num / 1000).toFixed(1)}k`;
    return String(num);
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
      loadPastComparisons();
    }
  }

  function switchInputMode(mode) {
    state.inputMode = mode;
    document.querySelectorAll(".segment-btn").forEach((btn) => {
      btn.classList.toggle("is-active", btn.dataset.inputMode === mode);
    });
    $("discover-form").classList.toggle("is-hidden", mode !== "requirement");
    $("direct-form").classList.toggle("is-hidden", mode !== "direct");
  }

  // ---- Health & Settings ----
  async function loadSystemStatus() {
    try {
      const resp = await fetch("/api/health");
      if (!resp.ok) return;
      const data = await resp.json();
      state.config = data.config;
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
    $("settings-backdrop").classList.remove("is-hidden");
    $("settings-test-result").classList.add("is-hidden");
    await loadSystemStatus();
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
        : "未配置 API Key，当前使用内置规则分析模式";
    } catch {
      showToast("读取设置失败");
    }
  }

  function closeSettingsModal() {
    $("settings-backdrop").classList.add("is-hidden");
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
      if (!resp.ok) throw new Error("保存配置失败");
      await loadSystemStatus();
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
            <button type="button" class="history-item-btn" data-session-id="${escapeHtml(s.id)}" title="${escapeHtml(s.requirement)}">
              <span class="history-item-text">${escapeHtml(s.requirement)}</span>
              <span class="history-item-count">${s.repo_count}</span>
            </button>
          `
        )
        .join("");

      list.querySelectorAll(".history-item-btn").forEach((btn) => {
        btn.addEventListener("click", () => loadSessionDetail(btn.dataset.sessionId));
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
      $("requirement-input").value = data.requirement;
      renderQueries(data.planned_queries || []);
      $("progress-panel").classList.add("is-hidden");
      renderDiscoverResults();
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
        const text = await resp.text();
        throw new Error(text || "检索请求失败");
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
    $("progress-message").textContent = `正在抓取并分析 ${repos.length} 个指定仓库`;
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
      state.currentRequirement = requirement;
      state.discoverResults = data;
      const fb = data.find((d) => d.analysis && d.analysis.fallback_reason);
      if (fb) showFallbackNotice(fb.analysis.fallback_reason);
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
    try {
      const resp = await fetch("/api/export/batch", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          requirement: state.currentRequirement,
          format,
          items: sortRepos(state.discoverResults, $("results-sort-select").value),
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
    const sorted = sortRepos(state.discoverResults, sortKey);
    const reqPreview = state.currentRequirement.slice(0, 56) + (state.currentRequirement.length > 56 ? "…" : "");
    $("results-subtitle").textContent = `共 ${sorted.length} 个候选项目，围绕「${reqPreview}」评估`;
    grid.innerHTML = sorted.map((item) => createDossierRowHtml(item, false)).join("");
    bindRowEvents(grid, sorted);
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
        const fullName = btn.dataset.repo;
        const nextVal = btn.dataset.bookmarked !== "1";
        await toggleBookmark(fullName, nextVal);
      });
    });

    container.querySelectorAll(".js-delete-btn").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const fullName = btn.dataset.repo;
        const resp = await fetch(`/api/repos/${encodeRepoPath(fullName)}`, { method: "DELETE" });
        if (resp.ok) {
          state.selectedCompare.delete(fullName);
          updateCompareTray();
          loadLibrary();
          showToast(`已移除 ${fullName}`);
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
  async function refreshLibraryCount() {
    try {
      const resp = await fetch("/api/repos?limit=200");
      if (!resp.ok) return;
      const items = await resp.json();
      $("library-count").textContent = String(items.length);
    } catch {
      // ignore
    }
  }

  async function loadLibrary() {
    const q = $("library-search").value.trim();
    const lang = $("library-lang-filter").value;
    const tag = $("library-tag-filter").value;
    const bookmarkedOnly = $("library-bookmarked-only").checked;
    const params = new URLSearchParams();
    if (q) params.set("q", q);
    if (lang) params.set("language", lang);
    if (tag) params.set("tag", tag);
    if (bookmarkedOnly) params.set("bookmarked_only", "true");

    try {
      const resp = await fetch(`/api/repos?${params.toString()}`);
      if (!resp.ok) return;
      const items = await resp.json();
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
      showToast("加载项目库失败");
    }
  }

  // ---- Drawer Deep Dive ----
  async function openDrawer(item) {
    state.activeDrawerRepo = item;
    state.activeDrawerTab = "overview";
    state.activeFilePreview = null;
    state.attachedFiles = new Set();
    state.qaHistory = [];
    state.repoAnalysisHistory = [];
    state.readmeRawMode = false;

    $("drawer-title").textContent = item.repo.full_name;
    $("drawer-subtitle").textContent = item.analysis.one_liner;
    $("drawer-link-github").href = item.repo.html_url;
    $("drawer-btn-bookmark").textContent = item.bookmarked ? "已收藏" : "收藏";
    $("drawer-btn-compare").textContent = state.selectedCompare.has(item.repo.full_name) ? "已选对比" : "对比";

    document.querySelectorAll(".drawer-tab").forEach((t) => {
      t.classList.toggle("is-active", t.dataset.drawerTab === "overview");
    });
    renderDrawerBody();
    $("drawer-backdrop").classList.remove("is-hidden");

    try {
      const resp = await fetch(`/api/repos/${encodeRepoPath(item.repo.full_name)}/history`);
      if (resp.ok) {
        state.repoAnalysisHistory = await resp.json();
        if (state.activeDrawerTab === "ask") renderDrawerBody();
      }
    } catch {
      // ignore
    }
  }

  function closeDrawer() {
    $("drawer-backdrop").classList.add("is-hidden");
    state.activeDrawerRepo = null;
  }

  async function refreshActiveRepo() {
    const item = state.activeDrawerRepo;
    if (!item) return;
    const btn = $("drawer-btn-refresh");
    btn.disabled = true;
    btn.textContent = "刷新中";
    try {
      const resp = await fetch(`/api/repos/${encodeRepoPath(item.repo.full_name)}/refresh`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ requirement: item.requirement || state.currentRequirement || "" }),
      });
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "刷新数据失败");
      syncItemAcrossState(data);
      $("drawer-subtitle").textContent = data.analysis.one_liner;
      renderDrawerBody();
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

  async function previewRepoFile(filePath) {
    const item = state.activeDrawerRepo;
    if (!item) return;
    state.activeFilePreview = { path: filePath, loading: true, content: "", truncated: false, error: "" };
    renderDrawerBody();

    try {
      const resp = await fetch(
        `/api/repos/${encodeRepoPath(item.repo.full_name)}/file?path=${encodeURIComponent(filePath)}`
      );
      const data = await resp.json();
      if (!resp.ok) throw new Error(data.detail || "读取文件失败");
      state.activeFilePreview = {
        path: data.path,
        loading: false,
        content: data.content,
        truncated: data.truncated,
        source: data.source,
        error: "",
      };
    } catch (err) {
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

  function renderDrawerBody() {
    const item = state.activeDrawerRepo;
    if (!item) return;
    const r = item.repo;
    const h = item.health;
    const a = item.analysis;
    const body = $("drawer-body");

    if (state.activeDrawerTab === "overview") {
      const modulesHtml = (a.reusable_modules || [])
        .map(
          (m) => `
            <div class="module-item">
              <div class="module-item-head">
                <strong>${escapeHtml(m.name)}</strong>
                ${m.path_hint ? `<code>${escapeHtml(m.path_hint)}</code>` : ""}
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

        ${
          a.fallback_reason
            ? `<div class="banner banner-warn">${escapeHtml(a.fallback_reason)}</div>`
            : ""
        }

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
    } else if (state.activeDrawerTab === "architecture") {
      const arch = a.architecture;
      const langEntries = Object.entries(r.languages || {});
      const totalBytes = langEntries.reduce((acc, [, v]) => acc + v, 0) || 1;
      const langText = langEntries
        .slice(0, 6)
        .map(([k, v]) => `${k} ${((v / totalBytes) * 100).toFixed(1)}%`)
        .join(" / ");

      const treeHtml = (r.tree_paths || [])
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
                <button type="button" class="btn btn-outline btn-xs js-attach-file" data-path="${escapeHtml(fp.path)}">
                  ${isAttached ? "已附加追问" : "附加到 AI 追问"}
                </button>
                <button type="button" class="btn btn-primary btn-xs" id="btn-jump-to-ask">前往追问</button>
              </div>
            </div>
            ${
              fp.loading
                ? `<div style="padding:16px;font-size:12px;color:var(--ink-muted);">正在读取文件内容</div>`
                : fp.error
                  ? `<div style="padding:16px;font-size:12px;color:var(--brick);">${escapeHtml(fp.error)}</div>`
                  : `<pre class="source-viewer-code">${escapeHtml(fp.content)}</pre>`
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

        <div class="detail-block">
          <h3>技术栈</h3>
          <div class="meta-stack">
            ${(arch.tech_stack || []).map((t) => `<span class="stack-chip">${escapeHtml(t)}</span>`).join("") || "<span class='stack-chip'>未知</span>"}
          </div>
        </div>

        <div class="detail-block">
          <h3>目录树与源码预览（点击任意文件在线阅读）</h3>
          <div class="file-tree-list">${treeHtml || "<div style='color:var(--ink-muted);padding:6px;'>未获取到目录树</div>"}</div>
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
      const jumpBtn = $("btn-jump-to-ask");
      if (jumpBtn) {
        jumpBtn.addEventListener("click", () => {
          state.activeDrawerTab = "ask";
          document.querySelectorAll(".drawer-tab").forEach((t) => {
            t.classList.toggle("is-active", t.dataset.drawerTab === "ask");
          });
          renderDrawerBody();
        });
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
            <textarea id="drawer-ask-input" rows="2" placeholder="例如：核心任务调度是怎么实现的？如果要单独抽取它的权限模块，需要依赖哪些文件？"></textarea>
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

      $("btn-drawer-ask").addEventListener("click", async () => {
        const q = $("drawer-ask-input").value.trim();
        if (q.length < 2) return;
        const askBtn = $("btn-drawer-ask");
        askBtn.disabled = true;
        askBtn.textContent = "分析中";
        try {
          const resp = await fetch(`/api/repos/${encodeRepoPath(item.repo.full_name)}/ask`, {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              question: q,
              file_paths: Array.from(state.attachedFiles),
            }),
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.detail || "提问失败");
          state.qaHistory.unshift(data);
          renderDrawerBody();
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
    if (count === 0 || state.view === "compare") {
      tray.classList.add("is-hidden");
    } else {
      tray.classList.remove("is-hidden");
      $("tray-count-text").textContent = `已选 ${count} 个对比项目`;
      $("btn-tray-go").disabled = count < 2;
    }
  }

  function renderCompareSelection() {
    const chips = $("compare-selected-chips");
    const names = Array.from(state.selectedCompare);
    $("btn-run-compare").disabled = names.length < 2;

    if (!names.length) {
      chips.innerHTML = `<span style="font-size:12.5px;color:var(--ink-muted);">尚未选择项目。在「需求探索」或「项目库」中勾选任意项目的「对比」即可加入。</span>`;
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
        const tds = names.map((n) => `<td>${escapeHtml(row.values[n] || "-")}</td>`).join("");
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
            <button type="button" class="history-card" data-cmp-idx="${idx}">
              <div style="font-family:var(--font-mono);font-size:12px;font-weight:600;margin-bottom:5px;">
                ${escapeHtml(c.repo_full_names.join(" vs "))}
              </div>
              <div style="font-size:12px;color:var(--ink-secondary);">
                ${escapeHtml((c.requirement || "多项目综合对比").slice(0, 64))}
              </div>
            </button>
          `
        )
        .join("");

      list.querySelectorAll(".history-card").forEach((btn) => {
        btn.addEventListener("click", () => {
          const item = items[Number(btn.dataset.cmpIdx)];
          if (item) renderComparisonReport(item);
        });
      });
    } catch {
      // ignore
    }
  }

  async function exportCurrentComparisonMarkdown() {
    if (!state.currentComparison) return;
    const resp = await fetch("/api/compare/markdown", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(state.currentComparison),
    });
    if (!resp.ok) {
      showToast("导出失败");
      return;
    }
    const text = await resp.text();
    downloadTextFile(`comparison_${state.currentComparison.id}.md`, text);
    showToast("对比报告已导出");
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

  // ---- Custom Refined Dropdown Selects ----
  let activeCustomSelect = null;

  function closeActiveCustomSelect(restoreFocus = false) {
    if (!activeCustomSelect) return;
    const { wrap, trigger, menu } = activeCustomSelect;
    wrap.classList.remove("is-open");
    trigger.setAttribute("aria-expanded", "false");
    menu.remove();
    if (restoreFocus) trigger.focus();
    activeCustomSelect = null;
  }

  function enhanceCustomSelects() {
    const selects = document.querySelectorAll("select");
    selects.forEach((sel) => {
      if (sel.dataset.cselectBound === "1") return;
      sel.dataset.cselectBound = "1";
      sel.classList.add("native-select-hidden");
      sel.tabIndex = -1;

      const wrap = document.createElement("div");
      wrap.className = "cselect";

      const trigger = document.createElement("button");
      trigger.type = "button";
      trigger.className = "cselect-trigger";
      trigger.setAttribute("role", "combobox");
      trigger.setAttribute("aria-haspopup", "listbox");
      trigger.setAttribute("aria-expanded", "false");

      const valSpan = document.createElement("span");
      valSpan.className = "cselect-value";

      const chevron = document.createElementNS("http://www.w3.org/2000/svg", "svg");
      chevron.setAttribute("viewBox", "0 0 16 16");
      chevron.setAttribute("fill", "none");
      chevron.setAttribute("aria-hidden", "true");
      chevron.classList.add("cselect-chevron");
      chevron.innerHTML =
        '<path d="M4 6l4 4 4-4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/>';

      trigger.appendChild(valSpan);
      trigger.appendChild(chevron);
      wrap.appendChild(trigger);
      sel.insertAdjacentElement("afterend", wrap);

      const syncLabel = () => {
        const opt = sel.options[sel.selectedIndex];
        valSpan.textContent = opt ? opt.textContent : "";
      };
      syncLabel();
      sel.addEventListener("change", syncLabel);

      const openMenu = () => {
        if (activeCustomSelect && activeCustomSelect.sel === sel) {
          closeActiveCustomSelect(true);
          return;
        }
        closeActiveCustomSelect(false);

        const menu = document.createElement("div");
        menu.className = "cselect-menu";
        menu.setAttribute("role", "listbox");

        let focusedIdx = Math.max(0, sel.selectedIndex);
        const optionBtns = [];

        Array.from(sel.options).forEach((opt, idx) => {
          const btn = document.createElement("button");
          btn.type = "button";
          btn.className = "cselect-option" + (idx === sel.selectedIndex ? " is-selected" : "");
          btn.setAttribute("role", "option");
          btn.setAttribute("aria-selected", idx === sel.selectedIndex ? "true" : "false");
          btn.innerHTML = `<span>${escapeHtml(opt.textContent)}</span><svg class="cselect-check" viewBox="0 0 16 16" fill="none" aria-hidden="true"><path d="M3.5 8.5l3 3 6-6.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg>`;

          btn.addEventListener("click", (ev) => {
            ev.stopPropagation();
            if (sel.selectedIndex !== idx) {
              sel.selectedIndex = idx;
              syncLabel();
              sel.dispatchEvent(new Event("change", { bubbles: true }));
            }
            closeActiveCustomSelect(true);
          });

          btn.addEventListener("mouseenter", () => {
            focusedIdx = idx;
            optionBtns.forEach((b, i) => b.classList.toggle("is-focused", i === focusedIdx));
          });

          optionBtns.push(btn);
          menu.appendChild(btn);
        });

        document.body.appendChild(menu);

        const rect = trigger.getBoundingClientRect();
        const menuWidth = Math.max(rect.width, 148);
        menu.style.minWidth = `${menuWidth}px`;
        const menuHeight = Math.min(menu.scrollHeight || 220, 330);
        const spaceBelow = window.innerHeight - rect.bottom - 10;
        const openUp = spaceBelow < menuHeight && rect.top > menuHeight + 10;
        const top = openUp ? Math.max(8, rect.top - menuHeight - 6) : rect.bottom + 6;
        const left = Math.min(rect.left, window.innerWidth - menuWidth - 10);
        menu.style.top = `${top}px`;
        menu.style.left = `${Math.max(8, left)}px`;

        wrap.classList.add("is-open");
        trigger.setAttribute("aria-expanded", "true");
        activeCustomSelect = {
          sel,
          wrap,
          trigger,
          menu,
          optionBtns,
          getFocused: () => focusedIdx,
          setFocused: (v) => { focusedIdx = v; },
        };

        const selectedEl = optionBtns[sel.selectedIndex];
        if (selectedEl) selectedEl.scrollIntoView({ block: "nearest" });
      };

      trigger.addEventListener("click", (ev) => {
        ev.preventDefault();
        ev.stopPropagation();
        openMenu();
      });

      trigger.addEventListener("keydown", (ev) => {
        if (ev.key === "ArrowDown" || ev.key === "ArrowUp" || ev.key === "Enter" || ev.key === " ") {
          if (!activeCustomSelect || activeCustomSelect.sel !== sel) {
            ev.preventDefault();
            openMenu();
            return;
          }
          if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
            ev.preventDefault();
            const len = activeCustomSelect.optionBtns.length;
            const cur = activeCustomSelect.getFocused();
            const next = ev.key === "ArrowDown" ? (cur + 1) % len : (cur - 1 + len) % len;
            activeCustomSelect.setFocused(next);
            activeCustomSelect.optionBtns.forEach((b, i) => b.classList.toggle("is-focused", i === next));
            activeCustomSelect.optionBtns[next].scrollIntoView({ block: "nearest" });
          } else if (ev.key === "Enter" || ev.key === " ") {
            ev.preventDefault();
            const btn = activeCustomSelect.optionBtns[activeCustomSelect.getFocused()];
            if (btn) btn.click();
          }
        } else if (ev.key === "Tab") {
          closeActiveCustomSelect(false);
        }
      });
    });

    document.addEventListener("click", (ev) => {
      if (!activeCustomSelect) return;
      if (!activeCustomSelect.wrap.contains(ev.target) && !activeCustomSelect.menu.contains(ev.target)) {
        closeActiveCustomSelect(false);
      }
    });

    window.addEventListener("resize", () => closeActiveCustomSelect(false));
    window.addEventListener(
      "scroll",
      (ev) => {
        if (activeCustomSelect && !activeCustomSelect.menu.contains(ev.target)) {
          closeActiveCustomSelect(false);
        }
      },
      true
    );
  }

  // ---- Wire Events ----
  function init() {
    $("brand-home").addEventListener("click", () => switchView("discover"));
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
    $("btn-stop-discover").addEventListener("click", stopDiscoverStream);
    $("direct-form").addEventListener("submit", handleDirectSubmit);
    $("results-sort-select").addEventListener("change", renderDiscoverResults);

    $("btn-export-batch-md").addEventListener("click", () => exportBatch("markdown"));
    $("btn-export-batch-csv").addEventListener("click", () => exportBatch("csv"));
    $("btn-export-batch-json").addEventListener("click", () => exportBatch("json"));

    $("library-search").addEventListener("input", () => loadLibrary());
    $("library-lang-filter").addEventListener("change", () => loadLibrary());
    $("library-tag-filter").addEventListener("change", () => loadLibrary());
    $("library-bookmarked-only").addEventListener("change", () => loadLibrary());
    $("btn-refresh-library").addEventListener("click", () => loadLibrary());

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
    $("btn-export-compare-md").addEventListener("click", exportCurrentComparisonMarkdown);

    $("drawer-close").addEventListener("click", closeDrawer);
    $("drawer-backdrop").addEventListener("click", (e) => {
      if (e.target === $("drawer-backdrop")) closeDrawer();
    });
    document.querySelectorAll(".drawer-tab").forEach((tab) => {
      tab.addEventListener("click", () => {
        state.activeDrawerTab = tab.dataset.drawerTab;
        document.querySelectorAll(".drawer-tab").forEach((t) => {
          t.classList.toggle("is-active", t === tab);
        });
        renderDrawerBody();
      });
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

    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape") {
        closeActiveCustomSelect();
        closeDrawer();
        closeSettingsModal();
      }
    });

    enhanceCustomSelects();
    loadSystemStatus();
    loadRecentSessions();
    refreshLibraryCount();
  }

  document.addEventListener("DOMContentLoaded", init);
})();
