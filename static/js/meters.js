const FLOOR = -120;
const LEVEL_TICKS = [0, -6, -12, -18, -30, -45, -60];
const VU_TICKS = [3, 0, -3, -5, -10, -20];
const HOLD_MS = 1500;
const FALL_DB_PER_SECOND = 20;
const RADAR_BELOW = 24; // LU shown inside the target circle
const RADAR_ABOVE = 9;
const RADAR_SLICES = 360;
const HISTORY_POINTS = 7200; // one hour, like the server
// Blue below, neutral on, and orange above the target.
const COLORS = { below: "#3987e5", on: "#c3c2b7", above: "#d95926" };
const DEFAULTS = { target: -18, turn: 60, vuReference: -18, dbuFullScale: null };

const $ = id => document.getElementById(id);
const settings = { ...DEFAULTS };
const holds = [0, 1].map(() => ({ db: FLOOR, at: 0 }));

let radar = null;
let bars = [];
let events = null;
let session = null;
let history = { step: 0.5, first: 0, values: [] };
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
  setText("meterRange", `${data.range.toFixed(1)} LU`);
  setText("meterTruePeak", `${signed(data.true_peak)} dBTP`);
  setText("meterStatus", describe(data));
  $("meterDbuFigure").hidden = settings.dbuFullScale === null;
  if (settings.dbuFullScale !== null) {
    const level = Math.max(...data.rms);
    setText("meterDbu", `${signed(level <= FLOOR ? null : level + 3.01 + settings.dbuFullScale)} dBu`);
  }
}

function color(lufs) {
  if (lufs < settings.target - 1) return COLORS.below;
  return lufs <= settings.target + 1 ? COLORS.on : COLORS.above;
}

function radarPosition(lufs) {
  return Math.min(1, Math.max(0, (lufs - settings.target + RADAR_BELOW) / (RADAR_BELOW + RADAR_ABOVE)));
}

// Loudest value in each slice of the last turn, with the slice's fixed place on the circle.
export function radarSlices(values, first, perTurn, slices) {
  const perSlice = perTurn / slices;
  const end = first + values.length;
  const newest = Math.floor((end - 1) / perSlice);
  const result = [];
  for (let slice = Math.max(0, newest - slices + 1); slice <= newest; slice++) {
    let loudest = null;
    const from = Math.max(first, Math.ceil(slice * perSlice));
    for (let point = from; point < Math.min(end, (slice + 1) * perSlice); point++) {
      const value = values[point - first];
      if (value !== null && (loudest === null || value > loudest)) loudest = value;
    }
    result.push({ place: slice % slices, age: newest - slice, value: loudest });
  }
  return result;
}

function drawRadar(momentary) {
  const size = radar.clientWidth;
  if (!size) return;
  const ratio = window.devicePixelRatio || 1;
  const pixels = Math.round(size * ratio);
  if (radar.width !== pixels) radar.width = radar.height = pixels;
  const context = radar.getContext("2d");
  context.setTransform(ratio, 0, 0, ratio, 0, 0);
  context.clearRect(0, 0, size, size);
  const center = size / 2;
  const radius = center * 0.84;
  const top = -Math.PI / 2;
  const circle = r => {
    context.beginPath();
    context.arc(center, center, r, 0, 2 * Math.PI);
  };

  context.fillStyle = "#1a1a1a";
  circle(center);
  context.fill();

  const perTurn = settings.turn / history.step;
  const count = Math.min(RADAR_SLICES, perTurn);
  const angle = 2 * Math.PI / count;
  const slices = radarSlices(history.values, history.first, perTurn, count);
  slices.forEach(({ place, age, value }) => {
    if (value === null) return;
    context.globalAlpha = 1 - 0.75 * age / count;
    context.fillStyle = color(value);
    context.beginPath();
    context.moveTo(center, center);
    context.arc(center, center, radius * radarPosition(value), top + place * angle, top + (place + 1) * angle);
    context.fill();
  });
  context.globalAlpha = 1;

  context.lineWidth = 1;
  context.strokeStyle = "rgba(255, 255, 255, 0.18)";
  [-18, -12, -6, RADAR_ABOVE].forEach(offset => {
    circle(radius * radarPosition(settings.target + offset));
    context.stroke();
  });
  context.strokeStyle = "rgba(255, 255, 255, 0.75)";
  circle(radius * radarPosition(settings.target));
  context.stroke();
  if (slices.length) {
    const head = top + (slices[slices.length - 1].place + 1) * angle;
    context.beginPath();
    context.moveTo(center, center);
    context.lineTo(center + radius * Math.cos(head), center + radius * Math.sin(head));
    context.stroke();
  }

  // Momentary loudness: 270 degrees of ticks, open at the bottom.
  const ticks = 54;
  context.lineWidth = Math.max(2, size / 110);
  for (let index = 0; index <= ticks; index++) {
    const lufs = settings.target - RADAR_BELOW + index / ticks * (RADAR_BELOW + RADAR_ABOVE);
    const direction = Math.PI * (0.75 + 1.5 * index / ticks);
    context.strokeStyle = momentary !== null && momentary >= lufs ? color(lufs) : "rgba(255, 255, 255, 0.15)";
    context.beginPath();
    context.moveTo(center + center * 0.89 * Math.cos(direction), center + center * 0.89 * Math.sin(direction));
    context.lineTo(center + center * 0.97 * Math.cos(direction), center + center * 0.97 * Math.sin(direction));
    context.stroke();
  }

  const label = signed(settings.target).replace(".0", "");
  const labelY = center + radius * radarPosition(settings.target);
  context.font = "11px sans-serif";
  context.textAlign = "center";
  context.textBaseline = "middle";
  context.fillStyle = "#1a1a1a";
  context.fillRect(center - 13, labelY - 7, 26, 14);
  context.fillStyle = "#fff";
  context.fillText(label, center, labelY);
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
  const known = history.first + history.values.length;
  if (history.session !== data.session || data.points > known + 1 || data.points < known) {
    loadHistory();
  } else if (data.points === known + 1) {
    history.values.push(data.short_term);
    if (history.values.length > HISTORY_POINTS) {
      history.values.shift();
      history.first += 1;
    }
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
  if (redraw) drawRadar(data.momentary);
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
    vuReference: $("meterVuReference"),
    dbuFullScale: $("meterDbuFullScale"),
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
      drawRadar(latest?.momentary ?? null);
    });
  });
}

export function initMeters() {
  radar = $("loudnessRadar");
  bars = [
    buildMeter($("levelMeter"), LEVEL_TICKS, levelPosition),
    buildMeter($("vuMeter"), VU_TICKS, vuPosition),
  ];
  initSettings();
  $("meterReset").addEventListener("click", () => fetch("/api/levels/reset", { method: "POST" }));
  window.addEventListener("resize", () => drawRadar(latest?.momentary ?? null));
  document.addEventListener("visibilitychange", connect);
  drawRadar(null);
  connect();
}
