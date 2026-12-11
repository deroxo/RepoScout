import { escapeHtml } from "./markdown.js";

const MERMAID_CDN_URL = "https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.esm.min.mjs";

let mermaidPromise = null;
let renderCounter = 0;
const svgCache = new Map();
const MAX_SVG_CACHE = 24;

function getCachedSvg(code) {
  if (!svgCache.has(code)) return null;
  const val = svgCache.get(code);
  svgCache.delete(code);
  svgCache.set(code, val);
  return val;
}

function setCachedSvg(code, svg) {
  if (svgCache.has(code)) svgCache.delete(code);
  svgCache.set(code, svg);
  if (svgCache.size > MAX_SVG_CACHE) {
    const oldest = svgCache.keys().next().value;
    if (oldest !== undefined) svgCache.delete(oldest);
  }
}

async function loadMermaid() {
  if (!mermaidPromise) {
    mermaidPromise = import(MERMAID_CDN_URL)
      .then((mod) => {
        const api = mod.default || mod;
        api.initialize({
          startOnLoad: false,
          securityLevel: "strict",
          theme: "base",
          fontFamily: '"Inter", "Noto Sans SC", -apple-system, sans-serif',
          flowchart: {
            curve: "basis",
            padding: 14,
            nodeSpacing: 34,
            rankSpacing: 46,
            htmlLabels: false,
            useMaxWidth: true,
          },
          themeVariables: {
            background: "#ffffff",
            primaryColor: "#eff6ff",
            primaryBorderColor: "#2563eb",
            primaryTextColor: "#0f172a",
            secondaryColor: "#f8fafd",
            secondaryBorderColor: "#cbd5e1",
            tertiaryColor: "#f1f5f9",
            lineColor: "#64748b",
            edgeLabelBackground: "#ffffff",
            clusterBkg: "#f8fafd",
            clusterBorder: "#cdd7e5",
            titleColor: "#0f172a",
            fontSize: "12.5px",
          },
        });
        return api;
      })
      .catch((err) => {
        mermaidPromise = null;
        throw err;
      });
  }
  return mermaidPromise;
}

function bindNodePathHandlers(container, nodePaths, onNodeClick) {
  const entries = Object.entries(nodePaths || {});
  if (!entries.length || typeof onNodeClick !== "function") return;
  const nodeGroups = container.querySelectorAll("g.node");
  nodeGroups.forEach((group) => {
    const gid = group.getAttribute("id") || "";
    const matched = entries.find(([nid]) => {
      return (
        gid === nid ||
        gid.startsWith(`flowchart-${nid}-`) ||
        gid.endsWith(`-${nid}`) ||
        gid.includes(`-${nid}-`)
      );
    });
    if (!matched) return;
    const [, targetPath] = matched;
    group.classList.add("is-clickable-node");
    group.setAttribute("role", "button");
    group.setAttribute("tabindex", "0");
    group.setAttribute("aria-label", `查看源码路径 ${targetPath}`);

    const titleEl = document.createElementNS("http://www.w3.org/2000/svg", "title");
    titleEl.textContent = `点击定位源码：${targetPath}`;
    group.appendChild(titleEl);

    const trigger = (ev) => {
      ev.preventDefault();
      ev.stopPropagation();
      onNodeClick(targetPath);
    };
    group.addEventListener("click", trigger);
    group.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") trigger(ev);
    });
  });
}

/**
 * Render Mermaid flowchart SVG into container (with instant SVG cache) and bind clickable repository paths.
 */
export async function renderInteractiveMermaid(container, diagramCode, nodePaths = {}, onNodeClick = null) {
  if (!container) return;
  const code = String(diagramCode || "").trim();
  if (!code) {
    container.innerHTML = `<div class="diagram-fallback">暂无架构图数据。</div>`;
    return;
  }

  const cachedSvg = getCachedSvg(code);
  if (cachedSvg) {
    container.innerHTML = cachedSvg;
    bindNodePathHandlers(container, nodePaths, onNodeClick);
    return;
  }

  container.innerHTML = `<div class="diagram-loading"><span class="spinner"></span><span>正在渲染交互式架构图...</span></div>`;

  try {
    const mermaid = await loadMermaid();
    renderCounter += 1;
    const renderId = `rs_mermaid_${renderCounter}`;
    const { svg } = await mermaid.render(renderId, code);
    if (!container.isConnected) return;

    container.innerHTML = svg;
    const svgEl = container.querySelector("svg");
    if (svgEl) {
      svgEl.removeAttribute("height");
      svgEl.style.maxWidth = "100%";
      svgEl.style.height = "auto";
    }
    setCachedSvg(code, container.innerHTML);
    bindNodePathHandlers(container, nodePaths, onNodeClick);
  } catch {
    if (!container.isConnected) return;
    container.innerHTML = `
      <div class="diagram-fallback">
        <div class="diagram-fallback-note">当前环境无法加载在线 Mermaid 渲染引擎，已展示架构源码（点击下方节点路径仍可直接定位源码）：</div>
        <pre class="diagram-code-pre">${escapeHtml(code)}</pre>
      </div>
    `;
  }
}
