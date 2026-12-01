// Base path this app is mounted under (e.g. "/" at the root, or "/osce/" behind a
// reverse-proxy path prefix). Computed from the current document location so absolute-looking
// API/WS calls below still resolve correctly regardless of mount point.
const BASE_PATH = location.pathname.endsWith("/")
  ? location.pathname
  : location.pathname.replace(/[^/]*$/, "");

const screens = {
  select: document.getElementById("screen-select"),
  reading: document.getElementById("screen-reading"),
  station: document.getElementById("screen-station"),
  grading: document.getElementById("screen-grading"),
  report: document.getElementById("screen-report"),
  progress: document.getElementById("screen-progress"),
  drills: document.getElementById("screen-drills"),
};

function showScreen(name) {
  if (name !== "drills") stopDrillMic(); // never leave the drill mic listening on another screen
  Object.values(screens).forEach((s) => s.classList.remove("active"));
  screens[name].classList.add("active");
}

const state = {
  cases: [],
  selectedCaseId: null,
  sessionId: null,
  ws: null,
  readingSec: 150,
  stationSec: 600,
  currentCaseGenerated: false, // true if this session's case was live-generated and not yet saved
  currentCaseId: null,
};

// Voice toggle — persisted locally so it's remembered across visits. When off, the backend never
// calls ElevenLabs TTS at all for this session (not just "don't play the audio client-side"), so
// disabling it actually saves API spend, not just time spent listening.
const toggleVoiceEnabled = document.getElementById("toggle-voice-enabled");
try {
  const saved = localStorage.getItem("osce_voice_enabled");
  if (saved !== null) toggleVoiceEnabled.checked = saved === "true";
} catch {}
toggleVoiceEnabled.addEventListener("change", () => {
  try {
    localStorage.setItem("osce_voice_enabled", toggleVoiceEnabled.checked);
  } catch {}
});

const caseSelect = document.getElementById("case-select");
const btnBegin = document.getElementById("btn-begin");
const btnRandom = document.getElementById("btn-random");
const btnExportCase = document.getElementById("btn-export-case");

async function loadCases() {
  const res = await fetch(`${BASE_PATH}api/cases`);
  state.cases = await res.json();
  caseSelect.innerHTML = "";
  for (const c of state.cases) {
    const opt = document.createElement("option");
    opt.value = c.id;
    opt.textContent = `[${c.domain}] ${c.id}`;
    caseSelect.appendChild(opt);
  }
  if (state.cases.length) {
    state.selectedCaseId = state.cases[0].id;
    btnBegin.disabled = false;
    btnExportCase.disabled = false;
  }
}
loadCases();

caseSelect.addEventListener("change", () => {
  state.selectedCaseId = caseSelect.value;
});

// Builds the printable peer-practice pack for a case and downloads it as a zip. Throws on failure.
async function downloadCaseExport(caseId) {
  const res = await fetch(`${BASE_PATH}api/cases/${caseId}/export`);
  if (!res.ok) {
    const data = await parseJsonResponse(res);
    throw new Error(data.error || `Export failed (${res.status})`);
  }
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${caseId}-export.zip`;
  document.body.appendChild(a);
  a.click();
  a.remove();
  URL.revokeObjectURL(url);
}

const exportStatus = document.getElementById("export-status");
btnExportCase.addEventListener("click", async () => {
  if (!state.selectedCaseId) return;
  btnExportCase.disabled = true;
  exportStatus.hidden = false;
  exportStatus.textContent = "Building printable pack (door stem, mark sheet, debrief overview)…";
  try {
    await downloadCaseExport(state.selectedCaseId);
    exportStatus.textContent = "Downloaded.";
  } catch (e) {
    exportStatus.textContent = "⚠ " + e.message;
  } finally {
    btnExportCase.disabled = false;
  }
});

btnRandom.addEventListener("click", () => {
  if (!state.cases.length) return;
  const pick = state.cases[Math.floor(Math.random() * state.cases.length)];
  caseSelect.value = pick.id;
  state.selectedCaseId = pick.id;
});

// ---- Saved case browser (past-exam stations + your own saved AI-generated cases) ----

state.browsableCases = [];
state.curatedActiveDiscipline = "all";
state.curatedSort = { key: "label", dir: "asc" };

const curatedModal = document.getElementById("curated-topics-modal");
const curatedSummaryEl = document.getElementById("curated-topics-summary");
const curatedTabsEl = document.getElementById("curated-discipline-tabs");
const curatedListEl = document.getElementById("curated-topic-list");
const curatedFilterStarred = document.getElementById("curated-filter-starred");
const curatedFilterUnpracticed = document.getElementById("curated-filter-unpracticed");
const curatedFilterTypePast = document.getElementById("curated-filter-type-past");
const curatedFilterTypePeer = document.getElementById("curated-filter-type-peer");
const curatedFilterTypeFresh = document.getElementById("curated-filter-type-fresh");
const curatedSortHeaders = document.querySelectorAll("#curated-topics-modal th.sortable");

const CASE_TYPE_META = {
  past: { label: "Past", badgeClass: "badge-past-case", icon: "🗂️" },
  peer: { label: "Peer", badgeClass: "badge-peer-case", icon: "🤝" },
  fresh: { label: "Fresh", badgeClass: "badge-fresh-case", icon: "✨" },
};

function _caseType(topic) {
  if (topic.is_past_case) return "past";
  if (topic.is_peer_case) return "peer";
  return "fresh";
}

async function loadBrowsableCases() {
  try {
    const res = await fetch(`${BASE_PATH}api/browsable-cases`);
    state.browsableCases = await parseJsonResponse(res);
    state.browsableCases.forEach((t) => { t.case_type = _caseType(t); });
  } catch (e) {
    console.error("Failed to load browsable cases:", e);
    state.browsableCases = [];
  }
  const pastTotal = state.browsableCases.filter((t) => t.is_past_case).length;
  const pastPracticed = state.browsableCases.filter((t) => t.is_past_case && t.attempt_count).length;
  curatedSummaryEl.textContent = `${pastPracticed}/${pastTotal} past-exam stations practiced · ${state.browsableCases.length} total browsable`;
}
loadBrowsableCases();

function _scoreBadgeClass(score) {
  if (score === null || score === undefined) return "score-none";
  if (score < 50) return "score-low";
  if (score < 70) return "score-mid";
  return "score-high";
}

// AI-generated saved cases carry the full door stem as their label (several sentences plus a
// TASK: block) — too long for a table row. Curated/peer-practice labels are already short topic
// names and pass through untouched.
function _summarize(label) {
  if (!label) return "";
  let s = label.split(/\n\s*TASK:/i)[0].trim();
  s = s.split(/\n{2,}/)[0].trim();
  const firstSentence = s.match(/^.{20,140}?[.!?](?=\s|$)/);
  if (firstSentence) s = firstSentence[0];
  else if (s.length > 140) s = s.slice(0, 137).trimEnd() + "…";
  return s;
}

function renderCuratedTabs() {
  curatedTabsEl.innerHTML = "";
  const disciplines = [...new Set(state.browsableCases.map((t) => t.discipline).filter(Boolean))].sort();
  const groups = ["all", ...disciplines];
  for (const g of groups) {
    const topics = g === "all" ? state.browsableCases : state.browsableCases.filter((t) => t.discipline === g);
    const practiced = topics.filter((t) => t.attempt_count).length;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "curated-tab" + (state.curatedActiveDiscipline === g ? " active" : "");
    btn.innerHTML = `${g === "all" ? "All" : titleCase(g)} <span class="curated-tab-count">${practiced}/${topics.length}</span>`;
    btn.addEventListener("click", () => {
      state.curatedActiveDiscipline = g;
      renderCuratedTabs();
      renderCuratedTopicList();
    });
    curatedTabsEl.appendChild(btn);
  }
}

function _updateSortHeaderIndicators() {
  curatedSortHeaders.forEach((th) => {
    th.classList.toggle("sort-active", th.dataset.sort === state.curatedSort.key);
    th.classList.toggle("sort-desc", th.dataset.sort === state.curatedSort.key && state.curatedSort.dir === "desc");
  });
}

curatedSortHeaders.forEach((th) => {
  th.addEventListener("click", () => {
    const key = th.dataset.sort;
    if (state.curatedSort.key === key) {
      state.curatedSort.dir = state.curatedSort.dir === "asc" ? "desc" : "asc";
    } else {
      state.curatedSort = { key, dir: key === "last_score" ? "asc" : "asc" };
    }
    _updateSortHeaderIndicators();
    renderCuratedTopicList();
  });
});
_updateSortHeaderIndicators();

function renderCuratedTopicList() {
  curatedListEl.innerHTML = "";
  let topics = state.curatedActiveDiscipline === "all"
    ? [...state.browsableCases]
    : state.browsableCases.filter((t) => t.discipline === state.curatedActiveDiscipline);

  if (curatedFilterStarred.checked) topics = topics.filter((t) => t.starred);
  if (curatedFilterUnpracticed.checked) topics = topics.filter((t) => !t.attempt_count);

  const allowedTypes = new Set();
  if (curatedFilterTypePast.checked) allowedTypes.add("past");
  if (curatedFilterTypePeer.checked) allowedTypes.add("peer");
  if (curatedFilterTypeFresh.checked) allowedTypes.add("fresh");
  topics = topics.filter((t) => allowedTypes.has(t.case_type));

  const { key, dir } = state.curatedSort;
  const mult = dir === "asc" ? 1 : -1;
  topics.sort((a, b) => {
    let av = a[key], bv = b[key];
    if (key === "last_score" || key === "attempt_count") {
      av = av === null || av === undefined ? -1 : av;
      bv = bv === null || bv === undefined ? -1 : bv;
      return (av - bv) * mult;
    }
    av = (av || "").toString().toLowerCase();
    bv = (bv || "").toString().toLowerCase();
    return av.localeCompare(bv) * mult;
  });

  if (!topics.length) {
    curatedListEl.innerHTML = `<tr><td colspan="8" class="subtle" style="padding: 16px; text-align: center;">No cases match these filters.</td></tr>`;
    return;
  }

  for (const topic of topics) {
    const row = document.createElement("tr");
    row.className = "curated-topic-row" + (topic.attempt_count ? " practiced" : "");

    const starTd = document.createElement("td");
    const star = document.createElement("button");
    star.type = "button";
    star.className = "curated-star" + (topic.starred ? " starred" : "");
    star.textContent = topic.starred ? "★" : "☆";
    star.title = topic.starred ? "Unstar" : "Star";
    star.disabled = !topic.case_id;
    star.addEventListener("click", async (e) => {
      e.stopPropagation();
      const newStarred = !topic.starred;
      star.disabled = true;
      try {
        await fetch(`${BASE_PATH}api/cases/${topic.case_id}/star`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ starred: newStarred }),
        });
        topic.starred = newStarred;
        star.className = "curated-star" + (newStarred ? " starred" : "");
        star.textContent = newStarred ? "★" : "☆";
        if (curatedFilterStarred.checked) renderCuratedTopicList();
      } catch (err) {
        console.error("Failed to toggle star:", err);
      } finally {
        star.disabled = false;
      }
    });
    starTd.appendChild(star);
    row.appendChild(starTd);

    const labelTd = document.createElement("td");
    labelTd.className = "curated-topic-label";
    const labelText = document.createElement("span");
    labelText.textContent = _summarize(topic.label);
    labelText.title = topic.label;
    labelTd.appendChild(labelText);
    if (!topic.case_id) {
      const note = document.createElement("span");
      note.className = "subtle";
      note.style.marginLeft = "6px";
      note.textContent = topic.generation_error ? "(generation failed)" : "(not generated yet)";
      labelTd.appendChild(note);
    }
    row.appendChild(labelTd);

    const typeTd = document.createElement("td");
    const typeMeta = CASE_TYPE_META[topic.case_type];
    const typeBadge = document.createElement("span");
    typeBadge.className = "badge " + typeMeta.badgeClass + " curated-past-badge";
    typeBadge.textContent = `${typeMeta.icon} ${typeMeta.label}`;
    typeTd.appendChild(typeBadge);
    row.appendChild(typeTd);

    const disciplineTd = document.createElement("td");
    disciplineTd.className = "subtle col-discipline-cell";
    disciplineTd.textContent = topic.discipline ? titleCase(topic.discipline) : "—";
    row.appendChild(disciplineTd);

    const yearTd = document.createElement("td");
    yearTd.className = "subtle";
    yearTd.textContent = topic.year_seen || "—";
    row.appendChild(yearTd);

    const attemptsTd = document.createElement("td");
    attemptsTd.className = "subtle";
    attemptsTd.textContent = topic.attempt_count || "—";
    row.appendChild(attemptsTd);

    const scoreTd = document.createElement("td");
    if (topic.last_score !== null && topic.last_score !== undefined) {
      const score = document.createElement("span");
      score.className = "curated-score-badge " + _scoreBadgeClass(topic.last_score);
      score.textContent = `${Math.round(topic.last_score)}%`;
      scoreTd.appendChild(score);
    } else {
      scoreTd.className = "subtle";
      scoreTd.textContent = "—";
    }
    row.appendChild(scoreTd);

    const actionTd = document.createElement("td");
    const practiceBtn = document.createElement("button");
    practiceBtn.type = "button";
    practiceBtn.className = "btn-primary";
    practiceBtn.textContent = topic.attempt_count ? "Retry" : "Practice";
    practiceBtn.disabled = !topic.case_id;
    practiceBtn.addEventListener("click", async () => {
      closeCuratedModal();
      state.currentCaseGenerated = false;
      try {
        await beginSession(topic.case_id);
      } catch (e) {
        alert(e.message);
      }
    });
    const actionStack = document.createElement("div");
    actionStack.className = "curated-actions-stack";
    actionStack.appendChild(practiceBtn);

    const exportBtn = document.createElement("button");
    exportBtn.type = "button";
    exportBtn.className = "btn-ghost curated-export";
    exportBtn.textContent = "📤 Export";
    exportBtn.title = "Export for peer practice (door stem, mark sheet, debrief)";
    exportBtn.disabled = !topic.case_id;
    exportBtn.addEventListener("click", async (e) => {
      e.stopPropagation();
      exportBtn.disabled = true;
      exportBtn.textContent = "⏳ Building…";
      exportBtn.title = "Building printable pack…";
      try {
        await downloadCaseExport(topic.case_id);
        exportBtn.textContent = "✅ Exported";
        exportBtn.title = "Downloaded — click to export again";
      } catch (err) {
        exportBtn.textContent = "⚠ Failed";
        exportBtn.title = err.message;
        alert(`Export failed: ${err.message}`);
      } finally {
        exportBtn.disabled = false;
      }
    });
    actionStack.appendChild(exportBtn);
    actionTd.appendChild(actionStack);
    row.appendChild(actionTd);

    curatedListEl.appendChild(row);
  }
}

function openCuratedModal() {
  curatedModal.hidden = false;
  loadBrowsableCases().then(() => {
    renderCuratedTabs();
    renderCuratedTopicList();
  });
}

function closeCuratedModal() {
  curatedModal.hidden = true;
}

document.getElementById("btn-open-curated-topics").addEventListener("click", openCuratedModal);
document.getElementById("btn-curated-close").addEventListener("click", closeCuratedModal);
curatedFilterStarred.addEventListener("change", renderCuratedTopicList);
curatedFilterUnpracticed.addEventListener("change", renderCuratedTopicList);
curatedFilterTypePast.addEventListener("change", renderCuratedTopicList);
curatedFilterTypePeer.addEventListener("change", renderCuratedTopicList);
curatedFilterTypeFresh.addEventListener("change", renderCuratedTopicList);

async function parseJsonResponse(res) {
  const text = await res.text();
  try {
    return JSON.parse(text);
  } catch {
    throw new Error(`Server error (${res.status}): ${text.slice(0, 200) || res.statusText}`);
  }
}

async function beginSession(caseId) {
  state.currentCaseId = caseId;
  const res = await fetch(`${BASE_PATH}api/sessions`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ case_id: caseId, voice_enabled: toggleVoiceEnabled.checked }),
  });
  const data = await parseJsonResponse(res);
  if (!res.ok || data.error) {
    throw new Error(data.error || `Failed to start session (${res.status})`);
  }
  state.sessionId = data.session_id;
  state.voiceEnabled = toggleVoiceEnabled.checked;
  if (btnSpeed) btnSpeed.hidden = !state.voiceEnabled;
  state.readingSec = data.case.reading_time_sec;
  state.stationSec = data.case.station_time_sec;
  document.getElementById("door-stem").textContent = data.case.door_stem;
  renderStationBadges(data.case.discipline, data.case.exam_domains, data.case.is_past_case);
  renderTaskList(data.case.tasks);
  setTarget(data.case.station_type === "examiner_qa" ? "examiner" : "patient", { silent: true });
  state.candidateTranscriptText = "";
  state.hasLlmTickVerification = false;
  state.llmTickedLabels = new Set();
  loadChecklistHelper(caseId);
  renderMediaTab(data.case.media || []);
  connectWs();
}

function renderMediaTab(mediaList) {
  tabBtnMedia.hidden = mediaList.length === 0;
  const listEl = document.getElementById("media-tab-list");
  listEl.innerHTML = "";
  for (const m of mediaList) {
    const row = document.createElement("div");
    row.className = "media-tab-row";
    const hint = document.createElement("span");
    hint.textContent = m.reveal_condition || "Available for this station";
    row.appendChild(hint);
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn-primary";
    btn.textContent = "Reveal";
    btn.addEventListener("click", () => {
      if (state.ws && state.ws.readyState === WebSocket.OPEN) {
        state.ws.send(JSON.stringify({ type: "reveal_media", media_id: m.id }));
      }
      btn.disabled = true;
      btn.textContent = "Revealed";
      switchTab("consultation");
    });
    row.appendChild(btn);
    listEl.appendChild(row);
  }
}

function titleCase(slug) {
  return (slug || "")
    .split("_")
    .map((w) => w.charAt(0).toUpperCase() + w.slice(1))
    .join(" ");
}

function renderStationBadges(discipline, examDomains, isPastCase) {
  const el = document.getElementById("station-badges");
  el.innerHTML = "";
  if (isPastCase) {
    const p = document.createElement("span");
    p.className = "badge badge-past-case";
    p.textContent = "🗂️ PAST CASE";
    el.appendChild(p);
  }
  if (discipline) {
    const d = document.createElement("span");
    d.className = "badge badge-discipline";
    d.textContent = titleCase(discipline);
    el.appendChild(d);
  }
  for (const domain of examDomains || []) {
    const b = document.createElement("span");
    b.className = "badge badge-domain";
    b.textContent = titleCase(domain);
    el.appendChild(b);
  }
}

function renderTaskList(tasks) {
  // Rendered into both the reading screen's task list and the station screen's Tasks tab —
  // same content, so the candidate can glance back at the instructions mid-station instead of
  // relying on memory from the reading window.
  for (const containerId of ["task-list", "task-list-tab"]) {
    const el = document.getElementById(containerId);
    if (!el) continue;
    el.innerHTML = "";
    (tasks || []).forEach((t, i) => {
      const line = document.createElement("div");
      line.className = "task-line";
      const num = document.createElement("span");
      num.className = "task-num";
      num.textContent = `${i + 1}.`;
      const label = document.createElement("span");
      label.textContent = t.label;
      const time = document.createElement("span");
      time.className = "task-time";
      time.textContent = `~${t.recommended_minutes} min`;
      line.appendChild(num);
      line.appendChild(label);
      line.appendChild(time);
      el.appendChild(line);
    });
  }
}

btnBegin.addEventListener("click", async () => {
  state.currentCaseGenerated = false;
  try {
    await beginSession(state.selectedCaseId);
  } catch (e) {
    alert(e.message);
  }
});

const btnGenerate = document.getElementById("btn-generate");
const generateStatus = document.getElementById("generate-status");

btnGenerate.addEventListener("click", async () => {
  const domain = document.getElementById("gen-domain").value.trim();
  const stationType = document.getElementById("gen-station-type").value;

  btnGenerate.disabled = true;
  generateStatus.hidden = false;
  generateStatus.textContent = "Generating a new case…";

  try {
    const res = await fetch(`${BASE_PATH}api/cases/generate`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        domain: domain || null,
        station_type: stationType || null,
      }),
    });
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error) {
      generateStatus.textContent = "⚠ " + (data.error || "Generation failed");
      btnGenerate.disabled = false;
      return;
    }
    state.currentCaseGenerated = true;
    await beginSession(data.case_id);
  } catch (e) {
    generateStatus.textContent = "⚠ " + e.message;
    btnGenerate.disabled = false;
  }
});

function connectWs() {
  const proto = location.protocol === "https:" ? "wss" : "ws";
  const ws = new WebSocket(`${proto}://${location.host}${BASE_PATH}ws/${state.sessionId}`);
  state.ws = ws;

  ws.onopen = () => {
    showScreen("reading");
    updateTimerDisplay("reading-timer", state.readingSec);
    ws.send(JSON.stringify({ type: "start_reading" }));
  };

  ws.onmessage = (event) => handleWsMessage(JSON.parse(event.data));

  ws.onclose = () => {
    stopMic();
  };
}

const RING_CIRCUMFERENCE = 2 * Math.PI * 52;

function updateTimerDisplay(elId, sec, totalSec) {
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  document.getElementById(elId).textContent = `${m}:${String(s).padStart(2, "0")}`;

  const ringId = elId === "reading-timer" ? "reading-ring-progress" : "station-ring-progress";
  const ring = document.getElementById(ringId);
  if (ring && totalSec) {
    const fraction = Math.max(0, Math.min(1, sec / totalSec));
    ring.style.strokeDashoffset = String(RING_CIRCUMFERENCE * (1 - fraction));
  }
}

function setMicStatus(text, { pulsing = false } = {}) {
  const textEl = document.getElementById("mic-status-text");
  const dot = document.getElementById("mic-pulse-dot");
  if (textEl) textEl.textContent = text;
  if (dot) dot.style.display = pulsing ? "" : "none";
}

function handleWsMessage(msg) {
  switch (msg.type) {
    case "timer":
      if (msg.phase === "reading") updateTimerDisplay("reading-timer", msg.remaining_sec, state.readingSec);
      if (msg.phase === "station") updateTimerDisplay("station-timer", msg.remaining_sec, state.stationSec);
      break;
    case "station_started":
      showScreen("station");
      updateTimerDisplay("station-timer", msg.duration, msg.duration);
      startMic();
      break;
    case "audio":
      playAudio(msg.audio_b64, msg.mime);
      break;
    case "transcript":
      appendTurn(msg.speaker, msg.text);
      break;
    case "media":
      appendMedia(msg.media_type, msg.url);
      break;
    case "station_ended":
      setMicStatus("Station ended.");
      stopMic();
      break;
    case "grading_started":
      showScreen("grading");
      break;
    case "graded":
      renderReport(msg.report);
      showScreen("report");
      break;
    case "checklist_helper_refresh":
      applyChecklistHelperRefresh(msg.checklists);
      break;
    case "checklist_ticks_update":
      state.hasLlmTickVerification = true;
      state.llmTickedLabels = new Set(msg.ticked_labels || []);
      if (state.checklists.length) renderChecklistHelperList();
      break;
    case "error":
      console.error("Server error:", msg.message);
      setMicStatus("⚠ " + msg.message);
      break;
  }
}

// Pushed once the background re-match (fired at start_reading, same timing as the QA cache
// build) finishes — the library may have grown since this case was last generated/practiced, so
// the initial load from stored case.checklist_refs can be stale. Ignored while the candidate is
// deliberately browsing the full library rather than the matched view.
function applyChecklistHelperRefresh(checklists) {
  if (state.showingFullChecklistLibrary) return;
  state.checklists = (Array.isArray(checklists) ? checklists : []).map((cl) => ({ ...cl, _expandedIndex: null }));
  renderChecklistHelperList();
}

function appendTurn(speaker, text) {
  const container = document.getElementById("transcript");

  if (speaker === "candidate") {
    state.candidateTranscriptText = (state.candidateTranscriptText || "") + " " + text.toLowerCase();
    updateChecklistTicks();
  }

  if (speaker === "system") {
    const divider = document.createElement("div");
    divider.className = "turn-divider";
    divider.textContent = text;
    container.appendChild(divider);
    container.scrollTop = container.scrollHeight;
    return;
  }

  const div = document.createElement("div");
  div.className = `turn ${speaker}`;
  const who = document.createElement("span");
  who.className = "who";
  who.textContent = speaker === "candidate" ? "You" : "Patient/Examiner";
  const body = document.createElement("span");

  // Render [bracketed exam findings] and **stage directions** in visually distinct styles,
  // everything else as plain spoken dialogue. Stage directions are shown here for reading but
  // never sent to TTS (stripped server-side) — see app/main.py's strip_stage_directions. Built
  // with textContent per-segment (never innerHTML) so transcript text — which ultimately comes
  // from an LLM and speech-to-text — can never inject markup.
  const parts = text.split(/(\[[^\]]+\]|\*\*[^*]+\*\*|\*[^*]+\*)/g);
  for (const part of parts) {
    if (!part) continue;
    if (part.startsWith("[") && part.endsWith("]")) {
      const finding = document.createElement("span");
      finding.className = "finding";
      finding.textContent = part;
      body.appendChild(finding);
    } else if (part.startsWith("*") && part.endsWith("*")) {
      const stageDirection = document.createElement("span");
      stageDirection.className = "stage-direction";
      stageDirection.textContent = part.replace(/^\*+|\*+$/g, "");
      body.appendChild(stageDirection);
    } else {
      body.appendChild(document.createTextNode(part));
    }
  }

  div.appendChild(who);
  div.appendChild(body);
  container.appendChild(div);
  container.scrollTop = container.scrollHeight;
}

// No caption is shown here deliberately — the media library's captions name the finding/
// diagnosis (authoring/matching metadata), which would hand the candidate the answer to what
// they're meant to interpret from the image/audio themselves.
function appendMedia(mediaType, url) {
  const container = document.getElementById("transcript");
  const card = document.createElement("div");
  card.className = "media-card";

  if (mediaType === "image") {
    const img = document.createElement("img");
    img.src = url;
    img.alt = "Clinical image";
    img.loading = "lazy";
    card.appendChild(img);
  } else if (mediaType === "audio") {
    const audio = document.createElement("audio");
    audio.controls = true;
    audio.src = url;
    card.appendChild(audio);
  }

  container.appendChild(card);
  container.scrollTop = container.scrollHeight;
}

const ttsPlayer = document.getElementById("tts-player");
const SPEED_STEPS = [1, 1.25, 1.5, 1.75, 2];
let playbackRate = 1.5;
try {
  const saved = parseFloat(localStorage.getItem("osce_playback_rate"));
  if (SPEED_STEPS.includes(saved)) playbackRate = saved;
} catch {}

function playAudio(b64, mime) {
  ttsPlayer.src = `data:${mime};base64,${b64}`;
  ttsPlayer.playbackRate = playbackRate;
  ttsPlayer.play().catch(() => {});
}

const btnSpeed = document.getElementById("btn-speed");
function updateSpeedLabel() {
  if (btnSpeed) btnSpeed.textContent = `${playbackRate}x`;
}
updateSpeedLabel();
if (btnSpeed) {
  btnSpeed.addEventListener("click", () => {
    const i = SPEED_STEPS.indexOf(playbackRate);
    playbackRate = SPEED_STEPS[(i + 1) % SPEED_STEPS.length];
    ttsPlayer.playbackRate = playbackRate;
    updateSpeedLabel();
    try {
      localStorage.setItem("osce_playback_rate", String(playbackRate));
    } catch {}
  });
}

document.getElementById("btn-skip-reading").addEventListener("click", () => {
  state.ws.send(JSON.stringify({ type: "skip_reading" }));
});

document.getElementById("btn-end-station").addEventListener("click", () => {
  state.ws.send(JSON.stringify({ type: "end_station" }));
});

state.target = "patient";
const btnTargetPatient = document.getElementById("btn-target-patient");
const btnTargetExaminer = document.getElementById("btn-target-examiner");

function setTarget(target, { silent = false } = {}) {
  state.target = target;
  btnTargetPatient.classList.toggle("active", target === "patient");
  btnTargetExaminer.classList.toggle("active", target === "examiner");
  if (!silent && state.ws && state.ws.readyState === WebSocket.OPEN) {
    state.ws.send(JSON.stringify({ type: "set_target", target }));
  }
}

btnTargetPatient.addEventListener("click", () => setTarget("patient"));
btnTargetExaminer.addEventListener("click", () => setTarget("examiner"));

document.getElementById("btn-send-text").addEventListener("click", sendTextFallback);
document.getElementById("text-input").addEventListener("keydown", (e) => {
  if (e.key === "Enter") sendTextFallback();
});
function sendTextFallback() {
  const input = document.getElementById("text-input");
  const text = input.value.trim();
  if (!text) return;
  state.ws.send(JSON.stringify({ type: "text_utterance", text }));
  input.value = "";
}

document.getElementById("btn-restart").addEventListener("click", () => {
  location.reload();
});

const btnSaveCase = document.getElementById("btn-save-case");
btnSaveCase.addEventListener("click", async () => {
  btnSaveCase.disabled = true;
  btnSaveCase.textContent = "Saving…";
  try {
    const res = await fetch(`${BASE_PATH}api/cases/${state.currentCaseId}/save`, {
      method: "POST",
    });
    if (!res.ok) throw new Error("save failed");
    btnSaveCase.textContent = "✓ Saved to bank";
  } catch (e) {
    btnSaveCase.textContent = "⚠ Save failed — try again";
    btnSaveCase.disabled = false;
  }
});

// ---- Mic capture with simple silence-based voice activity detection ----

let micStream = null;
let audioCtx = null;
let analyser = null;
let mediaRecorder = null;
let vadTimer = null;
let recordedChunks = [];
let isSpeaking = false;
let silenceStart = null;
let onsetStart = null;
let recordingStartedAt = null;

// Hysteresis: a higher bar to START a turn (rejects background noise/breath) and a lower bar to
// COUNT AS STILL TALKING (so trailing-off word endings and quiet moments don't look like silence).
const VAD_START_THRESHOLD = 0.02;
const VAD_CONTINUE_THRESHOLD = 0.012;
// How long genuine silence must persist before we treat the turn as finished. Real spoken
// answers have natural thinking/breathing pauses well over a second — too short a value here
// was cutting candidates off mid-sentence.
const SILENCE_MS_TO_STOP = 1800;
// A click, key press, cough, or sigh is a brief transient — real speech onset stays loud
// continuously. Requiring the level to stay above threshold for this long before we start
// recording filters those out without needing real spectral voice detection.
const ONSET_CONFIRM_MS = 180;
// Anything that made it past the onset filter but the whole utterance still ended up shorter
// than this (e.g. a single loud syllable/cough) gets discarded instead of sent to STT.
const MIN_UTTERANCE_MS = 350;

async function startMic() {
  try {
    micStream = await navigator.mediaDevices.getUserMedia({ audio: true });
  } catch (e) {
    setMicStatus("Mic access denied — use text input below instead.");
    return;
  }

  audioCtx = new (window.AudioContext || window.webkitAudioContext)();
  const source = audioCtx.createMediaStreamSource(micStream);
  analyser = audioCtx.createAnalyser();
  analyser.fftSize = 2048;
  source.connect(analyser);

  setMicStatus("Listening…", { pulsing: true });
  vadLoop();
}

function rms(dataArray) {
  let sum = 0;
  for (let i = 0; i < dataArray.length; i++) {
    const v = (dataArray[i] - 128) / 128;
    sum += v * v;
  }
  return Math.sqrt(sum / dataArray.length);
}

function vadLoop() {
  const buf = new Uint8Array(analyser.fftSize);

  function tick() {
    if (!analyser) return;
    analyser.getByteTimeDomainData(buf);
    const level = rms(buf);

    if (!isSpeaking) {
      if (level > VAD_START_THRESHOLD) {
        if (onsetStart === null) onsetStart = performance.now();
        if (performance.now() - onsetStart > ONSET_CONFIRM_MS) {
          beginRecording();
          onsetStart = null;
        }
      } else {
        onsetStart = null; // brief blip (click, tap) dropped below threshold before confirming — ignore it
      }
    } else if (isSpeaking) {
      if (level > VAD_CONTINUE_THRESHOLD) {
        silenceStart = null;
      } else {
        if (silenceStart === null) silenceStart = performance.now();
        if (performance.now() - silenceStart > SILENCE_MS_TO_STOP) {
          endRecording();
        }
      }
    }
    vadTimer = requestAnimationFrame(tick);
  }
  tick();
}

function beginRecording() {
  isSpeaking = true;
  recordedChunks = [];
  recordingStartedAt = performance.now();
  setMicStatus("Hearing you…", { pulsing: true });
  const mimeType = MediaRecorder.isTypeSupported("audio/webm")
    ? "audio/webm"
    : "";
  mediaRecorder = new MediaRecorder(micStream, mimeType ? { mimeType } : undefined);
  mediaRecorder.ondataavailable = (e) => {
    if (e.data.size > 0) recordedChunks.push(e.data);
  };
  mediaRecorder.start();
}

function endRecording() {
  isSpeaking = false;
  silenceStart = null;
  // Subtract the trailing silence we waited out — this approximates actual speaking duration,
  // not total blob length, so a real short answer isn't penalized the same as a stray noise.
  const speakingMs = performance.now() - recordingStartedAt - SILENCE_MS_TO_STOP;
  setMicStatus("Listening…", { pulsing: true });
  if (!mediaRecorder || mediaRecorder.state === "inactive") return;
  mediaRecorder.onstop = () => {
    if (speakingMs < MIN_UTTERANCE_MS) return; // too short to be real speech (cough, tap, etc.) — drop it
    const blob = new Blob(recordedChunks, { type: "audio/webm" });
    if (blob.size > 500 && state.ws && state.ws.readyState === WebSocket.OPEN) {
      blob.arrayBuffer().then((buf) => state.ws.send(buf));
    }
  };
  mediaRecorder.stop();
}

function stopMic() {
  if (vadTimer) cancelAnimationFrame(vadTimer);
  vadTimer = null;
  if (mediaRecorder && mediaRecorder.state !== "inactive") mediaRecorder.stop();
  if (micStream) micStream.getTracks().forEach((t) => t.stop());
  if (audioCtx) audioCtx.close();
  micStream = null;
  audioCtx = null;
  analyser = null;
  isSpeaking = false;
  onsetStart = null;
  silenceStart = null;
}

// ---- Report rendering ----

function allItems(report) {
  return (report.sections || []).flatMap((s) => s.items);
}

function renderReport(report) {
  if (state.currentCaseGenerated) {
    btnSaveCase.hidden = false;
    btnSaveCase.disabled = false;
    btnSaveCase.textContent = "💾 Save this case to my bank";
  } else {
    btnSaveCase.hidden = true;
  }

  const criticalEl = document.getElementById("critical-misses");
  criticalEl.innerHTML = "";
  if (report.critical_missed && report.critical_missed.length) {
    const items = allItems(report);
    const h3 = document.createElement("h3");
    h3.textContent = "Critical items missed";
    criticalEl.appendChild(h3);
    const ul = document.createElement("ul");
    for (const id of report.critical_missed) {
      const item = items.find((c) => c.id === id);
      const li = document.createElement("li");
      li.textContent = item ? item.item : id;
      ul.appendChild(li);
    }
    criticalEl.appendChild(ul);
  }

  document.getElementById("overall-pct").textContent = `${report.overall_pct}%`;
  const scoreRing = document.getElementById("score-ring-progress");
  const SCORE_CIRCUMFERENCE = 2 * Math.PI * 60;
  const fraction = Math.max(0, Math.min(1, report.overall_pct / 100));
  scoreRing.style.strokeDashoffset = String(SCORE_CIRCUMFERENCE * (1 - fraction));
  scoreRing.style.stroke =
    report.overall_pct >= 80 ? "var(--good)" : report.overall_pct >= 50 ? "var(--warn)" : "var(--danger)";

  const domainEl = document.getElementById("domain-breakdown");
  domainEl.innerHTML = "";
  for (const [domain, pct] of Object.entries(report.per_domain_pct || {})) {
    const pill = document.createElement("div");
    pill.className = "domain-pill";
    pill.textContent = `${titleCase(domain)}: ${pct}%`;
    domainEl.appendChild(pill);
  }

  renderSectionMasterDetail(report.sections || []);

  const rememberEl = document.getElementById("remember-list");
  rememberEl.innerHTML = "";
  for (const r of report.remember_list || []) {
    const li = document.createElement("li");
    li.textContent = r;
    rememberEl.appendChild(li);
  }
}

function scoreClass(pct) {
  if (pct >= 80) return "good";
  if (pct >= 50) return "warn";
  return "danger";
}

function renderSectionMasterDetail(sections) {
  const listEl = document.getElementById("section-list");
  const detailEl = document.getElementById("section-detail");
  listEl.innerHTML = "";

  function renderDetail(section) {
    detailEl.innerHTML = "";
    const heading = document.createElement("div");
    heading.className = "section-heading";
    const taskLabel = document.createElement("span");
    taskLabel.className = "task-label";
    taskLabel.textContent = section.task || "";
    const secName = document.createElement("strong");
    secName.textContent = section.section || "";
    heading.appendChild(taskLabel);
    heading.appendChild(secName);
    detailEl.appendChild(heading);

    for (const c of section.items) {
      const div = document.createElement("div");
      div.className = "item" + (c.critical ? " critical" : "");

      const title = document.createElement("strong");
      title.textContent = c.item || c.id;
      const verdict = document.createElement("span");
      verdict.className = `verdict ${c.verdict}`;
      verdict.textContent = c.verdict.replace("_", " ");
      const evidence = document.createElement("div");
      evidence.className = "evidence";
      evidence.textContent = c.evidence || "";

      div.appendChild(title);
      div.appendChild(document.createTextNode(" "));
      div.appendChild(verdict);
      div.appendChild(evidence);
      detailEl.appendChild(div);
    }
  }

  let firstButton = null;
  sections.forEach((section, i) => {
    const hasCriticalMiss = section.items.some((it) => it.critical && it.verdict !== "satisfied");

    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "section-list-item" + (hasCriticalMiss ? " has-critical-miss" : "");

    const taskLabel = document.createElement("span");
    taskLabel.className = "task-label";
    taskLabel.textContent = section.task || "";
    const row = document.createElement("span");
    row.className = "sec-row";
    const name = document.createElement("span");
    name.className = "sec-name";
    name.textContent = section.section || "";
    const pct = document.createElement("span");
    pct.className = `sec-pct ${scoreClass(section.pct)}`;
    pct.textContent = `${section.pct}%`;
    row.appendChild(name);
    row.appendChild(pct);

    btn.appendChild(taskLabel);
    btn.appendChild(row);

    btn.addEventListener("click", () => {
      listEl.querySelectorAll(".section-list-item").forEach((el) => el.classList.remove("active"));
      btn.classList.add("active");
      renderDetail(section);
      if (window.innerWidth < 640) {
        detailEl.scrollIntoView({ behavior: "smooth", block: "start" });
      }
    });

    listEl.appendChild(btn);
    if (i === 0) firstButton = btn;
  });

  if (firstButton) firstButton.click();
}

// ---- My Progress screen ----

let previousScreenBeforeProgress = "select";

document.getElementById("btn-open-progress").addEventListener("click", () => {
  const active = Object.entries(screens).find(([, el]) => el.classList.contains("active"));
  previousScreenBeforeProgress = active ? active[0] : "select";
  showScreen("progress");
  loadAnalytics();
});

document.getElementById("btn-close-progress").addEventListener("click", () => {
  showScreen(previousScreenBeforeProgress);
});

const btnRescanFeedback = document.getElementById("btn-rescan-feedback");
const progressStatus = document.getElementById("progress-status");

btnRescanFeedback.addEventListener("click", async () => {
  btnRescanFeedback.disabled = true;
  progressStatus.hidden = false;
  progressStatus.textContent = "Scanning pipeline/inputs/feedback/ for new files… this can take a minute if there are several.";
  try {
    const res = await fetch(`${BASE_PATH}api/analytics/rescan-feedback`, { method: "POST" });
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error) throw new Error(data.error || "Rescan failed");
    progressStatus.textContent = data.newly_parsed.length
      ? `Parsed ${data.newly_parsed.length} new file(s): ${data.newly_parsed.join(", ")}`
      : "No new feedback files found.";
    await loadAnalytics();
  } catch (e) {
    progressStatus.textContent = "⚠ " + e.message;
  } finally {
    btnRescanFeedback.disabled = false;
  }
});

async function loadAnalytics() {
  const res = await fetch(`${BASE_PATH}api/analytics`);
  const data = await parseJsonResponse(res);
  renderTimelineChart(data.timeline);
  renderDomainWeakness(data.domain_weakness);
  renderWeaknessList(data.weaknesses);
}

function renderTimelineChart(timeline) {
  const svg = document.getElementById("timeline-chart");
  const emptyMsg = document.getElementById("timeline-empty");
  svg.innerHTML = "";

  const allPoints = [...timeline.peer, ...timeline.app];
  if (allPoints.length === 0) {
    emptyMsg.hidden = false;
    return;
  }
  emptyMsg.hidden = true;

  const dates = allPoints.map((p) => new Date(p.date).getTime());
  const minDate = Math.min(...dates);
  const maxDate = Math.max(...dates);
  const dateSpan = Math.max(maxDate - minDate, 1);

  const PAD_L = 36, PAD_R = 12, PAD_T = 14, PAD_B = 24;
  const W = 600, H = 220;
  const plotW = W - PAD_L - PAD_R;
  const plotH = H - PAD_T - PAD_B;

  const x = (dateMs) => PAD_L + ((dateMs - minDate) / dateSpan) * plotW;
  const y = (score) => PAD_T + (1 - score / 100) * plotH;

  const ns = "http://www.w3.org/2000/svg";
  function el(tag, attrs) {
    const e = document.createElementNS(ns, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    return e;
  }

  // gridlines at 0/50/100%
  for (const pct of [0, 50, 100]) {
    const gy = y(pct);
    svg.appendChild(el("line", { x1: PAD_L, x2: W - PAD_R, y1: gy, y2: gy, class: "chart-gridline" }));
    const label = el("text", { x: 4, y: gy + 4, class: "chart-axis-label" });
    label.textContent = `${pct}%`;
    svg.appendChild(label);
  }

  function drawSeries(points, className) {
    if (points.length === 0) return;
    const sorted = [...points].sort((a, b) => new Date(a.date) - new Date(b.date));
    if (sorted.length > 1) {
      const d = sorted
        .map((p, i) => `${i === 0 ? "M" : "L"} ${x(new Date(p.date).getTime())} ${y(p.score)}`)
        .join(" ");
      svg.appendChild(el("path", { d, class: `chart-line ${className}` }));
    }
    for (const p of sorted) {
      const circle = el("circle", {
        cx: x(new Date(p.date).getTime()),
        cy: y(p.score),
        r: 4,
        class: `chart-dot ${className}`,
      });
      const title = document.createElementNS(ns, "title");
      title.textContent = `${p.date} — ${p.label} — ${p.score}%`;
      circle.appendChild(title);
      svg.appendChild(circle);
    }
  }

  drawSeries(timeline.peer, "peer");
  drawSeries(timeline.app, "app");

  const startLabel = el("text", { x: PAD_L, y: H - 6, class: "chart-axis-label" });
  startLabel.textContent = new Date(minDate).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  svg.appendChild(startLabel);
  const endLabel = el("text", { x: W - PAD_R, y: H - 6, class: "chart-axis-label", "text-anchor": "end" });
  endLabel.textContent = new Date(maxDate).toLocaleDateString(undefined, { month: "short", day: "numeric" });
  svg.appendChild(endLabel);
}

function renderDomainWeakness(weakness) {
  const container = document.getElementById("domain-weakness-bars");
  container.innerHTML = "";
  const entries = Object.entries(weakness).sort((a, b) => b[1] - a[1]);
  if (entries.length === 0) {
    container.innerHTML = '<p class="subtle">No domain data yet.</p>';
    return;
  }
  for (const [domain, score] of entries) {
    const pct = Math.round(score * 100);
    const row = document.createElement("div");
    row.className = "weakness-bar-row";
    const label = document.createElement("span");
    label.className = "weakness-bar-label";
    label.textContent = titleCase(domain);
    const track = document.createElement("div");
    track.className = "weakness-bar-track";
    const fill = document.createElement("div");
    fill.className = "weakness-bar-fill";
    fill.style.width = `${pct}%`;
    fill.classList.add(pct >= 50 ? "danger" : pct >= 30 ? "warn" : "good");
    track.appendChild(fill);
    const value = document.createElement("span");
    value.className = "weakness-bar-value";
    value.textContent = `${pct}%`;
    row.appendChild(label);
    row.appendChild(track);
    row.appendChild(value);
    container.appendChild(row);
  }
}

function renderWeaknessList(weaknesses) {
  const container = document.getElementById("weakness-list");
  container.innerHTML = "";
  if (weaknesses.length === 0) {
    container.innerHTML = '<p class="subtle">Nothing logged yet.</p>';
    return;
  }
  for (const w of weaknesses) {
    const item = document.createElement("div");
    item.className = "weakness-item";
    const meta = document.createElement("div");
    meta.className = "weakness-item-meta";
    meta.textContent = `${w.source === "peer" ? "👥 Peer" : "📱 App"} · ${w.date}${w.topic ? " · " + w.topic : ""}`;
    const text = document.createElement("div");
    text.textContent = w.text;
    item.appendChild(meta);
    item.appendChild(text);
    container.appendChild(item);
  }
}

// ---- Consultation / Checklist Helper tabs ----

const tabBtnConsultation = document.getElementById("tab-btn-consultation");
const tabBtnTasks = document.getElementById("tab-btn-tasks");
const tabBtnChecklist = document.getElementById("tab-btn-checklist");
const tabBtnMedia = document.getElementById("tab-btn-media");
const tabConsultation = document.getElementById("tab-consultation");
const tabTasks = document.getElementById("tab-tasks");
const tabChecklist = document.getElementById("tab-checklist");
const tabMedia = document.getElementById("tab-media");

tabBtnConsultation.addEventListener("click", () => switchTab("consultation"));
tabBtnTasks.addEventListener("click", () => switchTab("tasks"));
tabBtnChecklist.addEventListener("click", () => switchTab("checklist"));
tabBtnMedia.addEventListener("click", () => switchTab("media"));

function switchTab(name) {
  tabBtnConsultation.classList.toggle("active", name === "consultation");
  tabBtnTasks.classList.toggle("active", name === "tasks");
  tabBtnChecklist.classList.toggle("active", name === "checklist");
  tabBtnMedia.classList.toggle("active", name === "media");
  tabConsultation.classList.toggle("active", name === "consultation");
  tabTasks.classList.toggle("active", name === "tasks");
  tabChecklist.classList.toggle("active", name === "checklist");
  tabMedia.classList.toggle("active", name === "media");
}

// ---- Checklist Helper ----

state.checklists = []; // [{...checklist, _expandedIndex: number|null}]
state.showingFullChecklistLibrary = false;
state.currentChecklistCaseId = null;

const checklistHelperHint = document.getElementById("checklist-helper-hint");
const btnShowFullLibrary = document.getElementById("btn-show-full-library");

async function loadChecklistHelper(caseId) {
  state.currentChecklistCaseId = caseId;
  state.showingFullChecklistLibrary = false;
  await _fetchAndRenderChecklists();
}

async function _fetchAndRenderChecklists() {
  const caseId = state.currentChecklistCaseId;
  if (!caseId) return;
  const url = state.showingFullChecklistLibrary
    ? `${BASE_PATH}api/checklists`
    : `${BASE_PATH}api/checklists/relevant/${caseId}`;
  try {
    const res = await fetch(url);
    const data = await parseJsonResponse(res);
    state.checklists = (Array.isArray(data) ? data : []).map((cl) => ({ ...cl, _expandedIndex: null }));
    checklistHelperHint.textContent = state.showingFullChecklistLibrary
      ? "Full library — not filtered to this station."
      : "Matched to this station — auto-ticked as you talk.";
    btnShowFullLibrary.textContent = state.showingFullChecklistLibrary ? "🎯 Matched only" : "📚 Full library";
    renderChecklistHelperList();
  } catch (e) {
    console.error("Failed to load checklist helper:", e);
  }
}

btnShowFullLibrary.addEventListener("click", () => {
  state.showingFullChecklistLibrary = !state.showingFullChecklistLibrary;
  _fetchAndRenderChecklists();
});

// Items are recursive: a node is either a plain string (leaf, no letter/children) or
// {label, letter?, items?}. Both checklist `type`s share this same shape — "mnemonic" just
// means the top level renders as click-to-expand letter tiles instead of an always-open tree.

function _nodeLabel(node) {
  return typeof node === "string" ? node : node.label;
}
function _nodeLetter(node) {
  return typeof node === "object" ? node.letter : null;
}
function _nodeChildren(node) {
  return typeof node === "object" ? node.items || [] : [];
}

// Generic instructional/filler words that show up in almost every checklist item regardless of
// its actual clinical content — excluded so a match requires an actually distinctive word, not
// just incidental overlap with normal consultation phrasing (this was a big source of bogus
// ticks: e.g. "assess", "history", "management" appear in nearly every item everywhere).
const CHECKLIST_STOPWORDS = new Set([
  "with", "that", "this", "from", "have", "assess", "assesses", "assessing", "review", "reviews",
  "reviewing", "history", "management", "manage", "manages", "managing", "patient", "patients",
  "consider", "considers", "considering", "discuss", "discusses", "discussing", "appropriate",
  "appropriately", "relevant", "further", "including", "include", "includes", "during", "after",
  "before", "their", "about", "which", "should", "would", "could", "there", "these", "those",
  "other", "using", "based", "level", "levels", "check", "checks", "checking", "asks", "asked",
  "asking", "identify", "identifies", "identifying", "explain", "explains", "explaining",
  "explore", "explores", "exploring", "establish", "establishes", "establishing", "takes", "take",
  "taking", "performs", "perform", "performing", "confirms", "confirm", "confirming", "provides",
  "provide", "providing", "ensures", "ensure", "ensuring", "clearly", "briefly", "clinical",
  "general", "specific", "information", "understanding", "understands", "important", "necessary",
]);

function _itemKeywords(text) {
  const words = (text || "").toLowerCase().match(/[a-z]{4,}/g) || [];
  return words.filter((w) => !CHECKLIST_STOPWORDS.has(w));
}

function _isTicked(text) {
  const transcript = state.candidateTranscriptText || "";
  const keywords = _itemKeywords(text);
  return keywords.length > 0 && keywords.some((kw) => transcript.includes(kw));
}

// Once the first LLM-verified pass lands (app/checklist_ticking.py, re-run on the full
// transcript after every candidate turn), it becomes the sole source of truth — it can correct
// a false positive, unlike the keyword heuristic, which only ever accumulated and could never
// un-tick. Before that first pass arrives (the first second or two of a station), fall back to
// the instant keyword heuristic so the UI isn't blank.
function _nodeTicked(node) {
  if (state.hasLlmTickVerification) {
    const label = _nodeLabel(node);
    if (label && state.llmTickedLabels.has(label)) return true;
    return _nodeChildren(node).some(_nodeTicked);
  }
  if (_isTicked(_nodeLabel(node))) return true;
  return _nodeChildren(node).some(_nodeTicked);
}

// Top-level generation-time relevance flagging (case.checklist_refs, see app/checklist_match.py):
// an empty relevantLabels list means the whole checklist applies evenly (nothing dimmed).
function _nodeIsRelevant(node, relevantLabels) {
  if (!relevantLabels || !relevantLabels.length) return true;
  const letter = _nodeLetter(node);
  const label = _nodeLabel(node);
  return relevantLabels.includes(letter) || relevantLabels.includes(label);
}

function updateChecklistTicks() {
  if (!state.checklists.length) return;
  renderChecklistHelperList();
}

function renderItemTree(items, container, depth, relevantLabels) {
  for (const node of items) {
    const label = _nodeLabel(node);
    const letter = _nodeLetter(node);
    const children = _nodeChildren(node);
    const ticked = _nodeTicked(node);
    // Generation-time relevance flagging only applies to top-level items (see
    // app/checklist_match.py) — deeper nodes are never dimmed.
    const relevant = depth > 0 || _nodeIsRelevant(node, relevantLabels);

    const row = document.createElement("div");
    row.className = "tree-item" + (ticked ? " ticked" : "") + (relevant ? "" : " dimmed");
    row.style.marginLeft = `${depth * 14}px`;

    if (letter) {
      const tag = document.createElement("span");
      tag.className = "tree-letter-tag";
      tag.textContent = letter;
      row.appendChild(tag);
    }
    const text = document.createElement("span");
    text.textContent = label || "(not filled in yet — click ✏️ to edit)";
    row.appendChild(text);
    container.appendChild(row);

    if (children.length) {
      renderItemTree(children, container, depth + 1, relevantLabels);
    }
  }
}

function renderChecklistHelperList() {
  const container = document.getElementById("checklist-helper-list");
  container.innerHTML = "";

  state.checklists.forEach((cl) => {
    const card = document.createElement("div");
    card.className = "checklist-card";

    const header = document.createElement("div");
    header.className = "checklist-card-header";
    const name = document.createElement("span");
    name.className = "checklist-card-name";
    name.textContent = cl.name;
    const editBtn = document.createElement("button");
    editBtn.className = "checklist-card-edit";
    editBtn.textContent = "✏️";
    editBtn.title = "Edit this checklist";
    editBtn.addEventListener("click", () => openChecklistEditor(cl));
    header.appendChild(name);
    header.appendChild(editBtn);
    card.appendChild(header);

    if (cl.type === "mnemonic") {
      const row = document.createElement("div");
      row.className = "letter-row";
      cl.items.forEach((item, itemIndex) => {
        const tile = document.createElement("button");
        tile.type = "button";
        tile.className = "letter-tile" + (_nodeTicked(item) ? " ticked" : "") + (cl._expandedIndex === itemIndex ? " expanded" : "") + (_nodeIsRelevant(item, cl.relevant_labels) ? "" : " dimmed");
        tile.textContent = _nodeLetter(item) || "?";
        tile.addEventListener("click", () => {
          cl._expandedIndex = cl._expandedIndex === itemIndex ? null : itemIndex;
          renderChecklistHelperList();
        });
        row.appendChild(tile);
      });
      card.appendChild(row);

      if (cl._expandedIndex !== null && cl.items[cl._expandedIndex]) {
        const item = cl.items[cl._expandedIndex];
        const exp = document.createElement("div");
        exp.className = "letter-expansion";
        exp.textContent = _nodeLabel(item) || "(not filled in yet — click ✏️ to edit)";
        card.appendChild(exp);

        const children = _nodeChildren(item);
        if (children.length) {
          const treeWrap = document.createElement("div");
          treeWrap.className = "item-tree";
          renderItemTree(children, treeWrap, 0);
          card.appendChild(treeWrap);
        }
      }
    } else {
      // structured: always-expanded tree, no click needed
      const treeWrap = document.createElement("div");
      treeWrap.className = "item-tree";
      renderItemTree(cl.items, treeWrap, 0, cl.relevant_labels);
      card.appendChild(treeWrap);
    }

    container.appendChild(card);
  });
}

// ---- Checklist edit modal ----

const checklistEditModal = document.getElementById("checklist-edit-modal");
const checklistEditTextarea = document.getElementById("checklist-edit-textarea");
const checklistEditStatus = document.getElementById("checklist-edit-status");
let editingChecklistId = null;
let isNewChecklist = false;

function openChecklistEditor(checklist) {
  editingChecklistId = checklist.id;
  isNewChecklist = false;
  checklistEditTextarea.value = JSON.stringify(checklist, null, 2);
  checklistEditStatus.hidden = true;
  checklistEditModal.hidden = false;
}

document.getElementById("btn-reload-checklists").addEventListener("click", async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  try {
    await fetch(`${BASE_PATH}api/checklists/reload`, { method: "POST" });
    if (state.currentCaseId) await loadChecklistHelper(state.currentCaseId);
  } catch (err) {
    console.error("Reload failed:", err);
  } finally {
    btn.disabled = false;
  }
});

document.getElementById("btn-new-checklist").addEventListener("click", () => {
  editingChecklistId = null;
  isNewChecklist = true;
  checklistEditTextarea.value = JSON.stringify(
    {
      id: "my_new_checklist",
      name: "My New Checklist",
      type: "mnemonic",
      trigger_keywords: ["keyword1", "keyword2"],
      items: [{ letter: "A", label: "...", items: ["optional nested sub-item", "another one"] }],
    },
    null,
    2
  );
  checklistEditStatus.hidden = true;
  checklistEditModal.hidden = false;
});

document.getElementById("btn-checklist-cancel").addEventListener("click", () => {
  checklistEditModal.hidden = true;
});

document.getElementById("btn-checklist-save").addEventListener("click", async () => {
  let parsed;
  try {
    parsed = JSON.parse(checklistEditTextarea.value);
  } catch (e) {
    checklistEditStatus.hidden = false;
    checklistEditStatus.textContent = "⚠ Invalid JSON: " + e.message;
    return;
  }
  try {
    const res = await fetch(`${BASE_PATH}api/checklists/${encodeURIComponent(parsed.id)}`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(parsed),
    });
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error) throw new Error(data.error || "Save failed");
    checklistEditModal.hidden = true;
    if (state.currentCaseId) loadChecklistHelper(state.currentCaseId);
  } catch (e) {
    checklistEditStatus.hidden = false;
    checklistEditStatus.textContent = "⚠ " + e.message;
  }
});

document.getElementById("btn-checklist-delete").addEventListener("click", async () => {
  if (!editingChecklistId || isNewChecklist) {
    checklistEditModal.hidden = true;
    return;
  }
  if (!confirm(`Delete "${editingChecklistId}"? This can't be undone.`)) return;
  try {
    await fetch(`${BASE_PATH}api/checklists/${encodeURIComponent(editingChecklistId)}`, { method: "DELETE" });
    checklistEditModal.hidden = true;
    if (state.currentCaseId) loadChecklistHelper(state.currentCaseId);
  } catch (e) {
    checklistEditStatus.hidden = false;
    checklistEditStatus.textContent = "⚠ " + e.message;
  }
});

// ---- Checklist drills (standalone recall training — see app/drills.py) ----
//
// Flow per drill: context question → rattle off what you recall, by voice or typing → items tick
// off live on a row of hidden Wordle-style tiles (a tile flips green, showing its letter, as soon
// as you've named that item) → get everything and it auto-advances; otherwise Done shows the
// AI-marked results (tap to flip any it misjudged) → Next. Skip also shows the answers first, so
// you see exactly what you missed, and counts the unrecalled items as misses.
//
// Live marking re-sends the FULL answer so far after each finalised spoken segment (never the
// flickering partial transcript) and keeps the union of everything credited, so a re-mark never
// un-ticks a tile mid-drill — except after you edit the box, which re-marks from scratch.
// Hints: the first press puts the letters on the tiles; after that, tapping a tile (or "Reveal
// next") reveals that item. Scoring: anything you'd named BEFORE opening the hint still counts;
// items named after it, or revealed, are misses. The attempt is recorded on Next/auto-advance.

const drill = {
  current: null,        // payload from /api/drills/next
  skeleton: false,      // letters shown on the tiles
  revealed: new Set(),  // item indices revealed via tile
  recalled: new Set(),  // item indices credited by live marking (union across re-marks)
  implied: new Set(),   // item indices only entailed by the answer, not stated — half credit
  preHintImplied: new Set(),
  review: null,         // post-results coaching: {coaching: {index: note}, guesses: {quote: {verdict, note}}}
  acronymOk: false,
  preHint: new Set(),   // item indices already credited when the hint was opened — these still count
  preHintAcronym: false,
  parts: new Map(),     // compound items: item index -> Set of part indices named
  preHintParts: new Map(),
  results: null,        // built when the drill finishes — see _buildResults
  skipped: false,
  finishing: false,
  grading: false,       // a live mark request is in flight
  gradeDirty: false,    // answer changed while it was in flight — re-mark when it lands
  gradedBy: null,
  typingTimer: null,
  recent: [],
  prefetch: null,       // Promise of the next payload
  prefetchGroup: null,  // _planKey of the request the prefetch was made for
  burst: null,          // grilling breakout in progress: {group, from, idx, len}
  sinceBreakout: 0,     // checklist drills shown since the last breakout
  session: { done: 0, correct: 0, total: 0 },
  stats: null,
};

const drillEls = {
  group: document.getElementById("drill-group"),
  sessionScore: document.getElementById("drill-session-score"),
  statsPanel: document.getElementById("drill-stats-panel"),
  loading: document.getElementById("drill-loading"),
  error: document.getElementById("drill-error"),
  body: document.getElementById("drill-body"),
  groupBadge: document.getElementById("drill-group-badge"),
  sourceBadge: document.getElementById("drill-source-badge"),
  sourceBtns: document.querySelectorAll(".drill-source-btn"),
  facet: document.getElementById("drill-facet"),
  resultCase: document.getElementById("drill-result-case"),
  count: document.getElementById("drill-count"),
  prompt: document.getElementById("drill-prompt"),
  scope: document.getElementById("drill-scope"),
  btnFlag: document.getElementById("btn-drill-flag"),
  btnEdit: document.getElementById("btn-drill-edit"),
  image: document.getElementById("drill-image"),
  resultExplain: document.getElementById("drill-result-explain"),
  breakouts: document.getElementById("drill-breakouts"),
  answerPhase: document.getElementById("drill-answer-phase"),
  tiles: document.getElementById("drill-tiles"),
  ticked: document.getElementById("drill-ticked"),
  tileNote: document.getElementById("drill-tile-note"),
  acronymRow: document.getElementById("drill-acronym-row"),
  acronym: document.getElementById("drill-acronym"),
  answer: document.getElementById("drill-answer"),
  btnMic: document.getElementById("btn-drill-mic"),
  micStatus: document.getElementById("drill-mic-status"),
  voiceCmds: document.getElementById("drill-voice-cmds"),
  btnSkip: document.getElementById("btn-drill-skip"),
  btnHint: document.getElementById("btn-drill-hint"),
  btnCheck: document.getElementById("btn-drill-check"),
  resultPhase: document.getElementById("drill-result-phase"),
  resultTitle: document.getElementById("drill-result-title"),
  resultScore: document.getElementById("drill-result-score"),
  resultItems: document.getElementById("drill-result-items"),
  resultBreakdown: document.getElementById("drill-result-breakdown"),
  resultGuesses: document.getElementById("drill-result-guesses"),
  resultNote: document.getElementById("drill-result-note"),
  btnNext: document.getElementById("btn-drill-next"),
};

let previousScreenBeforeDrills = "select";

async function openDrills() {
  const active = Object.entries(screens).find(([, el]) => el.classList.contains("active"));
  if (active && active[0] !== "drills") previousScreenBeforeDrills = active[0];
  showScreen("drills");
  fetch(`${BASE_PATH}api/drills/warm`, { method: "POST" }).catch(() => {});
  // Voice is on by default every time you open drills (the toggle only turns it off until you
  // leave), and stays on across drills — only the transcription session is swapped per drill.
  drillMic.wanted = true;
  _renderDrillMicToggle();
  startDrillMic();
  loadDrillDaily();
  // Stats first on the very first open: it populates the topic select (incl. the remembered
  // topic), which the first /next request needs.
  if (!drill.current) {
    drillEls.body.hidden = true;
    drillEls.loading.hidden = false;
    await loadDrillStats();
    loadNextDrill();
  } else {
    loadDrillStats();
  }
}

document.getElementById("btn-open-drills").addEventListener("click", openDrills);
document.getElementById("btn-open-drills-card").addEventListener("click", openDrills);
document.getElementById("btn-close-drills").addEventListener("click", () => showScreen(previousScreenBeforeDrills));

try {
  drill.savedGroup = localStorage.getItem("osce_drill_group") || "";
} catch {}

// Source: your own checklists, station extras (marking-checklist content beyond them), or a mix.
drill.source = "mix";
try { drill.source = localStorage.getItem("osce_drill_source") || "mix"; } catch {}

function _renderDrillSource() {
  drillEls.sourceBtns.forEach((b) => b.classList.toggle("active", b.dataset.source === drill.source));
  // Breakouts only interleave with checklist drills — meaningless in Grilling or Full exams.
  drillEls.breakouts.closest("label").hidden = ["grill", "full", "rapid", "frame", "emerg", "cond", "hx", "abx", "peds", "wh", "final"].includes(drill.source);
  drillEls.facet.hidden = drill.source !== "cond";
}
// 📚 Conditions: which kind of card (symptoms & signs, differentials, investigations, management).
try { drillEls.facet.value = localStorage.getItem("osce_drill_facet") || ""; } catch {}
drillEls.facet.addEventListener("change", () => {
  try { localStorage.setItem("osce_drill_facet", drillEls.facet.value); } catch {}
  loadNextDrill();
});
_renderDrillSource();
drillEls.sourceBtns.forEach((b) => b.addEventListener("click", () => {
  if (drill.source === b.dataset.source) return;
  drill.source = b.dataset.source;
  try { localStorage.setItem("osce_drill_source", drill.source); } catch {}
  _renderDrillSource();
  _resetBreakouts();
  loadNextDrill(); // abandons the current drill unrecorded, same as switching topic
}));

// Grilling breakouts: every BREAKOUT_EVERY checklist drills, a burst of BURST_LEN grilling
// questions from the topic you were just drilling (the server picks which grilling group fits
// it, and the whole burst stays in that group). Off in the pure Grilling source.
const BREAKOUT_EVERY = 3;
const BURST_LEN = 4;
drill.breakoutsOn = true;
try { drill.breakoutsOn = localStorage.getItem("osce_drill_breakouts") !== "false"; } catch {}
drillEls.breakouts.checked = drill.breakoutsOn;
drillEls.breakouts.addEventListener("change", () => {
  drill.breakoutsOn = drillEls.breakouts.checked;
  try { localStorage.setItem("osce_drill_breakouts", drill.breakoutsOn); } catch {}
  _resetBreakouts(); // the prefetched next drill may have been planned the other way
});

function _resetBreakouts() {
  drill.burst = null;
  drill.sinceBreakout = 0;
  drill.prefetch = null;
}

function _canBreakOut(group) {
  const g = drill.stats && drill.stats.grill;
  if (!g || !g.units) return false;
  const targets = g.breakout_groups[group];
  return targets ? targets.length > 0 : Boolean(g.groups[group]);
}

// What the next request should be. Pure: the burst state only advances once the planned drill
// is actually shown (renderDrill), so a prefetch made for a plan is still valid when used.
function _planNext() {
  const cur = drill.current;
  const sel = drillEls.group.value || null;
  if (drill.forceUnitId) return { source: drill.source, group: sel, breakoutFrom: null, burst: null, unitId: drill.forceUnitId };
  if (drill.source === "grill") return { source: "grill", group: sel, breakoutFrom: null, burst: null };
  if (drill.burst && drill.burst.idx < drill.burst.len) {
    return { source: "grill", group: drill.burst.group, breakoutFrom: null,
             burst: { ...drill.burst, idx: drill.burst.idx + 1 } };
  }
  if (drill.breakoutsOn && !["full", "rapid", "frame", "emerg", "cond", "hx", "abx", "peds", "wh", "final"].includes(drill.source) && cur && !["grill", "full", "rapid", "frame", "emerg", "cond", "abx", "img"].includes(cur.source)
      && drill.sinceBreakout >= BREAKOUT_EVERY
      && _canBreakOut(cur.group)) {
    return { source: "grill", group: null, breakoutFrom: cur.group,
             burst: { group: null, from: cur.group, idx: 1, len: BURST_LEN } };
  }
  return { source: drill.source, group: sel, breakoutFrom: null, burst: null };
}

function _planKey(plan) {
  return JSON.stringify([plan.source, plan.group, plan.breakoutFrom, plan.unitId || null, _planFacet(plan)]);
}

function _planFacet(plan) {
  return plan.source === "cond" ? drillEls.facet.value || null : null;
}

drillEls.group.addEventListener("change", () => {
  try { localStorage.setItem("osce_drill_group", drillEls.group.value); } catch {}
  _resetBreakouts();
  if (!drillEls.statsPanel.hidden) renderDrillStats(); // the trend follows the topic
  // Switching topic mid-drill abandons the current one unrecorded rather than counting it.
  loadNextDrill();
});

async function loadDrillStats() {
  try {
    const res = await fetch(`${BASE_PATH}api/drills/stats?tz=${encodeURIComponent(_timeZone())}`);
    drill.stats = await parseJsonResponse(res);
  } catch (e) {
    console.error("Failed to load drill stats:", e);
    return;
  }
  const current = drillEls.group.options.length > 1 ? drillEls.group.value : drill.savedGroup || "";
  drillEls.group.innerHTML = '<option value="">All topics (related drills follow each other)</option>';
  for (const g of drill.stats.groups) {
    const opt = document.createElement("option");
    opt.value = g;
    opt.textContent = g;
    drillEls.group.appendChild(opt);
  }
  drillEls.group.value = drill.stats.groups.includes(current) ? current : "";
  if (!drillEls.statsPanel.hidden) renderDrillStats();
}

document.getElementById("btn-drill-stats").addEventListener("click", () => {
  drillEls.statsPanel.hidden = !drillEls.statsPanel.hidden;
  if (!drillEls.statsPanel.hidden) renderDrillStats();
});

// Collapsible sections of the Stats panel. Open/closed is remembered per section (and survives
// the re-render after every drill), so the plot can stay up while the rest stays folded away.
const STATS_SECTIONS_DEFAULT = { overview: true, trend: true, banks: false, weakest: false, flags: false };
drill.statsOpen = { ...STATS_SECTIONS_DEFAULT };
try { Object.assign(drill.statsOpen, JSON.parse(localStorage.getItem("osce_drill_stats_open") || "{}")); } catch {}

function _statsSection(key, title, hint = "") {
  const det = document.createElement("details");
  det.className = "drill-stats-section";
  det.dataset.section = key;
  det.open = !!drill.statsOpen[key];
  const sum = document.createElement("summary");
  const t = document.createElement("span");
  t.className = "drill-stats-section-title";
  t.textContent = title;
  const h = document.createElement("span");
  h.className = "drill-stats-section-hint";
  h.textContent = hint;
  sum.append(t, h);
  const body = document.createElement("div");
  body.className = "drill-stats-section-body";
  det.append(sum, body);
  det.addEventListener("toggle", () => {
    drill.statsOpen[key] = det.open;
    try { localStorage.setItem("osce_drill_stats_open", JSON.stringify(drill.statsOpen)); } catch {}
    if (key === "trend" && det.open && drill.trendData) {
      // Drawn at the width it had when folded — redraw now that it can be measured.
      const plot = body.querySelector(".drill-trend-plot");
      if (plot) _drawTrend(plot, body.querySelector(".drill-trend-caption"), body.querySelector(".drill-trend-legend"));
    }
  });
  return { det, body };
}

function renderDrillStats() {
  const s = drill.stats;
  const panel = drillEls.statsPanel;
  panel.innerHTML = "";
  if (!s) return;

  const q = s.srs;
  const overview = _statsSection("overview", "Overview",
    q ? `${q.due} due · ${Math.min(q.new_today, q.new_quota)}/${q.new_quota} new today` : "");
  const head = document.createElement("div");
  head.className = "drill-stats-head";
  head.innerHTML = `
    <div><span class="drill-stat-value">${s.overall_accuracy ?? "–"}${s.overall_accuracy != null ? "%" : ""}</span><span class="drill-stat-label">avg score</span></div>
    <div><span class="drill-stat-value">${s.units_attempted}/${s.units_total}</span><span class="drill-stat-label">drills tried</span></div>
    <div><span class="drill-stat-value">${s.total_attempts}</span><span class="drill-stat-label">attempts</span></div>`;
  overview.body.appendChild(head);
  if (q) {
    // Spaced repetition: what's due, and today's pace through never-seen cards.
    const srsLine = document.createElement("p");
    srsLine.className = "drill-stats-srs";
    const days = Math.max(0, Math.round(q.days_left));
    srsLine.innerHTML = `<strong>${q.due}</strong> due now · <strong>${Math.min(q.new_today, q.new_quota)}/${q.new_quota}</strong> new today`
      + ` · ${q.unseen} never seen · ${days} day${days === 1 ? "" : "s"} to the exam`;
    srsLine.title = "Spaced repetition: due reviews come first; never-seen drills are fed in at a daily pace "
      + "that gets through all of them before your exam date (⚙ Settings).";
    overview.body.appendChild(srsLine);
  }
  panel.appendChild(overview.det);

  const trend = _statsSection("trend", "Score trend");
  trend.body.appendChild(_trendSection());
  panel.appendChild(trend.det);

  const banks = _statsSection("banks", "Question banks",
    [s.rapid && `${s.rapid.units} Rx`, s.grill && `${s.grill.units} grilling`, s.extras && `${s.extras.units} extras`,
     s.emerg && s.emerg.units && `${s.emerg.units} emergencies`, s.cond && s.cond.units && `${s.cond.units} condition cards`,
     s.abx && s.abx.units && `${s.abx.units} antibiotic cards`]
      .filter(Boolean).join(" · "));
  if (s.extras) {
    const ex = document.createElement("p");
    ex.className = "subtle drill-stats-sub";
    const b = s.extras.build;
    ex.textContent = `Station extras: ${s.extras.units} drills from your stations' marking checklists`
      + (b.running ? ` (still building — ${b.done}/${b.total} stations)` : "") + ".";
    banks.body.appendChild(ex);
  }
  if (s.grill) {
    const gp = document.createElement("p");
    gp.className = "subtle drill-stats-sub";
    gp.textContent = s.grill.units
      ? `Grilling: ${s.grill.units} examiner questions across ${Object.keys(s.grill.groups).length} topics.`
      : "Grilling: no questions built yet (python -m pipeline.build_grilling).";
    banks.body.appendChild(gp);
  }
  if (s.rapid) {
    const rp = document.createElement("p");
    rp.className = "subtle drill-stats-sub";
    rp.textContent = `Rx: ${s.rapid.units} web source-checked cards (first-line, ATHLETICS and reverse).`;
    banks.body.appendChild(rp);
  }
  panel.appendChild(banks.det);

  const weakest = _statsSection("weakest", "Weakest drills", s.weakest.length ? `${Math.min(15, s.weakest.length)} shown` : "");
  const sub = document.createElement("p");
  sub.className = "subtle drill-stats-sub";
  sub.textContent = s.weakest.length
    ? "Weakest first (recent attempts count most)."
    : "No attempts yet — do a few drills and your weakest checklists will show here.";
  weakest.body.appendChild(sub);

  const list = document.createElement("ul");
  list.className = "drill-stats-list";
  for (const row of s.weakest.slice(0, 15)) {
    const li = document.createElement("li");
    const label = document.createElement("span");
    label.className = "drill-stats-title";
    label.textContent = (SOURCE_ICON[row.source] || "") + row.title;
    label.title = row.title;
    const bar = document.createElement("span");
    bar.className = "drill-stats-bar";
    const fill = document.createElement("span");
    fill.className = "drill-stats-fill " + scoreClass(row.accuracy);
    fill.style.width = `${Math.max(row.accuracy, 2)}%`;
    bar.appendChild(fill);
    const pct = document.createElement("span");
    pct.className = "drill-stats-pct";
    pct.textContent = `${row.accuracy}% · ${row.attempts}×`;
    if (row.band) pct.prepend(_bandChip(row.band));
    li.append(label, bar, pct);
    list.appendChild(li);
  }
  weakest.body.appendChild(list);
  panel.appendChild(weakest.det);

  const flags = _statsSection("flags", "Your flags");
  flags.det.hidden = true; // shown once there are flags to list
  panel.appendChild(flags.det);
  renderDrillFlags(flags.body, flags.det);
}

const FLAG_RESOLUTION = {
  replaced: "✓ Rewritten", removed: "✓ Removed", revised: "✓ Card revised", retired: "✓ Card retired",
  split: "✓ Split into cards by context", rewritten: "✓ Question rewritten with context",
  kept: "Kept — judged fair", logged: "Logged",
};

// Your flags and what the repair did — the human-in-the-loop record.
async function renderDrillFlags(panel, section) {
  let flags;
  try {
    flags = await parseJsonResponse(await fetch(`${BASE_PATH}api/drills/flags`));
  } catch (e) {
    return;
  }
  if (!Array.isArray(flags) || !flags.length || drillEls.statsPanel.hidden || !panel.isConnected) return;
  section.hidden = false;
  section.querySelector(".drill-stats-section-hint").textContent = `${flags.length} recent`;
  const h = document.createElement("p");
  h.className = "subtle drill-stats-sub";
  h.textContent = "Your flags — what was fixed, and the rules it taught the question writer:";
  const ul = document.createElement("ul");
  ul.className = "drill-flags-list";
  for (const f of flags.slice(0, 10)) {
    const li = document.createElement("li");
    const res = document.createElement("span");
    res.className = "flag-res";
    res.textContent = f.status === "pending" ? "⏳ Repairing…" : f.status === "failed" ? "⚠ Repair failed"
      : FLAG_RESOLUTION[f.resolution] || f.resolution || "Logged";
    li.append(res, document.createTextNode(f.title));
    const q = document.createElement("div");
    q.className = "flag-q";
    q.textContent = `“${f.prompt}”` + (f.comment ? ` — you said: ${f.comment}` : "");
    li.appendChild(q);
    const o = f.outcome || {};
    if (o.reply) {
      // The repair's reply to you, with the sources it checked.
      const d = document.createElement("div");
      d.className = "flag-reply";
      d.textContent = o.reply;
      li.appendChild(d);
    } else if (o.diagnosis) {
      const d = document.createElement("div");
      d.textContent = o.diagnosis + (o.replacement ? ` New question: “${o.replacement}”` : o.question_changed ? ` New question: “${o.question}”` : "");
      li.appendChild(d);
    }
    for (const c of o.cards || []) {
      const d = document.createElement("div");
      d.className = "flag-card";
      d.textContent = `→ “${c.question}”`;
      li.appendChild(d);
    }
    if (o.citations && o.citations.length) {
      const d = document.createElement("div");
      d.className = "flag-cites";
      d.append("Sources: ");
      o.citations.forEach((c, k) => {
        if (k) d.append(" · ");
        const a = document.createElement("a");
        a.href = c.url; a.target = "_blank"; a.rel = "noopener noreferrer";
        try { a.textContent = new URL(c.url).hostname.replace(/^www\./, ""); } catch { a.textContent = c.title; }
        a.title = `${c.title}\n“${c.quote}”`;
        d.appendChild(a);
      });
      li.appendChild(d);
    }
    if (o.lesson) {
      const l = document.createElement("div");
      l.className = "flag-lesson";
      l.textContent = `Rule learnt: ${o.lesson}` + (o.rechecked_dropped ? ` (${o.rechecked_dropped} other question${o.rechecked_dropped === 1 ? "" : "s"} failed it and were replaced)` : "");
      li.appendChild(l);
    }
    ul.appendChild(li);
  }
  panel.append(h, ul);
}

// ---- Daily goal (progress bar under the drill header; goal set in ⚙ Settings) ----
const dailyEls = {
  wrap: document.getElementById("drill-daily"),
  label: document.getElementById("drill-daily-label"),
  pct: document.getElementById("drill-daily-pct"),
  bar: document.getElementById("drill-daily-bar"),
  fill: document.getElementById("drill-daily-fill"),
};
drill.daily = null; // {date, done, daily_goal} — `date` is today in the browser's time zone

function _timeZone() {
  try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch { return "UTC"; }
}

function _localDate(d = new Date()) {
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
}

async function loadDrillDaily() {
  try {
    const res = await fetch(`${BASE_PATH}api/drills/daily?tz=${encodeURIComponent(_timeZone())}`);
    drill.daily = await parseJsonResponse(res);
  } catch (e) {
    console.error("Failed to load daily drill count:", e);
    return;
  }
  renderDrillDaily();
}

// Counted locally the moment an attempt is recorded, so the bar moves without a round trip. Past
// midnight the server recount starts the new day.
function bumpDrillDaily() {
  if (!drill.daily) return;
  if (drill.daily.date !== _localDate()) { loadDrillDaily(); return; }
  drill.daily.done += 1;
  renderDrillDaily();
}

function renderDrillDaily() {
  const d = drill.daily;
  dailyEls.wrap.hidden = !d;
  if (!d) return;
  const goal = Math.max(1, d.daily_goal);
  const pct = Math.round((100 * d.done) / goal);
  const reached = d.done >= goal;
  dailyEls.wrap.classList.toggle("reached", reached);
  dailyEls.label.textContent = reached
    ? `✓ Daily goal reached · ${d.done} / ${goal} drills`
    : `Today · ${d.done} / ${goal} drills`;
  dailyEls.pct.textContent = `${pct}%`;
  dailyEls.fill.style.width = `${Math.min(100, pct)}%`;
  dailyEls.bar.setAttribute("aria-valuenow", String(Math.min(100, pct)));
}

// ---- ⚙ Settings ----
const settingsEls = {
  modal: document.getElementById("drill-settings-modal"),
  goal: document.getElementById("drill-settings-goal"),
  readback: document.getElementById("drill-settings-readback"),
  micClean: document.getElementById("drill-settings-mic-clean"),
  sounds: document.getElementById("drill-settings-sounds"),
  volume: document.getElementById("drill-settings-volume"),
  exam: document.getElementById("drill-settings-exam"),
  status: document.getElementById("drill-settings-status"),
  save: document.getElementById("btn-drill-settings-save"),
  cancel: document.getElementById("btn-drill-settings-cancel"),
};

function openDrillSettings() {
  settingsEls.goal.value = drill.daily ? drill.daily.daily_goal : 100;
  settingsEls.readback.value = drill.daily?.readback || "all";
  settingsEls.micClean.checked = _micProcessing();
  settingsEls.sounds.checked = _sfxOn();
  settingsEls.volume.value = String(_sfxVolume());
  settingsEls.exam.value = drill.daily?.exam_date || "";
  settingsEls.status.hidden = true;
  settingsEls.save.disabled = false;
  settingsEls.modal.hidden = false;
  settingsEls.goal.focus();
  settingsEls.goal.select();
}

function closeDrillSettings() {
  settingsEls.modal.hidden = true;
}

async function saveDrillSettings() {
  const goal = Number.parseInt(settingsEls.goal.value, 10);
  if (!Number.isFinite(goal) || goal < 1 || goal > 2000) {
    settingsEls.status.hidden = false;
    settingsEls.status.textContent = "Pick a whole number from 1 to 2000.";
    return;
  }
  settingsEls.save.disabled = true;
  try {
    const res = await fetch(`${BASE_PATH}api/drills/settings`, {
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ daily_goal: goal, readback: settingsEls.readback.value,
                             exam_date: settingsEls.exam.value || null }),
    });
    const data = await parseJsonResponse(res);
    if (!res.ok) throw new Error(data.error || `Save failed (${res.status})`);
    if (drill.daily) Object.assign(drill.daily, { daily_goal: data.daily_goal, readback: data.readback, exam_date: data.exam_date });
    const wasClean = _micProcessing();
    try { localStorage.setItem("osce_mic_processing", settingsEls.micClean.checked ? "on" : "off"); } catch {}
    try { localStorage.setItem("osce_sounds", settingsEls.sounds.checked ? "on" : "off"); } catch {}
    try { localStorage.setItem("osce_sound_volume", settingsEls.volume.value); } catch {}
    if (wasClean !== settingsEls.micClean.checked && drillMic.active) { stopDrillMic(); drillMic.wanted = true; startDrillMic(); }
    loadDrillStats(); // the new-card pace depends on the exam date
    if (!drillEls.resultPhase.hidden && drill.results) renderDrillResults();
    renderDrillDaily();
    if (!drill.daily) loadDrillDaily();
    closeDrillSettings();
  } catch (e) {
    settingsEls.status.hidden = false;
    settingsEls.status.textContent = "⚠ " + e.message;
    settingsEls.save.disabled = false;
  }
}

document.getElementById("btn-drill-settings").addEventListener("click", openDrillSettings);
settingsEls.cancel.addEventListener("click", closeDrillSettings);
// Preview while adjusting: the volume applies straight away, so you can set it by ear.
settingsEls.volume.addEventListener("input", () => {
  try { localStorage.setItem("osce_sound_volume", settingsEls.volume.value); } catch {}
  if (settingsEls.sounds.checked) sfxGood(1);
});
settingsEls.volume.addEventListener("change", () => { if (settingsEls.sounds.checked) sfxBad(); });
settingsEls.sounds.addEventListener("change", () => {
  try { localStorage.setItem("osce_sounds", settingsEls.sounds.checked ? "on" : "off"); } catch {}
  if (settingsEls.sounds.checked) sfxGood(1);
});
settingsEls.save.addEventListener("click", saveDrillSettings);
settingsEls.modal.addEventListener("click", (e) => { if (e.target === settingsEls.modal) closeDrillSettings(); });
settingsEls.goal.addEventListener("keydown", (e) => {
  if (e.key === "Enter") { e.preventDefault(); saveDrillSettings(); }
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !settingsEls.modal.hidden) closeDrillSettings();
});

// ---- ✏️ Card editor: change a bank card's answer key (drug, dose, alternatives) to your study ----
const cardEls = {
  modal: document.getElementById("drill-card-modal"),
  body: document.getElementById("drill-card-body"),
  status: document.getElementById("drill-card-status"),
  save: document.getElementById("btn-drill-card-save"),
};
let _cardEditing = null;  // {unit_id, with_doses}

function _cardField(label, value, { multiline = false, placeholder = "" } = {}) {
  const wrap = document.createElement("label");
  wrap.className = "drill-card-field";
  const span = document.createElement("span");
  span.textContent = label;
  const input = document.createElement(multiline ? "textarea" : "input");
  if (multiline) input.rows = 2; else input.type = "text";
  input.value = value || "";
  input.placeholder = placeholder;
  wrap.append(span, input);
  return wrap;
}

function _cardAltRow(alt, withDoses) {
  const row = document.createElement("div");
  row.className = "drill-card-alt";
  row.append(_cardField("Or (equal alternative)", alt.name, { placeholder: "e.g. clarithromycin" }));
  if (withDoses) row.append(_cardField("Its dose", alt.dose, { placeholder: "e.g. 500 mg orally 12-hourly for 5 days" }));
  const del = document.createElement("button");
  del.type = "button"; del.className = "btn-ghost drill-card-del"; del.textContent = "✕"; del.title = "Remove alternative";
  del.addEventListener("click", () => row.remove());
  row.append(del);
  return row;
}

function _cardItemBlock(it, withDoses) {
  const box = document.createElement("fieldset");
  box.className = "drill-card-item";
  const legend = document.createElement("legend");
  legend.textContent = "Answer";
  box.append(legend, _cardField(withDoses ? "Drug / treatment (what you say)" : "Answer point (what you say)", it.short));
  if (withDoses) box.append(_cardField("Dose (asked after you name the drug; blank = no dose question)", it.dose));
  box.append(_cardField("Detail shown afterwards", it.detail, { multiline: true }),
             _cardField("Also accept (comma-separated synonyms)", (it.accept || []).join(", ")));
  const alts = document.createElement("div");
  alts.className = "drill-card-alts";
  (it.alternatives || []).forEach((a) => alts.append(_cardAltRow(a, withDoses)));
  const addAlt = document.createElement("button");
  addAlt.type = "button"; addAlt.className = "btn-ghost"; addAlt.textContent = "+ Equal alternative";
  addAlt.addEventListener("click", () => alts.append(_cardAltRow({ name: "", dose: "" }, withDoses)));
  const del = document.createElement("button");
  del.type = "button"; del.className = "btn-ghost"; del.textContent = "Remove this answer";
  del.addEventListener("click", () => box.remove());
  const row = document.createElement("div");
  row.className = "button-row";
  row.append(addAlt, del);
  box.append(alts, row);
  return box;
}

async function openCardEditor() {
  const p = drill.current;
  if (!p?.editable) return;
  cardEls.status.hidden = true;
  cardEls.body.replaceChildren(document.createTextNode("Loading…"));
  cardEls.modal.hidden = false;
  try {
    const res = await fetch(`${BASE_PATH}api/drills/card?unit_id=${encodeURIComponent(p.unit_id)}`);
    const card = await parseJsonResponse(res);
    if (!res.ok || card.error) throw new Error(card.error || "Couldn't load the card.");
    _cardEditing = { unit_id: card.unit_id, with_doses: card.with_doses };
    const items = document.createElement("div");
    items.className = "drill-card-items";
    card.items.forEach((it) => items.append(_cardItemBlock(it, card.with_doses)));
    const add = document.createElement("button");
    add.type = "button"; add.className = "btn-ghost"; add.textContent = card.with_doses ? "+ Another drug (given together)" : "+ Another answer point";
    add.addEventListener("click", () => items.append(_cardItemBlock({ short: "", accept: [], alternatives: [] }, card.with_doses)));
    cardEls.body.replaceChildren(
      _cardField("Question", card.question, { multiline: true }),
      items, add,
      _cardField("Explanation (the take-home)", card.explanation, { multiline: true }));
  } catch (e) {
    cardEls.body.replaceChildren(document.createTextNode(e.message));
  }
}

function _cardValues() {
  const val = (el) => el.querySelector("input, textarea").value.trim();
  const fields = [...cardEls.body.children];
  const items = [...cardEls.body.querySelectorAll(".drill-card-item")].map((box) => {
    const f = [...box.querySelectorAll(":scope > .drill-card-field")];
    const [short, dose, detail, accept] = _cardEditing.with_doses ? f : [f[0], null, f[1], f[2]];
    return {
      short: val(short), dose: dose ? val(dose) : "", detail: val(detail),
      accept: val(accept).split(",").map((a) => a.trim()).filter(Boolean),
      alternatives: [...box.querySelectorAll(".drill-card-alt")].map((row) => {
        const af = row.querySelectorAll(".drill-card-field");
        return { name: val(af[0]), dose: af[1] ? val(af[1]) : "" };
      }).filter((a) => a.name),
    };
  }).filter((it) => it.short);
  return { unit_id: _cardEditing.unit_id, question: val(fields[0]), explanation: val(fields[fields.length - 1]), items };
}

cardEls.save.addEventListener("click", async () => {
  if (!_cardEditing) return;
  cardEls.save.disabled = true;
  try {
    const res = await fetch(`${BASE_PATH}api/drills/card`, {
      method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify(_cardValues()),
    });
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error) throw new Error(data.error || `Save failed (${res.status})`);
    cardEls.modal.hidden = true;
    drillEls.resultNote.textContent = "✏️ Saved — your version is used from the next time this card comes up.";
  } catch (e) {
    cardEls.status.hidden = false;
    cardEls.status.textContent = e.message;
  } finally {
    cardEls.save.disabled = false;
  }
});
document.getElementById("btn-drill-card-cancel").addEventListener("click", () => { cardEls.modal.hidden = true; });
drillEls.btnEdit.addEventListener("click", openCardEditor);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !cardEls.modal.hidden) cardEls.modal.hidden = true;
});

// ---- 🔍 Search: every drill's title, questions and full answer key ----
const searchEls = {
  panel: document.getElementById("drill-search-panel"),
  input: document.getElementById("drill-search-input"),
  status: document.getElementById("drill-search-status"),
  results: document.getElementById("drill-search-results"),
};
const SOURCE_ICON = { extra: "★ ", grill: "⚡ ", full: "🩺 ", rapid: "💊 ", frame: "🧭 ", emerg: "🚨 ", cond: "📚 ", abx: "🦠 ", img: "🖼️ " };
let _searchTimer = null;
let _searchSeq = 0;

document.getElementById("btn-drill-search").addEventListener("click", () => {
  searchEls.panel.hidden = !searchEls.panel.hidden;
  if (!searchEls.panel.hidden) {
    searchEls.input.focus();
    searchEls.input.select();
  }
});

searchEls.input.addEventListener("input", () => {
  clearTimeout(_searchTimer);
  _searchTimer = setTimeout(runDrillSearch, 200);
});
searchEls.input.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { searchEls.panel.hidden = true; }
});

function _searchTerms(q) {
  return (q.toLowerCase().match(/[a-z0-9]+/g) || []);
}

// Text with the query words wrapped in <mark> — built from text nodes, never innerHTML.
function _highlighted(text, terms) {
  const frag = document.createDocumentFragment();
  if (!terms.length) { frag.append(text); return frag; }
  const re = new RegExp(`(${terms.map((t) => t.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")})`, "gi");
  for (const piece of text.split(re)) {
    if (!piece) continue;
    if (terms.includes(piece.toLowerCase())) {
      const m = document.createElement("mark");
      m.textContent = piece;
      frag.appendChild(m);
    } else {
      frag.append(piece);
    }
  }
  return frag;
}

async function runDrillSearch() {
  const q = searchEls.input.value.trim();
  const seq = ++_searchSeq;
  if (q.length < 2) {
    searchEls.results.innerHTML = "";
    searchEls.status.textContent = "";
    return;
  }
  searchEls.status.textContent = "Searching…";
  let data;
  try {
    data = await parseJsonResponse(await fetch(`${BASE_PATH}api/drills/search?q=${encodeURIComponent(q)}`));
  } catch (e) {
    if (seq === _searchSeq) searchEls.status.textContent = "⚠ Search failed: " + e.message;
    return;
  }
  if (seq !== _searchSeq) return; // a newer query is in flight
  const results = data.results || [];
  const terms = _searchTerms(q);
  searchEls.status.textContent = results.length
    ? `${results.length}${results.length >= 40 ? "+" : ""} drill${results.length === 1 ? "" : "s"} — tap one to see its answer.`
    : "No drills match all of those words.";
  searchEls.results.innerHTML = "";
  for (const r of results) searchEls.results.appendChild(_searchResult(r, terms));
}

function _searchResult(r, terms) {
  const li = document.createElement("li");
  li.className = "drill-search-result";

  const head = document.createElement("button");
  head.type = "button";
  head.className = "drill-search-head";
  head.setAttribute("aria-expanded", "false");
  const title = document.createElement("span");
  title.className = "drill-search-title";
  title.append(SOURCE_ICON[r.source] || "", _highlighted(r.title, terms));
  const meta = document.createElement("span");
  meta.className = "drill-search-meta";
  meta.textContent = [r.group, r.accuracy != null ? `${r.accuracy}% · ${r.attempts}×` : "not tried yet"]
    .filter(Boolean).join(" · ");
  head.append(title, meta);
  li.appendChild(head);

  if (r.matched.length || r.matched_question) {
    const snip = document.createElement("p");
    snip.className = "drill-search-snippet";
    snip.appendChild(_highlighted(r.matched.length ? r.matched.join(" · ") : `“${r.matched_question}”`, terms));
    li.appendChild(snip);
  }

  const detail = document.createElement("div");
  detail.className = "drill-search-detail";
  detail.hidden = true;
  const ol = document.createElement("ol");
  ol.className = "drill-search-answer";
  for (const it of r.items) {
    const row = document.createElement("li");
    const strong = document.createElement("strong");
    strong.appendChild(_highlighted(it.heading || it.short, terms));
    row.appendChild(strong);
    const rest = it.parts.length ? it.parts.join("; ") : it.detail;
    if (rest) {
      row.append(it.parts.length ? ": " : " — ");
      row.appendChild(_highlighted(rest, terms));
    }
    ol.appendChild(row);
  }
  detail.appendChild(ol);
  if (r.explanation) {
    const ex = document.createElement("p");
    ex.className = "subtle drill-search-explain";
    ex.appendChild(_highlighted(r.explanation, terms));
    detail.appendChild(ex);
  }
  const go = document.createElement("button");
  go.type = "button";
  go.className = "btn-primary drill-search-go";
  go.textContent = "Drill this →";
  go.addEventListener("click", () => drillSpecificUnit(r.unit_id));
  detail.appendChild(go);
  li.appendChild(detail);

  head.addEventListener("click", () => {
    detail.hidden = !detail.hidden;
    head.setAttribute("aria-expanded", String(!detail.hidden));
  });
  return li;
}

// Serve one drill chosen from search, then carry on with the normal sequence. Abandons the
// current drill unrecorded, like switching topic.
function drillSpecificUnit(unitId) {
  drill.forceUnitId = unitId;
  drill.prefetch = null;
  searchEls.panel.hidden = true;
  loadNextDrill();
  document.getElementById("drill-card").scrollIntoView({ behavior: "smooth", block: "start" });
}

// ---- 📈 Trend: every attempt's score (noisy) with a simple moving average through it ----
drill.trend = { source: "all", window: 20 };
try {
  drill.trend.source = localStorage.getItem("osce_drill_trend_source") || "all";
  drill.trend.window = Number(localStorage.getItem("osce_drill_trend_window")) || 20;
} catch {}
const TREND_SOURCES = [
  ["all", "All drills"], ["core", "My checklists"], ["extra", "Station extras"],
  ["grill", "Grilling"], ["full", "Full exams"], ["rapid", "Rx rapid-fire"], ["frame", "Frameworks"],
  ["emerg", "Emergencies"], ["cond", "Conditions"], ["abx", "Antibiotics"], ["img", "Image cards"],
];
const TREND_WINDOWS = [5, 10, 20, 50];

function _trendSection() {
  const wrap = document.createElement("div");
  wrap.className = "drill-trend";

  const head = document.createElement("div");
  head.className = "drill-trend-head";
  const h = document.createElement("h3");
  h.textContent = "Score per drill over time";
  const controls = document.createElement("div");
  controls.className = "drill-trend-controls";
  const src = document.createElement("select");
  src.setAttribute("aria-label", "Which drills");
  for (const [v, label] of TREND_SOURCES) src.add(new Option(label, v, false, v === drill.trend.source));
  const win = document.createElement("select");
  win.setAttribute("aria-label", "Moving average window");
  for (const n of TREND_WINDOWS) win.add(new Option(`Avg of last ${n}`, n, false, n === drill.trend.window));
  controls.append(src, win);
  head.append(h, controls);

  const legend = document.createElement("div");
  legend.className = "drill-trend-legend";
  legend.innerHTML = `<span class="legend-item"><span class="trend-key-dot"></span>Each drill</span>
    <span class="legend-item"><span class="trend-key-line"></span><span class="trend-key-label"></span></span>`;

  const plot = document.createElement("div");
  plot.className = "drill-trend-plot";
  const caption = document.createElement("p");
  caption.className = "subtle drill-trend-caption";

  wrap.append(head, legend, plot, caption);

  const draw = () => _drawTrend(plot, caption, legend);
  src.addEventListener("change", () => {
    drill.trend.source = src.value;
    try { localStorage.setItem("osce_drill_trend_source", src.value); } catch {}
    draw();
  });
  win.addEventListener("change", () => {
    drill.trend.window = Number(win.value);
    try { localStorage.setItem("osce_drill_trend_window", win.value); } catch {}
    draw();
  });

  fetch(`${BASE_PATH}api/drills/trend`).then(parseJsonResponse).then((data) => {
    drill.trendData = data.attempts || [];
    draw();
  }).catch((e) => {
    caption.textContent = "⚠ Couldn't load the trend: " + e.message;
  });
  return wrap;
}

function _drawTrend(plot, caption, legend) {
  const topic = drillEls.group.value || "";
  const all = drill.trendData || [];
  const pts = all.filter((a) => (drill.trend.source === "all" || a.source === drill.trend.source)
    && (!topic || a.group === topic));
  const N = drill.trend.window;
  legend.querySelector(".trend-key-label").textContent = `Moving average (last ${N})`;
  plot.innerHTML = "";
  if (pts.length < 2) {
    caption.textContent = pts.length ? "Only one attempt so far for this filter — do a few more."
      : `No attempts yet${topic ? ` in ${topic}` : ""} for this filter.`;
    return;
  }

  // Trailing simple moving average; drawn once at least min(N, 5) attempts are in the window,
  // so the first couple of points don't start the line at a wild value.
  const sma = pts.map((_, i) => {
    const from = Math.max(0, i - N + 1);
    const slice = pts.slice(from, i + 1);
    return slice.reduce((s, a) => s + a.score, 0) / slice.length;
  });
  const smaStart = Math.min(N, 5, pts.length) - 1;

  const W = Math.max(280, Math.round(plot.clientWidth || 600));
  const H = 200;
  const PAD_L = 34, PAD_R = 40, PAD_T = 10, PAD_B = 22;
  const plotW = W - PAD_L - PAD_R, plotH = H - PAD_T - PAD_B;
  const x = (i) => PAD_L + (pts.length === 1 ? plotW / 2 : (i / (pts.length - 1)) * plotW);
  const y = (v) => PAD_T + (1 - v / 100) * plotH;

  const ns = "http://www.w3.org/2000/svg";
  const el = (tag, attrs) => {
    const e = document.createElementNS(ns, tag);
    for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
    return e;
  };
  const svg = el("svg", { viewBox: `0 0 ${W} ${H}`, width: W, height: H, class: "drill-trend-svg", role: "img" });
  const last = sma[sma.length - 1];
  svg.setAttribute("aria-label", `${pts.length} attempts; moving average of the last ${N} is ${Math.round(last)}%.`);

  for (const v of [0, 50, 100]) {
    svg.appendChild(el("line", { x1: PAD_L, x2: W - PAD_R, y1: y(v), y2: y(v), class: "chart-gridline" }));
    const t = el("text", { x: PAD_L - 6, y: y(v) + 4, class: "chart-axis-label", "text-anchor": "end" });
    t.textContent = `${v}%`;
    svg.appendChild(t);
  }

  // Day boundaries: a hairline where the date changes, labelled when there's room.
  const dayOf = (a) => _localDate(new Date(a.t));
  let lastLabelX = -Infinity;
  pts.forEach((a, i) => {
    if (i > 0 && dayOf(a) === dayOf(pts[i - 1])) return;
    const bx = i === 0 ? x(0) : (x(i) + x(i - 1)) / 2;
    if (i > 0) svg.appendChild(el("line", { x1: bx, x2: bx, y1: PAD_T, y2: PAD_T + plotH, class: "drill-trend-day" }));
    if (bx - lastLabelX < 44) return;
    lastLabelX = bx;
    const t = el("text", { x: i === 0 ? bx : bx + 3, y: H - 6, class: "chart-axis-label" });
    t.textContent = new Date(a.t).toLocaleDateString(undefined, { day: "numeric", month: "short" });
    svg.appendChild(t);
  });

  for (let i = 0; i < pts.length; i++) {
    svg.appendChild(el("circle", { cx: x(i), cy: y(pts[i].score), r: 4, class: "drill-trend-dot" }));
  }
  const line = sma.slice(smaStart).map((v, k) => `${k ? "L" : "M"} ${x(k + smaStart).toFixed(1)} ${y(v).toFixed(1)}`).join(" ");
  svg.appendChild(el("path", { d: line, class: "drill-trend-sma" }));
  svg.appendChild(el("circle", { cx: x(pts.length - 1), cy: y(last), r: 4.5, class: "drill-trend-sma-end" }));
  const endLabel = el("text", { x: x(pts.length - 1) + 8, y: y(last) + 4, class: "drill-trend-end-label" });
  endLabel.textContent = `${Math.round(last)}%`;
  svg.appendChild(endLabel);

  // Hover / touch: crosshair on the nearest attempt, with a tooltip.
  const cross = el("line", { y1: PAD_T, y2: PAD_T + plotH, class: "drill-trend-cross", visibility: "hidden" });
  const focus = el("circle", { r: 5.5, class: "drill-trend-focus", visibility: "hidden" });
  svg.append(cross, focus);
  const hit = el("rect", { x: PAD_L - 6, y: 0, width: plotW + 12, height: H, fill: "transparent" });
  svg.appendChild(hit);
  plot.appendChild(svg);

  const tip = document.createElement("div");
  tip.className = "drill-trend-tip";
  tip.hidden = true;
  plot.appendChild(tip);

  const show = (ev) => {
    const rect = svg.getBoundingClientRect();
    const px = ((ev.clientX - rect.left) / rect.width) * W;
    const i = Math.max(0, Math.min(pts.length - 1, Math.round(((px - PAD_L) / plotW) * (pts.length - 1))));
    const a = pts[i];
    cross.setAttribute("x1", x(i));
    cross.setAttribute("x2", x(i));
    cross.setAttribute("visibility", "visible");
    focus.setAttribute("cx", x(i));
    focus.setAttribute("cy", y(a.score));
    focus.setAttribute("visibility", "visible");
    tip.hidden = false;
    tip.innerHTML = "";
    const t1 = document.createElement("div");
    t1.className = "drill-trend-tip-title";
    t1.textContent = (SOURCE_ICON[a.source] || "") + a.title;
    const t2 = document.createElement("div");
    t2.textContent = `${Math.round(a.score)}%` + (i >= smaStart ? ` · avg ${Math.round(sma[i])}%` : "");
    const t3 = document.createElement("div");
    t3.className = "drill-trend-tip-time";
    t3.textContent = `#${i + 1} · ` + new Date(a.t).toLocaleString(undefined, { weekday: "short", day: "numeric", month: "short", hour: "numeric", minute: "2-digit" });
    tip.append(t1, t2, t3);
    const left = (x(i) / W) * rect.width;
    tip.style.left = `${Math.min(Math.max(left, 0), rect.width - tip.offsetWidth)}px`;
  };
  const hide = () => {
    cross.setAttribute("visibility", "hidden");
    focus.setAttribute("visibility", "hidden");
    tip.hidden = true;
  };
  hit.addEventListener("pointermove", show);
  hit.addEventListener("pointerdown", show);
  hit.addEventListener("pointerleave", hide);

  const prev = pts.length > N ? sma[pts.length - 1 - N] : null;
  caption.textContent = `${pts.length} attempt${pts.length === 1 ? "" : "s"}${topic ? ` in ${topic}` : ""}. `
    + `Average of the last ${Math.min(N, pts.length)}: ${Math.round(last)}%`
    + (prev != null ? ` (${Math.round(last - prev) >= 0 ? "+" : ""}${Math.round(last - prev)} vs the ${N} before).` : ".");
}

let _trendResizeTimer = null;
window.addEventListener("resize", () => {
  clearTimeout(_trendResizeTimer);
  _trendResizeTimer = setTimeout(() => {
    const plot = drillEls.statsPanel.querySelector(".drill-trend-plot");
    if (plot && !drillEls.statsPanel.hidden && drill.trendData) {
      const wrap = plot.parentElement;
      _drawTrend(plot, wrap.querySelector(".drill-trend-caption"), wrap.querySelector(".drill-trend-legend"));
    }
  }, 150);
});

function _fetchNextDrill(prevUnitId, plan) {
  return fetch(`${BASE_PATH}api/drills/next`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      recent: drill.recent.slice(-6),
      prev_unit_id: prevUnitId,
      group: plan.group,
      source: plan.source,
      breakout_from: plan.breakoutFrom,
      unit_id: plan.unitId || null,
      facet: _planFacet(plan),
      tz: _timeZone(),
    }),
  }).then(async (res) => {
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error) throw new Error(data.error || `Failed to load drill (${res.status})`);
    return data;
  });
}

function _startPrefetch() {
  const plan = _planNext();
  drill.prefetchGroup = _planKey(plan);
  drill.prefetch = _fetchNextDrill(drill.current ? drill.current.unit_id : null, plan);
  drill.prefetch.catch(() => {}); // surfaced when actually awaited
}

async function loadNextDrill() {
  drillEls.error.hidden = true;
  let plan = _planNext();
  drill.forceUnitId = null; // a drill picked from search is a one-off
  const prevId = drill.current ? drill.current.unit_id : null;
  let pending = drill.prefetch && drill.prefetchGroup === _planKey(plan) ? drill.prefetch : null;
  drill.prefetch = null;
  if (!pending) {
    drillEls.body.hidden = true;
    drillEls.loading.hidden = false;
    pending = _fetchNextDrill(prevId, plan);
  }
  try {
    let payload;
    try {
      payload = await pending;
    } catch (e) {
      if (!plan.burst) throw e;
      // No grilling for this topic after all — drop the breakout and carry on drilling.
      _resetBreakouts();
      plan = _planNext();
      payload = await _fetchNextDrill(prevId, plan);
    }
    _advanceBreakouts(plan, payload);
    renderDrill(payload);
  } catch (e) {
    drillEls.body.hidden = true;
    drillEls.error.hidden = false;
    drillEls.error.textContent = "⚠ " + e.message;
  } finally {
    drillEls.loading.hidden = true;
  }
}

function _advanceBreakouts(plan, payload) {
  if (plan.burst) {
    // The server chose the burst's group on its first card; the rest of the burst asks for it.
    drill.burst = { ...plan.burst, group: plan.burst.group || payload.group };
    drill.sinceBreakout = 0;
  } else {
    drill.burst = null;
    if (payload.source !== "grill") drill.sinceBreakout += 1;
  }
}

function renderDrill(payload) {
  drill.current = payload;
  _openFlagPanel(false);
  drill.skeleton = false;
  drill.revealed = new Set();
  drill.recalled = new Set();
  drill.implied = new Set();
  drill.preHintImplied = new Set();
  drill.review = null;
  drill.acronymOk = false;
  drill.preHint = new Set();
  drill.preHintAcronym = false;
  drill.parts = new Map();
  drill.chosen = new Map();  // Rx: drug item -> index of the alternative you named
  drill.sfxHeard = new Set(); // guesses already sounded (each new one gets one thud)
  // Full exams run section by section (see _seqTryOpen): only the open section is marked, and
  // only against what was said since it was opened.
  drill.seq = _isSeqSource(drill.current?.source)
    ? { active: 0, open: false, offset: 0, skipped: new Set(), titleHinted: new Set() } : null;
  drill.waived = new Set();  // Rx: dose items not asked (the alternative you chose has no checked dose)
  drill.preHintParts = new Map();
  drill.hintPendingCommit = false;
  drill.results = null;
  drill.skipped = false;
  drill.finishing = false;
  drill.gradeDirty = false;
  drill.pendingReplace = false;
  drill.readback = null;
  clearTimeout(drill.readbackTimer);
  drill.gradedBy = null;
  drill.skipHold = null;
  // Composite scoring inputs: where each item was first named in the answer box (spans), when
  // each stretch of the box was said/typed (timeline), and guesses (extras) — see drillScore.
  drill.shownAt = performance.now();
  drill.timeline = [];
  drill.spans = new Map();
  drill.extras = [];
  drill.extrasLen = -1;
  drill.dismissedGuesses = new Set();
  drill.spoken = false;
  clearTimeout(drill.typingTimer);
  drill.recent.push(payload.unit_id);
  if (drill.recent.length > 12) drill.recent.shift();

  drillEls.body.hidden = false;
  drillEls.answerPhase.hidden = false;
  drillEls.resultPhase.hidden = true;
  drillEls.groupBadge.textContent = payload.group;
  drillEls.sourceBadge.hidden = !["extra", "grill", "full", "rapid", "frame", "emerg", "cond", "abx", "img"].includes(payload.source);
  if (payload.source === "frame") {
    drillEls.sourceBadge.textContent = { case: "🧭 Worked case", door: "🧭 Door stem" }[payload.format] || "🧭 Framework";
    drillEls.sourceBadge.title = payload.format === "case" ? "A new patient each time — the answer is computed by a calculator"
      : payload.format === "door" ? "Read the stem; name the frameworks you'd jot down" : "Staged management framework";
  } else if (payload.source === "rapid") {
    drillEls.sourceBadge.textContent = payload.format === "athletics" ? `💊 ATHLETICS · ${payload.letter}`
      : payload.format === "reverse" ? "💊 Rx · reverse" : "💊 Rx";
    drillEls.sourceBadge.title = payload.format === "athletics" ? "Drug counselling — one ATHLETICS letter"
      : payload.format === "reverse" ? "Drug → what it's used for" : "Rapid-fire first-line management";
  } else if (payload.source === "img") {
    drillEls.sourceBadge.textContent = "🖼️ Image";
    drillEls.sourceBadge.title = "Read the stem and the image: diagnosis, what to exclude, investigation, management";
  } else if (payload.source === "abx") {
    drillEls.sourceBadge.textContent = "🦠 Antibiotics";
    drillEls.sourceBadge.title = "Scenario-based antibiotic choice — name the drug(s), then each dose";
  } else if (payload.source === "cond") {
    drillEls.sourceBadge.textContent = "📚 " + ({ presentation: "Symptoms & signs", ddx: "Differentials",
      ix: "Investigations", mx: "First-line management" }[payload.format] || "Condition");
    drillEls.sourceBadge.title = "From the progression tracker's condition list — web source-checked";
  } else if (payload.source === "emerg") {
    drillEls.sourceBadge.textContent = "🚨 Emergency";
    drillEls.sourceBadge.title = "A–E approach then the specific management — say each section's name to start it";
  } else if (payload.source === "full") {
    drillEls.sourceBadge.textContent = "🩺 Full exam";
    drillEls.sourceBadge.title = "The whole examination, every step — each tile is a section";
  } else if (payload.source === "grill") {
    drillEls.sourceBadge.textContent = "⚡ Grilling" + (drill.burst ? ` ${drill.burst.idx}/${drill.burst.len}` : "");
    drillEls.sourceBadge.title = drill.burst
      ? `Examiner grilling breakout — ${drill.burst.len} quick questions on ${payload.group}, then back to checklists`
      : "Examiner grilling question";
  } else {
    drillEls.sourceBadge.textContent = "Station extra";
    drillEls.sourceBadge.title = "From a station's marking checklist — beyond your own checklists";
  }
  drillEls.sourceBadge.classList.toggle("grill", ["grill", "full", "rapid", "frame", "emerg", "cond", "abx", "img"].includes(payload.source));
  // Image cards: the image sits under the stem (its credit is only shown after you answer).
  const imgEl = drillEls.image.querySelector("img");
  drillEls.image.hidden = !payload.image;
  if (payload.image) imgEl.src = `${BASE_PATH}${payload.image.url}`;
  else imgEl.removeAttribute("src");
  const n = payload.items.length;
  if (payload.source === "frame") {
    const n = payload.items.length;
    drillEls.count.textContent = payload.format === "door" ? `${n} framework${n === 1 ? "" : "s"}` : `${n} point${n === 1 ? "" : "s"}`;
  } else if (payload.source === "rapid" || payload.source === "abx") {
    const n = payload.items.length;
    const drugs = payload.items.filter((it) => it.dose_of == null).length;
    drillEls.count.textContent = payload.format && payload.format !== "scenario" ? `${n} point${n === 1 ? "" : "s"}`
      : _hasDoses({ items: payload.items }) ? (drugs > 1 ? `${drugs} drugs + doses` : "treatment + dose") : "1 answer";
  } else if (_isSeqSource(payload.source)) {
    const steps = payload.items.reduce((k, it) => k + (_partsOf(it) ? it.parts.length : 1), 0);
    drillEls.count.textContent = `${n} sections · ${steps} steps`;
  } else {
    drillEls.count.textContent = `${n} item${n === 1 ? "" : "s"}${payload.acronym ? " + mnemonic" : ""}`;
  }
  drillEls.prompt.textContent = payload.prompt;
  // Which checklist/section this is, independent of how the question happens to be worded.
  drillEls.scope.textContent = payload.scope || "";
  drillEls.scope.hidden = !payload.scope;
  drillEls.acronymRow.hidden = !payload.acronym;
  drillEls.acronym.value = "";
  drillEls.answer.value = "";
  _setAnswerButtonsDisabled(false);
  renderDrillBoard();
  if (!drillMic.active) (payload.acronym ? drillEls.acronym : drillEls.answer).focus({ preventScroll: true });
  _onDrillShownForVoice();
}

function _setAnswerButtonsDisabled(disabled) {
  drillEls.btnCheck.disabled = disabled;
  drillEls.btnSkip.disabled = disabled;
  drillEls.btnHint.disabled = disabled || (drill.skeleton && drill.revealed.size >= (drill.current?.items.length || 0));
}

// The tile row: one tile per item (plus a wide one for the mnemonic's name). Hidden by default —
// blank tiles that flip green with their letter as you name each item. Hint mode puts the
// letters on the remaining tiles and makes them tappable to reveal.
// Compound items (several separately-recallable parts, e.g. the five passive hip movements) earn
// partial credit: each named part counts, and the item only fully ticks once all are named.
function _partsOf(item) {
  return item.parts && item.parts.length ? item.parts : null;
}

function _fmtScore(n) {
  return Number.isInteger(n) ? String(n) : n.toFixed(1);
}

// One item's tile: blank until named, its letter once recalled/revealed (or under the hint).
function _drillTile(item, i) {
    const recalled = drill.recalled.has(i);
    const revealed = drill.revealed.has(i);
    const implied = !recalled && drill.implied.has(i);
    const parts = _partsOf(item);
    const named = parts ? (drill.parts.get(i) || new Set()).size : 0;
    const partial = parts && named > 0 && !recalled;
    const tile = document.createElement("button");
    tile.type = "button";
    let cls = "drill-tile";
    if (revealed) cls += " revealed";
    else if (recalled) cls += _itemFullyUnaided(i) ? " recalled" : " recalled-hinted";
    else if (partial) cls += " partial";
    else if (implied) cls += " implied";
    else if (drill.skeleton) cls += " hinted";
    tile.className = cls;
    if (implied && !revealed) tile.title = "Implied by what you said — state it outright for full credit";
    tile.textContent = recalled || revealed || partial || implied || drill.skeleton ? item.letter : "";
    if (partial && !revealed) {
      const frac = document.createElement("span");
      frac.className = "drill-tile-frac";
      frac.textContent = `${named}/${parts.length}`;
      tile.appendChild(frac);
    }
    tile.disabled = !drill.skeleton || recalled || revealed;
    if (!tile.disabled) {
      tile.title = "Reveal this item (counts as a miss)";
      tile.addEventListener("click", () => {
        drill.revealed.add(i);
        renderDrillBoard();
        _maybeFinishFromBoard();
      });
    }
    return tile;
}

// Rx rapid-fire: a drug's dose is a second, linked item (`dose_of` = the drug's index). Every Rx
// card uses the treatment | dose layout, with the dose column blank for surgery and procedures.
function _hasDoses(p) {
  // ATHLETICS and reverse cards are lists, not treatment | dose rows.
  return (["rapid", "abx"].includes(p.source) && (!p.format || p.format === "scenario"))
    || p.items.some((it) => it.dose_of != null);
}

// One row per treatment: what you named | its dose. The dose cell asks "Dose?" once the drug is
// named; a treatment with no dose (surgery, procedures) leaves the column blank.
function _renderDoseBoard(p) {
  drillEls.tiles.classList.add("drill-dose-board");
  drillEls.ticked.hidden = true; // the rows themselves show what's been named
  const doseFor = new Map();
  p.items.forEach((it, i) => { if (it.dose_of != null) doseFor.set(it.dose_of, i); });
  const head = document.createElement("div");
  head.className = "drill-dose-head";
  head.innerHTML = "<span>Treatment</span><span>Dose / regimen</span>";
  drillEls.tiles.appendChild(head);
  p.items.forEach((item, i) => {
    if (item.dose_of != null) return;
    const row = document.createElement("div");
    row.className = "drill-dose-row";
    row.appendChild(_doseCell(item, i, true));
    const d = doseFor.get(i);
    if (d == null) {
      const blank = document.createElement("div");
      blank.className = "drill-dose-cell empty";
      row.appendChild(blank);
    } else {
      const drugNamed = drill.recalled.has(i) || drill.revealed.has(i) || drill.implied.has(i);
      row.appendChild(_doseCell(p.items[d], d, drugNamed));
    }
    drillEls.tiles.appendChild(row);
  });
}

function _doseCell(item, i, open) {
  const cell = document.createElement("div");
  cell.className = "drill-dose-cell";
  const label = document.createElement("span");
  label.className = "drill-dose-label";
  const recalled = drill.recalled.has(i);
  const revealed = drill.revealed.has(i);
  const implied = !recalled && drill.implied.has(i);
  if (drill.waived.has(i)) { label.textContent = _shownText(item, i); cell.classList.add("waived"); }
  else if (recalled || revealed) label.textContent = _shownText(item, i) + (revealed ? " 💡" : "");
  else if (implied) label.textContent = `${_shownText(item, i)} (implied — say it outright)`;
  else if (!open) { label.textContent = "—"; cell.classList.add("locked"); }
  else if (item.dose_of != null) { label.textContent = "Dose?"; cell.classList.add("asking"); }
  cell.append(_drillTile(item, i), label);
  return cell;
}

// ---- Sequential full exams ----

// Words that open a section without being its literal title. Every way of saying "start the exam"
// opens the first section (Introduction / Initiating / Initiation…), every way of saying "finish"
// opens the last; "back"/"front" open posterior/anterior sections.
const SEQ_START = ["introduction", "introduce", "intro", "initiate", "initiating", "initiates", "initiation", "initialise",
  "initialize", "initialising", "initializing", "start", "starting", "begin", "beginning", "open", "opening", "commence", "commencing"];
const SEQ_END = ["conclusion", "concluding", "conclude", "concludes", "complete", "completing", "completion", "finish",
  "finishing", "wrap", "wrapping", "close", "closing", "end", "ending"];
const SEQ_TITLE_SYNONYMS = { back: "posterior", front: "anterior", obs: "vital", observations: "vital", vitals: "vital",
  ...Object.fromEntries(SEQ_START.map((w) => [w, "seqstart"])), ...Object.fromEntries(SEQ_END.map((w) => [w, "seqend"])) };

// Full exams and emergencies run section by section.
function _isSeqSource(source) {
  return source === "full" || source === "emerg";
}

function _seqTitle(item) {
  const path = _sectionPath(item);
  return (path ? path.name : (item.heading || item.short)).replace(/\s*\([^)]*\)/g, "").trim();
}

function _seqStems(text) {
  return new Set((text.toLowerCase().match(/[a-z]+/g) || [])
    .map((w) => SEQ_TITLE_SYNONYMS[w] || w)
    .filter((w) => w.length >= 4 && !["with", "examination", "exam", "assessment", "and", "the"].includes(w))
    .map((w) => w.slice(0, 5)));
}

const SEQ_FILLER = new Set(["the", "now", "next", "okay", "ok", "so", "um", "uh", "and", "then", "section", "let",
  "lets", "lll", "examination", "exam", "nerve", "cranial", "number", "moving", "on", "to", "of", "a", "i", "onto", "my",
  "with", "for", "do", "will", "ill", "id", "like", "going", "gonna", "be", "doing", "is", "this", "that"]);

function _seqTitleStems(item) {
  return _seqStems(_seqTitle(item) + " " + (_sectionPath(item)?.parent || ""));
}

// True when a spoken line is nothing but a section's name (plus filler): "Inspection.",
// "Okay, moving on to palpation", "Cranial nerve two".
function _seqIsTitleLine(line, item) {
  const title = _seqTitleStems(item);
  const words = (line.toLowerCase().match(/[a-z]+/g) || []);
  let named = false;
  for (const w of words) {
    if (SEQ_FILLER.has(w) || /^(i|ii|iii|iv|v|vi|vii|viii|ix|x|xi|xii|one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve)$/.test(w)) continue;
    const stem = [..._seqStems(w)][0];
    if (stem && title.has(stem)) { named = true; continue; }
    return false;
  }
  return named;
}

// Saying the NEXT section's name while one is open is how you move on: returns where that line
// starts in the answer (or -1).
function _seqNextTitleAt() {
  const seq = drill.seq;
  const next = drill.current.items[seq.active + 1];
  if (!seq.open || !next) return -1;
  const answer = _answerSoFar();
  let pos = seq.offset;
  for (const line of answer.slice(seq.offset).split("\n")) {
    if (line.trim() && _seqIsTitleLine(line, next)) return pos;
    pos += line.length + 1;
  }
  return -1;
}

// A section opens once you say its name (any of its key words: "posterior" or "back" for
// Posterior Chest). Opening it is where marking starts for it.
function _seqTryOpen() {
  const seq = drill.seq;
  const item = drill.current.items[seq.active];
  const text = _answerSoFar().slice(seq.offset);
  const title = _seqStems(_seqTitle(item) + " " + (_sectionPath(item)?.parent || ""));
  const said = _seqStems(text);
  if (![...title].some((w) => said.has(w))) return false;
  seq.open = true;
  // A line that's nothing but the section's name ("Introduction.", "Okay, cranial nerve two")
  // isn't a step — skip past it. A line that names the section AND says content ("hand hygiene,
  // introduce yourself, ID the patient…") is marked whole, including what came before the name.
  let pos = 0;
  for (const line of text.split("\n")) {
    if (line.trim() && _seqIsTitleLine(line, item)) { pos += line.length + 1; continue; }
    break;
  }
  seq.offset += Math.min(pos, text.length);
  return true;
}

// "Next section" / Skip: mark whatever was said in the open section since its last mark, so
// moving on never throws away words that are still being marked.
async function _seqFlush(upTo = null) {
  const seq = drill.seq;
  if (!seq || !seq.open || drill.finishing) return;
  for (let w = 0; drill.grading && w < 15000; w += 200) await new Promise((r) => setTimeout(r, 200));
  const answer = upTo == null ? _answerSoFar() : _answerSoFar().slice(0, upTo);
  if ((seq.gradedLen ?? seq.offset) >= answer.length || !answer.slice(seq.offset).trim()) return;
  try {
    const before = _creditCount();
    const grade = await _gradeNow(drill.current, answer);
    if (grade.graded_by !== "failed") { _applyGrade(grade, false, !drill.skeleton); _soundForMark(before); }
  } catch (e) { console.error("Section mark failed:", e); }
}

async function _seqNextSection() {
  if (!drill.seq || drill.finishing || drill.seq.moving) return;
  drill.seq.moving = true;
  try {
    await _seqFlush();
    _seqAdvance(true);
  } finally {
    if (drill.seq) drill.seq.moving = false;
  }
}

function _seqAdvance(skipped, startAt = null) {
  const seq = drill.seq;
  if (!seq || drill.finishing) return;
  if (skipped) seq.skipped.add(seq.active);
  else sfxSection();
  seq.active += 1;
  seq.open = false;
  // A completed section ends where its last mark ended — words said while that mark was running
  // (often the next section's name) belong to the next section. "Next section" ends it now.
  seq.offset = startAt != null ? startAt
    : skipped || seq.gradedLen == null ? _answerSoFar().length : Math.min(seq.gradedLen, _answerSoFar().length);
  seq.gradedLen = null;
  renderDrillBoard();
  if (seq.active < drill.current.items.length) _swapSectionVocab();
  if (seq.active < drill.current.items.length && _answerSoFar().slice(seq.offset).trim()) {
    setTimeout(() => requestLiveGrade(), 0); // the next section may already have been named
  }
  if (seq.active >= drill.current.items.length) {
    const clean = !seq.skipped.size && !drill.skeleton && !seq.titleHinted.size && drill.revealed.size === 0
      && drill.current.items.every((_, i) => drill.recalled.has(i)) && !drill.extras.some(_penalisedGuess);
    if (clean) autoAdvanceDrill(); else finishDrill({ regrade: false });
  }
}

// Done's final mark of the open section replaces that section's ticks (and only that section's).
function _seqReplaceSection(grade, i) {
  drill.parts.set(i, new Set((grade.parts || {})[i] || []));
  if ((grade.recalled || []).includes(i)) drill.recalled.add(i); else drill.recalled.delete(i);
  if ((grade.implied || []).includes(i)) drill.implied.add(i); else drill.implied.delete(i);
  if ((grade.spans || {})[i]) drill.spans.set(i, grade.spans[i]);
  _syncCompound(drill.current);
}

function _renderSeqBoard(p) {
  const seq = drill.seq;
  drillEls.tiles.classList.add("drill-seq-board");
  drillEls.ticked.hidden = true;
  let lastParent = null;
  p.items.forEach((item, i) => {
    if (i > seq.active) return;
    const path = _sectionPath(item);
    if (path && path.parent !== lastParent) {
      const g = document.createElement("div");
      g.className = "seq-group";
      g.textContent = path.parent;
      drillEls.tiles.appendChild(g);
    }
    lastParent = path ? path.parent : null;
    const sec = document.createElement("div");
    const isActive = i === seq.active;
    const parts = _partsOf(item);
    const named = drill.parts.get(i) || new Set();
    const total = parts ? parts.length : 1;
    const got = parts ? named.size : (drill.recalled.has(i) ? 1 : 0);
    sec.className = "seq-section" + (path ? " seq-sub" : "") + (isActive ? " active" : "")
      + (seq.skipped.has(i) ? " skipped" : "") + (!isActive && got === total ? " done" : "");
    const head = document.createElement("div");
    head.className = "seq-head";
    const icon = isActive ? (seq.open ? "▶" : "?") : seq.skipped.has(i) || drill.revealed.has(i) ? "⏭" : "✓";
    const showTitle = !isActive || seq.open;
    head.innerHTML = `<span class="seq-icon"></span><span class="seq-title"></span><span class="seq-count"></span>`;
    head.querySelector(".seq-icon").textContent = icon;
    head.querySelector(".seq-title").textContent = showTitle ? _seqTitle(item)
      : `Section ${i + 1} — say its name to start (💡 Hint if stuck)`;
    head.querySelector(".seq-count").textContent = showTitle ? `${got}/${total}` : "";
    sec.appendChild(head);
    if (showTitle && parts) {
      const ul = document.createElement("ul");
      ul.className = "seq-steps";
      parts.forEach((text, k) => {
        const hit = named.has(k);
        const revealed = drill.revealed.has(i);
        if (!hit && !revealed && !(isActive && drill.skeleton)) return;
        const li = document.createElement("li");
        li.className = hit ? "named" : "hint";
        li.textContent = hit || revealed ? `${hit ? "✓" : "💡"} ${text}` : `▢ ${text.split(": ").pop()[0].toUpperCase()}…`;
        ul.appendChild(li);
      });
      const hidden = total - named.size;
      if (hidden > 0 && !drill.revealed.has(i) && !(isActive && drill.skeleton)) {
        const li = document.createElement("li");
        li.className = "seq-more";
        li.textContent = isActive ? `${hidden} more step${hidden === 1 ? "" : "s"}…` : `${hidden} missed`;
        ul.appendChild(li);
      }
      sec.appendChild(ul);
    }
    if (isActive && seq.open) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "btn-ghost seq-next";
      btn.textContent = i + 1 < p.items.length ? "Next section ⏭" : "Finish exam ⏭";
      btn.addEventListener("click", () => _seqNextSection());
      sec.appendChild(btn);
    }
    drillEls.tiles.appendChild(sec);
  });
  const left = p.items.length - seq.active - 1;
  if (left > 0) {
    const lock = document.createElement("div");
    lock.className = "seq-locked";
    lock.textContent = `🔒 ${left} more section${left === 1 ? "" : "s"}`;
    drillEls.tiles.appendChild(lock);
  }
}

function renderDrillBoard() {
  const p = drill.current;
  drillEls.tiles.innerHTML = "";

  if (p.acronym) {
    const t = document.createElement("span");
    const shown = drill.acronymOk || drill.skeleton;
    const unaided = drill.acronymOk && (!drill.skeleton || drill.preHintAcronym);
    t.className = "drill-tile drill-tile-acronym" + (unaided ? " recalled" : drill.skeleton ? " hinted" : "");
    t.textContent = shown ? p.acronym : "?".repeat(p.acronym.length);
    t.title = "The mnemonic's name";
    drillEls.tiles.appendChild(t);
  }

  drillEls.tiles.classList.remove("drill-seq-board");
  if (drill.seq) {
    _renderSeqBoard(p);
  } else if (_hasDoses(p)) {
    _renderDoseBoard(p);
  } else {
    drillEls.tiles.classList.remove("drill-dose-board");
    drillEls.ticked.hidden = false;
    p.items.forEach((item, i) => drillEls.tiles.appendChild(_drillTile(item, i)));
  }

  drillEls.ticked.innerHTML = "";
  let progress = p.acronym && drill.acronymOk ? 1 : 0;
  p.items.forEach((item, i) => {
    const recalled = drill.recalled.has(i);
    const revealed = drill.revealed.has(i);
    const parts = _partsOf(item);
    const namedSet = drill.parts.get(i) || new Set();
    const implied = !recalled && !revealed && drill.implied.has(i);
    progress += parts ? namedSet.size / parts.length : recalled ? 1 : implied ? 0.5 : 0;
    if (!recalled && !revealed && !implied && !(parts && namedSet.size)) return;
    // Numbered by the item's position in the checklist (not 1, 2, 3 of what's ticked), so the
    // gaps show where the missing ones sit in the sequence.
    const li = document.createElement("li");
    li.value = i + 1;
    li.className = revealed ? "revealed" : recalled ? (_itemFullyUnaided(i) ? "recalled" : "recalled-hinted")
      : implied ? "implied" : "partial";
    const tag = document.createElement("span");
    tag.className = "tree-letter-tag";
    tag.textContent = item.letter;
    let text;
    const sub = _isSeqSource(p.source) ? _sectionPath(item) : null;
    if (sub) li.classList.add("sub-section");
    const heading = sub ? sub.name : item.heading;
    if (parts && revealed) text = `${heading}: ${parts.join(", ")} 💡`;
    else if (parts) {
      // Only the parts you've named — the rest stay hidden until you get them.
      const got = parts.filter((_, k) => namedSet.has(k));
      text = `${heading}: ${got.join(", ")}` + (recalled ? "" : ` (${got.length}/${parts.length})`);
    } else text = `${item.short}${revealed ? " 💡" : implied ? " (implied — say it outright)" : ""}`;
    li.append(tag, document.createTextNode(" " + text));
    // The words that earned the tick — so a tick that lands a few seconds late is visibly from
    // what you said earlier, and a wrong one is obvious (tap the item on the results to flip it).
    const span = !revealed && drill.spans.get(i);
    if (span) {
      let said = _answerSoFar().slice(span[0], span[1]).replace(/\s+/g, " ").trim();
      if (said.length > 70) said = said.slice(0, 67) + "…";
      if (said) {
        const q = document.createElement("span");
        q.className = "drill-ticked-quote";
        q.textContent = ` ← “${said}”`;
        li.appendChild(q);
      }
    }
    drillEls.ticked.appendChild(li);
  });

  const total = p.items.length + (p.acronym ? 1 : 0);
  const got = _fmtScore(Math.round(progress * 10) / 10);
  const doseNext = _hasDoses(p) && drillEls.tiles.querySelector(".drill-dose-cell.asking");
  drillEls.tileNote.textContent = drill.skeleton
    ? `${got}/${total} · tap a tile to reveal it`
    : `${got}/${total}${drill.grading ? " · marking…" : doseNext ? " · ✓ now the dose (or Skip)" : ""}`;

  const allRevealed = p.items.every((_, i) => drill.revealed.has(i) || drill.recalled.has(i));
  drillEls.btnHint.textContent = drill.skeleton ? "💡 Reveal next" : "💡 Hint";
  drillEls.btnHint.disabled = drill.finishing || (drill.skeleton && allRevealed);
}

drillEls.btnHint.addEventListener("click", useDrillHint);

function useDrillHint() {
  if (!drill.current || drill.finishing) return;
  if (drill.seq) {
    const seq = drill.seq;
    if (!seq.open) {
      // Stuck on what comes next: show the section's name and open it.
      seq.titleHinted.add(seq.active);
      seq.open = true;
      seq.offset = _answerSoFar().length;
      renderDrillBoard();
      return;
    }
    if (drill.skeleton) {
      drill.revealed.add(seq.active); // reveal the rest of this section (counts as missed) and move on
      renderDrillBoard();
      _maybeFinishFromBoard();
      return;
    }
  }
  if (!drill.skeleton) {
    // Everything credited so far was recalled unaided and keeps counting. Words already said or
    // typed but not yet marked (mid-transcription / typing pause) also predate the hint, so mark
    // that snapshot now and credit it as pre-hint too.
    drill.preHint = new Set(drill.recalled);
    drill.preHintAcronym = drill.acronymOk;
    drill.preHintParts = new Map([...drill.parts].map(([i, ks]) => [i, new Set(ks)]));
    drill.skeleton = true;
    // A sentence still being spoken/transcribed when the hint was pressed was said before it —
    // its segment is credited as pre-hint when it lands (see _handleSpokenDrillText).
    drill.hintPendingCommit = !!drillMic.partial;
    const p = drill.current;
    const textBeforeHint = _answerSoFar();
    if (textBeforeHint.trim()) {
      _gradeNow(p, textBeforeHint).then((grade) => {
        if (drill.current !== p || drill.finishing) return;
        _creditGrade(grade, true);
        renderDrillBoard();
        _maybeFinishFromBoard();
      }).catch(() => {});
    }
  } else {
    const next = drill.current.items.findIndex((_, i) => !drill.revealed.has(i) && !drill.recalled.has(i));
    if (next >= 0) drill.revealed.add(next);
  }
  renderDrillBoard();
  _maybeFinishFromBoard();
}

// ---- Sound feedback (⚙ Settings → Sounds) ----
//
// Synthesised in the browser (no files): a soft two-note ding for each newly ticked item/step, a
// short muted low "thud" for something said that isn't on the list (or is wrong), and a brighter
// chime when a full-exam section completes. Plays the moment a mark comes back.

let _sfxCtx = null;
let _sfxOut = null; // master gain → limiter → speakers

function _sfxVolume() {
  try { const v = parseFloat(localStorage.getItem("osce_sound_volume")); return Number.isFinite(v) ? v : 1; } catch { return 1; }
}

function _sfxOn() {
  try { return localStorage.getItem("osce_sounds") !== "off"; } catch { return true; }
}

function _sfx() {
  if (!_sfxOn()) return null;
  try {
    if (!_sfxCtx) {
      _sfxCtx = new (window.AudioContext || window.webkitAudioContext)();
      // A limiter after the master gain: loud enough to hear over speech, never clipping when
      // several dings overlap.
      const limiter = _sfxCtx.createDynamicsCompressor();
      limiter.threshold.value = -6;
      limiter.knee.value = 6;
      limiter.ratio.value = 12;
      limiter.attack.value = 0.002;
      limiter.release.value = 0.12;
      _sfxOut = _sfxCtx.createGain();
      _sfxOut.connect(limiter).connect(_sfxCtx.destination);
    }
    _sfxOut.gain.value = _sfxVolume();
    if (_sfxCtx.state === "suspended") _sfxCtx.resume().catch(() => {});
    return _sfxCtx;
  } catch { return null; }
}
// Browsers only allow audio after a user gesture — unlock on the first one.
["pointerdown", "keydown"].forEach((ev) => document.addEventListener(ev, () => { if (_sfxOn()) _sfx(); }, { once: true }));

function _tone(ctx, { freq, start, dur, type = "sine", gain = 0.06, endFreq = null, lowpass = null }) {
  const osc = ctx.createOscillator();
  const g = ctx.createGain();
  osc.type = type;
  osc.frequency.setValueAtTime(freq, start);
  if (endFreq) osc.frequency.exponentialRampToValueAtTime(endFreq, start + dur);
  g.gain.setValueAtTime(0.0001, start);
  g.gain.exponentialRampToValueAtTime(gain, start + 0.012);       // soft attack, no click
  g.gain.exponentialRampToValueAtTime(0.0001, start + dur);       // gentle decay
  let node = osc;
  if (lowpass) {
    const f = ctx.createBiquadFilter();
    f.type = "lowpass";
    f.frequency.value = lowpass;
    osc.connect(f);
    node = f;
  }
  node.connect(g).connect(_sfxOut || ctx.destination);
  osc.start(start);
  osc.stop(start + dur + 0.02);
}

function sfxGood(count = 1) {
  const ctx = _sfx();
  if (!ctx) return;
  const t = ctx.currentTime + 0.01;
  for (let k = 0; k < Math.min(count, 4); k++) {
    const at = t + k * 0.09;
    _tone(ctx, { freq: 880 * (1 + k * 0.06), start: at, dur: 0.16, gain: 0.32 });
    _tone(ctx, { freq: 1318 * (1 + k * 0.06), start: at + 0.05, dur: 0.22, gain: 0.22 });
  }
}

function sfxBad() {
  const ctx = _sfx();
  if (!ctx) return;
  const t = ctx.currentTime + 0.01;
  // Low enough to read as "no", high enough for laptop/phone speakers (they barely play <200 Hz).
  _tone(ctx, { freq: 330, endFreq: 220, start: t, dur: 0.24, type: "triangle", gain: 0.45, lowpass: 1400 });
}

function sfxSection() {
  const ctx = _sfx();
  if (!ctx) return;
  const t = ctx.currentTime + 0.05;
  [784, 988, 1318].forEach((f, k) => _tone(ctx, { freq: f, start: t + k * 0.08, dur: 0.24, gain: 0.28 }));
}

// What a mark added: newly credited items/parts (and half-credit), and guesses not heard before.
function _creditCount() {
  let n = drill.implied.size * 0.5;
  drill.current.items.forEach((it, i) => {
    n += _partsOf(it) ? (drill.parts.get(i) || new Set()).size : drill.recalled.has(i) ? 1 : 0;
  });
  return n;
}

function _soundForMark(before) {
  const gained = Math.round(_creditCount() - before);
  drill.sfxHeard = drill.sfxHeard || new Set();
  if (drill.seq) {
    // A section's name said as a guess is navigation, not a wrong answer: drop it outright.
    drill.extras = (drill.extras || []).filter((g) => !drill.current.items.some((it) => _seqIsTitleLine(g.quote || "", it)));
  }
  const newBad = (drill.extras || []).filter((g) => {
    const key = (g.quote || "").toLowerCase();
    if (drill.sfxHeard.has(key)) return false;
    drill.sfxHeard.add(key);
    return ["wrong", "off_list", "dose"].includes(g.kind);
  }).length;
  if (gained > 0) sfxGood(gained);
  else if (newBad > 0) sfxBad();
}

// ---- Live marking ----

// Typing/editing re-marks from scratch (replace, not add), so deleting a mis-heard line also
// removes the tick it caused.
drillEls.answer.addEventListener("input", () => {
  _noteTyped(drillEls.answer.value.length, performance.now());
  clearTimeout(drill.typingTimer);
  drill.typingTimer = setTimeout(() => requestLiveGrade({ replace: true }), 1000);
});
drillEls.acronym.addEventListener("input", () => {
  const p = drill.current;
  if (!p || !p.acronym) return;
  if (drillEls.acronym.value.replace(/[^a-z]/gi, "").toUpperCase() === p.acronym) {
    drill.acronymOk = true;
    renderDrillBoard();
    _maybeFinishFromBoard();
  }
});

// Marks the answer box. Spoken text only reaches the box once the recogniser has FINALISED a
// segment — never from the live partial transcript, which flickers through wrong words
// mid-sentence (often towards this drill's own answer terms, since recognition is biased to
// them) and was ticking items that were never said.
async function requestLiveGrade({ replace = false, forceBeforeHint = false } = {}) {
  const p = drill.current;
  if (!p || drill.finishing) return;
  if (drill.pendingReplace && !drill.grading) { replace = true; drill.pendingReplace = false; }
  if (drill.grading) {
    drill.gradeDirty = true;
    drill.dirtyReplace = drill.dirtyReplace || replace;
    drill.dirtyBeforeHint = drill.dirtyBeforeHint || forceBeforeHint;
    return;
  }
  if (!_answerSoFar().trim()) {
    if (replace) { _applyGrade({ recalled: [], acronym_correct: false, graded_by: drill.gradedBy }, true, false); renderDrillBoard(); }
    return;
  }
  if (drill.seq) {
    replace = false; // section marks only add; a closed section is never re-marked
    const nextAt = _seqNextTitleAt();
    if (nextAt >= 0 && !drill.seq.moving) {
      // You named the next section: mark what you said before it for this one, then move on —
      // the name opens the next section instead of being marked (and thudded) as a guess here.
      drill.seq.moving = true;
      try {
        await _seqFlush(nextAt);
        const complete = drill.recalled.has(drill.seq.active);
        _seqAdvance(!complete, nextAt);
      } finally {
        if (drill.seq) drill.seq.moving = false;
      }
      if (!drill.seq || drill.seq.active >= drill.current.items.length) return;
    }
    if (!drill.seq.open && !_seqTryOpen()) { renderDrillBoard(); return; }
  }
  drill.grading = true;
  drill.gradeDirty = false;
  renderDrillBoard();
  const beforeHint = forceBeforeHint || !drill.skeleton;
  try {
    const grade = await _gradeNow(p, _answerSoFar(), { additive: !replace });
    if (drill.current !== p || drill.finishing) return;
    // A failed mark says nothing about what was said — never let it wipe the board.
    if (grade.graded_by === "failed") {
      if (replace) drill.pendingReplace = true; // the next mark redoes the full re-mark
    } else {
      const before = _creditCount();
      _applyGrade(grade, replace, beforeHint);
      if (drill.seq) drill.seq.gradedLen = grade._answerLen;
      _soundForMark(before);
    }
  } catch (e) {
    console.error("Live marking failed:", e);
  } finally {
    drill.grading = false;
    if (drill.current === p && !drill.finishing) {
      renderDrillBoard();
      if (drill.gradeDirty) {
        const opts = { replace: drill.dirtyReplace, forceBeforeHint: drill.dirtyBeforeHint };
        drill.dirtyReplace = drill.dirtyBeforeHint = false;
        requestLiveGrade(opts);
      } else {
        _maybeFinishFromBoard();
      }
    }
  }
}

function _answerSoFar() {
  return drillEls.answer.value;
}

// Replace mode (after a manual edit): the new marking is the whole truth — ticks for deleted
// text go, and pre-hint credit only survives for items still recalled.
function _applyGrade(grade, replace, beforeHint) {
  if (!replace) return _creditGrade(grade, beforeHint);
  const p = drill.current;
  drill.recalled = new Set(grade.recalled);
  drill.implied = new Set((grade.implied || []).filter((i) => !drill.recalled.has(i)));
  drill.preHintImplied = drill.skeleton
    ? new Set([...drill.preHintImplied].filter((i) => drill.implied.has(i))) : new Set();
  drill.parts = new Map(Object.entries(grade.parts || {}).map(([i, ks]) => [Number(i), new Set(ks)]));
  drill.spans = new Map(Object.entries(grade.spans || {}).map(([i, sp]) => [Number(i), sp]));
  _takeExtras(grade, true);
  drill.chosen = new Map(Object.entries(grade.chosen || {}).map(([i, k]) => [Number(i), k]));
  drill.preHint = drill.skeleton ? new Set([...drill.preHint].filter((i) => drill.recalled.has(i))) : new Set();
  drill.preHintParts = new Map([...drill.preHintParts].map(([i, ks]) =>
    [i, new Set([...ks].filter((k) => (drill.parts.get(i) || new Set()).has(k)))]));
  _syncCompound(p);
  drill.waived = new Set(); // recalled was just replaced — recompute waivers from `chosen`
  _applyAltDoses(p, beforeHint);
  const typedAcronym = p.acronym && drillEls.acronym.value.replace(/[^a-z]/gi, "").toUpperCase() === p.acronym;
  drill.acronymOk = !!(grade.acronym_correct || typedAcronym);
  if (!drill.acronymOk) drill.preHintAcronym = false;
  if (grade.graded_by) drill.gradedBy = grade.graded_by;
}

function _creditGrade(grade, beforeHint) {
  const p = drill.current;
  grade.recalled.forEach((i) => {
    if (_partsOf(p.items[i])) return; // compound items complete via their parts (below)
    drill.recalled.add(i);
    drill.implied.delete(i); // stated outright now — full credit replaces the half
    if (beforeHint) drill.preHint.add(i);
  });
  (grade.implied || []).forEach((i) => {
    if (_partsOf(p.items[i]) || drill.recalled.has(i)) return;
    drill.implied.add(i);
    if (beforeHint) drill.preHintImplied.add(i);
  });
  for (const [key, ks] of Object.entries(grade.parts || {})) {
    const i = Number(key);
    if (!drill.parts.has(i)) drill.parts.set(i, new Set());
    if (beforeHint && !drill.preHintParts.has(i)) drill.preHintParts.set(i, new Set());
    ks.forEach((k) => {
      drill.parts.get(i).add(k);
      if (beforeHint) drill.preHintParts.get(i).add(k);
    });
  }
  for (const [key, sp] of Object.entries(grade.spans || {})) {
    const i = Number(key), old = drill.spans.get(i);
    if (!old) drill.spans.set(i, sp);
    else if (_partsOf(p.items[i])) drill.spans.set(i, [Math.min(old[0], sp[0]), Math.max(old[1], sp[1])]);
    // a plain item keeps where it was FIRST named
  }
  _takeExtras(grade, false);
  for (const [key, k] of Object.entries(grade.chosen || {})) {
    if (!drill.chosen.has(Number(key))) drill.chosen.set(Number(key), k); // first named wins
  }
  _syncCompound(p);
  _applyAltDoses(p, beforeHint);
  if (grade.acronym_correct) {
    drill.acronymOk = true;
    if (beforeHint) drill.preHintAcronym = true;
  }
  drill.gradedBy = grade.graded_by;
}

// A guess that costs something (and so blocks the auto-advance until it can be checked).
function _penalisedGuess(g) {
  if (g.kind === "elsewhere" || g.kind === "dose") return false;
  return !(g.kind === "off_list" && drill.current?.scoring?.open_ended);
}

// Each mark covers the whole answer, so its guesses replace the last set — unless it's an older,
// shorter snapshot landing late (the pre-hint mark), which would drop guesses said since.
function _takeExtras(grade, replace) {
  const len = grade._answerLen ?? 0;
  if (!replace && len < drill.extrasLen) return;
  drill.extras = grade.extras || [];
  drill.extrasLen = len;
}

// Rx: name an alternative with no checked dose (rivaroxaban on the apixaban card) and its dose
// isn't asked — it's waived and counts as done, rather than being marked against the usual drug's
// regimen. A waiver goes again if a re-mark no longer has that alternative.
function _applyAltDoses(p, beforeHint) {
  p.items.forEach((item, d) => {
    if (item.dose_of == null) return;
    const k = drill.chosen.get(item.dose_of);
    const noDose = k != null && !(item.alt_doses || [])[k];
    if (noDose && !drill.waived.has(d)) {
      drill.waived.add(d);
      drill.recalled.add(d);
      if (beforeHint) drill.preHint.add(d);
    } else if (!noDose && drill.waived.has(d)) {
      drill.waived.delete(d);
      drill.recalled.delete(d);
      drill.preHint.delete(d);
    }
  });
}

// What a row shows for item i: the alternative you named and its dose, else the usual answer.
function _shownText(item, i) {
  const p = drill.current;
  if (item.dose_of == null) {
    const k = drill.chosen?.get(i);
    const alt = k != null ? (item.alternatives || [])[k] : null;
    return alt ? `${alt.name} (alt. to ${item.short})` : item.short;
  }
  const k = drill.chosen?.get(item.dose_of);
  if (k == null) return item.short;
  const altName = ((p.items[item.dose_of].alternatives || [])[k] || {}).name || "that drug";
  return (item.alt_doses || [])[k] || `No checked dose for ${altName} — not asked`;
}

// A compound item is "recalled" once every part has been named (across any number of segments).
function _syncCompound(p) {
  p.items.forEach((item, i) => {
    const parts = _partsOf(item);
    if (!parts) return;
    const named = drill.parts.get(i) || new Set();
    if (named.size >= parts.length) drill.recalled.add(i);
    else drill.recalled.delete(i);
  });
}

// Named without help: either no hint was opened, or it was already credited before the hint.
function _unaided(i) {
  return !drill.skeleton || drill.preHint.has(i);
}

function _partUnaided(i, k) {
  return !drill.skeleton || (drill.preHintParts.get(i) || new Set()).has(k);
}

function _itemFullyUnaided(i) {
  const parts = _partsOf(drill.current.items[i]);
  if (!parts) return _unaided(i);
  return parts.every((_, k) => _partUnaided(i, k));
}

// What's already credited, for additive marks: the server leaves these out of the model's
// output, so a mark costs the size of the newest segment rather than the whole answer (long
// exams were timing out near the end). Replace marks (after an edit) send nothing — they must
// re-judge everything.
function _knownCredits() {
  const p = drill.current;
  const parts = {};
  for (const [i, ks] of drill.parts) if (ks.size) parts[i] = [...ks];
  return {
    items: [...drill.recalled].filter((i) => !_partsOf(p.items[i])),
    parts,
    acronym: drill.acronymOk,
  };
}

async function _gradeNow(p, answerText = _answerSoFar(), { additive = true } = {}) {
  const res = await fetch(`${BASE_PATH}api/drills/grade`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ unit_id: p.unit_id, answer: answerText, acronym: drillEls.acronym.value,
                           known: additive ? _knownCredits() : null,
                           ...(drill.seq && drill.seq.open ? { scope: [drill.seq.active], offset: drill.seq.offset } : {}) }),
  });
  const data = await parseJsonResponse(res);
  if (!res.ok || data.error) throw new Error(data.error || "Marking failed");
  data._answerLen = answerText.length;
  return data;
}

// Every tile filled → done. Clean sweep with no hints auto-advances; otherwise (some were
// revealed) it goes to the results so you can see what was hinted.
function _maybeFinishFromBoard() {
  const p = drill.current;
  if (!p || drill.finishing) return;
  if (drill.seq) {
    const i = drill.seq.active;
    if (drill.seq.open && (drill.recalled.has(i) || drill.revealed.has(i))) _seqAdvance(false);
    return;
  }
  const itemsDone = p.items.every((_, i) => drill.recalled.has(i) || drill.revealed.has(i));
  const acronymDone = !p.acronym || drill.acronymOk || drill.skeleton;
  if (!itemsDone || !acronymDone) return;
  // Guesses go to the results screen so a mis-marked one can be dismissed before it's scored.
  if (!drill.skeleton && drill.revealed.size === 0 && !drill.extras.some(_penalisedGuess)) autoAdvanceDrill();
  else finishDrill({ regrade: false });
}

// Long enough to read back the full list you just got; Enter, a tap on the board, or saying
// "next" moves on sooner.
const DRILL_WIN_HOLD_MS = 3500;
const RAPID_WIN_HOLD_MS = 1500;

async function autoAdvanceDrill() {
  drill.finishing = true;
  _setAnswerButtonsDisabled(true);
  drill.results = _buildResults();
  const sc = drillScore();
  drillEls.tiles.classList.add("drill-tiles-win");
  const extra = [DRILL_BANDS[sc.band], `${Math.round(100 * sc.score)}%`];
  if (sc.outOfOrder) extra.push(`${sc.outOfOrder} out of order`);
  if (sc.secPerItem != null) extra.push(`${sc.secPerItem.toFixed(1)} s/item`);
  drillEls.tileNote.textContent = `✓ All of them (${extra.join(" · ")}) — next one in a moment (Enter, tap, or say “next” to go now)`;
  _startPrefetch();
  const hold = new Promise((resolve) => {
    // Rapid-fire is one word — no list to read over, so move on quickly.
    const timer = setTimeout(resolve, ["rapid", "abx"].includes(drill.current?.source) ? RAPID_WIN_HOLD_MS : DRILL_WIN_HOLD_MS);
    drill.skipHold = () => { clearTimeout(timer); resolve(); };
  });
  await Promise.all([recordDrillAttempt(), hold]);
  drill.skipHold = null;
  drillEls.tiles.classList.remove("drill-tiles-win");
  loadDrillStats();
  loadNextDrill();
}

document.querySelector("#drill-answer-phase .drill-board").addEventListener("click", () => {
  if (drill.skipHold) drill.skipHold();
});

drillEls.btnCheck.addEventListener("click", () => finishDrill({ regrade: true }));
drillEls.answer.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
    e.preventDefault();
    finishDrill({ regrade: true });
  }
});
drillEls.acronym.addEventListener("keydown", (e) => {
  if (e.key === "Enter") {
    e.preventDefault();
    if (e.ctrlKey || e.metaKey) finishDrill({ regrade: true });
    else drillEls.answer.focus();
  }
});
drillEls.btnSkip.addEventListener("click", () => finishDrill({ regrade: false, skipped: true }));

async function finishDrill({ regrade, skipped = false }) {
  const p = drill.current;
  if (!p || drill.finishing) return;
  if (drill.seq && !regrade) await _seqFlush(); // Skip: still credit what was said in the open section
  drill.finishing = true;
  drill.skipped = skipped;
  clearTimeout(drill.typingTimer);
  _setAnswerButtonsDisabled(true);

  // Done: let a sentence still being transcribed finalise into the box first (briefly), then one
  // last mark over the full answer. Skip doesn't bother — it just shows the answers.
  if (regrade && drillMic.partial) {
    drillEls.btnCheck.textContent = "Marking…";
    for (let waited = 0; drillMic.partial && waited < 1500; waited += 100) {
      await new Promise((r) => setTimeout(r, 100));
    }
  }
  if (regrade && (drillEls.answer.value.trim() || drillEls.acronym.value.trim())) {
    drillEls.btnCheck.textContent = "Marking…";
    try {
      // The final word: one mark of the whole answer from scratch, REPLACING the live ticks.
      // Live marks only ever add, so a single wrong tick from any of them used to stick (a
      // cardiovascular review credited chest pain from "thrills, heaves"). If this mark fails,
      // the live ticks stand.
      if (drill.seq) {
        // Sequential exam: closed sections stand; re-mark only the open one.
        if (drill.seq.open) {
          const grade = await _gradeNow(p, _answerSoFar(), { additive: false });
          if (grade.graded_by !== "failed") _seqReplaceSection(grade, drill.seq.active);
        }
      } else {
        const grade = await _gradeNow(p, _answerSoFar(), { additive: false });
        if (grade.graded_by === "failed") drill.gradedBy = drill.gradedBy || "failed";
        else _applyGrade(grade, true, !drill.skeleton);
      }
    } catch (e) {
      if (!drill.gradedBy) drill.gradedBy = "failed";
    } finally {
      drillEls.btnCheck.textContent = "Done ✓";
    }
  }
  if (drill.current !== p) return; // topic switched while marking

  drill.results = _buildResults();
  renderDrillResults();
  _startPrefetch();
  _requestReview(p);
}

// Examiner-style feedback once the results are up: a line on each missed/implied item tied to
// what was actually said, and a verdict on each guess. Display only — never changes the score.
async function _requestReview(p) {
  const answer = drillEls.answer.value;
  if (!answer.trim()) return;
  const results = drill.results.filter((r) => !r.isAcronym).map((r) =>
    r.parts ? (_resultCredit(r) === 1 ? "recalled" : "missed")
      : r.state === "recalled" && !r.hinted && !r.tileRevealed ? "recalled"
      : r.state === "implied" && !r.hinted ? "implied" : "missed");
  const guesses = drill.extras.map((g) => g.quote);
  if (!results.some((x) => x !== "recalled") && !guesses.length) return;
  try {
    const res = await fetch(`${BASE_PATH}api/drills/review`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ unit_id: p.unit_id, answer, results, guesses }),
    });
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error || drill.current !== p || drillEls.resultPhase.hidden) return;
    drill.review = data;
    renderDrillResults();
  } catch (e) {
    console.error("Drill review failed:", e);
  }
}

function _buildResults() {
  const p = drill.current;
  const results = [];
  if (p.acronym) {
    // The letters on the tiles give the mnemonic away, so naming it only after the hint misses it.
    results.push({ state: drill.acronymOk ? "recalled" : "missed", hinted: drill.skeleton && !drill.preHintAcronym, isAcronym: true });
  }
  p.items.forEach((item, i) => {
    const parts = _partsOf(item);
    if (parts) {
      const named = drill.parts.get(i) || new Set();
      results.push({
        index: i,
        tileRevealed: drill.revealed.has(i),
        parts: parts.map((name, k) => ({ name, named: named.has(k), hinted: named.has(k) && !_partUnaided(i, k) })),
      });
      return;
    }
    const implied = !drill.recalled.has(i) && drill.implied.has(i);
    results.push({
      state: drill.recalled.has(i) ? "recalled" : implied ? "implied" : "missed",
      // named only after the hint was opened → a miss
      hinted: implied ? drill.skeleton && !drill.preHintImplied.has(i) : !_unaided(i),
      tileRevealed: drill.revealed.has(i),
      index: i,
    });
  });
  return results;
}

// 0-1 credit for one result row: compound items earn the fraction of parts named unaided.
function _resultCredit(r) {
  if (r.parts) return r.parts.filter((pt) => pt.named && !pt.hinted).length / r.parts.length;
  if (r.hinted || r.tileRevealed) return 0;
  return r.state === "recalled" ? 1 : r.state === "implied" ? 0.5 : 0;
}

function _resultCounts() {
  const total = drill.results.length;
  const correct = Math.round(drill.results.reduce((sum, r) => sum + _resultCredit(r), 0) * 100) / 100;
  return { total, correct };
}

// ---- Composite score (mirrors app/drills.py: composite_score — the server recomputes what it stores) ----

// When each stretch of the answer box was produced: [{end: char offset, t: ms}], in order.
function _noteTyped(len, t) {
  if (!drill.current || drill.finishing) return;
  drill.timeline.push({ end: len, t });
}

function _noteSpoken(start, end, startAt, endAt) {
  if (!drill.current || drill.finishing) return;
  drill.spoken = true;
  drill.timeline.push({ end: start, t: startAt }, { end, t: endAt });
}

// When the text at `offset` was said/typed: interpolated between the timeline points around it
// (a spoken segment runs from its first partial to its commit).
function _timeAt(offset) {
  const tl = drill.timeline;
  const j = tl.findIndex((pt) => pt.end >= offset);
  if (j < 0) return tl.length ? tl[tl.length - 1].t : null;
  const prev = tl[j - 1];
  if (!prev || prev.end >= offset || tl[j].end === prev.end) return tl[j].t;
  return prev.t + ((offset - prev.end) / (tl[j].end - prev.end)) * (tl[j].t - prev.t);
}

// Reading the question isn't recall time — the clock starts after a reading allowance.
function _readingAllowanceMs(prompt) {
  const words = (prompt || "").split(/\s+/).filter(Boolean).length;
  return Math.min(10000, Math.max(3000, words * 250));
}

// Indices (into `seq`) of a longest strictly increasing subsequence — everything outside it is
// what you'd have to move to put the list in order.
function _lisMembers(seq) {
  const tails = [], tailIdx = [], prev = new Array(seq.length).fill(-1);
  seq.forEach((v, i) => {
    let lo = 0, hi = tails.length;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (tails[mid] < v) lo = mid + 1; else hi = mid; }
    tails[lo] = v; tailIdx[lo] = i;
    prev[i] = lo > 0 ? tailIdx[lo - 1] : -1;
  });
  const keep = new Set();
  for (let i = tailIdx[tails.length - 1] ?? -1; i >= 0; i = prev[i]) keep.add(i);
  return keep;
}

// Fallback when a drill payload predates composite scoring (fetched from a server still running
// older code) — must match the constants in app/drills.py.
const DRILL_SCORING_DEFAULTS = {
  miss: 1, guess: { wrong: 0.5, off_list: 0.25, elsewhere: 0 }, order: 0.25,
  max_speed: 0.2, speed_target_s: { voice: 2.5, typed: 6 },
};

const DRILL_BANDS = {
  not_yet: "Not yet", shaky: "Shaky", solid: "Solid", fluent: "Fluent",
};

function drillScore() {
  const p = drill.current;
  const cfg = p.scoring || DRILL_SCORING_DEFAULTS;
  const { total, correct } = _resultCounts();
  const misses = Math.max(0, total - correct);
  const complete = misses < 1e-6;

  const guesses = drill.extras.filter((g) => !drill.dismissedGuesses.has(g.quote.toLowerCase()));
  const guessesWrong = guesses.filter((g) => g.kind === "wrong").length;
  // Station extras are open-ended: sensible content beyond the marksheet is "also reasonable".
  const guessesOffList = cfg.open_ended ? 0 : guesses.filter((g) => g.kind === "off_list").length;

  // Order: the items you named unaided, in the order you named them.
  const named = drill.results
    .filter((r) => !r.isAcronym && _resultCredit(r) > 0 && drill.spans.has(r.index))
    .map((r) => ({ index: r.index, at: drill.spans.get(r.index)[0] }))
    .sort((a, b) => a.at - b.at);
  const outOfOrderSet = new Set();
  if (p.ordered) {
    const keep = _lisMembers(named.map((n) => n.index));
    named.forEach((n, k) => { if (!keep.has(k)) outOfOrderSet.add(n.index); });
  }
  const outOfOrder = outOfOrderSet.size;

  // Pace: only for a complete recall — when the last item was said, per item.
  let durationMs = null, secPerItem = null;
  const mode = drill.spoken ? "voice" : "typed";
  if (complete) {
    const times = named.map((n) => _timeAt(drill.spans.get(n.index)[1])).filter((t) => t != null);
    if (times.length) {
      durationMs = Math.max(0, Math.round(Math.max(...times) - drill.shownAt - _readingAllowanceMs(p.prompt)));
      // Per thing asked for — a compound item counts each part (drills.recall_targets).
      const targets = p.items.reduce((n, it) => n + (_partsOf(it) ? it.parts.length : 1), 0);
      secPerItem = durationMs / 1000 / targets;
    }
  }
  const target = cfg.speed_target_s[mode];
  const slow = secPerItem == null ? 0 : cfg.max_speed * Math.min(1, Math.max(0, (secPerItem - target) / target));

  const lost = cfg.miss * misses + cfg.guess.wrong * guessesWrong + cfg.guess.off_list * guessesOffList
    + cfg.order * outOfOrder + slow;
  const score = total ? Math.max(0, (total - lost) / total) : 0;
  let band;
  if (!complete) band = "not_yet";
  else if (guessesWrong || guessesOffList || outOfOrder) band = "shaky";
  else if (secPerItem == null || slow > 0) band = "solid";
  else band = "fluent";
  return {
    score, band, total, correct, misses, guesses, guessesWrong, guessesOffList,
    outOfOrder, outOfOrderSet, durationMs, secPerItem, target, mode,
  };
}

function _bandChip(band) {
  const b = document.createElement("span");
  b.className = `drill-band ${band}`;
  b.textContent = DRILL_BANDS[band] || band;
  return b;
}

function _fmtCost(n) {
  return `−${Math.round(n * 100) / 100}`;
}

function renderDrillBreakdown(sc) {
  const cfg = drill.current.scoring || DRILL_SCORING_DEFAULTS;
  const got = `${_fmtScore(Math.round(sc.correct * 10) / 10)}/${sc.total}`;
  const bits = [_isSeqSource(drill.current.source) ? `${got} sections`
    : ["grill", "rapid", "frame", "cond", "abx", "img"].includes(drill.current.source) ? `${got} answer points`
    : cfg.open_ended ? `${got} of this station's marking points` : `${got} recalled`];
  if (sc.guessesWrong) bits.push(`${sc.guessesWrong} wrong guess${sc.guessesWrong === 1 ? "" : "es"} (${_fmtCost(sc.guessesWrong * cfg.guess.wrong)})`);
  if (sc.guessesOffList) bits.push(`${sc.guessesOffList} off-list (${_fmtCost(sc.guessesOffList * cfg.guess.off_list)})`);
  const reasonable = cfg.open_ended ? sc.guesses.filter((g) => g.kind === "off_list").length : 0;
  if (reasonable) bits.push(`${reasonable} also reasonable (no penalty)`);
  if (drill.current.ordered) bits.push(sc.outOfOrder ? `${sc.outOfOrder} out of order (${_fmtCost(sc.outOfOrder * cfg.order)})` : "in order");
  if (sc.secPerItem != null) bits.push(`${sc.secPerItem.toFixed(1)} s/item (target ${sc.target} ${sc.mode === "voice" ? "spoken" : "typed"})`);
  drillEls.resultBreakdown.innerHTML = "";
  drillEls.resultBreakdown.append(_bandChip(sc.band), document.createTextNode(bits.join(" · ")));
}

function renderDrillGuesses(sc) {
  const box = drillEls.resultGuesses;
  box.innerHTML = "";
  box.hidden = !drill.extras.length;
  if (!drill.extras.length) return;
  const h = document.createElement("h4");
  const penalised = drill.extras.some(_penalisedGuess);
  h.textContent = penalised
    ? "Not in this section — tap a guess if it was marked wrongly"
    : drill.current.source === "grill"
      ? "Not on this card's answer list (no penalty unless wrong)"
    : drill.current.scoring?.open_ended
      ? "Also reasonable — not on this station's marksheet (no penalty)"
      : "Right, but from another section (no penalty)";
  const ul = document.createElement("ul");
  const note = (li, g) => {
    const v = drill.review?.guesses?.[g.quote];
    if (!v || !v.note) return;
    const n = document.createElement("div");
    n.className = `drill-guess-note ${v.verdict}`;
    n.textContent = (v.verdict === "correct" ? "✓ " : v.verdict === "conditional" ? "◐ " : "✗ ") + v.note;
    li.appendChild(n);
  };
  drill.extras.forEach((g) => {
    if (g.kind === "off_list" && drill.current.scoring?.open_ended) {
      const li = document.createElement("li");
      const b = document.createElement("span");
      b.className = "drill-guess elsewhere";
      b.textContent = `“${g.quote}”`;
      b.title = drill.current.source === "grill"
        ? "Not one of this card's answer points — no penalty"
        : "Reasonable, just not what this station's examiner was marking — no penalty";
      li.appendChild(b);
      note(li, g);
      ul.appendChild(li);
      return;
    }
    if (g.kind === "dose") {
      // Rx: a wrong dose already counts as the missed dose row — shown, not charged again.
      const li = document.createElement("li");
      const b = document.createElement("span");
      b.className = "drill-guess dose";
      b.textContent = `“${g.quote}” ✗ dose`;
      b.title = "Not the right dose: counted as the missed dose, not as an extra wrong guess";
      li.appendChild(b);
      note(li, g);
      ul.appendChild(li);
      return;
    }
    if (g.kind === "elsewhere") {
      const li = document.createElement("li");
      const b = document.createElement("span");
      b.className = "drill-guess elsewhere";
      b.textContent = `“${g.quote}” → ${g.where || "another section"}`;
      b.title = "On this checklist, under a different section — no penalty";
      li.appendChild(b);
      note(li, g);
      ul.appendChild(li);
      return;
    }
    const key = g.quote.toLowerCase();
    const dismissed = drill.dismissedGuesses.has(key);
    const li = document.createElement("li");
    const b = document.createElement("button");
    b.type = "button";
    b.className = `drill-guess ${g.kind}` + (dismissed ? " dismissed" : "");
    b.textContent = `“${g.quote}”` + (g.kind === "wrong" ? " ✗" : "");
    b.title = dismissed ? "Dismissed — tap to count it again"
      : g.kind === "wrong" ? "Doesn't belong here (counts as a guess)" : "Reasonable, but not on this checklist (half a guess)";
    b.addEventListener("click", () => {
      if (dismissed) drill.dismissedGuesses.delete(key); else drill.dismissedGuesses.add(key);
      renderDrillResults();
    });
    li.appendChild(b);
    note(li, g);
    ul.appendChild(li);
  });
  box.append(h, ul);
}

function renderDrillResults() {
  const p = drill.current;
  drillEls.answerPhase.hidden = true;
  drillEls.resultPhase.hidden = false;
  drillEls.resultTitle.textContent = p.title;
  if (p.source === "img" && p.image) {
    // The credit can name the condition (Commons titles often do), so it waits for the answer.
    const c = p.image.credit || {};
    drillEls.resultCase.hidden = false;
    drillEls.resultCase.replaceChildren(document.createTextNode("Image: "));
    const label = [c.title, c.author, c.licence].filter(Boolean).join(" · ");
    if (c.page) {
      const a = document.createElement("a");
      a.href = c.page; a.target = "_blank"; a.rel = "noopener noreferrer"; a.textContent = label;
      drillEls.resultCase.appendChild(a);
    } else {
      drillEls.resultCase.append(label);
    }
    if (p.user_edited) drillEls.resultCase.append(" · ✏️ Your edit");
  } else if (p.source === "frame" && p.format === "case") {
    drillEls.resultCase.hidden = false;
    drillEls.resultCase.textContent = "Worked case — the answer is computed by a calculator from this patient's values.";
  } else if (["rapid", "grill", "frame", "emerg", "cond", "abx"].includes(p.source) && p.sources && p.sources.length) {
    // Source-checked cards (Rx, and grilling cards built from a guideline document): show the
    // pages that confirm the answer.
    drillEls.resultCase.hidden = false;
    drillEls.resultCase.replaceChildren(document.createTextNode(p.user_edited ? "✏️ Your edit · originally confirmed by: " : "Confirmed by: "));
    p.sources.forEach((src, k) => {
      if (k) drillEls.resultCase.append(" · ");
      const a = document.createElement("a");
      a.href = src.url;
      a.target = "_blank";
      a.rel = "noopener noreferrer";
      let host = "";
      try { host = new URL(src.url).hostname.replace(/^www\./, ""); } catch {}
      a.textContent = host || src.title;
      a.title = `${src.title}\n“${src.quote}”`;
      drillEls.resultCase.appendChild(a);
    });
  } else if (p.source === "grill" || p.source === "rapid") {
    drillEls.resultCase.hidden = false;
    drillEls.resultCase.textContent = p.provenance === "vault"
      ? "From your own drug-counselling flashcards (tidied and checked)."
      : p.reviewed ? "Reviewed." : "AI-written and AI-checked, not yet reviewed by you — flag it if anything's wrong.";
  } else {
    drillEls.resultCase.hidden = !p.case_label;
    drillEls.resultCase.textContent = p.case_label ? `From station: ${p.case_label}` : "";
  }
  drillEls.resultExplain.hidden = !p.explanation;
  drillEls.resultExplain.textContent = p.explanation ? `💡 ${p.explanation}` : "";
  const sc = drillScore();
  const pct = Math.round(100 * sc.score);
  drillEls.resultScore.textContent = `${pct}%`;
  drillEls.resultScore.className = "drill-result-score " + scoreClass(pct);
  renderDrillBreakdown(sc);
  renderDrillGuesses(sc);

  // Always in checklist order — re-sorting (e.g. missed-first on a skip) scrambles a mnemonic's
  // letter sequence, which is the very thing being learned. Misses stand out by colour instead.
  drillEls.resultItems.innerHTML = "";
  drillEls.resultItems.classList.toggle("full-exam", _isSeqSource(p.source));
  drill.resultGroup = null;
  drill.results.forEach((r) => {
    const li = document.createElement("li");
    if (r.parts) return _placeResultRow(_renderCompoundResult(r, p, sc.outOfOrderSet.has(r.index)), p.items[r.index]);
    const usedHint = r.hinted || r.tileRevealed;
    let cls, icon, why;
    if (r.tileRevealed) { cls = "hinted"; icon = "💡"; why = "revealed by hint"; }
    else if (r.state === "recalled" && usedHint) { cls = "hinted"; icon = "💡"; why = "recalled after hint"; }
    else if (r.state === "recalled") { cls = "recalled"; icon = "✓"; why = sc.outOfOrderSet.has(r.index) ? "↕ out of order" : ""; }
    else if (r.state === "implied" && !r.hinted) { cls = "implied"; icon = "½"; why = "implied — say it outright for full marks"; }
    else { cls = "missed"; icon = "✗"; why = ""; }
    li.className = `drill-result-item ${cls}` + (r.tileRevealed ? "" : " flippable");
    if (!r.isAcronym) li.dataset.rb = String(r.index);

    const iconEl = document.createElement("span");
    iconEl.className = "drill-result-icon";
    iconEl.textContent = icon;
    const body = document.createElement("div");
    body.className = "drill-result-body";
    const head = document.createElement("div");
    head.className = "drill-result-short";
    if (r.isAcronym) {
      head.textContent = `Mnemonic: ${p.acronym}`;
    } else {
      const item = p.items[r.index];
      const tag = document.createElement("span");
      tag.className = "tree-letter-tag";
      tag.textContent = item.letter;
      const path = _isSeqSource(p.source) ? _sectionPath(item) : null;
      head.append(tag, document.createTextNode(" " + (path ? path.name : _shownText(item, r.index))));
      if (item.detail) {
        const d = document.createElement("div");
        d.className = "drill-result-detail";
        d.dataset.rb = `${r.index}d`;
        d.textContent = item.detail;
        if (item.dose_of != null && drill.chosen.has(item.dose_of)) {
          const alt = (p.items[item.dose_of].alternatives || [])[drill.chosen.get(item.dose_of)];
          if (alt) d.textContent = `Dose of ${alt.name}`;
        }
        body.appendChild(d);
      }
      if (item.sub && item.sub.length) {
        const ul = document.createElement("ul");
        ul.className = "drill-result-sub";
        item.sub.forEach((t) => {
          const s = document.createElement("li");
          s.textContent = t;
          ul.appendChild(s);
        });
        body.appendChild(ul);
      }
    }
    body.prepend(head);
    if (why) {
      const w = document.createElement("span");
      w.className = "drill-result-why" + (why.startsWith("↕") ? " order" : "");
      w.textContent = why;
      head.appendChild(w);
    }
    const coach = !r.isAcronym && cls !== "recalled" && drill.review?.coaching?.[r.index];
    if (coach) {
      const c = document.createElement("div");
      c.className = "drill-result-coach";
      c.textContent = `↳ ${coach}`;
      body.appendChild(c);
    }
    li.append(iconEl, body);
    if (!r.tileRevealed) {
      li.title = "Tap to flip if the marking got this wrong";
      li.addEventListener("click", () => {
        r.state = r.state === "recalled" ? "missed" : "recalled";
        renderDrillResults();
      });
    }
    if (r.isAcronym) drillEls.resultItems.appendChild(li);
    else _placeResultRow(li, p.items[r.index]);
  });

  const notes = [];
  if (drill.skipped) {
    const missed = drill.results.filter((r) => _resultCredit(r) < 1).length;
    notes.push(`Skipped — the ${missed} in red are what you hadn't got; they count as misses so this comes back sooner.`);
  } else if (drill.gradedBy === "llm") notes.push("Marked by AI — tap any item to flip it if that's wrong.");
  else if (drill.gradedBy === "failed") notes.push("Marking failed — tap what you got.");
  else if (!drillEls.answer.value.trim()) notes.push("Nothing recorded — tap any item you did recall in your head.");
  if (drill.skeleton) notes.push("You used the hint — what you'd named before it still counts; the rest are misses.");
  const rb = _readbackSync();
  if (drillMic.active && !rb.pending) notes.push("Say “next” to continue.");
  drillEls.resultNote.textContent = notes.join(" ");
  drillEls.btnNext.disabled = rb.pending;
  drillEls.btnFlag.disabled = false;
  drillEls.btnFlag.textContent = "⚑ Flag this question — something was wrong with it or its marking";
  drillEls.btnEdit.hidden = !drill.current?.editable;
  if (!drillMic.active && !rb.pending) drillEls.btnNext.focus({ preventScroll: true });
}

// ---- Read-back: say the answers aloud before moving on ----
//
// When a drill wasn't a clean sweep, the answer screen stays until you've read its lines out
// loud — every item ("all", the default) or only what you missed ("missed"); a compound item's
// parts are separate lines. Matched locally against the live transcript (no model call): a line
// counts once ~70% of its key words are heard close together, with slack for STT spelling.
// Detail text, nested steps and explanations stay on screen but aren't required. Reading the
// last line auto-advances. Not enforced while voice is off (there's no way to hear it).

const READBACK_COVERAGE = 0.7;
const READBACK_ADVANCE_MS = 1200;
const RB_STOP = new Set(("a an and or the of to in on at for with by from as is are be if it its "
  + "this that these those any each per via into than then also e g eg ie i.e vs etc").split(" "));
const RB_NUM = { one: "1", two: "2", three: "3", four: "4", five: "5", six: "6", seven: "7",
  eight: "8", nine: "9", ten: "10", eleven: "11", twelve: "12", first: "1", second: "2",
  third: "3", fourth: "4", fifth: "5", sixth: "6" };

const readbackEls = {
  wrap: document.getElementById("drill-readback"),
  label: document.getElementById("drill-readback-label"),
  fill: document.getElementById("drill-readback-fill"),
  heard: document.getElementById("drill-readback-heard"),
  skip: document.getElementById("btn-drill-readback-skip"),
};

function _rbWords(text) {
  return text.toLowerCase().replace(/(\d+)(st|nd|rd|th)\b/g, "$1").replace(/[^a-z0-9]+/g, " ")
    .split(" ").filter((w) => w && !RB_STOP.has(w))
    .map((w) => RB_NUM[w] || (w.length > 4 ? w.replace(/(ings|ing|ies|es|ed|s)$/, "") : w));
}

function _rbEditDistanceAtMost1(a, b) {
  if (Math.abs(a.length - b.length) > 1) return false;
  let i = 0, j = 0, edits = 0;
  while (i < a.length && j < b.length) {
    if (a[i] === b[j]) { i++; j++; continue; }
    if (++edits > 1) return false;
    if (a.length > b.length) i++;
    else if (b.length > a.length) j++;
    else { i++; j++; }
  }
  return edits + (a.length - i) + (b.length - j) <= 1;
}

function _rbSame(a, b) {
  if (a === b) return true;
  if (Math.min(a.length, b.length) < 4) return false;
  if (a.length >= 6 && b.length >= 6 && a.slice(0, 6) === b.slice(0, 6)) return true; // palpate/palpation
  return _rbEditDistanceAtMost1(a, b);
}

// Fraction of a line's key words heard within one stretch of the transcript about its length.
function _rbCoverage(target, heard) {
  const n = target.length;
  if (!n) return 1;
  const win = 2 * n + 3;
  let best = 0;
  for (let s = 0; s < Math.max(1, heard.length - n + 1); s++) {
    const span = heard.slice(s, s + win);
    let got = 0;
    for (const w of target) if (span.some((h) => _rbSame(w, h))) got++;
    if (got > best) best = got;
    if (best === n) break;
  }
  return best / n;
}

function _readbackMode() {
  return drill.daily?.readback || "all";
}

function _readbackTargets() {
  const p = drill.current;
  const mode = _readbackMode();
  const out = [];
  for (const r of drill.results || []) {
    if (r.isAcronym) continue;
    const item = p.items[r.index];
    if (r.parts) {
      const missing = r.parts.map((pt, k) => [pt, k]).filter(([pt]) => !(pt.named && !pt.hinted));
      // The section's own step ("Auscultates with diaphragm in 4 positions") as well as its parts.
      if (mode === "all" || missing.length) out.push({ id: String(r.index), text: item.heading });
      for (const [pt, k] of mode === "all" ? r.parts.map((pt, k) => [pt, k]) : missing) {
        out.push({ id: `${r.index}:${k}`, text: pt.name });
      }
    } else if (drill.waived.has(r.index)) {
      continue;
    } else if (mode === "all" || _resultCredit(r) < 1) {
      out.push({ id: String(r.index), text: _shownText(item, r.index).replace(/ \(alt\. to .*\)$/, "") });
      // The how-to line under it (e.g. "rolls into left lateral position…") is part of the answer
      // — unless it's a dose row's label, or a drug whose dose has its own row.
      const dosed = p.items.some((it) => it.dose_of === r.index);
      if (item.detail && item.dose_of == null && !dosed) out.push({ id: `${r.index}d`, text: item.detail });
    }
  }
  return out.map((t) => ({ ...t, words: _rbWords(t.text) })).filter((t) => t.words.length);
}

// Called from every results render (flips and the coaching review re-render too): works out
// which lines are required, applies the lock to Next, and paints what's been read so far.
function _readbackSync() {
  const imperfect = (drill.results || []).some((r) => !r.isAcronym && _resultCredit(r) < 1);
  if (!drill.readback) drill.readback = { heard: [], partial: [], read: new Set(), unticked: new Set(), skipped: false, done: false };
  const rb = drill.readback;
  rb.targets = _readbackMode() !== "off" && imperfect && drillMic.wanted ? _readbackTargets() : [];
  rb.pending = !rb.skipped && !rb.done && rb.targets.some((t) => !rb.read.has(t.id));
  _readbackCheck();
  _readbackPaint();
  return rb;
}

function readbackHear(text, committed) {
  const rb = drill.readback;
  if (!rb || !rb.pending) return;
  const words = _rbWords(text);
  if (committed) { rb.heard.push(...words); rb.partial = []; }
  else rb.partial = words;
  _readbackCheck();
  _readbackPaint();
  readbackEls.heard.textContent = text ? `“${text}”` : "";
}

function _readbackCheck() {
  const rb = drill.readback;
  if (!rb || !rb.pending) return;
  // Only the recent stretch can complete a new line; once read, a line stays read.
  const all = rb.heard.concat(rb.partial);
  for (const t of rb.targets) {
    if (rb.read.has(t.id) || rb.unticked.has(t.id)) continue;
    const need = t.words.length <= 2 ? t.words.length : Math.ceil(READBACK_COVERAGE * t.words.length);
    if (_rbCoverage(t.words, all) * t.words.length >= need) rb.read.add(t.id);
  }
  if (rb.targets.every((t) => rb.read.has(t.id))) _readbackFinish();
}

function _readbackFinish() {
  const rb = drill.readback;
  if (rb.done) return;
  rb.done = true;
  rb.pending = false;
  drillEls.btnNext.disabled = false;
  const p = drill.current;
  clearTimeout(drill.readbackTimer);
  drill.readbackTimer = setTimeout(() => {
    if (drill.current !== p || drillEls.resultPhase.hidden || !flagEls.panel.hidden) return;
    if (!drillEls.btnNext.disabled) drillEls.btnNext.click();
  }, READBACK_ADVANCE_MS);
}

function _readbackPaint() {
  const rb = drill.readback;
  const required = new Set(rb.targets.map((t) => t.id));
  const active = rb.targets.length > 0 && !rb.skipped;
  drillEls.resultItems.querySelectorAll("[data-rb]").forEach((el) => {
    const id = el.dataset.rb;
    // A row's id is its item index; a compound item's parts are "index:k", a detail line "indexd".
    el.classList.toggle("rb-required", required.has(id) && !rb.read.has(id));
    el.classList.toggle("rb-read", rb.read.has(id));
    // The tick box sits at the start of the line's own text — a row's heading, not the whole row.
    const host = el.matches(".drill-result-item") ? el.querySelector(".drill-result-short") : el;
    let box = host && [...host.children].find((c) => c.matches("input.rb-check"));
    if (!active || !required.has(id)) { box?.remove(); return; }
    if (!box) box = _readbackCheckbox(id, host);
    box.checked = rb.read.has(id);
    box.disabled = rb.done;
  });
  readbackEls.wrap.hidden = !active;
  if (!active) {
    drillEls.btnNext.textContent = "Next drill →";
    return;
  }
  const got = rb.targets.filter((t) => rb.read.has(t.id)).length;
  const total = rb.targets.length;
  readbackEls.fill.style.width = `${(100 * got) / total}%`;
  readbackEls.wrap.classList.toggle("done", rb.done);
  readbackEls.skip.hidden = rb.done;
  readbackEls.label.textContent = rb.done
    ? `✓ All read out (${total}/${total}) — moving on…`
    : `📖 Read the ${_readbackMode() === "all" ? "answer" : "misses"} out loud · ${got}/${total}`;
  drillEls.btnNext.textContent = rb.done ? "Next drill →" : `Read it out to continue · ${got}/${total}`;
  drillEls.btnNext.disabled = rb.pending;
}

// Manual tick for a line the STT won't get ("Pemberton's sign") — counts the same as saying it.
function _readbackCheckbox(id, host) {
  const box = document.createElement("input");
  box.type = "checkbox";
  box.className = "rb-check";
  box.title = "Mark as read out";
  box.setAttribute("aria-label", "Mark as read out");
  // The row underneath flips the marking on click — a tick here must never do that.
  box.addEventListener("click", (e) => e.stopPropagation());
  box.addEventListener("change", () => {
    const rb = drill.readback;
    if (!rb || rb.done) return;
    // An untick is deliberate — the transcript doesn't get to re-tick that line.
    if (box.checked) { rb.read.add(id); rb.unticked.delete(id); }
    else { rb.read.delete(id); rb.unticked.add(id); }
    rb.pending = rb.targets.some((t) => !rb.read.has(t.id));
    if (rb.pending) _readbackCheck(); // a tick can't complete lines by itself, but keep it in sync
    else _readbackFinish();           // the last line ticked by hand
    _readbackPaint();
  });
  host.prepend(box);
  return box;
}

readbackEls.skip.addEventListener("click", () => {
  if (!drill.readback) return;
  drill.readback.skipped = true;
  drill.readback.pending = false;
  _readbackPaint();
  drillEls.btnNext.disabled = false;
  drillEls.btnNext.focus({ preventScroll: true });
});

// Full exams: a sub-section like "Hands Examination → Inspection (Bilateral)" is shown as an
// indented "Inspection (Bilateral)" under one "Hands Examination" group heading.
function _sectionPath(item) {
  const segs = (item.heading || item.short || "").split(" → ");
  return segs.length > 1 ? { parent: segs.slice(0, -1).join(" → "), name: segs[segs.length - 1] } : null;
}

// Appends a results row, adding its group heading first when a new parent section starts.
function _placeResultRow(row, item) {
  const path = _isSeqSource(drill.current?.source) ? _sectionPath(item) : null;
  if (path && path.parent !== drill.resultGroup) {
    const g = document.createElement("li");
    g.className = "drill-result-group";
    g.textContent = path.parent;
    drillEls.resultItems.appendChild(g);
  }
  drill.resultGroup = path ? path.parent : null;
  if (path) row.classList.add("drill-result-sub");
  drillEls.resultItems.appendChild(row);
}

function _renderCompoundResult(r, p, outOfOrder = false) {
  const item = p.items[r.index];
  const credit = _resultCredit(r);
  const anyNamed = r.parts.some((pt) => pt.named);
  const li = document.createElement("li");
  let cls, icon;
  if (credit === 1) { cls = "recalled"; icon = "✓"; }
  else if (credit > 0) { cls = "partial"; icon = "◐"; }
  else if (anyNamed || r.tileRevealed) { cls = "hinted"; icon = "💡"; }
  else { cls = "missed"; icon = "✗"; }
  li.className = `drill-result-item ${cls} flippable`;
  li.dataset.rb = String(r.index);
  const iconEl = document.createElement("span");
  iconEl.className = "drill-result-icon";
  iconEl.textContent = icon;
  const body = document.createElement("div");
  body.className = "drill-result-body";
  const head = document.createElement("div");
  head.className = "drill-result-short";
  const tag = document.createElement("span");
  tag.className = "tree-letter-tag";
  tag.textContent = item.letter;
  const got = r.parts.filter((pt) => pt.named && !pt.hinted).length;
  const path = _isSeqSource(p.source) ? _sectionPath(item) : null;
  head.append(tag, document.createTextNode(` ${path ? path.name : item.heading}`));
  const frac = document.createElement("span");
  frac.className = "drill-result-why";
  frac.textContent = `${got}/${r.parts.length}`;
  head.appendChild(frac);
  if (outOfOrder) {
    const o = document.createElement("span");
    o.className = "drill-result-why order";
    o.textContent = "↕ out of order";
    head.appendChild(o);
  }
  const ul = document.createElement("ul");
  ul.className = "drill-result-parts";
  r.parts.forEach((pt, k) => {
    const pli = document.createElement("li");
    pli.className = pt.named ? (pt.hinted ? "hinted" : "named") : "missed";
    pli.textContent = `${pt.named ? (pt.hinted ? "💡" : "✓") : "✗"} ${pt.name}`;
    pli.dataset.rb = `${r.index}:${k}`;
    ul.appendChild(pli);
  });
  body.append(head, ul);
  li.append(iconEl, body);
  // Tap to override the marking: all parts on (if not already full) or all off.
  li.title = "Tap to flip if the marking got this wrong";
  li.addEventListener("click", () => {
    const full = credit === 1;
    r.parts.forEach((pt) => {
      if (full) { pt.named = false; pt.hinted = false; }
      else if (!pt.named) pt.named = true;
    });
    renderDrillResults();
  });
  return li;
}

async function recordDrillAttempt() {
  const p = drill.current;
  if (!p || !drill.results) return;
  const credits = drill.results.map(_resultCredit);
  const itemResults = drill.results.map((r, idx) => {
    if (r.parts) {
      const c = credits[idx];
      return c === 1 ? "recalled" : c > 0 ? "partial" : r.parts.some((pt) => pt.named) || r.tileRevealed ? "hinted" : "missed";
    }
    if (r.tileRevealed || (r.hinted && r.state !== "missed")) return "hinted";
    return r.state; // "recalled" | "implied" | "missed"
  });
  const sc = drillScore();
  drill.session.done += 1;
  drill.session.correct += sc.score * sc.total;
  drill.session.total += sc.total;
  updateDrillSessionScore();
  bumpDrillDaily();
  try {
    await fetch(`${BASE_PATH}api/drills/attempt`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        unit_id: p.unit_id,
        checklist_id: p.checklist_id,
        item_results: itemResults,
        credits,
        hinted: drill.skeleton,
        skipped: drill.skipped,
        guesses_wrong: sc.guessesWrong,
        guesses_off_list: sc.guessesOffList,
        out_of_order: sc.outOfOrder,
        duration_ms: sc.durationMs,
        input_mode: sc.mode,
        answer: [drillEls.acronym.value.trim() && `[mnemonic] ${drillEls.acronym.value.trim()}`,
          drillEls.answer.value].filter(Boolean).join("\n"),
        extras: drill.extras.map((g) => ({ ...g, dismissed: drill.dismissedGuesses.has(g.quote.toLowerCase()) })),
      }),
    });
  } catch (e) {
    console.error("Failed to record drill attempt:", e);
  }
}

function updateDrillSessionScore() {
  const s = drill.session;
  if (!s.done) { drillEls.sessionScore.textContent = ""; return; }
  const pct = s.total ? Math.round((100 * s.correct) / s.total) : 0;
  drillEls.sessionScore.textContent = `This session: ${s.done} drill${s.done === 1 ? "" : "s"} · ${pct}%`;
}

// ⚑ Flag: say what went wrong (reason + optional comment, typed or spoken). The flag carries the
// question, the full answer and how it was marked; the server takes the question out of rotation
// and repairs it in the background (app/drill_feedback.py). The attempt is NOT recorded.
const flagEls = {
  panel: document.getElementById("drill-flag-panel"),
  reasons: document.querySelectorAll("#drill-flag-panel [data-reason]"),
  comment: document.getElementById("drill-flag-comment"),
  send: document.getElementById("btn-drill-flag-send"),
  cancel: document.getElementById("btn-drill-flag-cancel"),
};
drill.flagReason = null;

function _openFlagPanel(open) {
  flagEls.panel.hidden = !open;
  drillEls.btnFlag.hidden = open;
  if (!open) return;
  drill.flagReason = null;
  flagEls.comment.value = "";
  flagEls.reasons.forEach((b) => b.classList.remove("active"));
  flagEls.send.disabled = true;
  flagEls.panel.scrollIntoView({ block: "nearest", behavior: "smooth" });
}

flagEls.reasons.forEach((b) => b.addEventListener("click", () => {
  drill.flagReason = b.dataset.reason;
  flagEls.reasons.forEach((x) => x.classList.toggle("active", x === b));
  flagEls.send.disabled = false;
}));
flagEls.cancel.addEventListener("click", () => _openFlagPanel(false));

drillEls.btnFlag.addEventListener("click", () => {
  if (!drill.current || drillEls.btnFlag.disabled) return;
  _openFlagPanel(true);
});

async function sendDrillFlag() {
  const p = drill.current;
  if (!p || flagEls.send.disabled) return;
  flagEls.send.disabled = drillEls.btnNext.disabled = true;
  flagEls.send.textContent = "Sent — not counted";
  const results = (drill.results || []).filter((r) => !r.isAcronym).map((r) =>
    r.parts ? (_resultCredit(r) === 1 ? "recalled" : _resultCredit(r) > 0 ? "partial" : "missed")
      : r.tileRevealed ? "revealed" : r.hinted && r.state !== "missed" ? "hinted" : r.state);
  try {
    await fetch(`${BASE_PATH}api/drills/flag`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        unit_id: p.unit_id,
        prompt: p.prompt,
        answer: drillEls.answer.value,
        reason: drill.flagReason || "other",
        comment: flagEls.comment.value.trim(),
        results,
        guesses: drill.extras.map((g) => ({ quote: g.quote, kind: g.kind })),
      }),
    });
  } catch (e) {
    console.error("Failed to flag drill:", e);
  }
  flagEls.send.textContent = "Send flag";
  _openFlagPanel(false);
  loadDrillStats();
  loadNextDrill();
}
flagEls.send.addEventListener("click", sendDrillFlag);

drillEls.btnNext.addEventListener("click", async () => {
  if (drillEls.btnNext.disabled) return;
  drillEls.btnNext.disabled = true;
  await recordDrillAttempt();
  loadDrillStats();
  loadNextDrill();
});

// Enter advances from the results view (the Next button is focused, but this also covers focus
// having wandered after flipping an item).
document.addEventListener("keydown", (e) => {
  if (e.key !== "Enter" || !screens.drills.classList.contains("active")) return;
  if (drill.skipHold) { e.preventDefault(); drill.skipHold(); return; }
  if (drillEls.resultPhase.hidden || drillEls.btnNext.disabled) return;
  if (!flagEls.panel.hidden) return; // typing a flag comment
  if (!settingsEls.modal.hidden || document.activeElement === searchEls.input) return;
  if (document.activeElement === drillEls.btnNext) return; // native click handles it
  e.preventDefault();
  drillEls.btnNext.click();
});

// ---- Voice drills ----
//
// Input only — nothing is ever spoken back. The mic is captured as raw PCM (Web Audio, routed
// through a muted gain node so nothing plays) and streamed straight from the browser to
// ElevenLabs realtime STT (Scribe v2 Realtime) using a single-use token from our server, biased
// with each drill's keyterms (its item headings + mnemonic). The mic stays open across drills;
// only the transcription session is swapped when a new drill appears, since keyterms are fixed
// per session — audio spoken while the new session connects is buffered and flushed, not lost.
//
// Live partial transcripts feed the tile marking while you're mid-sentence; each committed
// segment (after a short pause) is appended to the answer box, where you can see and edit what
// was heard. A segment that's just "hint" / "skip" / "done" / "next" is a command instead.
//
// If realtime can't connect (3 failures in a row), it falls back to the older approach: cut the
// audio into chunks at pauses and send each to batch Scribe v2 — slower and less accurate
// (each chunk is transcribed without the context of the others), but still keyterm-biased.

const STT_RATES = [8000, 16000, 22050, 24000, 44100, 48000];
const STT_MAX_QUEUE_CHUNKS = 120;      // ~10s of audio buffered while a session connects
const STT_TOKEN_MAX_AGE_MS = 12 * 60 * 1000; // tokens last 15 min
const FALLBACK_SILENCE_MS = 700;
const FALLBACK_MAX_CHUNK_MS = 8000;

const drillMic = {
  wanted: true,
  active: false,
  mode: "realtime",      // or "chunked" (fallback)
  stream: null, ctx: null, source: null, processor: null, mute: null,
  rate: 16000, sendRate: 16000,
  ws: null, wsUnitId: null, ready: false, connGen: 0, failures: 0,
  queue: [], partial: "",
  spareToken: null,      // {promise, at}
  // chunked fallback state
  fb: { speaking: false, onsetAt: null, silenceAt: null, startedAt: 0, samples: [], pending: 0 },
};

drillEls.btnMic.addEventListener("click", () => {
  drillMic.wanted = !drillMic.wanted;
  if (drillMic.wanted) startDrillMic();
  else stopDrillMic();
  _renderDrillMicToggle();
});

function _renderDrillMicToggle() {
  drillEls.btnMic.textContent = drillMic.wanted ? "🎤 Voice on" : "🎤 Voice off";
  drillEls.btnMic.classList.toggle("on", drillMic.wanted);
  drillEls.btnMic.setAttribute("aria-pressed", String(drillMic.wanted));
  drillEls.voiceCmds.hidden = !drillMic.wanted;
}
_renderDrillMicToggle();

function _setDrillMicStatus(text) {
  drillEls.micStatus.hidden = !text;
  drillEls.micStatus.textContent = text || "";
}

function _drillMicIdleStatus() {
  if (!drillMic.active) return;
  if (drillMic.mode === "realtime") {
    if (!drillMic.ready) return _setDrillMicStatus("🎤 Connecting…");
    return _setDrillMicStatus(drillMic.partial ? `🎤 ${drillMic.partial}` : "🎤 Listening…");
  }
  _setDrillMicStatus(drillMic.fb.speaking ? "🎤 Hearing you…"
    : drillMic.fb.pending ? "🎤 Listening… (transcribing)" : "🎤 Listening… (basic mode)");
}

function _micProcessing() {
  try { return localStorage.getItem("osce_mic_processing") !== "off"; } catch { return true; }
}

async function startDrillMic() {
  if (drillMic.active || drillMic.starting) return;
  drillMic.starting = true;
  try {
    // Browser clean-up (noise suppression / auto-gain) helps in noisy rooms but can smear
    // consonants in quiet ones — a per-device choice in ⚙ Settings.
    const clean = _micProcessing();
    drillMic.stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: clean, autoGainControl: clean, channelCount: 1 },
    });
  } catch (e) {
    drillMic.starting = false;
    _setDrillMicStatus("Mic access denied — type instead.");
    drillMic.wanted = false;
    _renderDrillMicToggle();
    return;
  }
  drillMic.starting = false;
  if (!drillMic.wanted || !screens.drills.classList.contains("active")) {
    drillMic.stream.getTracks().forEach((t) => t.stop()); // toggled off / left while the prompt was up
    drillMic.stream = null;
    return;
  }

  const Ctx = window.AudioContext || window.webkitAudioContext;
  try { drillMic.ctx = new Ctx({ sampleRate: 16000 }); } catch { drillMic.ctx = new Ctx(); }
  if (drillMic.ctx.state === "suspended") drillMic.ctx.resume().catch(() => {});
  drillMic.rate = drillMic.ctx.sampleRate;
  drillMic.sendRate = STT_RATES.includes(drillMic.rate) ? drillMic.rate : 16000;

  drillMic.source = drillMic.ctx.createMediaStreamSource(drillMic.stream);
  drillMic.processor = drillMic.ctx.createScriptProcessor(2048, 1, 1);
  drillMic.mute = drillMic.ctx.createGain();
  drillMic.mute.gain.value = 0; // the processor must reach the destination to run — but silently
  drillMic.source.connect(drillMic.processor);
  drillMic.processor.connect(drillMic.mute);
  drillMic.mute.connect(drillMic.ctx.destination);
  drillMic.processor.onaudioprocess = (e) => _onDrillAudio(e.inputBuffer.getChannelData(0));

  drillMic.active = true;
  drillMic.failures = 0;
  _drillMicIdleStatus();
  if (drillMic.mode === "realtime") {
    _prefetchSttToken();
    if (drill.current) _connectRealtime(drill.current);
  }
}

function stopDrillMic() {
  drillMic.connGen += 1; // invalidates any in-flight connect / reconnect
  if (drillMic.ws) { drillMic.ws.onclose = null; drillMic.ws.close(); }
  if (drillMic.processor) drillMic.processor.onaudioprocess = null;
  if (drillMic.stream) drillMic.stream.getTracks().forEach((t) => t.stop());
  if (drillMic.ctx) drillMic.ctx.close().catch(() => {});
  Object.assign(drillMic, {
    active: false, stream: null, ctx: null, source: null, processor: null, mute: null,
    ws: null, wsUnitId: null, ready: false, queue: [], partial: "",
  });
  drillMic.fb.speaking = false;
  drillMic.fb.samples = [];
  _setDrillMicStatus("");
}

function _onDrillShownForVoice() {
  if (drillMic.active && drillMic.mode === "realtime" && drill.current) _connectRealtime(drill.current, _sectionKeyterms());
}

// Full exams: recognition vocabulary for the section you're on (and the next one's name).
function _sectionKeyterms() {
  const p = drill.current;
  return drill.seq && p?.section_keyterms ? p.section_keyterms[Math.min(drill.seq.active, p.section_keyterms.length - 1)] : null;
}

// Swap vocabulary when the section changes — but not mid-sentence: wait for a pause so the words
// being transcribed aren't cut off. Audio said during the reconnect is buffered and sent on.
async function _swapSectionVocab() {
  const p = drill.current;
  if (!p || !drillMic.active || drillMic.mode !== "realtime" || !p.section_keyterms) return;
  for (let w = 0; drillMic.partial && w < 4000; w += 150) await new Promise((r) => setTimeout(r, 150));
  if (drill.current === p && drill.seq) _connectRealtime(p, _sectionKeyterms());
}

// ---- PCM helpers ----

function _toInt16(float32, fromRate, toRate) {
  let input = float32;
  if (fromRate !== toRate) { // simple averaging decimation — only hit on odd device rates
    const ratio = fromRate / toRate;
    const outLen = Math.floor(float32.length / ratio);
    input = new Float32Array(outLen);
    for (let i = 0; i < outLen; i++) {
      const start = Math.floor(i * ratio), end = Math.min(Math.floor((i + 1) * ratio), float32.length);
      let sum = 0;
      for (let j = start; j < end; j++) sum += float32[j];
      input[i] = sum / Math.max(1, end - start);
    }
  }
  const out = new Int16Array(input.length);
  for (let i = 0; i < input.length; i++) {
    const v = Math.max(-1, Math.min(1, input[i]));
    out[i] = v < 0 ? v * 0x8000 : v * 0x7fff;
  }
  return out;
}

function _int16ToBase64(int16) {
  const bytes = new Uint8Array(int16.buffer);
  let bin = "";
  for (let i = 0; i < bytes.length; i += 0x8000) {
    bin += String.fromCharCode.apply(null, bytes.subarray(i, i + 0x8000));
  }
  return btoa(bin);
}

function _floatRms(f32) {
  let sum = 0;
  for (let i = 0; i < f32.length; i++) sum += f32[i] * f32[i];
  return Math.sqrt(sum / f32.length);
}

function _onDrillAudio(f32) {
  if (!drillMic.active) return;
  const pcm = _toInt16(f32, drillMic.rate, drillMic.sendRate);
  if (drillMic.mode === "realtime") {
    const msg = { message_type: "input_audio_chunk", audio_base_64: _int16ToBase64(pcm), commit: false, sample_rate: drillMic.sendRate };
    if (drillMic.ready && drillMic.ws && drillMic.ws.readyState === WebSocket.OPEN) {
      if (drillMic.needContext) { msg.previous_text = drillMic.context; drillMic.needContext = false; }
      drillMic.ws.send(JSON.stringify(msg));
    } else {
      drillMic.queue.push(msg);
      if (drillMic.queue.length > STT_MAX_QUEUE_CHUNKS) drillMic.queue.shift();
    }
  } else {
    _fallbackVad(pcm, _floatRms(f32));
  }
}

// ---- Realtime transcription ----

function _prefetchSttToken() {
  const promise = fetch(`${BASE_PATH}api/drills/stt-token`, { method: "POST" }).then(async (res) => {
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error) throw new Error(data.error || "No STT token");
    return data.token;
  });
  promise.catch(() => {});
  drillMic.spareToken = { promise, at: Date.now() };
}

async function _takeSttToken() {
  let spare = drillMic.spareToken;
  if (!spare || Date.now() - spare.at > STT_TOKEN_MAX_AGE_MS) {
    _prefetchSttToken();
    spare = drillMic.spareToken;
  }
  drillMic.spareToken = null;
  const token = await spare.promise;
  _prefetchSttToken(); // tokens are single-use — have the next drill's ready
  return token;
}

// A pause this long ends a spoken segment. 0.5 s cut phrases at every "um…", so the recogniser
// finalised words without the context after them; 0.8 s keeps a breath inside one segment.
const REALTIME_VAD_SILENCE_MS = 800;

async function _connectRealtime(payload, keytermsOverride = null) {
  const gen = ++drillMic.connGen;
  if (drillMic.ws) { drillMic.ws.onclose = null; drillMic.ws.close(); }
  // Swapping drills: anything still queued was said for the previous one.
  if (drillMic.wsUnitId !== payload.unit_id) drillMic.queue = [];
  drillMic.ws = null;
  drillMic.wsUnitId = payload.unit_id;
  drillMic.ready = false;
  drillMic.partial = "";
  drillMic.segStartAt = null;
  _drillMicIdleStatus();

  let token;
  try {
    token = await _takeSttToken();
  } catch (e) {
    return _onRealtimeFailure(gen, payload, e);
  }
  if (gen !== drillMic.connGen) return;

  const params = new URLSearchParams({
    model_id: "scribe_v2_realtime",
    audio_format: `pcm_${drillMic.sendRate}`,
    commit_strategy: "vad",
    vad_silence_threshold_secs: String(REALTIME_VAD_SILENCE_MS / 1000),
    language_code: "en",
    token,
  });
  (keytermsOverride || payload.keyterms || []).forEach((k) => params.append("keyterms", k));
  // previous_text: context for the recogniser, allowed only with a session's first audio chunk.
  drillMic.context = payload.stt_context || "";
  drillMic.needContext = Boolean(drillMic.context);
  const ws = new WebSocket(`wss://api.elevenlabs.io/v1/speech-to-text/realtime?${params}`);
  drillMic.ws = ws;
  const unitId = payload.unit_id;

  ws.onmessage = (ev) => {
    if (gen !== drillMic.connGen) return;
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    const type = msg.message_type;
    if (type === "session_started") {
      drillMic.ready = true;
      drillMic.failures = 0;
      if (drillMic.needContext && drillMic.queue.length) {
        drillMic.queue[0] = { ...drillMic.queue[0], previous_text: drillMic.context };
        drillMic.needContext = false;
      }
      for (const m of drillMic.queue) ws.send(JSON.stringify(m));
      drillMic.queue = [];
      _drillMicIdleStatus();
    } else if (type === "partial_transcript") {
      // Shown so you can see it's hearing you — deliberately NOT marked (see requestLiveGrade).
      drillMic.partial = (msg.text || "").trim();
      if (drillMic.partial && drillMic.segStartAt == null) drillMic.segStartAt = performance.now();
      _drillMicIdleStatus();
      // Read-back ticks lines as you say them; a flickering partial can only ever add ticks.
      if (!drillEls.resultPhase.hidden && drill.current?.unit_id === unitId) readbackHear(drillMic.partial, false);
    } else if (type === "committed_transcript") {
      drillMic.partial = "";
      _drillMicIdleStatus();
      const text = (msg.text || "").trim();
      // Said from the first partial until the VAD's silence window before this commit.
      const timing = { startAt: drillMic.segStartAt, endAt: performance.now() - REALTIME_VAD_SILENCE_MS };
      drillMic.segStartAt = null;
      if (text) _handleSpokenDrillText(text, unitId, timing);
    } else if (msg.error || /error|exceeded|limited/.test(type || "")) {
      console.error("Realtime STT:", type, msg.error);
    }
  };
  ws.onclose = () => {
    if (gen !== drillMic.connGen || !drillMic.active) return;
    _onRealtimeFailure(gen, payload, new Error("connection closed"));
  };
}

// Sessions also end normally on the API's time limit — so reconnect quietly, and only fall back
// to chunked mode if it keeps failing.
function _onRealtimeFailure(gen, payload, err) {
  if (gen !== drillMic.connGen || !drillMic.active) return;
  console.warn("Realtime STT dropped:", err && err.message);
  drillMic.ready = false;
  drillMic.failures += 1;
  if (drillMic.failures >= 3) {
    drillMic.mode = "chunked";
    drillMic.ws = null;
    _drillMicIdleStatus();
    return;
  }
  setTimeout(() => {
    if (gen === drillMic.connGen && drillMic.active && drill.current && drill.current.unit_id === payload.unit_id) {
      _connectRealtime(payload);
    }
  }, 400 * drillMic.failures);
}

// ---- Chunked fallback ----

function _fallbackVad(pcm, level) {
  const fb = drillMic.fb;
  const now = performance.now();
  if (!fb.speaking) {
    if (level > VAD_START_THRESHOLD) {
      if (fb.onsetAt === null) fb.onsetAt = now;
      fb.samples.push(pcm); // keep the onset so the first syllable isn't clipped
      if (now - fb.onsetAt > ONSET_CONFIRM_MS) {
        fb.speaking = true;
        fb.startedAt = fb.onsetAt;
        fb.silenceAt = null;
        _drillMicIdleStatus();
      }
    } else {
      fb.onsetAt = null;
      fb.samples = [];
    }
    return;
  }
  fb.samples.push(pcm);
  if (now - fb.startedAt > FALLBACK_MAX_CHUNK_MS) return _fallbackEndChunk(0);
  if (level > VAD_CONTINUE_THRESHOLD) { fb.silenceAt = null; return; }
  if (fb.silenceAt === null) fb.silenceAt = now;
  if (now - fb.silenceAt > FALLBACK_SILENCE_MS) _fallbackEndChunk(FALLBACK_SILENCE_MS);
}

function _fallbackEndChunk(trailingMs) {
  const fb = drillMic.fb;
  const speakingMs = performance.now() - fb.startedAt - trailingMs;
  const timing = { startAt: fb.startedAt, endAt: performance.now() - trailingMs };
  const parts = fb.samples;
  Object.assign(fb, { speaking: false, onsetAt: null, silenceAt: null, samples: [] });
  _drillMicIdleStatus();
  if (speakingMs < MIN_UTTERANCE_MS) return;
  const total = parts.reduce((n, a) => n + a.length, 0);
  const pcm = new Int16Array(total);
  let off = 0;
  for (const a of parts) { pcm.set(a, off); off += a.length; }
  _transcribeFallbackChunk(_wavBlob(pcm, drillMic.sendRate), drill.current ? drill.current.unit_id : null, timing);
}

function _wavBlob(pcm, rate) {
  const header = new DataView(new ArrayBuffer(44));
  const str = (o, s) => [...s].forEach((c, i) => header.setUint8(o + i, c.charCodeAt(0)));
  str(0, "RIFF"); header.setUint32(4, 36 + pcm.byteLength, true); str(8, "WAVE");
  str(12, "fmt "); header.setUint32(16, 16, true); header.setUint16(20, 1, true); header.setUint16(22, 1, true);
  header.setUint32(24, rate, true); header.setUint32(28, rate * 2, true); header.setUint16(32, 2, true); header.setUint16(34, 16, true);
  str(36, "data"); header.setUint32(40, pcm.byteLength, true);
  return new Blob([header.buffer, pcm.buffer], { type: "audio/wav" });
}

async function _transcribeFallbackChunk(blob, unitId, timing = null) {
  drillMic.fb.pending += 1;
  _drillMicIdleStatus();
  let text = "";
  try {
    const res = await fetch(`${BASE_PATH}api/drills/transcribe?unit_id=${encodeURIComponent(unitId || "")}`, {
      method: "POST", headers: { "Content-Type": "audio/wav" }, body: blob,
    });
    const data = await parseJsonResponse(res);
    if (!res.ok || data.error) throw new Error(data.error || "Transcription failed");
    text = (data.text || "").trim();
  } catch (e) {
    console.error(e);
  } finally {
    drillMic.fb.pending -= 1;
    _drillMicIdleStatus();
  }
  if (text) _handleSpokenDrillText(text, unitId, timing);
}

// ---- What was said ----

function _handleSpokenDrillText(text, unitId, timing = null) {
  // Non-speech the recogniser tags — "[ding]", "(beep)", "[background noise]" — isn't an answer.
  text = text.replace(/[\[(][^\])]{0,60}[\])]/g, " ").replace(/\s{2,}/g, " ").trim();
  if (!text) return;
  const cmd = text.toLowerCase().replace(/[^a-z' ]/g, "").trim();
  const isNext = /^(next|next one|continue|go|okay next|ok next)$/.test(cmd);

  if (drill.skipHold) { if (isNext) drill.skipHold(); return; }
  if (!flagEls.panel.hidden) {
    if (/^(send|send it|send flag|submit)$/.test(cmd)) return sendDrillFlag();
    if (/^(cancel|never mind|nevermind)$/.test(cmd)) return _openFlagPanel(false);
    flagEls.comment.value = flagEls.comment.value.trim() ? `${flagEls.comment.value.trimEnd()} ${text}` : text;
    return;
  }
  if (!drillEls.resultPhase.hidden) {
    if (isNext && !drillEls.btnNext.disabled) drillEls.btnNext.click();
    else if (drill.current && drill.current.unit_id === unitId) readbackHear(text, true);
    return;
  }
  if (!drill.current || drill.current.unit_id !== unitId || drill.finishing) return;

  if (drill.seq && /^(next|next section|move on|moving on|next one|skip section|skip this section)$/.test(cmd)) return _seqNextSection();
  if (/^(hint|clue|give me a hint)$/.test(cmd)) return useDrillHint();
  if (/^(skip|pass|skip it)$/.test(cmd)) return finishDrill({ regrade: false, skipped: true });
  if (/^(done|check|finished|i'm done|im done|that's it|that's all|thats it|thats all)$/.test(cmd)) return finishDrill({ regrade: true });

  const box = drillEls.answer;
  box.value = box.value.trim() ? `${box.value.trimEnd()}\n${text}` : text;
  const now = performance.now();
  _noteSpoken(box.value.length - text.length, box.value.length,
    timing?.startAt ?? now, Math.max(timing?.startAt ?? now, timing?.endAt ?? now));
  box.scrollTop = box.scrollHeight;
  clearTimeout(drill.typingTimer);
  const saidBeforeHint = !!drill.hintPendingCommit;
  drill.hintPendingCommit = false;
  requestLiveGrade({ forceBeforeHint: saidBeforeHint });
}
