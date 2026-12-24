const CEILING = -1; // dBTP; leaves room for lossy encoding and converters

const panel = document.getElementById("loudnessPanel");
const measureButton = document.getElementById("loudnessMeasure");
const result = document.getElementById("loudnessResult");
const figures = document.getElementById("loudnessFigures");
const peakButton = document.getElementById("loudnessPeak");
const target = document.getElementById("loudnessTarget");
const advice = document.getElementById("loudnessAdvice");

let player = null;
let onError = () => {};
let onInfo = () => {};
let activePath = null;
let measured = null;
let busy = false;

function signed(value) {
  const rounded = Math.round(value * 10) / 10;
  return `${rounded > 0 ? "+" : rounded < 0 ? "−" : ""}${Math.abs(rounded).toFixed(1)}`;
}

function formatTime(seconds) {
  const total = Math.round(seconds * 10);
  const minutes = String(Math.floor(total / 600)).padStart(2, "0");
  return `${minutes}:${(total % 600 / 10).toFixed(1).padStart(4, "0")}`;
}

function describeTarget() {
  const lufs = target.valueAsNumber;
  const cleanGain = CEILING - measured.true_peak;
  const clean =
    `Loudest without clipping: ${signed(measured.integrated + cleanGain)} LUFS ` +
    `(${signed(cleanGain)} dB, peak at ${signed(CEILING)} dBTP).`;
  if (!Number.isFinite(lufs)) return clean;
  const gain = lufs - measured.integrated;
  const over = measured.sample_peak + gain;
  let effect = "and stays clean";
  if (over > 0.05) {
    effect = `and clips: the highest peak ends up ${over.toFixed(1)} dB over full scale`;
  } else if (gain > cleanGain + 0.05) {
    effect = `with true peaks at ${signed(measured.true_peak + gain)} dBTP, above the safe ${signed(CEILING)}`;
  }
  return `${signed(lufs)} LUFS needs ${signed(gain)} dB ${effect}. ${clean}`;
}

function render() {
  measureButton.disabled = busy;
  measureButton.textContent = measured ? "Measure again" : "Measure loudness";
  result.hidden = !measured;
  if (!measured) return;
  figures.textContent =
    `${signed(measured.integrated)} LUFS · range ${measured.range.toFixed(1)} LU · ` +
    `true peak ${signed(measured.true_peak)} dBTP`;
  peakButton.textContent = `Go to highest peak (${formatTime(measured.peak_at)})`;
  advice.textContent = describeTarget();
}

async function request(path, options) {
  const query = options ? "" : `?${new URLSearchParams({ path })}`;
  const response = await fetch(`/api/recordings/loudness${query}`, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Loudness measurement failed");
  return payload.loudness;
}

async function measure() {
  const path = activePath;
  if (busy || !path) return;
  busy = true;
  render();
  onInfo("Measuring loudness… this takes about a minute for a full side.");
  try {
    const loudness = await request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path }),
    });
    if (activePath === path) {
      measured = loudness;
      onInfo("Loudness measured. The audio is not changed.");
    }
  } catch (error) {
    onError(error.message || "Loudness measurement failed");
  } finally {
    busy = false;
    render();
  }
}

export function openLoudness(path) {
  closeLoudness();
  activePath = path;
  panel.hidden = false;
  request(path)
    .then(loudness => {
      if (activePath !== path || measured) return;
      measured = loudness;
      render();
    })
    .catch(error => {
      if (activePath === path) onError(error.message);
    });
}

export function closeLoudness() {
  activePath = null;
  measured = null;
  panel.hidden = true;
  render();
}

export function initLoudness(options) {
  ({ player, onError, onInfo } = options);
  measureButton.addEventListener("click", measure);
  target.addEventListener("input", render);
  peakButton.addEventListener("click", () => {
    player.currentTime = Math.max(0, measured.peak_at - 1);
  });
  closeLoudness();
}
