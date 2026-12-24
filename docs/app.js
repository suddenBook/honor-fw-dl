/**
 * Honor Full Firmware Index — zero-dependency static browser for complete 3-package bundles.
 * Safe DOM rendering (textContent only), accessible sorting, URL filter sync, and dark mode toggle.
 */

const collator = new Intl.Collator(undefined, { numeric: true, sensitivity: "base" });

const REGION_LABELS = {
  C00: "China",
  C02: "Europe (Vodafone)",
  C10: "Russia",
  C21: "Telefonica / O2",
  C40: "Czech Republic (Telefonica / O2)",
  C55: "Italy (TIM)",
  C86: "Spain (Yoigo)",
  C112: "Latin America",
  C121: "Türkiye",
  C123: "Switzerland",
  C150: "Telekom",
  C151: "India",
  C170: "Global (CIS)",
  C185: "Middle East / Africa",
  C209: "Asia (Pacific)",
  C249: "Serbia (Telekom)",
  C430: "Europe",
  C431: "Europe",
  C432: "Europe",
  C433: "Global",
  C470: "Asia (Pacific)",
  C601: "Latin America",
  C605: "Colombia / Latin America",
  C636: "Asia (Pacific)",
  C637: "Spain",
  C675: "India",
  C900: "Global (Free International)",
  C901: "Global (Consolidated)",
};

function regionName(code) {
  const c = String(code || "").toUpperCase().trim();
  return REGION_LABELS[c] || "";
}

function regionDisplay(code) {
  const c = String(code || "").toUpperCase().trim();
  if (!c) return "-";
  const name = REGION_LABELS[c];
  return name ? `${name} (${c})` : c;
}

const els = {
  metaUpdated: document.getElementById("meta-updated"),
  themeToggle: document.getElementById("theme-toggle"),
  searchInput: document.getElementById("search-input"),
  filterRegion: document.getElementById("filter-region"),
  resetBtn: document.getElementById("reset-filters"),
  resultCount: document.getElementById("result-count"),
  errorBanner: document.getElementById("error-banner"),
  table: document.getElementById("firmware-table"),
  tbody: document.getElementById("firmware-tbody"),
  empty: document.getElementById("firmware-empty"),
  srStatus: document.getElementById("sr-status"),
  toast: document.getElementById("toast"),
};

let bundles = [];
let toastTimer = null;

// ---------------------------------------------------------------------------
// Theme Toggle (two-state: system default <-> opposite literal override)
// ---------------------------------------------------------------------------

function initThemeToggle() {
  const meta = document.querySelector('meta[name="color-scheme"]');
  const osDark = window.matchMedia("(prefers-color-scheme: dark)");

  function getStored() {
    try {
      const v = localStorage.getItem("color-scheme");
      return v === "light" || v === "dark" ? v : null;
    } catch {
      return null;
    }
  }

  function applyScheme(stored) {
    meta.content = stored ?? "light dark";
  }

  els.themeToggle.addEventListener("click", () => {
    const stored = getStored();
    const system = osDark.matches ? "dark" : "light";
    const rendered = stored ?? system;
    const target = rendered === "dark" ? "light" : "dark";

    try {
      if (target === system) {
        localStorage.removeItem("color-scheme");
        applyScheme(null);
      } else {
        localStorage.setItem("color-scheme", target);
        applyScheme(target);
      }
    } catch {
      applyScheme(target);
    }
    announce(`Switched to ${target} theme`);
  });

  window.addEventListener("storage", (event) => {
    if (event.key === "color-scheme") {
      applyScheme(getStored());
    }
  });
}

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function humanSize(bytes) {
  if (!bytes || bytes <= 0) return "-";
  let val = Number(bytes);
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  for (const unit of units) {
    if (val < 1024 || unit === "TiB") {
      return unit === "B" ? `${Math.round(val)} B` : `${val.toFixed(2)} ${unit}`;
    }
    val /= 1024;
  }
  return `${bytes} B`;
}

function el(tag, attrs = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = v;
    else if (k === "text") node.textContent = v;
    else node.setAttribute(k, String(v));
  }
  for (const child of children) {
    if (child === null || child === undefined) continue;
    node.append(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

function announce(message) {
  els.srStatus.textContent = "";
  requestAnimationFrame(() => {
    els.srStatus.textContent = message;
  });
}

function showToast(message) {
  els.toast.textContent = message;
  els.toast.classList.add("visible");
  announce(message);
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => els.toast.classList.remove("visible"), 2000);
}

async function copyText(text, label) {
  try {
    await navigator.clipboard.writeText(text);
    showToast(`Copied ${label}`);
  } catch {
    showToast("Copy failed — select manually");
  }
}

function isCompleteTrio(bundle) {
  const roles = new Set(
    (bundle.packages || [])
      .filter((p) => p.url && String(p.fileName || "").endsWith(".zip"))
      .map((p) => p.role)
  );
  return roles.has("base") && roles.has("cust") && roles.has("preload");
}

function searchHaystack(b) {
  const pkgs = (b.packages || [])
    .map((p) => `${p.fileName || ""} ${p.role || ""} ${p.versionNumber || ""}`)
    .join(" ");
  return [
    b.model,
    b.prefix,
    b.region,
    b.regionLabel || regionDisplay(b.region),
    b.version,
    b.securityPatch,
    ...(b.names?.en || []),
    ...(b.names?.cn || []),
    b.names?.codename || "",
    pkgs,
  ]
    .join(" ")
    .toLowerCase();
}

// ---------------------------------------------------------------------------
// Row Builder (DOM-only, zero innerHTML)
// ---------------------------------------------------------------------------

function buildBundleRow(b) {
  const tr = el("tr", {
    "data-search": searchHaystack(b),
    "data-region": b.region || "",
  });

  // Col 1: Device (row header)
  const enNames = (b.names?.en || []).slice(0, 2);
  const cnNames = (b.names?.cn || []).slice(0, 2);
  const sortDevice = enNames[0] || cnNames[0] || b.model || "";
  const th = el("th", { scope: "row", "data-value": sortDevice });

  if (enNames.length) {
    th.append(el("div", { class: "device-primary", text: enNames.join(" / ") }));
    if (cnNames.length) {
      th.append(el("div", { class: "device-secondary", lang: "zh-Hans", text: cnNames.join(" / ") }));
    }
  } else if (cnNames.length) {
    th.append(el("div", { class: "device-primary", lang: "zh-Hans", text: cnNames.join(" / ") }));
  } else {
    th.append(el("div", { class: "device-primary", text: b.model || "-" }));
  }
  tr.append(th);

  // Col 2: Model
  const tdModel = el("td", { "data-value": b.model || "" });
  tdModel.append(el("span", { class: "model-code", text: b.model || "-" }));
  tr.append(tdModel);

  // Col 3: Region (human-readable text + code)
  const regCode = (b.region || "").toUpperCase();
  const regName = regionName(regCode);
  const regSort = regName ? `${regName} ${regCode}` : regCode;
  const tdReg = el("td", { "data-value": regSort });
  if (regName) {
    tdReg.append(el("div", { class: "region-name", text: regName }));
    tdReg.append(el("div", { class: "region-code" }, el("span", { class: "badge badge-region", text: regCode })));
  } else {
    tdReg.append(el("span", { class: "badge badge-region", text: regCode || "-" }));
  }
  tr.append(tdReg);

  // Col 4: Version
  const tdVer = el("td", { "data-value": b.version || "" });
  tdVer.append(el("div", { class: "mono version-str", text: b.version || "-" }));
  if (b.securityPatch || b.sdkVersion) {
    const metaParts = [b.sdkVersion ? `API ${b.sdkVersion}` : "", b.securityPatch || ""].filter(Boolean);
    tdVer.append(el("div", { class: "sub-meta mono", text: metaParts.join(" / ") }));
  }
  tr.append(tdVer);

  // Col 5: Download Files (3-package trio: base + cust + preload)
  const tdPkgs = el("td");
  const pkgList = el("div", { class: "pkg-list" });

  for (const pkg of b.packages || []) {
    const item = el("div", { class: "pkg-item" });
    item.append(el("span", { class: "badge", text: pkg.role || "pkg" }));
    item.append(
      el("a", {
        class: "pkg-link",
        href: pkg.url,
        target: "_blank",
        rel: "noopener noreferrer",
        "aria-label": `${pkg.fileName} (${b.model} ${b.region})`,
        text: pkg.fileName,
      })
    );
    if (pkg.size) {
      item.append(el("span", { class: "pkg-size", text: humanSize(pkg.size) }));
    }
    if (pkg.sha256) {
      const btn = el("button", {
        type: "button",
        class: "copy-btn",
        "aria-label": `Copy SHA-256 for ${pkg.fileName} (${b.model} ${b.region})`,
        text: "Copy SHA-256",
      });
      btn.addEventListener("click", () => copyText(pkg.sha256, `${pkg.fileName} SHA-256`));
      item.append(btn);
    }
    pkgList.append(item);
  }
  tdPkgs.append(pkgList);
  tr.append(tdPkgs);

  return tr;
}

// ---------------------------------------------------------------------------
// Sortable Table (Invoker Commands + feature-detected click fallback)
// ---------------------------------------------------------------------------

function wireSortableTable(table) {
  function sortBy(button) {
    const th = button.closest("th");
    const tbody = table.tBodies[0];
    if (!th || !tbody) return;

    const direction = th.getAttribute("aria-sort") === "ascending" ? "descending" : "ascending";
    for (const header of table.tHead.rows[0].cells) {
      header.removeAttribute("aria-sort");
    }
    th.setAttribute("aria-sort", direction);

    const colIdx = th.cellIndex;
    const colType = th.dataset.type || "text";
    const factor = direction === "ascending" ? 1 : -1;

    const rows = [...tbody.rows];
    const keyed = rows.map((row) => {
      const cell = row.cells[colIdx];
      const raw = cell?.dataset.value ?? cell?.textContent.trim() ?? "";
      return { row, key: colType === "number" ? Number(raw) || 0 : raw };
    });

    keyed.sort((a, b) =>
      factor * (colType === "number" ? a.key - b.key : collator.compare(a.key, b.key))
    );

    const canMoveBefore = typeof tbody.moveBefore === "function";
    for (const { row } of keyed) {
      if (canMoveBefore) {
        tbody.moveBefore(row, null);
      } else {
        tbody.appendChild(row);
      }
    }

    const visibleCount = rows.filter((r) => !r.hidden).length;
    announce(`Sorted by ${button.textContent.trim()}, ${direction}, ${visibleCount} rows`);
  }

  table.addEventListener("command", (event) => {
    if (event.command === "--sort" && event.source) {
      sortBy(event.source);
    }
  });

  // Fallback only for browsers without Invoker Commands API
  if (!("commandForElement" in HTMLButtonElement.prototype)) {
    for (const button of table.tHead.querySelectorAll('button[command="--sort"]')) {
      button.addEventListener("click", () => sortBy(button));
    }
  }
}

// ---------------------------------------------------------------------------
// Filtering & URL Sync
// ---------------------------------------------------------------------------

function populateRegionFilter() {
  const regions = new Set();
  for (const b of bundles) {
    if (b.region) regions.add(b.region);
  }
  const sorted = [...regions].sort((a, b) => collator.compare(regionDisplay(a), regionDisplay(b)));
  for (const r of sorted) {
    els.filterRegion.append(el("option", { value: r, text: regionDisplay(r) }));
  }
}

function applyFilters() {
  const q = els.searchInput.value.trim().toLowerCase();
  const terms = q ? q.split(/\s+/).filter(Boolean) : [];
  const region = els.filterRegion.value;

  els.resetBtn.hidden = !q && !region;

  const wrapper = els.tbody.closest(".table-wrapper");
  let shown = 0;
  const total = els.tbody.rows.length;

  for (const row of els.tbody.rows) {
    const hay = row.dataset.search || "";
    const rowReg = row.dataset.region || "";

    const matchQuery = terms.every((t) => hay.includes(t));
    const matchRegion = !region || rowReg === region;

    const visible = matchQuery && matchRegion;
    row.hidden = !visible;
    if (visible) shown += 1;
  }

  wrapper.hidden = shown === 0;
  els.empty.hidden = shown > 0;
  els.resultCount.textContent = `Showing ${shown} of ${total}`;
}

function syncUrl() {
  const params = new URLSearchParams();
  if (els.searchInput.value.trim()) params.set("q", els.searchInput.value.trim());
  if (els.filterRegion.value) params.set("region", els.filterRegion.value);
  const qs = params.toString();
  const target = qs ? `${location.pathname}?${qs}` : location.pathname;
  history.replaceState(null, "", target);
}

function restoreFromUrl() {
  const params = new URLSearchParams(location.search);
  if (params.get("q")) els.searchInput.value = params.get("q");
  if (params.get("region")) els.filterRegion.value = params.get("region");
  applyFilters();
}

// ---------------------------------------------------------------------------
// Bootstrap
// ---------------------------------------------------------------------------

async function loadCatalog() {
  let data;
  try {
    const resp = await fetch("./data/catalog.json", { cache: "no-cache" });
    if (!resp.ok) throw new Error(`HTTP ${resp.status}`);
    data = await resp.json();
  } catch (err) {
    els.errorBanner.textContent = `Could not load ./data/catalog.json (${err.message}).`;
    els.errorBanner.hidden = false;
    els.metaUpdated.textContent = "Unavailable";
    return;
  }

  const gen = data.generatedAt ? data.generatedAt.replace("T", " ").replace("Z", " UTC") : "unknown";
  els.metaUpdated.textContent = `Updated ${gen}`;

  // Defense-in-depth: only render complete 3-package bundles
  bundles = (data.bundles || []).filter(isCompleteTrio);

  const frag = document.createDocumentFragment();
  for (const b of bundles) {
    frag.append(buildBundleRow(b));
  }
  els.tbody.append(frag);

  populateRegionFilter();
  restoreFromUrl();
}

initThemeToggle();
wireSortableTable(els.table);

let searchDebounce = null;
els.searchInput.addEventListener("input", () => {
  clearTimeout(searchDebounce);
  searchDebounce = setTimeout(() => {
    applyFilters();
    syncUrl();
  }, 120);
});

els.filterRegion.addEventListener("change", () => {
  applyFilters();
  syncUrl();
});

els.resetBtn.addEventListener("click", () => {
  els.searchInput.value = "";
  els.filterRegion.value = "";
  applyFilters();
  syncUrl();
  els.searchInput.focus();
});

loadCatalog();
