const CEILING = -1; // dBTP; leaves room for lossy encoding and converters

const panel = document.getElementById("loudnessPanel");
const measureButton = document.getElementById("loudnessMeasure");
const result = document.getElementById("loudnessResult");
const figures = document.getElementById("loudnessFigures");
const peakButton = document.getElementById("loudnessPeak");
const target = document.getElementById("loudnessTarget");
const advice = document.getElementById("loudnessAdvice");
const copyButton = document.getElementById("loudnessCopy");
const maximizeButton = document.getElementById("loudnessMaximize");
const approval = document.getElementById("loudnessApproval");
const clippingText = document.getElementById("loudnessClipping");
const historyList = document.getElementById("loudnessHistory");

let player = null;
let onError = () => {};
let onInfo = () => {};
let onCopied = async () => {};
let activePath = null;
let measured = null;
let history = [];
let pending = null; // clipping that waits for approval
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
  historyList.hidden = !history.length;
  historyList.replaceChildren(...history.map(step => {
    const item = document.createElement("li");
    item.textContent = describeStep(step);
    return item;
  }));
  if (!measured) return;
  figures.textContent =
    `${signed(measured.integrated)} LUFS · range ${measured.range.toFixed(1)} LU · ` +
    `true peak ${signed(measured.true_peak)} dBTP`;
  peakButton.textContent = `Go to highest peak (${formatTime(measured.peak_at)})`;
  advice.textContent = describeTarget();
  const wanted = target.valueAsNumber;
  copyButton.disabled = busy || !target.checkValidity() || !Number.isFinite(wanted)
    || Math.abs(wanted - measured.integrated) < 0.05;
  maximizeButton.disabled = busy || Math.abs(CEILING - measured.true_peak) < 0.05;
  approval.hidden = busy || !pending;
  if (pending) clippingText.textContent = describeClipping(pending);
}

function count(number, unit) {
  return `${number.toLocaleString("en")} ${unit}${number === 1 ? "" : "s"}`;
}

function describeClipping({ gain, samples, moments, worst_at }) {
  return `${signed(gain)} dB cuts off ${count(samples, "sample")} in ` +
    `${count(moments, "moment")}, the worst at ` +
    `${formatTime(worst_at)}. This can be heard as distortion. The original is not changed.`;
}

function describeStep(step) {
  const date = String(step.date || "").slice(0, 10);
  if (step.action === "repair") {
    return `${date}: repaired ${count(step.clicks, "click")}, from ${step.source}`;
  }
  if (step.action !== "loudness") return `${date}: ${step.action}, from ${step.source}`;
  const clipped = step.clipped_samples ? `, ${count(step.clipped_samples, "sample")} clipped` : "";
  return `${date}: ${signed(step.gain_db)} dB (${signed(step.before.integrated)} to ` +
    `${signed(step.after.integrated)} LUFS)${clipped}, from ${step.source}`;
}

// A null target means as loud as possible without clipping.
async function createCopy(wanted, approvedSamples = null) {
  const path = activePath;
  if (busy || !path) return;
  busy = true;
  pending = null;
  render();
  onInfo("Creating a copy… this can take a few minutes for a full side. The original is not changed.");
  try {
    const response = await fetch("/api/recordings/loudness/copy", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ path, target: wanted, approved_samples: approvedSamples }),
    });
    const payload = await response.json();
    if (payload.clipping) {
      if (activePath === path) pending = { ...payload.clipping, wanted };
      onInfo("This target clips. Approve it under Loudness, or choose a lower target.");
      return;
    }
    if (!response.ok) throw new Error(payload.error || "Creating the copy failed");
    await onCopied(); // refreshing the list clears the status line
    onInfo(`Created ${payload.path} at ${signed(payload.loudness.integrated)} LUFS, ` +
      `true peak ${signed(payload.loudness.true_peak)} dBTP. The original is not changed.`);
  } catch (error) {
    onError(error.message || "Creating the copy failed");
  } finally {
    busy = false;
    render();
  }
}

function cancelClipping() {
  pending = null;
  render();
}

async function request(path, options) {
  const query = options ? "" : `?${new URLSearchParams({ path })}`;
  const response = await fetch(`/api/recordings/loudness${query}`, options);
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Loudness measurement failed");
  return payload;
}

async function measure() {
  const path = activePath;
  if (busy || !path) return;
  busy = true;
  render();
  onInfo("Measuring loudness… this takes about a minute for a full side.");
  try {
    const { loudness } = await request(path, {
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
    .then(saved => {
      if (activePath !== path) return;
      measured ??= saved.loudness;
      history = saved.history;
      render();
    })
    .catch(error => {
      if (activePath === path) onError(error.message);
    });
}

export function closeLoudness() {
  activePath = null;
  measured = null;
  history = [];
  pending = null;
  panel.hidden = true;
  render();
}

export function initLoudness(options) {
  ({ player, onError, onInfo, onCopied } = options);
  measureButton.addEventListener("click", measure);
  target.addEventListener("input", cancelClipping);
  copyButton.addEventListener("click", () => createCopy(target.valueAsNumber));
  maximizeButton.addEventListener("click", () => createCopy(null));
  document.getElementById("loudnessApprove").addEventListener("click", () => {
    createCopy(pending.wanted, pending.samples);
  });
  document.getElementById("loudnessCancel").addEventListener("click", cancelClipping);
  peakButton.addEventListener("click", () => {
    player.currentTime = Math.max(0, measured.peak_at - 1);
  });
  closeLoudness();
}
