import { initLibrary } from "./library.js?v=meters-3";
import { initMeters } from "./meters.js?v=meters-3";
import { initMonitor } from "./monitor.js?v=meters-3";
import { initNavigation } from "./navigation.js?v=meters-3";
import { initTheme } from "./theme.js?v=meters-3";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNavigation();
  initMeters();
  initMonitor();
  initLibrary();
});
