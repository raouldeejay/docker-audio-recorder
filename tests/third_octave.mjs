// Checks static/js/bands.js against IEC 61260-1:2014, class 1. Run: node tests/third_octave.mjs
import assert from "node:assert";
import { BandBank, powerGain } from "../static/js/bands.js";

const G = 10 ** 0.3;
// Table 1 for octave bands: [exponent of G, limit in dB].
const HIGHEST = [[0, 0.4], [1 / 8, 0.5], [1 / 4, 0.7], [3 / 8, 1.4], [1 / 2, 5.3]];
const LOWEST = [[1 / 2, 1.2], [1, 16.6], [2, 40.5], [3, 60], [4, 70]];
// Formula 9: the same limits for one-third-octave bands.
const map = exponent => 1 + (G ** (1 / 6) - 1) / (G ** 0.5 - 1) * (G ** exponent - 1);

function limit(table, ratio) {
  const points = table.map(([exponent, db]) => [Math.log(map(exponent)), db]);
  const at = Math.log(ratio);
  const next = points.findIndex(([x]) => x >= at);
  if (next === -1) return points.at(-1)[1];
  if (next === 0) return points[0][1];
  const [[x0, y0], [x1, y1]] = [points[next - 1], points[next]];
  return y0 + (y1 - y0) * (at - x0) / (x1 - x0);
}

function attenuation(bank, band, frequency) {
  let gain = powerGain(band.sections, frequency / (bank.rate / 2 ** band.stage));
  for (let stage = 0; stage < band.stage; stage++) {
    gain *= powerGain(bank.half, frequency / (bank.rate / 2 ** stage));
  }
  return -10 * Math.log10(gain);
}

for (const rate of [44100, 48000, 96000, 192000]) {
  const bank = new BandBank(rate, 1, 0.125);
  assert.equal(bank.bands.length, rate === 44100 ? 30 : 31);
  const edge = map(1 / 2);
  let margin = Infinity;
  bank.bands.forEach((band, index) => {
    const loss = ratio => attenuation(bank, band, band.center * ratio);
    // Beyond half the band's own rate the chain above no longer describes the
    // output; those frequencies are measured below.
    const top = rate / 2 ** band.stage / 2 / band.center;
    for (let step = 0; step <= 2000; step++) {
      const ratio = 1.004 ** step;
      for (const side of [ratio, 1 / ratio]) {
        if (side >= top) continue;
        const measured = loss(side);
        margin = Math.min(margin, ratio < edge
          ? Math.min(measured + 0.4, limit(HIGHEST, ratio) - measured)
          : measured - limit(LOWEST, ratio));
      }
    }
    // Effective bandwidth (5.12): within 0.4 dB of the nominal width.
    let width = 0;
    const d = 0.0005;
    for (let x = -3; x < Math.min(3, Math.log(top)); x += d) width += 10 ** (-loss(Math.exp(x)) / 10) * d;
    margin = Math.min(margin, 0.4 - Math.abs(10 * Math.log10(width / (Math.log(G) / 3))));
    // Summation (5.16): neighbouring bands together return the power of a tone.
    if (index && index < bank.bands.length - 1) {
      for (let x = -1; x <= 1; x += 0.05) {
        const frequency = band.center * G ** (x / 6);
        const sum = [-1, 0, 1].reduce((total, offset) =>
          total + 10 ** (-attenuation(bank, bank.bands[index + offset], frequency) / 10), 0);
        const difference = 10 * Math.log10(sum);
        margin = Math.min(margin, 0.8 - difference, difference + 1.8);
      }
    }
  });
  console.log(`${rate} Hz: smallest margin ${margin.toFixed(3)} dB`);
  assert(margin > 0);
}

// Real samples through the real code, in uneven blocks.
function measure(rate, frequency, seconds = 1.5) {
  const bank = new BandBank(rate, 2, 0.125);
  const samples = Float64Array.from({ length: rate * seconds }, (_, n) => Math.sin(2 * Math.PI * frequency * n / rate));
  for (let at = 0, size = 1; at < samples.length; at += size, size = size * 7 % 4999 + 1) {
    if (at > rate && !bank.settled) {
      bank.resetAverage();
      bank.settled = true;
    }
    const block = samples.subarray(at, at + size);
    bank.process([block, block]);
  }
  return bank.bands.map(band => 10 * Math.log10(2 * band.total / band.count));
}
const reference = new BandBank(48000, 1, 0.125);
for (const index of [8, 17, 26, 30]) {
  const { center } = reference.bands[index];
  const levels = measure(48000, center);
  assert(Math.abs(levels[index]) < 0.05, `${center}: ${levels[index]}`);
  levels.forEach((level, other) => {
    if (Math.abs(other - index) > 5) assert(level < -60, `${center} leaks ${level} into band ${other}`);
  });
}
// Tones that halving the rate would fold onto a band.
for (const index of [2, 11, 20]) {
  const { center, stage } = reference.bands[index];
  for (let halved = 1; halved <= stage; halved++) {
    const level = measure(48000, 48000 / 2 ** halved - center)[index];
    assert(level < -70, `alias of ${center} at stage ${halved}: ${level}`);
  }
}
console.log("class 1 limits met");
