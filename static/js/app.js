import { initCollection } from "./collection.js?v=lists-1";
import { initLibrary } from "./library.js?v=lists-1";
import { initMeters } from "./meters.js?v=lists-1";
import { initMonitor } from "./monitor.js?v=lists-1";
import { initNavigation } from "./navigation.js?v=lists-1";
import { initRip } from "./rip.js?v=lists-1";
import { initTheme } from "./theme.js?v=lists-1";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNavigation();
  initMeters();
  initMonitor();
  initRip();
  initCollection();
  initLibrary();
});
