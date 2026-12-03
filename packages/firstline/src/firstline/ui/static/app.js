/* Firstline admin UI: keys, command bar, kill switch, local times. Vanilla, no build step.
   Loaded with `defer` on every page. Later view modules use `window.Firstline`
   (postForm, isTyping, localizeTimes, toast, onKey). */
(function () {
  "use strict";

  const FL = (window.Firstline = window.Firstline || {});
  const $ = (sel, root) => (root || document).querySelector(sel);
  const $$ = (sel, root) => Array.from((root || document).querySelectorAll(sel));

  /* ---- Requests ---- */

  function csrfToken() {
    const meta = $('meta[name="csrf-token"]');
    return meta ? meta.getAttribute("content") || "" : "";
  }

  /** POST urlencoded `data` with the CSRF header; resolves to the fetch Response. */
  function postForm(url, data) {
    const body = new URLSearchParams();
    Object.entries(data || {}).forEach(([key, value]) => {
      if (value !== undefined && value !== null) body.append(key, String(value));
    });
    return fetch(url, {
      method: "POST",
      body,
      credentials: "same-origin",
      headers: { "X-CSRF-Token": csrfToken(), Accept: "application/json" },
    });
  }

  /** The server's `error` text from a failed JSON response, else a plain fallback. */
  async function errorText(res, fallback) {
    try {
      const data = await res.json();
      if (data && typeof data.error === "string") return data.error;
    } catch (err) {
      /* not JSON */
    }
    return fallback;
  }

  let toastTimer = 0;
  /** Show `message`; `tone` "ok" is a confirmation ("Copied.") rather than an error. */
  function toast(message, tone) {
    const el = $("[data-toast]");
    if (!el) return;
    const text = $("[data-toast-text]", el);
    if (text) text.textContent = message;
    el.classList.toggle("toast-ok", tone === "ok");
    el.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(
      () => {
        el.hidden = true;
      },
      tone === "ok" ? 2500 : 6000
    );
  }

  /* ---- Keys ---- */

  function isTyping(event) {
    const el = event.target;
    if (!(el instanceof Element)) return false;
    const tag = el.tagName;
    return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || el.isContentEditable;
  }

  const isMac = /Mac|iPhone|iPad/.test(
    (navigator.userAgentData && navigator.userAgentData.platform) || navigator.platform || ""
  );
  if (!isMac) {
    $$("kbd.key").forEach((k) => {
      if (k.textContent === "⌘K") k.textContent = "Ctrl K";
    });
  }

  /* View modules register plain-key handlers here; they run only when no overlay is open
     and focus is not in a text field. Return true to mark the key handled. */
  const keyHandlers = [];
  function onKey(handler) {
    keyHandlers.push(handler);
  }

  /* ---- Theme ---- */

  const THEME_KEY = "fl-theme";
  function currentTheme() {
    const chosen = document.documentElement.getAttribute("data-theme");
    if (chosen === "light" || chosen === "dark") return chosen;
    return window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }
  function toggleTheme() {
    const next = currentTheme() === "dark" ? "light" : "dark";
    document.documentElement.setAttribute("data-theme", next);
    try {
      window.localStorage.setItem(THEME_KEY, next);
    } catch (err) {
      /* storage blocked: the choice lasts for this page only */
    }
  }

  /* ---- Times: UTC from the server, local HH:MM in the browser ---- */

  const pad = (n) => String(n).padStart(2, "0");
  function parseIso(text) {
    // Six fractional digits are not portable across Date parsers; keep milliseconds.
    return new Date(String(text).replace(/(\.\d{3})\d+/, "$1"));
  }
  function ageText(ms) {
    const s = Math.max(0, Math.floor(ms / 1000));
    if (s < 60) return "just now";
    if (s < 3600) return Math.floor(s / 60) + "m ago";
    if (s < 86400) return Math.floor(s / 3600) + "h ago";
    return Math.floor(s / 86400) + "d ago";
  }
  function localizeTimes(root) {
    $$("time[datetime]", root).forEach((el) => {
      const when = parseIso(el.getAttribute("datetime"));
      if (Number.isNaN(when.getTime())) return;
      el.title = when.toLocaleString();
      el.textContent = el.hasAttribute("data-age")
        ? ageText(Date.now() - when.getTime())
        : pad(when.getHours()) + ":" + pad(when.getMinutes());
    });
  }
  localizeTimes(document);
  setInterval(() => {
    $$("time[datetime][data-age]").forEach((el) => {
      const when = parseIso(el.getAttribute("datetime"));
      if (!Number.isNaN(when.getTime())) el.textContent = ageText(Date.now() - when.getTime());
    });
  }, 30000);

  /* ---- Navigation ---- */

  const VIEWS = [
    ["inbox", "Review Inbox", "I"],
    ["tickets", "Tickets", "T"],
    ["autonomy", "Autonomy", "A"],
    ["metrics", "Metrics", "M"],
    ["spend", "Spend", "S"],
  ];
  const GO_KEYS = Object.fromEntries(VIEWS.map(([slug, , key]) => [key.toLowerCase(), slug]));
  const TICKET_KEY = /^[A-Za-z][A-Za-z0-9_]*-\d+$/;
  const go = (path) => window.location.assign(path);

  /* ---- Kill switch ---- */

  const killed = () => document.body.classList.contains("killed");

  async function engageKill() {
    if (killed()) return;
    let res;
    try {
      res = await postForm("/kill", { state: "on" });
    } catch (err) {
      toast("Could not reach the server. Nothing was changed; try again.");
      return;
    }
    if (!res.ok) {
      toast(await errorText(res, "The kill switch did not engage (" + res.status + ")."));
      return;
    }
    window.location.reload();
  }

  const killForm = $("[data-kill-form]");
  if (killForm) {
    killForm.addEventListener("submit", (event) => {
      event.preventDefault();
      engageKill();
    });
  }

  // Hold Shift+Esc for one second. Works even in a text field: it is the emergency stop.
  let armTimer = 0;
  function arm() {
    if (armTimer || killed()) return;
    const button = $("[data-kill]");
    if (button) button.classList.add("arming");
    armTimer = setTimeout(() => {
      armTimer = 0;
      if (button) button.classList.remove("arming");
      engageKill();
    }, 1000);
  }
  function disarm() {
    if (armTimer) clearTimeout(armTimer);
    armTimer = 0;
    const button = $("[data-kill]");
    if (button) button.classList.remove("arming");
  }
  document.addEventListener("keyup", (event) => {
    if (event.key === "Escape" || event.key === "Shift") disarm();
  });
  window.addEventListener("blur", disarm);

  const resumeDialog = $("#resume-dialog");
  function openResume() {
    if (!resumeDialog) return;
    const input = $("[data-resume-input]", resumeDialog);
    input.value = "";
    $("[data-resume-submit]", resumeDialog).disabled = true;
    $("[data-resume-error]", resumeDialog).hidden = true;
    resumeDialog.showModal();
    input.focus();
  }
  if (resumeDialog) {
    const input = $("[data-resume-input]", resumeDialog);
    const submit = $("[data-resume-submit]", resumeDialog);
    const error = $("[data-resume-error]", resumeDialog);
    const confirmed = () => input.value.trim().toLowerCase() === "resume";
    input.addEventListener("input", () => {
      submit.disabled = !confirmed();
    });
    $("[data-dialog-close]", resumeDialog).addEventListener("click", () => resumeDialog.close());
    $("[data-resume-form]", resumeDialog).addEventListener("submit", async (event) => {
      event.preventDefault();
      if (!confirmed()) return;
      submit.disabled = true;
      let res;
      try {
        res = await postForm("/kill", { state: "off", confirm: input.value });
      } catch (err) {
        error.textContent = "Could not reach the server. Nothing was changed.";
        error.hidden = false;
        submit.disabled = false;
        return;
      }
      if (res.ok) {
        window.location.reload();
        return;
      }
      error.textContent = await errorText(res, "Writing did not resume (" + res.status + ").");
      error.hidden = false;
      submit.disabled = !confirmed();
    });
  }
  $$("[data-resume]").forEach((button) => button.addEventListener("click", openResume));

  /* ---- Reviewer name ---- */

  function reviewerName() {
    const el = $("[data-reviewer]");
    return el ? el.getAttribute("data-reviewer") || "" : "";
  }
  async function setReviewer(name) {
    let res;
    try {
      res = await postForm("/whoami", { name });
    } catch (err) {
      toast("Could not reach the server. Your name is unchanged.");
      return;
    }
    if (!res.ok) {
      toast(await errorText(res, "Your name is unchanged (" + res.status + ")."));
      return;
    }
    window.location.reload();
  }

  /* ---- Overlays ---- */

  const help = $("[data-help]");
  function toggleHelp(show) {
    if (!help) return;
    help.hidden = show === undefined ? !help.hidden : !show;
  }
  if (help) {
    help.addEventListener("click", (event) => {
      if (event.target === help) toggleHelp(false);
    });
  }

  /* ---- Command bar ---- */

  const palette = (function () {
    const root = $("[data-palette]");
    if (!root) return null;
    const input = $("[data-palette-input]", root);
    const list = $("[data-palette-list]", root);
    const prompt = $("[data-palette-prompt]", root);
    let items = [];
    let selected = 0;
    let asking = null; // {label, submit} while the bar asks for a value
    let returnFocus = null;

    function baseCommands() {
      const out = VIEWS.map(([slug, title, key]) => ({
        label: "Go to " + title,
        keys: ["G", key],
        run: () => go("/" + slug),
      }));
      out.push({ label: "Toggle theme", run: toggleTheme });
      out.push({
        label: "Set reviewer name",
        hint: reviewerName(),
        keepOpen: true,
        run: () => ask("Your name", reviewerName(), setReviewer),
      });
      const signIn = $("[data-sign-in]");
      const signOut = $("[data-sign-out]");
      if (signIn) out.push({ label: "Sign in with your own token", run: () => go(signIn.getAttribute("href")) });
      if (signOut) out.push({ label: "Sign out", run: () => signOut.form.requestSubmit() });
      if (!killed()) {
        out.push({ label: "Stop everything", keys: ["⇧Esc"], danger: true, run: engageKill });
      } else if (resumeDialog) {
        out.push({ label: "Resume writing…", run: openResume });
      }
      return out;
    }

    function matches(label, query) {
      const text = label.toLowerCase();
      let at = 0;
      for (const ch of query.toLowerCase()) {
        if (ch === " ") continue;
        at = text.indexOf(ch, at);
        if (at === -1) return false;
        at += 1;
      }
      return true;
    }

    function compute() {
      if (asking) return [];
      const query = input.value.trim();
      const found = query ? baseCommands().filter((c) => matches(c.label, query)) : baseCommands();
      if (TICKET_KEY.test(query)) {
        const key = query.toUpperCase();
        found.unshift({
          label: "Open ticket " + key,
          run: () => go("/tickets/find?key=" + encodeURIComponent(key)),
        });
      }
      return found;
    }

    function draw() {
      items = compute();
      selected = Math.min(selected, Math.max(items.length - 1, 0));
      list.replaceChildren();
      if (asking) {
        const li = document.createElement("li");
        li.className = "palette-empty";
        li.textContent = "Press Enter to save, Esc to cancel.";
        list.append(li);
        return;
      }
      if (!items.length) {
        const li = document.createElement("li");
        li.className = "palette-empty";
        li.textContent = "No command matches. Ticket keys look like SUP-12.";
        list.append(li);
        return;
      }
      items.forEach((item, index) => {
        const li = document.createElement("li");
        li.className = "palette-item" + (item.danger ? " danger" : "");
        li.id = "palette-item-" + index;
        li.setAttribute("role", "option");
        li.setAttribute("aria-selected", String(index === selected));
        const label = document.createElement("span");
        label.className = "palette-label";
        label.textContent = item.label;
        li.append(label);
        if (item.hint) {
          const hint = document.createElement("span");
          hint.className = "muted mono";
          hint.textContent = item.hint;
          li.append(hint);
        }
        if (item.keys) {
          const keys = document.createElement("span");
          keys.className = "keys-hint";
          item.keys.forEach((k) => {
            const kbd = document.createElement("kbd");
            kbd.className = "key";
            kbd.textContent = k;
            keys.append(kbd);
          });
          li.append(keys);
        }
        li.addEventListener("mousemove", () => {
          if (selected !== index) {
            selected = index;
            mark();
          }
        });
        li.addEventListener("click", () => run(index));
        list.append(li);
      });
      mark();
    }

    function mark() {
      $$(".palette-item", list).forEach((li, index) => {
        li.setAttribute("aria-selected", String(index === selected));
      });
      const current = $("#palette-item-" + selected, list);
      if (current) {
        input.setAttribute("aria-activedescendant", current.id);
        current.scrollIntoView({ block: "nearest" });
      }
    }

    function run(index) {
      const item = items[index];
      if (!item) return;
      if (!item.keepOpen) close();
      item.run();
    }

    function ask(label, initial, submit) {
      asking = { submit };
      prompt.textContent = label;
      input.value = initial || "";
      input.select();
      draw();
    }

    function open() {
      toggleHelp(false);
      returnFocus = document.activeElement;
      asking = null;
      prompt.textContent = "Jump to";
      input.value = "";
      selected = 0;
      root.hidden = false;
      draw();
      input.focus();
    }

    function close() {
      root.hidden = true;
      asking = null;
      if (returnFocus && typeof returnFocus.focus === "function") returnFocus.focus();
    }

    input.addEventListener("input", () => {
      selected = 0;
      draw();
    });
    input.addEventListener("keydown", (event) => {
      if (event.key === "ArrowDown" || (event.ctrlKey && event.key === "n")) {
        event.preventDefault();
        if (items.length) selected = (selected + 1) % items.length;
        mark();
      } else if (event.key === "ArrowUp" || (event.ctrlKey && event.key === "p")) {
        event.preventDefault();
        if (items.length) selected = (selected - 1 + items.length) % items.length;
        mark();
      } else if (event.key === "Enter") {
        event.preventDefault();
        if (asking) {
          const submit = asking.submit;
          const value = input.value.trim();
          close();
          if (value) submit(value);
        } else {
          run(selected);
        }
      } else if (event.key === "Escape" && !event.shiftKey) {
        event.preventDefault();
        close();
      }
    });
    root.addEventListener("click", (event) => {
      if (event.target === root) close();
    });

    return { open, close, isOpen: () => !root.hidden, toggle: () => (root.hidden ? open() : close()) };
  })();

  $$("[data-open-palette]").forEach((button) =>
    button.addEventListener("click", () => palette && palette.open())
  );

  /* ---- Global keys ---- */

  let gAt = 0;
  document.addEventListener("keydown", (event) => {
    // Cmd+K / Ctrl+K: always, even while typing.
    if ((event.metaKey || event.ctrlKey) && !event.altKey && event.key.toLowerCase() === "k") {
      if (palette) {
        event.preventDefault();
        palette.toggle();
      }
      return;
    }
    if (event.key === "Escape" && event.shiftKey) {
      if (!event.repeat && !(resumeDialog && resumeDialog.open)) arm();
      return;
    }
    if (palette && palette.isOpen()) {
      // The bar's input handles its own keys; Escape still closes it from anywhere.
      if (event.key === "Escape" && event.target !== document.querySelector("[data-palette-input]")) {
        palette.close();
      }
      return;
    }
    if (help && !help.hidden) {
      if (event.key === "Escape" || event.key === "?") {
        event.preventDefault();
        toggleHelp(false);
      }
      return;
    }
    if (resumeDialog && resumeDialog.open) return;
    if (event.defaultPrevented || isTyping(event)) return;
    if (event.metaKey || event.ctrlKey || event.altKey) return;

    const key = event.key;
    if (gAt && Date.now() - gAt <= 1000) {
      gAt = 0;
      const slug = GO_KEYS[key.toLowerCase()];
      if (slug) {
        event.preventDefault();
        go("/" + slug);
      }
      return;
    }
    gAt = 0;
    if (key === "g" || key === "G") {
      gAt = Date.now();
      return;
    }
    if (key === "?") {
      event.preventDefault();
      toggleHelp(true);
      return;
    }
    for (const handler of keyHandlers) {
      if (handler(event) === true) {
        event.preventDefault();
        return;
      }
    }
  });

  Object.assign(FL, {
    csrfToken,
    postForm,
    errorText,
    toast,
    isTyping,
    onKey,
    localizeTimes,
    toggleTheme,
    engageKill,
  });
})();

/* ---- Review Inbox: J/K, 1 / 2 / E / S / F, A / X / O, the stamp, the speedrun HUD and the
   receipt. Every pending item's detail is already in the page; one is shown at a time. Items
   are proposals (`data-outbox-id`) and fix specs (`data-spec-id`); `data-item` names either.
   A fix control this session may not use carries `data-why` on its article. ---- */
(function () {
  "use strict";

  const root = document.querySelector("[data-inbox]");
  if (!root) return;
  const FL = window.Firstline;
  const $ = (sel, el) => (el || root).querySelector(sel);
  const $$ = (sel, el) => Array.from((el || root).querySelectorAll(sel));
  const STAMP_MS = 160;
  const SLIDE_MS = 120;
  const reducedMotion = window.matchMedia("(prefers-reduced-motion: reduce)");
  const phone = window.matchMedia("(max-width: 719px)");
  const overlay = window.matchMedia("(min-width: 720px) and (max-width: 1099px)");
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || "");

  root.classList.add("js");
  const queue = $("[data-queue]");
  const detail = $("[data-detail]");
  const panes = $("[data-panes]");
  const live = $("[data-live]");

  function announce(text) {
    if (live) live.textContent = text;
  }

  /* ---- HUD: reviewed / total · m:ss, and the pace line against the last run ---- */

  const parseIso = (text) => new Date(String(text).replace(/(\.\d{3})\d+/, "$1"));
  function startOf(iso) {
    if (!iso) return 0;
    const at = parseIso(iso).getTime();
    return Number.isNaN(at) ? 0 : at;
  }
  function clock(seconds) {
    const s = Math.max(0, Math.floor(seconds));
    return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0");
  }

  const hud = {
    reviewed: Number(root.dataset.reviewed) || 0,
    pending: Number(root.dataset.pending) || 0,
    // The timer: the session's first label when the page opens mid-session, else page load.
    // It never moves later, so the first label does not send it back to 0:00.
    start: startOf(root.dataset.startedAt) || Date.now(),
    // The pace line measures from the session's first label (0 until there is one).
    sessionStart: startOf(root.dataset.startedAt),
    pace: Number(root.dataset.pace) || 0,
  };

  function setText(sel, value) {
    const el = $(sel);
    if (el) el.textContent = String(value);
  }

  /** `tick` is true when the 250ms ticker draws; false at load and after a label. */
  function drawHud(tick) {
    const total = hud.reviewed + hud.pending;
    const now = Date.now();
    setText("[data-hud-reviewed]", hud.reviewed);
    setText("[data-hud-total]", total);
    setText("[data-hud-timer]", clock((now - hud.start) / 1000));
    const line = $("[data-pace-line]");
    if (!line || !hud.pace) return;
    const fill = total ? Math.min(hud.reviewed / total, 1) : 0;
    $("[data-pace-fill]", line).style.setProperty("--fill", String(fill));
    if (hud.reviewed < 1 || !hud.sessionStart) return; // "last run 0:08 a ticket" until then
    // The last run at its pace, started at this session's first label: where it would be
    // by now (the ghost tick), and how far ahead (-) or behind (+) of it this run is.
    const elapsed = (now - hud.sessionStart) / 1000;
    if (!(tick && reducedMotion.matches)) {
      // Reduced motion: no moving pace line; the ghost is placed at load and per label.
      const ghost = $("[data-pace-ghost]", line);
      ghost.hidden = false;
      const at = total ? Math.min((1 + elapsed / hud.pace) / total, 1) : 0;
      ghost.style.setProperty("--at", String(at));
    }
    const delta = elapsed - (hud.reviewed - 1) * hud.pace;
    const text = $("[data-pace-text]", line);
    text.textContent = (delta <= 0 ? "−" : "+") + clock(Math.abs(delta)) + " vs last run";
    text.classList.toggle("ahead", delta <= 0);
  }

  let ticker = 0;
  if ($("[data-hud]")) {
    drawHud(false);
    ticker = setInterval(() => drawHud(true), 250);
  }

  function applySession(data) {
    if (typeof data.pending === "number") {
      hud.pending = data.pending;
      const depth = document.querySelector(".strip-review .num"); // the status strip's count
      if (depth) depth.textContent = String(data.pending);
    }
    const session = data.session || {};
    if (typeof session.reviewed === "number") hud.reviewed = session.reviewed;
    const start = startOf(session.started_at);
    if (start) {
      hud.start = Math.min(hud.start, start);
      hud.sessionStart = start;
    }
    drawHud(false);
  }

  /* ---- Queue and detail ---- */

  const rows = () => (queue ? $$(".q-row:not(.leaving)", queue) : []);
  const rowFor = (id) => queue && queue.querySelector('.q-row[data-item="' + id + '"]');
  const articleFor = (id) => detail && detail.querySelector('article[data-item="' + id + '"]');
  const isSpec = (id) => Boolean(articleFor(id) && articleFor(id).dataset.specId);
  function keyOf(id) {
    const row = rowFor(id);
    const key = row && $(".q-key", row);
    return key ? key.textContent : "";
  }
  let currentId = rows().length ? rows()[0].dataset.item : null;
  let busy = false; // a label is being saved or stamped: inbox keys wait

  function replay(el, name) {
    el.classList.remove(name);
    void el.offsetWidth;
    el.classList.add(name);
  }

  function select(id, options) {
    const row = rowFor(id);
    const article = articleFor(id);
    if (!row || !article) return;
    rows().forEach((r) => {
      const on = r === row;
      r.classList.toggle("current", on);
      r.setAttribute("aria-selected", on ? "true" : "false");
    });
    $$("article[data-item]", detail).forEach((a) => {
      a.hidden = a !== article;
    });
    queue.setAttribute("aria-activedescendant", row.id);
    currentId = id;
    row.scrollIntoView({ block: "nearest" });
    detail.scrollTop = 0;
    if (phone.matches) window.scrollTo(0, 0);
    if (options && options.slide && !reducedMotion.matches) replay(article, "slide-up");
  }

  function move(delta) {
    const list = rows();
    const at = list.findIndex((r) => r.dataset.item === currentId);
    const next = list[Math.max(0, Math.min(list.length - 1, at + delta))];
    if (next) select(next.dataset.item);
  }

  // 720-1099px: the detail is an overlay over the list.
  function openDetail() {
    if (!panes || !overlay.matches || panes.classList.contains("detail-open")) return false;
    panes.classList.add("detail-open");
    return true;
  }
  function closeDetail() {
    if (!panes || !panes.classList.contains("detail-open")) return false;
    panes.classList.remove("detail-open");
    if (queue) queue.focus({ preventScroll: true });
    return true;
  }

  function toggleFocus(force) {
    const on = document.body.classList.toggle("focus-mode", force);
    $$("[data-focus-toggle]").forEach((b) => b.setAttribute("aria-pressed", on ? "true" : "false"));
    return true;
  }

  /* ---- Reason: 2 asks for one (Enter saves, Esc saves without); E writes one first ---- */

  function reasonRow(id) {
    const article = articleFor(id);
    return article ? $("[data-reason-row]", article) : null;
  }
  function reasonOpen(id) {
    const row = reasonRow(id);
    return Boolean(row && row.classList.contains("open"));
  }
  function reasonText(id) {
    return reasonOpen(id) ? $("[data-reason]", reasonRow(id)).value : "";
  }
  function openReason(mode) {
    const row = reasonRow(currentId);
    if (!row) return;
    row.classList.add("open");
    // "wrong" (after 2), "note" (after E: the label comes next), "reject" (after X) or
    // "withdraw" (after W)
    row.dataset.for = mode;
    $("[data-reason]", row).focus();
  }
  function closeReason(id) {
    const row = reasonRow(id);
    if (!row) return;
    row.classList.remove("open");
    const input = $("[data-reason]", row);
    input.blur();
  }

  /** The reason this session may not use the current item's fix controls, else "". */
  function lockedWhy(id) {
    const article = articleFor(id);
    return (article && article.dataset.why) || "";
  }
  function wrongKey() {
    if (reasonText(currentId).trim()) mark("wrong", reasonText(currentId));
    else openReason("wrong");
  }

  /* ---- Marking: save, stamp (160ms), fold the row and slide the next one up (120ms) ---- */

  const STAMPS = {
    useful: "USEFUL",
    wrong: "WRONG",
    approved: "APPROVED",
    rejected: "REJECTED",
    withdrawn: "WITHDRAWN",
  };
  function stamp(id, label) {
    const article = articleFor(id);
    const card = article && ($(".proposal", article) || article);
    if (!card) return;
    const el = document.createElement("span");
    el.className = "stamp stamp-" + label;
    el.textContent = STAMPS[label] || label.toUpperCase();
    el.setAttribute("aria-hidden", "true");
    card.append(el);
  }

  /** Take a marked row out of the queue, then run `change` (select the next one).

  Transform and opacity only (no height animation): the row leaves the flow where it stands
  and fades out (exit, ease-in, 120ms) while the rows below slide up into place from where
  they were (FLIP on offsetTop, so a scroll from `change` is not animated). */
  function fold(row, change) {
    row.setAttribute("aria-selected", "false");
    if (reducedMotion.matches) {
      row.remove();
      change();
      return;
    }
    const below = [];
    for (let el = row.nextElementSibling; el; el = el.nextElementSibling) {
      if (!el.classList.contains("leaving")) below.push(el);
    }
    const first = below.map((el) => el.offsetTop);
    row.style.top = row.offsetTop + "px";
    row.style.width = row.offsetWidth + "px";
    row.classList.add("leaving"); // out of the flow; keeps its look while it fades
    change();
    below.forEach((el, i) => {
      const dy = first[i] - el.offsetTop;
      if (dy) el.style.transform = "translateY(" + dy + "px)";
    });
    void row.offsetWidth;
    row.classList.add("gone");
    below.forEach((el) => {
      el.classList.add("sliding");
      el.style.transform = "";
    });
    setTimeout(() => {
      row.remove();
      below.forEach((el) => el.classList.remove("sliding"));
    }, SLIDE_MS);
  }

  /** POST `url` for the current item; on success stamp it `stampLabel`, announce `said` and
      take it out of the queue. Resolves when the item is gone or the save failed. */
  async function settle(id, url, fields, stampLabel, said, failText) {
    busy = true;
    let res;
    try {
      res = await FL.postForm(url, fields);
    } catch (err) {
      busy = false;
      FL.toast("Could not reach the server. Nothing was saved; try again.");
      return;
    }
    if (!res.ok) {
      busy = false;
      FL.toast(await FL.errorText(res, failText + " (" + res.status + ")."));
      return;
    }
    let data = null;
    try {
      data = await res.json();
    } catch (err) {
      data = null;
    }
    stamp(id, stampLabel);
    announce(said);
    if (data) applySession(data);
    // A labelled built change waiting for its PR click stays in the queue (`kept`).
    setTimeout(() => (data && data.kept ? stay(id, stampLabel) : leave(id, data)), STAMP_MS);
  }

  /** The item stays (a built change waiting for "Open draft PR"): the stamp goes, a note
      says why it is still here, and it moves to the end of the queue. */
  function stay(id, label) {
    busy = false;
    const article = articleFor(id);
    if (!article) return;
    $$(".stamp", article).forEach((el) => el.remove());
    const row = reasonRow(id);
    if (row) $("[data-reason]", row).value = "";
    closeReason(id);
    let note = $("[data-kept]", article);
    if (!note) {
      note = document.createElement("p");
      note.className = "d-opening caption";
      note.setAttribute("data-kept", "");
      $(".action-bar", article).before(note);
    }
    note.textContent = "Marked " + label + " · it stays here until its draft PR opens.";
    const list = rows();
    if (list.length < 2) return;
    const at = list.findIndex((r) => r.dataset.item === id);
    if (at < 0) return;
    queue.append(list[at]);
    select((list[at + 1] || list[0]).dataset.item, { slide: true });
  }

  function mark(label, reason) {
    const id = currentId;
    if (busy || !id || isSpec(id)) return;
    const why = lockedWhy(id);
    if (why) {
      FL.toast(why);
      return;
    }
    const outboxId = articleFor(id).dataset.outboxId;
    const fields = { outbox_id: outboxId, label, reason: (reason || "").trim() };
    settle(id, "/reviews", fields, label, "Marked " + keyOf(id) + " " + label + ".",
      "The label was not saved");
  }

  /** A: approve the current spec; X with a reason open (or from the reason field): reject. */
  function decide(decision, reason) {
    const id = currentId;
    if (busy || !id || !isSpec(id)) return;
    const why = lockedWhy(id);
    if (why) {
      FL.toast(why);
      return;
    }
    const specId = articleFor(id).dataset.specId;
    const fields = decision === "reject" ? { reason: (reason || "").trim() } : {};
    const done = decision === "approve" ? "approved" : "rejected";
    settle(id, "/fixes/" + specId + "/" + decision, fields, done,
      "Spec for " + keyOf(id) + " " + done + ".",
      decision === "approve" ? "The spec was not approved" : "The spec was not rejected");
  }
  function rejectKey() {
    if (!currentId || !isSpec(currentId)) return;
    const why = lockedWhy(currentId);
    if (why) FL.toast(why);
    else openReason("reject");
  }

  /** W: withdraw the current spec or built change (approvers only). The reason row opens
      first: ↵ withdraws, Esc cancels (withdrawing is never the default). */
  function withdrawButton(id) {
    const article = id && articleFor(id);
    return article ? $("[data-withdraw]", article) : null;
  }
  function withdrawKey() {
    const button = withdrawButton(currentId);
    if (!button) return false;
    if (button.disabled) FL.toast(lockedWhy(currentId) || button.title);
    else openReason("withdraw");
    return true;
  }
  function withdraw(reason) {
    const id = currentId;
    const button = withdrawButton(id);
    if (busy || !button) return;
    if (button.disabled) {
      FL.toast(lockedWhy(id) || button.title);
      return;
    }
    settle(id, button.dataset.withdraw, { reason: (reason || "").trim() }, "withdrawn",
      "Fix for " + keyOf(id) + " withdrawn.", "The fix was not withdrawn");
  }

  /** O: the "Open draft PR" click on the current built change. It stays in the queue (it can
      still be marked); the button gives way to a note while the worker opens the PR. */
  async function openPr() {
    const id = currentId;
    const article = id && articleFor(id);
    const button = article && $("[data-open-pr]", article);
    if (busy || !button) return;
    if (button.disabled) {
      FL.toast(lockedWhy(id) || button.title || "Open draft PR is not available here.");
      return;
    }
    busy = true;
    button.disabled = true;
    let res;
    try {
      res = await FL.postForm("/fixes/pr/" + article.dataset.outboxId + "/open", {});
    } catch (err) {
      busy = false;
      button.disabled = false;
      FL.toast("Could not reach the server. Nothing was saved; try again.");
      return;
    }
    busy = false;
    if (!res.ok) {
      button.disabled = false;
      FL.toast(await FL.errorText(res, "The draft PR was not approved (" + res.status + ")."));
      return;
    }
    const note = document.createElement("p");
    note.className = "d-opening caption";
    note.textContent = "Approved by you · the draft PR opens when the worker runs.";
    button.closest(".action-bar").before(note);
    button.remove();
    announce("Draft PR for " + keyOf(id) + " approved.");
    FL.toast("Approved. The draft PR opens when the worker runs.", "ok");
  }

  function leave(id, data) {
    const list = rows();
    const at = list.findIndex((r) => r.dataset.item === id);
    const next = at >= 0 ? list[at + 1] || list[at - 1] : null;
    const article = articleFor(id);
    if (article) article.remove();
    busy = false;
    if (next) {
      fold(list[at], () => select(next.dataset.item, { slide: true }));
      return;
    }
    if (at >= 0) list[at].remove();
    currentId = null;
    const session = data && data.session;
    if (data && data.pending === 0 && session && session.receipt) {
      showReceipt(session);
    } else {
      window.location.reload(); // more were waiting than the page held, or new ones arrived
    }
  }

  function skip() {
    const list = rows();
    if (list.length < 2) return;
    const at = list.findIndex((r) => r.dataset.item === currentId);
    if (at < 0) return;
    const skipped = list[at];
    const next = list[at + 1] || list[0];
    queue.append(skipped);
    select(next.dataset.item, { slide: true });
    announce("Skipped " + keyOf(skipped.dataset.item) + ": it is last in the queue.");
  }

  /* ---- The receipt ---- */

  function showReceipt(session) {
    const template = $("[data-receipt-template]");
    if (!template || !panes) {
      window.location.reload();
      return;
    }
    const card = template.content.firstElementChild.cloneNode(true);
    $("[data-receipt-count]", card).textContent = String(session.reviewed);
    $("[data-receipt-duration]", card).textContent = session.duration || "";
    $("[data-receipt-text]", card).textContent = session.receipt;
    panes.replaceWith(card);
    $$("[data-hud], [data-inbox-sub]").forEach((el) => el.remove());
    clearInterval(ticker);
    toggleFocus(false);
    const copy = $("[data-copy-receipt]", card);
    if (copy) copy.focus();
    announce(session.receipt);
  }

  async function copyReceipt() {
    const el = $("[data-receipt-text]");
    if (!el) return;
    const text = el.textContent.trim();
    try {
      if (!navigator.clipboard || !window.isSecureContext) throw new Error("no clipboard");
      await navigator.clipboard.writeText(text);
      FL.toast("Copied.", "ok");
    } catch (err) {
      const range = document.createRange();
      range.selectNodeContents(el);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      FL.toast("Selected. Press " + (isMac ? "⌘C" : "Ctrl+C") + " to copy.", "ok");
    }
  }

  /* ---- Pointer ---- */

  if (queue) {
    queue.addEventListener("click", (event) => {
      const row = event.target instanceof Element && event.target.closest(".q-row");
      if (!row || row.classList.contains("leaving") || busy) return;
      select(row.dataset.item);
      openDetail();
    });
  }

  root.addEventListener("click", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) return;
    if (target.closest("[data-copy-receipt]")) copyReceipt();
    else if (target.closest("[data-focus-toggle]")) toggleFocus();
    else if (target.closest("[data-detail-close]")) closeDetail();
    else if (busy) return;
    else if (target.closest("[data-reason-open]")) openReason("note");
    else if (target.closest("[data-skip]")) skip();
  });

  if (detail) {
    // The forms work without the script (POST, then back to /inbox); with it they save in place.
    detail.addEventListener("submit", (event) => {
      const form = event.target.closest("[data-review-form], [data-fix-form]");
      if (!form) return;
      event.preventDefault();
      if (form.closest("article").dataset.item !== currentId) return;
      const submitter = event.submitter;
      const value = submitter ? submitter.value : "";
      if (submitter && submitter.hasAttribute("data-open-pr")) openPr();
      else if (value === "withdraw" && reasonOpen(currentId)) withdraw(reasonText(currentId));
      else if (value === "withdraw") openReason("withdraw");
      else if (value === "useful") mark("useful", reasonText(currentId));
      else if (value === "wrong" && reasonOpen(currentId)) mark("wrong", reasonText(currentId));
      else if (value === "wrong") openReason("wrong");
      else if (value === "approve") decide("approve");
      else if (value === "reject" && reasonOpen(currentId)) decide("reject", reasonText(currentId));
      else if (value === "reject") openReason("reject");
    });

    detail.addEventListener("keydown", (event) => {
      const input = event.target instanceof Element && event.target.closest("[data-reason]");
      if (!input) return;
      const purpose = input.closest("[data-reason-row]").dataset.for;
      const asked = purpose === "wrong";
      if (event.repeat && (event.key === "Enter" || event.key === "Escape")) {
        event.preventDefault(); // a held key saves once
        return;
      }
      if (event.key === "Enter" && !event.isComposing) {
        event.preventDefault();
        if (purpose === "reject") decide("reject", input.value);
        else if (purpose === "withdraw") withdraw(input.value);
        else if (asked) mark("wrong", input.value);
        else input.blur(); // after E the reason is kept; 1 or 2 marks next
      } else if (event.key === "Escape" && !event.shiftKey) {
        event.preventDefault();
        // Rejecting or withdrawing is never the default.
        if (purpose === "reject" || purpose === "withdraw") closeReason(currentId);
        else if (asked) mark("wrong", "");
        else input.blur();
      }
    });
  }

  /* ---- Keys ---- */

  const onControl = (event) =>
    event.target instanceof Element && Boolean(event.target.closest("button, a, summary"));
  const MOVE_KEYS = new Set(["j", "J", "k", "K", "ArrowDown", "ArrowUp"]);
  const ACT_KEYS = new Set([
    "1", "2", "e", "E", "s", "S", "f", "F", "c", "C", "a", "A", "x", "X", "o", "O", "w", "W",
    "Enter", "Escape",
  ]);
  const INBOX_KEYS = new Set([...MOVE_KEYS, ...ACT_KEYS]);

  FL.onKey((event) => {
    const key = event.key;
    // Holding 1 must not mark the proposals that slide up after it, unseen: an auto-repeated
    // key acts once. Only moving (J/K, arrows) repeats.
    if (event.repeat && !MOVE_KEYS.has(key)) return ACT_KEYS.has(key);
    if ($("[data-receipt]") && (key === "c" || key === "C")) {
      copyReceipt();
      return true;
    }
    if (!currentId) return false;
    if (busy) return INBOX_KEYS.has(key); // swallowed until the next proposal is up
    switch (key) {
      case "j":
      case "J":
      case "ArrowDown":
        move(1);
        return true;
      case "k":
      case "K":
      case "ArrowUp":
        move(-1);
        return true;
      case "1":
        if (isSpec(currentId)) return false;
        mark("useful", reasonText(currentId));
        return true;
      case "2":
        if (isSpec(currentId)) return false;
        if (lockedWhy(currentId)) mark("wrong", "");
        else wrongKey();
        return true;
      case "e":
      case "E":
        if (isSpec(currentId) || lockedWhy(currentId)) return false;
        openReason("note");
        return true;
      case "a":
      case "A":
        if (!isSpec(currentId)) return false;
        decide("approve");
        return true;
      case "x":
      case "X":
        if (!isSpec(currentId)) return false;
        rejectKey();
        return true;
      case "o":
      case "O": {
        const article = articleFor(currentId);
        if (!article || !article.querySelector("[data-open-pr]")) return false;
        openPr();
        return true;
      }
      case "w":
      case "W":
        return withdrawKey();
      case "s":
      case "S":
        skip();
        return true;
      case "f":
      case "F":
        return toggleFocus();
      case "Enter":
        return !onControl(event) && openDetail();
      case "Escape":
        if (closeDetail()) return true;
        if (document.body.classList.contains("focus-mode")) return toggleFocus(false);
        return false;
      default:
        return false;
    }
  });
})();

/* ---- Ticket timeline: O opens the ticket's built change (suggest), W withdraws its fix.
   Approvers only; the forms work without the script, which adds the keys. W puts the cursor
   in the optional reason: ↵ withdraws, Esc leaves it. ---- */
(function () {
  "use strict";

  const root = document.querySelector("[data-tl-fix]");
  if (!root) return;
  const FL = window.Firstline;
  const locked = (button) => root.dataset.why || button.title || "Not available here.";

  FL.onKey((event) => {
    const key = event.key;
    const open = key === "o" || key === "O";
    const off = key === "w" || key === "W";
    if (!open && !off) return false;
    if (event.repeat) return true;
    const button = root.querySelector(open ? "[data-tl-open]" : "[data-tl-withdraw]");
    if (!button) return false;
    if (button.disabled) FL.toast(locked(button));
    else if (open) button.click();
    else root.querySelector("[data-tl-reason]").focus();
    return true;
  });

  root.addEventListener("keydown", (event) => {
    const input = event.target instanceof Element && event.target.closest("[data-tl-reason]");
    if (input && event.key === "Escape" && !event.shiftKey) {
      event.preventDefault();
      input.blur();
    }
  });
})();
