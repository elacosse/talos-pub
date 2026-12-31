(() => {
  "use strict";

  const RAW_EVENT_KINDS = new Set(["pi_raw_event", "pi_stdout"]);
  const ERROR_EVENT_KINDS = new Set(["error", "tool_rejected", "pi_timeout_output", "pi_decode_error", "stderr"]);

  const state = {
    tab: "overview",
    range: "24h",
    autoRefresh: true,
    timerId: null,
    selectedTraceId: null,
    selectedTraceDetail: null,
    showRawEvents: false,
    rawLoaded: false,
    traceRequest: 0,
    problemsOnly: false,
  };

  function el(tag, attrs = {}, children = []) {
    const node = document.createElement(tag);
    for (const [k, v] of Object.entries(attrs)) {
      if (k === "className") node.className = v;
      else if (k === "text") node.textContent = v;
      else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
      else if (v !== null && v !== undefined) node.setAttribute(k, String(v));
    }
    for (const child of children) {
      if (child === null || child === undefined) continue;
      node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    }
    return node;
  }

  function clear(node) {
    while (node.firstChild) node.removeChild(node.firstChild);
  }

  function statusBadge(status) {
    const s = status || "unknown";
    let cls = "badge-muted";
    if (s === "completed" || s === "healthy" || s === "ok") cls = "badge-ok";
    else if (s === "running") cls = "badge-run";
    else if (s === "conflict" || s === "blocked" || s === "step_limit") cls = "badge-warn";
    else if (s === "error" || s === "failed") cls = "badge-err";
    return el("span", { className: `badge ${cls}`, text: s });
  }

  function fmtPct(rate) {
    return `${(Number(rate || 0) * 100).toFixed(1)}%`;
  }

  function fmtNum(n) {
    return Number(n || 0).toLocaleString();
  }

  function setBanner(msg, isError = false) {
    const banner = document.getElementById("banner");
    if (!msg) {
      banner.classList.add("is-hidden");
      banner.classList.remove("is-error");
      banner.textContent = "";
      return;
    }
    banner.textContent = msg;
    banner.classList.remove("is-hidden");
    banner.classList.toggle("is-error", isError);
  }

  async function apiGet(path) {
    const resp = await fetch(path, { headers: { Accept: "application/json" } });
    const data = await resp.json().catch(() => ({ error: `HTTP ${resp.status}` }));
    if (!resp.ok) {
      throw new Error(data.error || `Request failed (${resp.status})`);
    }
    return data;
  }

  function makeTable(headers, rows, onRowClick = null) {
    if (!rows.length) {
      return el("div", { className: "empty-state", text: "No data in this window." });
    }
    const thead = el("thead", {}, [el("tr", {}, headers.map((h) => el("th", { text: h })))]);
    const tbody = el(
      "tbody",
      {},
      rows.map((row) => {
        const tr = el(
          "tr",
          {
            className: onRowClick ? "clickable" : "",
            onclick: onRowClick ? () => onRowClick(row.meta) : null,
          },
          row.cells.map((cell) => el("td", cell.attrs || {}, [cell.node ?? String(cell.text ?? "")]))
        );
        if (row.selected) tr.classList.add("is-selected");
        return tr;
      })
    );
    return el("table", {}, [thead, tbody]);
  }

  function renderTableSection(containerId, headers, rows, onRowClick = null) {
    const box = document.getElementById(containerId);
    clear(box);
    box.appendChild(makeTable(headers, rows, onRowClick));
  }

  function renderScopeFileChips(scope, channel, indexLabel, files) {
    return el("div", { className: "chip-row" }, [
      files.index_exists
        ? el("button", { type: "button", className: "chip", text: indexLabel, onclick: () => loadMemoryFile(scope, channel, null) })
        : null,
      ...files.topics.map((topic) =>
        el("button", { type: "button", className: "chip", text: topic, onclick: () => loadMemoryFile(scope, channel, topic) })
      ),
    ]);
  }

  function renderOverview(data) {
    const alertsBox = document.getElementById("alerts-banner");
    clear(alertsBox);
    const alerts = data.alerts || [];
    if (alerts.length) {
      alertsBox.classList.remove("is-hidden");
      for (const a of alerts) {
        alertsBox.appendChild(
          el("div", { className: `alert-item alert-${a.severity}` }, [
            el("span", { className: `badge badge-${a.severity === "page" ? "err" : "warn"}`, text: a.severity.toUpperCase() }),
            el("strong", { text: a.title }),
            el("span", { className: "mono muted", text: a.detail }),
          ])
        );
      }
    } else {
      alertsBox.classList.add("is-hidden");
    }
    const kpi = data.kpis;
    const kpiStrip = document.getElementById("kpi-strip");
    clear(kpiStrip);
    const cards = [
      ["Total Runs", fmtNum(kpi.total_runs), `${fmtNum(kpi.completed_runs)} completed`],
      ["Problem Rate", fmtPct(kpi.problem_rate), `${fmtNum(kpi.problem_runs)} non-OK runs`],
      ["Avg Latency", `${kpi.avg_duration_seconds.toFixed(2)}s`, "Excludes running turns"],
      ["Running Now", fmtNum(kpi.active_running), kpi.stale_running ? `${kpi.stale_running} stale` : "0 stale"],
      ["Total Tokens", fmtNum(kpi.tokens.total_tokens), `In ${fmtNum(kpi.tokens.input_tokens)} / Out ${fmtNum(kpi.tokens.output_tokens)}`],
    ];
    for (const [label, value, sub] of cards) {
      kpiStrip.appendChild(
        el("div", { className: "kpi-card" }, [
          el("div", { className: "kpi-label", text: label }),
          el("div", { className: "kpi-value", text: value }),
          el("div", { className: "kpi-sub", text: sub }),
        ])
      );
    }

    renderTableSection(
      "error-groups",
      ["Status", "Channel", "Error Pattern", "Count", "Last Seen"],
      data.error_groups.map((g) => ({
        meta: g,
        cells: [
          { node: statusBadge(g.status) },
          { text: g.channel, attrs: { className: "mono" } },
          { text: g.error_summary, attrs: { className: "truncate", title: g.error_summary } },
          { text: fmtNum(g.count), attrs: { className: "mono" } },
          { text: g.last_seen, attrs: { className: "mono" } },
        ],
      })),
      (g) => openTraceFromAnywhere(g.sample_trace_id)
    );

    const frBox = document.getElementById("friction-signals");
    clear(frBox);
    const f = data.friction;
    const badges = el("div", { className: "chip-row" }, [
      el("span", { className: `badge ${f.tool_rejected_count ? "badge-err" : "badge-muted"}`, text: `tool_rejected: ${f.tool_rejected_count}` }),
      el("span", { className: `badge ${f.timeout_count ? "badge-err" : "badge-muted"}`, text: `timeouts: ${f.timeout_count}` }),
      el("span", { className: `badge ${f.step_limit_count ? "badge-warn" : "badge-muted"}`, text: `step_limit: ${f.step_limit_count}` }),
      el("span", { className: `badge ${f.blocked_count ? "badge-warn" : "badge-muted"}`, text: `blocked: ${f.blocked_count}` }),
      el("span", { className: `badge ${f.conflict_count ? "badge-warn" : "badge-muted"}`, text: `conflict: ${f.conflict_count}` }),
    ]);
    frBox.appendChild(badges);
    if (f.rejected_tools.length) {
      frBox.appendChild(el("h3", { className: "sub-heading", text: "Rejected Tools (Capability / Permission Gaps)" }));
      frBox.appendChild(
        el(
          "div",
          { className: "chip-row" },
          f.rejected_tools.map((rt) =>
            el("button", {
              type: "button",
              className: "chip",
              text: `${rt.tool_name} (${rt.count})`,
              onclick: () => openTracesWithFilter({ problemsOnly: true, q: rt.tool_name }),
            })
          )
        )
      );
    } else {
      frBox.appendChild(el("div", { className: "empty-state", text: "No rejected tool calls in this window." }));
    }

    renderTableSection(
      "tools-table",
      ["Tool", "Calls", "Errors", "Err Rate", "Avg ms", "Max ms"],
      data.tools.map((t) => ({
        meta: t,
        cells: [
          { text: t.tool_name, attrs: { className: "mono" } },
          { text: fmtNum(t.calls), attrs: { className: "mono" } },
          { text: fmtNum(t.errors), attrs: { className: "mono" } },
          { text: fmtPct(t.error_rate), attrs: { className: "mono" } },
          { text: t.avg_duration_ms !== null ? `${t.avg_duration_ms}` : "—", attrs: { className: "mono" } },
          { text: t.max_duration_ms !== null ? `${t.max_duration_ms}` : "—", attrs: { className: "mono" } },
        ],
      })),
      (t) => openTracesWithFilter({ q: t.tool_name })
    );

    renderTableSection(
      "backends-table",
      ["Backend", "Model", "Runs", "Problems", "Avg s", "Tokens"],
      data.backends.map((b) => ({
        meta: b,
        cells: [
          { text: b.backend, attrs: { className: "mono" } },
          { text: b.model, attrs: { className: "mono truncate", title: b.model } },
          { text: fmtNum(b.runs), attrs: { className: "mono" } },
          { text: `${b.problems} (${fmtPct(b.problem_rate)})`, attrs: { className: "mono" } },
          { text: `${b.avg_duration_seconds.toFixed(2)}s`, attrs: { className: "mono" } },
          { text: fmtNum(b.total_tokens), attrs: { className: "mono" } },
        ],
      })),
      (b) => openTracesWithFilter({ backend: b.backend })
    );

    renderTableSection(
      "channels-table",
      ["Channel", "Runs", "Problems", "Avg s", "Epoch / Msgs"],
      data.channels.map((c) => ({
        meta: c,
        cells: [
          { text: c.channel, attrs: { className: "mono" } },
          { text: fmtNum(c.runs), attrs: { className: "mono" } },
          { text: `${c.problems} (${fmtPct(c.problem_rate)})`, attrs: { className: "mono" } },
          { text: `${c.avg_duration_seconds.toFixed(2)}s`, attrs: { className: "mono" } },
          { text: c.epoch !== null ? `e${c.epoch} (${c.active_epoch_messages})` : "—", attrs: { className: "mono" } },
        ],
      })),
      (c) => openTracesWithFilter({ channel: c.channel })
    );

    renderTableSection(
      "kinds-table",
      ["Kind", "Runs", "Problems", "Avg s"],
      data.kinds.map((k) => ({
        meta: k,
        cells: [
          { text: k.kind, attrs: { className: "mono" } },
          { text: fmtNum(k.runs), attrs: { className: "mono" } },
          { text: `${k.problems} (${fmtPct(k.problem_rate)})`, attrs: { className: "mono" } },
          { text: `${k.avg_duration_seconds.toFixed(2)}s`, attrs: { className: "mono" } },
        ],
      })),
      (k) => openTracesWithFilter({ kind: k.kind })
    );

    renderTableSection(
      "poll-status",
      ["Integration", "State", "Last Success", "Error"],
      data.poll_status.map((p) => ({
        meta: p,
        cells: [
          { text: p.integration, attrs: { className: "mono" } },
          { node: statusBadge(p.state) },
          { text: p.last_success || "—", attrs: { className: "mono" } },
          { text: p.error_category || "—", attrs: { className: "mono" } },
        ],
      }))
    );

    const sysRows = [];
    const healthStale = alerts.some((a) => a.code === "health_stale");
    if (data.health_ingestion) {
      const hi = data.health_ingestion;
      const healthState = healthStale ? "error" : (hi.total_batches > 0 ? "healthy" : "ok");
      sysRows.push({
        meta: hi,
        cells: [
          { text: "health_batches", attrs: { className: "mono" } },
          { node: statusBadge(healthState) },
          { text: `${fmtNum(hi.batches_in_range)} in range / ${fmtNum(hi.total_batches)} total (${hi.metrics_count} metrics)`, attrs: { className: "mono" } },
          { text: hi.latest_imported_at || "—", attrs: { className: "mono" } },
        ],
      });
    }
    if (data.inference) {
      const inf = data.inference;
      const infDetail = inf.state === "ok"
        ? `${inf.model || "ok"} (${inf.latency_ms} ms)`
        : (inf.error || "unreachable");
      sysRows.push({
        meta: inf,
        cells: [
          { text: "inference", attrs: { className: "mono" } },
          { node: statusBadge(inf.state === "ok" ? "healthy" : "error") },
          { text: infDetail, attrs: { className: "mono truncate", title: infDetail } },
          { text: inf.warming ? "warming" : "ready", attrs: { className: "mono" } },
        ],
      });
    }
    renderTableSection("system-health", ["Subsystem", "State", "Summary", "Latest / Note"], sysRows);

    renderTableSection(
      "paper-jobs-table",
      ["Stage", "Channel", "Identity", "Lease"],
      (data.paper_jobs || []).map((j) => ({
        meta: j,
        cells: [
          { node: statusBadge(j.stage) },
          { text: j.channel, attrs: { className: "mono" } },
          { text: j.identity, attrs: { className: "mono truncate", title: j.identity } },
          { text: j.lease_owner || "—", attrs: { className: "mono" } },
        ],
      }))
    );

    const rpBox = document.getElementById("recent-problems");
    clear(rpBox);
    rpBox.appendChild(
      makeTable(
        ["Trace", "Channel", "Kind", "Status", "Duration", "Error"],
        data.recent_problems.map((t) => ({
          meta: t,
          cells: [
            { text: t.trace_id, attrs: { className: "mono" } },
            { text: t.channel, attrs: { className: "mono" } },
            { text: t.kind, attrs: { className: "mono" } },
            { node: statusBadge(t.status) },
            { text: `${Number(t.duration_seconds).toFixed(2)}s`, attrs: { className: "mono" } },
            { text: t.error_summary || "—", attrs: { className: "truncate", title: t.error_summary } },
          ],
        })),
        (t) => openTraceFromAnywhere(t.trace_id)
      )
    );
  }

  function populateSelect(selectId, label, values) {
    const sel = document.getElementById(selectId);
    const current = sel.value;
    clear(sel);
    sel.appendChild(el("option", { value: "", text: label }));
    for (const v of values) {
      sel.appendChild(el("option", { value: v, text: v }));
    }
    if (values.includes(current)) sel.value = current;
  }

  function fmtTime(iso) {
    if (!iso || typeof iso !== "string") return "—";
    const m = iso.match(/^(\d{4})-(\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})/);
    return m ? `${m[2]} ${m[3]}` : iso;
  }

  function renderTraces(data) {
    populateSelect("filter-channel", "All channels", data.filters.channels);
    populateSelect("filter-kind", "All kinds", data.filters.kinds);
    populateSelect("filter-status", "All statuses", data.filters.statuses);
    populateSelect("filter-backend", "All backends", data.filters.backends);
    document.getElementById("traces-count").textContent = `${data.traces.length} shown`;

    const listBox = document.getElementById("traces-list");
    clear(listBox);
    listBox.appendChild(
      makeTable(
        ["Time", "Channel", "Kind", "Status", "Dur", "Signals"],
        data.traces.map((t) => {
          const sigs = [];
          if (t.tool_error_count) sigs.push(`tool_err:${t.tool_error_count}`);
          if (t.tool_rejected_count) sigs.push(`rejected:${t.tool_rejected_count}`);
          if (t.error_summary) sigs.push(t.error_summary.slice(0, 40));
          return {
            meta: t,
            selected: t.trace_id === state.selectedTraceId,
            cells: [
              { text: fmtTime(t.created_at), attrs: { className: "mono", title: t.created_at || "" } },
              { text: t.channel, attrs: { className: "mono" } },
              { text: t.kind, attrs: { className: "mono" } },
              { node: statusBadge(t.status) },
              { text: `${Number(t.duration_seconds).toFixed(2)}s`, attrs: { className: "mono" } },
              { text: sigs.join(" · ") || "—", attrs: { className: "mono truncate", title: sigs.join(" · ") } },
            ],
          };
        }),
        (t) => loadTraceDetail(t.trace_id)
      )
    );
  }

  function formatEventBody(kind, payload) {
    if (payload === null || payload === undefined) return "(empty)";
    if (typeof payload === "string") return payload;
    if ((kind === "user_prompt" || kind === "final_reply" || kind === "stderr" || kind === "error") && typeof payload.text === "string") {
      return payload.text;
    }
    if (kind === "calendar_confirmation" || kind === "calendar_approval" || kind === "google_mcp_approval") {
      const parts = [
        payload.service ? `service: ${payload.service}` : null,
        payload.decision ? `decision: ${payload.decision}` : null,
        payload.selected_choice ? `choice: ${payload.selected_choice}` : null,
        payload.tool_name ? `tool: ${payload.tool_name} (${payload.approval_id || "—"})` : null,
        payload.action_type ? `action: ${payload.action_type} (${payload.action_id || "—"})` : null,
        payload.outcome ? `outcome: ${payload.outcome}` : null,
        payload.origin_trace_id ? `origin_trace_id: ${payload.origin_trace_id}` : null,
        payload.summary ? `summary: ${payload.summary}` : null,
      ].filter(Boolean);
      return parts.join("\n");
    }
    return JSON.stringify(payload, null, 2);
  }

  function buildMarkdownSummary(detail) {
    const tr = detail.trace;
    const lines = [
      `## Talos Trace \`${tr.trace_id}\``,
      `- **Channel:** \`${tr.channel}\` | **Kind:** \`${tr.kind}\` | **Backend:** \`${tr.backend}/${tr.model}\``,
      `- **Status:** \`${tr.status}\` | **Duration:** ${Number(tr.duration_seconds).toFixed(2)}s | **Created:** ${tr.created_at}`,
      `- **Tokens:** total=${detail.tokens.total_tokens} (in=${detail.tokens.input_tokens}, out=${detail.tokens.output_tokens})`,
    ];
    if (tr.error_summary) lines.push(`- **Error:** ${tr.error_summary}`);
    const errTools = detail.tool_logs.filter((t) => t.is_error);
    if (errTools.length) {
      lines.push("", "### Failing Tools");
      for (const tl of errTools) {
        lines.push(`- \`${tl.tool_name}\` (${tl.duration_ms ?? "?"}ms): ${tl.result_preview}`);
      }
    }
    const errEvents = detail.events.filter((e) => ERROR_EVENT_KINDS.has(e.kind));
    if (errEvents.length) {
      lines.push("", "### Error / Friction Events");
      for (const ev of errEvents.slice(0, 10)) {
        lines.push(`- **[${ev.seq}] \`${ev.kind}\`**: ${formatEventBody(ev.kind, ev.payload).slice(0, 300)}`);
      }
    }
    return lines.join("\n");
  }

  function renderTraceDetail(detail) {
    state.selectedTraceDetail = detail;
    const box = document.getElementById("trace-detail");
    clear(box);
    box.classList.remove("empty-state");
    const tr = detail.trace;
    document.getElementById("trace-detail-title").textContent = `Trace ${tr.trace_id}`;

    const rawCount = detail.raw_event_count;
    const hasErrorStep =
      detail.events.some((e) => ERROR_EVENT_KINDS.has(e.kind)) || detail.tool_logs.some((t) => t.is_error);

    document.getElementById("jump-error-btn").classList.toggle("is-hidden", !hasErrorStep);
    document.getElementById("copy-md-btn").classList.remove("is-hidden");
    const rawBtn = document.getElementById("raw-events-btn");
    rawBtn.classList.toggle("is-hidden", rawCount === 0);
    rawBtn.textContent = state.showRawEvents ? `Hide raw (${rawCount})` : `Show raw (${rawCount})`;
    rawBtn.setAttribute("aria-pressed", String(state.showRawEvents));
    document.getElementById("close-detail-btn").classList.remove("is-hidden");

    const header = el("div", { className: "chip-row" }, [
      statusBadge(tr.status),
      el("span", { className: "badge badge-muted", text: `${tr.channel} · ${tr.kind}` }),
      el("span", { className: "badge badge-muted", text: `${tr.backend}/${tr.model}` }),
      el("span", { className: "badge badge-muted", text: `${Number(tr.duration_seconds).toFixed(2)}s` }),
      el("span", { className: "badge badge-muted", text: `tokens: ${fmtNum(detail.tokens.total_tokens)}` }),
    ]);
    box.appendChild(header);
    if (tr.error_summary) {
      box.appendChild(el("div", { className: "banner is-error", text: tr.error_summary }));
    }

    const wf = el("div", { className: "waterfall" });
    let firstErrNode = null;
    for (const ev of detail.events) {
      if (!state.showRawEvents && RAW_EVENT_KINDS.has(ev.kind)) continue;
      const isErr = ERROR_EVENT_KINDS.has(ev.kind);
      const cls = isErr ? "step-card is-error" : ev.kind === "final_reply" ? "step-card is-ok" : "step-card";
      const card = el("div", { className: cls }, [
        el("div", { className: "step-head" }, [
          el("span", { className: "mono", text: `[${ev.seq}] ${ev.kind}` }),
          el("span", { className: "hint mono", text: ev.created_at }),
        ]),
        el("pre", { className: "step-body", text: formatEventBody(ev.kind, ev.payload) }),
      ]);
      if ((ev.kind === "calendar_confirmation" || ev.kind === "calendar_approval" || ev.kind === "google_mcp_approval") && ev.payload && typeof ev.payload.origin_trace_id === "string" && ev.payload.origin_trace_id) {
        const originId = ev.payload.origin_trace_id;
        card.appendChild(
          el("div", { className: "chip-row" }, [
            el("button", {
              type: "button",
              className: "btn btn-sm",
              text: `Open origin trace ${originId}`,
              onclick: () => openTraceFromAnywhere(originId),
            }),
          ])
        );
      }
      if (isErr && !firstErrNode) firstErrNode = card;
      wf.appendChild(card);
    }

    if (detail.tool_logs.length) {
      wf.appendChild(el("h3", { className: "sub-heading", text: `Tool Logs (${detail.tool_logs.length})` }));
      for (const tl of detail.tool_logs) {
        const card = el("div", { className: tl.is_error ? "step-card is-error" : "step-card is-ok" }, [
          el("div", { className: "step-head" }, [
            el("span", { className: "mono", text: `${tl.tool_name} ${tl.duration_ms !== null ? `(${tl.duration_ms}ms)` : ""}` }),
            statusBadge(tl.is_error ? "error" : "ok"),
          ]),
          el("pre", { className: "step-body", text: `args: ${tl.args_json}\nresult: ${tl.result_preview}` }),
        ]);
        if (tl.is_error && !firstErrNode) firstErrNode = card;
        wf.appendChild(card);
      }
    }

    if (detail.model_calls.length) {
      wf.appendChild(el("h3", { className: "sub-heading", text: `Model Calls (${detail.model_calls.length})` }));
      for (const mc of detail.model_calls) {
        wf.appendChild(
          el("div", { className: mc.status === "ok" ? "step-card" : "step-card is-warn" }, [
            el("div", { className: "step-head" }, [
              el("span", { className: "mono", text: `${mc.purpose} · ${mc.backend}/${mc.model} (${Number(mc.duration_seconds).toFixed(2)}s)` }),
              statusBadge(mc.status),
            ]),
            el("pre", { className: "step-body", text: mc.response_text || JSON.stringify(mc.request, null, 2) }),
          ])
        );
      }
    }
    box.appendChild(wf);
    document.getElementById("jump-error-btn").onclick = () => {
      if (firstErrNode) firstErrNode.scrollIntoView({ behavior: "smooth", block: "center" });
    };
  }

  function renderBudgetBar(files) {
    if (!files || !files.index_exists) {
      return el("div", { className: "hint", text: "Index file not created yet." });
    }
    const maxPct = Math.max(files.line_pct, files.char_pct);
    const fillCls = maxPct >= 95 ? "budget-fill is-err" : maxPct >= 75 ? "budget-fill is-warn" : "budget-fill";
    const fill = el("div", { className: fillCls });
    fill.style.width = `${Math.min(100, maxPct)}%`;
    return el("div", {}, [
      el("div", { className: "hint mono", text: `${files.lines}/${files.max_lines} lines (${files.line_pct}%) · ${files.chars}/${files.max_chars} chars (${files.char_pct}%)` }),
      el("div", { className: "budget-bar" }, [fill]),
    ]);
  }

  function renderMemory(data) {
    const notice = document.getElementById("memory-fs-notice");
    if (!data.filesystem_available) {
      notice.textContent = "Memory directory not configured or unavailable on disk — showing SQLite dream state and traces only.";
      notice.classList.remove("is-hidden");
    } else {
      notice.classList.add("is-hidden");
    }

    document.getElementById("global-budget-hint").textContent =
      `Budget: ${data.budgets.global_max_lines} lines / ${data.budgets.global_max_chars} chars`;
    document.getElementById("channel-budget-hint").textContent =
      `Budget: ${data.budgets.channel_max_lines} lines / ${data.budgets.channel_max_chars} chars`;

    const gBox = document.getElementById("memory-global");
    clear(gBox);
    const g = data.global;
    const gCard = el("div", { className: "scope-card" }, [
      el("div", { className: "scope-top" }, [
        el("strong", { className: "mono", text: "global" }),
        el("div", { className: "chip-row" }, [
          g.pending_update ? el("span", { className: "badge badge-warn", text: "pending update" }) : null,
          statusBadge(g.last_status || "never"),
        ]),
      ]),
      el("div", { className: "hint mono", text: `Last dream: ${g.last_dream_at || "never"}` }),
      g.last_error ? el("div", { className: "banner is-error", text: g.last_error }) : null,
      data.filesystem_available ? renderBudgetBar(g.files) : null,
    ]);
    if (data.filesystem_available && g.files) {
      gCard.appendChild(renderScopeFileChips("global", null, "global.md", g.files));
    }
    gBox.appendChild(gCard);

    const chBox = document.getElementById("memory-channels");
    clear(chBox);
    if (!data.channels.length) {
      chBox.appendChild(el("div", { className: "empty-state", text: "No channels discovered yet." }));
    } else {
      for (const ch of data.channels) {
        const card = el("div", { className: "scope-card" }, [
          el("div", { className: "scope-top" }, [
            el("strong", { className: "mono", text: ch.channel }),
            statusBadge(ch.last_status || "never"),
          ]),
          el("div", { className: "chip-row" }, [
            ch.undreamed_messages !== null
              ? el("span", { className: `badge ${ch.undreamed_messages > 0 ? "badge-warn" : "badge-muted"}`, text: `backlog: ${ch.undreamed_messages}` })
              : null,
            ch.epoch !== null
              ? el("span", { className: "badge badge-muted", text: `epoch ${ch.epoch} (${ch.active_epoch_messages} msgs)` })
              : null,
          ]),
          el("div", { className: "hint mono", text: `Last dream: ${ch.last_dream_at || "never"}` }),
          ch.last_error ? el("div", { className: "banner is-error", text: ch.last_error }) : null,
          data.filesystem_available ? renderBudgetBar(ch.files) : null,
        ]);
        if (data.filesystem_available && ch.files) {
          card.appendChild(renderScopeFileChips("channel", ch.channel, `${ch.channel}.md`, ch.files));
        }
        chBox.appendChild(card);
      }
    }

    renderTableSection(
      "memory-dreams",
      ["Time", "Scope", "Status", "Dur"],
      data.recent_dream_traces.map((d) => ({
        meta: d,
        cells: [
          { text: d.created_at, attrs: { className: "mono" } },
          { text: d.channel, attrs: { className: "mono" } },
          { node: statusBadge(d.status) },
          { text: `${Number(d.duration_seconds).toFixed(2)}s`, attrs: { className: "mono" } },
        ],
      })),
      (d) => openTraceFromAnywhere(d.trace_id)
    );

    renderTableSection(
      "memory-tools",
      ["Time", "Channel", "Tool", "Status"],
      data.recent_memory_tools.map((m) => ({
        meta: m,
        cells: [
          { text: m.created_at, attrs: { className: "mono" } },
          { text: m.channel, attrs: { className: "mono" } },
          { text: m.tool_name, attrs: { className: "mono" } },
          { node: statusBadge(m.is_error ? "error" : "ok") },
        ],
      })),
      (m) => (m.trace_id ? openTraceFromAnywhere(m.trace_id) : null)
    );
  }

  async function loadMemoryFile(scope, channel, topic) {
    const params = new URLSearchParams({ scope });
    if (channel) params.set("channel", channel);
    if (topic) params.set("topic", topic);
    const title = document.getElementById("memory-file-title");
    const meta = document.getElementById("memory-file-meta");
    const body = document.getElementById("memory-file-body");
    try {
      const data = await apiGet(`/api/memory/file?${params.toString()}`);
      title.textContent = data.rel_path;
      meta.textContent = `${data.lines} lines · ${data.chars} chars${data.truncated ? " · TRUNCATED" : ""}`;
      clear(body);
      body.classList.remove("empty-state");
      body.appendChild(el("pre", { className: "markdown-view", text: data.content }));
    } catch (err) {
      setBanner(err.message, true);
    }
  }

  async function loadTraceDetail(traceId) {
    const request = ++state.traceRequest;
    state.selectedTraceId = traceId;
    state.selectedTraceDetail = null;
    state.showRawEvents = false;
    state.rawLoaded = false;
    document.getElementById("raw-events-btn").classList.add("is-hidden");
    document.getElementById("raw-events-btn").disabled = false;
    document.getElementById("copy-md-btn").classList.add("is-hidden");
    document.getElementById("jump-error-btn").classList.add("is-hidden");
    document.getElementById("trace-detail").textContent = "Loading trace…";
    try {
      const detail = await apiGet(`/api/traces/${encodeURIComponent(traceId)}?include_raw=false`);
      if (request !== state.traceRequest) return;
      renderTraceDetail(detail);
      setBanner("");
    } catch (err) {
      if (request === state.traceRequest) {
        closeTraceDetail();
        setBanner(err.message, true);
      }
    }
  }

  function openTraceFromAnywhere(traceId) {
    switchTab("traces");
    loadTraceDetail(traceId);
  }

  function openTracesWithFilter(opts = {}) {
    state.problemsOnly = Boolean(opts.problemsOnly);
    document.getElementById("problems-only-btn").setAttribute("aria-pressed", String(state.problemsOnly));
    document.getElementById("filter-channel").value = opts.channel || "";
    document.getElementById("filter-kind").value = opts.kind || "";
    document.getElementById("filter-status").value = opts.status || "";
    document.getElementById("filter-backend").value = opts.backend || "";
    document.getElementById("filter-q").value = opts.q || "";
    switchTab("traces");
  }

  async function refreshCurrentView() {
    try {
      if (state.tab === "overview") {
        const data = await apiGet(`/api/overview?range=${encodeURIComponent(state.range)}`);
        renderOverview(data);
      } else if (state.tab === "traces") {
        const params = new URLSearchParams({ range: state.range });
        const ch = document.getElementById("filter-channel").value;
        const kind = document.getElementById("filter-kind").value;
        const status = document.getElementById("filter-status").value;
        const backend = document.getElementById("filter-backend").value;
        const q = document.getElementById("filter-q").value.trim();
        if (ch) params.set("channel", ch);
        if (kind) params.set("kind", kind);
        if (status) params.set("status", status);
        if (backend) params.set("backend", backend);
        if (state.problemsOnly) params.set("problems_only", "true");
        if (q) params.set("q", q);
        const data = await apiGet(`/api/traces?${params.toString()}`);
        renderTraces(data);
      } else if (state.tab === "memory") {
        const data = await apiGet("/api/memory");
        renderMemory(data);
      }
      setBanner("");
    } catch (err) {
      setBanner(err.message, true);
    }
  }

  function switchTab(tabName) {
    state.tab = tabName;
    for (const btn of document.querySelectorAll(".tab")) {
      const active = btn.dataset.tab === tabName;
      btn.classList.toggle("is-active", active);
      btn.setAttribute("aria-selected", String(active));
    }
    for (const sec of document.querySelectorAll(".view")) {
      sec.classList.toggle("is-hidden", sec.id !== `view-${tabName}`);
    }
    refreshCurrentView();
  }

  function resetTimer() {
    if (state.timerId) clearInterval(state.timerId);
    state.timerId = null;
    if (state.autoRefresh) {
      state.timerId = setInterval(() => {
        if (state.tab === "traces" && state.selectedTraceId) return;
        refreshCurrentView();
      }, 5000);
    }
  }

  document.querySelectorAll(".tab").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.getElementById("range-select").addEventListener("change", (ev) => {
    state.range = ev.target.value;
    refreshCurrentView();
  });

  document.getElementById("refresh-btn").addEventListener("click", () => refreshCurrentView());

  document.getElementById("auto-refresh-btn").addEventListener("click", (ev) => {
    state.autoRefresh = !state.autoRefresh;
    ev.target.setAttribute("aria-pressed", String(state.autoRefresh));
    ev.target.textContent = state.autoRefresh ? "Auto: 5s" : "Auto: Off";
    resetTimer();
  });

  document.getElementById("open-problems-btn").addEventListener("click", () => {
    openTracesWithFilter({ problemsOnly: true });
  });

  document.getElementById("problems-only-btn").addEventListener("click", (ev) => {
    state.problemsOnly = !state.problemsOnly;
    ev.target.setAttribute("aria-pressed", String(state.problemsOnly));
    refreshCurrentView();
  });

  document.getElementById("trace-filters").addEventListener("submit", (ev) => {
    ev.preventDefault();
    refreshCurrentView();
  });

  document.getElementById("raw-events-btn").addEventListener("click", async (ev) => {
    const detail = state.selectedTraceDetail;
    if (!detail) return;
    if (state.rawLoaded) {
      state.showRawEvents = !state.showRawEvents;
      renderTraceDetail(detail);
      return;
    }
    const request = state.traceRequest;
    const button = ev.currentTarget;
    button.disabled = true;
    button.textContent = "Loading raw events…";
    try {
      const raw = await apiGet(`/api/traces/${encodeURIComponent(state.selectedTraceId)}/raw-events`);
      if (request !== state.traceRequest) return;
      detail.events.push(...raw.events);
      detail.events.sort((a, b) => a.seq - b.seq || a.id - b.id);
      state.rawLoaded = true;
      state.showRawEvents = true;
      renderTraceDetail(detail);
      setBanner("");
    } catch (err) {
      if (request === state.traceRequest) {
        renderTraceDetail(detail);
        setBanner(err.message, true);
      }
    } finally {
      if (request === state.traceRequest) button.disabled = false;
    }
  });

  document.getElementById("copy-md-btn").addEventListener("click", async () => {
    if (!state.selectedTraceDetail) return;
    const md = buildMarkdownSummary(state.selectedTraceDetail);
    try {
      await navigator.clipboard.writeText(md);
      setBanner("Copied Markdown trace summary to clipboard.");
    } catch {
      setBanner("Clipboard unavailable in this browser context.", true);
    }
  });

  function closeTraceDetail() {
    state.traceRequest++;
    state.selectedTraceId = null;
    state.selectedTraceDetail = null;
    document.getElementById("trace-detail-title").textContent = "Trace Waterfall";
    const detailBox = document.getElementById("trace-detail");
    detailBox.classList.add("empty-state");
    detailBox.textContent = "Select a trace from the list to inspect its execution waterfall.";
    document.getElementById("jump-error-btn").classList.add("is-hidden");
    document.getElementById("copy-md-btn").classList.add("is-hidden");
    document.getElementById("raw-events-btn").classList.add("is-hidden");
    document.getElementById("close-detail-btn").classList.add("is-hidden");
  }

  document.getElementById("close-detail-btn").addEventListener("click", closeTraceDetail);

  resetTimer();
  refreshCurrentView();
})();
