import { initCollection } from "./collection.js?v=phase-1";
import { initLibrary } from "./library.js?v=phase-1";
import { initLiveMarkers } from "./live_markers.js?v=phase-1";
import { initMeters } from "./meters.js?v=phase-1";
import { initMonitor } from "./monitor.js?v=phase-1";
import { initNavigation } from "./navigation.js?v=phase-1";
import { initRip } from "./rip.js?v=phase-1";
import { initTheme } from "./theme.js?v=phase-1";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNavigation();
  initMeters();
  initLiveMarkers();
  initMonitor();
  initRip();
  initCollection();
  initLibrary();
});
