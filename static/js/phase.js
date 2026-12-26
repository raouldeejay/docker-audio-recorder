const LEFT_RIGHT = "#7f9bad";
const TRACE = "#7dd3fc";
const GOOD = "#5bf25d";
const BAD = "#ff3b30";
const SLOW = 1 / 60; // smooths the figures over about 3 seconds at 20 updates a second
const OUT_OF_PHASE = -0.2;

let canvas = null;
let panel = null;
let gain = 1;
let figures = { correlation: null, balance: null };
let session = null;

const $ = id => document.getElementById(id);

export function smooth(previous, value) {
  if (value === null) return previous;
  return previous === null ? value : previous + (value - previous) * SLOW;
}

// Mono is a vertical line, left leans to the left, and out of phase lies flat.
export function scopePosition(left, right) {
  return { x: (right - left) / 2, y: (left + right) / 2 };
}

function line(context, x1, y1, x2, y2) {
  context.beginPath();
  context.moveTo(x1, y1);
  context.lineTo(x2, y2);
  context.stroke();
}

function drawBar(context, width, top, height, correlation) {
  const pad = height;
  const at = value => pad + (value + 1) / 2 * (width - 2 * pad);
  context.fillStyle = "#000";
  context.fillRect(0, top - 3, width, height * 3 + 3);
  context.fillStyle = "#333";
  context.fillRect(at(-1), top, at(1) - at(-1), height);
  if (correlation !== null) {
    context.fillStyle = correlation < 0 ? BAD : GOOD;
    context.fillRect(Math.min(at(0), at(correlation)), top, Math.abs(at(correlation) - at(0)), height);
    context.fillStyle = "#fff";
    context.fillRect(at(correlation) - 1, top - 2, 3, height + 4);
  }
  context.fillStyle = "#e8e8e8";
  context.font = `${Math.max(9, width / 28)}px sans-serif`;
  context.textBaseline = "top";
  [[-1, "−1"], [0, "0"], [1, "+1"]].forEach(([value, text]) => {
    context.textAlign = "center";
    context.fillText(text, at(value), top + height + 4);
  });
}

function draw(data) {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  if (!width) return;
  const ratio = window.devicePixelRatio || 1;
  const context = canvas.getContext("2d");
  if (canvas.width !== Math.round(width * ratio)) {
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    context.fillStyle = "#000";
    context.fillRect(0, 0, canvas.width, canvas.height);
  }
  context.setTransform(ratio, 0, 0, ratio, 0, 0);

  // Older points fade out instead of disappearing at once.
  context.fillStyle = "rgba(0, 0, 0, 0.3)";
  context.fillRect(0, 0, width, width);
  const center = width / 2;
  const radius = center * 0.88;
  context.strokeStyle = LEFT_RIGHT;
  context.globalAlpha = 0.35;
  context.lineWidth = 1;
  line(context, center, center - radius, center, center + radius);
  line(context, center - radius, center, center + radius, center);
  const diagonal = radius * Math.SQRT1_2;
  line(context, center - diagonal, center - diagonal, center + diagonal, center + diagonal);
  line(context, center + diagonal, center - diagonal, center - diagonal, center + diagonal);
  context.globalAlpha = 1;
  context.fillStyle = "#e8e8e8";
  context.font = `${Math.max(9, width / 24)}px sans-serif`;
  context.textAlign = "center";
  context.textBaseline = "middle";
  context.fillText("L", center - diagonal * 1.08, center - diagonal * 1.08);
  context.fillText("R", center + diagonal * 1.08, center - diagonal * 1.08);

  const points = [];
  let largest = 0;
  for (let index = 0; index + 1 < data.scope.length; index += 2) {
    const point = scopePosition(data.scope[index] / 4000, data.scope[index + 1] / 4000);
    largest = Math.max(largest, Math.abs(point.x), Math.abs(point.y));
    points.push(point);
  }
  // The size follows the level, so quiet passages stay readable: fast down, slow up.
  if (largest > 0.0005) {
    const wanted = Math.min(200, 0.9 / largest);
    gain = wanted < gain ? wanted : gain + (wanted - gain) * 0.02;
  }
  context.fillStyle = TRACE;
  points.forEach(({ x, y }) => {
    context.fillRect(center + x * gain * radius - 0.75, center - y * gain * radius - 0.75, 1.5, 1.5);
  });
  drawBar(context, width, width + 4, Math.max(8, width / 28), data.correlation);
}

function setText(id, text) {
  if ($(id).textContent !== text) $(id).textContent = text;
}

function describe(correlation, live) {
  if (!live || correlation === null) return "Waiting for a stereo signal.";
  if (correlation < OUT_OF_PHASE) {
    return "Left and right are mostly out of phase. Check the cartridge wiring: one channel may be reversed.";
  }
  if (correlation > 0.98) return "Left and right are almost the same, as on a mono record.";
  return "";
}

export function renderPhase(data) {
  if (!panel.open) return;
  if (data.session !== session || !data.live) figures = { correlation: null, balance: null };
  session = data.session;
  figures.correlation = smooth(figures.correlation, data.correlation);
  const [left, right] = data.rms;
  figures.balance = smooth(figures.balance, Math.min(left, right) > -70 ? left - right : null);
  const { correlation, balance } = figures;
  setText("phaseCorrelation", correlation === null ? "−"
    : `${correlation < 0 ? "−" : "+"}${Math.abs(correlation).toFixed(2)}`);
  setText("phaseBalance", balance === null ? "−"
    : Math.abs(balance) < 0.05 ? "Equal" : `${Math.abs(balance).toFixed(1)} dB ${balance > 0 ? "left" : "right"}`);
  setText("phaseStatus", describe(correlation, data.live));
  draw(data);
}

export function initPhase() {
  canvas = $("phaseScope");
  panel = $("phasePanel");
  try {
    panel.open = localStorage.getItem("phasePanel") !== "closed";
  } catch (_) {}
  panel.addEventListener("toggle", () => {
    try {
      localStorage.setItem("phasePanel", panel.open ? "open" : "closed");
    } catch (_) {}
  });
}
