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

    // The page that changes a run (run_edit.html) has one language, no sites, and categories already in the run.
    var fixedLang = form.dataset.runLang || "";
    var langSelect = form.querySelector("#run-lang");
    var langError = form.querySelector("[data-lang-error]");
    var ruNote = form.querySelector("[data-ru-note]");
    var runBody = form.querySelector("[data-run-body]");
    var catPicker = form.querySelector("[data-cat-picker]");
    var catSelect = form.querySelector("[data-cat-native]");
    var quotasWrap = form.querySelector("[data-run-quotas]");
    var quotaList = form.querySelector("[data-run-quota-list]");
    var sitesBox = form.querySelector("[data-run-sites]");
    var totalInput = form.querySelector("[data-run-total]");
    var shareNote = form.querySelector("[data-run-share]");
    var submitBtn = form.querySelector("[data-run-submit]");

    if (!(langSelect || fixedLang) || !catPicker || !catSelect || !quotasWrap || !quotaList || !(sitesBox || fixedLang) || !totalInput || !shareNote) {
      return;
    }

    var currentCategories = [];
    // Ordered Map: category name -> the number you typed; null while you have not touched the field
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

    function categoryOf(name) {
      return currentCategories.find(function (cat) {
        return cat.name === name;
      }) || { name: name, default: 1 };
    }

    function defaultQuotaFor(name) {
      return String(categoryOf(name).default);
    }

    // Books a run already accepted: its number cannot be lower, and it cannot be taken out.
    function acceptedOf(name) {
      return categoryOf(name).accepted || 0;
    }

    // As runner.spread: the books are given out one by one, each to the category that has the fewest.
    function spread(amount, shares) {
      for (; amount > 0; amount--) {
        shares[shares.indexOf(Math.min.apply(null, shares))]++;
      }
      return shares;
    }

    function syncNativeSelect() {
      Array.prototype.forEach.call(catSelect.options, function (opt) {
        opt.selected = selected.has(opt.value);
      });
    }

    function syncTriggerAndToolbar() {
      var names = Array.from(selected.keys());
      var count = names.length;
      if (fixedLang) {
        triggerLabel.textContent = "Add categories...";
      } else if (count === 0) {
        triggerLabel.textContent = "Select categories...";
      } else if (count <= 3) {
        triggerLabel.textContent = names.join(", ");
      } else {
        triggerLabel.textContent = count + " categories selected (" + names.slice(0, 2).join(", ") + ", ...)";
      }
      countLabel.textContent = count + " selected";
      clearBtn.hidden = count === 0;
    }

    function plural(n, word) {
      return n + " " + word + (n === 1 ? "" : "s");
    }

    // The default number of an untouched category counts only without a total: with one, empty means a share.
    // While you type, numbers that do not fit yet are not complained about (`typing`).
    function syncTotal(typing) {
      var total = totalInput.value.trim();
      var given = 0;
      var free = [];
      var inputs = quotaList.querySelectorAll(".run-quota-input");
      Array.prototype.forEach.call(inputs, function (input) {
        var typed = selected.get(input.dataset.category);
        if (typed === null) {
          input.value = total ? "" : defaultQuotaFor(input.dataset.category);
        }
        input.required = !total;
        input.setCustomValidity("");
        if (total) {
          input.max = total;
        } else {
          input.removeAttribute("max");
        }
        input.placeholder = "";
        if (input.value.trim() === "") {
          free.push(input);
        } else {
          given += Number(input.value);
        }
      });
      totalInput.setCustomValidity("");
      shareNote.textContent = "";
      if (!total || !inputs.length || !totalInput.validity.valid) {
        return;
      }
      var left = Number(total) - given;
      var accepted = free.map(function (input) {
        return acceptedOf(input.dataset.category);
      });
      var spare = left - accepted.reduce(function (a, b) { return a + b; }, 0);
      var problem = "";
      if (left < 0) {
        problem = "The categories add up to " + given + ", more than the total of " + total + ".";
      } else if (free.length && left === 0) {
        problem = "Nothing of the total is left for the empty categories. Lower or clear another number.";
      } else if (free.length && spare < 0) {
        problem = "The total is too low: the empty categories already have " + plural(left - spare, "accepted book") + ".";
      } else if (!free.length && left > 0) {
        problem = "The categories add up to " + given + ", not to the total of " + total +
          ". Leave one empty to give it the rest.";
      }
      if (problem) {
        totalInput.setCustomValidity(problem);
        shareNote.textContent = typing ? "" : problem;
        return;
      }
      if (free.length) {
        spread(spare, accepted).forEach(function (share, i) {
          free[i].placeholder = String(share);
        });
        shareNote.textContent = plural(left, "book") + " shared by " +
          (free.length === 1 ? "1 category" : free.length + " categories") + " without a number.";
      }
    }

    function renderQuotas() {
      quotaList.innerHTML = "";
      if (selected.size === 0) {
        quotasWrap.hidden = true;
        syncTotal(false);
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
        input.min = String(Math.max(1, acceptedOf(name)));
        input.dataset.category = name;
        input.value = val === null ? "" : val;
        input.className = "run-quota-input";
        input.addEventListener("input", function () {
          selected.set(name, input.value);
          syncTotal(true);
        });
        input.addEventListener("change", function () {
          syncTotal(false);
        });

        var removeBtn = document.createElement("button");
        removeBtn.type = "button";
        removeBtn.className = "run-quota-remove secondary outline";
        removeBtn.setAttribute("aria-label", "Remove " + name);
        removeBtn.textContent = "\u00d7";
        removeBtn.addEventListener("click", function () {
          toggleCategory(name, false);
        });
        var note = null;
        if (acceptedOf(name)) {
          var cat = categoryOf(name);
          note = document.createElement("span");
          note.id = "note_" + name;
          note.className = "run-quota-note";
          note.textContent = cat.accepted + " accepted" +
            (cat.way ? " (" + cat.got + " downloaded, " + cat.way + " on the way)" : "") + ": " + cat.accepted + " or more";
          input.setAttribute("aria-describedby", note.id);
        }

        row.appendChild(label);
        row.appendChild(input);
        row.appendChild(note || removeBtn);
        quotaList.appendChild(row);
      });
      syncTotal(false);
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
        cb.disabled = acceptedOf(cat.name) > 0;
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
          selected.set(name, null);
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
      if (!sitesBox) {
        return;
      }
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
      currentCategories.forEach(function (cat) {
        if (cat.in) {
          selected.set(cat.name, cat.shared ? "" : String(cat.wanted));
        }
      });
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
      Array.from(selected.keys()).forEach(function (name) {
        if (!acceptedOf(name)) {
          selected.delete(name);
        }
      });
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

    totalInput.addEventListener("input", function () {
      syncTotal(true);
    });
    totalInput.addEventListener("change", function () {
      syncTotal(false);
    });

    if (langSelect) {
      langSelect.addEventListener("change", function () {
        applyLanguage(langSelect.value);
      });
    }

    applyLanguage(langSelect ? langSelect.value : fixedLang);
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
