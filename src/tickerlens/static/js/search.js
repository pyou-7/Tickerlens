/* Search combobox for Tickerlens (PRD §4.10).
 *
 * Attach with: <input data-search-combobox ...>
 * The script wraps each such input in a relative container, fetches ranked
 * suggestions from /api/search as the user types (150 ms debounce), and
 * provides full keyboard support: ArrowUp/ArrowDown to move, Enter to open,
 * Escape to dismiss. Selecting a row navigates to /company/{ticker}.
 */
(function () {
  "use strict";

  var DEBOUNCE_MS = 150;

  function escapeHtml(s) {
    return String(s).replace(/[&<>"']/g, function (c) {
      return {
        "&": "&amp;",
        "<": "&lt;",
        ">": "&gt;",
        '"': "&quot;",
        "'": "&#39;",
      }[c];
    });
  }

  function highlight(text, query) {
    var idx = text.toLowerCase().indexOf(query.toLowerCase());
    if (idx < 0 || !query) return escapeHtml(text);
    var before = escapeHtml(text.slice(0, idx));
    var match = escapeHtml(text.slice(idx, idx + query.length));
    var after = escapeHtml(text.slice(idx + query.length));
    return before + '<mark class="bg-stone-200/80 dark:bg-white/[0.14] text-inherit rounded px-0.5 font-semibold">' + match + "</mark>" + after;
  }

  function initSearchCombobox(input) {
    if (input.dataset.comboboxInit) return;
    input.dataset.comboboxInit = "1";
    input.setAttribute("autocomplete", "off");
    input.setAttribute("role", "combobox");
    input.setAttribute("aria-expanded", "false");
    input.setAttribute("aria-autocomplete", "list");

    var wrap = document.createElement("div");
    wrap.className = "relative flex-1 w-full min-w-0";
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);

    var dropdown = document.createElement("div");
    dropdown.className =
      "absolute z-50 mt-2 w-full max-h-72 overflow-auto rounded-2xl " +
      "bg-white dark:bg-[#1E1E1C] border border-stone-200/90 dark:border-white/[0.1] shadow-xl divide-y divide-stone-100 dark:divide-white/[0.06]";
    dropdown.setAttribute("role", "listbox");
    dropdown.hidden = true;
    wrap.appendChild(dropdown);

    var results = [];
    var activeIndex = -1;
    var debounceTimer = null;
    var lastQuery = null;

    function close() {
      dropdown.hidden = true;
      input.setAttribute("aria-expanded", "false");
      activeIndex = -1;
    }

    function openTo(ticker) {
      if (window.triggerHaptic) window.triggerHaptic('medium');
      window.location = "/company/" + encodeURIComponent(ticker);
    }

    function setActive(i) {
      if (i !== activeIndex && window.triggerHaptic) window.triggerHaptic('light');
      activeIndex = i;
      var rows = dropdown.querySelectorAll("[role=option]");
      rows.forEach(function (row, j) {
        if (j === i) {
          row.classList.add("bg-stone-100", "dark:bg-white/[0.08]");
          row.setAttribute("aria-selected", "true");
          row.scrollIntoView({ block: "nearest" });
        } else {
          row.classList.remove("bg-stone-100", "dark:bg-white/[0.08]");
          row.setAttribute("aria-selected", "false");
        }
      });
    }

    function render(query) {
      dropdown.innerHTML = "";
      if (!results.length) {
        var empty = document.createElement("div");
        empty.className = "px-4 py-3 text-xs text-stone-500 dark:text-stone-400 text-center";
        empty.textContent = "No companies found for '" + query + "'";
        dropdown.appendChild(empty);
      } else {
        results.forEach(function (r, i) {
          var row = document.createElement("div");
          row.setAttribute("role", "option");
          row.setAttribute("aria-selected", "false");
          row.className =
            "px-4 py-2.5 cursor-pointer text-sm flex items-center justify-between gap-3 " +
            "hover:bg-stone-50 dark:hover:bg-white/[0.05] transition-colors";
          var tickerEl = highlight(r.ticker, query);
          var nameEl = highlight(r.name, query);
          var safeTicker = escapeHtml(r.ticker);
          var mono = escapeHtml(r.ticker.slice(0, 2));
          row.innerHTML =
            '<div class="flex items-center gap-2.5 min-w-0">' +
            '<span class="relative w-6 h-6 rounded-md bg-white dark:bg-[#252522] border border-stone-200/70 dark:border-white/[0.1] flex items-center justify-center overflow-hidden shrink-0">' +
            '<img src="https://financialmodelingprep.com/image-stock/' + encodeURIComponent(r.ticker) + '.png" alt="" loading="lazy" class="w-4 h-4 object-contain" onerror="this.style.display=\'none\';this.nextElementSibling.style.display=\'flex\';" />' +
            '<span style="display:none" class="w-full h-full bg-stone-100 dark:bg-white/[0.07] text-[#181817] dark:text-[#F4F3EE] font-mono text-[9px] font-semibold items-center justify-center">' + mono + '</span>' +
            '</span>' +
            '<span class="font-semibold font-mono text-xs text-[#181817] dark:text-[#F4F3EE] shrink-0 w-12">' +
            tickerEl +
            '</span><span class="text-stone-600 dark:text-stone-300 text-xs truncate">' +
            nameEl +
            '</span></div>' +
            '<span class="text-[11px] text-stone-400 dark:text-stone-500 shrink-0">↵</span>';
          // mousedown fires before input blur, so selection wins over dismiss
          row.addEventListener("mousedown", function (e) {
            e.preventDefault();
            openTo(r.ticker);
          });
          row.addEventListener("mousemove", function () {
            setActive(i);
          });
          dropdown.appendChild(row);
        });
      }
      dropdown.hidden = false;
      input.setAttribute("aria-expanded", "true");
      setActive(results.length ? 0 : -1);
    }

    function search(query) {
      if (query === lastQuery) return;
      lastQuery = query;
      if (!query) {
        close();
        return;
      }
      fetch("/api/search?q=" + encodeURIComponent(query))
        .then(function (resp) {
          return resp.json();
        })
        .then(function (data) {
          if (input.value.trim() !== query) return; // stale response
          results = data.results || [];
          render(query);
        })
        .catch(function () {
          close();
        });
    }

    input.addEventListener("input", function () {
      clearTimeout(debounceTimer);
      var query = input.value.trim();
      debounceTimer = setTimeout(function () {
        search(query);
      }, DEBOUNCE_MS);
    });

    input.addEventListener("focus", function () {
      var query = input.value.trim();
      if (query) search(query);
    });

    input.addEventListener("keydown", function (e) {
      if (dropdown.hidden) return;
      if (e.key === "ArrowDown") {
        e.preventDefault();
        setActive(results.length ? (activeIndex + 1) % results.length : -1);
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        setActive(
          results.length
            ? (activeIndex - 1 + results.length) % results.length
            : -1
        );
      } else if (e.key === "Enter") {
        e.preventDefault();
        var pick =
          results[activeIndex] || results[0] || null;
        if (pick) {
          openTo(pick.ticker);
        } else {
          // No suggestions: fall back to the raw text (friendly 404 if unknown).
          var raw = input.value.trim();
          if (raw) openTo(raw.toUpperCase());
        }
      } else if (e.key === "Escape") {
        e.preventDefault();
        close();
      }
    });

    input.addEventListener("blur", function () {
      // Delay so a mousedown on a row still registers first.
      setTimeout(close, 120);
    });

    document.addEventListener("click", function (e) {
      if (!wrap.contains(e.target)) close();
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    document
      .querySelectorAll("input[data-search-combobox]")
      .forEach(initSearchCombobox);
  });

  // Cmd+K / Ctrl+K focuses the search box (PRD §4.10). Prefer the header
  // (persistent) box; fall back to the home-page input. Skips inputs that
  // are hidden (e.g. the header box on small screens).
  document.addEventListener("keydown", function (e) {
    if (!(e.metaKey || e.ctrlKey) || e.key.toLowerCase() !== "k") return;
    var boxes = Array.prototype.filter.call(
      document.querySelectorAll("input[data-search-combobox]"),
      function (el) {
        return el.offsetParent !== null;
      }
    );
    if (!boxes.length) return;
    e.preventDefault();
    var target = boxes[0];
    boxes.forEach(function (el) {
      if (el.closest("nav")) target = el;
    });
    target.focus();
    target.select();
  });
})();
