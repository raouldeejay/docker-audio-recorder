// One-third-octave filter bank. tests/third_octave.mjs checks it against the
// class 1 limits of IEC 61260-1:2014.

const G = 10 ** 0.3; // base-ten octave ratio, as the standard prescribes
const ORDER = 6; // lower orders fail the summation requirement
const NOMINAL = [
  20, 25, 31.5, 40, 50, 63, 80, 100, 125, 160, 200, 250, 315, 400, 500, 630, 800,
  1000, 1250, 1600, 2000, 2500, 3150, 4000, 5000, 6300, 8000, 10000, 12500, 16000, 20000,
];

const add = (a, b) => [a[0] + b[0], a[1] + b[1]];
const multiply = (a, b) => [a[0] * b[0] - a[1] * b[1], a[0] * b[1] + a[1] * b[0]];
function divide(a, b) {
  const size = b[0] ** 2 + b[1] ** 2;
  return [(a[0] * b[0] + a[1] * b[1]) / size, (a[1] * b[0] - a[0] * b[1]) / size];
}
function squareRoot([re, im]) {
  const size = Math.hypot(re, im);
  return [Math.sqrt((size + re) / 2), Math.sign(im || 1) * Math.sqrt((size - re) / 2)];
}

// Left half-plane poles above the real axis; their mirror images are implied.
function prototypePoles(order) {
  return Array.from({ length: order / 2 }, (_, k) => {
    const angle = Math.PI * (2 * k + order + 1) / (2 * order);
    return [Math.cos(angle), Math.sin(angle)];
  });
}

// Bilinear transform of a pole and its mirror image, with numerator b.
function section(pole, b) {
  const z = divide(add([2, 0], pole), [2 - pole[0], -pole[1]]);
  return { b, a: [-2 * z[0], z[0] ** 2 + z[1] ** 2] };
}

/** Power gain of cascaded sections at a frequency, as a fraction of the sample rate. */
export function powerGain(sections, fraction) {
  const z1 = [Math.cos(2 * Math.PI * fraction), -Math.sin(2 * Math.PI * fraction)];
  const z2 = multiply(z1, z1);
  return sections.reduce((gain, { b, a }) => {
    const top = [b[0] + b[1] * z1[0] + b[2] * z2[0], b[1] * z1[1] + b[2] * z2[1]];
    const bottom = [1 + a[0] * z1[0] + a[1] * z2[0], a[0] * z1[1] + a[1] * z2[1]];
    return gain * (top[0] ** 2 + top[1] ** 2) / (bottom[0] ** 2 + bottom[1] ** 2);
  }, 1);
}

function normalize(sections, fraction) {
  const scale = powerGain(sections, fraction) ** (-0.5 / sections.length);
  return sections.map(({ b, a }) => ({ b: b.map(value => value * scale), a }));
}

function bandPass(low, high, center) {
  const [from, to] = [low, high].map(edge => 2 * Math.tan(Math.PI * edge));
  const sections = prototypePoles(ORDER).flatMap(pole => {
    const half = multiply(pole, [(to - from) / 2, 0]);
    const root = squareRoot(add(multiply(half, half), [-from * to, 0]));
    return [add(half, root), add(half, [-root[0], -root[1]])].map(p => section(p, [1, 0, -1]));
  });
  return normalize(sections, center);
}

// Before halving the rate. Bands stay below 1/16 of this rate, far from any alias.
const HALF = normalize(prototypePoles(4).map(pole => {
  const cutoff = 2 * Math.tan(Math.PI / 8);
  return section([pole[0] * cutoff, pole[1] * cutoff], [1, 2, 1]);
}), 0);

// Plain numbers as arguments: several times faster than reading them from objects.
function runSection(input, output, state, b0, b1, b2, a1, a2) {
  let s1 = state[0];
  let s2 = state[1];
  for (let i = 0; i < input.length; i++) {
    const x = input[i];
    const y = b0 * x + s1;
    s1 = b1 * x - a1 * y + s2;
    s2 = b2 * x - a2 * y;
    output[i] = y;
  }
  // Values this small only slow the processor down.
  state[0] = Math.abs(s1) < 1e-30 ? 0 : s1;
  state[1] = Math.abs(s2) < 1e-30 ? 0 : s2;
}

function filter(sections, states, input, output) {
  sections.forEach(({ b, a }, index) => {
    runSection(index ? output : input, output, states[index], b[0], b[1], b[2], a[0], a[1]);
  });
}

const newStates = sections => sections.map(() => new Float64Array(2));

export class BandBank {
  /** seconds is the time constant: 0.125 (fast) or 1 (slow). */
  constructor(rate, channels, seconds) {
    this.rate = rate;
    this.half = HALF;
    this.bands = [];
    NOMINAL.forEach((nominal, index) => {
      const center = 1000 * 10 ** ((index - 17) / 10);
      const [low, high] = [center / G ** (1 / 6), center * G ** (1 / 6)];
      if (high >= rate / 2) return;
      let stage = 0;
      while (high <= rate / 2 ** (stage + 1) / 8) stage += 1;
      const own = rate / 2 ** stage;
      const sections = bandPass(low / own, high / own, center / own);
      this.bands.push({
        nominal, center, stage, sections, power: 0, total: 0, count: 0,
        states: Array.from({ length: channels }, () => newStates(sections)),
      });
    });
    this.stages = Math.max(...this.bands.map(band => band.stage));
    this.channels = Array.from({ length: channels }, () =>
      Array.from({ length: this.stages }, () => ({ states: newStates(HALF), skip: 0 })));
    this.setSpeed(seconds);
  }

  setSpeed(seconds) {
    this.seconds = seconds;
  }

  resetAverage() {
    this.bands.forEach(band => { band.total = band.count = 0; });
  }

  /** Take one block of samples per channel, between -1 and 1. */
  process(planar) {
    const powers = this.bands.map(() => null);
    planar.forEach((samples, channel) => {
      let input = samples;
      for (let stage = 0; stage <= this.stages; stage++) {
        const output = new Float64Array(input.length);
        this.bands.forEach((band, index) => {
          if (band.stage !== stage) return;
          filter(band.sections, band.states[channel], input, output);
          const power = powers[index] ??= new Float64Array(input.length);
          const share = 1 / planar.length;
          for (let i = 0; i < output.length; i++) power[i] += output[i] * output[i] * share;
        });
        if (stage === this.stages) break;
        const down = this.channels[channel][stage];
        filter(HALF, down.states, input, output);
        const next = new Float64Array(Math.max(0, Math.ceil((output.length - down.skip) / 2)));
        for (let i = 0; i < next.length; i++) next[i] = output[down.skip + 2 * i];
        down.skip = (down.skip + output.length) % 2;
        input = next;
      }
    });
    this.bands.forEach((band, index) => {
      const step = 1 - Math.exp(-(2 ** band.stage) / (this.rate * this.seconds));
      let { power, total } = band;
      const values = powers[index];
      for (let i = 0; i < values.length; i++) {
        power += (values[i] - power) * step;
        total += values[i];
      }
      Object.assign(band, { power, total, count: band.count + values.length });
    });
  }
}
