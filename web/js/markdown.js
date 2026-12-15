export function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

/**
 * Render safe inline Markdown while protecting inline code spans from further formatting.
 */
export function formatInlineMarkdown(str) {
  const codeSpans = [];
  const withPlaceholders = String(str ?? "").replace(/`([^`]+)`/g, (_, code) => {
    const token = `\u0000CODE${codeSpans.length}\u0000`;
    codeSpans.push(`<code>${escapeHtml(code)}</code>`);
    return token;
  });

  let out = escapeHtml(withPlaceholders);
  out = out.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  out = out.replace(/(^|[\s(（])\*([^*\n]+)\*(?=[\s.,;:!?)）]|$)/g, "$1<em>$2</em>");
  out = out.replace(
    /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>'
  );

  for (let i = 0; i < codeSpans.length; i += 1) {
    out = out.replace(`\u0000CODE${i}\u0000`, codeSpans[i]);
  }
  return out;
}

function isTableSeparator(line) {
  return /^\|?(\s*:?-{3,}:?\s*\|)+\s*:?-{3,}:?\s*\|?$/.test(line.trim());
}

function splitTableRow(line) {
  let trimmed = line.trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
  return trimmed.split("|").map((cell) => cell.trim());
}

/**
 * Clean Markdown renderer supporting headings, paragraphs, unordered/ordered lists,
 * fenced code blocks, blockquotes, horizontal rules, and GFM tables.
 */
export function renderCleanMarkdown(raw) {
  if (!raw || !raw.trim()) {
    return "<p>该仓库未提供 README 或抓取为空。</p>";
  }
  // Protect fenced code blocks before cleaning raw HTML wrappers / badges so HTML/JSX snippets stay intact
  const fencedBlocks = [];
  const protectedRaw = raw.replace(/(^|\r?\n)[ \t]*```[^\n]*\r?\n([\s\S]*?)\r?\n[ \t]*```(?=\r?\n|$)/g, (_, lead, code) => {
    const idx = fencedBlocks.length;
    fencedBlocks.push(code);
    return `${lead}\n\u0000FENCED_BLOCK_${idx}\u0000\n`;
  });

  const text = protectedRaw
    .replace(/<!--[\s\S]*?-->/g, "")
    .replace(/<img[^>]*>/gi, "")
    .replace(/<\/?(div|p|span|center|picture|source|a|br|hr|table|tr|td|th|thead|tbody|details|summary)[^>]*>/gi, "\n")
    .replace(/\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)/g, "")
    .replace(/!\[[^\]]*\]\([^)]*\)/g, "");

  const lines = text.split(/\r?\n/);
  const out = [];
  let inCode = false;
  let codeBuf = [];
  let listTag = null;

  const closeList = () => {
    if (listTag) {
      out.push(`</${listTag}>`);
      listTag = null;
    }
  };

  for (let i = 0; i < lines.length; i += 1) {
    const rawLine = lines[i];
    const line = rawLine.trimEnd();
    const trimmed = line.trim();

    const fencedToken = trimmed.match(/^\u0000FENCED_BLOCK_(\d+)\u0000$/);
    if (fencedToken && !inCode) {
      closeList();
      const code = fencedBlocks[Number(fencedToken[1])] ?? "";
      out.push(`<pre><code>${escapeHtml(code)}</code></pre>`);
      continue;
    }

    if (trimmed.startsWith("```")) {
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

    if (!trimmed) {
      closeList();
      continue;
    }

    // Horizontal rule
    if (/^(-{3,}|\*{3,}|_{3,})$/.test(trimmed)) {
      closeList();
      out.push("<hr />");
      continue;
    }

    // GFM Table
    if (trimmed.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      closeList();
      const headers = splitTableRow(trimmed);
      i += 1; // skip separator
      const bodyRows = [];
      while (i + 1 < lines.length && lines[i + 1].trim().includes("|") && lines[i + 1].trim() !== "") {
        i += 1;
        bodyRows.push(splitTableRow(lines[i]));
      }
      const headHtml = headers.map((h) => `<th>${formatInlineMarkdown(h)}</th>`).join("");
      const bodyHtml = bodyRows
        .map(
          (row) =>
            `<tr>${headers
              .map((_, colIdx) => `<td>${formatInlineMarkdown(row[colIdx] ?? "")}</td>`)
              .join("")}</tr>`
        )
        .join("");
      out.push(`<div class="md-table-wrap"><table><thead><tr>${headHtml}</tr></thead><tbody>${bodyHtml}</tbody></table></div>`);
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

    const ulMatch = trimmed.match(/^[-*•]\s+(.+)$/);
    if (ulMatch) {
      if (listTag !== "ul") {
        closeList();
        out.push("<ul>");
        listTag = "ul";
      }
      out.push(`<li>${formatInlineMarkdown(ulMatch[1])}</li>`);
      continue;
    }

    const olMatch = trimmed.match(/^\d+\.\s+(.+)$/);
    if (olMatch) {
      if (listTag !== "ol") {
        closeList();
        out.push("<ol>");
        listTag = "ol";
      }
      out.push(`<li>${formatInlineMarkdown(olMatch[1])}</li>`);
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
