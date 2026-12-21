(function () {
  "use strict";

  function initRunForm(form) {
    if (form.dataset.runFormReady === "1") {
      return;
    }
    form.dataset.runFormReady = "1";

    var dataEl = document.getElementById("run-config-data");
    if (!dataEl) {
      return;
    }
    var runConfig;
    try {
      runConfig = JSON.parse(dataEl.textContent || "{}");
    } catch (_err) {
      return;
    }

    var langSelect = form.querySelector("#run-lang");
    var langError = form.querySelector("[data-lang-error]");
    var ruNote = form.querySelector("[data-ru-note]");
    var runBody = form.querySelector("[data-run-body]");
    var catPicker = form.querySelector("[data-cat-picker]");
    var catSelect = form.querySelector("[data-cat-native]");
    var quotasWrap = form.querySelector("[data-run-quotas]");
    var quotaList = form.querySelector("[data-run-quota-list]");
    var sitesBox = form.querySelector("[data-run-sites]");
    var submitBtn = form.querySelector("[data-run-submit]");

    if (!langSelect || !catPicker || !catSelect || !quotasWrap || !quotaList || !sitesBox) {
      return;
    }

    var currentCategories = [];
    // Ordered Map: category name -> string quota value
    var selected = new Map();

    // Hide native multi-select; keep it as the single form control submitting name="cat"
    catSelect.classList.add("cat-picker-native");
    catSelect.setAttribute("tabindex", "-1");
    catSelect.setAttribute("aria-hidden", "true");

    var trigger = document.createElement("button");
    trigger.type = "button";
    trigger.className = "cat-picker-trigger secondary outline";
    trigger.setAttribute("aria-haspopup", "listbox");
    trigger.setAttribute("aria-expanded", "false");

    var triggerLabel = document.createElement("span");
    triggerLabel.className = "cat-picker-trigger-label";
    var triggerCaret = document.createElement("span");
    triggerCaret.className = "cat-picker-caret";
    triggerCaret.setAttribute("aria-hidden", "true");
    triggerCaret.textContent = "\u25be";
    trigger.appendChild(triggerLabel);
    trigger.appendChild(triggerCaret);

    var menu = document.createElement("div");
    menu.className = "cat-picker-menu";
    menu.hidden = true;

    var search = document.createElement("input");
    search.type = "search";
    search.className = "cat-picker-search";
    search.placeholder = "Filter categories...";
    search.autocomplete = "off";
    search.setAttribute("aria-label", "Filter categories");

    var toolbar = document.createElement("div");
    toolbar.className = "cat-picker-toolbar";
    var countLabel = document.createElement("span");
    countLabel.className = "cat-picker-count";
    var clearBtn = document.createElement("button");
    clearBtn.type = "button";
    clearBtn.className = "cat-picker-clear outline secondary";
    clearBtn.textContent = "Clear";
    clearBtn.hidden = true;
    toolbar.appendChild(countLabel);
    toolbar.appendChild(clearBtn);

    var list = document.createElement("div");
    list.className = "cat-picker-list";
    list.setAttribute("role", "listbox");
    list.setAttribute("aria-multiselectable", "true");

    var empty = document.createElement("div");
    empty.className = "cat-picker-empty";
    empty.textContent = "No matching categories";
    empty.hidden = true;

    menu.appendChild(search);
    menu.appendChild(toolbar);
    menu.appendChild(list);
    menu.appendChild(empty);

    catPicker.appendChild(trigger);
    catPicker.appendChild(menu);

    function defaultQuotaFor(name) {
      for (var i = 0; i < currentCategories.length; i++) {
        if (currentCategories[i].name === name) {
          return String(currentCategories[i].default);
        }
      }
      return "1";
    }

    function syncNativeSelect() {
      Array.prototype.forEach.call(catSelect.options, function (opt) {
        opt.selected = selected.has(opt.value);
      });
    }

    function syncTriggerAndToolbar() {
      var names = Array.from(selected.keys());
      var count = names.length;
      if (count === 0) {
        triggerLabel.textContent = "Select categories...";
      } else if (count <= 3) {
        triggerLabel.textContent = names.join(", ");
      } else {
        triggerLabel.textContent = count + " categories selected (" + names.slice(0, 2).join(", ") + ", ...)";
      }
      countLabel.textContent = count + " selected";
      clearBtn.hidden = count === 0;
    }

    function renderQuotas() {
      quotaList.innerHTML = "";
      if (selected.size === 0) {
        quotasWrap.hidden = true;
        return;
      }
      quotasWrap.hidden = false;
      selected.forEach(function (val, name) {
        var row = document.createElement("div");
        row.className = "run-quota-row";

        var label = document.createElement("label");
        label.className = "run-quota-label";
        var inputId = "n_" + name;
        label.setAttribute("for", inputId);
        label.textContent = name;

        var input = document.createElement("input");
        input.type = "number";
        input.id = inputId;
        input.name = "n_" + name;
        input.min = "1";
        input.required = true;
        input.value = val;
        input.className = "run-quota-input";
        input.addEventListener("input", function () {
          selected.set(name, input.value);
        });

        var removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "run-quota-remove secondary outline";
        removeBtn.setAttribute("aria-label", "Remove " + name);
        removeBtn.textContent = "\u00d7";
        removeBtn.addEventListener("click", function () {
          toggleCategory(name, false);
        });

        row.appendChild(label);
        row.appendChild(input);
        row.appendChild(removeBtn);
        quotaList.appendChild(row);
      });
    }

    function renderCategoryList() {
      var query = search.value.trim().toLowerCase();
      var filtered = currentCategories.filter(function (cat) {
        return !query || cat.name.toLowerCase().indexOf(query) !== -1;
      });
      list.innerHTML = "";
      if (filtered.length === 0) {
        empty.hidden = false;
        return;
      }
      empty.hidden = true;
      filtered.forEach(function (cat) {
        var label = document.createElement("label");
        label.className = "cat-picker-option";
        var isChecked = selected.has(cat.name);
        label.setAttribute("role", "option");
        label.setAttribute("aria-selected", isChecked ? "true" : "false");
        if (isChecked) {
          label.classList.add("is-selected");
        }

        // No name attribute on dropdown checkboxes; native <select name="cat"> submits values.
        var cb = document.createElement("input");
        cb.type = "checkbox";
        cb.checked = isChecked;
        cb.addEventListener("change", function () {
          toggleCategory(cat.name, cb.checked);
        });

        var text = document.createElement("span");
        text.className = "cat-picker-option-label";
        text.textContent = cat.name;

        label.appendChild(cb);
        label.appendChild(text);
        list.appendChild(label);
      });
    }

    function toggleCategory(name, checked) {
      if (checked) {
        if (!selected.has(name)) {
          selected.set(name, defaultQuotaFor(name));
        }
      } else {
        selected.delete(name);
      }
      syncNativeSelect();
      syncTriggerAndToolbar();
      renderCategoryList();
      renderQuotas();
    }

    function openMenu() {
      menu.hidden = false;
      trigger.setAttribute("aria-expanded", "true");
      search.value = "";
      renderCategoryList();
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

    function renderSites(sites) {
      sitesBox.innerHTML = "";
      if (!sites || sites.length === 0) {
        var note = document.createElement("p");
        note.className = "run-sites-empty";
        note.textContent = "No sites configured.";
        sitesBox.appendChild(note);
        return;
      }
      sites.forEach(function (site) {
        var label = document.createElement("label");
        label.className = "run-site-option";
        var cb = document.createElement("input");
        cb.type = "checkbox";
        cb.name = "site";
        cb.value = site;
        label.appendChild(cb);
        label.appendChild(document.createTextNode(" " + site));
        sitesBox.appendChild(label);
      });
    }

    function rebuildNativeOptions(categories) {
      catSelect.innerHTML = "";
      categories.forEach(function (cat) {
        var opt = document.createElement("option");
        opt.value = cat.name;
        opt.textContent = cat.name;
        opt.setAttribute("data-default-quota", String(cat.default));
        catSelect.appendChild(opt);
      });
    }

    function applyLanguage(code) {
      var info = runConfig[code] || runConfig.en || { categories: [], sites: [], error: "" };
      selected.clear();
      closeMenu(false);
      search.value = "";

      var hasError = Boolean(info.error);
      if (langError) {
        langError.textContent = info.error || "";
        langError.hidden = !hasError;
      }
      if (ruNote) {
        ruNote.hidden = code !== "ru" || hasError;
      }
      if (runBody) {
        runBody.hidden = hasError;
      }
      if (submitBtn) {
        submitBtn.disabled = hasError;
      }

      currentCategories = Array.isArray(info.categories) ? info.categories : [];
      rebuildNativeOptions(currentCategories);
      renderSites(Array.isArray(info.sites) ? info.sites : []);
      syncNativeSelect();
      syncTriggerAndToolbar();
      renderCategoryList();
      renderQuotas();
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

    search.addEventListener("input", renderCategoryList);
    search.addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        closeMenu(true);
      }
    });

    clearBtn.addEventListener("click", function () {
      selected.clear();
      syncNativeSelect();
      syncTriggerAndToolbar();
      renderCategoryList();
      renderQuotas();
    });

    menu.addEventListener("keydown", function (ev) {
      if (ev.key === "Escape") {
        ev.preventDefault();
        closeMenu(true);
      }
    });

    document.addEventListener("click", function (ev) {
      if (!catPicker.contains(ev.target)) {
        closeMenu(false);
      }
    });

    langSelect.addEventListener("change", function () {
      applyLanguage(langSelect.value);
    });

    applyLanguage(langSelect.value);
  }

  function initAll() {
    var nodes = document.querySelectorAll("[data-run-form]");
    Array.prototype.forEach.call(nodes, initRunForm);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", initAll);
  } else {
    initAll();
  }
})();
