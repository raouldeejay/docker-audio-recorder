import { element, request } from "./rip.js?v=live-markers-1";

const LIST_KEY = "discogsList";

const releaseUrl = id => `https://www.discogs.com/release/${id}`;

function externalLink(text, href = "") {
  const link = element("a", { textContent: text, target: "_blank", rel: "noopener noreferrer" });
  if (href) link.href = href;
  return link;
}

// Discogs lets apps read lists but not change them. This shows whether a release
// is on the chosen list, and leads to the page where it can be added.
export function createListCheck(container, { showPending = false } = {}) {
  const status = element("p", { className: "rip-status" });
  status.setAttribute("role", "status");
  const picker = element("select", { ariaLabel: "Discogs list" });
  const open = externalLink("Add on Discogs");
  const openList = externalLink("Open list");
  const check = element("button", { type: "button", textContent: "Check again" });
  const controls = element("div", { className: "marker-actions" }, picker, open, openList, check);
  const pendingTitle = element("summary");
  const pendingItems = element("ul");
  const pending = element("details", { className: "discogs-pending" }, pendingTitle, pendingItems);
  container.append(status, controls, pending);

  let release = null;
  let lists = [];
  let current = 0; // answers to older questions are ignored
  let waiting = false; // someone went to Discogs to add the release

  function say(message, isError = false) {
    status.textContent = message;
    status.classList.toggle("is-error", isError);
  }

  function savedList() {
    try { return localStorage.getItem(LIST_KEY) || ""; } catch { return ""; }
  }

  function renderLists() {
    picker.replaceChildren(
      element("option", { value: "", textContent: lists.length ? "Choose a list" : "No lists on Discogs" }),
      ...lists.map(({ id, name }) => element("option", { value: String(id), textContent: name })),
    );
    const saved = savedList();
    picker.value = lists.some(({ id }) => String(id) === saved) ? saved : "";
  }

  function renderPending(recorded, onList) {
    const missing = recorded.filter(({ id }) => !onList.has(id));
    pending.hidden = !showPending || !missing.length;
    pendingTitle.textContent = `Recorded releases not on this list (${missing.length})`;
    pendingItems.replaceChildren(...missing.map(({ id, artist, title }) =>
      element("li", {}, externalLink([artist, title].filter(Boolean).join(" - ") || `Release ${id}`, releaseUrl(id)))));
  }

  async function load() {
    const question = ++current;
    pending.hidden = true;
    open.hidden = openList.hidden = check.hidden = true;
    controls.hidden = !lists.length;
    if (!release) return;
    say("Checking your Discogs lists…");
    try {
      if (!lists.length) {
        const answer = await request("/api/discogs/lists");
        if (question !== current) return;
        if (!answer.available) {
          say("Set DISCOGS_TOKEN to use your Discogs lists here.");
          return;
        }
        lists = answer.lists;
        renderLists();
      }
      controls.hidden = false;
      const list = lists.find(({ id }) => String(id) === picker.value);
      if (!list) {
        say(lists.length
          ? "Choose the Discogs list where you keep your rips."
          : "You have no Discogs lists yet. Create one on Discogs first.");
        return;
      }
      const { release_ids: ids, recorded } = await request(`/api/discogs/lists/${list.id}`);
      if (question !== current) return;
      const onList = new Set(ids);
      const found = onList.has(Number(release));
      say(found ? `On your list “${list.name}”.` : `Not on your list “${list.name}” yet.`);
      open.href = releaseUrl(release);
      openList.href = `https://www.discogs.com/lists/${list.id}`;
      open.hidden = check.hidden = found;
      openList.hidden = false;
      if (found) waiting = false;
      renderPending(recorded, onList);
    } catch (error) {
      if (question !== current) return;
      check.hidden = controls.hidden = false;
      say(error.message, true);
    }
  }

  picker.addEventListener("change", () => {
    try { localStorage.setItem(LIST_KEY, picker.value); } catch { /* only a convenience */ }
    load();
  });
  check.addEventListener("click", load);
  container.addEventListener("click", event => {
    if (event.target.closest("a")) waiting = true;
  });
  document.addEventListener("visibilitychange", () => {
    if (waiting && release && document.visibilityState === "visible") load();
  });

  return {
    show(releaseId) {
      release = releaseId;
      waiting = false;
      container.hidden = !release;
      if (lists.length) renderLists(); // the other page may have chosen another list
      load();
    },
  };
}
