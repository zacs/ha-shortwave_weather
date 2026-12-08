// Small progressive enhancements: refreshing images and live signal values.
(function () {
  "use strict";
  document.querySelectorAll("img[data-refresh]").forEach(function (img) {
    var every = parseFloat(img.getAttribute("data-refresh")) * 1000;
    var base = img.getAttribute("src");
    setInterval(function () {
      if (document.hidden) return;
      img.src = base + (base.indexOf("?") < 0 ? "?" : "&") + "t=" + Date.now();
    }, every);
  });

  if (!document.querySelector("[data-live-status]")) return;

  function set(id, text) {
    var el = document.getElementById(id);
    if (el && text !== undefined && text !== null) el.textContent = text;
  }
  function fmt(x) { return (x === null || x === undefined) ? "—" : Number(x).toFixed(1); }

  function tick() {
    if (document.hidden) return;
    fetch("/api/status", { credentials: "same-origin", cache: "no-store" })
      .then(function (r) { return r.json(); })
      .then(function (s) {
        set("radio-state", s.radio.state);
        set("radio-detail", s.radio.detail);
        (s.radio.channels || []).forEach(function (c) {
          set("snr-" + c.id, fmt(c.snr_db));
          set("level-" + c.id, fmt(c.level_db));
          set("act-" + c.id, c.activity);
          var m = document.getElementById("meter-" + c.id);
          if (m && c.snr_db !== null && c.snr_db !== undefined) m.value = Math.max(0, Math.min(40, c.snr_db));
        });
      })
      .catch(function () { /* next tick */ });
  }
  setInterval(tick, 1000);
})();
