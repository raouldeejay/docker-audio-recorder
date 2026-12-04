import { initLibrary } from "./library.js?v=waveform-transport-2";
import { initMonitor } from "./monitor.js?v=waveform-transport-2";
import { initNavigation } from "./navigation.js?v=waveform-transport-2";
import { initTheme } from "./theme.js?v=waveform-transport-2";

window.addEventListener("DOMContentLoaded", () => {
  initTheme();
  initNavigation();
  initMonitor();
  initLibrary();
});
