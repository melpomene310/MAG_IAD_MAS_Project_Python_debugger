let playbackTimer = null;
let watchedTrace = null;

function stopDialoguePlayback() {
  clearInterval(playbackTimer);
  playbackTimer = null;
}

function dialogueEvents(events) {
  const active = events.at(-1);
  return events.filter((event) => {
    if (event.event === "task_start") return event.trace_version === 1;
    if (["llm_pending", "role_call"].includes(event.event)) return event === active;
    return true;
  });
}

function repositorySummary(event) {
  const result = event.result || {};
  const snapshot = result.snapshot_id?.slice(0, 10);
  switch (event.event) {
    case "task_start": return text(result.problem_statement, "Repository episode started.");
    case "role_call": return `Model request in progress · up to ${formatNumber(event.output_limit)} output tokens`;
    case "role_assigned": return `${roleName(result.role)} · ${text(result.reason, "Assigned by coordinator.")}`;
    case "developer_context": {
      const count = `${result.research_received} of ${result.research_available}`;
      return `Research records visible to developer · ${count}. ${result.share_research ? "Direct access enabled." : "Assignment from coordinator only."}`;
    }
    case "role_report": return `Final report without tools · ${text(result.status)}`;
    case "edit_window": return `Focused editing · ${result.remaining} role calls left`;
    case "candidate_restored": return `Restored ${snapshot} after ${result.rejected_snapshot_id?.slice(0, 10)} failed the same public tests.`;
    case "blackboard_updated": {
      const entries = (result.observations || []).slice(-2).map((item) => item.finding).filter(Boolean);
      if (result.finding) entries.push(result.finding);
      const stale = (result.checks || []).filter((check) => check.stale).length;
      if (stale) entries.push(`${stale} check(s) belong to an earlier revision.`);
      return entries.join("\n") || "Shared evidence updated.";
    }
    case "budget_reserve": return `${formatNumber(result.reserved_tokens)} tokens reserved · ${formatNumber(result.remaining_tokens)} remaining`;
    case "tool_call": return [`${text(result.status)} · ${text(result.output, snapshot || "Tool completed.")}`, result.feedback].filter(Boolean).join("\n");
    case "patch_recovered": return `Recovered patch ${text(snapshot)} after ${text(result.reason, "a budget limit").replaceAll("_", " ")}.`;
    case "patch_submitted": return `Saved patch ${text(snapshot)}`;
    case "checkpoint_saved":
    case "checkpoint_restored": return `Shared candidates · ${text(result.checkpoint_id?.slice(0, 12))}`;
    case "review_started": return `${text(result.review_mode)} review · candidate ${text(result.candidate, snapshot)}`;
    case "review_completed": {
      const verdict = result.revise === true ? "revise" : result.revise === false ? "retain" : result.status;
      return `${text(result.review_mode)} review · ${result.candidate} · ${text(verdict)}\n${text(result.finding, "")}`;
    }
    case "candidate_revised": return `Candidate ${text(result.candidate)} · ${result.changed ? "updated" : "retained"} · ${text(result.finding || result.reason, snapshot)}`;
    case "arbiter_selected": return `Selected ${text(result.candidate, snapshot)} · ${text(result.reason)}`;
    case "task_end": return `Solver status · ${text(result.status)}`;
    case "grade_result": return `${text(result.stage)} patch · ${result.status === "graded" ? (result.passed ? "passed" : "failed") : text(result.status)}`;
    default: return text(result.error || event.error, eventTitle(event));
  }
}

function dialogueCard(event) {
  const card = document.createElement("article");
  card.className = "dialogue-card";
  card.dataset.role = event.agent || "";
  card.dataset.event = event.event;
  const sender = roleName(event.agent) === "mas_sequential" ? "Run" : roleName(event.agent);
  const heading = document.createElement("h4");
  const label = document.createElement("span");
  let title = sender;
  let message = eventSummary(event);
  if (event.event === "handoff") {
    title = `${sender} → ${roleName(event.result?.to)}`;
    label.textContent = `Attempt ${text(event.result?.attempt)} · Handoff`;
    message = event.result?.message || (event.result?.has_code
      ? "Candidate sent for a full test run."
      : event.result?.has_code === false ? "The response contained no Python code." : "No diagnosis provided.");
  } else if (["llm_pending", "role_call"].includes(event.event)) {
    label.textContent = "Waiting for model";
    if (event.event === "llm_pending") message = "Model request in progress…";
  } else if (event.event === "llm_call") {
    label.textContent = "Model response";
    message = event.result?.content || message;
  } else if (event.event === "attempt") {
    card.dataset.verdict = event.result?.passed_all ? "accepted" : "rejected";
    label.textContent = `Attempt ${text(event.result?.index)} · ${event.result?.passed_all ? "Accepted" : "Rejected"}`;
    message = event.result?.summary || message;
  } else if (event.event === "grade_result") {
    label.textContent = "Independent evaluation";
    if (event.result?.status === "graded") card.dataset.verdict = event.result.passed ? "accepted" : "rejected";
  } else {
    label.textContent = eventTitle(event);
    if (event.event === "llm_error") message = text(event.error, message);
  }
  heading.textContent = title;
  const body = document.createElement("p");
  body.className = "dialogue-message";
  body.textContent = truncate(message, event.event === "llm_call" ? 850 : 1800);
  const header = document.createElement("header");
  header.append(heading, label);
  card.append(header, body);
  if (event.result && event.event !== "task_start") {
    card.append(compactDetails([event], "Inspect event"));
  }
  return card;
}

function renderDialogue(task) {
  const section = document.createElement("section");
  section.className = "dialogue";
  const events = dialogueEvents(visibleEvents(task));
  const toolbar = document.createElement("div");
  toolbar.className = "dialogue-toolbar";
  const heading = document.createElement("h4");
  heading.textContent = "Agent dialogue";
  const counter = document.createElement("output");
  const play = document.createElement("button");
  const next = document.createElement("button");
  const inspect = document.createElement("button");
  for (const button of [play, next, inspect]) {
    button.type = "button";
    button.className = "filter";
  }
  next.textContent = "Next event";
  inspect.textContent = "Inspect trace";
  inspect.setAttribute("aria-expanded", "false");
  const feed = document.createElement("div");
  feed.className = "dialogue-feed";
  let visible = events.length;
  let inspecting = false;
  let replaying = false;

  function update(scroll = false) {
    play.textContent = playbackTimer === null ? (replaying && visible < events.length ? "Resume" : "Replay") : "Pause";
    play.disabled = !events.length || inspecting || Boolean(watchedTrace);
    next.disabled = !replaying || visible >= events.length || inspecting || Boolean(watchedTrace);
    counter.textContent = `${visible} / ${events.length} events`;
    if (inspecting) return;
    feed.replaceChildren(...events.slice(0, visible).map(dialogueCard));
    if (scroll) feed.scrollTop = feed.scrollHeight;
  }

  function advance() {
    visible = Math.min(visible + 1, events.length);
    if (visible >= events.length) stopDialoguePlayback();
    update(true);
  }

  play.addEventListener("click", () => {
    if (playbackTimer !== null) {
      stopDialoguePlayback();
      update();
      return;
    }
    if (!replaying || visible >= events.length) {
      replaying = true;
      visible = 0;
    }
    playbackTimer = setInterval(advance, 1150);
    advance();
  });
  next.addEventListener("click", () => {
    stopDialoguePlayback();
    advance();
  });
  inspect.addEventListener("click", () => {
    stopDialoguePlayback();
    inspecting = !inspecting;
    inspect.textContent = inspecting ? "Return to dialogue" : "Inspect trace";
    inspect.setAttribute("aria-expanded", String(inspecting));
    if (inspecting) feed.replaceChildren(task.repository ? renderTimeline(task) : renderMas(task));
    update();
  });
  toolbar.append(heading, counter, play, next, inspect);
  section.append(toolbar, feed);
  update();
  if (watchedTrace) requestAnimationFrame(() => { feed.scrollTop = feed.scrollHeight; });
  return section;
}

const watchButton = $("#watch-trace");

function stopWatching() {
  clearTimeout(watchedTrace?.timer);
  watchedTrace = null;
  watchButton.textContent = "Watch trace live";
}

async function refreshTrace(watch) {
  try {
    const file = await watch.handle.getFile();
    if (watchedTrace !== watch) return;
    const fingerprint = `${file.size}:${file.lastModified}`;
    if (fingerprint !== watch.fingerprint) {
      const raw = await file.text();
      if (watchedTrace !== watch) return;
      const run = parseLines(raw.slice(0, raw.lastIndexOf("\n") + 1), file.name);
      if (run) {
        const selected = state.selectedTask?.key;
        if (state.runs[0]?.id !== run.id || !watch.loaded) {
          state.runs = [run];
          selectRun(run);
        } else {
          state.runs = [run];
          state.selectedRun = run;
          state.selectedTask = run.tasks.find((task) => task.key === selected) || null;
          renderRuns();
          renderViewer();
        }
        watch.loaded = true;
      }
      watch.fingerprint = fingerprint;
    }
    const tasks = watch.loaded && state.selectedRun?.tasks;
    $("#run-summary").textContent = tasks?.length && tasks.every((task) => !task.pending)
      ? `Watching ${file.name} · last task complete`
      : `Watching ${file.name} · waiting for new events`;
  } catch {
    if (watchedTrace !== watch) return;
    $("#run-summary").textContent = "Waiting for the trace file to become readable…";
  }
  if (watchedTrace === watch) watch.timer = setTimeout(() => refreshTrace(watch), 1200);
}

watchButton.hidden = typeof window.showOpenFilePicker !== "function";
watchButton.addEventListener("click", async () => {
  if (watchedTrace) {
    stopWatching();
    if (state.selectedRun) renderViewer();
    return;
  }
  try {
    const [handle] = await window.showOpenFilePicker({
      types: [{ description: "JSONL trace", accept: { "application/json": [".jsonl"] } }],
    });
    watchedTrace = { handle, timer: null, fingerprint: null, loaded: false };
    watchButton.textContent = "Stop watching";
    refreshTrace(watchedTrace);
  } catch (error) {
    if (error.name !== "AbortError") $("#run-summary").textContent = "Could not open the trace file.";
  }
});
