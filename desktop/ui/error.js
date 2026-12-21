const q = new URLSearchParams(location.search);
document.getElementById("msg").textContent = q.get("msg") || "(no message)";
document.getElementById("log").textContent = q.get("log") || "(unknown)";
