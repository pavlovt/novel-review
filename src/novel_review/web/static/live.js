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

// Dashboard: every update replaces the run panels, so what the user folded or opened is put back.
// The choice is also kept for the next visit. A run nobody touched keeps the state it was first shown in.
(function () {
  const KEY = "novel-review.run-folds";
  let chosen = {};
  try { chosen = JSON.parse(localStorage.getItem(KEY)) || {}; } catch (e) { /* no storage: this page only */ }
  const shown = { ...chosen };
  function restore() {
    for (const el of document.querySelectorAll("details.run-fold")) {
      if (el.dataset.run in shown) el.open = shown[el.dataset.run];
      else shown[el.dataset.run] = el.open;
    }
  }
  document.body.addEventListener("click", (event) => {   // the keyboard sends a click too
    const fold = event.target.closest("details.run-fold > summary")?.parentElement;
    if (!fold) return;
    const id = fold.dataset.run;
    shown[id] = chosen[id] = !fold.open;   // the click is handled before the fold changes
    // only the runs on the page are worth remembering
    const here = new Set([...document.querySelectorAll("details.run-fold")].map((el) => el.dataset.run));
    chosen = Object.fromEntries(Object.entries(chosen).filter(([run]) => here.has(run)));
    try { localStorage.setItem(KEY, JSON.stringify(chosen)); } catch (e) { /* as above */ }
  });
  restore();
  document.body.addEventListener("htmx:sseMessage", restore);
})();
