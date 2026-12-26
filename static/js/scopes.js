// The style sheet shows every view when they fit side by side, and otherwise
// only the chosen one.

const STORAGE_KEY = "meterView";

export function initScopes(onShow) {
  const tabs = [...document.querySelectorAll("[data-scope-target]")];
  const views = [...document.querySelectorAll("[data-scope]")];

  function show(name) {
    tabs.forEach(tab => tab.setAttribute("aria-pressed", String(tab.dataset.scopeTarget === name)));
    views.forEach(view => view.classList.toggle("is-chosen", view.dataset.scope === name));
    onShow();
  }

  tabs.forEach(tab => tab.addEventListener("click", () => {
    show(tab.dataset.scopeTarget);
    try {
      localStorage.setItem(STORAGE_KEY, tab.dataset.scopeTarget);
    } catch (_) {}
  }));
  let saved = null;
  try {
    saved = localStorage.getItem(STORAGE_KEY);
  } catch (_) {}
  show(views.some(view => view.dataset.scope === saved) ? saved : "radar");
}
