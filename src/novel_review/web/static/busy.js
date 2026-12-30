// A button that sends a form may take the server half a minute (starting a run does). Until the next
// page arrives the button spins, a note says what is going on, and further clicks send nothing.
(function () {
  var busy = false, timer = null, note = null, button = null;

  function reset() {
    busy = false;
    clearTimeout(timer);
    if (note) note.remove();
    if (button) button.removeAttribute("aria-busy");
    note = button = null;
  }

  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    // the attribute, not form.method: a field named "method" would hide the property
    if (ev.defaultPrevented || (form.getAttribute("method") || "").toLowerCase() !== "post") return;
    if (busy) {
      ev.preventDefault();
      return;
    }
    busy = true;
    // not "disabled": a disabled button's own name and value would be left out of what is sent
    button = ev.submitter;
    if (button) button.setAttribute("aria-busy", "true");
    var text = form.getAttribute("data-busy") || "Working, please wait…";
    // a moment's delay, so that a quick action does not flash it. It is outside the part of the
    // dashboard that redraws itself, so a redraw leaves it in place.
    timer = setTimeout(function () {
      note = document.createElement("div");
      note.className = "busy-note";
      note.setAttribute("role", "status");
      note.setAttribute("aria-busy", "true");
      note.textContent = text;
      document.body.appendChild(note);
    }, 300);
  });

  // coming back with the Back button can restore the page as it was left, spinner and all
  window.addEventListener("pageshow", function (ev) {
    if (ev.persisted) reset();
  });
})();
