import { createListCheck } from "./lists.js?v=live-markers-1";
import { element, request } from "./rip.js?v=live-markers-1";

const ENDPOINT = "/api/discogs/collection";
const FOLDER_KEY = "discogsFolder";

let library = null;

// Shows whether a release is in the user's collection. Nothing changes there
// without pressing a button.
function createCollection(container) {
  const status = element("p", { className: "rip-status" });
  status.setAttribute("role", "status");
  const folder = element("select", { ariaLabel: "Collection folder" });
  const add = element("button", { type: "button" });
  const move = element("button", { type: "button", textContent: "Move to this folder" });
  const create = element("button", { type: "button", textContent: "New folder…" });
  const controls = element("div", { className: "marker-actions" }, folder, add, move, create);
  const change = element("details", { className: "discogs-pending" },
    element("summary", { textContent: "Change collection" }), controls);
  container.append(status, change);

  let release = null;
  let state = null;
  let busy = false;

  function say(message, isError = false) {
    status.textContent = message;
    status.classList.toggle("is-error", isError);
  }

  const folderName = id => state.folders.find(item => item.id === id)?.name || "another folder";

  function describe() {
    if (!state.available) return "Set DISCOGS_TOKEN to see and change your Discogs collection here.";
    const { copies } = state;
    if (!copies.length) return "Not in your Discogs collection yet.";
    if (copies.length === 1) return `In your Discogs collection, in “${folderName(copies[0].folder_id)}”.`;
    const names = copies.map(copy => `“${folderName(copy.folder_id)}”`).join(", ");
    return `${copies.length} copies in your Discogs collection, in ${names}.`;
  }

  function render() {
    change.hidden = !state?.available;
    if (!state?.available) return;
    const chosen = Number(folder.value || localStorage.getItem(FOLDER_KEY));
    folder.replaceChildren(...state.folders.map(({ id, name }) =>
      element("option", { value: String(id), textContent: name })));
    if (state.folders.some(item => item.id === chosen)) folder.value = String(chosen);
    add.textContent = state.copies.length ? "Add another copy" : "Add to collection";
    move.hidden = state.copies.length !== 1;
    updateButtons();
  }

  function updateButtons() {
    [folder, add, create].forEach(control => { control.disabled = busy; });
    move.disabled = busy || state?.copies[0]?.folder_id === Number(folder.value);
  }

  async function run(action, done = "") {
    const wanted = release;
    if (busy || !wanted) return;
    busy = true;
    updateButtons();
    try {
      const result = await action();
      if (release !== wanted) return;
      state = result;
      render();
      say([done, describe()].filter(Boolean).join(" "));
    } catch (error) {
      if (release === wanted) say(error.message, true);
    } finally {
      busy = false;
      updateButtons();
      if (release !== wanted) load();
    }
  }

  function load() {
    state = null;
    render();
    if (!release) return;
    say("Checking your Discogs collection…");
    run(() => request(`${ENDPOINT}?release_id=${release}`));
  }

  folder.addEventListener("change", () => {
    try { localStorage.setItem(FOLDER_KEY, folder.value); } catch { /* only a convenience */ }
    updateButtons();
  });
  add.addEventListener("click", () => {
    const copies = state.copies.length;
    if (copies && !window.confirm(
      "This release is already in your Discogs collection. Add another copy, for a second record you own?",
    )) return;
    const name = folderName(Number(folder.value));
    run(() => request(ENDPOINT, "POST", {
      release_id: Number(release), folder_id: Number(folder.value), known_copies: copies,
    }), `Added to “${name}”.`);
  });
  move.addEventListener("click", () => {
    const [copy] = state.copies;
    const name = folderName(Number(folder.value));
    if (!window.confirm(
      `Move this record from “${folderName(copy.folder_id)}” to “${name}” on Discogs? A copy can only be in one folder.`,
    )) return;
    run(() => request(`${ENDPOINT}/move`, "POST", {
      release_id: Number(release), instance_id: copy.instance_id, folder_id: Number(folder.value),
    }), "Moved.");
  });
  create.addEventListener("click", () => {
    const name = window.prompt("Name of the new Discogs collection folder", "Ripped")?.trim();
    if (!name) return;
    run(async () => {
      const { folder: created } = await request(`${ENDPOINT}/folders`, "POST", { name });
      const result = await request(`${ENDPOINT}?release_id=${release}`);
      folder.replaceChildren(element("option", { value: String(created.id) }));
      try { localStorage.setItem(FOLDER_KEY, String(created.id)); } catch { /* only a convenience */ }
      return result;
    }, `Created “${name}”.`);
  });

  render();
  return {
    show(releaseId) {
      release = releaseId;
      container.hidden = !release;
      if (!busy) load();
    },
  };
}

const panel = document.getElementById("discogsPanel");
const link = document.getElementById("discogsLink");
let libraryRelease = null;

export function openCollection(recording) {
  const metadata = recording.metadata || {};
  const release = String(metadata.discogs_release_id || metadata.discogs?.release_id || "");
  libraryRelease = /^[1-9]\d*$/.test(release) ? release : null;
  panel.hidden = !libraryRelease;
  link.href = libraryRelease ? `https://www.discogs.com/release/${libraryRelease}` : "";
  library.show(panel.open ? libraryRelease : null);
}

export function closeCollection() {
  libraryRelease = null;
  panel.hidden = true;
  library.show(null);
}

// Lists and the collection are separate things on Discogs, shown together here.
function createReleaseStatus(name, options) {
  const parts = [
    createListCheck(document.getElementById(`discogs${name}List`), options),
    createCollection(document.getElementById(`discogs${name}Collection`)),
  ];
  return {
    show(releaseId) {
      const valid = /^[1-9]\d*$/.test(String(releaseId || "")) ? String(releaseId) : null;
      parts.forEach(part => part.show(valid));
    },
  };
}

export function initCollection() {
  library = createReleaseStatus("Library", { showPending: true });
  const recording = createReleaseStatus("Recording");
  const chosen = !document.getElementById("discogsReference").hidden;
  recording.show(chosen && document.getElementById("metadataDiscogsReleaseId").value);
  window.showDiscogsCollection = releaseId => recording.show(releaseId);
  // Ask Discogs only when someone looks, because requests per minute are limited.
  panel.addEventListener("toggle", () => {
    if (panel.open) library.show(libraryRelease);
  });
  closeCollection();
}
