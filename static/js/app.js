/* TRS Workflow – small progressive-enhancement helpers (no dependencies) */
(function () {
  "use strict";

  function getCsrf() {
    var meta = document.querySelector('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") : "";
  }

  // Make sure every POST form carries the CSRF token, even if a template forgot it.
  function injectCsrf(root) {
    var token = getCsrf();
    if (!token) return;
    var forms = (root || document).querySelectorAll('form[method="post"], form[method="POST"]');
    forms.forEach(function (form) {
      if (!form.querySelector('input[name="csrf_token"]')) {
        var input = document.createElement("input");
        input.type = "hidden";
        input.name = "csrf_token";
        input.value = token;
        form.appendChild(input);
      }
    });
  }

  function initSidebar() {
    var sidebar = document.getElementById("sidebar");
    var overlay = document.getElementById("sidebarOverlay");
    var btn = document.getElementById("menuBtn");
    if (!sidebar || !btn) return;

    function close() {
      sidebar.classList.remove("open");
      if (overlay) overlay.classList.remove("show");
    }

    btn.addEventListener("click", function () {
      var isOpen = sidebar.classList.toggle("open");
      if (overlay) overlay.classList.toggle("show", isOpen);
    });
    if (overlay) overlay.addEventListener("click", close);
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape") close();
    });
    // Close the drawer after navigating on small screens
    sidebar.querySelectorAll("a").forEach(function (a) {
      a.addEventListener("click", function () {
        if (window.matchMedia("(max-width: 960px)").matches) close();
      });
    });
  }

  // Confirm destructive actions: <form data-confirm="..."> or <button data-confirm="...">
  document.addEventListener("submit", function (e) {
    var form = e.target;
    if (!form || form.tagName !== "FORM") return;
    injectCsrf(document);
    var msg = form.getAttribute("data-confirm");
    if (!msg && e.submitter) msg = e.submitter.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) {
      e.preventDefault();
      return;
    }
    // Prevent accidental double submits on slow connections
    var buttons = form.querySelectorAll('button[type="submit"], button:not([type])');
    window.setTimeout(function () {
      buttons.forEach(function (b) {
        if (form.getAttribute("data-keep-enabled") === null) b.disabled = true;
      });
    }, 0);
  });

  // Buttons placed outside a form that need to submit one: <button data-submit="#formId">
  document.addEventListener("click", function (e) {
    var t = e.target.closest ? e.target.closest("[data-submit]") : null;
    if (!t) return;
    var target = document.querySelector(t.getAttribute("data-submit"));
    if (target) target.submit();
  });

  document.addEventListener("DOMContentLoaded", function () {
    injectCsrf(document);
    initSidebar();

    // Auto-hide success/info flashes after 7 seconds
    document.querySelectorAll(".flash-success, .flash-info").forEach(function (el) {
      window.setTimeout(function () {
        el.style.transition = "opacity .4s, transform .4s";
        el.style.opacity = "0";
        el.style.transform = "translateY(-6px)";
        window.setTimeout(function () { el.remove(); }, 420);
      }, 7000);
    });
  });
})();
