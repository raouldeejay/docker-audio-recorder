const FIELDS = [
  { key: "by", label: "Ripped by", limit: 80 },
  { key: "turntable", label: "Turntable", limit: 120 },
  { key: "cartridge", label: "Cartridge", limit: 120 },
  { key: "preamp", label: "Preamp", limit: 120 },
  { key: "interface", label: "Interface", limit: 120 },
  { key: "notes", label: "Notes", limit: 500 },
];
const NAME_WARNING =
  "Your name and these details are stored in the file's tags. Anyone you share the file with can read them.";
const STORAGE_KEY = "ripDetails";

let presets = [];
const forms = [];

async function request(url, method = "GET", body = undefined) {
  const response = await fetch(url, {
    method,
    cache: "no-store",
    headers: body ? { "Content-Type": "application/json" } : {},
    body: body && JSON.stringify(body),
  });
  const payload = await response.json();
  if (!response.ok) throw new Error(payload.error || "Request failed");
  return payload;
}

function element(tag, properties = {}, ...children) {
  const node = Object.assign(document.createElement(tag), properties);
  node.append(...children);
  return node;
}

// The Recording page and the Library use the same fields and presets.
function createForm(container, onChange) {
  const picker = element("select", { ariaLabel: "Rip details preset" });
  const inputs = Object.fromEntries(FIELDS.map(({ key, label, limit }) => [
    key,
    element(key === "notes" ? "textarea" : "input", {
      placeholder: label, ariaLabel: label, maxLength: limit,
    }),
  ]));
  inputs.interface.placeholder = "Interface (capture device if empty)";
  inputs.notes.rows = 2;
  const warning = element("p", { className: "rip-warning", textContent: NAME_WARNING });
  warning.id = `${container.id}Warning`;
  inputs.by.setAttribute("aria-describedby", warning.id);
  const name = element("input", {
    placeholder: "Preset name", ariaLabel: "Preset name", maxLength: 60,
  });
  const save = element("button", { type: "button", textContent: "Save preset" });
  const remove = element("button", { type: "button", textContent: "Delete preset" });
  const status = element("p", { className: "rip-status" });
  status.setAttribute("role", "status");

  const form = {
    values: () => Object.fromEntries(FIELDS.map(({ key }) => [key, inputs[key].value.trim()])),
    fill(rip) {
      FIELDS.forEach(({ key }) => { inputs[key].value = rip?.[key] || ""; });
    },
    preset: () => picker.value,
    select(presetName) {
      const known = presets.some(preset => preset.name === presetName);
      picker.value = known ? presetName : "";
      name.value = picker.value;
      remove.disabled = !known;
    },
    // Presets can change in the other form, so keep the choice if it still exists.
    renderPresets() {
      const chosen = picker.value;
      picker.replaceChildren(
        element("option", { value: "", textContent: presets.length ? "Choose a preset" : "No presets yet" }),
        ...presets.map(preset => element("option", { value: preset.name, textContent: preset.name })),
      );
      form.select(chosen);
    },
    say(message, isError = false) {
      status.textContent = message;
      status.classList.toggle("is-error", isError);
    },
  };

  async function change(method, body, message, selected) {
    save.disabled = remove.disabled = true;
    try {
      presets = (await request("/api/rip-presets", method, body)).presets;
      forms.forEach(other => other.renderPresets());
      form.select(selected);
      form.say(message);
      onChange();
    } catch (error) {
      form.say(error.message, true);
    } finally {
      save.disabled = false;
      remove.disabled = !picker.value;
    }
  }

  picker.addEventListener("change", () => {
    const preset = presets.find(item => item.name === picker.value);
    form.select(picker.value);
    if (preset) form.fill(preset.rip);
    form.say("");
    onChange();
  });
  Object.values(inputs).forEach(input => input.addEventListener("input", () => onChange()));
  save.addEventListener("click", () => {
    const presetName = name.value.trim();
    change("POST", { name: presetName, rip: form.values() }, `Saved preset “${presetName}”.`, presetName);
  });
  remove.addEventListener("click", () => {
    const presetName = picker.value;
    if (!window.confirm(`Delete the preset “${presetName}”? Recordings keep their details.`)) return;
    change("DELETE", { name: presetName }, `Deleted preset “${presetName}”.`, "");
  });

  container.append(
    picker,
    element("div", { className: "recording-metadata__fields" }, ...Object.values(inputs)),
    warning,
    element("div", { className: "marker-actions" }, name, save, remove),
    status,
  );
  forms.push(form);
  form.renderPresets();
  return form;
}

function initRecordingForm() {
  const summary = document.getElementById("ripSummary");
  let saved = {};
  try {
    saved = JSON.parse(localStorage.getItem(STORAGE_KEY)) || {};
  } catch { /* start with empty fields */ }

  const form = createForm(document.getElementById("ripFields"), changed);

  // Show what will be saved even while the section is closed.
  function describe() {
    const values = form.values();
    const text = [form.preset(), values.by].filter(Boolean).join(", ")
      || (Object.values(values).some(Boolean) ? "filled in" : "");
    summary.textContent = text ? `Rip details: ${text}` : "Rip details";
  }

  function changed() {
    describe();
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify({ preset: form.preset(), rip: form.values() }));
    } catch { /* the fields still work for this visit */ }
  }

  form.fill(saved.rip);
  describe();
  window.recordingRipDetails = form.values;
  return () => {
    form.select(saved.preset);
    describe();
  };
}

const panel = document.getElementById("ripPanel");
const capture = document.getElementById("ripCapture");
const discogsLink = document.getElementById("ripDiscogs");
const saveButton = document.getElementById("ripSave");
let libraryForm = null;
let active = null;

function describeCapture(rip = {}) {
  const parts = [];
  const date = new Date(rip.date);
  if (!Number.isNaN(date.getTime())) {
    parts.push(`Recorded ${date.toLocaleString([], { dateStyle: "medium", timeStyle: "short" })}`);
  }
  if (rip.sample_rate) parts.push(`${rip.sample_rate / 1000} kHz`);
  if (rip.bit_depth) parts.push(`${rip.bit_depth}-bit`);
  if (rip.input) parts.push(`${rip.input} input`);
  return parts.join(" · ");
}

export function openRip(recording) {
  active = recording;
  const metadata = recording.metadata || {};
  libraryForm.select("");
  libraryForm.fill(metadata.rip);
  libraryForm.say("");
  capture.textContent = describeCapture(metadata.rip);
  const release = String(metadata.discogs_release_id || metadata.discogs?.release_id || "");
  discogsLink.hidden = !/^\d+$/.test(release);
  discogsLink.href = discogsLink.hidden ? "" : `https://www.discogs.com/release/${release}`;
  panel.hidden = false;
}

export function closeRip() {
  active = null;
  panel.hidden = true;
}

async function saveRecording() {
  const recording = active;
  if (!recording) return;
  saveButton.disabled = true;
  try {
    const { rip } = await request("/api/recordings/rip", "POST", {
      path: recording.path, rip: libraryForm.values(),
    });
    recording.metadata = { ...recording.metadata, rip };
    if (active === recording) {
      libraryForm.say("Saved. This file's own tags stay as they are; new copies and tracks get these details.");
    }
  } catch (error) {
    if (active === recording) libraryForm.say(error.message, true);
  } finally {
    saveButton.disabled = false;
  }
}

export function initRip() {
  const restorePreset = initRecordingForm();
  libraryForm = createForm(document.getElementById("ripLibraryFields"), () => {});
  saveButton.addEventListener("click", saveRecording);
  closeRip();
  request("/api/rip-presets")
    .then(payload => {
      presets = payload.presets;
      forms.forEach(form => form.renderPresets());
      restorePreset();
    })
    .catch(error => forms.forEach(form => form.say(error.message, true)));
}
