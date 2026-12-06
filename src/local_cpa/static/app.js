(() => {
  "use strict";

  const tokenMeta = document.querySelector('meta[name="local-cpa-token"]');
  const SESSION_TOKEN = tokenMeta ? tokenMeta.content : "";

  const STATE = {
    activeSlug: "",
    activeTab: "firm",
    activeReport: "schedule-c",
    activeAdv: "calc",
    workspaces: [],
    workspaceDetail: null,
    queueData: null,
    visibleGroups: [],
    selectedGroupIdx: 0,
    expandedGroups: new Set(),
    routineCollapsed: true,
    receiptPreviewCache: {},
    calcMeta: {},
    chatHistory: [],
    pendingRuleGroup: null,
    pendingSplitTxn: null,
    pendingAskTxnIds: [],
    lastReconCheck: null,
    selectedCsvFile: null,
    onboardingDismissed: false,
    llmEndpoints: [],
    detectedModels: [],
  };

  function $(id) {
    return document.getElementById(id);
  }

  function esc(val) {
    return String(val == null ? "" : val).replace(/[&<>"']/g, (m) => ({
      "&": "&amp;",
      "<": "&lt;",
      ">": "&gt;",
      '"': "&quot;",
      "'": "&#39;",
    }[m]));
  }

  function formatInlineMd(raw) {
    const parts = String(raw == null ? "" : raw).split(/(`[^`\n]+`)/g);
    return parts
      .map((part) => {
        if (part.length >= 2 && part.startsWith("`") && part.endsWith("`")) {
          return '<code class="md-code">' + esc(part.slice(1, -1)) + "</code>";
        }
        let s = esc(part);
        s = s.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
        s = s.replace(/__([^_]+)__/g, "<strong>$1</strong>");
        s = s.replace(/(^|[^*])\*([^*\n]+)\*/g, "$1<em>$2</em>");
        return s;
      })
      .join("");
  }

  function renderMarkdownSafe(rawMd) {
    const lines = String(rawMd == null ? "" : rawMd).replace(/\r\n/g, "\n").split("\n");
    const out = [];
    const listStack = [];
    let paraLines = [];
    let quoteLines = [];
    let inFence = false;
    let fenceLines = [];

    function flushPara() {
      if (!paraLines.length) return;
      out.push("<p>" + paraLines.map(formatInlineMd).join("<br />") + "</p>");
      paraLines = [];
    }

    function flushQuote() {
      if (!quoteLines.length) return;
      out.push('<blockquote class="md-quote">' + quoteLines.map(formatInlineMd).join("<br />") + "</blockquote>");
      quoteLines = [];
    }

    function closeListsAbove(targetIndent) {
      while (listStack.length > 0 && listStack[listStack.length - 1].indent > targetIndent) {
        const top = listStack.pop();
        if (top.liOpen) out.push("</li>");
        out.push("</" + top.type + ">");
      }
    }

    function flushAll() {
      flushPara();
      flushQuote();
      closeListsAbove(-1);
    }

    function splitTableRow(rowStr) {
      let s = rowStr.trim();
      if (s.startsWith("|")) s = s.slice(1);
      if (s.endsWith("|")) s = s.slice(0, -1);
      return s.split("|").map((c) => c.trim());
    }

    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i];

      if (/^\s*```/.test(line)) {
        if (inFence) {
          out.push('<pre class="code-out"><code>' + esc(fenceLines.join("\n")) + "</code></pre>");
          fenceLines = [];
          inFence = false;
        } else {
          flushAll();
          inFence = true;
          fenceLines = [];
        }
        continue;
      }

      if (inFence) {
        fenceLines.push(line);
        continue;
      }

      if (!line.trim()) {
        flushAll();
        continue;
      }

      // Markdown pipe table (header + separator row)
      if (
        line.includes("|") &&
        i + 1 < lines.length &&
        /^\s*\|?[\s:-]+\|[\s|:-]*$/.test(lines[i + 1])
      ) {
        flushAll();
        const headers = splitTableRow(line);
        i += 2;
        const bodyRows = [];
        while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
          bodyRows.push(splitTableRow(lines[i]));
          i += 1;
        }
        i -= 1;
        let tbl = '<div class="md-table-wrap"><table class="md-table"><thead><tr>';
        headers.forEach((h) => { tbl += "<th>" + formatInlineMd(h) + "</th>"; });
        tbl += "</tr></thead><tbody>";
        bodyRows.forEach((r) => {
          tbl += "<tr>";
          headers.forEach((_, idx) => { tbl += "<td>" + formatInlineMd(r[idx] || "") + "</td>"; });
          tbl += "</tr>";
        });
        tbl += "</tbody></table></div>";
        out.push(tbl);
        continue;
      }

      // Horizontal rule
      if (/^\s*(?:---+|\*\*\*+|___+)\s*$/.test(line)) {
        flushAll();
        out.push('<hr class="divider" />');
        continue;
      }

      // Headings
      const mHead = /^\s*(#{1,6})\s+(.+?)\s*$/.exec(line);
      if (mHead) {
        flushAll();
        const lvl = mHead[1].length;
        const tag = lvl <= 2 ? "h3" : lvl === 3 ? "h4" : "h5";
        out.push("<" + tag + ' class="md-h">' + formatInlineMd(mHead[2]) + "</" + tag + ">");
        continue;
      }

      // Blockquotes
      const mQuote = /^\s*>\s?(.*)$/.exec(line);
      if (mQuote) {
        flushPara();
        closeListsAbove(-1);
        quoteLines.push(mQuote[1]);
        continue;
      }
      flushQuote();

      // Unordered & ordered lists (supports nested 2/4-space sub-lists)
      const mList = /^(\s*)([-*+]|\d+\.)\s+(.+)$/.exec(line);
      if (mList) {
        flushPara();
        const indent = mList[1].replace(/\t/g, "  ").length;
        const listType = /^\d+\./.test(mList[2]) ? "ol" : "ul";
        const itemHtml = formatInlineMd(mList[3]);

        if (!listStack.length) {
          listStack.push({ type: listType, indent, liOpen: true });
          out.push("<" + listType + "><li>" + itemHtml);
        } else {
          const top = listStack[listStack.length - 1];
          if (indent > top.indent) {
            listStack.push({ type: listType, indent, liOpen: true });
            out.push("<" + listType + "><li>" + itemHtml);
          } else {
            closeListsAbove(indent);
            const cur = listStack[listStack.length - 1];
            if (!cur) {
              listStack.push({ type: listType, indent, liOpen: true });
              out.push("<" + listType + "><li>" + itemHtml);
            } else if (cur.type !== listType) {
              if (cur.liOpen) out.push("</li>");
              out.push("</" + cur.type + ">");
              listStack.pop();
              listStack.push({ type: listType, indent, liOpen: true });
              out.push("<" + listType + "><li>" + itemHtml);
            } else {
              if (cur.liOpen) out.push("</li>");
              cur.liOpen = true;
              out.push("<li>" + itemHtml);
            }
          }
        }
        continue;
      }

      closeListsAbove(-1);
      paraLines.push(line);
    }

    if (inFence) {
      out.push('<pre class="code-out"><code>' + esc(fenceLines.join("\n")) + "</code></pre>");
    }
    flushAll();
    return '<div class="md-prose">' + out.join("") + "</div>";
  }

  function fmtCents(cents) {
    const n = Number(cents || 0);
    const neg = n < 0;
    const abs = Math.abs(Math.trunc(n));
    const dollars = Math.floor(abs / 100);
    const rem = String(abs % 100).padStart(2, "0");
    return (neg ? "-$" : "$") + dollars.toLocaleString("en-US") + "." + rem;
  }

  function parseDollarsToCents(raw) {
    const cleaned = String(raw == null ? "" : raw).replace(/[$,\s]/g, "");
    if (!cleaned) return null;
    const m = /^([+-]?)(\d+)(?:\.(\d{1,2}))?$/.exec(cleaned);
    if (!m) {
      throw new Error("Invalid dollar amount: " + raw + " (use e.g. 1234.56 or -45.00)");
    }
    const sign = m[1] === "-" ? -1 : 1;
    const whole = parseInt(m[2], 10);
    const frac = parseInt((m[3] || "").padEnd(2, "0"), 10);
    return sign * (whole * 100 + frac);
  }

  function showBanner(msg, kind = "info") {
    const el = $("global-banner");
    el.className = "banner banner-" + kind;
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function hideBanner() {
    $("global-banner").classList.add("hidden");
  }

  function setInlineError(id, msg) {
    const el = $(id);
    if (!el) return;
    if (!msg) {
      el.textContent = "";
      el.classList.add("hidden");
    } else {
      el.textContent = msg;
      el.classList.remove("hidden");
    }
  }

  function openModal(id) {
    const el = $(id);
    if (el) el.classList.remove("hidden");
  }

  function closeModal(id) {
    const el = $(id);
    if (el) el.classList.add("hidden");
  }

  function anyModalOpen() {
    return Boolean(document.querySelector(".modal-backdrop:not(.hidden)"));
  }

  async function api(path, body) {
    const headers = { "X-LocalCPA-Token": SESSION_TOKEN };
    const opts = { headers };
    if (body !== undefined) {
      opts.method = "POST";
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(body);
    }
    const resp = await fetch(path, opts);
    const data = await resp.json();
    if (!resp.ok) {
      throw new Error(data.error || "HTTP " + resp.status);
    }
    return data;
  }

  function sourceBadge(src) {
    const map = {
      guardrail: ["Guardrail", "badge-warn"],
      firm_rule: ["Firm Rule", "badge-ok"],
      client_rule: ["Client Rule", "badge-ok"],
      merchant_pack: ["Merchant Pack", "badge-info"],
      history: ["History", "badge-ok"],
      llm: ["Local LLM", "badge-purple"],
      manual: ["Manual", "badge-muted"],
      none: ["Uncovered", "badge-muted"],
    };
    const pair = map[src] || [src || "None", "badge-muted"];
    return '<span class="' + pair[1] + '">' + esc(pair[0]) + "</span>";
  }

  function statusBadge(st) {
    const map = {
      needs_review: ["Needs Review", "badge-warn"],
      ready: ["Ready", "badge-info"],
      ask_client: ["Ask Client", "badge-err"],
      posted: ["Posted", "badge-ok"],
      excluded_dup: ["Excluded Dup", "badge-muted"],
    };
    const pair = map[st] || [st, "badge-muted"];
    return '<span class="' + pair[1] + '">' + esc(pair[0]) + "</span>";
  }

  function accountOptionsHtml(selectedCode) {
    const accts = (STATE.workspaceDetail && STATE.workspaceDetail.accounts) || [];
    let html = '<option value="">-- Select GL Account --</option>';
    accts.forEach((a) => {
      const sel = a.code === selectedCode ? " selected" : "";
      const tag = a.tax_line && a.tax_line !== "NONE_balance_sheet" ? " [" + a.tax_line + "]" : "";
      html += '<option value="' + esc(a.code) + '"' + sel + ">" + esc(a.code + " · " + a.name + tag) + "</option>";
    });
    return html;
  }

  function switchTab(tabName) {
    STATE.activeTab = tabName;
    document.querySelectorAll(".nav-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tabName);
    });
    document.querySelectorAll(".panel").forEach((p) => {
      p.classList.toggle("active", p.id === "tab-" + tabName);
    });

    if (tabName === "firm") loadFirmOverview();
    if (tabName === "review" && STATE.activeSlug) loadReviewTab();
    if (tabName === "reconcile" && STATE.activeSlug) loadReconcileTab();
    if (tabName === "reports" && STATE.activeSlug) runActiveReport();
    if (tabName === "tax" && STATE.activeSlug) loadTaxTab();
    if (tabName === "ask") detectLlms();
    if (tabName === "advanced") {
      if (STATE.activeAdv === "ledger") refreshAdvLedger();
      if (STATE.activeAdv === "rag") loadRagStats();
    }
  }

  function updateClientVisibility() {
    const hasClient = Boolean(STATE.activeSlug);
    const agEmpty = $("agent-empty-state");
    const agBody = $("agent-active-body");
    if (agEmpty) agEmpty.classList.toggle("hidden", hasClient);
    if (agBody) agBody.classList.toggle("hidden", !hasClient);
    $("active-client-home").classList.toggle("hidden", !hasClient);
    $("review-no-client").classList.toggle("hidden", hasClient);
    $("review-workspace-content").classList.toggle("hidden", !hasClient);
    $("reconcile-no-client").classList.toggle("hidden", hasClient);
    $("reconcile-workspace-content").classList.toggle("hidden", !hasClient);
    $("reports-no-client").classList.toggle("hidden", hasClient);
    $("reports-workspace-content").classList.toggle("hidden", !hasClient);
    $("tax-no-client").classList.toggle("hidden", hasClient);
    $("tax-workspace-content").classList.toggle("hidden", !hasClient);

    const scopeBadge = $("ask-scope-badge");
    if (scopeBadge) {
      if (hasClient) {
        scopeBadge.className = "badge-ok";
        scopeBadge.textContent = "Scope: 7-Tool Read-Only SMB Ask (" + STATE.activeSlug + ")";
      } else {
        scopeBadge.className = "badge-info";
        scopeBadge.textContent = "Scope: Institutional / Firm View (click a demo chip to auto-load Apex Plumbing)";
      }
    }
  }

  async function selectWorkspace(slug) {
    STATE.activeSlug = slug || "";
    try {
      sessionStorage.setItem("local_cpa_active_slug", STATE.activeSlug);
    } catch (_e) {
      // Ignore storage errors in strict browser modes
    }
    STATE.workspaceDetail = null;
    STATE.queueData = null;
    STATE.expandedGroups.clear();
    STATE.selectedGroupIdx = 0;
    $("client-switcher").value = STATE.activeSlug;
    updateClientVisibility();

    const chainPill = $("pill-chain-status");
    if (!STATE.activeSlug) {
      chainPill.className = "pill pill-neutral";
      chainPill.textContent = "Firm View";
      await loadFirmOverview();
      return;
    }

    try {
      const detail = await api("/api/smb/workspace?slug=" + encodeURIComponent(STATE.activeSlug));
      STATE.workspaceDetail = detail;
      const c = detail.chain || {};
      if (c.valid) {
        chainPill.className = "pill pill-ok";
        chainPill.textContent = "Chain Verified (" + c.entries_verified + " JEs)";
      } else {
        chainPill.className = "pill pill-err";
        chainPill.textContent = "Chain Error";
      }

      const ty = String((detail.workspace && detail.workspace.tax_year) || 2026);
      $("report-year").value = ty;
      $("report-start").value = ty + "-01-01";
      $("report-end").value = ty + "-12-31";
      $("tax-1099-year").value = ty === "2025" ? "2025" : "2026";
      $("packet-year").value = ty === "2025" ? "2025" : "2026";
      $("lock-through").value = ty + "-12-31";

      populateWorkspaceSelects();
      renderActiveClientHome();

      if (STATE.activeTab === "review") await loadReviewTab();
      if (STATE.activeTab === "reconcile") await loadReconcileTab();
      if (STATE.activeTab === "reports") await runActiveReport();
      if (STATE.activeTab === "tax") await loadTaxTab();
      await refreshAgentWorkspace();
    } catch (err) {
      showBanner("Failed to load workspace: " + err.message, "err");
    }
  }

  function populateWorkspaceSelects() {
    const detail = STATE.workspaceDetail;
    if (!detail) return;

    const acctHtml = accountOptionsHtml("");
    $("active-account-picker").innerHTML = acctHtml;
    $("rule-account").innerHTML = acctHtml;

    const bankAccts = detail.bank_accounts || [];
    const baOpts = bankAccts.length
      ? bankAccts.map((b) => '<option value="' + esc(b.id) + '">' + esc(b.account_code + " · " + b.account_name + (b.last4 ? " (••" + b.last4 + ")" : "") + " [" + b.kind + "]") + "</option>").join("")
      : '<option value="">-- Add a Bank / Card Account First --</option>';

    $("csv-bank-account").innerHTML = baOpts;
    $("recon-account").innerHTML = baOpts;
    $("queue-acct-filter").innerHTML = '<option value="">All Accounts</option>' + (bankAccts.length ? baOpts : "");

    // Bank accounts list card
    if (!bankAccts.length) {
      $("bank-accounts-list").innerHTML = '<p class="hint">No bank or credit-card accounts added yet. Click "+ Add Account" to configure checking/card CSV sign conventions and opening balances.</p>';
    } else {
      let html = "<table><thead><tr><th>GL</th><th>Account</th><th>Kind</th><th>Sign</th></tr></thead><tbody>";
      bankAccts.forEach((b) => {
        html += "<tr><td><code>" + esc(b.account_code) + "</code></td><td>" +
          esc(b.account_name) + (b.institution ? " <span class=\"hint\">(" + esc(b.institution) + (b.last4 ? " ••" + esc(b.last4) : "") + ")</span>" : "") +
          "</td><td>" + esc(b.kind) + "</td><td><code>" + esc(b.sign_convention) + "</code></td></tr>";
      });
      html += "</tbody></table>";
      $("bank-accounts-list").innerHTML = html;
    }

    // Populate recon batches dropdown
    const batches = detail.batches || [];
    let batchHtml = '<option value="">Manual Period Entry</option>';
    batches.forEach((b) => {
      batchHtml += '<option value="' + esc(b.id) + '" data-ba="' + esc(b.bank_account_id) +
        '" data-start="' + esc(b.period_start) + '" data-end="' + esc(b.period_end) +
        '" data-open="' + esc(b.opening_cents == null ? "" : b.opening_cents) +
        '" data-close="' + esc(b.closing_cents == null ? "" : b.closing_cents) + '">' +
        esc("Batch #" + b.id + " · " + b.period_start + " → " + b.period_end + " (" + b.row_count + " rows)") +
        "</option>";
    });
    $("recon-batch").innerHTML = batchHtml;

    // Populate Tax Profile fields
    const tp = detail.tax_profile || {};
    $("tp-status").value = tp.filing_status || (detail.workspace && detail.workspace.filing_status) || "single";
    $("tp-prior-tax").value = ((Number(tp.prior_year_tax_cents || 0)) / 100).toFixed(2);
    $("tp-prior-agi").value = ((Number(tp.prior_year_agi_cents || 0)) / 100).toFixed(2);
    $("tp-w2").value = ((Number(tp.w2_wages_cents || 0)) / 100).toFixed(2);
    $("tp-sstb").checked = Boolean(tp.is_sstb);
  }

  // ==================== TAB 1: FIRM / HOME ====================

  async function loadFirmOverview() {
    try {
      const data = await api("/api/smb/firm-overview");
      STATE.workspaces = data.clients || [];

      const sw = $("client-switcher");
      const current = STATE.activeSlug;
      sw.innerHTML = '<option value="">All Clients — Firm Dashboard</option>' +
        STATE.workspaces.map((c) => '<option value="' + esc(c.slug) + '">' + esc(c.display_name + " (" + c.slug + " · TY" + c.tax_year + ")") + "</option>").join("");
      sw.value = current;

      $("kpi-clients").textContent = String(data.client_count || 0);
      const t = data.totals || {};
      $("kpi-needs-review").textContent = String(t.needs_review_count || 0);
      $("kpi-ready").textContent = String(t.ready_unposted_count || 0);
      $("kpi-ask").textContent = String(t.ask_client_count || 0);
      $("kpi-unrecon").textContent = String(t.unreconciled_batches_count || 0);
      $("kpi-w9").textContent = String(t.missing_w9_1099_count || 0);

      if (!STATE.workspaces.length) {
        $("firm-clients-table").innerHTML =
          '<div class="empty-state"><p class="hint">No client workspaces created yet. Load the 1-click 12-month sample client or create a new Schedule C workspace.</p>' +
          '<div class="btn-row btn-row-center mt-10"><button type="button" class="btn btn-accent-sm" data-action="seed-demo">Load Sample Client (Apex Plumbing Demo)</button></div></div>';
      } else {
        let html = "<table><thead><tr><th>Client</th><th>Tax Year</th><th class=\"num\">Needs Review</th><th class=\"num\">Ready</th><th class=\"num\">Ask Client</th><th class=\"num\">Unreconciled</th><th class=\"num\">Missing W-9</th><th>Lock</th><th>Hash Chain</th></tr></thead><tbody>";
        STATE.workspaces.forEach((c) => {
          const lockLabel = c.active_period_lock
            ? '<span class="badge-info">' + esc(c.active_period_lock.event_type + " " + c.active_period_lock.lock_through_date) + "</span>"
            : '<span class="badge-muted">Open</span>';
          const chainLabel = c.chain_valid
            ? '<span class="badge-ok">Verified (' + esc(c.entries_verified) + ")</span>"
            : '<span class="badge-err">Invalid</span>';
          html += '<tr class="clickable-row" data-select-slug="' + esc(c.slug) + '">' +
            "<td><strong>" + esc(c.display_name) + "</strong><div class=\"reason-sub\">" + esc(c.slug) + "</div></td>" +
            "<td>" + esc(c.tax_year) + "</td>" +
            '<td class="num">' + esc(c.needs_review_count) + "</td>" +
            '<td class="num">' + esc(c.ready_unposted_count) + "</td>" +
            '<td class="num">' + esc(c.ask_client_count) + "</td>" +
            '<td class="num">' + esc(c.unreconciled_batches_count) + "</td>" +
            '<td class="num">' + esc(c.missing_w9_1099_count) + "</td>" +
            "<td>" + lockLabel + "</td>" +
            "<td>" + chainLabel + "</td></tr>";
        });
        html += "</tbody></table>";
        $("firm-clients-table").innerHTML = html;
      }

      if (STATE.activeSlug) {
        renderActiveClientHome();
      }
    } catch (err) {
      showBanner("Firm overview failed: " + err.message, "err");
    }
  }

  function renderActiveClientHome() {
    const detail = STATE.workspaceDetail;
    if (!detail) return;
    const ws = detail.workspace;
    const firmRow = STATE.workspaces.find((c) => c.slug === ws.slug) || {};
    const chain = detail.chain || {};
    const batches = detail.batches || [];

    const checkHtml =
      "<p><strong>" + esc(ws.display_name) + "</strong> · <code>" + esc(ws.slug) + "</code> · TY" + esc(ws.tax_year) + " · " + esc(ws.filing_status.toUpperCase()) + "</p>" +
      "<table><tbody>" +
      "<tr><td>Bank / Card Accounts Configured</td><td class=\"num\">" + esc((detail.bank_accounts || []).length) + "</td></tr>" +
      "<tr><td>Imported Statements</td><td class=\"num\">" + esc(batches.length) + "</td></tr>" +
      "<tr><td>Transactions Needing Review</td><td class=\"num\">" + esc(firmRow.needs_review_count ?? 0) + "</td></tr>" +
      "<tr><td>Transactions Ready to Post</td><td class=\"num\">" + esc(firmRow.ready_unposted_count ?? 0) + "</td></tr>" +
      "<tr><td>Open Ask-Client Items</td><td class=\"num\">" + esc(firmRow.ask_client_count ?? 0) + "</td></tr>" +
      "<tr><td>Unreconciled Statement Batches</td><td class=\"num\">" + esc(firmRow.unreconciled_batches_count ?? 0) + "</td></tr>" +
      "<tr><td>1099 Vendors Missing W-9</td><td class=\"num\">" + esc(firmRow.missing_w9_1099_count ?? 0) + "</td></tr>" +
      "<tr><td>Ledger Hash Chain Head</td><td class=\"num\"><code>" + esc(String(chain.head_hash || "GENESIS").slice(0, 16)) + "</code></td></tr>" +
      "</tbody></table>";
    $("client-checklist-body").innerHTML = checkHtml;

    const lk = detail.active_lock;
    $("client-lock-status").innerHTML = lk
      ? '<span class="badge-info">Active: ' + esc(lk.event_type) + " through " + esc(lk.lock_through_date) + "</span> <span class=\"hint\">" + esc(lk.reason) + "</span>"
      : '<span class="badge-muted">No period lock recorded (all dates open).</span>';
  }

  // ==================== TAB 2: STATEMENTS & REVIEW ====================

  async function loadReviewTab() {
    if (!STATE.activeSlug) return;
    setInlineError("queue-action-error", "");
    try {
      const st = $("queue-status-filter").value;
      const ba = $("queue-acct-filter").value;
      let url = "/api/smb/review-queue?slug=" + encodeURIComponent(STATE.activeSlug);
      if (st && st !== "all") url += "&status=" + encodeURIComponent(st);
      if (ba) url += "&bank_account_id=" + encodeURIComponent(ba);
      const data = await api(url);
      STATE.queueData = data;
      renderReviewQueue();
      if (typeof loadReceiptsAndMatches === "function") {
        await loadReceiptsAndMatches();
      }
    } catch (err) {
      setInlineError("queue-action-error", "Failed to load review queue: " + err.message);
    }
  }

  function exceptionBucketBadge(bucket) {
    if (bucket === "guardrail_block") return '<span class="badge-err">Guardrail</span>';
    if (bucket === "category_drift") return '<span class="badge-warn">Category Drift</span>';
    if (bucket === "low_confidence") return '<span class="badge-purple">Low Confidence</span>';
    if (bucket === "uncategorized") return '<span class="badge-muted">Uncategorized</span>';
    return '<span class="badge-ok">Routine Match</span>';
  }

  async function loadReceiptDataUrl(receiptId) {
    if (!STATE.activeSlug || !receiptId) return null;
    const cacheKey = STATE.activeSlug + "|" + receiptId;
    if (STATE.receiptPreviewCache[cacheKey]) {
      return STATE.receiptPreviewCache[cacheKey];
    }
    const url = "/api/smb/receipts/file?slug=" + encodeURIComponent(STATE.activeSlug) + "&receipt_id=" + encodeURIComponent(receiptId);
    const resp = await fetch(url, {
      headers: { "X-LocalCPA-Token": SESSION_TOKEN },
    });
    if (!resp.ok) return null;
    const blob = await resp.blob();
    const dataUrl = await new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result || ""));
      reader.onerror = () => reject(new Error("Failed to read receipt preview"));
      reader.readAsDataURL(blob);
    });
    STATE.receiptPreviewCache[cacheKey] = dataUrl;
    return dataUrl;
  }

  async function openReceiptFile(receiptId, filename) {
    if (!STATE.activeSlug || !receiptId) return;
    try {
      const url = "/api/smb/receipts/file?slug=" + encodeURIComponent(STATE.activeSlug) + "&receipt_id=" + encodeURIComponent(receiptId);
      const resp = await fetch(url, {
        headers: { "X-LocalCPA-Token": SESSION_TOKEN },
      });
      if (!resp.ok) {
        throw new Error("Could not load receipt file (" + resp.status + ")");
      }
      const blob = await resp.blob();
      const objUrl = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = objUrl;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      a.download = filename || ("receipt_" + receiptId);
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(objUrl), 5000);
    } catch (err) {
      setInlineError("queue-action-error", err.message);
    }
  }

  function renderEvidencePane() {
    const pane = $("review-evidence-pane");
    if (!pane) return;
    const g = getSelectedGroup();
    if (!g) {
      pane.innerHTML =
        '<div class="evidence-pane-head"><div><div class="evidence-pane-title">Side-by-Side Evidence</div>' +
        '<div class="hint">Select any payee group to inspect raw bank memos, source citations, drift history, and attached receipts.</div></div></div>';
      return;
    }

    const acctLabel = g.suggested_account_code
      ? (g.suggested_account_code + (g.suggested_account_name ? " " + g.suggested_account_name : ""))
      : "Uncategorized";
    const ev = g.evidence || {};
    const receipts = ev.receipts || [];
    const txns = g.transactions || [];

    let html =
      '<div class="evidence-pane-head">' +
      '<div><div class="evidence-pane-title">' + esc(g.norm_payee) + "</div>" +
      '<div class="hint">' + esc(g.txn_count) + " txn(s) · Net <strong>" + esc(fmtCents(g.net_cents)) + "</strong> · Suggested: <code>" + esc(acctLabel) + "</code></div></div>" +
      "<div>" + exceptionBucketBadge(g.exception_bucket) + "</div>" +
      "</div>";

    if (g.category_drift && g.drift_summary) {
      html += '<div class="drift-banner">⚠ Category Drift: ' + esc(g.drift_summary) + "</div>";
    }

    if ((g.guardrail_flags && g.guardrail_flags.length) || g.has_de_minimis_flag || g.status === "ask_client") {
      html += '<div class="evidence-section"><div class="evidence-section-label">Guardrails &amp; Flags</div><div class="btn-row">';
      if (g.status === "ask_client") html += '<span class="badge-err">Awaiting Client Answer</span>';
      if (g.has_de_minimis_flag) html += '<span class="badge-warn">&ge;$2,500 De Minimis Review</span>';
      (g.guardrail_flags || []).forEach((fl) => {
        html += '<span class="badge-warn">' + esc(fl) + "</span>";
      });
      html += "</div></div>";
    }

    html += '<div class="evidence-section"><div class="evidence-section-label">Raw Bank Memo &amp; Source Lineage</div>';
    const shownTxns = txns.slice(0, 5);
    shownTxns.forEach((t) => {
      const tev = t.evidence || {};
      const cit = tev.source_citation || "";
      html +=
        '<div class="evidence-txn-card">' +
        '<div class="evidence-txn-meta"><span>#' + esc(t.bank_txn_id) + " · " + esc(t.txn_date) + " · <code>" + esc(t.bank_account_code) + "</code></span><strong>" + esc(fmtCents(t.signed_cents)) + "</strong></div>" +
        '<div class="evidence-memo">' + esc(tev.raw_memo || t.raw_description || "") + "</div>" +
        (cit ? '<div class="evidence-citation" title="Source lineage citation">' + esc(cit) + "</div>" : "") +
        (t.client_question ? '<div class="reason-sub">Client Q: ' + esc(t.client_question) + "</div>" : "") +
        (t.client_answer ? '<div class="reason-sub">Client A: ' + esc(t.client_answer) + "</div>" : "") +
        "</div>";
    });
    if (txns.length > shownTxns.length) {
      html += '<div class="hint">+ ' + esc(txns.length - shownTxns.length) + " more transaction(s) in this group (expand row to view all).</div>";
    }
    html += "</div>";

    html += '<div class="evidence-section"><div class="evidence-section-label">Attached Receipts (' + esc(receipts.length) + ")</div>";
    if (!receipts.length) {
      html += '<div class="hint">No receipts attached to this group yet.</div>';
    } else {
      receipts.forEach((rc) => {
        const isImg = rc.mime_type === "image/png" || rc.mime_type === "image/jpeg";
        const amtTxt = rc.amount_cents != null ? fmtCents(rc.amount_cents) : "—";
        html +=
          '<div class="receipt-evidence-card">' +
          '<div class="evidence-txn-meta"><strong>' + esc(rc.filename) + "</strong><span>" + esc(amtTxt) + "</span></div>" +
          '<div class="hint">' + esc(rc.mime_type || "file") +
          (rc.receipt_date ? " · " + esc(rc.receipt_date) : "") +
          (rc.vendor_hint ? " · " + esc(rc.vendor_hint) : "") + "</div>" +
          (rc.note ? '<div class="reason-sub">' + esc(rc.note) + "</div>" : "") +
          (isImg ? '<img class="receipt-thumb hidden" data-receipt-preview-id="' + esc(rc.receipt_id) + '" alt="' + esc(rc.filename) + '" />' : "") +
          '<div class="mt-10"><button type="button" class="btn btn-sec btn-xs" data-action="open-receipt-file" data-receipt-id="' + esc(rc.receipt_id) + '" data-receipt-filename="' + esc(rc.filename) + '">Open / Download</button></div>' +
          "</div>";
      });
    }
    html += "</div>";

    pane.innerHTML = html;

    // Hydrate inline image previews via authenticated fetch -> data: URL (CSP-safe)
    pane.querySelectorAll("img[data-receipt-preview-id]").forEach((img) => {
      const rid = img.getAttribute("data-receipt-preview-id");
      loadReceiptDataUrl(rid).then((dataUrl) => {
        if (dataUrl && img.isConnected) {
          img.src = dataUrl;
          img.classList.remove("hidden");
        }
      }).catch(() => {});
    });
  }

  function renderGroupTableHtml(entries) {
    let html = "<table><thead><tr><th>Payee Group</th><th>Priority</th><th class=\"num\">Txns</th><th class=\"num\">Net Amount</th><th>Suggested GL</th><th>Provenance &amp; Guardrails</th><th>Status</th><th>Actions</th></tr></thead><tbody>";

    entries.forEach(({ group: g, idx }) => {
      const key = g.norm_payee + "|" + g.status;
      const isSel = idx === STATE.selectedGroupIdx;
      const isExp = STATE.expandedGroups.has(key);
      const arrow = isExp ? "▾" : "▸";
      const hasRepeat = (g.transactions || []).some((t) => t.within_batch_repeat);
      const confTxt = g.confidence != null ? " · " + Math.round(Number(g.confidence) * 100) + "%" : "";
      const rcCount = ((g.evidence && g.evidence.receipts) || []).length;

      let flagsHtml = "";
      if (g.has_prior_month_drift) {
        flagsHtml += ' <span class="badge-warn">Drift vs Prior (' + esc(g.drift_prior_account || g.prior_posted_account_code || "?") + ")</span>";
      }
      if (g.has_de_minimis_flag) {
        flagsHtml += ' <span class="badge-warn">$2,500 De Minimis</span>';
      }
      if (hasRepeat) {
        flagsHtml += ' <span class="badge-info">Repeat Charge</span>';
      }
      if (g.paired_count > 0) {
        flagsHtml += ' <span class="badge-ok">Paired XFER (' + esc(g.paired_count) + ")</span>";
      }
      if (rcCount > 0) {
        flagsHtml += ' <span class="badge-info">Receipt (' + esc(rcCount) + ")</span>";
      }
      (g.guardrail_flags || []).forEach((fl) => {
        flagsHtml += ' <span class="badge-warn">' + esc(fl) + "</span>";
      });

      const canAct = g.status !== "posted";
      html += '<tr class="group-row' + (isSel ? " selected" : "") + '" data-group-idx="' + idx + '">' +
        '<td><button type="button" class="btn btn-sec btn-xs" data-action="toggle-expand" data-group-idx="' + idx + '">' + arrow + "</button> <strong>" + esc(g.norm_payee) + "</strong></td>" +
        "<td>" + exceptionBucketBadge(g.exception_bucket) + "</td>" +
        '<td class="num">' + esc(g.txn_count) + "</td>" +
        '<td class="num">' + esc(fmtCents(g.net_cents)) + "</td>" +
        "<td><code>" + esc(g.suggested_account_code || "—") + "</code></td>" +
        "<td>" + sourceBadge(g.suggestion_source) + '<span class="hint">' + esc(confTxt) + "</span>" + flagsHtml +
        (g.category_drift && g.drift_summary ? '<div class="reason-sub">' + esc(g.drift_summary) + "</div>" : "") +
        (g.reason ? '<div class="reason-sub">' + esc(g.reason) + "</div>" : "") + "</td>" +
        "<td>" + statusBadge(g.status) + "</td>" +
        '<td><div class="btn-row">' +
        (canAct
          ? '<button type="button" class="btn btn-primary btn-xs" data-action="approve-group" data-group-idx="' + idx + '">Approve</button>' +
            '<button type="button" class="btn btn-sec btn-xs" data-action="rule-group" data-group-idx="' + idx + '">+Rule</button>' +
            '<button type="button" class="btn btn-sec btn-xs" data-action="draw-group" data-group-idx="' + idx + '">Draw</button>' +
            '<button type="button" class="btn btn-sec btn-xs" data-action="xfer-group" data-group-idx="' + idx + '">Xfer</button>' +
            '<button type="button" class="btn btn-sec btn-xs" data-action="split-group" data-group-idx="' + idx + '">Split</button>' +
            '<button type="button" class="btn btn-sec btn-xs" data-action="ask-group" data-group-idx="' + idx + '">Ask</button>'
          : '<span class="hint">Posted</span>') +
        "</div></td></tr>";

      if (isExp) {
        html += '<tr class="detail-row"><td colspan="8"><table class="detail-table"><thead><tr><th>ID</th><th>Date</th><th>Acct</th><th>Raw Statement Description</th><th class="num">Amount</th><th>Flags / Notes</th><th>Row Actions</th></tr></thead><tbody>';
        (g.transactions || []).forEach((t) => {
          let rowFlags = "";
          if (t.category_drift || t.prior_month_drift) rowFlags += ' <span class="badge-warn">Drift vs ' + esc(t.drift_prior_account || t.prior_posted_account_code || "?") + "</span>";
          if (t.de_minimis_flag) rowFlags += ' <span class="badge-warn">&ge;$2,500</span>';
          if (t.within_batch_repeat) rowFlags += ' <span class="badge-info">Repeat #' + esc(t.duplicate_ordinal) + "</span>";
          if (t.paired_bank_txn_id) rowFlags += ' <span class="badge-ok">Paired #' + esc(t.paired_bank_txn_id) + "</span>";
          if (t.splits && t.splits.length) rowFlags += ' <span class="badge-info">Split (' + esc(t.splits.length) + ")</span>";
          if (t.evidence && t.evidence.source_citation) rowFlags += ' <span class="evidence-citation">' + esc(t.evidence.source_citation) + "</span>";
          if (t.client_question) rowFlags += '<div class="reason-sub">Q: ' + esc(t.client_question) + "</div>";
          html += "<tr><td>#" + esc(t.bank_txn_id) + "</td><td>" + esc(t.txn_date) + "</td><td><code>" + esc(t.bank_account_code) + "</code></td><td>" + esc(t.raw_description) + "</td>" +
            '<td class="num">' + esc(fmtCents(t.signed_cents)) + "</td><td>" + rowFlags + "</td><td><div class=\"btn-row\">" +
            (t.status !== "posted"
              ? '<button type="button" class="btn btn-sec btn-xs" data-action="split-txn" data-txn-id="' + esc(t.bank_txn_id) + '">Split</button>' +
                '<button type="button" class="btn btn-sec btn-xs" data-action="xfer-txn" data-txn-id="' + esc(t.bank_txn_id) + '">Xfer</button>' +
                '<button type="button" class="btn btn-sec btn-xs" data-action="ask-txn" data-txn-id="' + esc(t.bank_txn_id) + '">Ask</button>'
              : '<span class="hint">JE #' + esc(t.posted_entry_id) + "</span>") +
            "</div></td></tr>";
        });
        html += "</tbody></table></td></tr>";
      }
    });

    html += "</tbody></table>";
    return html;
  }

  function renderReviewQueue() {
    const data = STATE.queueData;
    if (!data) return;

    const c = data.counts_by_status || {};
    const ec = data.exception_counts || {};
    $("ready-count-badge").textContent = String(c.ready || 0);
    let countsHtml =
      '<span class="badge-warn">Needs Review: ' + esc(c.needs_review || 0) + "</span>" +
      '<span class="badge-info">Ready: ' + esc(c.ready || 0) + "</span>" +
      '<span class="badge-err">Ask Client: ' + esc(c.ask_client || 0) + "</span>" +
      '<span class="badge-ok">Posted: ' + esc(c.posted || 0) + "</span>" +
      '<span class="badge-muted">Excluded: ' + esc(c.excluded_dup || 0) + "</span>";
    if (ec.guardrail_block) countsHtml += ' <span class="badge-err">Guardrail: ' + esc(ec.guardrail_block) + "</span>";
    if (ec.category_drift) countsHtml += ' <span class="badge-warn">Drift: ' + esc(ec.category_drift) + "</span>";
    if (ec.low_confidence) countsHtml += ' <span class="badge-purple">Low Conf: ' + esc(ec.low_confidence) + "</span>";
    if (ec.uncategorized) countsHtml += ' <span class="badge-muted">Uncategorized: ' + esc(ec.uncategorized) + "</span>";
    if (data.routine_count) countsHtml += ' <span class="badge-ok">Routine: ' + esc(data.routine_count) + "</span>";
    $("queue-status-counts").innerHTML = countsHtml;

    const search = ($("queue-search").value || "").trim().toLowerCase();
    const groups = (data.groups || []).filter((g) => {
      if (!search) return true;
      if ((g.norm_payee || "").toLowerCase().includes(search)) return true;
      return (g.transactions || []).some((t) => (t.raw_description || "").toLowerCase().includes(search));
    });
    STATE.visibleGroups = groups;
    if (STATE.selectedGroupIdx >= groups.length) {
      STATE.selectedGroupIdx = Math.max(0, groups.length - 1);
    }

    const box = $("review-queue-container");
    if (!groups.length) {
      box.innerHTML = '<p class="hint">No transaction groups match the current filter.</p>';
      renderEvidencePane();
      return;
    }

    syncAccountPickerToSelected();

    const exceptionEntries = [];
    const routineEntries = [];
    groups.forEach((g, idx) => {
      if (g.exception_bucket === "routine_rule_match") {
        routineEntries.push({ group: g, idx });
      } else {
        exceptionEntries.push({ group: g, idx });
      }
    });

    let html = "";
    if (exceptionEntries.length) {
      html += '<div class="queue-section-head"><span>Exceptions Requiring Review (' + esc(exceptionEntries.length) + ")</span>" +
        '<span class="hint">Sorted: Guardrail → Category Drift → Low Confidence → Uncategorized</span></div>';
      html += renderGroupTableHtml(exceptionEntries);
    }

    if (routineEntries.length) {
      const showRoutine = !STATE.routineCollapsed || exceptionEntries.length === 0;
      const chev = showRoutine ? "▾" : "▸";
      html += '<div class="routine-section">' +
        '<div class="routine-header">' +
        '<button type="button" class="routine-toggle-btn" data-action="toggle-routine">' + chev + " Routine Rule Matches (" + esc(routineEntries.length) + ")</button>" +
        '<button type="button" class="btn btn-primary btn-xs" data-action="bulk-approve-routine">Bulk-Approve Routine Matches</button>' +
        "</div>";
      if (showRoutine) {
        html += renderGroupTableHtml(routineEntries);
      }
      html += "</div>";
    }

    box.innerHTML = html;
    renderEvidencePane();
  }

  function getSelectedGroup() {
    if (!STATE.visibleGroups.length) return null;
    return STATE.visibleGroups[STATE.selectedGroupIdx] || null;
  }

  function findTxnById(tid) {
    for (const g of STATE.visibleGroups) {
      for (const t of (g.transactions || [])) {
        if (Number(t.bank_txn_id) === Number(tid)) return t;
      }
    }
    return null;
  }

  function syncAccountPickerToSelected() {
    const g = getSelectedGroup();
    if (!g) return;
    const picker = $("active-account-picker");
    if (g.suggested_account_code) {
      picker.value = g.suggested_account_code;
    }
  }

  function currentReviewActor() {
    const el = $("review-actor-name");
    return (el && el.value.trim()) ? el.value.trim() : "cpa";
  }

  async function approveGroup(group) {
    if (!group || group.status === "posted") return;
    setInlineError("queue-action-error", "");
    const acct = $("active-account-picker").value || group.suggested_account_code;
    if (!acct) {
      setInlineError("queue-action-error", "Select a GL account in the account picker (press /) before approving.");
      $("active-account-picker").focus();
      return;
    }
    try {
      await api("/api/smb/review/approve", {
        slug: STATE.activeSlug,
        bank_txn_ids: group.bank_txn_ids,
        target_account_code: acct,
        actor: currentReviewActor(),
      });
      showBanner("Approved " + group.txn_count + " transaction(s) for " + group.norm_payee + " → " + acct, "ok");
      await loadReviewTab();
    } catch (err) {
      setInlineError("queue-action-error", err.message);
    }
  }

  function openRuleModal(group) {
    if (!group || group.status === "posted") return;
    STATE.pendingRuleGroup = group;
    $("rule-pattern").value = group.norm_payee || "";
    $("rule-account").value = $("active-account-picker").value || group.suggested_account_code || "";
    $("rule-scope").value = "client";
    $("rule-auto-approve").checked = false;
    setInlineError("rule-error", "");
    openModal("modal-rule");
  }

  async function markGroupDraw(group) {
    if (!group || group.status === "posted") return;
    setInlineError("queue-action-error", "");
    try {
      await api("/api/smb/review/owner-draw", {
        slug: STATE.activeSlug,
        bank_txn_ids: group.bank_txn_ids,
        actor: currentReviewActor(),
      });
      showBanner("Marked " + group.txn_count + " transaction(s) as Owner Draw / Personal (3200/3100).", "ok");
      await loadReviewTab();
    } catch (err) {
      setInlineError("queue-action-error", err.message);
    }
  }

  async function markTransferForTxns(txns) {
    setInlineError("queue-action-error", "");
    try {
      for (const t of txns) {
        if (t.status === "posted") continue;
        await api("/api/smb/review/transfer", {
          slug: STATE.activeSlug,
          bank_txn_id: t.bank_txn_id,
          paired_bank_txn_id: t.paired_bank_txn_id || null,
          actor: currentReviewActor(),
        });
      }
      showBanner("Marked transfer ready (" + txns.length + " line(s)).", "ok");
      await loadReviewTab();
    } catch (err) {
      setInlineError("queue-action-error", err.message);
    }
  }

  function openSplitModal(txn) {
    if (!txn || txn.status === "posted") return;
    STATE.pendingSplitTxn = txn;
    $("split-txn-summary").textContent =
      "Txn #" + txn.bank_txn_id + " · " + txn.txn_date + " · " + txn.raw_description + " · Target Signed Amount: " + fmtCents(txn.signed_cents);
    setInlineError("split-error", "");

    const container = $("split-rows");
    container.innerHTML = "";
    const existing = (txn.splits && txn.splits.length >= 2) ? txn.splits : [
      { account_code: txn.signed_cents > 0 ? "4010" : "6220", signed_cents: txn.signed_cents, memo: "" },
      { account_code: txn.signed_cents > 0 ? "6272" : "6180", signed_cents: 0, memo: "" },
    ];
    existing.forEach((s) => addSplitRow(s.account_code, (Number(s.signed_cents || 0) / 100).toFixed(2), s.memo || ""));
    updateSplitBalanceIndicator();
    openModal("modal-split");
  }

  function addSplitRow(acctCode = "", dollars = "", memo = "") {
    const row = document.createElement("div");
    row.className = "split-line-row";
    row.innerHTML =
      '<select class="split-acct">' + accountOptionsHtml(acctCode) + "</select>" +
      '<input type="text" class="split-amt" placeholder="Signed $" value="' + esc(dollars) + '" />' +
      '<input type="text" class="split-memo" placeholder="Memo" value="' + esc(memo) + '" />' +
      '<button type="button" class="btn btn-sec btn-xs" data-action="remove-split-row">×</button>';
    $("split-rows").appendChild(row);
  }

  function updateSplitBalanceIndicator() {
    const txn = STATE.pendingSplitTxn;
    if (!txn) return;
    const rows = Array.from(document.querySelectorAll("#split-rows .split-line-row"));
    let sum = 0;
    let valid = true;
    rows.forEach((r) => {
      try {
        const c = parseDollarsToCents(r.querySelector(".split-amt").value);
        if (c != null) sum += c;
      } catch (_e) {
        valid = false;
      }
    });
    const ind = $("split-balance-indicator");
    const diff = txn.signed_cents - sum;
    if (!valid) {
      ind.className = "badge-err";
      ind.textContent = "Invalid dollar input";
    } else if (diff === 0) {
      ind.className = "badge-ok";
      ind.textContent = "Balanced (" + fmtCents(sum) + ")";
    } else {
      ind.className = "badge-warn";
      ind.textContent = "Remaining to allocate: " + fmtCents(diff);
    }
  }

  function openAskModal(txnIds, label) {
    STATE.pendingAskTxnIds = txnIds;
    $("ask-modal-summary").textContent = "Flagging " + txnIds.length + " transaction(s) for " + label;
    $("ask-question-text").value = "";
    setInlineError("ask-error", "");
    openModal("modal-ask-client");
  }

  // ==================== TAB 3: RECONCILE ====================

  async function loadReconcileTab() {
    if (!STATE.activeSlug) return;
    try {
      const data = await api("/api/smb/reconciliations?slug=" + encodeURIComponent(STATE.activeSlug));
      const rows = data.reconciliations || [];
      if (!rows.length) {
        $("recon-history-table").innerHTML = '<p class="hint">No statements reconciled yet.</p>';
      } else {
        let html = "<table><thead><tr><th>Acct</th><th>Period</th><th class=\"num\">Closing</th><th class=\"num\">Variance</th><th>Status</th><th>Preparer / Reviewer</th><th>Head Hash</th></tr></thead><tbody>";
        rows.forEach((r) => {
          const signoffTxt = (r.prepared_by ? "Prep: " + r.prepared_by : "—") + (r.reviewed_by ? " · Rev: " + r.reviewed_by : "");
          html += "<tr><td><code>" + esc(r.account_code) + "</code></td><td>" + esc(r.period_start + " → " + r.period_end) + "</td>" +
            '<td class="num">' + esc(fmtCents(r.closing_cents)) + "</td>" +
            '<td class="num">' + esc(fmtCents(r.variance_cents)) + "</td>" +
            "<td>" + (r.status === "reconciled" ? '<span class="badge-ok">Reconciled</span>' : '<span class="badge-warn">Draft</span>') + "</td>" +
            "<td>" + esc(signoffTxt) + "</td>" +
            "<td><code>" + esc(String(r.head_hash || "").slice(0, 12)) + "</code></td></tr>";
        });
        html += "</tbody></table>";
        $("recon-history-table").innerHTML = html;
      }
    } catch (err) {
      showBanner("Failed to load reconciliations: " + err.message, "err");
    }
  }

  async function runReconcileAction(finalize) {
    if (!STATE.activeSlug) return;
    try {
      const baId = parseInt($("recon-account").value, 10);
      if (!baId) throw new Error("Select a bank/card account.");
      const openCents = parseDollarsToCents($("recon-opening").value);
      const closeCents = parseDollarsToCents($("recon-closing").value);
      if (openCents == null || closeCents == null) throw new Error("Enter opening and closing statement balances.");
      const batchVal = $("recon-batch").value;
      const reconActor = ($("recon-actor-name") ? $("recon-actor-name").value.trim() : "") || "cpa";
      const payload = {
        slug: STATE.activeSlug,
        bank_account_id: baId,
        period_start: $("recon-start").value,
        period_end: $("recon-end").value,
        opening_cents: openCents,
        closing_cents: closeCents,
        batch_id: batchVal ? parseInt(batchVal, 10) : null,
        reconciled_by: reconActor,
        prepared_by: reconActor,
        note: $("recon-note").value.trim(),
      };
      const endpoint = finalize ? "/api/smb/reconcile/finalize" : "/api/smb/reconcile/compute";
      const res = await api(endpoint, payload);
      STATE.lastReconCheck = res;
      $("btn-recon-finalize").disabled = !res.can_reconcile;

      let html = '<div class="banner ' + (res.can_reconcile ? "banner-ok" : "banner-warn") + '">' +
        (finalize ? "RECONCILIATION FINALIZED &amp; SIGNED OFF" : (res.can_reconcile ? "READY TO FINALIZE ($0.00 Variance · Chain Verified)" : "BLOCKED — RESOLVE VARIANCE / UNPOSTED ROWS")) +
        "</div>" +
        "<table><tbody>" +
        "<tr><td>GL Opening</td><td class=\"num\">" + esc(fmtCents(res.gl_opening_cents)) + "</td></tr>" +
        "<tr><td>Statement Opening</td><td class=\"num\">" + esc(fmtCents(res.opening_cents)) + "</td></tr>" +
        "<tr><td>GL Closing</td><td class=\"num\">" + esc(fmtCents(res.gl_closing_cents)) + "</td></tr>" +
        "<tr><td>Statement Closing</td><td class=\"num\">" + esc(fmtCents(res.closing_cents)) + "</td></tr>" +
        "<tr><td><strong>Closing Variance</strong></td><td class=\"num\"><strong>" + esc(fmtCents(res.variance_cents)) + "</strong></td></tr>" +
        "<tr><td>Unposted Txns in Period</td><td class=\"num\">" + esc(res.unposted_txn_count) + "</td></tr>" +
        "</tbody></table>";
      if (res.blocking_reasons && res.blocking_reasons.length) {
        html += '<ul class="mt-10">' + res.blocking_reasons.map((r) => "<li>" + esc(r) + "</li>").join("") + "</ul>";
      }
      $("recon-result-box").innerHTML = html;
      if (finalize) {
        showBanner("Statement reconciled and locked with head hash " + String(res.head_hash || "").slice(0, 12), "ok");
        await loadReconcileTab();
      }
    } catch (err) {
      $("recon-result-box").innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  // ==================== TAB 4: WORKPAPERS & REPORTS ====================

  async function runActiveReport() {
    if (!STATE.activeSlug) return;
    const slug = encodeURIComponent(STATE.activeSlug);
    const ty = $("report-year").value || "2026";
    const sdate = $("report-start").value || (ty + "-01-01");
    const edate = $("report-end").value || (ty + "-12-31");
    const box = $("report-output-container");
    box.innerHTML = '<p class="hint">Computing exact integer-cent workpaper...</p>';

    try {
      if (STATE.activeReport === "schedule-c") {
        const d = await api("/api/smb/reports/lead-sheet?slug=" + slug + "&tax_year=" + encodeURIComponent(ty));
        if (!d.template || d.template === "schedule-c-cash") {
          renderScheduleC(d);
        } else {
          renderEntityLeadSheet(d);
        }
      } else if (STATE.activeReport === "pnl") {
        const d = await api("/api/smb/reports/pnl?slug=" + slug + "&start_date=" + encodeURIComponent(sdate) + "&end_date=" + encodeURIComponent(edate));
        renderPnL(d);
      } else if (STATE.activeReport === "balance-sheet") {
        const d = await api("/api/smb/reports/balance-sheet?slug=" + slug + "&as_of=" + encodeURIComponent(edate));
        renderBalanceSheet(d);
      } else if (STATE.activeReport === "cash-flow") {
        const d = await api("/api/smb/reports/cash-flow?slug=" + slug + "&start_date=" + encodeURIComponent(sdate) + "&end_date=" + encodeURIComponent(edate));
        renderCashFlowDirect(d);
      } else {
        const d = await api("/api/smb/reports/trial-balance?slug=" + slug + "&as_of=" + encodeURIComponent(edate));
        renderTrialBalance(d);
      }
    } catch (err) {
      box.innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  function renderEntityLeadSheet(d) {
    const bridge = d.book_to_tax_bridge || {};
    const rowsHtml = (d.lines || []).length
      ? d.lines.map((ln) =>
          "<tr><td><strong>Line " + esc(ln.form_line) + "</strong></td>" +
          "<td>" + esc(ln.part) + "</td>" +
          "<td>" + esc(ln.label) + "</td>" +
          '<td class="num">' + esc(ln.book_formatted) + "</td>" +
          '<td class="num">' + esc(ln.disallowed_formatted) + "</td>" +
          '<td class="num"><strong>' + esc(ln.tax_formatted) + "</strong></td>" +
          '<td class="num">' + esc(ln.entry_count) + "</td></tr>"
        ).join("")
      : '<tr><td colspan="7" class="hint">No posted activity for this tax year.</td></tr>';

    let propHtml = "";
    if (d.template === "schedule-e-rental" && (d.properties || []).length) {
      propHtml = '<h3 class="mt-14">Per-Property Schedule E Breakdown</h3>' +
        '<table class="data-table"><thead><tr><th>Property</th><th class="num">Rents (L3)</th><th class="num">Depreciation (L18)</th><th class="num">Total Expenses (L20)</th><th class="num">Net Rental (L21)</th></tr></thead><tbody>' +
        d.properties.map((p) =>
          "<tr><td><strong>" + esc(p.fund_code) + "</strong> — " + esc(p.property_name) + "</td>" +
          '<td class="num">' + esc(p.line_3_rents_received_formatted) + "</td>" +
          '<td class="num">' + esc(p.line_18_depreciation_formatted) + "</td>" +
          '<td class="num">' + esc(p.line_20_total_expenses_formatted) + "</td>" +
          '<td class="num"><strong>' + esc(p.line_21_net_rental_income_formatted) + "</strong></td></tr>"
        ).join("") + "</tbody></table>";
    }

    const eqMemo = d.shareholder_equity_memo || d.partner_capital_memo || d.owner_equity_memo || null;
    const eqHtml = eqMemo
      ? '<div class="banner banner-info mt-14"><strong>Equity / Capital Memo:</strong> ' + esc(eqMemo.note || "") + "</div>"
      : "";

    const badge = bridge.reconciles
      ? '<span class="badge badge-ok">M-1 BRIDGE RECONCILED</span>'
      : '<span class="badge badge-err">M-1 BRIDGE VARIANCE</span>';

    $("report-output-container").innerHTML =
      '<div class="card-head"><div><h2>' + esc(d.form || "Entity Tax Lead Sheet") + " (" + esc(d.tax_year) + ")</h2>" +
      '<p class="hint">' + esc(d.display_name) + " · Template: " + esc(d.template) + " · Net Tax Income: <strong>" + esc(d.tax_net_income_formatted) + "</strong></p></div><div>" + badge + "</div></div>" +
      '<table class="data-table"><thead><tr><th>Line</th><th>Part</th><th>Description</th><th class="num">Book</th><th class="num">Disallowed</th><th class="num">Tax Return</th><th class="num">Entries</th></tr></thead><tbody>' +
      rowsHtml +
      '<tr class="row-total"><td colspan="5">Reconciled Tax Net Income / (Loss)</td><td class="num">' + esc(d.tax_net_income_formatted) + "</td><td></td></tr></tbody></table>" +
      propHtml +
      '<h3 class="mt-14">Book-to-Tax M-1 Bridge</h3>' +
      '<table class="data-table"><tbody>' +
      '<tr><td>Book Net Income</td><td class="num">' + esc(bridge.book_net_income_formatted) + "</td></tr>" +
      '<tr><td>Add-Back: 50% Meals Disallowed (IRC § 274(n))</td><td class="num">' + esc(bridge.meals_50pct_disallowed_formatted) + "</td></tr>" +
      '<tr><td>Add-Back: Nondeductible Penalties (IRC § 162(f))</td><td class="num">' + esc(bridge.nondeductible_penalties_formatted) + "</td></tr>" +
      '<tr><td>Add-Back: Other Nondeductible / M-1 Adjustments</td><td class="num">' + esc(bridge.other_disallowed_formatted || "$0.00") + "</td></tr>" +
      '<tr><td>Total M-1 Adjustments</td><td class="num">' + esc(bridge.total_addbacks_formatted || "$0.00") + "</td></tr>" +
      '<tr class="row-total"><td>Reconciled Tax Net Income</td><td class="num">' + esc(d.tax_net_income_formatted) + "</td></tr>" +
      "</tbody></table>" + eqHtml;
  }

  function renderCashFlowDirect(d) {
    function secTable(title, items, netFmt) {
      const rows = (items || []).length
        ? items.map((r) =>
            "<tr><td>" + esc(r.account_code) + "</td><td>" + esc(r.account_name) + "</td>" +
            '<td class="num">' + esc(r.inflows_formatted) + "</td>" +
            '<td class="num">' + esc(r.outflows_formatted) + "</td>" +
            '<td class="num"><strong>' + esc(r.net_formatted) + "</strong></td></tr>"
          ).join("")
        : '<tr><td colspan="5" class="hint">No cash activity in period.</td></tr>';
      return '<h3 class="mt-14">' + esc(title) + "</h3>" +
        '<table class="data-table"><thead><tr><th>Code</th><th>Account</th><th class="num">Inflows</th><th class="num">Outflows</th><th class="num">Net Cash</th></tr></thead><tbody>' +
        rows +
        '<tr class="row-total"><td colspan="4">Net Cash from ' + esc(title) + '</td><td class="num">' + esc(netFmt) + "</td></tr></tbody></table>";
    }
    const badge = d.reconciles
      ? '<span class="badge badge-ok">TIED ($0.00 variance)</span>'
      : '<span class="badge badge-err">VARIANCE ' + esc(d.variance_formatted) + "</span>";
    $("report-output-container").innerHTML =
      '<div class="card-head"><div><h2>Statement of Cash Flows — Direct Method (' + esc(d.start_date) + " to " + esc(d.end_date) + ")</h2>" +
      '<p class="hint">' + esc(d.standard) + " · Fund: " + esc(d.fund_code) + "</p></div><div>" + badge + "</div></div>" +
      secTable("Operating Activities", d.operating_activities, d.net_cash_operating_formatted) +
      secTable("Investing Activities", d.investing_activities, d.net_cash_investing_formatted) +
      secTable("Financing Activities", d.financing_activities, d.net_cash_financing_formatted) +
      '<h3 class="mt-14">Cash Reconciliation (ASC 230)</h3>' +
      '<table class="data-table"><tbody>' +
      "<tr><td>Opening Cash (&lt; " + esc(d.start_date) + ')</td><td class="num">' + esc(d.opening_cash_formatted) + "</td></tr>" +
      '<tr><td>Net Change in Cash (Operating + Investing + Financing)</td><td class="num">' + esc(d.net_change_in_cash_formatted) + "</td></tr>" +
      '<tr class="row-total"><td>Ending Cash (&le; ' + esc(d.end_date) + ')</td><td class="num">' + esc(d.ending_cash_formatted) + "</td></tr>" +
      "</tbody></table>";
  }

  function renderScheduleC(d) {
    const bridge = d.book_to_tax_bridge || {};
    const eq = d.owner_equity_memo || {};

    function lineRows(lines) {
      return (lines || []).map((ln) =>
        '<tr class="clickable-row" data-drill-tax-line="' + esc(ln.tax_line) + '">' +
        "<td><code>" + esc(ln.form_line) + "</code></td>" +
        "<td>" + esc(ln.label) + "</td>" +
        '<td class="num">' + esc(ln.book_formatted) + "</td>" +
        '<td class="num">' + esc(ln.disallowed_formatted) + "</td>" +
        '<td class="num"><strong>' + esc(ln.tax_formatted) + "</strong></td></tr>"
      ).join("");
    }

    let html =
      '<div class="card-head"><div><h2>' + esc(d.form) + " — " + esc(d.display_name) + " (TY" + esc(d.tax_year) + ")</h2>" +
      '<p class="hint">Click any Schedule C line or Part V account to drill down into linked General Ledger entries and source bank statement rows.</p></div>' +
      '<span class="' + (bridge.reconciles ? "badge-ok" : "badge-err") + '">M-1 Bridge: ' + (bridge.reconciles ? "Reconciled" : "Discrepancy") + "</span></div>" +
      "<h3>Part I — Income</h3>" +
      "<table><thead><tr><th>Line</th><th>Description</th><th class=\"num\">Book</th><th class=\"num\">Adj</th><th class=\"num\">Tax Return</th></tr></thead><tbody>" +
      lineRows(d.part_i_income) +
      "<tr><th>Line 7</th><th>Gross Income</th><th class=\"num\"></th><th class=\"num\"></th><th class=\"num\">" + esc(d.line_7_gross_income_formatted) + "</th></tr>" +
      "</tbody></table>" +
      "<h3>Part III — Cost of Goods Sold</h3>" +
      "<table><thead><tr><th>Line</th><th>Description</th><th class=\"num\">Book</th><th class=\"num\">Adj</th><th class=\"num\">Tax Return</th></tr></thead><tbody>" +
      lineRows(d.part_iii_cogs) +
      "<tr><th>Line 4/42</th><th>Total COGS</th><th class=\"num\"></th><th class=\"num\"></th><th class=\"num\">" + esc(d.line_4_cogs_formatted) + "</th></tr>" +
      "</tbody></table>" +
      "<h3>Part II — Expenses (Lines 8–26)</h3>" +
      "<table><thead><tr><th>Line</th><th>Description</th><th class=\"num\">Book</th><th class=\"num\">Disallowed</th><th class=\"num\">Tax Deductible</th></tr></thead><tbody>" +
      lineRows(d.part_ii_expenses) +
      "</tbody></table>" +
      "<h3>Part V — Other Expenses (Line 27a Itemized)</h3>" +
      "<table><thead><tr><th>GL Code</th><th>Account</th><th class=\"num\">Book</th><th class=\"num\">Disallowed</th><th class=\"num\">Tax Deductible</th></tr></thead><tbody>" +
      ((d.part_v_other_expenses || []).map((a) =>
        '<tr class="clickable-row" data-drill-acct="' + esc(a.account_code) + '"><td><code>' + esc(a.account_code) + "</code></td><td>" + esc(a.account_name) + "</td>" +
        '<td class="num">' + esc(a.book_formatted) + '</td><td class="num">' + esc(a.disallowed_formatted) + '</td><td class="num"><strong>' + esc(a.tax_formatted) + "</strong></td></tr>"
      ).join("") || '<tr><td colspan="5" class="hint">No Part V activity.</td></tr>') +
      "<tr><th colspan=\"4\">Line 28 — Total Expenses</th><th class=\"num\">" + esc(d.line_28_total_expenses_formatted) + "</th></tr>" +
      "<tr><th colspan=\"4\">Line 31 — Net Profit (Tentative)</th><th class=\"num\">" + esc(d.line_31_tentative_profit_formatted) + "</th></tr>" +
      "</tbody></table>" +
      '<div class="grid-2 mt-16">' +
      '<div class="card"><h3>M-1 Book-to-Tax Bridge</h3><table><tbody>' +
      "<tr><td>Book Net Income</td><td class=\"num\">" + esc(bridge.book_net_income_formatted) + "</td></tr>" +
      "<tr><td>+ 50% Meals Disallowed (IRC § 274(n))</td><td class=\"num\">" + esc(bridge.meals_50pct_disallowed_formatted) + "</td></tr>" +
      "<tr><td>+ Nondeductible Penalties (IRC § 162(f))</td><td class=\"num\">" + esc(bridge.nondeductible_penalties_formatted) + "</td></tr>" +
      "<tr><td>+ Other Disallowed / Adjustments</td><td class=\"num\">" + esc(bridge.other_disallowed_formatted) + "</td></tr>" +
      "<tr><th>Schedule C Line 31 Net Profit</th><th class=\"num\">" + esc(bridge.line_31_tentative_profit_formatted) + "</th></tr>" +
      "</tbody></table></div>" +
      '<div class="card"><h3>Owner Equity Memo (Excluded from Schedule C)</h3><p class="hint">' + esc(eq.note) + "</p><table><tbody>" +
      "<tr><td>Owner Contributions (3100)</td><td class=\"num\">" + esc(eq.owner_contributions_formatted) + "</td></tr>" +
      "<tr><td>Owner Draws &amp; Personal (3200)</td><td class=\"num\">" + esc(eq.owner_draws_formatted) + "</td></tr>" +
      "<tr><td>Owner Est. Taxes Paid (3300)</td><td class=\"num\">" + esc(eq.owner_est_taxes_paid_formatted) + "</td></tr>" +
      "</tbody></table></div></div>";

    $("report-output-container").innerHTML = html;
  }

  function renderPnL(d) {
    function secRows(arr) {
      return (arr || []).map((a) =>
        '<tr class="clickable-row" data-drill-acct="' + esc(a.account_code) + '"><td><code>' + esc(a.account_code) + "</code></td><td>" + esc(a.account_name) + "</td>" +
        '<td class="num">' + esc(a.book_formatted) + '</td><td class="num">' + esc(a.disallowed_formatted) + '</td><td class="num">' + esc(a.tax_deductible_formatted) + "</td></tr>"
      ).join("");
    }
    $("report-output-container").innerHTML =
      "<h2>Profit &amp; Loss (Book vs. Tax) · " + esc(d.start_date) + " to " + esc(d.end_date) + "</h2>" +
      "<table><thead><tr><th>Code</th><th>Account</th><th class=\"num\">Book</th><th class=\"num\">Disallowed</th><th class=\"num\">Tax Deductible</th></tr></thead><tbody>" +
      '<tr><th colspan="5">Income</th></tr>' + secRows(d.income) +
      "<tr><th colspan=\"2\">Total Income</th><th class=\"num\">" + esc(d.total_income_formatted) + "</th><th></th><th class=\"num\">" + esc(d.tax_total_income_formatted) + "</th></tr>" +
      '<tr><th colspan="5">COGS</th></tr>' + secRows(d.cogs) +
      '<tr><th colspan="5">Operating Expenses</th></tr>' + secRows(d.operating_expenses) +
      '<tr><th colspan="5">Nondeductible Expenses</th></tr>' + secRows(d.nondeductible_expenses) +
      "<tr><th colspan=\"2\">Net Income / Tax Profit</th><th class=\"num\">" + esc(d.book_net_income_formatted) + "</th><th class=\"num\">" + esc(d.non_deductible_addback_formatted) + "</th><th class=\"num\">" + esc(d.tax_net_profit_formatted) + "</th></tr>" +
      "</tbody></table>";
  }

  function renderBalanceSheet(d) {
    function bsRows(arr) {
      return (arr || []).map((a) =>
        '<tr class="clickable-row" data-drill-acct="' + esc(a.account_code) + '"><td><code>' + esc(a.account_code) + "</code></td><td>" + esc(a.account_name) + '</td><td class="num">' + esc(a.balance_formatted) + "</td></tr>"
      ).join("");
    }
    $("report-output-container").innerHTML =
      '<div class="card-head"><h2>Balance Sheet (Virtual Close) · As of ' + esc(d.as_of) + '</h2><span class="' + (d.balanced ? "badge-ok" : "badge-err") + '">' + (d.balanced ? "BALANCED (A == L + E)" : "OUT OF BALANCE") + "</span></div>" +
      "<table><thead><tr><th>Code</th><th>Account</th><th class=\"num\">Balance</th></tr></thead><tbody>" +
      '<tr><th colspan="3">Assets</th></tr>' + bsRows(d.assets) +
      "<tr><th colspan=\"2\">Total Assets</th><th class=\"num\">" + esc(d.total_assets_formatted) + "</th></tr>" +
      '<tr><th colspan="3">Liabilities</th></tr>' + bsRows(d.liabilities) +
      "<tr><th colspan=\"2\">Total Liabilities</th><th class=\"num\">" + esc(d.total_liabilities_formatted) + "</th></tr>" +
      '<tr><th colspan="3">Equity &amp; Virtual Close</th></tr>' + bsRows(d.posted_equity) +
      "<tr><td>—</td><td>Prior Years Retained Earnings (&lt; " + esc(d.fiscal_year_start) + ')</td><td class="num">' + esc(d.prior_years_retained_earnings_formatted) + "</td></tr>" +
      "<tr><td>—</td><td>Current Year Net Income</td><td class=\"num\">" + esc(d.current_year_net_income_formatted) + "</td></tr>" +
      "<tr><th colspan=\"2\">Total Liabilities &amp; Equity</th><th class=\"num\">" + esc(d.total_liabilities_and_equity_formatted) + "</th></tr>" +
      "</tbody></table>";
  }

  function renderTrialBalance(tb) {
    let html = '<div class="card-head"><h2>Trial Balance</h2><span class="' + (tb.balanced ? "badge-ok" : "badge-err") + '">' + (tb.balanced ? "BALANCED" : "OUT OF BALANCE") + "</span></div>" +
      "<table><thead><tr><th>Code</th><th>Account</th><th class=\"num\">Debit</th><th class=\"num\">Credit</th></tr></thead><tbody>";
    (tb.accounts || []).forEach((a) => {
      html += '<tr class="clickable-row" data-drill-acct="' + esc(a.account_code) + '"><td><code>' + esc(a.account_code) + "</code></td><td>" + esc(a.account_name) + "</td>" +
        '<td class="num">' + (a.debit_balance ? esc("$" + Number(a.debit_balance).toLocaleString("en-US", { minimumFractionDigits: 2 })) : "") + "</td>" +
        '<td class="num">' + (a.credit_balance ? esc("$" + Number(a.credit_balance).toLocaleString("en-US", { minimumFractionDigits: 2 })) : "") + "</td></tr>";
    });
    html += "<tr><th colspan=\"2\">TOTAL</th><th class=\"num\">" + esc("$" + Number(tb.total_debit || 0).toLocaleString("en-US", { minimumFractionDigits: 2 })) +
      "</th><th class=\"num\">" + esc("$" + Number(tb.total_credit || 0).toLocaleString("en-US", { minimumFractionDigits: 2 })) + "</th></tr></tbody></table>";
    $("report-output-container").innerHTML = html;
  }

  async function openGlDrilldown(opts) {
    if (!STATE.activeSlug) return;
    const ty = $("report-year").value || "2026";
    let url = "/api/smb/reports/gl?slug=" + encodeURIComponent(STATE.activeSlug) +
      "&start_date=" + encodeURIComponent(ty + "-01-01") +
      "&end_date=" + encodeURIComponent(ty + "-12-31");
    if (opts.accountCode) url += "&account_code=" + encodeURIComponent(opts.accountCode);
    if (opts.taxLine) url += "&tax_line=" + encodeURIComponent(opts.taxLine);
    $("gl-modal-body").innerHTML = '<p class="hint">Loading General Ledger lines...</p>';
    openModal("modal-gl");
    try {
      const d = await api(url);
      let html = "<p class=\"hint\">Entries: " + esc(d.entry_count) + " · Lines: " + esc(d.line_count) + " · Net: <strong>" + esc(d.net_formatted) + "</strong></p>";
      if (!d.lines.length) {
        html += '<p class="hint">No posted GL lines found for this selection.</p>';
      } else {
        html += "<table><thead><tr><th>JE</th><th>Date</th><th>Account</th><th>Description / Source</th><th>Vendor</th><th class=\"num\">Debit</th><th class=\"num\">Credit</th></tr></thead><tbody>";
        d.lines.forEach((l) => {
          html += "<tr><td>#" + esc(l.entry_id) + "</td><td>" + esc(l.entry_date) + "</td><td><code>" + esc(l.account_code) + "</code></td>" +
            "<td>" + esc(l.description) + (l.raw_description ? '<div class="reason-sub">CSV: ' + esc(l.raw_description) + "</div>" : "") + "</td>" +
            "<td>" + esc(l.vendor_name || "—") + "</td>" +
            '<td class="num">' + (l.debit_cents ? esc(l.debit_formatted) : "") + "</td>" +
            '<td class="num">' + (l.credit_cents ? esc(l.credit_formatted) : "") + "</td></tr>";
        });
        html += "</tbody></table>";
      }
      $("gl-modal-body").innerHTML = html;
    } catch (err) {
      $("gl-modal-body").innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  // ==================== TAB 5: 1099s & TAX PLANNER ====================

  async function loadTaxTab() {
    if (!STATE.activeSlug) return;
    await Promise.all([load1099Worksheet(), loadVendors(), load1040Es()]);
  }

  async function load1099Worksheet() {
    if (!STATE.activeSlug) return;
    const ty = $("tax-1099-year").value || "2026";
    try {
      const d = await api("/api/smb/reports/1099-nec?slug=" + encodeURIComponent(STATE.activeSlug) + "&tax_year=" + encodeURIComponent(ty));
      const s = d.summary || {};
      let html = '<div class="banner banner-info">' + esc(d.notice) + " · Threshold: <strong>" + esc(d.threshold_formatted) + "</strong> (" + esc(d.authority) + ")</div>" +
        '<div class="status-bar mb-10">' +
        '<span class="badge-info">Requires 1099-NEC: ' + esc(s.requires_1099_nec_count || 0) + "</span>" +
        '<span class="badge-warn">W-9 Chase: ' + esc(s.w9_chase_count || 0) + "</span>" +
        '<span class="badge-muted">Unmapped Payees: ' + esc(s.unmapped_payees_count || 0) + "</span>" +
        '<span class="badge-ok">Reportable Rail: ' + esc(s.total_reportable_rail_formatted || "$0.00") + "</span>" +
        "</div>";

      if (d.w9_chase_list && d.w9_chase_list.length) {
        html += "<h3>W-9 Chase List</h3><table><thead><tr><th>Vendor</th><th>Priority</th><th>W-9</th><th class=\"num\">Reportable</th></tr></thead><tbody>" +
          d.w9_chase_list.map((w) =>
            "<tr><td><strong>" + esc(w.vendor_name) + '</strong><div class="reason-sub">' + esc(w.reason) + "</div></td>" +
            '<td><span class="' + (w.priority === "HIGH" ? "badge-err" : "badge-warn") + '">' + esc(w.priority) + "</span></td>" +
            "<td>" + esc(w.w9_status) + '</td><td class="num">' + esc(w.reportable_rail_formatted) + "</td></tr>"
          ).join("") + "</tbody></table>";
      }

      if (d.vendors && d.vendors.length) {
        html += "<h3>Vendor 1099 Summary</h3><table><thead><tr><th>Vendor</th><th>Class</th><th>W-9</th><th class=\"num\">Reportable</th><th class=\"num\">Card/TPSO Excl</th><th>1099-NEC?</th></tr></thead><tbody>" +
          d.vendors.map((v) =>
            "<tr><td>" + esc(v.vendor_name) + "</td><td><code>" + esc(v.tax_classification) + "</code></td><td>" + esc(v.w9_status) + "</td>" +
            '<td class="num">' + esc(v.reportable_rail_formatted) + '</td><td class="num">' + esc(v.excluded_card_or_tpso_formatted) + "</td>" +
            "<td>" + (v.requires_1099_nec ? '<span class="badge-warn">YES</span>' : '<span class="badge-muted">No</span>') + "</td></tr>"
          ).join("") + "</tbody></table>";
      } else {
        html += '<p class="hint">No posted 1099-tracked vendor payments in TY' + esc(ty) + ".</p>";
      }

      if (d.unmapped_payees && d.unmapped_payees.length) {
        html += "<h3>Unmapped 1099-Tracked Payees</h3><table><thead><tr><th>Payee</th><th class=\"num\">Reportable</th><th>Note</th></tr></thead><tbody>" +
          d.unmapped_payees.map((u) => "<tr><td>" + esc(u.payee) + '</td><td class="num">' + esc(u.reportable_rail_formatted) + "</td><td>" + esc(u.note) + "</td></tr>").join("") +
          "</tbody></table>";
      }
      $("tax-1099-output").innerHTML = html;
    } catch (err) {
      $("tax-1099-output").innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  async function loadVendors() {
    if (!STATE.activeSlug) return;
    try {
      const d = await api("/api/smb/vendors?slug=" + encodeURIComponent(STATE.activeSlug));
      const rows = d.vendors || [];
      if (!rows.length) {
        $("vendors-list").innerHTML = '<p class="hint">No vendors saved yet.</p>';
        return;
      }
      let html = "<table><thead><tr><th>Vendor</th><th>Class</th><th>W-9</th><th>TIN-4</th></tr></thead><tbody>";
      rows.forEach((v) => {
        html += "<tr><td><strong>" + esc(v.name) + "</strong></td><td><code>" + esc(v.tax_classification) + "</code></td><td>" + esc(v.w9_status) + "</td><td>" + esc(v.tin_last4 || "—") + "</td></tr>";
      });
      html += "</tbody></table>";
      $("vendors-list").innerHTML = html;
    } catch (err) {
      $("vendors-list").innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  async function load1040Es() {
    if (!STATE.activeSlug) return;
    const ty = $("tax-1099-year").value || "2026";
    const ann = ($("tp-ann").value || "1").trim();
    try {
      const d = await api("/api/smb/reports/1040-es?slug=" + encodeURIComponent(STATE.activeSlug) + "&tax_year=" + encodeURIComponent(ty) + "&annualization_factor=" + encodeURIComponent(ann));
      let html = "<table><tbody>" +
        "<tr><td>Projected Schedule C Profit</td><td class=\"num\">" + esc(d.projected_schedule_c_profit_formatted) + "</td></tr>" +
        "<tr><td>Self-Employment Tax (Schedule SE)</td><td class=\"num\">" + esc(d.se_tax_formatted) + "</td></tr>" +
        "<tr><td>QBI Deduction (§ 199A)</td><td class=\"num\">" + esc(d.qbi_deduction_formatted) + "</td></tr>" +
        "<tr><td>Ordinary Income Tax (1040)</td><td class=\"num\">" + esc(d.ordinary_income_tax_formatted) + "</td></tr>" +
        "<tr><th>Projected Total Federal Tax</th><th class=\"num\">" + esc(d.projected_total_federal_tax_formatted) + "</th></tr>" +
        "<tr><td>90% Current-Year Target</td><td class=\"num\">" + esc(d.current_year_90pct_target_formatted) + "</td></tr>" +
        "<tr><td>Prior-Year Safe Harbor (" + esc(d.prior_year_safe_harbor_pct) + ")</td><td class=\"num\">" + esc(d.prior_year_safe_harbor_formatted) + "</td></tr>" +
        "<tr><th>Required Annual Payment (" + esc(d.binding_safe_harbor) + ")</th><th class=\"num\">" + esc(d.required_annual_payment_formatted) + "</th></tr>" +
        "<tr><th>Quarterly Installment (÷ 4)</th><th class=\"num\">" + esc(d.quarterly_installment_formatted) + "</th></tr>" +
        "<tr><td>Remaining Due (after payments made)</td><td class=\"num\">" + esc(d.remaining_due_formatted) + "</td></tr>" +
        "</tbody></table>" +
        '<p class="hint mt-10">' + esc((d.scope_limitations || []).join(" ")) + "</p>";
      $("tax-1040es-output").innerHTML = html;
    } catch (err) {
      $("tax-1040es-output").innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  async function buildPacket() {
    if (!STATE.activeSlug) return;
    const ty = parseInt($("packet-year").value || "2026", 10);
    $("packet-status-box").innerHTML = '<p class="hint">Building deterministic CPA workpaper packet...</p>';
    try {
      const res = await api("/api/smb/packet", { slug: STATE.activeSlug, tax_year: ty });
      const b = res.blockers || {};
      $("btn-download-packet").classList.remove("hidden");
      $("packet-status-box").innerHTML =
        '<div class="banner banner-ok">Built ' + esc(res.file_count) + " files (" + esc(res.byte_size) + " bytes) · SHA-256: <code>" + esc(String(res.packet_sha256).slice(0, 16)) + "</code></div>" +
        '<div class="status-bar">' +
        '<span class="badge-ok">Chain: ' + (res.chain_valid ? "Verified" : "Invalid") + "</span>" +
        '<span class="badge-muted">Needs Review: ' + esc(b.needs_review_count || 0) + "</span>" +
        '<span class="badge-muted">Unreconciled: ' + esc(b.unreconciled_batches_count || 0) + "</span>" +
        '<span class="badge-muted">Missing W-9: ' + esc(b.missing_w9_1099_count || 0) + "</span>" +
        "</div>";
    } catch (err) {
      $("packet-status-box").innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  async function downloadPacket() {
    if (!STATE.activeSlug) return;
    const ty = $("packet-year").value || "2026";
    try {
      const resp = await fetch(
        "/api/smb/packet/download?slug=" + encodeURIComponent(STATE.activeSlug) + "&tax_year=" + encodeURIComponent(ty),
        { headers: { "X-LocalCPA-Token": SESSION_TOKEN } }
      );
      if (!resp.ok) {
        const errObj = await resp.json().catch(() => ({ error: "HTTP " + resp.status }));
        throw new Error(errObj.error || "Download failed");
      }
      const blob = await resp.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = STATE.activeSlug + "_ty" + ty + "_cpa_packet.zip";
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      showBanner("Packet download failed: " + err.message, "err");
    }
  }

  async function loadSampleClient() {
    const demoSlug = "apex-plumbing-demo";
    const btns = Array.from(document.querySelectorAll('[data-action="seed-demo"]'));
    btns.forEach((b) => { b.disabled = true; });
    showBanner("Loading 12-month sample client (Apex Plumbing & Drain LLC)...", "info");
    try {
      const existing = STATE.workspaces.find((w) => w.slug === demoSlug);
      if (existing) {
        await selectWorkspace(demoSlug);
        showBanner("Opened sample client 'Apex Plumbing & Drain LLC' (" + demoSlug + ").", "ok");
        return;
      }
      const res = await api("/api/smb/seed-demo", { slug: demoSlug, overwrite: false });
      await loadFirmOverview();
      await selectWorkspace(res.slug);
      const nr = (res.counts_by_status && res.counts_by_status.needs_review) || 0;
      const ask = (res.counts_by_status && res.counts_by_status.ask_client) || 0;
      showBanner(
        "Loaded '" + res.display_name + "' (" + res.batches_imported + " Q1–Q4 statements tied to $0.00, " +
        res.posted_txns + " core txns posted, " + nr + " needs_review & " + ask + " ask_client ready on Tab 2).",
        "ok"
      );
    } catch (err) {
      if (String(err.message || "").toLowerCase().includes("already exists")) {
        await loadFirmOverview();
        await selectWorkspace(demoSlug);
        showBanner("Opened existing sample client 'Apex Plumbing & Drain LLC' (" + demoSlug + ").", "ok");
      } else {
        showBanner("Failed to load sample client: " + err.message, "err");
      }
    } finally {
      btns.forEach((b) => { b.disabled = false; });
    }
  }

  // ==================== TAB 6: ASK (READ-ONLY) ====================

  function pickPreferredModel(models) {
    if (!models || !models.length) return "";
    const preferredOrder = ["qwen3:8b", "qwen3:4b", "qwen3:14b", "qwen3", "llama3.1:8b", "llama3:8b"];
    for (const pref of preferredOrder) {
      const exact = models.find((m) => String(m).toLowerCase() === pref);
      if (exact) return exact;
    }
    const qwenMatch = models.find((m) => String(m).toLowerCase().startsWith("qwen3"));
    if (qwenMatch) return qwenMatch;
    return String(models[0]);
  }

  function renderOnboardingBar(mode) {
    const bar = $("llm-onboarding-bar");
    const txt = $("llm-onboarding-text");
    if (!bar || !txt) return;
    if (STATE.onboardingDismissed || mode === "ready") {
      bar.classList.add("hidden");
      return;
    }
    if (mode === "ollama_no_models") {
      txt.innerHTML =
        "<strong>Local Ollama is online, but no models are pulled yet.</strong> " +
        "Run <code>ollama pull qwen3:8b</code> (or <code>ollama pull qwen3:4b</code> for lighter laptops) to enable Local AI Classification &amp; Ask. " +
        "<em>Tier 0 Deterministic mode (CSV tie-outs, guardrails, Schedule C, 1099-NEC, 1040-ES) works 100% right now without AI.</em>";
    } else {
      txt.innerHTML =
        "<strong>Optional Local AI not detected on localhost.</strong> " +
        "Install Ollama and run <code>ollama pull qwen3:8b</code> (or <code>ollama pull qwen3:4b</code>) for private offline AI. " +
        "<em>Tier 0 Deterministic mode works immediately without AI.</em>";
    }
    bar.classList.remove("hidden");
  }

  async function detectLlms() {
    try {
      const res = await api("/api/llms");
      const endpoints = res.endpoints || [];
      STATE.llmEndpoints = endpoints;
      const el = $("llm-detected");
      const pill = $("pill-ai-status");

      // Collect all unique installed models across endpoints
      const allModels = [];
      const seen = new Set();
      endpoints.forEach((ep) => {
        (ep.models || []).forEach((m) => {
          const clean = String(m || "").trim();
          if (clean && !seen.has(clean)) {
            seen.add(clean);
            allModels.push(clean);
          }
        });
      });
      STATE.detectedModels = allModels;

      const datalist = $("detected-llm-models");
      if (datalist) {
        datalist.innerHTML = allModels.map((m) => '<option value="' + esc(m) + '"></option>').join("");
      }

      if (endpoints.length) {
        const epWithModels = endpoints.find((e) => e.models && e.models.length) || endpoints[0];
        $("llm-url").value = epWithModels.base_url;
        $("classify-llm-url").value = epWithModels.base_url;

        const bestModel = pickPreferredModel(epWithModels.models || allModels);
        if (bestModel) {
          $("llm-model").value = bestModel;
          $("classify-llm-model").value = bestModel;
          const modelPreview = allModels.slice(0, 4).join(", ") + (allModels.length > 4 ? " +" + (allModels.length - 4) + " more" : "");
          el.innerHTML =
            '<span class="badge-ok">LOCAL AI READY: ' + esc(epWithModels.name) + " · " + esc(bestModel) + "</span> " +
            '<span class="hint">Detected models: ' + esc(modelPreview) + "</span>";
          pill.className = "pill pill-ok";
          pill.textContent = "Local AI Ready: " + bestModel;
          renderOnboardingBar("ready");
        } else {
          const names = endpoints.map((e) => e.name).join(", ");
          el.innerHTML =
            '<span class="badge-warn">ONLINE (0 MODELS): ' + esc(names) + "</span> " +
            '<span class="hint">Pull a small local model via <code>ollama pull qwen3:8b</code> or <code>ollama pull qwen3:4b</code>.</span>';
          pill.className = "pill pill-warn";
          pill.textContent = "Local AI: Pull Model";
          renderOnboardingBar("ollama_no_models");
        }
      } else {
        el.textContent = "No local LLM detected on localhost yet (Tier 0 deterministic workbench works 100% without an LLM).";
        pill.className = "pill pill-neutral";
        pill.textContent = "Tier 0: Deterministic";
        renderOnboardingBar("offline");
      }
    } catch (_err) {
      // Non-fatal
    }
  }

  // ==================== TAB 7: INSTITUTIONAL / ADVANCED ====================

  async function initCalcTab() {
    try {
      const data = await api("/api/calc/list");
      const sel = $("calc-op");
      sel.innerHTML = "";
      (data.tools || []).forEach((t) => {
        STATE.calcMeta[t.name] = t;
        const o = document.createElement("option");
        o.value = t.name;
        o.textContent = t.name;
        sel.appendChild(o);
      });
      sel.dispatchEvent(new Event("change"));
    } catch (err) {
      showBanner("Failed to load calculators: " + err.message, "err");
    }
  }

  async function ledgerInit(template) {
    try {
      const res = await api("/api/ledger/init", { template });
      $("ledger-status").innerHTML = '<span class="badge-ok">INITIALIZED: ' + esc(res.template) + " (" + esc(res.funds) + " funds, " + esc(res.accounts) + " accounts)</span>";
      await refreshAdvLedger();
    } catch (err) {
      $("ledger-status").innerHTML = '<span class="badge-err">' + esc(err.message) + "</span>";
    }
  }

  async function refreshAdvLedger() {
    try {
      const data = await api("/api/ledger/summary");
      const c = data.chain;
      const tb = data.trial_balance;
      $("ledger-status").innerHTML =
        (c.valid
          ? '<span class="badge-ok">HASH CHAIN VERIFIED (' + esc(c.entries_verified) + " entries · " + esc(String(c.head_hash).slice(0, 14)) + ")</span>"
          : '<span class="badge-err">CHAIN ERROR: ' + esc(c.error) + "</span>") +
        " " +
        (tb.balanced ? '<span class="badge-ok">TRIAL BALANCE TIED</span>' : '<span class="badge-err">OUT OF BALANCE</span>');

      let html = "<table><thead><tr><th>Code</th><th>Account</th><th class=\"num\">Debit</th><th class=\"num\">Credit</th></tr></thead><tbody>";
      (tb.accounts || []).forEach((a) => {
        html += "<tr><td>" + esc(a.account_code) + "</td><td>" + esc(a.account_name) + "</td>" +
          '<td class="num">' + (a.debit_balance ? "$" + Number(a.debit_balance).toLocaleString("en-US", { minimumFractionDigits: 2 }) : "") + "</td>" +
          '<td class="num">' + (a.credit_balance ? "$" + Number(a.credit_balance).toLocaleString("en-US", { minimumFractionDigits: 2 }) : "") + "</td></tr>";
      });
      html += "<tr><th colspan=\"2\">TOTAL</th><th class=\"num\">$" + Number(tb.total_debit || 0).toLocaleString("en-US", { minimumFractionDigits: 2 }) +
        "</th><th class=\"num\">$" + Number(tb.total_credit || 0).toLocaleString("en-US", { minimumFractionDigits: 2 }) + "</th></tr></tbody></table>";
      $("tb-container").innerHTML = html;
    } catch (err) {
      $("ledger-status").innerHTML = '<span class="badge-err">' + esc(err.message) + "</span>";
    }
  }

  async function exportAdvLedger(format) {
    try {
      const res = await api("/api/ledger/export?format=" + encodeURIComponent(format));
      const pre = $("ledger-export-out");
      pre.classList.remove("hidden");
      pre.textContent = res.content;
    } catch (err) {
      $("ledger-status").innerHTML = '<span class="badge-err">Export failed: ' + esc(err.message) + "</span>";
    }
  }

  async function loadRagStats() {
    try {
      const st = await api("/api/rag/stats");
      $("rag-stats").textContent = st.exists
        ? "Index ready: " + st.documents + " documents, " + st.chunks + " chunks (" + st.db + ")"
        : "No index built yet. Run: localcpa rag fetch-public --html-only";
    } catch (err) {
      $("rag-stats").textContent = "RAG stats error: " + err.message;
    }
  }

  // ==================== EVENT WIRING ====================

  function bindEvents() {
    // Primary nav tabs
    document.querySelectorAll(".nav-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        hideBanner();
        switchTab(btn.dataset.tab);
      });
    });

    // Client switcher
    $("client-switcher").addEventListener("change", (e) => {
      selectWorkspace(e.target.value);
    });

    // Firm overview click row
    $("firm-clients-table").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-select-slug]");
      if (tr) {
        selectWorkspace(tr.dataset.selectSlug);
      }
    });

    $("btn-refresh-firm").addEventListener("click", loadFirmOverview);

    // 1-Click Sample Client Demo loader (delegated across Firm Overview + empty states)
    document.addEventListener("click", (e) => {
      const demoBtn = e.target.closest('button[data-action="seed-demo"]');
      if (demoBtn) {
        loadSampleClient();
      }
    });

    // Dismissible Local AI onboarding helper bar
    $("btn-dismiss-onboarding").addEventListener("click", () => {
      STATE.onboardingDismissed = true;
      $("llm-onboarding-bar").classList.add("hidden");
    });

    // Prompt starter chips & Cmd/Ctrl+Enter on Tab 6 (Ask)
    $("tab-ask").addEventListener("click", async (e) => {
      const chip = e.target.closest("button.chip-btn[data-prompt]");
      if (!chip) return;
      const promptText = chip.dataset.prompt || "";
      const input = $("chat-input");
      input.value = promptText;
      if (!STATE.activeSlug) {
        await loadSampleClient();
      }
      const autoSend = $("chat-auto-send-chip") ? $("chat-auto-send-chip").checked : false;
      const sendBtn = $("chat-send");
      if (autoSend && sendBtn && !sendBtn.disabled) {
        sendBtn.click();
      } else {
        input.focus();
      }
    });
    $("chat-input").addEventListener("keydown", (e) => {
      if ((e.metaKey || e.ctrlKey) && e.key === "Enter") {
        e.preventDefault();
        const sendBtn = $("chat-send");
        if (sendBtn && !sendBtn.disabled) sendBtn.click();
      }
    });

    // New client modal triggers
    ["btn-open-new-client", "btn-firm-new-client", "btn-review-new-client"].forEach((id) => {
      $(id).addEventListener("click", () => {
        setInlineError("nc-error", "");
        openModal("modal-new-client");
      });
    });

    // Close modals
    document.querySelectorAll("[data-close-modal]").forEach((btn) => {
      btn.addEventListener("click", () => closeModal(btn.dataset.closeModal));
    });

    // Create new client workspace
    $("form-new-client").addEventListener("submit", async (e) => {
      e.preventDefault();
      setInlineError("nc-error", "");
      try {
        const res = await api("/api/smb/workspaces", {
          slug: $("nc-slug").value.trim(),
          display_name: $("nc-name").value.trim(),
          template: $("nc-template") ? $("nc-template").value : "schedule-c-cash",
          tax_year: parseInt($("nc-year").value, 10),
          filing_status: $("nc-status").value,
          industry: $("nc-industry").value.trim(),
          ein_last4: $("nc-ein").value.trim(),
        });
        closeModal("modal-new-client");
        $("form-new-client").reset();
        $("nc-year").value = "2026";
        await loadFirmOverview();
        await selectWorkspace(res.slug);
        showBanner("Created workspace '" + res.display_name + "' (" + res.slug + ").", "ok");
      } catch (err) {
        setInlineError("nc-error", err.message);
      }
    });

    // Period lock form
    $("form-period-lock").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!STATE.activeSlug) return;
      try {
        const res = await api("/api/smb/period-lock", {
          slug: STATE.activeSlug,
          event_type: $("lock-type").value,
          lock_through_date: $("lock-through").value,
          reason: $("lock-reason").value.trim(),
        });
        showBanner("Recorded " + res.event_type + " through " + res.lock_through_date + ".", "ok");
        await selectWorkspace(STATE.activeSlug);
        await loadFirmOverview();
      } catch (err) {
        showBanner("Period lock failed: " + err.message, "err");
      }
    });

    // Add bank account form toggle & submit
    $("btn-toggle-add-acct").addEventListener("click", () => {
      $("form-add-bank-account").classList.toggle("hidden");
    });
    $("btn-cancel-add-acct").addEventListener("click", () => {
      $("form-add-bank-account").classList.add("hidden");
    });
    $("form-add-bank-account").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!STATE.activeSlug) return;
      try {
        const openingCents = parseDollarsToCents($("ba-opening").value || "0") || 0;
        await api("/api/smb/bank-accounts", {
          slug: STATE.activeSlug,
          account_code: $("ba-code").value.trim(),
          account_name: $("ba-name").value.trim() || null,
          institution: $("ba-inst").value.trim(),
          last4: $("ba-last4").value.trim(),
          kind: $("ba-kind").value,
          sign_convention: $("ba-sign").value,
          opening_balance_cents: openingCents,
          opening_date: $("ba-opening-date").value || null,
        });
        $("form-add-bank-account").classList.add("hidden");
        showBanner("Added bank/card account " + $("ba-code").value.trim() + ".", "ok");
        await selectWorkspace(STATE.activeSlug);
      } catch (err) {
        showBanner("Add account failed: " + err.message, "err");
      }
    });

    // CSV Dropzone & Upload
    const dz = $("csv-dropzone");
    const fileInput = $("csv-file-input");
    dz.addEventListener("click", () => fileInput.click());
    dz.addEventListener("dragover", (e) => { e.preventDefault(); dz.classList.add("drag-over"); });
    dz.addEventListener("dragleave", () => dz.classList.remove("drag-over"));
    dz.addEventListener("drop", (e) => {
      e.preventDefault();
      dz.classList.remove("drag-over");
      if (e.dataTransfer.files && e.dataTransfer.files[0]) {
        STATE.selectedCsvFile = e.dataTransfer.files[0];
        $("csv-file-label").textContent = "Selected: " + STATE.selectedCsvFile.name + " (" + STATE.selectedCsvFile.size + " bytes)";
      }
    });
    fileInput.addEventListener("change", () => {
      if (fileInput.files && fileInput.files[0]) {
        STATE.selectedCsvFile = fileInput.files[0];
        $("csv-file-label").textContent = "Selected: " + STATE.selectedCsvFile.name + " (" + STATE.selectedCsvFile.size + " bytes)";
      }
    });

    $("form-import-csv").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!STATE.activeSlug) return;
      const banner = $("import-tieout-banner");
      banner.classList.add("hidden");
      try {
        if (!STATE.selectedCsvFile) throw new Error("Choose or drop a CSV or digital PDF file first.");
        const baId = $("csv-bank-account").value;
        if (!baId) throw new Error("Select a bank/card account first.");
        const fileName = STATE.selectedCsvFile.name || "statement.csv";
        const isPdf = fileName.toLowerCase().endsWith(".pdf") || STATE.selectedCsvFile.type === "application/pdf";
        const params = new URLSearchParams({
          slug: STATE.activeSlug,
          bank_account_id: baId,
          filename: fileName,
        });
        const oCents = parseDollarsToCents($("csv-opening").value);
        const cCents = parseDollarsToCents($("csv-closing").value);
        if (oCents != null) params.set("opening_cents", String(oCents));
        if (cCents != null) params.set("closing_cents", String(cCents));
        if ($("csv-start").value) params.set("period_start", $("csv-start").value);
        if ($("csv-end").value) params.set("period_end", $("csv-end").value);
        if (!isPdf && $("csv-preset") && $("csv-preset").value) {
          params.set("csv_preset", $("csv-preset").value);
        }

        const endpoint = isPdf ? "/api/smb/import-pdf?" : "/api/smb/import-csv?";
        const resp = await fetch(endpoint + params.toString(), {
          method: "POST",
          headers: {
            "X-LocalCPA-Token": SESSION_TOKEN,
            "Content-Type": isPdf ? "application/pdf" : "text/csv",
          },
          body: STATE.selectedCsvFile,
        });
        const res = await resp.json();
        if (!resp.ok) throw new Error(res.error || "HTTP " + resp.status);

        const tied = Boolean(res.reconciled_tie_out);
        const pairedCnt = res.transfer_pairing ? Number(res.transfer_pairing.paired_count || 0) : 0;
        const skippedUnsettled = Number(res.skipped_non_posted_rows || 0);
        const fmtTag = res.detected_format ? " · Format: " + res.detected_format : "";
        banner.className = "banner " + (tied ? "banner-ok" : "banner-warn") + " mt-10";
        banner.textContent =
          "Imported " + res.rows_inserted + " rows (skipped " + res.cross_batch_duplicates_skipped + " cross-batch dups" +
          (skippedUnsettled ? ", " + skippedUnsettled + " pending/failed/summary" : "") +
          ", " + res.within_batch_repeats + " repeat charges)" + fmtTag + " · Tie-Out: " +
          (tied ? "$0.00 TIED" : "Variance " + fmtCents(res.variance_cents)) +
          " · Continuity: " + res.continuity_status +
          (pairedCnt ? " · Paired Transfers: " + pairedCnt : "");
        banner.classList.remove("hidden");

        STATE.selectedCsvFile = null;
        fileInput.value = "";
        $("csv-file-label").textContent = "Drop statement CSV here or click to browse (max 25 MiB)";
        await selectWorkspace(STATE.activeSlug);
        await loadReviewTab();
      } catch (err) {
        banner.className = "banner banner-err mt-10";
        banner.textContent = "Import failed: " + err.message;
        banner.classList.remove("hidden");
      }
    });

    // Receipt Drop & Exact-Cent Matching (v0.4.0)
    const rcptDrop = $("receipt-dropzone");
    const rcptInput = $("receipt-file-input");
    const rcptLabel = $("receipt-file-label");
    if (rcptDrop && rcptInput) {
      rcptDrop.addEventListener("click", () => rcptInput.click());
      rcptDrop.addEventListener("dragover", (e) => { e.preventDefault(); rcptDrop.classList.add("drag-over"); });
      rcptDrop.addEventListener("dragleave", () => rcptDrop.classList.remove("drag-over"));
      rcptDrop.addEventListener("drop", (e) => {
        e.preventDefault();
        rcptDrop.classList.remove("drag-over");
        if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0]) {
          STATE.selectedReceiptFile = e.dataTransfer.files[0];
          if (rcptLabel) rcptLabel.textContent = "Selected: " + STATE.selectedReceiptFile.name;
        }
      });
      rcptInput.addEventListener("change", () => {
        if (rcptInput.files && rcptInput.files[0]) {
          STATE.selectedReceiptFile = rcptInput.files[0];
          if (rcptLabel) rcptLabel.textContent = "Selected: " + STATE.selectedReceiptFile.name;
        }
      });
    }

    async function loadReceiptsAndMatches() {
      if (!STATE.activeSlug) return;
      const box = $("receipt-matches-container");
      if (!box) return;
      try {
        const matchRes = await api("/api/smb/receipts/match?slug=" + encodeURIComponent(STATE.activeSlug) + "&window_days=7");
        const listRes = await api("/api/smb/receipts?slug=" + encodeURIComponent(STATE.activeSlug));
        const receipts = listRes.receipts || [];
        const matchesById = {};
        (matchRes.matches || []).forEach((m) => { matchesById[m.receipt_id] = m.candidates || []; });
        if (!receipts.length) {
          box.innerHTML = '<p class="hint">No receipts uploaded yet for this workspace.</p>';
          return;
        }
        let html = '<table class="data-table"><thead><tr><th>Receipt</th><th>Amount</th><th>Date</th><th>Status / Exact-Cent Matches (±7d)</th></tr></thead><tbody>';
        receipts.forEach((r) => {
          const amtTxt = r.amount_cents != null ? fmtCents(r.amount_cents) : "—";
          let statusHtml = "";
          if (r.bank_txn_id != null || r.entry_id != null) {
            statusHtml = '<span class="badge badge-ok">Attached</span>' +
              (r.bank_txn_id != null ? " Txn #" + esc(r.bank_txn_id) : "") +
              (r.entry_id != null ? " · JE #" + esc(r.entry_id) : "");
          } else {
            const cands = matchesById[r.receipt_id] || [];
            if (!cands.length) {
              statusHtml = '<span class="hint">Unmatched (no exact-cent ±7d candidate)</span>';
            } else {
              statusHtml = cands.slice(0, 3).map((c) =>
                '<div class="mt-4">' +
                  '<button type="button" class="btn btn-sec btn-xs" data-action="attach-receipt" data-receipt-id="' + esc(r.receipt_id) + '" data-txn-id="' + esc(c.bank_txn_id) + '">Attach</button> ' +
                  '<span>' + esc(c.txn_date) + ' · ' + esc(c.raw_description) + ' (' + fmtCents(c.signed_cents) + (c.days_apart != null ? ', ±' + c.days_apart + 'd' : '') + ')</span>' +
                '</div>'
              ).join("");
            }
          }
          const isImage = r.mime_type === "image/png" || r.mime_type === "image/jpeg";
          const ocrBtn = isImage
            ? ' <button type="button" class="btn btn-sec btn-xs" data-action="ocr-receipt" data-receipt-id="' + esc(r.receipt_id) + '">OCR (Local Vision)</button>'
            : "";
          html += '<tr><td>' + esc(r.filename) + ocrBtn + '</td><td class="num">' + amtTxt + '</td><td>' + esc(r.receipt_date || "—") + '</td><td>' + statusHtml + '</td></tr>';
        });
        html += "</tbody></table>";
        box.innerHTML = html;
      } catch (err) {
        box.innerHTML = '<p class="hint">Could not load receipts: ' + esc(err.message) + "</p>";
      }
    }

    if ($("btn-refresh-receipts")) {
      $("btn-refresh-receipts").addEventListener("click", loadReceiptsAndMatches);
    }

    if ($("receipt-matches-container")) {
      $("receipt-matches-container").addEventListener("click", async (e) => {
        const ocrBtn = e.target.closest('button[data-action="ocr-receipt"]');
        if (ocrBtn && STATE.activeSlug) {
          const banner = $("receipt-status-banner");
          if (banner) {
            banner.className = "banner banner-info mt-10";
            banner.textContent = "Running loopback-only Local Vision OCR on receipt #" + ocrBtn.dataset.receiptId + "...";
            banner.classList.remove("hidden");
          }
          try {
            const res = await api("/api/smb/receipts/ocr", {
              slug: STATE.activeSlug,
              receipt_id: parseInt(ocrBtn.dataset.receiptId, 10),
            });
            const ext = res.extracted || {};
            if (banner) {
              banner.className = "banner banner-ok mt-10";
              banner.textContent = "OCR (" + res.model + ") extracted: " + (ext.vendor_name || "Unknown vendor") + " · $" + (ext.total_amount || "—") + " · " + (ext.receipt_date || "no date") + ". Review matches below.";
              banner.classList.remove("hidden");
            }
            await loadReceiptsAndMatches();
          } catch (err) {
            if (banner) {
              banner.className = "banner banner-err mt-10";
              banner.textContent = "Local Vision OCR unavailable: " + err.message;
              banner.classList.remove("hidden");
            }
          }
          return;
        }
        const btn = e.target.closest('button[data-action="attach-receipt"]');
        if (!btn || !STATE.activeSlug) return;
        const banner = $("receipt-status-banner");
        try {
          await api("/api/smb/receipts/attach", {
            slug: STATE.activeSlug,
            receipt_id: parseInt(btn.dataset.receiptId, 10),
            bank_txn_id: parseInt(btn.dataset.txnId, 10),
          });
          if (banner) {
            banner.className = "banner banner-ok mt-10";
            banner.textContent = "Receipt #" + btn.dataset.receiptId + " attached to bank_txn #" + btn.dataset.txnId + ".";
            banner.classList.remove("hidden");
          }
          await loadReceiptsAndMatches();
        } catch (err) {
          if (banner) {
            banner.className = "banner banner-err mt-10";
            banner.textContent = "Attach failed: " + err.message;
            banner.classList.remove("hidden");
          }
        }
      });
    }

    if ($("form-upload-receipt")) {
      $("form-upload-receipt").addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!STATE.activeSlug) return;
        const banner = $("receipt-status-banner");
        if (banner) banner.classList.add("hidden");
        try {
          if (!STATE.selectedReceiptFile) throw new Error("Choose or drop a receipt file (PDF/PNG/JPG) first.");
          const fname = STATE.selectedReceiptFile.name || "receipt.pdf";
          const params = new URLSearchParams({ slug: STATE.activeSlug, filename: fname });
          const amtCents = parseDollarsToCents($("receipt-amount").value);
          if (amtCents != null) params.set("amount_cents", String(amtCents));
          if ($("receipt-date").value) params.set("receipt_date", $("receipt-date").value);
          if ($("receipt-vendor").value.trim()) params.set("vendor_hint", $("receipt-vendor").value.trim());
          if ($("receipt-txn-id").value.trim()) params.set("bank_txn_id", $("receipt-txn-id").value.trim());

          const ctype = STATE.selectedReceiptFile.type || "application/octet-stream";
          const resp = await fetch("/api/smb/receipts/upload?" + params.toString(), {
            method: "POST",
            headers: {
              "X-LocalCPA-Token": SESSION_TOKEN,
              "Content-Type": ctype,
            },
            body: STATE.selectedReceiptFile,
          });
          const res = await resp.json();
          if (!resp.ok) throw new Error(res.error || "HTTP " + resp.status);
          if (banner) {
            banner.className = "banner banner-ok mt-10";
            banner.textContent = "Uploaded receipt #" + res.receipt_id + " (" + fname + ")." +
              (res.bank_txn_id != null ? " Attached to Txn #" + res.bank_txn_id + "." : " Showing exact-cent ±7d match suggestions below.");
            banner.classList.remove("hidden");
          }
          STATE.selectedReceiptFile = null;
          if (rcptInput) rcptInput.value = "";
          if (rcptLabel) rcptLabel.textContent = "Drop receipt (PDF / PNG / JPG) here or click to browse (max 25 MiB)";
          await loadReceiptsAndMatches();
        } catch (err) {
          if (banner) {
            banner.className = "banner banner-err mt-10";
            banner.textContent = "Receipt upload failed: " + err.message;
            banner.classList.remove("hidden");
          }
        }
      });
    }

    // Review queue filters & actions
    $("queue-status-filter").addEventListener("change", loadReviewTab);
    $("queue-acct-filter").addEventListener("change", loadReviewTab);
    $("queue-search").addEventListener("input", renderReviewQueue);

    $("review-queue-container").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-action]");
      if (btn) {
        const act = btn.dataset.action;
        if (act === "toggle-routine") {
          STATE.routineCollapsed = !STATE.routineCollapsed;
          renderReviewQueue();
          return;
        }
        if (act === "bulk-approve-routine") {
          const bulkBtn = $("btn-bulk-accept");
          if (bulkBtn) bulkBtn.click();
          return;
        }
        if (btn.dataset.groupIdx != null) {
          const idx = parseInt(btn.dataset.groupIdx, 10);
          STATE.selectedGroupIdx = idx;
          const grp = STATE.visibleGroups[idx];
          if (act === "toggle-expand") {
            const k = grp.norm_payee + "|" + grp.status;
            if (STATE.expandedGroups.has(k)) STATE.expandedGroups.delete(k);
            else STATE.expandedGroups.add(k);
            renderReviewQueue();
          } else if (act === "approve-group") {
            approveGroup(grp);
          } else if (act === "rule-group") {
            openRuleModal(grp);
          } else if (act === "draw-group") {
            markGroupDraw(grp);
          } else if (act === "xfer-group") {
            markTransferForTxns(grp.transactions || []);
          } else if (act === "split-group") {
            if (grp.transactions && grp.transactions[0]) openSplitModal(grp.transactions[0]);
          } else if (act === "ask-group") {
            openAskModal(grp.bank_txn_ids, grp.norm_payee);
          }
          return;
        }
        if (btn.dataset.txnId != null) {
          const txn = findTxnById(btn.dataset.txnId);
          if (!txn) return;
          if (act === "split-txn") openSplitModal(txn);
          if (act === "xfer-txn") markTransferForTxns([txn]);
          if (act === "ask-txn") openAskModal([txn.bank_txn_id], "#" + txn.bank_txn_id);
          return;
        }
      }
      const row = e.target.closest("tr.group-row");
      if (row) {
        STATE.selectedGroupIdx = parseInt(row.dataset.groupIdx, 10);
        renderReviewQueue();
      }
    });

    const evPane = $("review-evidence-pane");
    if (evPane) {
      evPane.addEventListener("click", (e) => {
        const btn = e.target.closest("button[data-action='open-receipt-file']");
        if (!btn) return;
        openReceiptFile(btn.dataset.receiptId, btn.dataset.receiptFilename);
      });
    }

    $("btn-pair-transfers").addEventListener("click", async () => {
      if (!STATE.activeSlug) return;
      try {
        const res = await api("/api/smb/pair-transfers", { slug: STATE.activeSlug });
        showBanner("Transfer pairing complete: " + res.paired_count + " pair(s) matched.", "ok");
        await loadReviewTab();
      } catch (err) {
        setInlineError("queue-action-error", err.message);
      }
    });

    $("btn-bulk-accept").addEventListener("click", async () => {
      if (!STATE.activeSlug) return;
      setInlineError("queue-action-error", "");
      try {
        const baVal = $("queue-acct-filter").value;
        const res = await api("/api/smb/review/bulk-approve-safe", {
          slug: STATE.activeSlug,
          bank_account_id: baVal ? parseInt(baVal, 10) : null,
        });
        showBanner(
          "Bulk-approved " + res.approved_groups + " safe Rule/History group(s) (" + res.approved_txn_count + " txns). Skipped " + res.skipped_groups + " group(s) requiring human confirmation.",
          "ok"
        );
        await loadReviewTab();
      } catch (err) {
        setInlineError("queue-action-error", err.message);
      }
    });

    $("btn-run-classifier").addEventListener("click", async () => {
      if (!STATE.activeSlug) return;
      const btn = $("btn-run-classifier");
      const origLabel = btn.textContent;
      const modelName = $("classify-llm-model").value.trim() || "local model";
      const uncoveredCount = (STATE.visibleGroups || []).filter(
        (g) => g.status === "needs_review" && !g.suggested_account_code
      ).length || (STATE.visibleGroups || []).length;

      setInlineError("queue-action-error", "");
      btn.disabled = true;
      const t0 = Date.now();
      const updateClassifyTick = () => {
        const sec = ((Date.now() - t0) / 1000).toFixed(1);
        btn.textContent = "Classifying (" + sec + "s)...";
        showBanner(
          "Classifying uncovered payee groups locally with " + modelName +
          (uncoveredCount ? " (~" + uncoveredCount + " groups)" : "") +
          " · " + sec + "s elapsed...",
          "info"
        );
      };
      updateClassifyTick();
      const timerId = setInterval(updateClassifyTick, 200);

      try {
        const res = await api("/api/smb/classify", {
          slug: STATE.activeSlug,
          base_url: $("classify-llm-url").value.trim(),
          model: modelName,
          allow_private_lan: $("classify-allow-lan").checked,
        });
        const totalSec = ((Date.now() - t0) / 1000).toFixed(1);
        showBanner(
          "Local AI classified " + (res.groups_processed || 0) + " group(s) (" +
          (res.rows_updated || 0) + " rows, cache hits: " + (res.cache_hits || 0) +
          ") in " + totalSec + "s. Review each badge before approving.",
          "ok"
        );
        await loadReviewTab();
      } catch (err) {
        setInlineError("queue-action-error", "Local AI classifier failed: " + err.message);
      } finally {
        clearInterval(timerId);
        btn.disabled = false;
        btn.textContent = origLabel;
      }
    });

    $("btn-post-ready").addEventListener("click", async () => {
      if (!STATE.activeSlug) return;
      setInlineError("queue-action-error", "");
      try {
        const res = await api("/api/smb/post-ready", { slug: STATE.activeSlug });
        showBanner("Posted " + res.posted_entries + " hash-chained journal entries covering " + res.posted_txns + " bank line(s).", "ok");
        await selectWorkspace(STATE.activeSlug);
        await loadReviewTab();
      } catch (err) {
        setInlineError("queue-action-error", "Post failed: " + err.message);
      }
    });

    // Save Rule modal submit
    $("form-rule").addEventListener("submit", async (e) => {
      e.preventDefault();
      const grp = STATE.pendingRuleGroup;
      if (!grp) return;
      setInlineError("rule-error", "");
      try {
        await api("/api/smb/review/approve", {
          slug: STATE.activeSlug,
          bank_txn_ids: grp.bank_txn_ids,
          target_account_code: $("rule-account").value,
          create_rule: true,
          rule_scope: $("rule-scope").value,
          auto_approve_rule: $("rule-auto-approve").checked,
          rule_pattern: $("rule-pattern").value.trim(),
        });
        closeModal("modal-rule");
        showBanner("Approved " + grp.norm_payee + " and saved " + $("rule-scope").value + " rule.", "ok");
        await loadReviewTab();
      } catch (err) {
        setInlineError("rule-error", err.message);
      }
    });

    // Split modal events
    $("btn-add-split-row").addEventListener("click", () => {
      addSplitRow();
      updateSplitBalanceIndicator();
    });
    $("split-rows").addEventListener("input", updateSplitBalanceIndicator);
    $("split-rows").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-action='remove-split-row']");
      if (btn) {
        btn.closest(".split-line-row").remove();
        updateSplitBalanceIndicator();
      }
    });
    $("btn-save-split").addEventListener("click", async () => {
      const txn = STATE.pendingSplitTxn;
      if (!txn) return;
      setInlineError("split-error", "");
      try {
        const rows = Array.from(document.querySelectorAll("#split-rows .split-line-row"));
        const splits = rows.map((r) => ({
          account_code: r.querySelector(".split-acct").value,
          signed_cents: parseDollarsToCents(r.querySelector(".split-amt").value),
          memo: r.querySelector(".split-memo").value.trim(),
        }));
        await api("/api/smb/review/split", {
          slug: STATE.activeSlug,
          bank_txn_id: txn.bank_txn_id,
          splits,
        });
        closeModal("modal-split");
        showBanner("Saved split for bank txn #" + txn.bank_txn_id + ".", "ok");
        await loadReviewTab();
      } catch (err) {
        setInlineError("split-error", err.message);
      }
    });

    // Ask Client modal submit
    $("form-ask-client").addEventListener("submit", async (e) => {
      e.preventDefault();
      setInlineError("ask-error", "");
      try {
        await api("/api/smb/review/ask-client", {
          slug: STATE.activeSlug,
          bank_txn_ids: STATE.pendingAskTxnIds,
          question: $("ask-question-text").value.trim(),
        });
        closeModal("modal-ask-client");
        showBanner("Flagged " + STATE.pendingAskTxnIds.length + " transaction(s) for Ask Client.", "ok");
        await loadReviewTab();
      } catch (err) {
        setInlineError("ask-error", err.message);
      }
    });

    // Keyboard shortcuts on Review Queue
    document.addEventListener("keydown", (e) => {
      if (STATE.activeTab !== "review" || !STATE.activeSlug || anyModalOpen()) return;
      const tag = (document.activeElement && document.activeElement.tagName || "").toUpperCase();
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") {
        if (e.key === "Escape") document.activeElement.blur();
        return;
      }
      const grp = getSelectedGroup();
      if (e.key === "/") {
        e.preventDefault();
        $("active-account-picker").focus();
      } else if (e.key === "ArrowDown") {
        e.preventDefault();
        if (STATE.selectedGroupIdx < STATE.visibleGroups.length - 1) {
          STATE.selectedGroupIdx += 1;
          renderReviewQueue();
        }
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (STATE.selectedGroupIdx > 0) {
          STATE.selectedGroupIdx -= 1;
          renderReviewQueue();
        }
      } else if (e.key === "Enter" && grp) {
        e.preventDefault();
        approveGroup(grp);
      } else if (e.key === "r" && grp) {
        e.preventDefault();
        openRuleModal(grp);
      } else if (e.key === "d" && grp) {
        e.preventDefault();
        markGroupDraw(grp);
      } else if (e.key === "x" && grp) {
        e.preventDefault();
        markTransferForTxns(grp.transactions || []);
      } else if (e.key === "s" && grp && grp.transactions && grp.transactions[0]) {
        e.preventDefault();
        openSplitModal(grp.transactions[0]);
      } else if (e.key === "q" && grp) {
        e.preventDefault();
        openAskModal(grp.bank_txn_ids, grp.norm_payee);
      }
    });

    // Reconcile tab
    $("recon-batch").addEventListener("change", (e) => {
      const opt = e.target.selectedOptions[0];
      if (!opt || !opt.value) return;
      if (opt.dataset.ba) $("recon-account").value = opt.dataset.ba;
      if (opt.dataset.start) $("recon-start").value = opt.dataset.start;
      if (opt.dataset.end) $("recon-end").value = opt.dataset.end;
      if (opt.dataset.open !== "") $("recon-opening").value = (Number(opt.dataset.open) / 100).toFixed(2);
      if (opt.dataset.close !== "") $("recon-closing").value = (Number(opt.dataset.close) / 100).toFixed(2);
    });
    $("btn-recon-compute").addEventListener("click", () => runReconcileAction(false));
    $("btn-recon-finalize").addEventListener("click", () => runReconcileAction(true));
    if ($("btn-recon-draft")) {
      $("btn-recon-draft").addEventListener("click", async () => {
        if (!STATE.activeSlug) return;
        try {
          const baId = parseInt($("recon-account").value, 10);
          const openCents = parseDollarsToCents($("recon-opening").value);
          const closeCents = parseDollarsToCents($("recon-closing").value);
          const actor = ($("recon-actor-name") ? $("recon-actor-name").value.trim() : "") || "cpa";
          await api("/api/smb/reconcile/draft", {
            slug: STATE.activeSlug,
            bank_account_id: baId,
            period_start: $("recon-start").value,
            period_end: $("recon-end").value,
            opening_cents: openCents,
            closing_cents: closeCents,
            prepared_by: actor,
            note: $("recon-note").value.trim(),
          });
          showBanner("Draft reconciliation saved by preparer '" + actor + "'.", "ok");
          await loadReconcileTab();
        } catch (err) {
          showBanner("Draft reconciliation failed: " + err.message, "err");
        }
      });
    }
    if ($("btn-recon-signoff")) {
      $("btn-recon-signoff").addEventListener("click", async () => {
        if (!STATE.activeSlug) return;
        try {
          const baId = parseInt($("recon-account").value, 10);
          const reviewer = ($("recon-actor-name") ? $("recon-actor-name").value.trim() : "");
          if (!reviewer) throw new Error("Enter a Reviewer name distinct from the preparer.");
          await api("/api/smb/reconcile/signoff", {
            slug: STATE.activeSlug,
            bank_account_id: baId,
            period_start: $("recon-start").value,
            period_end: $("recon-end").value,
            reviewer,
            note: $("recon-note").value.trim(),
          });
          showBanner("Reviewer '" + reviewer + "' signed off draft reconciliation.", "ok");
          await loadReconcileTab();
        } catch (err) {
          showBanner("Reconciliation sign-off failed: " + err.message, "err");
        }
      });
    }
    if ($("btn-toggle-signoff-policy")) {
      $("btn-toggle-signoff-policy").addEventListener("click", async () => {
        if (!STATE.activeSlug) return;
        try {
          const cur = await api("/api/smb/policy?slug=" + encodeURIComponent(STATE.activeSlug));
          const nextVal = !cur.require_two_step_signoff;
          const updated = await api("/api/smb/policy", {
            slug: STATE.activeSlug,
            require_two_step_signoff: nextVal,
            actor: ($("review-actor-name") ? $("review-actor-name").value.trim() : "") || "cpa",
          });
          const badge = $("signoff-policy-badge");
          if (badge) {
            badge.textContent = updated.require_two_step_signoff
              ? "Two-Step Sign-Off Required"
              : "Solo CPA Mode (Disabled)";
            badge.className = updated.require_two_step_signoff ? "badge-warn" : "badge-sec";
          }
          showBanner(
            updated.require_two_step_signoff
              ? "Enabled Two-Step Sign-Off (Preparer → Reviewer)."
              : "Disabled Two-Step Sign-Off (Solo CPA Mode).",
            "ok"
          );
        } catch (err) {
          showBanner("Policy update failed: " + err.message, "err");
        }
      });
    }
    if ($("btn-review-signoff-ready")) {
      $("btn-review-signoff-ready").addEventListener("click", async () => {
        if (!STATE.activeSlug) return;
        try {
          const reviewer = ($("review-actor-name") ? $("review-actor-name").value.trim() : "");
          if (!reviewer) throw new Error("Enter a Reviewer name in the Actor / Reviewer field first.");
          const q = await api("/api/smb/review-queue?slug=" + encodeURIComponent(STATE.activeSlug) + "&status=ready");
          const ids = [];
          (q.groups || []).forEach((g) => (g.bank_txn_ids || []).forEach((id) => ids.push(id)));
          if (!ids.length) throw new Error("No 'ready' transactions awaiting reviewer sign-off.");
          const res = await api("/api/smb/review/signoff", {
            slug: STATE.activeSlug,
            bank_txn_ids: ids,
            reviewer,
          });
          showBanner("Reviewer '" + reviewer + "' signed off " + res.signed_off_count + " ready transaction(s).", "ok");
          await loadReviewQueue();
        } catch (err) {
          showBanner("Reviewer sign-off failed: " + err.message, "err");
        }
      });
    }
    $("btn-recon-refresh").addEventListener("click", loadReconcileTab);

    // Reports subtabs & GL drill-down
    $("report-subtabs").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-report]");
      if (!btn) return;
      STATE.activeReport = btn.dataset.report;
      document.querySelectorAll("#report-subtabs .subtab").forEach((b) => b.classList.toggle("active", b === btn));
      runActiveReport();
    });
    $("btn-run-report").addEventListener("click", runActiveReport);
    $("report-output-container").addEventListener("click", (e) => {
      const tr = e.target.closest("tr[data-drill-tax-line], tr[data-drill-acct]");
      if (!tr) return;
      openGlDrilldown({
        taxLine: tr.dataset.drillTaxLine || null,
        accountCode: tr.dataset.drillAcct || null,
      });
    });

    // Tax & 1099s tab
    $("tax-1099-year").addEventListener("change", () => { load1099Worksheet(); load1040Es(); });
    $("btn-refresh-1099").addEventListener("click", load1099Worksheet);
    $("btn-refresh-1040es").addEventListener("click", load1040Es);
    $("form-vendor").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!STATE.activeSlug) return;
      try {
        await api("/api/smb/vendors", {
          slug: STATE.activeSlug,
          name: $("v-name").value.trim(),
          tax_classification: $("v-class").value,
          w9_status: $("v-w9").value,
          tin_last4: $("v-tin").value.trim(),
          aliases: $("v-aliases").value.trim(),
          is_legal_or_medical: $("v-legal").checked,
        });
        $("form-vendor").reset();
        showBanner("Saved vendor record.", "ok");
        await loadTaxTab();
      } catch (err) {
        showBanner("Vendor save failed: " + err.message, "err");
      }
    });
    $("form-tax-profile").addEventListener("submit", async (e) => {
      e.preventDefault();
      if (!STATE.activeSlug) return;
      try {
        const ty = parseInt($("tax-1099-year").value || "2026", 10);
        await api("/api/smb/tax-profile", {
          slug: STATE.activeSlug,
          tax_year: ty,
          filing_status: $("tp-status").value,
          prior_year_tax_cents: parseDollarsToCents($("tp-prior-tax").value || "0") || 0,
          prior_year_agi_cents: parseDollarsToCents($("tp-prior-agi").value || "0") || 0,
          w2_wages_cents: parseDollarsToCents($("tp-w2").value || "0") || 0,
          is_sstb: $("tp-sstb").checked,
        });
        showBanner("Updated tax profile for TY" + ty + ".", "ok");
        await load1040Es();
      } catch (err) {
        showBanner("Tax profile update failed: " + err.message, "err");
      }
    });
    $("btn-build-packet").addEventListener("click", buildPacket);
    $("btn-download-packet").addEventListener("click", downloadPacket);
    $("btn-export-ask-md").addEventListener("click", async () => {
      if (!STATE.activeSlug) return;
      const d = await api("/api/smb/ask-client/export?slug=" + encodeURIComponent(STATE.activeSlug) + "&format=markdown");
      const pre = $("ask-export-out");
      pre.classList.remove("hidden");
      pre.textContent = d.content;
    });
    $("btn-export-ask-csv").addEventListener("click", async () => {
      if (!STATE.activeSlug) return;
      const d = await api("/api/smb/ask-client/export?slug=" + encodeURIComponent(STATE.activeSlug) + "&format=csv");
      const pre = $("ask-export-out");
      pre.classList.remove("hidden");
      pre.textContent = d.content;
    });

    // Ask (Read-Only) chat
    $("chat-clear").addEventListener("click", () => {
      STATE.chatHistory = [];
      $("chat-out").innerHTML = "";
    });
    $("chat-send").addEventListener("click", async () => {
      const msg = $("chat-input").value.trim();
      if (!msg) return;
      const sendBtn = $("chat-send");
      const origBtnLabel = sendBtn.textContent;
      const modelName = $("llm-model").value.trim() || "qwen3:8b";
      const out = $("chat-out");

      sendBtn.disabled = true;
      sendBtn.textContent = "Working...";

      out.innerHTML =
        '<div class="agent-progress" id="chat-progress-card">' +
          '<div class="agent-progress-head">' +
            '<div class="agent-progress-left">' +
              '<span class="spinner-ring" id="chat-spinner"></span>' +
              '<span id="chat-status-label">Connecting to local model (' + esc(modelName) + ")...</span>" +
            "</div>" +
            '<span class="agent-timer" id="chat-timer">0.0s</span>' +
          "</div>" +
          '<ul class="agent-steps" id="chat-step-list"></ul>' +
        "</div>" +
        '<div id="chat-live-reply"></div>';

      const statusEl = $("chat-status-label");
      const timerEl = $("chat-timer");
      const stepsEl = $("chat-step-list");
      const liveReplyEl = $("chat-live-reply");
      const progressCard = $("chat-progress-card");

      const t0 = Date.now();
      const timerId = setInterval(() => {
        if (timerEl) {
          timerEl.textContent = ((Date.now() - t0) / 1000).toFixed(1) + "s";
        }
      }, 100);

      function addStep(text, isDone) {
        if (!stepsEl) return null;
        const li = document.createElement("li");
        const icon = document.createElement("span");
        icon.className = isDone ? "step-ok" : "step-run";
        icon.textContent = isDone ? "✓" : "●";
        const span = document.createElement("span");
        span.textContent = text;
        li.appendChild(icon);
        li.appendChild(span);
        stepsEl.appendChild(li);
        return { li, icon, span };
      }

      const reqBody = {
        base_url: $("llm-url").value.trim(),
        model: modelName,
        message: msg,
        history: STATE.chatHistory,
        allow_ledger_writes: $("chat-allow-writes").checked,
        allow_private_lan: $("chat-allow-lan").checked,
        no_think: $("chat-no-think") ? $("chat-no-think").checked : true,
        slug: STATE.activeSlug || null,
      };

      let pendingToolStep = null;
      let turnRaw = "";
      let activeScope = STATE.activeSlug ? "SMB" : "INSTITUTIONAL";
      let finalResult = null;

      function renderFinalResult(res) {
        STATE.chatHistory.push({ role: "user", content: msg }, { role: "assistant", content: res.reply });
        const totalSec = ((Date.now() - t0) / 1000).toFixed(1);
        if (progressCard) progressCard.classList.add("done");
        const spin = $("chat-spinner");
        if (spin) {
          spin.className = "step-ok";
          spin.textContent = "✓";
        }
        if (statusEl) {
          const toolCount = (res.tool_trace || []).length;
          statusEl.textContent =
            "Completed locally in " + totalSec + "s" +
            (toolCount ? " · " + toolCount + " deterministic tool call(s) verified" : "");
        }
        if (timerEl) timerEl.textContent = totalSec + "s";

        let html = '<div class="hit"><div class="hit-meta">Assistant Reply' +
          (res.tool_scope ? " · " + esc(res.tool_scope.toUpperCase()) + " Mode" : "") +
          "</div>" + renderMarkdownSafe(res.reply) + "</div>";
        if (res.tool_trace && res.tool_trace.length) {
          const toolNames = res.tool_trace.map((t) => t.tool).join(", ");
          html += '<details class="reasoning-box"><summary>Verified Tool Calls (' +
            esc(res.tool_trace.length) + ": " + esc(toolNames) + ')</summary><pre class="code-out">' +
            esc(JSON.stringify(res.tool_trace, null, 2)) + "</pre></details>";
        }
        if (res.reasoning_trace && res.reasoning_trace.length) {
          html += '<details class="reasoning-box"><summary>Model Reasoning Trace (' + esc(res.reasoning_trace.length) + ')</summary><pre class="code-out">' +
            esc(res.reasoning_trace.join("\n---\n")) + "</pre></details>";
        }
        if (liveReplyEl) liveReplyEl.innerHTML = html;
      }

      try {
        const resp = await fetch("/api/chat/stream", {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-LocalCPA-Token": SESSION_TOKEN,
          },
          body: JSON.stringify(reqBody),
        });
        if (!resp.ok || !resp.body) {
          const errObj = await resp.json().catch(() => ({}));
          throw new Error(errObj.error || ("HTTP " + resp.status));
        }

        const reader = resp.body.getReader();
        const decoder = new TextDecoder();
        let buf = "";

        const handleEvent = (ev) => {
          if (!ev || !ev.event) return;
          if (ev.event === "start") {
            activeScope = String(ev.tool_scope || "smb").toUpperCase();
            addStep(
              "Connected to " + ev.model + " · " + ev.tool_count + " " +
              (ev.tool_scope === "smb" ? "read-only SMB" : "CPA") + " tools ready",
              true
            );
            if (statusEl) statusEl.textContent = "Routing question with " + ev.model + "...";
          } else if (ev.event === "llm_turn") {
            turnRaw = "";
            if (ev.turn > 1 && statusEl) {
              statusEl.textContent = "Drafting CPA summary with " + ev.model + "...";
            }
          } else if (ev.event === "thinking") {
            if (statusEl) {
              statusEl.textContent = "Model reasoning locally... (" + Number(ev.chars || 0).toLocaleString("en-US") + " chars)";
            }
          } else if (ev.event === "tool_start") {
            const argStr = ev.args && Object.keys(ev.args).length ? JSON.stringify(ev.args) : "{}";
            if (statusEl) statusEl.textContent = "Running deterministic tool " + ev.tool + "...";
            pendingToolStep = addStep("Running " + ev.tool + "(" + argStr + ")...", false);
          } else if (ev.event === "tool_done") {
            if (pendingToolStep) {
              pendingToolStep.icon.className = "step-ok";
              pendingToolStep.icon.textContent = "✓";
              pendingToolStep.span.textContent =
                "Verified " + ev.tool + " in " + ev.elapsed_ms + "ms";
              pendingToolStep = null;
            } else {
              addStep("Verified " + ev.tool + " in " + ev.elapsed_ms + "ms", true);
            }
            if (statusEl) statusEl.textContent = "Drafting CPA summary from verified tool output...";
          } else if (ev.event === "delta") {
            turnRaw += String(ev.text || "");
            let visible = turnRaw;
            const closeIdx = turnRaw.toLowerCase().indexOf("</think>");
            if (closeIdx !== -1) {
              visible = turnRaw.slice(closeIdx + 8).trimStart();
            } else if (turnRaw.trimStart().toLowerCase().startsWith("<think>")) {
              if (statusEl) {
                statusEl.textContent = "Model reasoning locally... (" + turnRaw.length.toLocaleString("en-US") + " chars)";
              }
              return;
            }
            if (visible && liveReplyEl) {
              if (statusEl) statusEl.textContent = "Streaming CPA reply...";
              liveReplyEl.innerHTML =
                '<div class="hit"><div class="hit-meta">Assistant Reply · ' +
                esc(activeScope) + " Mode · Streaming...</div>" +
                renderMarkdownSafe(visible) + "</div>";
            }
          } else if (ev.event === "done" && ev.result) {
            finalResult = ev.result;
            renderFinalResult(ev.result);
          } else if (ev.event === "error") {
            throw new Error(ev.error || "Local LLM stream failed");
          }
        };

        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
          let nl = buf.indexOf("\n");
          while (nl !== -1) {
            const line = buf.slice(0, nl).trim();
            buf = buf.slice(nl + 1);
            if (line) {
              handleEvent(JSON.parse(line));
            }
            nl = buf.indexOf("\n");
          }
        }
        if (buf.trim()) {
          handleEvent(JSON.parse(buf.trim()));
        }
        if (!finalResult) {
          throw new Error("Stream ended before final reply arrived.");
        }
      } catch (err) {
        if (progressCard) progressCard.remove();
        out.innerHTML = '<span class="badge-err">' + esc(err.message) + "</span>";
      } finally {
        clearInterval(timerId);
        sendBtn.disabled = false;
        sendBtn.textContent = origBtnLabel;
      }
    });

    // Institutional / Advanced subtabs
    $("adv-subtabs").addEventListener("click", (e) => {
      const btn = e.target.closest("button[data-adv]");
      if (!btn) return;
      STATE.activeAdv = btn.dataset.adv;
      document.querySelectorAll("#adv-subtabs .subtab").forEach((b) => b.classList.toggle("active", b === btn));
      document.querySelectorAll(".adv-panel").forEach((p) => p.classList.toggle("active", p.id === "adv-" + STATE.activeAdv));
      if (STATE.activeAdv === "ledger") refreshAdvLedger();
      if (STATE.activeAdv === "rag") loadRagStats();
    });

    // Calculators
    $("calc-op").addEventListener("change", () => {
      const t = STATE.calcMeta[$("calc-op").value];
      if (!t) return;
      $("calc-desc").textContent = t.description;
      $("calc-json").value = JSON.stringify(t.example || {}, null, 2);
    });
    $("calc-run").addEventListener("click", async () => {
      const op = $("calc-op").value;
      const st = $("calc-status");
      const out = $("calc-out");
      try {
        const params = JSON.parse($("calc-json").value);
        const res = await api("/api/calc/run", { op, params });
        if (res.je_check) {
          st.innerHTML = res.je_check.balanced
            ? '<span class="badge-ok">JE BALANCED (Dr == Cr)</span>'
            : '<span class="badge-err">JE OUT OF BALANCE</span>';
        } else if (res.balanced !== undefined) {
          st.innerHTML = res.balanced
            ? '<span class="badge-ok">BALANCED</span>'
            : '<span class="badge-err">UNBALANCED</span>';
        } else {
          st.innerHTML = '<span class="badge-ok">EXACT DECIMAL RESULT</span>';
        }
        out.textContent = JSON.stringify(res, null, 2);
      } catch (err) {
        st.innerHTML = '<span class="badge-err">ERROR</span>';
        out.textContent = err.message;
      }
    });

    // Manual / GASB Ledger
    $("btn-ledger-init-gasb").addEventListener("click", () => ledgerInit("gasb-municipal"));
    $("btn-ledger-init-comm").addEventListener("click", () => ledgerInit("commercial"));
    $("btn-ledger-init-schedc").addEventListener("click", () => ledgerInit("schedule-c-cash"));
    $("btn-ledger-refresh").addEventListener("click", refreshAdvLedger);
    $("ledger-post-btn").addEventListener("click", async () => {
      try {
        const body = JSON.parse($("post-json").value);
        await api("/api/ledger/post", body);
        await refreshAdvLedger();
      } catch (err) {
        $("ledger-status").innerHTML = '<span class="badge-err">Post rejected: ' + esc(err.message) + "</span>";
      }
    });
    $("btn-export-beancount").addEventListener("click", () => exportAdvLedger("beancount"));
    $("btn-export-csv").addEventListener("click", () => exportAdvLedger("csv"));
    $("btn-export-md").addEventListener("click", () => exportAdvLedger("markdown"));

    // Hybrid RAG Search
    $("rag-btn").addEventListener("click", async () => {
      const query = $("rag-q").value.trim();
      const domain = $("rag-dom").value;
      if (!query) return;
      try {
        const res = await api("/api/rag/search", { query, domain, top_k: 6 });
        const box = $("rag-results");
        if (!res.hits || !res.hits.length) {
          box.innerHTML = '<p class="hint">No matching passages found.</p>';
          return;
        }
        box.innerHTML = res.hits.map((h) =>
          '<div class="hit"><div class="hit-meta">' + esc(h.title) + " (p." + esc(h.page) + ") · " + esc(h.domain) +
          (h.citations ? " · cites: " + esc(h.citations) : "") + "</div><div>" + esc(h.content.slice(0, 900)) + "</div></div>"
        ).join("");
      } catch (err) {
        $("rag-results").innerHTML = '<span class="badge-err">' + esc(err.message) + "</span>";
      }
    });

    bindAgentEvents();
  }

  /* ==========================================================================
     v0.6 Agent-First 2-Pane Controller (Warm Paper & Bold Ink)
     ========================================================================== */
  let AGENT_REPORT = "schedule-c";
  let AGENT_VIEW_MODE = "agent";

  function setViewMode(mode) {
    AGENT_VIEW_MODE = mode === "classic" ? "classic" : "agent";
    const isAgent = AGENT_VIEW_MODE === "agent";
    $("agent-shell").classList.toggle("hidden", !isAgent);
    $("classic-nav").classList.toggle("hidden", isAgent);
    $("classic-main").classList.toggle("hidden", isAgent);
    $("btn-toggle-view-mode").textContent = isAgent ? "Classic View" : "Agent View";
    if (isAgent && STATE.activeSlug) {
      refreshAgentWorkspace();
    }
  }

  function plainGuardrailTitle(g) {
    if (g.has_prior_month_drift) {
      return "Coding Drift — Previously Posted to " + (g.prior_posted_account_code || "Another Account");
    }
    const flags = g.guardrail_flags || [];
    const joined = flags.join(" ").toLowerCase();
    if (joined.includes("de_minimis")) return "Over $2,500 — Capitalize as Equipment or Expense?";
    if (joined.includes("1099_k") || joined.includes("net_processor")) return "Card Processor Payout — Check Merchant Fees";
    if (joined.includes("transfer") || joined.includes("card_payment")) return "Matched Account Transfer / Card Payment";
    if (joined.includes("owner_draw") || joined.includes("commingled")) return "Looks Like Personal Spend (Owner Draw)";
    if (joined.includes("split")) return "Mixed Payee — Review or Split Before Posting";
    return "Needs a Quick Category Check";
  }

  async function refreshAgentReport() {
    if (!STATE.activeSlug) return;
    const canvas = $("ag-report-canvas");
    if (!canvas) return;
    const ty = $("ag-report-year").value || "2026";
    $("report-year").value = ty;
    $("report-start").value = ty + "-01-01";
    $("report-end").value = ty + "-12-31";
    $("tax-1099-year").value = ty === "2025" ? "2025" : "2026";

    canvas.innerHTML = '<p class="hint">Updating exact integer-cent report...</p>';
    try {
      if (AGENT_REPORT === "1099") {
        await load1099Worksheet();
        canvas.innerHTML = $("tax-1099-output").innerHTML;
      } else {
        STATE.activeReport = AGENT_REPORT;
        await runActiveReport();
        canvas.innerHTML = $("report-output-container").innerHTML;
      }
    } catch (err) {
      canvas.innerHTML = '<div class="banner banner-err">' + esc(err.message) + "</div>";
    }
  }

  function renderAgentDecisions(qData) {
    const list = $("ag-decision-list");
    if (!list) return;
    const counts = (qData && qData.counts_by_status) || {};
    const needs = counts.needs_review || 0;
    const ready = counts.ready || 0;
    $("ag-needs-pill").textContent = needs + " left";
    $("ag-needs-pill").className = "paper-pill " + (needs === 0 ? "ok" : "warn");
    $("ag-ready-count").textContent = String(ready);
    $("ag-step-2-sub").textContent = needs === 0 ? "All reviewed" : needs + " items left";
    $("ag-step-2").className = "agent-step " + (needs === 0 ? "done" : "active");

    const groups = (qData && qData.groups) || [];
    if (!groups.length) {
      list.innerHTML = '<div class="banner banner-ok">All caught up! No transactions waiting for review.</div>';
      return;
    }

    const acctNameMap = {};
    ((STATE.workspaceDetail && STATE.workspaceDetail.accounts) || []).forEach((a) => {
      acctNameMap[a.code] = a.name;
    });

    list.innerHTML = groups.slice(0, 8).map((g, idx) => {
      const txns = g.transactions || [];
      const amtStr = fmtCents(g.net_cents);
      const title = plainGuardrailTitle(g);
      const flagsJoined = (g.guardrail_flags || []).join(" ").toLowerCase();
      let suggested = g.suggested_account_code || "";
      let primaryBtn = '<button type="button" class="btn-pop" data-ag-act="approve">Approve</button>';

      if (g.has_de_minimis_flag || flagsJoined.includes("de_minimis")) {
        if (!suggested && acctNameMap["1500"]) suggested = "1500";
        primaryBtn = '<button type="button" class="btn-pop" data-ag-act="approve">Recommended: Capitalize (' + esc(suggested || "1500") + ")</button>";
      } else if (g.paired_count > 0 || flagsJoined.includes("transfer") || flagsJoined.includes("card_payment")) {
        primaryBtn = '<button type="button" class="btn-pop" data-ag-act="transfer">Recommended: Mark Transfer</button>';
      } else if (flagsJoined.includes("owner_draw") || flagsJoined.includes("commingled")) {
        primaryBtn = '<button type="button" class="btn-pop" data-ag-act="draw">Recommended: Owner Draw</button>';
      } else if (suggested) {
        const shortName = acctNameMap[suggested] ? (" · " + acctNameMap[suggested]) : "";
        primaryBtn = '<button type="button" class="btn-pop" data-ag-act="approve">Approve ' + esc(suggested + shortName) + "</button>";
      }

      const note = g.reason || g.guardrail_reason || (txns.length + " transaction" + (txns.length === 1 ? "" : "s") + " grouped under this payee.");
      return (
        '<div class="decision-card" data-ag-idx="' + idx + '">' +
          '<div class="decision-top">' +
            '<span class="decision-payee">' + esc(g.norm_payee || "(Unnamed Payee)") + "</span>" +
            '<span class="decision-amt">' + esc(amtStr) + "</span>" +
          "</div>" +
          '<div><span class="paper-pill warn">' + esc(title) + "</span></div>" +
          '<div class="decision-reason">' + esc(note) + "</div>" +
          '<div class="decision-controls">' +
            '<select class="ag-acct-select" aria-label="Category">' + accountOptionsHtml(suggested) + "</select>" +
            primaryBtn +
            (flagsJoined.includes("owner_draw") ? "" : '<button type="button" class="btn-pop-sec" data-ag-act="draw">Owner Draw</button>') +
            (flagsJoined.includes("transfer") || flagsJoined.includes("card_payment") ? "" : '<button type="button" class="btn-pop-sec" data-ag-act="transfer">Transfer</button>') +
            '<button type="button" class="btn-pop-sec" data-ag-act="ask">Ask Client</button>' +
          "</div>" +
        "</div>"
      );
    }).join("");
  }

  async function refreshAgentWorkspace() {
    if (!STATE.activeSlug || !STATE.workspaceDetail) return;
    const d = STATE.workspaceDetail;
    const w = d.workspace || {};
    const c = d.counts || {};
    const bas = d.bank_accounts || [];

    // Populate agent bank account dropdown
    const sel = $("ag-bank-account");
    if (sel) {
      sel.innerHTML = bas.length
        ? bas.map((b) => '<option value="' + esc(b.id) + '">' + esc(b.account_code + " · " + b.institution + (b.last4 ? " (••" + b.last4 + ")" : "")) + "</option>").join("")
        : '<option value="">No bank accounts configured</option>';
    }

    const ty = String(w.tax_year || 2026);
    $("ag-report-year").value = ty === "2025" ? "2025" : "2026";
    $("ag-report-heading").textContent = (w.display_name || STATE.activeSlug) + " — Live Reports";

    // Update 4-step progress strip
    const firmRow = STATE.workspaces.find((x) => x.slug === STATE.activeSlug) || {};
    const batches = (d.batches || []).length;
    const needs = firmRow.needs_review_count || 0;
    const unrec = firmRow.unreconciled_batches_count || 0;
    const w9Miss = firmRow.missing_w9_1099_count || 0;

    $("ag-step-1").className = "agent-step " + (batches > 0 ? "done" : "active");
    $("ag-step-1-sub").textContent = batches > 0 ? batches + " statements tied out" : "Drop CSV or PDF";
    // Auto-show import card only for brand-new workspaces with 0 statements
    const impCard = $("agent-import-card");
    if (impCard && batches === 0) impCard.classList.remove("hidden");
    $("ag-step-2").className = "agent-step " + (needs === 0 && batches > 0 ? "done" : (needs > 0 ? "active" : ""));
    $("ag-step-2-sub").textContent = needs === 0 ? "All reviewed" : needs + " items left";
    $("ag-step-3").className = "agent-step " + (unrec === 0 && batches > 0 ? "done" : "");
    $("ag-step-3-sub").textContent = unrec === 0 ? "Reconciled" : unrec + " batches open";
    $("ag-step-4").className = "agent-step " + (needs === 0 && unrec === 0 && batches > 0 ? "done" : "");
    $("ag-step-4-sub").textContent = w9Miss > 0 ? w9Miss + " W-9 missing" : "Ready to export";
    $("ag-w9-pill").textContent = w9Miss > 0 ? w9Miss + " Missing W-9" : "W-9s Complete";
    $("ag-w9-pill").className = "paper-pill " + (w9Miss > 0 ? "warn" : "ok");

    // Fetch needs_review queue for plain-English decision cards
    try {
      const qData = await api("/api/smb/review-queue?slug=" + encodeURIComponent(STATE.activeSlug) + "&status=needs_review");
      STATE.queueData = qData;
      renderAgentDecisions(qData);
    } catch (_err) {
      // Non-fatal
    }
    await refreshAgentReport();
  }

  function applyTheme(theme) {
    const isDark = theme === "dark";
    document.body.classList.toggle("theme-dark", isDark);
    const tbtn = $("btn-toggle-theme");
    if (tbtn) tbtn.textContent = isDark ? "Light Mode" : "Dark Mode";
    try {
      localStorage.setItem("local_cpa_theme", isDark ? "dark" : "light");
    } catch (_e) {
      // Ignore storage errors
    }
  }

  function bindAgentEvents() {
    let savedTheme = "light";
    try {
      savedTheme = localStorage.getItem("local_cpa_theme") || "light";
    } catch (_e) {
      savedTheme = "light";
    }
    applyTheme(savedTheme);
    const themeBtn = $("btn-toggle-theme");
    if (themeBtn) {
      themeBtn.addEventListener("click", () => {
        applyTheme(document.body.classList.contains("theme-dark") ? "light" : "dark");
      });
    }

    const toggleBtn = $("btn-toggle-view-mode");
    if (toggleBtn) {
      toggleBtn.addEventListener("click", () => {
        setViewMode(AGENT_VIEW_MODE === "agent" ? "classic" : "agent");
      });
    }
    const newClientBtn = $("agent-btn-new-client");
    if (newClientBtn) {
      newClientBtn.addEventListener("click", () => openModal("modal-new-client"));
    }
    const toggleImpBtn = $("ag-btn-toggle-import");
    const closeImpBtn = $("ag-btn-close-import");
    const impCardEl = $("agent-import-card");
    if (toggleImpBtn && impCardEl) {
      toggleImpBtn.addEventListener("click", () => impCardEl.classList.toggle("hidden"));
    }
    if (closeImpBtn && impCardEl) {
      closeImpBtn.addEventListener("click", () => impCardEl.classList.add("hidden"));
    }

    // Dropzone click & file selection
    const dz = $("ag-dropzone");
    const fi = $("ag-file-input");
    if (dz && fi) {
      dz.addEventListener("click", () => fi.click());
      fi.addEventListener("change", () => {
        const f = fi.files && fi.files[0];
        $("ag-file-label").textContent = f ? "Selected: " + f.name : "Click or drop a Chase, BofA, Amex, Wells Fargo CSV or PDF";
      });
    }

    // Agent CSV/PDF import submit
    const impForm = $("agent-import-form");
    if (impForm) {
      impForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        if (!STATE.activeSlug) return;
        const f = fi && fi.files && fi.files[0];
        const resBox = $("ag-import-result");
        if (!f) {
          resBox.className = "mt-10 banner banner-err";
          resBox.textContent = "Please choose a CSV or digital PDF statement file first.";
          return;
        }
        const baId = $("ag-bank-account").value;
        const opening = $("ag-opening").value.trim();
        const closing = $("ag-closing").value.trim();
        const isPdf = f.name.toLowerCase().endsWith(".pdf");
        const qs = new URLSearchParams({ slug: STATE.activeSlug, bank_account_id: baId, filename: f.name });
        const oCents = opening ? parseDollarsToCents(opening) : null;
        const cCents = closing ? parseDollarsToCents(closing) : null;
        if (oCents != null) qs.set("opening_cents", String(oCents));
        if (cCents != null) qs.set("closing_cents", String(cCents));

        resBox.className = "mt-10 banner banner-info";
        resBox.textContent = "Importing and verifying exact integer-cent tie-out...";
        try {
          const buf = await f.arrayBuffer();
          const resp = await fetch((isPdf ? "/api/smb/import-pdf?" : "/api/smb/import-csv?") + qs.toString(), {
            method: "POST",
            headers: {
              "X-LocalCPA-Token": SESSION_TOKEN,
              "Content-Type": isPdf ? "application/pdf" : "text/csv",
            },
            body: buf,
          });
          const data = await resp.json();
          if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
          const tied = data.reconciled_tie_out ? "$0.00 TIED" : ("Variance: " + fmtCents(data.variance_cents));
          resBox.className = "mt-10 banner " + (data.reconciled_tie_out ? "banner-ok" : "banner-warn");
          resBox.textContent = "Imported " + data.rows_inserted + " transactions · Tie-Out: " + tied + " · Continuity: " + (data.continuity_status || "ok");
          await selectWorkspace(STATE.activeSlug);
        } catch (err) {
          resBox.className = "mt-10 banner banner-err";
          resBox.textContent = err.message;
        }
      });
    }

    // Decision card 1-click actions
    const decList = $("ag-decision-list");
    if (decList) {
      decList.addEventListener("click", async (e) => {
        const btn = e.target.closest("button[data-ag-act]");
        if (!btn) return;
        const card = btn.closest(".decision-card");
        const idx = Number(card && card.dataset.agIdx);
        const groups = (STATE.queueData && STATE.queueData.groups) || [];
        const g = groups[idx];
        if (!g) return;
        const act = btn.dataset.agAct;
        const sel = card.querySelector(".ag-acct-select");
        const chosenAcct = sel ? sel.value : "";
        const tids = (g.transactions || []).map((t) => t.bank_txn_id);
        const banner = $("ag-decision-banner");
        try {
          if (act === "approve") {
            if (!chosenAcct) {
              banner.className = "banner banner-err mb-10";
              banner.textContent = "Pick a category from the dropdown first.";
              return;
            }
            await api("/api/smb/review/approve", {
              slug: STATE.activeSlug,
              bank_txn_ids: tids,
              target_account_code: chosenAcct,
              actor: currentReviewActor(),
            });
            banner.className = "banner banner-ok mb-10";
            banner.textContent = "Approved " + g.norm_payee + " (" + tids.length + " txn) — ready to post.";
          } else if (act === "draw") {
            await api("/api/smb/review/owner-draw", {
              slug: STATE.activeSlug,
              bank_txn_ids: tids,
              actor: currentReviewActor(),
            });
            banner.className = "banner banner-ok mb-10";
            banner.textContent = "Marked " + g.norm_payee + " as Owner Draw (0% tax impact).";
          } else if (act === "transfer") {
            for (const t of (g.transactions || [])) {
              if (t.status === "posted") continue;
              await api("/api/smb/review/transfer", {
                slug: STATE.activeSlug,
                bank_txn_id: t.bank_txn_id,
                paired_bank_txn_id: t.paired_bank_txn_id || null,
                actor: currentReviewActor(),
              });
            }
            banner.className = "banner banner-ok mb-10";
            banner.textContent = "Marked " + g.norm_payee + " as Account Transfer.";
          } else if (act === "ask") {
            openAskModal(tids, g.norm_payee);
            return;
          }
          await selectWorkspace(STATE.activeSlug);
        } catch (err) {
          banner.className = "banner banner-err mb-10";
          banner.textContent = err.message;
        }
      });
    }

    // Run Local AI Classifier button in Agent pane
    const aiClsBtn = $("ag-btn-ai-classify");
    if (aiClsBtn) {
      aiClsBtn.addEventListener("click", async () => {
        if (!STATE.activeSlug) return;
        const banner = $("ag-decision-banner");
        const orig = aiClsBtn.textContent;
        aiClsBtn.disabled = true;
        aiClsBtn.textContent = "Classifying...";
        banner.className = "banner banner-info mb-10";
        banner.textContent = "Running local AI classifier on uncovered payees (127.0.0.1)...";
        try {
          const res = await api("/api/smb/classify", {
            slug: STATE.activeSlug,
            base_url: ($("classify-llm-url").value || $("llm-url").value).trim(),
            model: ($("classify-llm-model").value || $("llm-model").value).trim(),
            allow_private_lan: $("classify-allow-lan").checked,
          });
          banner.className = "banner banner-ok mb-10";
          banner.textContent = "Local AI suggested categories for " + (res.groups_processed || 0) + " payee group(s) (" + (res.rows_updated || 0) + " rows) — review and approve below.";
          await selectWorkspace(STATE.activeSlug);
        } catch (err) {
          banner.className = "banner banner-err mb-10";
          banner.textContent = "Local AI classifier error: " + err.message;
        } finally {
          aiClsBtn.disabled = false;
          aiClsBtn.textContent = orig;
        }
      });
    }

    // Post Ready Entries button in Agent pane
    const postBtn = $("ag-btn-post-ready");
    if (postBtn) {
      postBtn.addEventListener("click", async () => {
        if (!STATE.activeSlug) return;
        const banner = $("ag-decision-banner");
        try {
          const res = await api("/api/smb/post-ready", { slug: STATE.activeSlug });
          banner.className = "banner banner-ok mb-10";
          banner.textContent = "Posted " + res.posted_entries + " hash-chained journal entries (" + res.posted_txns + " bank lines) to the ledger.";
          await selectWorkspace(STATE.activeSlug);
        } catch (err) {
          banner.className = "banner banner-err mb-10";
          banner.textContent = err.message;
        }
      });
    }

    // Build & Download Year-End Binder in Agent pane
    const buildBtn = $("ag-btn-build-packet");
    const dlBtn = $("ag-btn-download-packet");
    if (buildBtn) {
      buildBtn.addEventListener("click", async () => {
        if (!STATE.activeSlug) return;
        const ty = Number($("ag-report-year").value || "2026");
        const box = $("ag-packet-result");
        box.className = "mt-10 banner banner-info";
        box.textContent = "Building deterministic SHA-256 year-end binder...";
        try {
          const res = await api("/api/smb/packet", { slug: STATE.activeSlug, tax_year: ty });
          $("packet-year").value = String(ty);
          box.className = "mt-10 banner banner-ok";
          box.textContent = "Built " + res.file_count + " workpapers (" + res.byte_size + " bytes) · SHA-256: " + String(res.packet_sha256 || "").slice(0, 16);
          if (dlBtn) dlBtn.classList.remove("hidden");
        } catch (err) {
          box.className = "mt-10 banner banner-err";
          box.textContent = err.message;
        }
      });
    }
    if (dlBtn) {
      dlBtn.addEventListener("click", () => downloadPacket());
    }

    // Right-Pane Live Report Tabs
    const rTabs = $("ag-report-tabs");
    if (rTabs) {
      rTabs.addEventListener("click", async (e) => {
        const btn = e.target.closest("button[data-ag-report]");
        if (!btn) return;
        AGENT_REPORT = btn.dataset.agReport;
        rTabs.querySelectorAll("button[data-ag-report]").forEach((b) => b.classList.toggle("active", b === btn));
        await refreshAgentReport();
      });
    }
    if ($("ag-report-year")) {
      $("ag-report-year").addEventListener("change", refreshAgentReport);
    }
    if ($("ag-btn-refresh-report")) {
      $("ag-btn-refresh-report").addEventListener("click", refreshAgentReport);
    }
    const collapseRepBtn = $("ag-btn-collapse-reports");
    const expandRepBtn = $("ag-btn-expand-reports");
    const agGridEl = $("agent-grid");
    if (collapseRepBtn && expandRepBtn && agGridEl) {
      collapseRepBtn.addEventListener("click", () => {
        agGridEl.classList.add("reports-collapsed");
        expandRepBtn.classList.remove("hidden");
      });
      expandRepBtn.addEventListener("click", () => {
        agGridEl.classList.remove("reports-collapsed");
        expandRepBtn.classList.add("hidden");
      });
    }
    // Drill-down clicks inside Right-Pane report canvas
    const rCanvas = $("ag-report-canvas");
    if (rCanvas) {
      rCanvas.addEventListener("click", (e) => {
        const row = e.target.closest("tr[data-drill-account], tr[data-drill-line]");
        if (!row) return;
        openGlDrilldown({
          account_code: row.dataset.drillAccount || null,
          tax_line: row.dataset.drillLine || null,
          title: row.dataset.drillTitle || "General Ledger Drill-Down",
        });
      });
    }

    // Mini Read-Only Local AI Ask box in Left Feed
    const askForm = $("agent-ask-form");
    const askOut = $("ag-ask-output");
    async function runAgentAsk(question) {
      if (!question || !STATE.activeSlug) return;
      askOut.classList.remove("hidden");
      askOut.innerHTML = '<p class="hint">Asking local assistant on 127.0.0.1...</p>';
      try {
        const res = await api("/api/chat", {
          slug: STATE.activeSlug,
          message: question,
          base_url: $("llm-url").value.trim(),
          model: $("llm-model").value.trim(),
        });
        askOut.innerHTML = renderMarkdownSafe(res.reply || "(No response)");
      } catch (err) {
        askOut.innerHTML = '<div class="banner banner-warn">Local AI offline — start Ollama on 127.0.0.1 to enable Q&amp;A (' + esc(err.message) + ")</div>";
      }
    }
    if (askForm) {
      askForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const q = $("ag-ask-input").value.trim();
        if (!q) return;
        await runAgentAsk(q);
      });
    }
    document.querySelectorAll(".ag-chip").forEach((chip) => {
      chip.addEventListener("click", async () => {
        const q = chip.dataset.q || "";
        $("ag-ask-input").value = q;
        await runAgentAsk(q);
      });
    });
  }

  async function boot() {
    bindEvents();
    updateClientVisibility();
    await Promise.all([loadFirmOverview(), initCalcTab(), detectLlms()]);
    let savedSlug = "";
    try {
      savedSlug = sessionStorage.getItem("local_cpa_active_slug") || "";
    } catch (_e) {
      savedSlug = "";
    }
    if (savedSlug && STATE.workspaces.some((w) => w.slug === savedSlug)) {
      await selectWorkspace(savedSlug);
    } else if (STATE.workspaces.some((w) => w.slug === "apex-plumbing-demo")) {
      await selectWorkspace("apex-plumbing-demo");
    } else if (STATE.workspaces.length === 1) {
      await selectWorkspace(STATE.workspaces[0].slug);
    }
  }

  document.addEventListener("DOMContentLoaded", boot);
})();
