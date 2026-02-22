const DEFAULT_USERDATA_PATH = "~/.local/share/Steam/userdata";
const PREVIEW_DURATION_SECONDS = 30;

const elements = {
  gameFilter: document.getElementById("gameFilter"),
  includeClips: document.getElementById("includeClips"),
  userdataPath: document.getElementById("userdataPath"),
  refreshButton: document.getElementById("refreshRecordings"),
  selectAllButton: document.getElementById("selectAll"),
  clearSelectionButton: document.getElementById("clearSelection"),
  recordingsTableBody: document.querySelector("#recordingsTable tbody"),
  recordingsSummary: document.getElementById("recordingsSummary"),
  outputPath: document.getElementById("outputPath"),
  keepTemp: document.getElementById("keepTemp"),
  startProcess: document.getElementById("startProcess"),
  processStatus: document.getElementById("processStatus"),
  processLogs: document.getElementById("processLogs"),
  previewPlayer: document.getElementById("previewPlayer"),
  previewImage: document.getElementById("previewImage"),
  previewStatus: document.getElementById("previewStatus"),
  timelineList: document.getElementById("timelineList"),
};

const state = {
  recordings: [],
  recordingIndex: new Map(),
  selection: new Map(),
  timeline: [],
  totals: { count: 0, duration: 0 },
  defaults: {},
  pollers: {},
  currentProcessJobId: null,
  preview: {
    currentPath: null,
    loading: false,
  },
};

function formatDuration(seconds) {
  const total = Math.max(0, Math.round(seconds));
  const hrs = Math.floor(total / 3600);
  const mins = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  if (hrs) {
    return `${hrs}h ${mins.toString().padStart(2, "0")}m ${secs.toString().padStart(2, "0")}s`;
  }
  if (mins) {
    return `${mins}m ${secs.toString().padStart(2, "0")}s`;
  }
  return `${secs}s`;
}

function getUserdataValue() {
  return elements.userdataPath.value.trim();
}

async function loadConfig() {
  try {
    const res = await fetch("/api/config");
    if (!res.ok) {
      throw new Error(`Config request failed: ${res.status}`);
    }
    const data = await res.json();
    state.defaults = data;
    if (!elements.outputPath.value && data.defaultOutputPath) {
      elements.outputPath.value = data.defaultOutputPath;
    }
    if (!elements.userdataPath.value) {
      elements.userdataPath.value = data.defaultUserdata || DEFAULT_USERDATA_PATH;
    }
  } catch (error) {
    console.error(error);
  }
}

function setRecordingTablePlaceholder(message) {
  elements.recordingsTableBody.innerHTML = `
    <tr>
      <td class="placeholder" colspan="10">${message}</td>
    </tr>`;
}

function resetPreview(message = "Select a recording to generate a 30-second preview.") {
  state.preview.currentPath = null;
  state.preview.loading = false;
  elements.previewPlayer.pause();
  elements.previewPlayer.removeAttribute("src");
  elements.previewPlayer.removeAttribute("poster");
  elements.previewPlayer.load();
  elements.previewImage.style.display = "none";
  elements.previewImage.removeAttribute("src");
  elements.previewStatus.textContent = message;
}

function sanitizeRange(start, end, duration) {
  const dur = Math.max(duration || 0, 0);
  let s = Number.isFinite(start) ? start : 0;
  let e = Number.isFinite(end) ? end : dur;
  s = Math.max(0, Math.min(s, dur));
  e = Math.max(0, Math.min(e, dur));
  if (dur === 0) {
    return { startOffset: 0, endOffset: 0 };
  }
  if (s >= e) {
    if (s >= dur) {
      s = Math.max(dur - 0.1, 0);
      e = dur;
    } else {
      e = Math.min(dur, s + 0.1);
    }
  }
  return {
    startOffset: Number(s.toFixed(3)),
    endOffset: Number(e.toFixed(3)),
  };
}

function getRecordingByPath(path) {
  return state.recordingIndex.get(path);
}

function ensureTimelineIntegrity() {
  state.timeline = state.timeline.filter((path) => state.selection.has(path));
}

function addPathToTimeline(path) {
  if (!state.timeline.includes(path)) {
    state.timeline.push(path);
  }
}

function removePathFromTimeline(path) {
  state.timeline = state.timeline.filter((item) => item !== path);
}

async function loadRecordings() {
  const query = new URLSearchParams();
  const game = elements.gameFilter.value.trim();
  if (game) {
    query.set("gameName", game);
  }
  if (elements.includeClips.checked) {
    query.set("includeClips", "true");
  }
  const userdata = getUserdataValue();
  if (userdata) {
    query.set("userdata", userdata);
  }
  setRecordingTablePlaceholder("Scanning Steam userdata... this can take a few seconds.");
  try {
    const res = await fetch(`/api/recordings?${query.toString()}`);
    if (!res.ok) {
      throw new Error(`Failed to load recordings (${res.status})`);
    }
    const data = await res.json();
    if (typeof data.includeClips === "boolean") {
      elements.includeClips.checked = data.includeClips;
    }
    state.recordings = data.recordings || [];
    state.recordingIndex = new Map();
    state.recordings.forEach((rec) => state.recordingIndex.set(rec.path, rec));
    state.totals.count = data.count || state.recordings.length;
    state.totals.duration = data.totalDuration || 0;

    const preservedSelection = new Map();
    state.recordings.forEach((rec) => {
      if (state.selection.has(rec.path)) {
        const range = state.selection.get(rec.path);
        const sanitized = sanitizeRange(range.startOffset, range.endOffset, rec.durationSeconds);
        preservedSelection.set(rec.path, sanitized);
      }
    });
    state.selection = preservedSelection;
    ensureTimelineIntegrity();
    if (!state.timeline.length && state.selection.size) {
      state.recordings.forEach((rec) => {
        if (state.selection.has(rec.path)) {
          addPathToTimeline(rec.path);
        }
      });
    }
    if (!state.recordings.some((rec) => rec.path === state.preview.currentPath)) {
      resetPreview();
    }
    renderRecordings();
    renderTimeline();
    updateSelectionSummary();
  } catch (error) {
    console.error(error);
    setRecordingTablePlaceholder(error.message || "Unable to load recordings.");
    state.recordings = [];
    state.recordingIndex = new Map();
    state.selection.clear();
    state.timeline = [];
    elements.recordingsSummary.textContent = "Failed to load recordings.";
    resetPreview("No recordings loaded.");
    renderTimeline();
  }
}

function renderRecordings() {
  if (!state.recordings.length) {
    setRecordingTablePlaceholder("No recordings matched your filters.");
    return;
  }
  elements.recordingsTableBody.innerHTML = "";
  state.recordings.forEach((rec) => {
    const row = document.createElement("tr");

    const checkboxCell = document.createElement("td");
    const checkbox = document.createElement("input");
    checkbox.type = "checkbox";
    checkbox.checked = state.selection.has(rec.path);
    checkbox.addEventListener("change", () => handleSelectionToggle(rec, checkbox.checked));
    checkboxCell.appendChild(checkbox);

    const gameCell = document.createElement("td");
    gameCell.textContent = rec.gameName;

    const typeCell = document.createElement("td");
    typeCell.textContent = rec.recordingType;

    const startCell = document.createElement("td");
    startCell.textContent = new Date(rec.startTime).toLocaleString();

    const durationCell = document.createElement("td");
    durationCell.textContent = rec.durationLabel;

    const sizeCell = document.createElement("td");
    sizeCell.textContent = rec.sizeLabel;

    const previewCell = document.createElement("td");
    const previewButton = document.createElement("button");
    previewButton.textContent = "Preview";
    previewButton.classList.add("ghost");
    previewButton.addEventListener("click", (event) => {
      event.stopPropagation();
      requestPreview(rec, previewButton);
    });
    previewCell.appendChild(previewButton);

    const selection = state.selection.get(rec.path);

    const startInputCell = document.createElement("td");
    const startInput = document.createElement("input");
    startInput.type = "number";
    startInput.min = 0;
    startInput.step = "0.1";
    const defaultStart = selection ? selection.startOffset : 0;
    startInput.value = defaultStart.toFixed(2);
    startInput.addEventListener("change", () =>
      handleRangeChange(rec, "start", Number(startInput.value), startInput, endInput, checkbox)
    );
    startInputCell.appendChild(startInput);

    const endInputCell = document.createElement("td");
    const endInput = document.createElement("input");
    endInput.type = "number";
    endInput.min = 0;
    endInput.step = "0.1";
    const defaultEnd = selection ? selection.endOffset : rec.durationSeconds;
    endInput.value = defaultEnd.toFixed(2);
    endInput.addEventListener("change", () =>
      handleRangeChange(rec, "end", Number(endInput.value), startInput, endInput, checkbox)
    );
    endInputCell.appendChild(endInput);

    const actionsCell = document.createElement("td");
    actionsCell.classList.add("row-actions");
    const deleteButton = document.createElement("button");
    deleteButton.textContent = "Delete";
    deleteButton.classList.add("danger");
    deleteButton.addEventListener("click", (event) => {
      event.stopPropagation();
      deleteRecording(rec, deleteButton);
    });
    actionsCell.appendChild(deleteButton);

    row.append(
      checkboxCell,
      gameCell,
      typeCell,
      startCell,
      durationCell,
      sizeCell,
      previewCell,
      startInputCell,
      endInputCell,
      actionsCell
    );
    elements.recordingsTableBody.appendChild(row);
  });
}

function renderTimeline() {
  const list = elements.timelineList;
  list.innerHTML = "";
  if (!state.timeline.length) {
    list.innerHTML = '<li class="placeholder">Select recordings above to build the timeline.</li>';
    return;
  }
  state.timeline.forEach((path, index) => {
    const rec = getRecordingByPath(path);
    if (!rec) {
      return;
    }
    const range = state.selection.get(path) || {
      startOffset: 0,
      endOffset: rec.durationSeconds,
    };
    const item = document.createElement("li");
    item.className = "timeline-item";

    const info = document.createElement("div");
    info.className = "timeline-info";
    info.innerHTML = `
      <strong>${rec.gameName}</strong>
      <span>${new Date(rec.startTime).toLocaleString()}</span>
      <span>${formatDuration(range.endOffset - range.startOffset)} selected</span>
    `;

    const actions = document.createElement("div");
    actions.className = "timeline-actions";

    const upButton = document.createElement("button");
    upButton.textContent = "↑";
    upButton.classList.add("ghost", "small");
    upButton.disabled = index === 0;
    upButton.addEventListener("click", () => moveTimelineItem(path, -1));

    const downButton = document.createElement("button");
    downButton.textContent = "↓";
    downButton.classList.add("ghost", "small");
    downButton.disabled = index === state.timeline.length - 1;
    downButton.addEventListener("click", () => moveTimelineItem(path, 1));

    const removeButton = document.createElement("button");
    removeButton.textContent = "Remove";
    removeButton.classList.add("ghost", "small");
    removeButton.addEventListener("click", () => removeTimelineItem(path));

    const deleteButton = document.createElement("button");
    deleteButton.textContent = "Delete";
    deleteButton.classList.add("danger", "small");
    deleteButton.addEventListener("click", () => deleteRecording(rec, deleteButton));

    actions.append(upButton, downButton, removeButton, deleteButton);
    item.append(info, actions);
    list.appendChild(item);
  });
}

function handleSelectionToggle(rec, isSelected) {
  if (isSelected) {
    const existing = state.selection.get(rec.path);
    const startOffset = existing ? existing.startOffset : 0;
    const endOffset = existing ? existing.endOffset : rec.durationSeconds;
    state.selection.set(rec.path, sanitizeRange(startOffset, endOffset, rec.durationSeconds));
    addPathToTimeline(rec.path);
  } else {
    state.selection.delete(rec.path);
    removePathFromTimeline(rec.path);
    if (state.preview.currentPath === rec.path) {
      resetPreview();
    }
  }
  renderTimeline();
  updateSelectionSummary();
}

function handleRangeChange(rec, field, rawValue, startInput, endInput, checkbox) {
  if (!state.selection.has(rec.path)) {
    state.selection.set(rec.path, {
      startOffset: 0,
      endOffset: rec.durationSeconds,
    });
    addPathToTimeline(rec.path);
    checkbox.checked = true;
  }
  const selection = state.selection.get(rec.path) || {
    startOffset: 0,
    endOffset: rec.durationSeconds,
  };
  if (field === "start") {
    selection.startOffset = Number.isFinite(rawValue) ? rawValue : 0;
  } else {
    selection.endOffset = Number.isFinite(rawValue) ? rawValue : rec.durationSeconds;
  }
  const sanitized = sanitizeRange(selection.startOffset, selection.endOffset, rec.durationSeconds);
  selection.startOffset = sanitized.startOffset;
  selection.endOffset = sanitized.endOffset;
  startInput.value = sanitized.startOffset.toFixed(2);
  endInput.value = sanitized.endOffset.toFixed(2);
  state.selection.set(rec.path, selection);
  renderTimeline();
  updateSelectionSummary();
}

function updateSelectionSummary() {
  const totalSelectedDuration = state.timeline.reduce((sum, path) => {
    const rec = getRecordingByPath(path);
    if (!rec) return sum;
    const range = state.selection.get(path) || {
      startOffset: 0,
      endOffset: rec.durationSeconds,
    };
    return sum + Math.max(0, (range.endOffset || 0) - (range.startOffset || 0));
  }, 0);
  const summary = `${state.recordings.length} recordings found. Timeline contains ${state.timeline.length} clip${
    state.timeline.length === 1 ? "" : "s"
  } (${formatDuration(totalSelectedDuration)} total).`;
  elements.recordingsSummary.textContent = summary;
}

function buildSelectionPayload() {
  const payload = [];
  state.timeline.forEach((path) => {
    const rec = getRecordingByPath(path);
    const range = state.selection.get(path);
    if (!rec || !range) return;
    payload.push({
      path,
      startOffset: range.startOffset,
      endOffset: range.endOffset,
    });
  });
  return payload;
}

async function startProcessingJob() {
  if (state.timeline.length === 0) {
    elements.processStatus.textContent = "Add at least one recording to the timeline.";
    return;
  }
  const outputPath = elements.outputPath.value.trim();
  if (!outputPath) {
    elements.processStatus.textContent = "Please set an output path.";
    return;
  }
  const payload = {
    recordings: buildSelectionPayload(),
    outputPath,
    keepTemporary: elements.keepTemp.checked,
  };
  elements.startProcess.disabled = true;
  elements.processStatus.textContent = "Submitting job...";
  elements.processLogs.textContent = "";
  try {
    const res = await fetch("/api/process", {
      method: "POST",
      headers: {
        "Content-Type": "application/json",
      },
      body: JSON.stringify(payload),
    });
    if (!res.ok) {
      throw new Error(`Process request failed (${res.status})`);
    }
    const data = await res.json();
    state.currentProcessJobId = data.jobId;
    elements.processStatus.textContent = `Job ${data.jobId} queued.`;
    pollJob(data.jobId);
  } catch (error) {
    elements.processStatus.textContent = error.message || "Failed to start job.";
  } finally {
    elements.startProcess.disabled = false;
  }
}

function renderProcessJob(job) {
  if (!job) {
    elements.processStatus.textContent = "Waiting to start.";
    elements.processLogs.textContent = "No job yet.";
    return;
  }
  elements.processStatus.textContent = `Status: ${job.status.toUpperCase()}${job.error ? ` — ${job.error}` : ""}`;
  elements.processLogs.textContent = (job.logs || [])
    .map((entry) => `[${entry.timestamp}] ${entry.message}`)
    .join("\n");
  if (job.status === "completed" && job.result?.outputPath) {
    elements.processStatus.textContent += ` — Saved to ${job.result.outputPath}`;
  }
}

function pollJob(jobId) {
  if (state.pollers[jobId]) {
    clearInterval(state.pollers[jobId]);
  }
  const tick = async () => {
    try {
      const res = await fetch(`/api/jobs/${jobId}`);
      if (!res.ok) {
        throw new Error("Job lookup failed");
      }
      const job = await res.json();
      if (state.currentProcessJobId === jobId) {
        renderProcessJob(job);
        if (job.status === "completed" || job.status === "failed") {
          clearInterval(state.pollers[jobId]);
          delete state.pollers[jobId];
        }
      }
    } catch (error) {
      console.error(error);
      clearInterval(state.pollers[jobId]);
      delete state.pollers[jobId];
    }
  };
  state.pollers[jobId] = setInterval(tick, 2000);
  tick();
}

function moveTimelineItem(path, delta) {
  const index = state.timeline.indexOf(path);
  if (index === -1) return;
  const newIndex = index + delta;
  if (newIndex < 0 || newIndex >= state.timeline.length) return;
  const [item] = state.timeline.splice(index, 1);
  state.timeline.splice(newIndex, 0, item);
  renderTimeline();
  updateSelectionSummary();
}

function removeTimelineItem(path) {
  state.selection.delete(path);
  removePathFromTimeline(path);
  renderRecordings();
  renderTimeline();
  updateSelectionSummary();
  if (state.preview.currentPath === path) {
    resetPreview();
  }
}

async function deleteRecording(rec, button) {
  if (!window.confirm(`Delete recording folder "${rec.folderName}"? This cannot be undone.`)) {
    return;
  }
  if (button) {
    button.disabled = true;
  }
  try {
    const payload = {
      path: rec.path,
    };
    const userdata = getUserdataValue();
    if (userdata) {
      payload.userdata = userdata;
    }
    const res = await fetch("/api/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json();
    if (!res.ok || (data.failed && data.failed.length)) {
      const errorMsg = data.failed && data.failed[0] ? data.failed[0].error : `Delete failed (${res.status})`;
      throw new Error(errorMsg);
    }
    state.selection.delete(rec.path);
    removePathFromTimeline(rec.path);
    if (state.preview.currentPath === rec.path) {
      resetPreview("Recording deleted.");
    }
    await loadRecordings();
  } catch (error) {
    alert(error.message || "Failed to delete recording.");
  } finally {
    if (button) {
      button.disabled = false;
    }
  }
}

async function requestPreview(rec, button) {
  state.preview.currentPath = rec.path;
  state.preview.loading = true;
  elements.previewStatus.textContent = `Preparing preview for ${rec.gameName}...`;
  elements.previewPlayer.pause();
  elements.previewPlayer.removeAttribute("src");
  elements.previewPlayer.removeAttribute("poster");
  elements.previewPlayer.load();
  elements.previewImage.style.display = "none";
  elements.previewImage.removeAttribute("src");
  if (button) {
    button.disabled = true;
  }
  try {
    const res = await fetch("/api/preview", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path: rec.path, duration: PREVIEW_DURATION_SECONDS }),
    });
    if (!res.ok) {
      const data = await res.json().catch(() => ({}));
      throw new Error(data.error || `Preview request failed (${res.status})`);
    }
    const data = await res.json();
    if (state.preview.currentPath !== rec.path) {
      return;
    }
    if (!data.url) {
      throw new Error("Preview URL missing");
    }
    const cacheBust = `?t=${Date.now()}`;
    elements.previewPlayer.src = `${data.url}${cacheBust}`;
    if (data.thumbnailUrl) {
      const thumbUrl = `${data.thumbnailUrl}${cacheBust}`;
      elements.previewPlayer.poster = thumbUrl;
      elements.previewImage.src = thumbUrl;
      elements.previewImage.alt = `Thumbnail for ${rec.gameName}`;
      elements.previewImage.style.display = "block";
    } else {
      elements.previewPlayer.removeAttribute("poster");
      elements.previewImage.style.display = "none";
    }
    elements.previewPlayer.load();
    elements.previewStatus.textContent = `Preview ready for ${rec.gameName}`;
  } catch (error) {
    elements.previewStatus.textContent = error.message || "Failed to load preview.";
    elements.previewPlayer.removeAttribute("poster");
    elements.previewImage.style.display = "none";
  } finally {
    state.preview.loading = false;
    if (button) {
      button.disabled = false;
    }
  }
}

function bindEvents() {
  elements.refreshButton.addEventListener("click", loadRecordings);
  elements.selectAllButton.addEventListener("click", () => {
    state.selection = new Map();
    state.timeline = [];
    state.recordings.forEach((rec) => {
      state.selection.set(rec.path, sanitizeRange(0, rec.durationSeconds, rec.durationSeconds));
      state.timeline.push(rec.path);
    });
    renderRecordings();
    renderTimeline();
    updateSelectionSummary();
  });
  elements.clearSelectionButton.addEventListener("click", () => {
    state.selection.clear();
    state.timeline = [];
    renderRecordings();
    renderTimeline();
    updateSelectionSummary();
    resetPreview();
  });
  elements.startProcess.addEventListener("click", startProcessingJob);
}

async function init() {
  resetPreview();
  await loadConfig();
  bindEvents();
  await loadRecordings();
}

init();
