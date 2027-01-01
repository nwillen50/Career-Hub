// Says so when a button's request was refused or never arrived (CH-254). Bundled, no network. Without
// this, a change made after the session ended looked saved. What you typed stays in its field.
(function () {
  "use strict";
  var bar = document.getElementById("problem");
  if (!bar) { return; }

  function say(text) {
    bar.textContent = "";  // so that the same message is read out again
    window.setTimeout(function () { bar.textContent = "Not saved. " + text; }, 50);
  }
  document.addEventListener("htmx:responseError", function (event) {
    if (event.detail.xhr.status === 403) {
      say("Career Hub was restarted or this session ended. Open it again with the link in your terminal. Then copy what you typed, reload this page, and make the change again.");
    } else {
      say("Something went wrong. Reload the page and try again.");
    }
  });
  document.addEventListener("htmx:sendError", function () {
    say("Career Hub isn't running. Start it again with hub web in your terminal, open its link, then make the change again.");
  });
  // A refused row comes back with its reason under the box at fault, which may be out of sight in a
  // wide table. Going to that box also scrolls to it (CH-362).
  document.addEventListener("htmx:afterSettle", function (event) {
    var wrong = event.target.querySelector && event.target.querySelector('[aria-invalid="true"]');
    if (wrong) { wrong.focus(); }
  });
  document.addEventListener("htmx:afterOnLoad", function (event) {
    if (event.detail.xhr.status < 400) { bar.textContent = ""; }  // a later change worked
  });
})();
