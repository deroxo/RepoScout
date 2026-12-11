import { escapeHtml } from "./markdown.js";

let activeCustomSelect = null;

export function closeActiveCustomSelect(restoreFocus = false) {
  if (!activeCustomSelect) return false;
  const { wrap, trigger, menu } = activeCustomSelect;
  wrap.classList.remove("is-open");
  trigger.setAttribute("aria-expanded", "false");
  menu.remove();
  if (restoreFocus) trigger.focus();
  activeCustomSelect = null;
  return true;
}

export function enhanceCustomSelects() {
  const selects = document.querySelectorAll("select");
  selects.forEach((sel) => {
    if (sel.dataset.cselectBound === "1") return;
    sel.dataset.cselectBound = "1";
    sel.classList.add("native-select-hidden");
    sel.tabIndex = -1;
    sel.setAttribute("aria-hidden", "true");

    const wrap = document.createElement("div");
    wrap.className = "cselect";

    const trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "cselect-trigger";
    trigger.setAttribute("role", "combobox");
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");

    const explicitLabel = sel.getAttribute("aria-label");
    if (explicitLabel) {
      trigger.setAttribute("aria-label", explicitLabel);
    } else {
      const wrappingLabel = sel.closest("label");
      const labelSpan = wrappingLabel ? wrappingLabel.querySelector("span") : null;
      if (labelSpan && labelSpan.textContent) {
        trigger.setAttribute("aria-label", labelSpan.textContent.trim());
      }
    }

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

      const updateFocusVisual = (idx) => {
        focusedIdx = idx;
        optionBtns.forEach((b, i) => b.classList.toggle("is-focused", i === focusedIdx));
        if (optionBtns[focusedIdx]) {
          optionBtns[focusedIdx].scrollIntoView({ block: "nearest" });
        }
      };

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
        updateFocus: updateFocusVisual,
      };

      const selectedEl = optionBtns[sel.selectedIndex];
      if (selectedEl) selectedEl.scrollIntoView({ block: "nearest" });
    };

    // Intercept wrapping <label> clicks so clicking label text opens the custom select cleanly
    const parentLabel = sel.closest("label");
    if (parentLabel) {
      parentLabel.addEventListener("click", (ev) => {
        if (ev.target === trigger || trigger.contains(ev.target)) return;
        ev.preventDefault();
        ev.stopPropagation();
        trigger.focus();
        openMenu();
      });
    }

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
          activeCustomSelect.updateFocus(next);
        } else if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          const btn = activeCustomSelect.optionBtns[activeCustomSelect.getFocused()];
          if (btn) btn.click();
        }
      } else if (ev.key === "Home" && activeCustomSelect && activeCustomSelect.sel === sel) {
        ev.preventDefault();
        activeCustomSelect.updateFocus(0);
      } else if (ev.key === "End" && activeCustomSelect && activeCustomSelect.sel === sel) {
        ev.preventDefault();
        activeCustomSelect.updateFocus(activeCustomSelect.optionBtns.length - 1);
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
