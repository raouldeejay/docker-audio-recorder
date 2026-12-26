import { BandBank } from "./bands.js?v=views-1";

const FLOOR = -80;
const TICKS = [0, -20, -40, -60, -80];
const LABELLED = new Set([31.5, 125, 500, 2000, 8000]);
const RETRY_MS = 5000;
const HEADER_BYTES = 44;
const BLOCK_SECONDS = 0.05; // larger blocks take less work

let canvas = null;
let stream = null; // { abort, session }
let bank = null;
let retryAt = 0;
let pointed = null;

const decibels = power => power > 0 ? 10 * Math.log10(power) : -Infinity;
const name = hertz => hertz >= 1000 ? `${hertz / 1000}k` : String(hertz);
const level = db => db > -120 ? `${db < 0 ? "−" : ""}${Math.abs(db).toFixed(1)}` : "−∞";

function toPlanar(bytes, channels, width) {
  const view = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  const frames = bytes.length / channels / width;
  return Array.from({ length: Math.min(channels, 2) }, (_, channel) => {
    const samples = new Float64Array(frames);
    for (let i = 0; i < frames; i++) {
      const at = (i * channels + channel) * width;
      samples[i] = width === 1 ? (view.getUint8(at) - 128) / 128 : view.getInt16(at, true) / 32768;
    }
    return samples;
  });
}

async function analyse(current, seconds) {
  const response = await fetch("/stream16.wav", { signal: current.abort.signal, cache: "no-store" });
  if (!response.ok) throw new Error(`HTTP ${response.status}`);
  const reader = response.body.getReader();
  let waiting = new Uint8Array(0);
  let format = null;
  for (;;) {
    const { done, value } = await reader.read();
    if (done || stream !== current) return;
    const bytes = new Uint8Array(waiting.length + value.length);
    bytes.set(waiting);
    bytes.set(value, waiting.length);
    waiting = bytes;
    if (!format) {
      if (waiting.length < HEADER_BYTES) continue;
      const header = new DataView(waiting.buffer);
      format = { channels: header.getUint16(22, true), width: header.getUint16(34, true) / 8 };
      bank = new BandBank(header.getUint32(24, true), Math.min(format.channels, 2), seconds);
      waiting = waiting.slice(HEADER_BYTES);
    }
    const frame = format.channels * format.width;
    if (waiting.length < bank.rate * BLOCK_SECONDS * frame) continue;
    const usable = waiting.length - waiting.length % frame;
    bank.process(toPlanar(waiting.subarray(0, usable), format.channels, format.width));
    waiting = waiting.slice(usable);
  }
}

function stop() {
  stream?.abort.abort();
  stream = null;
  bank = null;
}

function start(session, seconds) {
  const current = stream = { abort: new AbortController(), session };
  analyse(current, seconds).catch(() => {}).finally(() => {
    if (stream !== current) return;
    stop();
    retryAt = performance.now() + RETRY_MS;
  });
}

function draw() {
  const width = canvas.clientWidth;
  const height = canvas.clientHeight;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  const context = canvas.getContext("2d");
  context.scale(ratio, ratio);
  context.fillStyle = "#000";
  context.fillRect(0, 0, width, height);

  const font = Math.max(9, width / 28);
  const area = { left: font * 2.7, right: width - 4, top: font * 3.4, bottom: height - font * 1.7 };
  const y = db => area.bottom - (Math.min(0, Math.max(FLOOR, db)) - FLOOR) / -FLOOR * (area.bottom - area.top);
  context.font = `${font}px sans-serif`;
  context.textBaseline = "middle";
  context.textAlign = "right";
  TICKS.forEach(db => {
    context.fillStyle = "#2c3a44";
    context.fillRect(area.left, Math.round(y(db)), area.right - area.left, 1);
    context.fillStyle = "#b8c4cc";
    context.fillText(db ? `−${-db}` : "0", area.left - 4, y(db));
  });

  const bands = bank?.bands ?? [];
  const slot = (area.right - area.left) / (bands.length || 31);
  const chosen = pointed === null ? -1 : Math.floor((pointed - area.left) / slot);
  context.textAlign = "center";
  bands.forEach(({ nominal, power }, index) => {
    const left = area.left + index * slot;
    const top = y(decibels(power));
    context.fillStyle = index === chosen ? "#9be4f5" : "#3a9fb6";
    context.fillRect(left + 0.5, top, Math.max(1, slot - 1.5), area.bottom - top);
    if (LABELLED.has(nominal)) {
      context.fillStyle = "#b8c4cc";
      context.fillText(name(nominal), left + slot / 2, height - font * 0.8);
    }
  });
  context.fillStyle = "#ffb414";
  bands.forEach(({ total, count }, index) => {
    if (count) context.fillRect(area.left + index * slot, y(decibels(total / count)) - 1, slot, 2);
  });

  context.textAlign = "left";
  context.fillStyle = "#e8e8e8";
  const band = bands[chosen];
  context.fillText(band ? `${name(band.nominal)} Hz: ${level(decibels(band.power))} dBFS` : "⅓ octave, dBFS", 4, font * 0.8);
  context.fillStyle = "#ffb414";
  context.fillRect(4, font * 2, font, 2);
  context.fillStyle = "#e8e8e8";
  context.fillText(band ? `Average: ${level(decibels(band.total / band.count))} dBFS` : "Average", 8 + font, font * 2);
}

/** Called with every meter update; the analysis only runs while it can be seen. */
export function renderSpectrum(data, seconds) {
  const visible = canvas.clientWidth > 0 && !document.hidden;
  // A new session can have another sample rate, and restarts the average.
  if (stream && (!visible || !data?.live || stream.session !== data.session)) stop();
  if (!visible) return;
  if (!stream && data?.live && performance.now() >= retryAt) start(data.session, seconds);
  bank?.setSpeed(seconds);
  draw();
}

export function initSpectrum() {
  canvas = document.getElementById("spectrum");
  const point = event => { pointed = event.clientX - canvas.getBoundingClientRect().left; };
  canvas.addEventListener("pointermove", point);
  canvas.addEventListener("pointerdown", point);
  canvas.addEventListener("pointerleave", () => { pointed = null; });
  document.addEventListener("visibilitychange", () => { if (document.hidden) stop(); });
}
