(() => {
  const IC_HIDDEN_COLS = new Set(["LP Mid", "SP Mid", "LC Mid", "SC Mid", "ATR", "Support", "Resistance"]);
  const CSP_HIDDEN_COLS = new Set(["Lower BB", "SMA 200", "Stock Price"]);

  const state = {
    strategy: "ic",
    columns: [],
    rows: [],
    meta: null,
    updatedAt: null,
    sortCol: null,
    sortAsc: true,
    selectedStocks: new Set(),
    selectedDtes: new Set(),
    selectedTypes: new Set(),
    selectedSectors: new Set(),
    selectedCapTiers: new Set(),
    ranges: {},
    rangeDefaults: {},
    pollTimer: null,
  };

  function getCapTier(row) {
    const cap = row["Market Cap ($B)"];
    if (cap === null || cap === undefined) return "Index / ETF";
    if (cap >= 200) return "Mega (>$200B)";
    if (cap >= 10) return "Large ($10B-$200B)";
    return "Mid (<$10B)";
  }

  const $ = (id) => document.getElementById(id);

  function thirdFridayISO(year, month) {
    const d = new Date(Date.UTC(year, month - 1, 15));
    while (d.getUTCDay() !== 5) d.setUTCDate(d.getUTCDate() + 1);
    return d.toISOString().slice(0, 10);
  }

  function isMajorMonthly(expStr, allExpsSet) {
    const [y, m] = expStr.split("-").map(Number);
    if (!y || !m) return false;
    const third = thirdFridayISO(y, m);
    if (allExpsSet.has(third)) return expStr === third;
    // Holiday fallback: latest expiry in [third - 7d, third)
    const thirdDate = new Date(third + "T00:00:00Z");
    const minDate = new Date(thirdDate.getTime() - 7 * 86400000);
    let best = null;
    for (const e of allExpsSet) {
      const ed = new Date(e + "T00:00:00Z");
      if (ed < thirdDate && ed >= minDate && (!best || e > best)) best = e;
    }
    return expStr === best;
  }

  function saveFormPrefs() {
    localStorage.setItem("v4_prefs", JSON.stringify({
      symbols: $("symbolsInput").value,
      distances: $("distancesInput").value,
      wingWidths: $("wingWidthsInput").value,
      minDte: $("minDteInput").value,
      maxDte: $("maxDteInput").value,
      monthlyOnly: $("monthlyOnlyInput").checked,
    }));
  }

  function loadFormPrefs() {
    try {
      const raw = localStorage.getItem("v4_prefs");
      if (!raw) return;
      const p = JSON.parse(raw);
      if (p.symbols) $("symbolsInput").value = p.symbols;
      if (p.distances) $("distancesInput").value = p.distances;
      if (p.wingWidths) $("wingWidthsInput").value = p.wingWidths;
      if (p.minDte !== undefined) $("minDteInput").value = p.minDte;
      if (p.maxDte !== undefined) $("maxDteInput").value = p.maxDte;
      if (typeof p.monthlyOnly === "boolean") $("monthlyOnlyInput").checked = p.monthlyOnly;
    } catch (_) {}
  }

  function updateStrategyUI() {
    const isDip = state.strategy === "dip";
    document.querySelectorAll(".tab").forEach((el) => {
      el.classList.toggle("active", el.dataset.strategy === state.strategy);
    });
    $("screenerForm").classList.toggle("hidden", isDip);
    $("dipForm").classList.toggle("hidden", !isDip);
    $("wingWidthsField").classList.toggle("hidden", state.strategy !== "ic");
    $("smartFilterWrap").classList.toggle("hidden", state.strategy !== "ic");
    $("stockFilterGroup").classList.toggle("hidden", isDip);
    $("dteFilterGroup").classList.toggle("hidden", isDip);
    $("inlineTogglesGroup").classList.toggle("hidden", isDip);
    $("typeFilterGroup").classList.toggle("hidden", !isDip);
    $("sectorFilterGroup").classList.toggle("hidden", !isDip);
    $("capFilterGroup").classList.toggle("hidden", !isDip);
    $("showMoreToggle").closest("label").classList.toggle("hidden", isDip);
    $("exportCsvBtn").href = `/api/export/${state.strategy}.csv`;
  }

  function updateDipDbStatus(summary) {
    if (!summary) return;
    const cnt = summary.symbol_count || 0;
    const latest = summary.latest_date ? ` • latest ${summary.latest_date}` : "";
    $("dipDbStatus").textContent = `DB: ${cnt} symbols${latest}`;
  }

  function buildFilterControls() {
    const stocks = [...new Set(state.rows.map((r) => r.Stock).filter(Boolean))].sort();
    const dtes = [...new Set(state.rows.map((r) => r.DTE).filter((v) => v !== null && v !== undefined))].sort((a, b) => a - b);

    state.selectedStocks = new Set(stocks);
    state.selectedDtes = new Set(dtes);
    state.selectedTypes = new Set([...new Set(state.rows.map((r) => r.Type).filter(Boolean))]);
    state.selectedSectors = new Set([...new Set(state.rows.map((r) => r.Sector).filter(Boolean))]);
    state.selectedCapTiers = new Set([...new Set(state.rows.map(getCapTier))]);
    state.ranges = {};
    state.rangeDefaults = {};

    const stockWrap = $("stockPills");
    stockWrap.innerHTML = "";
    stocks.forEach((s) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "filter-pill active";
      btn.textContent = s;
      btn.onclick = () => {
        if (state.selectedStocks.has(s)) state.selectedStocks.delete(s);
        else state.selectedStocks.add(s);
        btn.classList.toggle("active", state.selectedStocks.has(s));
        renderTable();
      };
      stockWrap.appendChild(btn);
    });

    const dteWrap = $("dtePills");
    dteWrap.innerHTML = "";
    dtes.forEach((d) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "filter-pill active";
      btn.textContent = `${d}d`;
      btn.onclick = () => {
        if (state.selectedDtes.has(d)) state.selectedDtes.delete(d);
        else state.selectedDtes.add(d);
        btn.classList.toggle("active", state.selectedDtes.has(d));
        renderTable();
      };
      dteWrap.appendChild(btn);
    });

    const rangeCols = state.strategy === "ic"
      ? ["% Distance", "Premium/Wing Ratio", "Max Risk/Premium"]
      : state.strategy === "csp"
        ? ["Delta", "% Distance", "RSI 14"]
        : ["% Change", "Market Cap ($B)", "Current Price"];

    if (state.strategy === "dip") {
      const types = [...state.selectedTypes].sort();
      const typeWrap = $("typePills");
      typeWrap.innerHTML = "";
      types.forEach((t) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "filter-pill active";
        btn.textContent = t;
        btn.onclick = () => {
          if (state.selectedTypes.has(t)) state.selectedTypes.delete(t);
          else state.selectedTypes.add(t);
          btn.classList.toggle("active", state.selectedTypes.has(t));
          renderTable();
        };
        typeWrap.appendChild(btn);
      });

      const sectors = [...state.selectedSectors].sort();
      const secWrap = $("sectorPills");
      secWrap.innerHTML = "";
      sectors.forEach((sec) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "filter-pill active";
        btn.textContent = sec;
        btn.onclick = () => {
          if (state.selectedSectors.has(sec)) state.selectedSectors.delete(sec);
          else state.selectedSectors.add(sec);
          btn.classList.toggle("active", state.selectedSectors.has(sec));
          renderTable();
        };
        secWrap.appendChild(btn);
      });

      const tierOrder = ["Mega (>$200B)", "Large ($10B-$200B)", "Mid (<$10B)", "Index / ETF"];
      const tiers = tierOrder.filter((t) => state.selectedCapTiers.has(t));
      const capWrap = $("capPills");
      capWrap.innerHTML = "";
      tiers.forEach((tier) => {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "filter-pill active";
        btn.textContent = tier;
        btn.onclick = () => {
          if (state.selectedCapTiers.has(tier)) state.selectedCapTiers.delete(tier);
          else state.selectedCapTiers.add(tier);
          btn.classList.toggle("active", state.selectedCapTiers.has(tier));
          renderTable();
        };
        capWrap.appendChild(btn);
      });
    }

    const rangeWrap = $("rangeFilters");
    rangeWrap.innerHTML = "";
    rangeCols.forEach((col) => {
      const vals = state.rows.map((r) => r[col]).filter((v) => typeof v === "number" && !Number.isNaN(v));
      if (!vals.length) return;
      const minV = Math.min(...vals);
      const maxV = Math.max(...vals);
      state.ranges[col] = { min: minV, max: maxV };
      state.rangeDefaults[col] = { min: minV, max: maxV };

      const box = document.createElement("div");
      box.className = "range-box";
      box.innerHTML = `<span>${col}</span>`;
      const row = document.createElement("div");
      row.className = "range-inputs";

      const lo = document.createElement("input");
      lo.type = "number";
      lo.step = "any";
      lo.value = minV;
      lo.placeholder = "Min";

      const hi = document.createElement("input");
      hi.type = "number";
      hi.step = "any";
      hi.value = maxV;
      hi.placeholder = "Max";

      const onInput = () => {
        state.ranges[col] = {
          min: lo.value === "" ? -Infinity : Number(lo.value),
          max: hi.value === "" ? Infinity : Number(hi.value),
        };
        renderTable();
      };
      lo.addEventListener("input", onInput);
      hi.addEventListener("input", onInput);

      row.append(lo, document.createTextNode("–"), hi);
      box.appendChild(row);
      rangeWrap.appendChild(box);
    });
  }

  function getFilteredRows() {
    const monthlyOnly = $("filterMonthlyOnly").checked;
    const smart = state.strategy === "ic" && $("smartFilterToggle").checked;
    const allExpsSet = monthlyOnly ? new Set(state.rows.map((r) => r.Expiration).filter(Boolean)) : null;

    let out = state.rows.filter((r) => {
      if (state.strategy === "dip") {
        if (state.selectedTypes.size && !state.selectedTypes.has(r.Type)) return false;
        if (state.selectedSectors.size && !state.selectedSectors.has(r.Sector)) return false;
        if (state.selectedCapTiers.size && !state.selectedCapTiers.has(getCapTier(r))) return false;
      } else {
        if (state.selectedStocks.size && !state.selectedStocks.has(r.Stock)) return false;
        if (state.selectedDtes.size && !state.selectedDtes.has(r.DTE)) return false;
        if (monthlyOnly && r.Expiration && !isMajorMonthly(r.Expiration, allExpsSet)) return false;
      }

      for (const [col, bounds] of Object.entries(state.ranges)) {
        const v = r[col];
        const def = state.rangeDefaults[col];
        const isDefault = def && bounds.min === def.min && bounds.max === def.max;
        if (typeof v === "number") {
          if (v < bounds.min || v > bounds.max) return false;
        } else if (!isDefault) {
          return false;
        }
      }

      if (smart) {
        const mrp = r["Max Risk/Premium"];
        const pwr = r["Premium/Wing Ratio"];
        const dist = r["% Distance"];
        if (mrp == null || mrp >= 20) return false;
        if (pwr == null || pwr < 0.2 || pwr > 0.4) return false;
        if (dist == null || dist <= 5.0) return false;
      }
      return true;
    });

    if (state.sortCol) {
      const col = state.sortCol;
      const dir = state.sortAsc ? 1 : -1;
      out = [...out].sort((a, b) => {
        const av = a[col];
        const bv = b[col];
        if (av == null && bv == null) return 0;
        if (av == null) return 1;
        if (bv == null) return -1;
        if (typeof av === "number" && typeof bv === "number") return (av - bv) * dir;
        return String(av).localeCompare(String(bv)) * dir;
      });
    }
    return out;
  }

  function renderTable() {
    const showMore = $("showMoreToggle").checked;
    const hiddenSet = state.strategy === "ic" ? IC_HIDDEN_COLS : CSP_HIDDEN_COLS;
    const visibleCols = state.columns.filter((c) => showMore || !hiddenSet.has(c));
    const rows = getFilteredRows();

    $("rowCountBadge").textContent = `${rows.length} / ${state.rows.length} rows`;

    const thead = $("tableHead");
    thead.innerHTML = "";
    const trHead = document.createElement("tr");
    visibleCols.forEach((col) => {
      const th = document.createElement("th");
      const arrow = state.sortCol === col ? (state.sortAsc ? " ▲" : " ▼") : "";
      th.textContent = col + arrow;
      th.onclick = () => {
        if (state.sortCol === col) state.sortAsc = !state.sortAsc;
        else { state.sortCol = col; state.sortAsc = true; }
        renderTable();
      };
      trHead.appendChild(th);
    });
    thead.appendChild(trHead);

    const tbody = $("tableBody");
    tbody.innerHTML = "";
    const frag = document.createDocumentFragment();
    for (const r of rows) {
      const tr = document.createElement("tr");
      for (const col of visibleCols) {
        const td = document.createElement("td");
        const val = r[col];
        if (col === "Stock" || col === "Symbol") {
          td.className = "cell-symbol";
        } else if (col === "% Change" && typeof val === "number") {
          td.className = val < 0 ? "cell-neg" : val > 0 ? "cell-pos" : "";
        } else if (col === "Premium" && typeof val === "number") {
          td.className = val > 0 ? "cell-pos" : val < 0 ? "cell-neg" : "";
        }
        if (col === "Market Cap ($B)" && typeof val === "number") {
          td.textContent = val >= 1000 ? `$${(val / 1000).toFixed(2)}T` : `$${val.toFixed(2)}B`;
        } else {
          td.textContent = val === null || val === undefined ? "—" : val;
        }
        tr.appendChild(td);
      }
      frag.appendChild(tr);
    }
    tbody.appendChild(frag);
    $("emptyState").classList.toggle("hidden", rows.length > 0);
  }

  function updateMetaLine() {
    if (!state.updatedAt) {
      $("metaLine").textContent = "No scan run yet.";
      return;
    }
    const dt = new Date(state.updatedAt * 1000).toLocaleString();
    const m = state.meta || {};
    const parts = [`Updated: ${dt}`];
    if (m.elapsed_ms !== undefined) parts.push(`Time: ${m.elapsed_ms} ms`);
    if (m.cache_hits !== undefined) parts.push(`Cache: ${m.cache_hits} hits / ${m.cache_misses} misses`);
    $("metaLine").textContent = parts.join(" · ");
  }

  async function loadSavedResults() {
    const res = await fetch(`/api/results/${state.strategy}`);
    if (!res.ok) return;
    const data = await res.json();
    state.columns = data.columns || [];
    state.rows = data.rows || [];
    state.meta = data.meta || null;
    state.updatedAt = data.updated_at || null;
    state.sortCol = null;

    if (data.dip_summary) {
      updateDipDbStatus(data.dip_summary);
    }
    if (data.cache) {
      const kb = Math.round((data.cache.db_size_bytes || 0) / 1024);
      $("cachePill").textContent = `Cache: ${data.cache.active_entries} keys (${kb} KB)`;
    }
    updateMetaLine();
    buildFilterControls();
    renderTable();
  }

  async function pollJob(jobId) {
    const res = await fetch(`/api/jobs/${jobId}`);
    if (!res.ok) return;
    const job = await res.json();
    const pct = Math.round((job.done_steps / Math.max(1, job.total_steps)) * 100);
    $("progressBar").style.width = `${pct}%`;
    $("progressText").textContent = job.message || job.status;

    if (job.status === "done" && job.result) {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      $("runBtn").disabled = false;
      $("progressWrap").classList.add("hidden");
      state.columns = job.result.columns || [];
      state.rows = job.result.rows || [];
      state.meta = job.result.meta || null;
      state.updatedAt = job.result.updated_at || null;
      state.sortCol = null;
      updateMetaLine();
      buildFilterControls();
      renderTable();
      // Refresh cache pill
      fetch("/api/health").then((r) => r.json()).then((h) => {
        if (h.cache) {
          const kb = Math.round((h.cache.db_size_bytes || 0) / 1024);
          $("cachePill").textContent = `Cache: ${h.cache.active_entries} keys (${kb} KB)`;
        }
      }).catch(() => {});
    } else if (job.status === "error") {
      clearInterval(state.pollTimer);
      state.pollTimer = null;
      $("runBtn").disabled = false;
      $("progressText").textContent = `Error: ${job.error || "Scan failed"}`;
    }
  }

  $("screenerForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    saveFormPrefs();
    if (state.pollTimer) clearInterval(state.pollTimer);

    $("runBtn").disabled = true;
    $("progressWrap").classList.remove("hidden");
    $("progressBar").style.width = "5%";
    $("progressText").textContent = "Submitting scan...";

    const body = {
      strategy: state.strategy,
      symbols: $("symbolsInput").value,
      distances: $("distancesInput").value,
      wing_widths: $("wingWidthsInput").value,
      min_dte: Number($("minDteInput").value),
      max_dte: Number($("maxDteInput").value),
      monthly_only: $("monthlyOnlyInput").checked,
    };

    const res = await fetch("/api/screen", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });

    if (!res.ok) {
      const err = await res.json().catch(() => ({ detail: "Request failed" }));
      $("runBtn").disabled = false;
      $("progressText").textContent = `Error: ${err.detail || res.statusText}`;
      return;
    }

    const { job_id } = await res.json();
    state.pollTimer = setInterval(() => pollJob(job_id), 450);
  });

  $("refreshDipBtn").addEventListener("click", async () => {
    if (state.pollTimer) clearInterval(state.pollTimer);
    $("refreshDipBtn").disabled = true;
    $("runDipBtn").disabled = true;
    $("progressWrap").classList.remove("hidden");
    $("progressBar").style.width = "5%";
    $("progressText").textContent = "Starting incremental refresh...";

    const res = await fetch("/api/dip/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scope: $("dipScopeInput").value }),
    });
    if (!res.ok) {
      $("refreshDipBtn").disabled = false;
      $("runDipBtn").disabled = false;
      $("progressText").textContent = "Failed to start refresh.";
      return;
    }
    const { job_id } = await res.json();
    state.pollTimer = setInterval(async () => {
      const r = await fetch(`/api/jobs/${job_id}`);
      if (!r.ok) return;
      const job = await r.json();
      const pct = Math.round((job.done_steps / Math.max(1, job.total_steps)) * 100);
      $("progressBar").style.width = `${pct}%`;
      $("progressText").textContent = job.message || job.status;
      if (job.status === "done" || job.status === "error") {
        clearInterval(state.pollTimer);
        state.pollTimer = null;
        $("refreshDipBtn").disabled = false;
        $("runDipBtn").disabled = false;
        if (job.status === "done") {
          $("progressWrap").classList.add("hidden");
          if (job.result && job.result.summary) updateDipDbStatus(job.result.summary);
        }
      }
    }, 450);
  });

  $("dipForm").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("runDipBtn").disabled = true;
    const res = await fetch("/api/screen/dip", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        drop_pct: Number($("dipPctInput").value),
        lookback_days: Number($("dipDaysInput").value),
        scope: $("dipScopeInput").value,
      }),
    });
    $("runDipBtn").disabled = false;
    if (!res.ok) return;
    const data = await res.json();
    state.columns = data.columns || [];
    state.rows = data.rows || [];
    state.meta = data.meta || null;
    state.updatedAt = data.updated_at || null;
    state.sortCol = null;
    if (data.dip_summary) updateDipDbStatus(data.dip_summary);
    updateMetaLine();
    buildFilterControls();
    renderTable();
  });

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      if (tab.dataset.strategy === state.strategy) return;
      state.strategy = tab.dataset.strategy;
      updateStrategyUI();
      loadSavedResults();
    });
  });

  $("toggleInputsBtn").onclick = () => {
    const activeForm = state.strategy === "dip" ? $("dipForm") : $("screenerForm");
    const collapsed = activeForm.classList.toggle("collapsed");
    $("toggleInputsBtn").textContent = collapsed ? "Expand" : "Collapse";
  };

  $("showMoreToggle").onchange = renderTable;
  $("filterMonthlyOnly").onchange = renderTable;
  $("smartFilterToggle").onchange = renderTable;

  $("resetFiltersBtn").onclick = () => {
    $("filterMonthlyOnly").checked = false;
    $("smartFilterToggle").checked = false;
    buildFilterControls();
    renderTable();
  };

  $("clearCacheBtn").onclick = async () => {
    await fetch("/api/cache/clear", { method: "POST" });
    await loadSavedResults();
  };

  loadFormPrefs();
  updateStrategyUI();
  loadSavedResults();
})();
