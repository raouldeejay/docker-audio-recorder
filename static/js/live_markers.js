import { element, request } from "./rip.js?v=live-markers-1";

const ENDPOINT = "/api/recording/markers";
const REFRESH_MS = 3000; // other devices can add markers too

const panel = document.getElementById("liveMarkers");
const markButton = document.getElementById("liveMark");
const skipButton = document.getElementById("liveMarkSkip");
const undoButton = document.getElementById("liveMarkUndo");
const list = document.getElementById("liveMarkList");
const status = document.getElementById("liveMarkStatus");

let recording = false;
let markers = [];
let tracks = [];
let next = 0; // index in tracks, as the server derived it from the names
let skipped = 0;
let busy = false;
let refreshedAt = 0;
let version = 0; // a slow refresh must not undo a newer change

function formatTime(seconds) {
  const total = Math.floor(seconds);
  return `${String(Math.floor(total / 60)).padStart(2, "0")}:${String(total % 60).padStart(2, "0")}`;
}

const nextTrack = () => tracks[next + skipped];
const trackName = track => [track.position, track.title].filter(Boolean).join(". ");

function render() {
  panel.hidden = !recording;
  const track = nextTrack();
  markButton.textContent = track ? `Mark start of ${trackName(track)}` : "Mark track start";
  markButton.disabled = busy;
  skipButton.hidden = !track;
  skipButton.disabled = busy;
  undoButton.hidden = !markers.length;
  undoButton.disabled = busy;
  list.hidden = !markers.length;
  list.replaceChildren(...markers.map(({ start, label }, index) =>
    element("li", { textContent: `${formatTime(start)} ${label || `Track ${index + 1}`}` })));
}

function say(message, isError = false) {
  status.textContent = message;
  status.classList.toggle("is-error", isError);
}

function apply(answer) {
  if (answer.next !== next) skipped = 0;
  ({ markers, tracks, next } = answer);
  render();
}

async function change(method, body, describe) {
  if (busy || !recording) return;
  busy = true;
  version += 1;
  render();
  try {
    const answer = await request(ENDPOINT, method, body);
    skipped = 0;
    apply(answer);
    say(describe(answer));
  } catch (error) {
    say(error.message, true);
  } finally {
    busy = false;
    render();
  }
}

function mark() {
  change("POST", { label: nextTrack()?.title || "" }, ({ marker }) => `Marked at ${formatTime(marker.start)}.`);
}

async function refresh() {
  const asked = version;
  refreshedAt = performance.now();
  try {
    const answer = await request(ENDPOINT);
    if (asked === version && recording) apply(answer);
  } catch { /* the next refresh tries again */ }
}

// Called with every status update, about once a second.
function update(active) {
  if (active !== recording) {
    recording = active;
    version += 1;
    markers = [];
    tracks = [];
    next = skipped = 0;
    say("");
    render();
    refreshedAt = -Infinity;
  }
  if (recording && !busy && !document.hidden && performance.now() - refreshedAt > REFRESH_MS) refresh();
}

function drawOn(canvas, duration) {
  if (!(duration > 0)) return;
  const context = canvas.getContext("2d");
  context.strokeStyle = "#f59e0b";
  context.lineWidth = 2;
  markers.forEach(({ start }) => {
    const x = Math.min(1, start / duration) * canvas.clientWidth;
    context.beginPath();
    context.moveTo(x, 0);
    context.lineTo(x, canvas.clientHeight);
    context.stroke();
  });
}

export function initLiveMarkers() {
  markButton.addEventListener("click", mark);
  skipButton.addEventListener("click", () => {
    skipped += 1;
    render();
  });
  undoButton.addEventListener("click", () => {
    const newest = markers.at(-1);
    if (newest) change("DELETE", { start: newest.start }, () => "Removed the last marker.");
  });
  document.addEventListener("keydown", event => {
    if (event.key.toLowerCase() !== "m" || event.repeat || !recording) return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (event.target.closest?.("input, select, textarea")) return;
    event.preventDefault();
    mark();
  });
  window.updateLiveMarkers = update;
  window.drawLiveMarkers = drawOn;
  render();
}
