import { initLibrary } from "./library.js?v=meters-1";
import { initMeters } from "./meters.js?v=meters-1";
import { initMonitor } from "./monitor.js?v=meters-1";
import { initNavigation } from "./navigation.js?v=meters-1";
import { initTheme } from "./theme.js?v=meters-1";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNavigation();
  initMeters();
  initMonitor();
  initLibrary();
});
