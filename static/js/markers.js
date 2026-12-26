import { drawWaveform } from "./waveform.js?v=live-markers-1";

const VIEW_SECONDS = [60, 30, 10, 3, 1, 0.25];
const GRAB_PIXELS = 12;

const panel = document.getElementById("markerPanel");
const summary = document.getElementById("markerSummary");
const canvas = document.getElementById("markerWaveform");
const list = document.getElementById("markerList");
const addButton = document.getElementById("markerAdd");
const suggestButton = document.getElementById("markerSuggest");
const zoomIn = document.getElementById("markerZoomIn");
const zoomOut = document.getElementById("markerZoomOut");
const zoomLabel = document.getElementById("markerZoomLabel");
const exportLink = document.getElementById("markerExport");
const exportTracksButton = document.getElementById("markerExportTracks");
const importButton = document.getElementById("markerImport");
const importFile = document.getElementById("markerImportFile");

let player = null;
let onChange = () => {};
let onError = () => {};
let onInfo = () => {};
let onExported = () => {};
let exporting = false;
let suggesting = false;
let activePath = null;
let loaded = false;
let markers = [];
let selected = null;
let dragging = null;
let zoom = 1;
let viewStart = 0;
let detail = null;
let detailKey = "";
const unsaved = new Map();
let saving = null;

function duration() {
  return Number.isFinite(player.duration) ? player.duration : 0;
}

function viewLength() {
  return Math.min(VIEW_SECONDS[zoom], duration());
}

function clamp(value, low, high) {
  return Math.max(low, Math.min(high, value));
}

function moveView(start) {
  viewStart = clamp(start, 0, Math.max(0, duration() - viewLength()));
}

function formatTime(seconds) {
  const total = Math.round(seconds * 1000);
  const minutes = String(Math.floor(total / 60000)).padStart(2, "0");
  return `${minutes}:${(total % 60000 / 1000).toFixed(3).padStart(6, "0")}`;
}

function markersUrl(path) {
  return `/api/recordings/markers?${new URLSearchParams({ path })}`;
}

async function putMarkers(body) {
  const response = await fetch("/api/recordings/markers", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Failed to save markers");
  return payload.markers;
}

/** Saves run one at a time; only the latest state per recording is sent. */
async function saveLoop() {
  while (unsaved.size) {
    const [path, pending] = unsaved.entries().next().value;
    unsaved.delete(path);
    try {
      await putMarkers({ path, markers: pending });
    } catch (error) {
      onError(error.message || "Failed to save markers");
    }
  }
  saving = null;
}

function changed() {
  markers.sort((a, b) => a.start - b.start);
  unsaved.set(activePath, markers.map(marker => ({ ...marker })));
  saving ??= saveLoop();
  renderList();
  renderMarkers();
  onChange();
}

/** Wait for pending saves, e.g. before the recording is renamed or deleted. */
export async function flushMarkers() {
  while (saving) await saving;
}

function moveMarker(marker, start) {
  const length = marker.end - marker.start;
  marker.start = clamp(start, 0, Math.max(0, duration() - length));
  marker.end = marker.start + length;
}

function jumpTo(marker) {
  selected = marker;
  player.currentTime = marker.start;
  moveView(marker.start - viewLength() / 2);
  renderMarkers();
  onChange();
}

function renderList() {
  summary.textContent = `Markers (${markers.length})`;
  addButton.disabled = !loaded;
  importButton.disabled = !loaded;
  suggestButton.disabled = !loaded || suggesting;
  exportLink.hidden = !markers.length;
  exportTracksButton.hidden = !markers.length;
  exportTracksButton.disabled = exporting;
  list.replaceChildren(...markers.map(marker => {
    const row = document.createElement("li");
    const time = document.createElement("button");
    time.type = "button";
    time.className = "marker-time";
    time.textContent = formatTime(marker.start);
    time.title = "Go to marker. Arrow keys move it by 10 ms, with Shift by 1 ms.";
    time.addEventListener("click", () => jumpTo(marker));
    time.addEventListener("keydown", event => {
      const direction = { ArrowLeft: -1, ArrowRight: 1 }[event.key];
      if (!direction) return;
      event.preventDefault();
      selected = marker;
      moveMarker(marker, marker.start + direction * (event.shiftKey ? 0.001 : 0.01));
      changed();
      list.children[markers.indexOf(marker)]?.querySelector("button").focus();
    });
    const label = document.createElement("input");
    label.type = "text";
    label.maxLength = 200;
    label.value = marker.label;
    label.placeholder = "Track name";
    label.setAttribute("aria-label", `Name of marker at ${formatTime(marker.start)}`);
    // Not changed(): rebuilding the list here would steal focus from the next control.
    label.addEventListener("change", () => {
      marker.label = label.value.trim();
      unsaved.set(activePath, markers.map(item => ({ ...item })));
      saving ??= saveLoop();
    });
    const remove = document.createElement("button");
    remove.type = "button";
    remove.textContent = "Delete";
    remove.setAttribute("aria-label", `Delete marker at ${formatTime(marker.start)}`);
    remove.addEventListener("click", () => {
      markers = markers.filter(item => item !== marker);
      if (selected === marker) selected = null;
      changed();
    });
    row.append(time, label, remove);
    return row;
  }));
}

export function drawMarkerLines(target, start, length) {
  if (!(length > 0)) return;
  const context = target.getContext("2d");
  const width = target.clientWidth;
  context.lineWidth = 2;
  markers.forEach(marker => {
    const x = (marker.start - start) / length * width;
    if (x < 0 || x > width) return;
    context.strokeStyle = marker === selected ? "#b45309" : "#f59e0b";
    context.beginPath();
    context.moveTo(x, 0);
    context.lineTo(x, target.clientHeight);
    context.stroke();
  });
}

function loadDetail() {
  const path = activePath;
  const length = viewLength();
  const key = `${path}|${viewStart.toFixed(4)}|${length}`;
  if (key === detailKey) return;
  detailKey = key;
  detail = null;
  const query = new URLSearchParams({ path, start: viewStart, duration: length });
  fetch(`/api/recordings/waveform/detail?${query}`)
    .then(response => response.ok ? response.json() : null)
    .then(data => {
      if (detailKey !== key) return;
      detail = data;
      renderMarkers();
    })
    .catch(() => {});
}

export function renderMarkers() {
  const length = activePath && panel.open ? viewLength() : 0;
  if (!length) return;
  const position = player.currentTime;
  if (!dragging && (position < viewStart || position > viewStart + length)) {
    moveView(player.paused ? position - length / 2 : position);
  }
  zoomLabel.textContent = `${Number(length.toFixed(2))} s`;
  zoomIn.disabled = zoom === VIEW_SECONDS.length - 1;
  zoomOut.disabled = zoom === 0;
  if (!dragging) loadDetail();
  const inView = position >= viewStart && position <= viewStart + length;
  drawWaveform(canvas, detail, inView ? (position - viewStart) / length : null);
  drawMarkerLines(canvas, viewStart, length);
}

export function openMarkers(path) {
  closeMarkers();
  activePath = path;
  exportLink.href = `/api/recordings/markers/export?${new URLSearchParams({ path })}`;
  panel.hidden = false;
  flushMarkers()
    .then(() => fetch(markersUrl(path), { cache: "no-store" }))
    .then(async response => {
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.error || "Failed to load markers");
      if (activePath !== path) return;
      markers = payload.markers;
      loaded = true;
      renderList();
      renderMarkers();
      onChange();
    })
    .catch(error => {
      if (activePath === path) onError(error.message || "Failed to load markers");
    });
}

export function closeMarkers() {
  activePath = null;
  loaded = false;
  markers = [];
  selected = null;
  dragging = null;
  viewStart = 0;
  detail = null;
  detailKey = "";
  panel.hidden = true;
  renderList();
}

/** Let the server find gaps, and names and lengths from Discogs when available. */
async function suggestMarkers() {
  const path = activePath;
  if (suggesting || !loaded || !path) return;
  if (markers.length > 1
      && !window.confirm("Replace the current markers? The first one keeps its position.")) return;
  suggesting = true;
  suggestButton.disabled = true;
  onInfo("Finding tracks… this can take half a minute for a full side.");
  try {
    const query = new URLSearchParams({ path });
    if (markers.length) query.set("origin", markers[0].start);
    const response = await fetch(`/api/recordings/tracks/suggest?${query}`);
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "Failed to find tracks");
    if (activePath !== path) return;
    markers = payload.tracks.map(({ start, label }) => ({ start, end: start, label }));
    selected = null;
    changed();
    const estimated = payload.tracks.filter(track => track.basis === "length").length;
    const found = payload.listed
      ? `Placed ${markers.length} of ${payload.listed} listed tracks.`
      : `Found ${markers.length} track${markers.length === 1 ? "" : "s"}.`;
    const guessed = estimated ? ` ${estimated} had no clear gap and use the listed length.` : "";
    onInfo(`${found}${guessed} Check each marker by ear.`);
  } catch (error) {
    onError(error.message || "Failed to find tracks");
  } finally {
    suggesting = false;
    suggestButton.disabled = !loaded;
  }
}

async function exportTracks() {
  const path = activePath;
  if (exporting || !path || !markers.length) return;
  const count = `${markers.length} track${markers.length === 1 ? "" : "s"}`;
  const skipped = markers[0].start > 0
    ? ` The first ${formatTime(markers[0].start)} before the first marker is left out.` : "";
  if (!window.confirm(`Export ${count} to a new folder?${skipped} The recording is not changed.`)) return;
  exporting = true;
  exportTracksButton.disabled = true;
  onInfo(`Exporting ${count}…`);
  try {
    await flushMarkers();
    const response = await fetch("/api/recordings/tracks", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.error || "Failed to export tracks");
    await onExported();
    onInfo(`Exported ${payload.tracks} tracks to ${payload.folder}.`);
  } catch (error) {
    onError(error.message || "Failed to export tracks");
  } finally {
    exporting = false;
    exportTracksButton.disabled = false;
  }
}

function changeZoom(step) {
  const anchor = selected ? selected.start : player.currentTime;
  zoom = clamp(zoom + step, 0, VIEW_SECONDS.length - 1);
  moveView(anchor - viewLength() / 2);
  renderMarkers();
}

function pointerTime(event) {
  const bounds = canvas.getBoundingClientRect();
  const position = clamp((event.clientX - bounds.left) / bounds.width, 0, 1);
  return viewStart + position * viewLength();
}

function initDragging() {
  canvas.addEventListener("pointerdown", event => {
    if (!loaded || !duration()) return;
    const time = pointerTime(event);
    const reach = GRAB_PIXELS / canvas.getBoundingClientRect().width * viewLength();
    const nearest = markers.reduce((best, marker) => (
      !best || Math.abs(marker.start - time) < Math.abs(best.start - time) ? marker : best
    ), null);
    if (nearest && Math.abs(nearest.start - time) <= reach) {
      selected = nearest;
      dragging = { marker: nearest, offset: nearest.start - time, moved: false };
      canvas.setPointerCapture(event.pointerId);
      renderMarkers();
    } else {
      player.currentTime = time;
      renderMarkers();
      onChange();
    }
  });
  canvas.addEventListener("pointermove", event => {
    if (!dragging) return;
    dragging.moved = true;
    moveMarker(dragging.marker, pointerTime(event) + dragging.offset);
    renderMarkers();
    onChange();
  });
  const finish = () => {
    if (!dragging) return;
    const { moved } = dragging;
    dragging = null;
    if (moved) changed();
  };
  canvas.addEventListener("pointerup", finish);
  canvas.addEventListener("pointercancel", finish);
}

export function initMarkers(options) {
  ({ player, onChange, onError, onInfo, onExported } = options);
  panel.addEventListener("toggle", renderMarkers);
  window.addEventListener("resize", renderMarkers);
  addButton.addEventListener("click", () => {
    if (!loaded || !duration()) return;
    selected = { start: player.currentTime, end: player.currentTime, label: "" };
    markers.push(selected);
    changed();
  });
  exportTracksButton.addEventListener("click", exportTracks);
  suggestButton.addEventListener("click", suggestMarkers);
  zoomIn.addEventListener("click", () => changeZoom(1));
  zoomOut.addEventListener("click", () => changeZoom(-1));
  importButton.addEventListener("click", () => importFile.click());
  importFile.addEventListener("change", async () => {
    const file = importFile.files[0];
    const path = activePath;
    importFile.value = "";
    if (!file || !path) return;
    if (markers.length && !window.confirm("Replace the current markers with this file?")) return;
    try {
      const labels = await file.text();
      await flushMarkers();
      const imported = await putMarkers({ path, labels });
      if (activePath !== path) return;
      markers = imported;
      selected = null;
      renderList();
      renderMarkers();
      onChange();
    } catch (error) {
      onError(error.message || "Failed to import labels");
    }
  });
  initDragging();
  closeMarkers();
}
