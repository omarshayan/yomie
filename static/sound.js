// Shared playback — every clip in the app starts through Sound.play(audioElement).
//
// The audio output (Bluetooth headphones especially) goes to sleep after a few
// seconds of silence and takes ~a second to wake, so the first second of a clip
// played "cold" was lost — while a second click, with the output already awake,
// played fine. So:
//
//   cold  — nothing has played recently: start an inaudible hum (−80 dBFS noise
//           through Web Audio) to wake the output, and start the clip LEAD_MS later.
//   warm  — the hum keeps the output awake for TAIL_MS after the last clip ends,
//           so word-after-word clicking stays instant with no added delay.
(function () {
  const LEAD_MS = 600;
  const TAIL_MS = 30000;
  let ctx = null, hum = null, stopTimer = null;

  function context() {
    const C = window.AudioContext || window.webkitAudioContext;
    if (!C) return null;
    if (!ctx) ctx = new C();
    if (ctx.state === 'suspended') ctx.resume().catch(() => {});
    return ctx;
  }

  function startHum() {
    if (hum) return;
    const c = context();
    if (!c) return;
    const buf = c.createBuffer(1, c.sampleRate, c.sampleRate);
    const d = buf.getChannelData(0);
    // Tiny noise rather than zeros: some outputs treat digital silence as idle.
    for (let i = 0; i < d.length; i++) d[i] = (Math.random() * 2 - 1) * 1e-4;
    const src = c.createBufferSource();
    src.buffer = buf;
    src.loop = true;
    src.connect(c.destination);
    src.start();
    hum = src;
  }

  function stopHumLater() {
    clearTimeout(stopTimer);
    stopTimer = setTimeout(() => {
      if (hum) { try { hum.stop(); } catch (e) {} hum = null; }
    }, TAIL_MS);
  }

  function play(audio) {
    const cold = !hum;
    startHum();
    clearTimeout(stopTimer);
    audio.addEventListener('ended', stopHumLater, { once: true });
    audio.addEventListener('pause', stopHumLater, { once: true });
    const go = () => audio.play().catch(() => {});
    if (cold) setTimeout(go, LEAD_MS); else go();
    return audio;
  }

  window.Sound = { play };
})();
