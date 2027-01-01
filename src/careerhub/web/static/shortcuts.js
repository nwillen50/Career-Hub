// Keyboard shortcuts for job cards (CH-239): j and k move, i, x and a react to the card you are on.
// Bundled, no network. Off while you type in a field, and the page's button turns them off for good
// (kept in this browser), because single keys can clash with a screen reader or voice control.
(function () {
  "use strict";
  var KEY = "careerhub-shortcuts-off";
  var help = document.getElementById("shortcuts");
  if (!help) { return; }
  var button = help.querySelector("button");
  var keys = help.querySelector("[data-keys]");

  function isOff() {
    try { return window.localStorage.getItem(KEY) === "1"; } catch (error) { return false; }
  }
  function show() {
    keys.hidden = isOff();
    button.textContent = isOff() ? "Turn keyboard shortcuts on" : "Turn keyboard shortcuts off";
  }
  button.addEventListener("click", function () {
    try {
      if (isOff()) { window.localStorage.removeItem(KEY); } else { window.localStorage.setItem(KEY, "1"); }
    } catch (error) { /* storage is blocked: the shortcuts stay on */ }
    show();
  });
  help.hidden = false;
  show();

  function cards() { return Array.prototype.slice.call(document.querySelectorAll("article.job")); }
  function currentIndex(list) {
    var card = document.activeElement && document.activeElement.closest("article.job");
    if (card) { return list.indexOf(card); }
    return list.length === 1 ? 0 : -1;  // Job detail has one card, so no need to move to it first
  }
  function focusCard(card) {
    if (!card) { return; }
    card.setAttribute("tabindex", "-1");
    card.focus();
    card.scrollIntoView({ block: "nearest" });
  }

  var reactedAt = -1;  // the card just reacted to is replaced by a note; focus stays at its place
  document.addEventListener("click", function (event) {
    var pressed = event.target.closest("article.job form[hx-post] button");
    if (pressed) { reactedAt = cards().indexOf(pressed.closest("article.job")); }
  });
  document.addEventListener("htmx:afterSettle", function () {
    // Only when the focus was lost with the old card: with a slow reply you may have moved on.
    var lost = !document.activeElement || document.activeElement === document.body;
    if (reactedAt >= 0 && lost) { focusCard(cards()[reactedAt]); }
    reactedAt = -1;
  });

  document.addEventListener("keydown", function (event) {
    if (isOff() || event.ctrlKey || event.metaKey || event.altKey || event.defaultPrevented) { return; }
    if (event.target.closest("input, textarea, select, [contenteditable]")) { return; }
    var list = cards();
    var at = currentIndex(list);
    if (event.key === "j") {
      focusCard(list[Math.min(at + 1, list.length - 1)]);
    } else if (event.key === "k") {
      focusCard(list[Math.max(at - 1, 0)]);
    } else if (event.key === "x" && at >= 0) {
      var why = list[at].querySelector("details.why");
      if (!why) { return; }
      why.open = true;  // a reason is one more key: Enter for the first, Tab for the next
      why.querySelector("button").focus();
    } else if ((event.key === "i" || event.key === "a") && at >= 0) {
      var value = event.key === "i" ? "interested" : "applied";
      var react = list[at].querySelector('form.reactions button[value="' + value + '"]');
      if (!react) { return; }
      react.click();
    } else {
      return;
    }
    event.preventDefault();
  });
})();
