/* ============================================================
   FEAMS – shared UI helpers (no backend / business logic here)

   1. Toast messages        UI.toast("Saved", "success")
                            (browser alert() pop-ups are shown as toasts too)
   2. Mobile menu           button injected into the top bar
   3. Table search + paging add  data-table-tools  to a .table-container
                            optional: data-page-size="10"
   4. Small accessibility fixes (skip link, th scope)
   ============================================================ */

(function () {
  "use strict";

  const ICON_MENU =
    '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<line x1="3" y1="6" x2="21" y2="6"/><line x1="3" y1="12" x2="21" y2="12"/>' +
    '<line x1="3" y1="18" x2="21" y2="18"/></svg>';

  const ICON_SEARCH =
    '<svg viewBox="0 0 24 24" aria-hidden="true">' +
    '<circle cx="11" cy="11" r="8"/><line x1="21" y1="21" x2="16.65" y2="16.65"/></svg>';

  /* ---------------------------------------------------------
     1. TOASTS
  --------------------------------------------------------- */

  let toastStack = null;

  function getToastStack() {
    if (toastStack && document.body.contains(toastStack)) return toastStack;

    toastStack = document.createElement("div");
    toastStack.className = "toast-stack";
    toastStack.setAttribute("aria-live", "polite");
    document.body.appendChild(toastStack);
    return toastStack;
  }

  function toast(message, type, duration) {
    type = type || "info";
    const ms = duration == null ? (type === "error" ? 8000 : 5000) : duration;

    const el = document.createElement("div");
    el.className = "toast toast-" + type;
    el.setAttribute("role", type === "error" ? "alert" : "status");

    const body = document.createElement("div");
    body.className = "toast-body";
    body.textContent = String(message == null ? "" : message);

    const close = document.createElement("button");
    close.type = "button";
    close.className = "toast-close";
    close.setAttribute("aria-label", "Dismiss message");
    close.innerHTML = "&times;";

    el.appendChild(body);
    el.appendChild(close);
    getToastStack().appendChild(el);

    let timer = null;

    function dismiss() {
      clearTimeout(timer);
      el.classList.add("is-leaving");
      setTimeout(function () { el.remove(); }, 260);
    }

    close.addEventListener("click", dismiss);
    if (ms > 0) timer = setTimeout(dismiss, ms);

    return dismiss;
  }

  /* Any remaining alert("...") in the app now shows as a toast. */
  function guessType(message) {
    const text = String(message).toLowerCase();

    if (/(success|successfully|created|registered|recorded|saved)/.test(text) &&
        !/(fail|error|unable|could not|not )/.test(text)) {
      return "success";
    }
    if (/(fail|error|unable|could not|cannot|invalid|server)/.test(text)) {
      return "error";
    }
    return "warning";
  }

  const nativeAlert = window.alert ? window.alert.bind(window) : null;

  window.alert = function (message) {
    if (!document.body) {
      if (nativeAlert) nativeAlert(message);
      return;
    }
    toast(message, guessType(message));
  };

  /* ---------------------------------------------------------
     2. MOBILE MENU
  --------------------------------------------------------- */

  function setupMobileMenu() {
    const sidebar = document.querySelector(".sidebar");
    const navbar = document.querySelector(".top-navbar");
    if (!sidebar || !navbar || navbar.querySelector(".menu-toggle")) return;

    sidebar.id = sidebar.id || "main-sidebar";

    const button = document.createElement("button");
    button.type = "button";
    button.className = "menu-toggle";
    button.setAttribute("aria-label", "Open menu");
    button.setAttribute("aria-controls", sidebar.id);
    button.setAttribute("aria-expanded", "false");
    button.innerHTML = ICON_MENU;
    navbar.insertBefore(button, navbar.firstChild);

    const overlay = document.createElement("div");
    overlay.className = "nav-overlay";
    document.body.appendChild(overlay);

    function setOpen(open) {
      document.body.classList.toggle("nav-open", open);
      button.setAttribute("aria-expanded", open ? "true" : "false");
      button.setAttribute("aria-label", open ? "Close menu" : "Open menu");
    }

    button.addEventListener("click", function () {
      setOpen(!document.body.classList.contains("nav-open"));
    });

    overlay.addEventListener("click", function () { setOpen(false); });

    sidebar.addEventListener("click", function (event) {
      if (event.target.closest("a")) setOpen(false);
    });

    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") setOpen(false);
    });

    window.matchMedia("(min-width: 901px)").addEventListener("change", function (e) {
      if (e.matches) setOpen(false);
    });
  }

  /* ---------------------------------------------------------
     3. TABLE SEARCH + PAGING
     Works on whatever rows the page puts into <tbody>, so the
     page's own loading code does not need to change.
  --------------------------------------------------------- */

  function setupTableTools(container) {
    const table = container.matches("table") ? container : container.querySelector("table");
    const tbody = table && table.tBodies[0];
    if (!tbody || container.dataset.toolsReady) return;
    container.dataset.toolsReady = "1";

    const pageSize = Math.max(1, parseInt(container.dataset.pageSize, 10) || 10);
    const columns = table.querySelectorAll("thead th").length || 1;

    let query = "";
    let page = 1;
    let applying = false;

    /* toolbar */
    const tools = document.createElement("div");
    tools.className = "table-tools";

    const searchWrap = document.createElement("div");
    searchWrap.className = "table-search";
    searchWrap.innerHTML = ICON_SEARCH;

    const input = document.createElement("input");
    input.type = "search";
    input.placeholder = container.dataset.searchPlaceholder || "Search this table...";
    input.setAttribute("aria-label", input.placeholder);
    searchWrap.appendChild(input);

    const pager = document.createElement("div");
    pager.className = "table-pager";
    pager.setAttribute("role", "navigation");
    pager.setAttribute("aria-label", "Table pages");

    tools.appendChild(searchWrap);
    tools.appendChild(pager);
    container.parentNode.insertBefore(tools, container);

    /* "no matches" row, kept outside the page's own rows */
    const emptyRow = document.createElement("tr");
    emptyRow.dataset.uiEmpty = "1";
    emptyRow.innerHTML =
      '<td colspan="' + columns + '" class="table-empty">No matching records found.</td>';

    function dataRows() {
      return Array.from(tbody.rows).filter(function (row) {
        if (row.dataset.uiEmpty) return false;
        /* placeholder rows ("Loading...", "No records") use one wide cell */
        return !(row.cells.length === 1 && row.cells[0].colSpan > 1);
      });
    }

    function pagerButton(label, onClick, options) {
      options = options || {};
      const b = document.createElement("button");
      b.type = "button";
      b.className = "pager-btn";
      b.textContent = label;
      if (options.label) b.setAttribute("aria-label", options.label);
      if (options.disabled) b.disabled = true;
      if (options.current) b.setAttribute("aria-current", "page");
      b.addEventListener("click", onClick);
      return b;
    }

    function pageNumbers(total, current) {
      const pages = [];
      for (let p = 1; p <= total; p++) {
        if (p === 1 || p === total || Math.abs(p - current) <= 1) pages.push(p);
        else if (pages[pages.length - 1] !== "…") pages.push("…");
      }
      return pages;
    }

    function render() {
      applying = true;

      const rows = dataRows();
      const q = query.trim().toLowerCase();
      const matches = rows.filter(function (row) {
        return !q || row.textContent.toLowerCase().indexOf(q) !== -1;
      });

      const totalPages = Math.max(1, Math.ceil(matches.length / pageSize));
      page = Math.min(page, totalPages);
      const start = (page - 1) * pageSize;
      const visible = new Set(matches.slice(start, start + pageSize));

      rows.forEach(function (row) {
        if (visible.has(row)) row.removeAttribute("data-ui-hidden");
        else row.setAttribute("data-ui-hidden", "");
      });

      if (rows.length && !matches.length) {
        if (!emptyRow.parentNode) tbody.appendChild(emptyRow);
      } else if (emptyRow.parentNode) {
        emptyRow.remove();
      }

      /* pager */
      pager.innerHTML = "";
      tools.hidden = rows.length === 0 && !q;

      if (matches.length) {
        const info = document.createElement("span");
        info.className = "pager-info";
        info.textContent =
          "Showing " + (start + 1) + "–" + Math.min(start + pageSize, matches.length) +
          " of " + matches.length;
        pager.appendChild(info);
      }

      if (totalPages > 1) {
        pager.appendChild(pagerButton("‹", function () { page--; render(); },
          { disabled: page === 1, label: "Previous page" }));

        pageNumbers(totalPages, page).forEach(function (p) {
          if (p === "…") {
            const dots = document.createElement("span");
            dots.textContent = "…";
            dots.setAttribute("aria-hidden", "true");
            pager.appendChild(dots);
          } else {
            pager.appendChild(pagerButton(String(p), function () { page = p; render(); },
              { current: p === page, label: "Page " + p }));
          }
        });

        pager.appendChild(pagerButton("›", function () { page++; render(); },
          { disabled: page === totalPages, label: "Next page" }));
      }

      applying = false;
      if (typeof observer !== "undefined") observer.takeRecords();
    }

    input.addEventListener("input", function () {
      query = input.value;
      page = 1;
      render();
    });

    /* re-apply whenever the page replaces the rows */
    const observer = new MutationObserver(function () {
      if (applying) return;
      page = 1;
      render();
    });
    observer.observe(tbody, { childList: true });

    render();
    observer.takeRecords();
  }

  /* ---------------------------------------------------------
     4. SMALL ACCESSIBILITY FIXES
  --------------------------------------------------------- */

  function setupAccessibility() {
    document.querySelectorAll("thead th").forEach(function (th) {
      if (!th.hasAttribute("scope")) th.setAttribute("scope", "col");
    });

    const main = document.querySelector("main.content-body");
    if (main && !document.querySelector(".skip-link")) {
      main.id = main.id || "main-content";
      main.setAttribute("tabindex", "-1");

      const skip = document.createElement("a");
      skip.className = "skip-link";
      skip.href = "#" + main.id;
      skip.textContent = "Skip to main content";
      document.body.insertBefore(skip, document.body.firstChild);
    }
  }

  /* ---------------------------------------------------------
     5. PROFILE MENU (top-right avatar: details, change password, log out)
  --------------------------------------------------------- */

  function setupProfileMenu() {
    const navbar = document.querySelector(".top-navbar");
    if (!navbar || navbar.querySelector(".profile-menu")) return;
    if (typeof getLoggedInUser !== "function") return;

    const user = getLoggedInUser();
    if (!user) return;

    const name = user.full_name || user.username || "Account";
    const initials = String(name)
      .split(/\s+/).filter(Boolean).slice(0, 2)
      .map(part => part[0].toUpperCase()).join("") || "U";

    function line(text, className) {
      if (!text) return null;
      const el = document.createElement("div");
      el.className = className;
      el.textContent = text;
      return el;
    }

    const wrap = document.createElement("div");
    wrap.className = "profile-menu";

    const button = document.createElement("button");
    button.type = "button";
    button.className = "profile-btn";
    button.setAttribute("aria-haspopup", "true");
    button.setAttribute("aria-expanded", "false");
    button.setAttribute("aria-label", "Account menu for " + name);
    button.textContent = initials;

    const menu = document.createElement("div");
    menu.className = "profile-dropdown";
    menu.setAttribute("role", "menu");

    const head = document.createElement("div");
    head.className = "profile-head";
    [
      line(name, "profile-name"),
      line(user.role === "ADMIN" ? "Administrator" : (user.designation || "Employee"), "profile-meta"),
      line(user.role === "ADMIN" ? user.username : [user.username, user.department].filter(Boolean).join(" · "), "profile-meta"),
      line(user.email, "profile-meta")
    ].forEach(el => el && head.appendChild(el));
    menu.appendChild(head);

    const change = document.createElement("a");
    change.href = "change-password.html";
    change.className = "profile-item";
    change.setAttribute("role", "menuitem");
    change.textContent = "Change password";
    menu.appendChild(change);

    const logout = document.createElement("a");
    logout.href = "#";
    logout.className = "profile-item profile-logout";
    logout.setAttribute("role", "menuitem");
    logout.textContent = "Log out";
    logout.addEventListener("click", function (event) {
      event.preventDefault();
      if (typeof logoutUser === "function") logoutUser();
    });
    menu.appendChild(logout);

    wrap.appendChild(button);
    wrap.appendChild(menu);

    /* keep the connection badge and the avatar together on the right */
    const right = document.createElement("div");
    right.className = "nav-right";
    Array.from(navbar.children).forEach(function (child) {
      if (child.tagName !== "H3" && !child.classList.contains("menu-toggle")) {
        right.appendChild(child);
      }
    });
    right.appendChild(wrap);
    navbar.appendChild(right);

    function setOpen(open) {
      wrap.classList.toggle("is-open", open);
      button.setAttribute("aria-expanded", open ? "true" : "false");
    }

    button.addEventListener("click", function (event) {
      event.stopPropagation();
      setOpen(!wrap.classList.contains("is-open"));
    });
    document.addEventListener("click", function (event) {
      if (!wrap.contains(event.target)) setOpen(false);
    });
    document.addEventListener("keydown", function (event) {
      if (event.key === "Escape") setOpen(false);
    });
  }

  /* --------------------------------------------------------- */

  function init() {
    setupMobileMenu();
    setupProfileMenu();
    setupAccessibility();
    document.querySelectorAll("[data-table-tools]").forEach(setupTableTools);
  }

  window.UI = { toast: toast, setupTableTools: setupTableTools };

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();