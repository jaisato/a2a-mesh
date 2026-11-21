(function () {
  "use strict";

  function connectTimeline() {
    var panel = document.getElementById("incident-panel");
    if (!panel) {
      return;
    }
    var sseUrl = panel.getAttribute("data-sse-url");
    var panelUrl = panel.getAttribute("data-panel-url");
    var terminal = panel.getAttribute("data-terminal") === "true";
    if (!sseUrl || !panelUrl || terminal || typeof window.EventSource === "undefined") {
      return;
    }
    var source = new window.EventSource(sseUrl);
    source.addEventListener("update", function () {
      if (typeof window.htmx !== "undefined") {
        window.htmx.ajax("GET", panelUrl, { target: "#incident-panel", swap: "innerHTML" });
      }
    });
    source.addEventListener("done", function () {
      source.close();
      if (typeof window.htmx !== "undefined") {
        window.htmx.ajax("GET", panelUrl, { target: "#incident-panel", swap: "innerHTML" });
      }
    });
    source.onerror = function () {
      source.close();
    };
  }

  document.addEventListener("DOMContentLoaded", connectTimeline);
})();
