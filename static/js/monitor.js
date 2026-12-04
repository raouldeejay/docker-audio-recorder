import { drawWaveform } from "./waveform.js?v=waveform-transport-2";

function renderTransport(active) {
  const button = document.getElementById("monitorToggle");
  if (!button) return;
  button.textContent = active ? "Stop monitor" : "Play monitor";
  button.classList.toggle("active", active);
}

export function initMonitor() {
  const quality = document.getElementById("monitorQuality");
  const toggle = document.getElementById("monitorToggle");

  quality.addEventListener("change", () => {
    if (window.isMonitorActive()) window.switchQuality(quality.value);
  });
  toggle.addEventListener("click", () => {
    if (window.isMonitorActive()) {
      window.stopStream();
    } else {
      window.switchQuality(quality.value);
    }
  });
  window.renderMonitorTransport = renderTransport;
  const canvas = document.getElementById("liveWaveform");
  setInterval(async () => {
    if (document.hidden || !canvas) return;
    try {
      const response = await fetch("/api/waveform/live", { cache: "no-store" });
      if (response.ok) drawWaveform(canvas, await response.json());
    } catch (_) {}
  }, 500);
  renderTransport(false);
}
