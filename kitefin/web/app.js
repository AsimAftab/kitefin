(() => {
  const SCHEMA_TEMPLATES = {
    clear: "",
    placements: JSON.stringify(
      {
        type: "object",
        properties: {
          placements: {
            type: "array",
            items: {
              type: "object",
              properties: {
                branch: { type: "string" },
                "2023": { type: "number", nullable: true },
                "2024": { type: "number", nullable: true },
                "2025": { type: "number", nullable: true },
                "2026": { type: "number", nullable: true },
              },
              required: ["branch"],
            },
          },
        },
        required: ["placements"],
      },
      null,
      2
    ),
    products: JSON.stringify(
      {
        type: "object",
        properties: {
          books: {
            type: "array",
            items: {
              type: "object",
              properties: {
                title: { type: "string" },
                price: { type: "number", nullable: true },
                url: { type: "string" },
              },
              required: ["title"],
            },
          },
        },
        required: ["books"],
      },
      null,
      2
    ),
    scholarships: JSON.stringify(
      {
        type: "object",
        properties: {
          scholarships: {
            type: "array",
            items: {
              type: "object",
              properties: {
                title: { type: "string" },
                source_url: { type: "string", nullable: true },
                deadline: { type: "string", nullable: true },
                fully_funded: { type: "boolean", nullable: true },
              },
              required: ["title"],
            },
          },
        },
        required: ["scholarships"],
      },
      null,
      2
    ),
  };

  const PRESETS = {
    bmsit: {
      url: "https://bmsit.ac.in/placement-new.php",
      goal: "Extract branch-wise placement percentages for 2023, 2024, 2025, and 2026",
      paginate: false,
      scroll: false,
      follow: false,
      maxPages: 1,
      schema: SCHEMA_TEMPLATES.placements,
    },
    books: {
      url: "https://books.toscrape.com/",
      goal: "Extract all books with title, price, and url across 3 pages",
      paginate: true,
      scroll: false,
      follow: false,
      maxPages: 3,
      schema: SCHEMA_TEMPLATES.products,
    },
    quotes: {
      url: "https://quotes.toscrape.com/js/",
      goal: "Extract all JS-rendered quotes and authors across 3 pages",
      paginate: true,
      scroll: false,
      follow: false,
      maxPages: 3,
      schema: JSON.stringify(
        {
          type: "object",
          properties: {
            quotes: {
              type: "array",
              items: {
                type: "object",
                properties: {
                  text: { type: "string" },
                  author: { type: "string", nullable: true },
                },
                required: ["text"],
              },
            },
          },
          required: ["quotes"],
        },
        null,
        2
      ),
    },
    wiki: {
      url: "https://en.wikipedia.org/wiki/Python_(programming_language)",
      goal: "Extract infobox details, headings, and summary tables for Python",
      paginate: false,
      scroll: false,
      follow: false,
      maxPages: 1,
      schema: "",
    },
  };

  const state = {
    browserProfile: "lite",
    activeRunId: null,
    isRunning: false,
    abortController: null,
    timerHandle: null,
    startedAtMs: 0,
    lastResult: null,
    steps: [],
    videoUrl: null,
    showingVideo: false,
    activeTab: "table",
  };

  const $ = (id) => document.getElementById(id);

  // Initialize default placement schema
  $("schema-input").value = SCHEMA_TEMPLATES.placements;
  updateSchemaBadge();

  // AUTH BOOTSTRAP
  async function bootstrap() {
    try {
      const resp = await fetch("/auth/me", { credentials: "include" });
      const data = await resp.json();
      $("engine-badge-text").textContent = `Playwright · ${
        data.llm_configured ? data.llm_provider : "Schema-Heuristic"
      }`;
      if (data.auth_required && !data.authenticated) {
        $("auth-screen").classList.remove("hidden");
        $("app-shell").classList.add("hidden");
        return;
      }
      $("auth-screen").classList.add("hidden");
      $("app-shell").classList.remove("hidden");
      $("user-badge").textContent = data.username || "local";
      if (data.auth_required) {
        $("logout-btn").classList.remove("hidden");
      }
      await loadRecentRuns();
    } catch (err) {
      showLoginError("Unable to reach Kitefin server.");
      $("auth-screen").classList.remove("hidden");
    }
  }

  function showLoginError(msg) {
    const el = $("login-error");
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  $("login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    $("login-error").classList.add("hidden");
    $("login-submit").disabled = true;
    try {
      const resp = await fetch("/auth/login", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          username: $("login-username").value.trim(),
          password: $("login-password").value,
        }),
      });
      if (!resp.ok) {
        const err = await resp.json().catch(() => ({}));
        showLoginError(err.detail || "Invalid credentials");
        return;
      }
      $("login-password").value = "";
      await bootstrap();
    } finally {
      $("login-submit").disabled = false;
    }
  });

  $("logout-btn").addEventListener("click", async () => {
    await fetch("/auth/logout", { method: "POST", credentials: "include" });
    await bootstrap();
  });

  // PROFILE SEGMENTED CONTROL
  document.querySelectorAll(".seg-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".seg-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.browserProfile = btn.dataset.profile;
    });
  });

  // PRESETS
  document.querySelectorAll(".preset-chip").forEach((btn) => {
    btn.addEventListener("click", () => {
      const preset = PRESETS[btn.dataset.preset];
      if (!preset) return;
      $("url-input").value = preset.url;
      $("goal-input").value = preset.goal;
      $("opt-paginate").checked = preset.paginate;
      $("opt-scroll").checked = preset.scroll;
      $("opt-follow").checked = preset.follow;
      $("opt-max-pages").value = preset.maxPages;
      $("schema-input").value = preset.schema;
      updateSchemaBadge();
    });
  });

  document.querySelectorAll("[data-schema]").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("schema-input").value = SCHEMA_TEMPLATES[btn.dataset.schema] ?? "";
      updateSchemaBadge();
    });
  });

  $("schema-input").addEventListener("input", updateSchemaBadge);

  function updateSchemaBadge() {
    const raw = $("schema-input").value.trim();
    const badge = $("schema-status-badge");
    if (!raw) {
      badge.textContent = "Freeform";
      return;
    }
    try {
      JSON.parse(raw);
      badge.textContent = "Valid JSON";
    } catch {
      badge.textContent = "Invalid JSON";
    }
  }

  // OUTPUT TABS
  document.querySelectorAll(".tab-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      state.activeTab = btn.dataset.tab;
      $("output-table-view").classList.toggle("hidden", state.activeTab !== "table");
      $("output-json-view").classList.toggle("hidden", state.activeTab !== "json");
    });
  });

  // VIDEO TOGGLE
  $("toggle-video-btn").addEventListener("click", () => {
    if (!state.videoUrl) return;
    state.showingVideo = !state.showingVideo;
    if (state.showingVideo) {
      $("viewport-frame").classList.add("hidden");
      $("viewport-video").src = state.videoUrl;
      $("viewport-video").classList.remove("hidden");
      $("toggle-video-btn").textContent = "Show Frames";
    } else {
      $("viewport-video").pause();
      $("viewport-video").classList.add("hidden");
      $("viewport-frame").classList.remove("hidden");
      $("toggle-video-btn").textContent = "Watch Video";
    }
  });

  // LAUNCH LIVE SSE AGENT RUN
  $("run-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    if (state.isRunning) return;
    $("run-error").classList.add("hidden");

    let outputSchema = null;
    const rawSchema = $("schema-input").value.trim();
    if (rawSchema) {
      try {
        outputSchema = JSON.parse(rawSchema);
      } catch (err) {
        showRunError("Invalid output_schema JSON: " + err.message);
        return;
      }
    }

    const payload = {
      url: $("url-input").value.trim(),
      goal: $("goal-input").value.trim(),
      output_schema: outputSchema,
      browser_profile: state.browserProfile,
      agent_config: {
        max_steps: Math.max(1, Number($("opt-max-steps").value) || 10),
        max_pages: Math.max(1, Number($("opt-max-pages").value) || 5),
        crawl_depth: Math.max(0, Number($("opt-crawl-depth").value) || 1),
        paginate: $("opt-paginate").checked,
        infinite_scroll: $("opt-scroll").checked,
        follow_links: $("opt-follow").checked,
        respect_robots_txt: $("opt-robots").checked,
        use_sitemap: $("opt-sitemap").checked,
        min_delay_seconds: Math.max(0, Number($("opt-delay").value) || 0),
        jitter_seconds: Number($("opt-delay").value) > 0 ? 0.25 : 0,
      },
      capture_config: {
        screenshots: true,
        html: true,
        snapshots: false,
        recording: $("opt-video").checked,
      },
    };

    startRunUI(payload.url);

    const controller = new AbortController();
    state.abortController = controller;

    try {
      const response = await fetch("/v1/automation/run-sse", {
        method: "POST",
        credentials: "include",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: controller.signal,
      });

      if (response.status === 401) {
        stopRunUI("FAILED");
        await bootstrap();
        return;
      }
      if (!response.ok) {
        const err = await response.json().catch(() => ({}));
        showRunError(err.detail || `Request failed with HTTP ${response.status}`);
        stopRunUI("FAILED");
        return;
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split("\n");
        buffer = lines.pop() || "";

        for (const line of lines) {
          if (!line.startsWith("data: ")) continue;
          try {
            const event = JSON.parse(line.slice(6));
            handleStreamEvent(event);
          } catch {
            // ignore malformed heartbeat chunk
          }
        }
      }
    } catch (err) {
      if (err.name !== "AbortError") {
        showRunError(err.message || "Stream disconnected");
        stopRunUI("FAILED");
      }
    } finally {
      if (state.isRunning) {
        stopRunUI("COMPLETED");
      }
      await loadRecentRuns();
    }
  });

  $("cancel-btn").addEventListener("click", async () => {
    if (state.activeRunId) {
      await fetch(`/v1/runs/${state.activeRunId}/cancel`, {
        method: "POST",
        credentials: "include",
      }).catch(() => {});
    }
    if (state.abortController) {
      state.abortController.abort();
    }
    appendTimelineCard({
      type: "CANCELLED",
      purpose: "Cancellation requested by operator",
      url: $("viewport-url").textContent,
    });
    stopRunUI("CANCELLED");
  });

  function startRunUI(targetUrl) {
    state.isRunning = true;
    state.activeRunId = null;
    state.lastResult = null;
    state.steps = [];
    state.videoUrl = null;
    state.showingVideo = false;
    state.startedAtMs = performance.now();

    $("launch-btn").disabled = true;
    $("cancel-btn").classList.remove("hidden");
    $("toggle-video-btn").classList.add("hidden");
    $("viewport-video").classList.add("hidden");
    $("viewport-url").textContent = targetUrl;
    $("viewport-empty").classList.add("hidden");
    $("viewport-scanner").classList.remove("hidden");
    $("viewport-live-caption").textContent = "Launching Playwright Chromium...";
    $("filmstrip").innerHTML = "";
    $("filmstrip").classList.add("hidden");
    $("timeline-feed").innerHTML = "";
    $("output-table-view").innerHTML = '<div class="empty-muted">Waiting for agent completion...</div>';
    $("output-json-view").textContent = "";
    setOutputButtonsEnabled(false);
    setStatusPill("RUNNING");
    $("step-counter").textContent = "0 steps";

    clearInterval(state.timerHandle);
    state.timerHandle = setInterval(() => {
      const secs = (performance.now() - state.startedAtMs) / 1000;
      $("elapsed-counter").textContent = `${secs.toFixed(1)}s`;
    }, 100);
  }

  function stopRunUI(finalStatus) {
    state.isRunning = false;
    clearInterval(state.timerHandle);
    $("launch-btn").disabled = false;
    $("cancel-btn").classList.add("hidden");
    $("viewport-scanner").classList.add("hidden");
    setStatusPill(finalStatus);
  }

  function handleStreamEvent(ev) {
    if (ev.run_id && !state.activeRunId) {
      state.activeRunId = ev.run_id;
    }
    if (ev.url) {
      $("viewport-url").textContent = ev.url;
    }
    if (ev.type === "HEARTBEAT") return;

    if (ev.type === "STARTED") {
      $("viewport-live-caption").textContent = "Browser session started...";
      appendTimelineCard({ type: "STARTED", purpose: "Browser agent initialized", timestamp: ev.timestamp });
      return;
    }

    if (ev.type === "PROGRESS") {
      if (ev.step) {
        $("step-counter").textContent = `${ev.step} ${ev.step === 1 ? "step" : "steps"}`;
      }
      if (ev.purpose) {
        $("viewport-live-caption").textContent = ev.purpose;
      }
      appendTimelineCard(ev);
      if (ev.run_id && ev.step_id && ev.has_screenshot) {
        const frameUrl = `/v1/runs/${ev.run_id}/steps/${ev.step_id}/screenshot`;
        showFrame(frameUrl);
        addFilmstripThumb(ev.step || state.steps.length + 1, ev.step_id, frameUrl);
      }
      return;
    }

    if (ev.type === "COMPLETE") {
      const finalStatus = ev.status || "COMPLETED";
      appendTimelineCard({
        type: finalStatus,
        purpose:
          finalStatus === "COMPLETED"
            ? "Extraction completed successfully."
            : ev.error?.message || `Run ended with status ${finalStatus}`,
        timestamp: ev.timestamp,
      });
      if (ev.result) {
        renderOutput(ev.result);
      } else if (ev.error?.message) {
        showRunError(ev.error.message);
      }
      stopRunUI(finalStatus);
      if (ev.run_id) {
        fetchRunDetails(ev.run_id, false);
      }
    }
  }

  function showFrame(src) {
    state.showingVideo = false;
    $("viewport-empty").classList.add("hidden");
    $("viewport-video").classList.add("hidden");
    const img = $("viewport-frame");
    img.src = src;
    img.classList.remove("hidden");
  }

  function addFilmstripThumb(stepNum, stepId, frameUrl) {
    if (state.steps.some((s) => s.stepId === stepId)) return;
    state.steps.push({ stepNum, stepId, frameUrl });
    const strip = $("filmstrip");
    strip.classList.remove("hidden");
    strip.querySelectorAll(".thumb-btn").forEach((b) => b.classList.remove("active"));
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "thumb-btn active";
    btn.innerHTML = `<img src="${frameUrl}" alt="Step ${stepNum}" /><span>Step ${stepNum}</span>`;
    btn.addEventListener("click", () => {
      strip.querySelectorAll(".thumb-btn").forEach((b) => b.classList.remove("active"));
      btn.classList.add("active");
      showFrame(frameUrl);
    });
    strip.appendChild(btn);
    strip.scrollLeft = strip.scrollWidth;
  }

  function appendTimelineCard(ev) {
    const feed = $("timeline-feed");
    feed.querySelectorAll(".event-active").forEach((el) => el.classList.remove("event-active"));
    const card = document.createElement("div");
    let cls = "event-card event-active";
    if (ev.type === "COMPLETED") cls = "event-card event-complete";
    if (ev.type === "FAILED" || ev.type === "CANCELLED") cls = "event-card event-error";
    card.className = cls;

    const ts = ev.timestamp ? new Date(ev.timestamp).toLocaleTimeString() : new Date().toLocaleTimeString();
    const label = ev.step ? `${ev.type} · STEP ${ev.step}` : ev.type;
    card.innerHTML = `
      <div class="event-top">
        <span class="event-type">${escapeHtml(label)}</span>
        <span class="event-time">${escapeHtml(ts)}</span>
      </div>
      <div class="event-purpose">${escapeHtml(ev.purpose || "")}</div>
      ${ev.url ? `<div class="event-url">${escapeHtml(ev.url)}</div>` : ""}
    `;
    feed.appendChild(card);
    feed.scrollTop = feed.scrollHeight;
  }

  function renderOutput(result) {
    state.lastResult = result;
    $("output-json-view").textContent = JSON.stringify(result, null, 2);
    setOutputButtonsEnabled(true);

    const tableContainer = $("output-table-view");
    const primaryArray = findPrimaryArray(result);
    if (primaryArray && primaryArray.rows.length > 0) {
      const cols = collectColumns(primaryArray.rows);
      const thead = `<thead><tr>${cols.map((c) => `<th>${escapeHtml(c)}</th>`).join("")}</tr></thead>`;
      const tbody = `<tbody>${primaryArray.rows
        .map(
          (row) =>
            `<tr>${cols
              .map((col) => `<td>${formatCellValue(row[col])}</td>`)
              .join("")}</tr>`
        )
        .join("")}</tbody>`;
      tableContainer.innerHTML = `<table class="data-table">${thead}${tbody}</table>`;
    } else if (result && typeof result === "object") {
      const entries = Object.entries(result).filter(([, v]) => v !== null && v !== undefined && v !== "");
      tableContainer.innerHTML = `<table class="data-table"><thead><tr><th>Field</th><th>Value</th></tr></thead><tbody>${entries
        .map(([k, v]) => `<tr><td>${escapeHtml(k)}</td><td>${formatCellValue(v)}</td></tr>`)
        .join("")}</tbody></table>`;
    }
  }

  function findPrimaryArray(result) {
    if (!result || typeof result !== "object") return null;
    for (const [key, value] of Object.entries(result)) {
      if (Array.isArray(value) && value.length > 0 && typeof value[0] === "object" && value[0] !== null) {
        return { key, rows: value };
      }
    }
    return null;
  }

  function collectColumns(rows) {
    const seen = new Set();
    const cols = [];
    for (const row of rows.slice(0, 50)) {
      for (const k of Object.keys(row)) {
        if (!seen.has(k)) {
          seen.add(k);
          cols.push(k);
        }
      }
    }
    return cols;
  }

  function formatCellValue(val) {
    if (val === null || val === undefined) return '<span class="mono-muted">—</span>';
    if (typeof val === "string" && /^https?:\/\//i.test(val)) {
      return `<a href="${escapeHtml(val)}" target="_blank" rel="noopener noreferrer">${escapeHtml(val)}</a>`;
    }
    if (typeof val === "object") {
      return `<code>${escapeHtml(JSON.stringify(val))}</code>`;
    }
    return escapeHtml(String(val));
  }

  // RECENT RUNS HISTORY
  $("refresh-runs-btn").addEventListener("click", loadRecentRuns);

  async function loadRecentRuns() {
    try {
      const resp = await fetch("/v1/runs?limit=15", { credentials: "include" });
      if (!resp.ok) return;
      const payload = await resp.json();
      const list = $("runs-list");
      const runs = payload.data || [];
      if (!runs.length) {
        list.innerHTML = '<div class="empty-muted">No runs recorded yet.</div>';
        return;
      }
      list.innerHTML = "";
      for (const run of runs) {
        const row = document.createElement("button");
        row.type = "button";
        row.className = `run-row ${run.run_id === state.activeRunId ? "selected" : ""}`;
        row.innerHTML = `
          <div class="run-row-top">
            <span class="run-row-url">${escapeHtml(run.url)}</span>
            <span class="status-pill status-${run.status.toLowerCase()}">${escapeHtml(run.status)}</span>
          </div>
          <div class="run-row-goal">${escapeHtml(run.goal)}</div>
        `;
        row.addEventListener("click", () => fetchRunDetails(run.run_id, true));
        list.appendChild(row);
      }
    } catch {
      // ignore transient refresh failure
    }
  }

  async function fetchRunDetails(runId, replaceView) {
    const resp = await fetch(`/v1/runs/${runId}`, { credentials: "include" });
    if (!resp.ok) return;
    const run = await resp.json();

    if (run.video_url) {
      state.videoUrl = run.video_url;
      $("toggle-video-btn").classList.remove("hidden");
    }

    if (!replaceView) return;

    state.activeRunId = run.run_id;
    state.steps = [];
    $("viewport-url").textContent = run.url;
    setStatusPill(run.status);
    $("step-counter").textContent = `${run.num_of_steps} ${run.num_of_steps === 1 ? "step" : "steps"}`;
    if (run.started_at && run.finished_at) {
      const secs = (new Date(run.finished_at) - new Date(run.started_at)) / 1000;
      $("elapsed-counter").textContent = `${Math.max(0, secs).toFixed(1)}s`;
    }
    $("filmstrip").innerHTML = "";
    $("filmstrip").classList.add("hidden");
    $("timeline-feed").innerHTML = "";

    let lastFrameUrl = null;
    for (const step of run.steps || []) {
      appendTimelineCard({
        type: step.action.toUpperCase(),
        step: step.step_number,
        purpose: step.purpose,
        url: step.url,
        timestamp: step.timestamp,
      });
      if (step.has_screenshot) {
        const frameUrl = `/v1/runs/${run.run_id}/steps/${step.step_id}/screenshot`;
        addFilmstripThumb(step.step_number, step.step_id, frameUrl);
        lastFrameUrl = frameUrl;
      }
    }
    if (lastFrameUrl) {
      showFrame(lastFrameUrl);
    }
    if (run.result) {
      renderOutput(run.result);
    }
    loadRecentRuns();
  }

  // COPY & DOWNLOAD ACTIONS
  $("copy-json-btn").addEventListener("click", async () => {
    if (!state.lastResult) return;
    await navigator.clipboard.writeText(JSON.stringify(state.lastResult, null, 2));
    $("copy-json-btn").textContent = "Copied!";
    setTimeout(() => ($("copy-json-btn").textContent = "Copy JSON"), 1400);
  });

  $("download-json-btn").addEventListener("click", () => {
    if (!state.lastResult) return;
    downloadBlob(
      JSON.stringify(state.lastResult, null, 2),
      `kitefin-${state.activeRunId || "result"}.json`,
      "application/json"
    );
  });

  $("download-csv-btn").addEventListener("click", () => {
    const primary = findPrimaryArray(state.lastResult);
    if (!primary) return;
    const cols = collectColumns(primary.rows);
    const esc = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
    const csv = [
      cols.map(esc).join(","),
      ...primary.rows.map((r) => cols.map((c) => esc(typeof r[c] === "object" ? JSON.stringify(r[c]) : r[c])).join(",")),
    ].join("\n");
    downloadBlob(csv, `kitefin-${primary.key}.csv`, "text/csv");
  });

  function downloadBlob(text, filename, mime) {
    const blob = new Blob([text], { type: mime });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = filename;
    a.click();
    URL.revokeObjectURL(url);
  }

  function setOutputButtonsEnabled(enabled) {
    $("copy-json-btn").disabled = !enabled;
    $("download-json-btn").disabled = !enabled;
    $("download-csv-btn").disabled = !enabled || !findPrimaryArray(state.lastResult);
  }

  function setStatusPill(status) {
    const pill = $("status-pill");
    const norm = String(status || "IDLE").toUpperCase();
    pill.textContent = norm === "RUNNING" ? "● LIVE" : norm;
    pill.className = `status-pill status-${norm.toLowerCase()}`;
  }

  function showRunError(msg) {
    const el = $("run-error");
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  function escapeHtml(str) {
    return String(str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  bootstrap();
})();
