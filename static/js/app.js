import { initLibrary } from "./library.js?v=rip-1";
import { initMeters } from "./meters.js?v=rip-1";
import { initMonitor } from "./monitor.js?v=rip-1";
import { initNavigation } from "./navigation.js?v=rip-1";
import { initRip } from "./rip.js?v=rip-1";
import { initTheme } from "./theme.js?v=rip-1";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNavigation();
  initMeters();
  initMonitor();
  initRip();
  initLibrary();
});
