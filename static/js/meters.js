import { initPhase, renderPhase } from "./phase.js?v=views-1";
import { initScopes } from "./scopes.js?v=views-1";
import { initSpectrum, renderSpectrum } from "./spectrum.js?v=views-1";

const FLOOR = -120;
const LEVEL_TICKS = [0, -6, -12, -18, -30, -45, -60];
const VU_TICKS = [3, 0, -3, -5, -10, -20];
const HOLD_MS = 1500;
const FALL_DB_PER_SECOND = 20;
const RADAR_SLICES = 720; // at most
const HISTORY_VALUES = 7200; // like the server
const HUB = 0.24; // radius of the black centre
// Clarity M bands, from the centre outwards. Target is between the last two.
const BANDS = ["#3a9fb6", "#0bb07b", "#5bf25d", "#ffb414"];
const RED = "#ff3b30";
const GRID = "#6d90a8";
const DEFAULTS = {
  target: -18, turn: 240, resolution: 6, momentaryRange: 18, peakAlert: -1, loudAlert: 6,
  vuReference: -18, dbuFullScale: null, analyzerSpeed: 0.125,
};

const $ = id => document.getElementById(id);
const settings = { ...DEFAULTS };
const holds = [0, 1].map(() => ({ db: FLOOR, at: 0 }));

let radar = null;
let bars = [];
let events = null;
let session = null;
let history = { step: 0.5, points: 0, points_per_value: 1, values: [] };
let loading = false;
let latest = null;

function signed(value) {
  if (value === null || value <= FLOOR) return "−∞";
  const rounded = Math.round(value * 10) / 10;
  return `${rounded > 0 ? "+" : rounded < 0 ? "−" : ""}${Math.abs(rounded).toFixed(1)}`;
}

function levelPosition(db) {
  return Math.min(1, Math.max(0, (db + 60) / 60));
}

// VU scales are linear in voltage, with 0 VU at about 70% of the travel.
function vuPosition(vu) {
  return Math.min(1, 10 ** ((vu - 3) / 20));
}

// A sine wave reads 3 dB lower as RMS than as peak; VU and dBu are defined on sines.
function toVu(rms) {
  return rms + 3.01 - settings.vuReference;
}

function buildMeter(group, ticks, position) {
  const body = group.querySelector(".meter-body");
  const scale = document.createElement("div");
  scale.className = "meter-scale";
  scale.setAttribute("aria-hidden", "true");
  ticks.forEach(tick => {
    const label = document.createElement("span");
    label.textContent = tick < 0 ? `−${-tick}` : tick;
    label.style.bottom = `${position(tick) * 100}%`;
    scale.append(label);
  });
  const channels = ["L", "R"].map(name => {
    const channel = document.createElement("div");
    channel.className = "meter-channel";
    channel.innerHTML =
      '<div class="meter-track"><div class="meter-fill meter-fill--peak"></div>' +
      '<div class="meter-fill"></div><div class="meter-hold"></div></div>' +
      `<span class="meter-channel__name">${name}</span>`;
    const [peak, fill] = channel.querySelectorAll(".meter-fill");
    return {
      element: channel, peak, fill,
      track: channel.querySelector(".meter-track"),
      hold: channel.querySelector(".meter-hold"),
    };
  });
  body.append(channels[0].element, scale, channels[1].element);
  return channels;
}

function setFill(element, position) {
  element.style.clipPath = `inset(${((1 - position) * 100).toFixed(1)}% 0 0 0)`;
}

function renderBars(data) {
  const now = performance.now();
  data.peak.forEach((peak, index) => {
    const hold = holds[index];
    if (peak >= hold.db) {
      hold.db = peak;
      hold.at = now;
    } else if (now - hold.at > HOLD_MS) {
      hold.db = Math.max(peak, hold.db - FALL_DB_PER_SECOND / 20);
    }
    const [level, vu] = [bars[0][index], bars[1][index]];
    setFill(level.peak, levelPosition(peak));
    setFill(level.fill, levelPosition(data.rms[index]));
    level.hold.style.bottom = `${levelPosition(hold.db) * 100}%`;
    level.track.classList.toggle("clip", data.clipped[index]);
    setFill(vu.fill, data.rms[index] <= FLOOR ? 0 : vuPosition(toVu(data.rms[index])));
  });
}

function describe(data) {
  if (!data.live) return "No input signal to measure.";
  if (data.true_peak >= 0) return "The input has reached full scale: lower the input level.";
  if (data.incomplete) return "Some audio was not measured, so these figures are incomplete. Recordings are not affected.";
  if (data.short_term === null) return "Waiting for sound.";
  const offset = data.short_term - settings.target;
  if (Math.abs(offset) <= 1) return "On target.";
  return `${Math.abs(offset).toFixed(1)} LU ${offset < 0 ? "below" : "above"} target.`;
}

function setText(id, text) {
  if ($(id).textContent !== text) $(id).textContent = text;
}

function renderFigures(data) {
  setText("meterShortTerm", `${signed(data.short_term)} LUFS`);
  setText("meterIntegrated", `${signed(data.integrated)} LUFS`);
  setText("meterLoudnessMax", `${signed(data.loudness_max)} LUFS`);
  setText("meterPeakToLoudness", data.integrated === null || data.true_peak <= FLOOR
    ? "−" : `${(data.true_peak - data.integrated).toFixed(1)} dB`);
  setText("meterRange", `${data.range.toFixed(1)} LU`);
  setText("meterTruePeak", `${signed(data.true_peak)} dBTP`);
  setText("meterStatus", describe(data));
  $("meterDbuFigure").hidden = settings.dbuFullScale === null;
  if (settings.dbuFullScale !== null) {
    const level = Math.max(...data.rms);
    setText("meterDbu", `${signed(level <= FLOOR ? null : level + 3.01 + settings.dbuFullScale)} dBu`);
  }
}

function loudest(a, b) {
  if (a === null || b === undefined) return b ?? a;
  return b === null ? a : Math.max(a, b);
}

// Same steps as LiveMeter._add_point, so a page never has to reload the history.
export function addPoint(kept, value) {
  if (kept.points % kept.points_per_value) {
    kept.values.push(loudest(kept.values.pop(), value));
  } else {
    kept.values.push(value);
  }
  if (kept.values.length > HISTORY_VALUES) {
    kept.values = kept.values.flatMap((first, index) =>
      index % 2 ? [] : [loudest(first, kept.values[index + 1])]);
    kept.points_per_value *= 2;
  }
  kept.points += 1;
}

// Loudest value per slice, and each slice's share of the circle. Slices always hold
// the same values, so they only slide while the circle adapts and never flicker.
export function radarSlices(values, perCircle) {
  let perSlice = 1;
  while (perCircle / perSlice > RADAR_SLICES) perSlice *= 2;
  const slices = [];
  values.forEach((value, index) => {
    const slice = Math.floor(index / perSlice);
    slices[slice] = slice < slices.length ? loudest(slices[slice], value) : value;
  });
  return { slices, share: perSlice / perCircle };
}

// Hub to edge: three steps below target, then one above. The second ring is the target.
function radarPosition(lufs) {
  const steps = (lufs - settings.target) / settings.resolution + 3;
  return HUB + (1 - HUB) * Math.min(1, Math.max(0, steps / 4));
}

// Six o'clock, over the target at twelve, to three o'clock.
function momentaryAngle(lufs) {
  return Math.PI / 2 * ((lufs - settings.target) / settings.momentaryRange - 1);
}

function momentaryColor(lufs) {
  if (lufs < settings.target - settings.momentaryRange) return BANDS[0];
  return lufs <= settings.target ? BANDS[2] : BANDS[3];
}

function formatElapsed(seconds) {
  const part = value => String(Math.floor(value)).padStart(2, "0");
  return `${part(seconds / 3600)}:${part(seconds / 60 % 60)}:${part(seconds % 60)}`;
}

function drawHistory(context, center, radius) {
  // After the first turn, one circle is always the whole session.
  const perCircle = Math.max(settings.turn / history.step, history.points);
  const { slices, share } = radarSlices(history.values, perCircle / history.points_per_value);
  const filled = history.points / perCircle;
  const direction = part => 2 * Math.PI * Math.min(part, filled) - Math.PI / 2;
  const circle = r => {
    context.beginPath();
    context.arc(center, center, r, 0, 2 * Math.PI);
  };

  // The outline of the history cuts one set of coloured discs.
  context.save();
  context.beginPath();
  context.moveTo(center, center);
  slices.forEach((value, index) => {
    const r = value === null ? 0 : radius * radarPosition(value);
    context.arc(center, center, r, direction(index * share), direction((index + 1) * share));
  });
  context.closePath();
  context.clip();
  for (let band = BANDS.length - 1; band >= 0; band--) {
    context.fillStyle = BANDS[band];
    circle(radius * (HUB + (1 - HUB) * (band + 1) / 4));
    context.fill();
  }
  context.restore();
  context.fillStyle = "#000";
  circle(radius * HUB);
  context.fill();

  context.strokeStyle = GRID;
  context.globalAlpha = 0.6;
  context.lineWidth = 1;
  for (let spoke = 0; spoke < 12; spoke++) {
    const angle = spoke * Math.PI / 6;
    context.beginPath();
    context.moveTo(center + radius * HUB * Math.cos(angle), center + radius * HUB * Math.sin(angle));
    context.lineTo(center + radius * Math.cos(angle), center + radius * Math.sin(angle));
    context.stroke();
  }
  for (let ring = 0; ring <= 4; ring++) {
    context.globalAlpha = ring === 3 ? 1 : 0.6;
    context.strokeStyle = ring === 3 ? "#d5e6f0" : GRID;
    circle(radius * (HUB + (1 - HUB) * ring / 4));
    context.stroke();
  }
  context.globalAlpha = 1;
  if (slices.length) {
    const head = direction(filled);
    context.strokeStyle = "#fff";
    context.lineWidth = 2;
    context.beginPath();
    context.moveTo(center + radius * HUB * Math.cos(head), center + radius * HUB * Math.sin(head));
    context.lineTo(center + radius * Math.cos(head), center + radius * Math.sin(head));
    context.stroke();
  }
}

function drawMomentary(context, center, inner, outer, font, momentary) {
  const { target, momentaryRange: range } = settings;
  const ticks = 81;
  context.lineWidth = Math.max(1, center / 80);
  for (let index = 0; index <= ticks; index++) {
    const lufs = target - 2 * range + index / ticks * 3 * range;
    const direction = momentaryAngle(lufs);
    context.strokeStyle = momentary !== null && momentary >= lufs ? momentaryColor(lufs) : "#4a4a4a";
    context.beginPath();
    context.moveTo(center + inner * Math.cos(direction), center + inner * Math.sin(direction));
    context.lineTo(center + outer * Math.cos(direction), center + outer * Math.sin(direction));
    context.stroke();
  }
  context.textAlign = "center";
  context.textBaseline = "middle";
  for (let index = 0; index <= 9; index++) {
    const lufs = target + (index - 6) * range / 3;
    const direction = momentaryAngle(lufs);
    const distance = outer + font * (0.95 + 0.4 * Math.abs(Math.cos(direction)));
    context.fillStyle = lufs >= target + settings.loudAlert ? RED : "#e8e8e8";
    context.fillText(
      signed(lufs).replace(".0", ""),
      center + distance * Math.cos(direction), center + distance * Math.sin(direction)
    );
  }
}

function drawRadar(data) {
  const size = radar.clientWidth;
  if (!size) return;
  const ratio = window.devicePixelRatio || 1;
  const pixels = Math.round(size * ratio);
  if (radar.width !== pixels) radar.width = radar.height = pixels;
  const context = radar.getContext("2d");
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  context.fillStyle = "#000";
  context.fillRect(0, 0, size, size);

  const font = Math.max(9, size / 26);
  context.font = `${font}px sans-serif`;
  const center = size / 2;
  const outer = center - font * 2.4;
  const inner = outer * 0.93;
  drawHistory(context, center, inner * 0.96);
  drawMomentary(context, center, inner, outer, font, data?.momentary ?? null);

  // Corners: alerts at the top, as on the Clarity M; first turn and running time below.
  const peak = data && data.true_peak >= settings.peakAlert;
  const loud = data && data.short_term !== null && data.short_term >= settings.target + settings.loudAlert;
  const pad = 3;
  const lamp = font * 0.7;
  context.textBaseline = "top";
  [["left", "Peak", peak], ["right", "Loud", loud]].forEach(([side, name, lit]) => {
    context.textAlign = side;
    context.fillStyle = lit ? RED : "#4a1512";
    context.fillRect(side === "left" ? pad : size - pad - lamp, pad + 1, lamp, lamp);
    context.fillStyle = "#e8e8e8";
    context.fillText(name, side === "left" ? pad + lamp + 3 : size - pad - lamp - 3, pad);
  });
  context.textBaseline = "bottom";
  const elapsed = history.points * history.step;
  context.textAlign = "left";
  context.fillText(elapsed > settings.turn ? "All" : `${settings.turn / 60} min`, pad, size - pad);
  context.textAlign = "right";
  context.fillText(formatElapsed(elapsed), size - pad, size - pad);
}

async function loadHistory() {
  if (loading) return;
  loading = true;
  try {
    const response = await fetch("/api/levels/history", { cache: "no-store" });
    if (response.ok) history = await response.json();
  } catch (_) {
    // The next event tries again.
  } finally {
    loading = false;
  }
}

function updateHistory(data) {
  const missing = data.points - history.points;
  if (history.session !== data.session || missing > 1 || missing < 0) {
    loadHistory();
  } else if (missing === 1) {
    addPoint(history, data.short_term);
  }
}

function render(data) {
  if (data.session !== session) {
    session = data.session;
    holds.forEach(hold => Object.assign(hold, { db: FLOOR, at: 0 }));
  }
  const redraw = !latest || latest.momentary !== data.momentary || latest.points !== data.points
    || latest.session !== data.session;
  latest = data;
  updateHistory(data);
  renderBars(data);
  renderFigures(data);
  renderPhase(data);
  renderSpectrum(data, settings.analyzerSpeed);
  if (redraw) drawRadar(data);
}

// A hidden page stops watching, so the server can stop measuring.
function connect() {
  events?.close();
  events = null;
  if (document.hidden) return;
  events = new EventSource("/api/levels");
  events.onmessage = event => render(JSON.parse(event.data));
}

function initSettings() {
  try {
    Object.assign(settings, JSON.parse(localStorage.getItem("meterSettings")) || {});
  } catch (_) {}
  const inputs = {
    target: $("meterTarget"),
    turn: $("meterTurn"),
    resolution: $("meterResolution"),
    momentaryRange: $("meterMomentaryRange"),
    peakAlert: $("meterPeakAlert"),
    loudAlert: $("meterLoudAlert"),
    vuReference: $("meterVuReference"),
    dbuFullScale: $("meterDbuFullScale"),
    analyzerSpeed: $("meterAnalyzerSpeed"),
  };
  Object.entries(inputs).forEach(([name, input]) => {
    input.value = settings[name] ?? "";
    input.addEventListener("change", () => {
      const value = input.value.trim() === "" ? NaN : Number(input.value);
      settings[name] = Number.isFinite(value) && input.checkValidity() ? value : DEFAULTS[name];
      input.value = settings[name] ?? "";
      try {
        localStorage.setItem("meterSettings", JSON.stringify(settings));
      } catch (_) {}
      if (latest) renderFigures(latest);
      drawRadar(latest);
    });
  });
}

function drawScopes() {
  drawRadar(latest);
  renderSpectrum(latest, settings.analyzerSpeed);
}

export function initMeters() {
  radar = $("loudnessRadar");
  bars = [
    buildMeter($("levelMeter"), LEVEL_TICKS, levelPosition),
    buildMeter($("vuMeter"), VU_TICKS, vuPosition),
  ];
  initSettings();
  initPhase();
  initSpectrum();
  initScopes(drawScopes);
  $("meterReset").addEventListener("click", () => fetch("/api/levels/reset", { method: "POST" }));
  window.addEventListener("resize", drawScopes);
  document.addEventListener("visibilitychange", connect);
  drawRadar(null);
  connect();
}
