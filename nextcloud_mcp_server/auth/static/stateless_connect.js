// Polls the stateless OAuth facade (ADR-045) until the user has granted
// access in Nextcloud, then follows the redirect back to the MCP client.
// Served from /oauth/static so the page needs no inline script (CSP).
(function () {
  "use strict";

  var INTERVAL_MS = 2000;
  var handle = document.getElementById("poll-handle").dataset.handle;
  var status = document.getElementById("status");
  var connect = document.getElementById("connect");
  var stopped = false;

  function show(text, isError) {
    status.textContent = text;
    status.className = isError ? "error" : "";
  }

  function poll() {
    if (stopped) {
      return;
    }
    var body = new URLSearchParams();
    body.set("s", handle);
    fetch("/oauth/lf2/poll", {
      method: "POST",
      headers: { "Content-Type": "application/x-www-form-urlencoded" },
      body: body,
      credentials: "omit",
      cache: "no-store",
    })
      .then(function (response) {
        return response.json().then(function (data) {
          return { status: response.status, data: data };
        });
      })
      .then(function (result) {
        var data = result.data || {};
        if (data.redirect) {
          stopped = true;
          show("Connected. Returning to your application…", false);
          window.location.replace(data.redirect);
          return;
        }
        if (data.pending || result.status === 429 || result.status >= 500) {
          setTimeout(poll, INTERVAL_MS);
          return;
        }
        stopped = true;
        show(
          data.error_description ||
            "The connection could not be completed. Please start again from your application.",
          true
        );
      })
      .catch(function () {
        // Network hiccup: keep trying, the flow stays valid for 20 minutes.
        setTimeout(poll, INTERVAL_MS);
      });
  }

  connect.addEventListener("click", function () {
    show("Waiting for you to grant access in Nextcloud…", false);
  });

  poll();
})();
