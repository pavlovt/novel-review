(function () {
  "use strict";

  function initBatchPicker(container) {
    var select = container.querySelector("select");
    if (!select || container.dataset.batchPickerReady === "1") {
      return;
    }
    container.dataset.batchPickerReady = "1";

    var options = Array.prototype.map.call(select.options, function (opt) {
      return { value: opt.value, label: opt.textContent || "", full: opt.title || opt.textContent || "" };
    });

    select.classList.add("batch-picker-native");
    select.setAttribute("tabindex", "-1");
    select.setAttribute("aria-hidden", "true");

    var trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "batch-picker-trigger secondary outline";
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");

    var triggerLabel = document.createElement("span");
    triggerLabel.className = "batch-picker-trigger-label";
    var triggerCaret = document.createElement("span");
    triggerCaret.className = "batch-picker-caret";
    triggerCaret.setAttribute("aria-hidden", "true");
    triggerCaret.textContent = "\u25be";
    trigger.appendChild(triggerLabel);
    trigger.appendChild(triggerCaret);

    var menu = document.createElement("div");
    menu.className = "batch-picker-menu";
    menu.hidden = true;

    var search = document.createElement("input");
    search.type = "search";
    search.className = "batch-picker-search";
    search.placeholder = "Search runs...";
    search.autocomplete = "off";
    search.setAttribute("aria-label", "Search runs");

    var list = document.createElement("div");
    list.className = "batch-picker-list";
    list.setAttribute("role", "listbox");

    var empty = document.createElement("div");
    empty.className = "batch-picker-empty";
    empty.textContent = "No matching runs";
    empty.hidden = true;

    menu.appendChild(search);
    menu.appendChild(list);
    menu.appendChild(empty);

    container.appendChild(trigger);
    container.appendChild(menu);

    var filtered = [];
    var activeIndex = -1;

    function syncTriggerLabel() {
      var found = options.find(function (o) {
        return o.value === select.value;
      });
      var shown = found || options[0];
      triggerLabel.textContent = shown ? shown.label : "";
      trigger.title = shown ? shown.full : "";
    }

    function setActive(index) {
      activeIndex = index;
      var buttons = list.querySelectorAll(".batch-picker-option");
      Array.prototype.forEach.call(buttons, function (btn, idx) {
        var active = idx === activeIndex;
        btn.classList.toggle("is-active", active);
        if (active) {
          btn.scrollIntoView({ block: "nearest" });
        }
      });
    }

    function selectOption(value) {
      select.value = value;
      syncTriggerLabel();
      select.dispatchEvent(new Event("change", { bubbles: true }));
      closeMenu(true);
    }

    function renderOptions() {
      var query = search.value.trim().toLowerCase();
      filtered = options.filter(function (o) {
        return !query || o.full.toLowerCase().indexOf(query) !== -1;
      });
      list.innerHTML = "";
      if (filtered.length === 0) {
        empty.hidden = false;
        activeIndex = -1;
        return;
      }
      empty.hidden = true;

      var defaultActive = 0;
      filtered.forEach(function (opt, idx) {
        var btn = document.createElement("button");
        btn.type = "button";
        btn.className = "batch-picker-option";
        btn.setAttribute("role", "option");
        var isSelected = opt.value === select.value;
        btn.setAttribute("aria-selected", isSelected ? "true" : "false");
        if (isSelected) {
          btn.classList.add("is-selected");
          if (!query) {
            defaultActive = idx;
          }
        }
        btn.textContent = opt.label;
        btn.title = opt.full;
        btn.addEventListener("mouseenter", function () {
          setActive(idx);
        });
        btn.addEventListener("click", function () {
          selectOption(opt.value);
        });
        list.appendChild(btn);
      });
      setActive(defaultActive);
    }

    function openMenu() {
      menu.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      search.value = "";
      renderOptions();
      search.focus();
    }

    function closeMenu(focusTrigger) {
      if (menu.hidden) {
        return;
      }
      menu.hidden = true;
      trigger.setAttribute("aria-expanded", "false");
      if (focusTrigger) {
        trigger.focus();
      }
    }

    trigger.addEventListener("click", function () {
      if (menu.hidden) {
        openMenu();
      } else {
        closeMenu(true);
      }
    });

    trigger.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        ev.preventDefault();
        openMenu();
      }
    });

    search.addEventListener("input", renderOptions);

    search.addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        if (filtered.length > 0) {
          setActive((activeIndex + 1) % filtered.length);
        }
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        if (filtered.length > 0) {
          setActive((activeIndex - 1 + filtered.length) % filtered.length);
        }
      } else if (ev.key === "Enter") {
        ev.preventDefault();
        if (activeIndex >= 0 && activeIndex < filtered.length) {
          selectOption(filtered[activeIndex].value);
        }
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        closeMenu(true);
      }
    });

    document.addEventListener("click", function (ev) {
      if (!container.contains(ev.target)) {
        closeMenu(false);
      }
    });

    syncTriggerLabel();
  }

  function initAll() {
    var nodes = document.querySelectorAll("[data-batch-picker]");
    Array.prototype.forEach.call(nodes, initBatchPicker);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }
})();
