export function drawWaveform(canvas, waveform, playhead = null) {
  const points = waveform?.points || [];
  const context = canvas.getContext("2d");
  const width = Math.max(1, canvas.clientWidth);
  const height = Math.max(1, canvas.clientHeight);
  const scale = window.devicePixelRatio || 1;
  canvas.width = width * scale;
  canvas.height = height * scale;
  context.scale(scale, scale);
  context.clearRect(0, 0, width, height);
  context.fillStyle = "currentColor";
  context.fillRect(0, height / 2, width, 1);
  if (!points.length) return;
  context.strokeStyle = "#3975a8";
  context.beginPath();
  for (let x = 0; x < width; x++) {
    const start = Math.floor(x * points.length / width);
    const end = Math.max(start + 1, Math.floor((x + 1) * points.length / width));
    let low = 0;
    let high = 0;
    for (let index = start; index < end; index++) {
      low = Math.min(low, points[index][0] || 0, points[index][2] || 0);
      high = Math.max(high, points[index][1] || 0, points[index][3] || 0);
    }
    context.moveTo(x + 0.5, height / 2 - high * height / 2);
    context.lineTo(x + 0.5, height / 2 - low * height / 2);
  }
  context.stroke();
  if (Number.isFinite(playhead)) {
    const x = Math.max(0, Math.min(1, playhead)) * width;
    context.strokeStyle = "#dc2626";
    context.lineWidth = 2;
    context.beginPath();
    context.moveTo(x, 0);
    context.lineTo(x, height);
    context.stroke();
  }
}

window.drawWaveform = drawWaveform;
