import { drawWaveform } from "./waveform.js?v=live-markers-1";

const VIEW_SECONDS = 0.06;
const LISTEN_MARGIN = 1;

const panel = document.getElementById("clickPanel");
const summary = document.getElementById("clickSummary");
const sensitivity = document.getElementById("clickSensitivity");
const detectButton = document.getElementById("clickDetect");
const markButton = document.getElementById("clickMark");
const review = document.getElementById("clickReview");
const canvas = document.getElementById("clickWaveform");
const info = document.getElementById("clickInfo");
const previousButton = document.getElementById("clickPrevious");
const nextButton = document.getElementById("clickNext");
const listenButton = document.getElementById("clickListen");
const previewButton = document.getElementById("clickPreview");
const confirmButton = document.getElementById("clickConfirm");
const repairButton = document.getElementById("clickRepair");
const removeButton = document.getElementById("clickRemove");

let player = null;
let onError = () => {};
let onInfo = () => {};
let onRepaired = () => {};
let preview = null;
let activePath = null;
let clicks = [];
let current = -1;
let busy = false;
let listenUntil = null;
let detailRequest = 0;

function formatTime(seconds) {
  const total = Math.round(seconds * 1000);
  const minutes = String(Math.floor(total / 60000)).padStart(2, "0");
  return `${minutes}:${(total % 60000 / 1000).toFixed(3).padStart(6, "0")}`;
}

async function request(url, method, body) {
  const response = await fetch(url, body && {
    method,
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Click request failed");
  return payload;
}

/** Same rule as the server: unconfirmed single clicks are left alone. */
function isRepairable(click) {
  return !click.label.startsWith("auto") || click.label.endsWith("rpm");
}

function stopPreview() {
  preview?.pause();
  preview = null;
}

function describe(label) {
  const [source, score, speed] = label.split(" ");
  const repeats = speed ? ` · repeats every turn at ${speedName(speed)}` : "";
  return `${source} ${score} dB${repeats}`;
}

function speedName(speed) {
  return parseInt(speed, 10) === 33 ? "33⅓ rpm" : "45 rpm";
}

function nearest(time) {
  let best = clicks.length ? 0 : -1;
  clicks.forEach((click, index) => {
    if (Math.abs(click.start - time) < Math.abs(clicks[best].start - time)) best = index;
  });
  return best;
}

function drawCurrent() {
  const click = clicks[current];
  const ticket = ++detailRequest;
  if (!click || !panel.open) return;
  const start = Math.max(0, (click.start + click.end) / 2 - VIEW_SECONDS / 2);
  const query = new URLSearchParams({ path: activePath, start, duration: VIEW_SECONDS });
  drawWaveform(canvas, null);
  fetch(`/api/recordings/waveform/detail?${query}`)
    .then(response => response.ok ? response.json() : null)
    .then(detail => {
      if (ticket !== detailRequest) return;
      drawWaveform(canvas, detail);
      const context = canvas.getContext("2d");
      const scale = canvas.clientWidth / VIEW_SECONDS;
      context.fillStyle = "rgba(220, 38, 38, 0.25)";
      context.fillRect(
        (click.start - start) * scale,
        0,
        Math.max(2, (click.end - click.start) * scale),
        canvas.clientHeight,
      );
    })
    .catch(() => {});
}

function render() {
  const click = clicks[current];
  summary.textContent = `Clicks (${clicks.length})`;
  detectButton.disabled = busy;
  markButton.disabled = busy;
  removeButton.disabled = busy;
  const repairable = clicks.filter(isRepairable).length;
  repairButton.textContent = `Create repaired copy (${repairable})`;
  repairButton.disabled = busy || !repairable;
  review.hidden = !click;
  if (!click) return;
  confirmButton.disabled = busy || !click.label.startsWith("auto");
  previousButton.disabled = current === 0;
  nextButton.disabled = current === clicks.length - 1;
  info.textContent =
    `${current + 1} of ${clicks.length} · ${formatTime(click.start)} · ${describe(click.label)}`;
  drawCurrent();
}

function select(index) {
  current = Math.max(0, Math.min(clicks.length - 1, index));
  render();
}

function goTo(index) {
  listenUntil = null;
  stopPreview();
  select(index);
  player.currentTime = clicks[current].start;
}

/** Run one server action at a time and ignore answers for a closed recording. */
async function act(message, action) {
  const path = activePath;
  if (busy || !path) return;
  busy = true;
  render();
  if (message) onInfo(message);
  try {
    await action(path, () => activePath === path);
  } catch (error) {
    onError(error.message || "Click request failed");
  } finally {
    busy = false;
    render();
  }
}

function detect() {
  act("Looking for clicks… this takes about a minute for a full side.", async (path, isActive) => {
    const payload = await request("/api/recordings/clicks/detect", "POST", {
      path, sensitivity: sensitivity.value,
    });
    if (!isActive()) return;
    clicks = payload.clicks;
    current = nearest(player.currentTime);
    const repeats = payload.repeating
      ? ` ${payload.repeating} repeat every turn at ${speedName(payload.speed)}, like a scratch.`
      : "";
    onInfo(`Found ${payload.detected} possible clicks.${repeats} The audio is not changed.`);
  });
}

function mark() {
  const time = player.currentTime;
  act("", async (path, isActive) => {
    const payload = await request("/api/recordings/clicks/mark", "POST", { path, time });
    if (!isActive()) return;
    clicks = payload.clicks;
    current = nearest(payload.click.start);
    onInfo(`Marked a click at ${formatTime(payload.click.start)}.`);
  });
}

function confirmClick() {
  const click = clicks[current];
  if (!click) return;
  act("", async (path, isActive) => {
    const payload = await request("/api/recordings/clicks/confirm", "POST", {
      path, start: click.start,
    });
    if (isActive()) clicks = payload.clicks;
  });
}

function listenRepaired() {
  const click = clicks[current];
  if (!click) return;
  listenUntil = null;
  player.pause();
  stopPreview();
  const query = new URLSearchParams({ path: activePath, start: click.start });
  const audio = new Audio(`/api/recordings/clicks/preview?${query}`);
  audio.volume = player.volume;
  preview = audio;
  audio.play().catch(error => {
    if (preview === audio) onError(error.message || "Preview failed");
  });
}

function repair() {
  act("Creating a repaired copy… the original is not changed.", async path => {
    const payload = await request("/api/recordings/clicks/repair", "POST", { path });
    await onRepaired();  // refreshing the list clears the status line
    onInfo(`Repaired ${payload.repaired} clicks in ${payload.path}. The original is not changed.`);
  });
}

function remove() {
  const click = clicks[current];
  if (!click) return;
  act("", async (path, isActive) => {
    const payload = await request("/api/recordings/clicks", "DELETE", { path, start: click.start });
    if (!isActive()) return;
    clicks = payload.clicks;
    current = Math.min(current, clicks.length - 1);
  });
}

function listen() {
  const click = clicks[current];
  if (!click) return;
  stopPreview();
  player.currentTime = Math.max(0, click.start - LISTEN_MARGIN);
  listenUntil = click.end + LISTEN_MARGIN;
  player.play().catch(error => onError(error.message || "Playback failed"));
}

export function openClicks(path) {
  closeClicks();
  activePath = path;
  panel.hidden = false;
  request(`/api/recordings/clicks?${new URLSearchParams({ path })}`)
    .then(payload => {
      if (activePath !== path) return;
      clicks = payload.clicks;
      current = clicks.length ? 0 : -1;
      render();
    })
    .catch(error => {
      if (activePath === path) onError(error.message);
    });
}

export function closeClicks() {
  stopPreview();
  activePath = null;
  clicks = [];
  current = -1;
  listenUntil = null;
  panel.hidden = true;
  render();
}

export function initClicks(options) {
  ({ player, onError, onInfo, onRepaired } = options);
  player.addEventListener("play", stopPreview);
  detectButton.addEventListener("click", detect);
  markButton.addEventListener("click", mark);
  removeButton.addEventListener("click", remove);
  listenButton.addEventListener("click", listen);
  previewButton.addEventListener("click", listenRepaired);
  confirmButton.addEventListener("click", confirmClick);
  repairButton.addEventListener("click", repair);
  previousButton.addEventListener("click", () => goTo(current - 1));
  nextButton.addEventListener("click", () => goTo(current + 1));
  panel.addEventListener("toggle", drawCurrent);
  player.addEventListener("timeupdate", () => {
    if (listenUntil !== null && player.currentTime >= listenUntil) {
      listenUntil = null;
      player.pause();
    }
  });
  document.addEventListener("keydown", event => {
    if (event.key.toLowerCase() !== "c" || event.repeat) return;
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    if (!activePath || !panel.open || event.target.closest?.("input, select, textarea")) return;
    event.preventDefault();
    mark();
  });
  closeClicks();
}
