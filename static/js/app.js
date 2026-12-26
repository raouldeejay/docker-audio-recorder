import { initCollection } from "./collection.js?v=views-1";
import { initLibrary } from "./library.js?v=views-1";
import { initLiveMarkers } from "./live_markers.js?v=views-1";
import { initMeters } from "./meters.js?v=views-1";
import { initMonitor } from "./monitor.js?v=views-1";
import { initNavigation } from "./navigation.js?v=views-1";
import { initRip } from "./rip.js?v=views-1";
import { initTheme } from "./theme.js?v=views-1";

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
