import { initLibrary } from "./library.js?v=markers-1";
import { initMonitor } from "./monitor.js?v=markers-1";
import { initNavigation } from "./navigation.js?v=markers-1";
import { initTheme } from "./theme.js?v=markers-1";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNavigation();
  initMonitor();
  initLibrary();
});
