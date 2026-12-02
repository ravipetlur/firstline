/* Apply the saved theme before first paint (loaded synchronously in <head>; CSP forbids
   inline scripts). No saved choice: the CSS follows the OS setting. */
(function () {
  "use strict";
  try {
    var saved = window.localStorage.getItem("fl-theme");
    if (saved === "light" || saved === "dark") {
      document.documentElement.setAttribute("data-theme", saved);
    }
  } catch (err) {
    /* storage blocked: follow the OS */
  }
})();
