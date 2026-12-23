// The Back button of the detail pages. The browser's own history is no use here: an action on a
// page reloads it, so "one step back" would be the same page. Instead each tab keeps the trail of
// pages it went through, and going to a page already on the trail cuts the trail back to it.
(function () {
  var link = document.querySelector("a.back");
  var params = new URLSearchParams(location.search);
  params.delete("msg");
  params.delete("err");
  var query = params.toString();
  var here = location.pathname + (query ? "?" + query : "");
  var trail = [];
  try {
    trail = JSON.parse(sessionStorage.getItem("trail")) || [];
  } catch (e) { /* no storage: the link keeps its own href */ }
  var at = trail.findIndex(function (p) { return p.split("?")[0] === location.pathname; });
  if (at >= 0) trail = trail.slice(0, at);
  if (link && trail.length) link.href = trail[trail.length - 1];
  // a form or confirmation page is not somewhere to come back to
  if (!(link && link.hasAttribute("data-transient"))) trail.push(here);
  try {
    sessionStorage.setItem("trail", JSON.stringify(trail.slice(-30)));
  } catch (e) { /* see above */ }
})();
