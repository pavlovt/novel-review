// Dashboard: count up "for 1 min 20 s" between updates, and say so when the updates stop.
(function () {
  let last = Date.now();
  const lost = document.getElementById("live-lost");
  document.body.addEventListener("htmx:sseMessage", () => { last = Date.now(); });
  function tick() {
    for (const el of document.querySelectorAll("[data-since]")) {
      const s = Math.max(0, Math.round((Date.now() - new Date(el.dataset.since)) / 1000));
      el.textContent = s < 60 ? `${s} s` : `${Math.floor(s / 60)} min ${s % 60} s`;
    }
    lost.hidden = Date.now() - last < 30000;
  }
  tick();
  setInterval(tick, 1000);
  document.body.addEventListener("htmx:sseMessage", tick);
})();
