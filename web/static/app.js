(() => {
  "use strict";

  function defaultRecFilters() {
    return {
      text: "", ctype: "", status: "", seen: "", year: "", overdue: false, favorites_only: false,
      origin_entity_id: "", recipient_entity_id: "", intended_entity_id: "",
      branch_id: "", department_id: "", person_id: "", position_id: "",
      is_copy: "", response_required: "", response_status: "", presentation_state: "", has_attachments: "", has_links: "",
      date_from: "", date_to: "", sort: "date_desc", showAdvanced: false,
    };
  }

  const state = {
    boot: null,
    view: "dashboard",
    filters: {
      correspondence: defaultRecFilters(),
      signal: defaultRecFilters(),
    },
    lookupKind: "entity",
    pollTimer: null,
    locked: false,
    idleTimer: null,
    yearsCache: null,
  };

  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function esc(v) {
    return String(v ?? "")
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;")
      .replaceAll('"', "&quot;")
      .replaceAll("'", "&#39;");
  }

  function toast(msg, kind = "") {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    $("#toast-container").appendChild(el);
    setTimeout(() => el.remove(), 3500);
  }

  const TOKEN_KEY = "cs_session_token";
  function getToken() {
    try { return sessionStorage.getItem(TOKEN_KEY) || ""; } catch { return ""; }
  }
  function setToken(tok) {
    try { if (tok) sessionStorage.setItem(TOKEN_KEY, tok); else sessionStorage.removeItem(TOKEN_KEY); } catch {}
  }
  function authedUrl(url) {
    let inIframe = false;
    try { inIframe = window.self !== window.top; } catch { inIframe = true; }
    if (!inIframe) return url;
    const tok = getToken();
    if (!tok) return url;
    return url + (url.includes("?") ? "&" : "?") + "token=" + encodeURIComponent(tok);
  }

  async function api(url, opts = {}) {
    const cfg = { credentials: "same-origin", ...opts };
    const tok = getToken();
    cfg.headers = { ...(cfg.headers || {}) };
    if (tok) cfg.headers["X-Session-Token"] = tok;
    if (cfg.body && !(cfg.body instanceof FormData) && typeof cfg.body === "object") {
      cfg.headers["Content-Type"] = "application/json";
      cfg.body = JSON.stringify(cfg.body);
    }
    const res = await fetch(url, cfg);
    if (res.status === 401 && !url.startsWith("/api/auth/")) {
      setToken("");
      await bootstrap();
      throw new Error("انتهت الجلسة. سجّل الدخول مرة أخرى.");
    }
    const ct = res.headers.get("content-type") || "";
    const data = ct.includes("application/json") ? await res.json() : await res.text();
    if (!res.ok) {
      const msg = (data && data.detail) ? data.detail : (typeof data === "string" ? data : "حدث خطأ غير متوقع.");
      throw new Error(msg);
    }
    return data;
  }

  function can(perm) {
    return Boolean(state.boot && state.boot.permissions && state.boot.permissions[perm]);
  }

  // Modal helpers
  const modal = $("#modal-dialog");
  $("#modal-close").addEventListener("click", () => modal.close());
  modal.addEventListener("click", (e) => { if (e.target === modal) modal.close(); });

  function openModal(title, html) {
    $("#modal-title").textContent = title;
    $("#modal-body").innerHTML = html;
    modal.showModal();
  }
  function closeModal() {
    if (modal.open) modal.close();
  }
  function confirmAction(message) {
    return new Promise((resolve) => {
      openModal("تأكيد الإجراء", `
        <div class="form-stack">
          <p style="margin:0">${esc(message)}</p>
          <div class="actions-row" style="justify-content:flex-end">
            <button type="button" id="confirm-no" class="btn btn-ghost">إلغاء</button>
            <button type="button" id="confirm-yes" class="btn btn-danger">تأكيد</button>
          </div>
        </div>
      `);
      const done = (val) => { closeModal(); resolve(val); };
      $("#confirm-yes", modal).addEventListener("click", () => done(true), { once: true });
      $("#confirm-no", modal).addEventListener("click", () => done(false), { once: true });
      modal.addEventListener("cancel", () => resolve(false), { once: true });
    });
  }

  function openAttachmentPreview(url, name) {
    const lower = String(name || "").toLowerCase();
    const isImg = /\.(png|jpe?g|gif|webp|bmp|svg)$/.test(lower);
    const isPdf = /\.pdf$/.test(lower);
    const safeUrl = authedUrl(url);
    const dlUrl = authedUrl(url + (url.includes("?") ? "&" : "?") + "download=true");
    let previewHtml = "";
    if (isImg) {
      previewHtml = `<div style="text-align:center"><img class="att-preview-img" src="${safeUrl}" alt="${esc(name)}" /></div>`;
    } else if (isPdf) {
      previewHtml = `<iframe class="att-preview-frame" src="${safeUrl}" title="${esc(name)}"></iframe>`;
    } else {
      previewHtml = `<div class="alert alert-info" style="margin:12px 0">هذا النوع من الملفات لا يدعم المعاينة المباشرة داخل المتصفح. يمكنك تنزيله أو فتحه في تبويب جديد.</div>`;
    }
    openModal(`👁 معاينة المرفق — ${name || "مرفق"}`, `
      <div class="form-stack">
        ${previewHtml}
        <div class="actions-row" style="justify-content:flex-end;margin-top:8px">
          <a class="btn btn-secondary btn-sm" href="${safeUrl}" target="_blank">↗ فتح في تبويب جديد</a>
          <a class="btn btn-primary btn-sm" href="${dlUrl}">⬇ تنزيل الملف</a>
        </div>
      </div>
    `);
  }

  // Dark mode helper
  function applySavedTheme() {
    try {
      const dark = localStorage.getItem("cs_theme") === "dark";
      document.documentElement.classList.toggle("dark-theme", dark);
      const btn = $("#btn-theme-toggle");
      if (btn) btn.textContent = dark ? "☀" : "🌙";
    } catch (_) {}
  }
  applySavedTheme();

  // Idle auto-lock & manual lock screen
  function showLockScreen(reasonText = "تم قفل الشاشة تلقائياً بعد فترة من الخمول.") {
    if (!state.boot?.authenticated || state.locked) return;
    state.locked = true;
    const ov = $("#lock-screen-overlay");
    if (!ov) return;
    const u = state.boot.user || {};
    const lbl = u.full_name && u.full_name !== u.username ? `${u.full_name} (${u.username})` : (u.username || "");
    if ($("#lock-user-label")) $("#lock-user-label").textContent = lbl;
    if ($("#lock-reason")) $("#lock-reason").textContent = reasonText;
    if ($("#lock-error")) $("#lock-error").classList.add("hidden");
    if ($("#lock-password")) $("#lock-password").value = "";
    ov.classList.remove("hidden");
    setTimeout(() => $("#lock-password")?.focus(), 40);
  }

  function hideLockScreen() {
    state.locked = false;
    $("#lock-screen-overlay")?.classList.add("hidden");
    resetIdleTimer();
  }

  function resetIdleTimer() {
    if (state.idleTimer) { clearTimeout(state.idleTimer); state.idleTimer = null; }
    if (!state.boot?.authenticated || state.locked) return;
    const mins = Number(state.boot.idle_lock_minutes ?? 15);
    if (!mins || mins <= 0) return;
    state.idleTimer = setTimeout(() => {
      showLockScreen(`تم قفل الشاشة تلقائياً بعد ${mins} دقيقة من الخمول.`);
    }, mins * 60 * 1000);
  }

  ["mousemove", "mousedown", "keydown", "touchstart", "scroll"].forEach((ev) => {
    window.addEventListener(ev, () => {
      if (state.boot?.authenticated && !state.locked) resetIdleTimer();
    }, { passive: true });
  });

  // Register offline Service Worker (PWA)
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/static/sw.js").catch(() => {});
  }

  // ---------------------------------------------------------------- Bootstrap & Auth
  async function bootstrap() {
    state.boot = await api("/api/bootstrap");
    if (!state.boot.authenticated) {
      if (state.pollTimer) { clearInterval(state.pollTimer); state.pollTimer = null; }
      if (state.idleTimer) { clearTimeout(state.idleTimer); state.idleTimer = null; }
      state.locked = false;
      $("#lock-screen-overlay")?.classList.add("hidden");
      $("#app-shell").classList.add("hidden");
      $("#auth-screen").classList.remove("hidden");
      if (state.boot.has_users) {
        $("#login-form").classList.remove("hidden");
        $("#firstrun-form").classList.add("hidden");
      } else {
        $("#firstrun-form").classList.remove("hidden");
        $("#login-form").classList.add("hidden");
      }
      return;
    }

    $("#auth-screen").classList.add("hidden");
    $("#app-shell").classList.remove("hidden");
    renderTopbar();
    applyNavPermissions();
    resetIdleTimer();
    await loadView(state.view);

    if (!state.pollTimer) {
      state.lastActivity = Date.now();
      state.idleWarned = false;
      const touchActivity = () => { state.lastActivity = Date.now(); };
      if (!state._activityBound) {
        state._activityBound = true;
        ["mousemove", "keydown", "click", "scroll", "touchstart"].forEach((ev) => {
          document.addEventListener(ev, touchActivity, { passive: true });
        });
        document.addEventListener("keydown", (e) => {
          const modalOpen = !$("#modal-backdrop")?.classList.contains("hidden");
          if (e.key === "Escape" && modalOpen) {
            e.preventDefault();
            closeModal();
            return;
          }
          if (e.key === "/" && !modalOpen && !e.ctrlKey && !e.metaKey && !e.altKey) {
            const tag = (document.activeElement?.tagName || "").toLowerCase();
            if (tag === "input" || tag === "textarea" || tag === "select") return;
            const searchEl = $("#view-root input[type='search'], #view-root input[name='text']");
            if (searchEl) {
              e.preventDefault();
              searchEl.focus();
              searchEl.select?.();
            }
          }
        });
      }
      state.pollTimer = setInterval(async () => {
        try {
          const idleMs = Date.now() - (state.lastActivity || Date.now());
          const modalOpen = !$("#modal-backdrop")?.classList.contains("hidden");
          // Warn at 28 minutes of inactivity (2 min before 30-min server idle timeout)
          if (idleMs >= 28 * 60 * 1000 && !state.idleWarned && !modalOpen) {
            state.idleWarned = true;
            openModal("⏳ تنبيه خمول الجلسة", `
              <div class="form-stack">
                <p style="margin:0;font-size:14px">لم يُسجَّل أي نشاط منذ 28 دقيقة. ستنتهي جلستك تلقائياً خلال دقيقتين حمايةً للبيانات.</p>
                <div class="actions-row" style="justify-content:flex-end">
                  <button type="button" id="btn-idle-logout" class="btn btn-danger-outline">تسجيل الخروج الآن</button>
                  <button type="button" id="btn-idle-stay" class="btn btn-primary">متابعة الجلسة</button>
                </div>
              </div>
            `);
            $("#btn-idle-stay", modal)?.addEventListener("click", async () => {
              state.lastActivity = Date.now();
              state.idleWarned = false;
              closeModal();
              try { await api("/api/bootstrap"); } catch {}
              toast("تم تجديد الجلسة بنجاح.", "success");
            });
            $("#btn-idle-logout", modal)?.addEventListener("click", async () => {
              closeModal();
              try { await api("/api/auth/logout", { method: "POST" }); } catch {}
              setToken("");
              location.reload();
            });
            return;
          }

          const b = await api("/api/bootstrap");
          if (b.authenticated) {
            state.boot.unread_notifications = b.unread_notifications;
            updateNotifBadge();
            // Soft auto-refresh read-only live views when no modal is open & no field is focused
            const tag = (document.activeElement?.tagName || "").toLowerCase();
            const typing = tag === "input" || tag === "textarea" || tag === "select";
            if (!modalOpen && !typing && ["dashboard", "followup", "distribution", "notifications"].includes(state.view)) {
              const scroller = $(".content") || document.scrollingElement;
              const prevScroll = scroller ? scroller.scrollTop : 0;
              await loadView(state.view);
              if (scroller) scroller.scrollTop = prevScroll;
            }
          }
        } catch (_) { /* ignore transient */ }
      }, 45000);
    }
  }

  function updateNotifBadge() {
    const n = state.boot?.unread_notifications || 0;
    const badge = $("#notif-badge");
    if (badge) {
      badge.textContent = String(n);
      badge.classList.toggle("hidden", n <= 0);
    }
    const sideBadge = $("#side-notif-badge");
    if (sideBadge) {
      sideBadge.textContent = String(n);
      sideBadge.classList.toggle("hidden", n <= 0);
    }
  }

  async function renderTopbar() {
    const u = state.boot.user;
    const displayName = u.full_name && u.full_name !== u.username ? `${u.full_name} (${u.username})` : u.username;
    $("#top-user-name").textContent = displayName;
    $("#top-user-role").textContent = u.role_label;
    if ($("#side-user-name")) $("#side-user-name").textContent = u.full_name || u.username;
    if ($("#side-user-role")) $("#side-user-role").textContent = u.role_label;
    $("#btn-scope-mine").classList.toggle("active", state.boot.view_mode === "mine" && !state.boot.view_as);
    $("#btn-scope-all").classList.toggle("active", state.boot.view_mode === "all" && !state.boot.view_as);
    $("#btn-scope-view-as")?.classList.toggle("active", Boolean(state.boot.view_as));
    updateNotifBadge();

    // AccountStrip: مطابق لشريط الحساب في الديسكتوب
    const info = state.boot.account_info || {};
    const pills = [];
    const personLbl = info.person || info.person_name || "";
    const branchLbl = info.branch || info.branch_name || "";
    const posList = (info.position_names || info.positions || [])
      .map((p) => (typeof p === "string" ? p : (p?.name || "")))
      .filter(Boolean);

    pills.push(`<span class="account-pill" title="الشخص المرتبط"><span class="muted">الحساب يخص:</span> ${esc(personLbl || "غير مرتبط")}</span>`);
    pills.push(`<span class="account-pill" title="الفرع"><span class="muted">الفرع:</span> ${esc(branchLbl || "غير مرتبط")}</span>`);
    pills.push(`<span class="account-pill" title="العمل الإضافي"><span class="muted">العمل الإضافي:</span> ${esc(posList.length ? posList.join("، ") : "لا يوجد")}</span>`);
    if (!personLbl && !branchLbl) {
      pills.push(`<button type="button" id="btn-account-link-warn" class="account-warn-pill" title="هذا الحساب غير مربوط بشخص أو فرع">⚠ ارتباط الحساب يحتاج مراجعة</button>`);
    }
    const strip = $("#account-strip");
    if (strip) {
      strip.innerHTML = pills.join("");
      const warnBtn = $("#btn-account-link-warn", strip);
      if (warnBtn) {
        warnBtn.addEventListener("click", () => {
          if (can("manage_users")) {
            loadView("admin");
            toast("اربط الحساب بشخص أو فرع من جدول المستخدمين.", "info");
          } else {
            toast("هذا الحساب غير مربوط بشخص أو فرع — راجع مدير النظام.", "error");
          }
        });
      }
    }

    // ViewAsBanner
    const vab = $("#view-as-banner");
    if (vab) {
      if (state.boot.view_as) {
        vab.innerHTML = `
          <span>👁 وضع المعاينة (قراءة فقط): تعرض الآن المتابعة والتوزيعات باسم «${esc(state.boot.view_as.label || state.boot.view_as.username || "")}»</span>
          <button type="button" id="btn-clear-view-as" class="btn btn-sm btn-secondary">إلغاء المعاينة</button>
        `;
        vab.classList.remove("hidden");
        $("#btn-clear-view-as", vab).addEventListener("click", async () => {
          await api("/api/scope/view-as", { method: "POST", body: { user_id: null } });
          toast("تم إلغاء وضع عرض حساب الشخص.");
          await bootstrap();
        });
      } else {
        vab.classList.add("hidden");
      }
    }

    const warns = info.warnings || [];
    const wb = $("#account-warnings");
    if (warns.length && state.boot.view_mode === "mine") {
      wb.textContent = warns.join(" • ");
      wb.classList.remove("hidden");
    } else {
      wb.classList.add("hidden");
    }

    const vaWrap = $("#view-as-wrap");
    if (can("manage_users")) {
      vaWrap.classList.remove("hidden");
      try {
        const { accounts } = await api("/api/scope/accounts");
        const sel = $("#view-as-select");
        const cur = state.boot.view_as ? String(state.boot.view_as.id) : "";
        sel.innerHTML = `<option value="">👤 عرض حساب شخص (افتراضي)</option>` +
          accounts.map((a) => `<option value="${a.id}" ${String(a.id) === cur ? "selected" : ""}>${esc(a.label)} (${esc(a.role_label)})</option>`).join("");
      } catch (_) {}
    } else {
      vaWrap.classList.add("hidden");
    }
  }

  // Font settings (localStorage, matching Desktop font preferences)
  function applySavedFont() {
    try {
      const fSize = localStorage.getItem("cs_font_size");
      const fFam = localStorage.getItem("cs_font_family");
      if (fSize) document.documentElement.style.setProperty("--app-font-size", `${Number(fSize)}px`);
      if (fFam) document.documentElement.style.setProperty("--app-font-family", fFam);
    } catch (_) {}
  }
  applySavedFont();

  const fontBtn = $("#btn-font-settings");
  if (fontBtn) {
    fontBtn.addEventListener("click", () => {
      let curSize = "14";
      let curFam = '"Cairo", "Segoe UI", Tahoma, Arial, sans-serif';
      try {
        curSize = localStorage.getItem("cs_font_size") || "14";
        curFam = localStorage.getItem("cs_font_family") || curFam;
      } catch (_) {}
      openModal("إعدادات الخط وحجم العرض", `
        <form id="font-settings-form" class="form-stack">
          <label class="field">
            <span>حجم الخط (بكسل): <strong id="font-size-val">${esc(curSize)}</strong>px</span>
            <input type="range" name="font_size" id="font-size-range" min="11" max="20" step="1" value="${esc(curSize)}" />
          </label>
          <label class="field">
            <span>نوع الخط</span>
            <select name="font_family">
              <option value='"Cairo", "Segoe UI", Tahoma, Arial, sans-serif' ${curFam.includes("Cairo") ? "selected" : ""}>Cairo / الافتراضي</option>
              <option value='Tahoma, Arial, sans-serif' ${curFam.startsWith("Tahoma") ? "selected" : ""}>Tahoma (كلاسيكي)</option>
              <option value='"Segoe UI", Arial, sans-serif' ${curFam.startsWith('"Segoe UI"') ? "selected" : ""}>Segoe UI</option>
              <option value='Arial, sans-serif' ${curFam.startsWith("Arial") ? "selected" : ""}>Arial</option>
            </select>
          </label>
          <div class="actions-row" style="justify-content:space-between">
            <button type="button" id="btn-font-reset" class="btn btn-ghost btn-sm">استعادة الافتراضي</button>
            <div class="actions-row">
              <button type="button" id="btn-font-cancel" class="btn btn-ghost">إلغاء</button>
              <button type="submit" class="btn btn-primary">حفظ وتطبيق الخط</button>
            </div>
          </div>
        </form>
      `);
      const rng = $("#font-size-range", modal);
      rng.addEventListener("input", () => { $("#font-size-val", modal).textContent = rng.value; });
      $("#btn-font-cancel", modal).addEventListener("click", closeModal);
      $("#btn-font-reset", modal).addEventListener("click", () => {
        try { localStorage.removeItem("cs_font_size"); localStorage.removeItem("cs_font_family"); } catch (_) {}
        document.documentElement.style.removeProperty("--app-font-size");
        document.documentElement.style.removeProperty("--app-font-family");
        toast("تمت استعادة الخط الافتراضي.", "success");
        closeModal();
      });
      $("#font-settings-form", modal).addEventListener("submit", (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        const sz = String(fd.get("font_size") || "14");
        const fam = String(fd.get("font_family") || '"Cairo", "Segoe UI", Tahoma, Arial, sans-serif');
        try { localStorage.setItem("cs_font_size", sz); localStorage.setItem("cs_font_family", fam); } catch (_) {}
        applySavedFont();
        toast("تم حفظ وتطبيق الخط.", "success");
        closeModal();
      });
    });
  }

  // First-run backup restore (allowed only when no users exist)
  const frRestoreInput = $("#firstrun-restore-input");
  if (frRestoreInput) {
    frRestoreInput.addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        let bakPass = "";
        const inspectWith = async (pwd) => {
          const fd = new FormData();
          fd.append("file", file);
          if (pwd) fd.append("password", pwd);
          return api("/api/backup/inspect", { method: "POST", body: fd });
        };
        let info = await inspectWith("");
        if (info.requires_password) {
          bakPass = window.prompt("هذه النسخة الاحتياطية مشفّرة (AES-256). أدخل كلمة مرور فك التشفير:") || "";
          if (!bakPass) { e.target.value = ""; return; }
          info = await inspectWith(bakPass);
        }
        const recs = info.records || {};
        const ok = await confirmAction(
          `استعادة نسخة احتياطية (${file.name})؟\nمكاتبات: ${recs.correspondence ?? 0} • إشارات: ${recs.signals ?? 0} • مستخدمون: ${recs.users ?? 0}.\nبعد الاستعادة سجّل الدخول بحسابك القديم.`
        );
        if (!ok) { e.target.value = ""; return; }
        const fd = new FormData();
        fd.append("file", file);
        if (bakPass) fd.append("password", bakPass);
        await api("/api/backup/restore", { method: "POST", body: fd });
        toast("تمت استعادة النسخة الاحتياطية بنجاح. سجّل الدخول بحسابك القديم.", "success");
        await bootstrap();
      } catch (ex) {
        toast(ex.message, "error");
        e.target.value = "";
      }
    });
  }

  function applyNavPermissions() {
    $$("#main-nav .nav-item").forEach((btn) => {
      const p = btn.dataset.perm;
      btn.classList.toggle("hidden", Boolean(p && !can(p)));
    });
  }

  // Sidebar collapse & Quick refresh
  const toggleSideBtn = $("#btn-toggle-sidebar");
  const expandSideBtn = $("#btn-expand-sidebar");
  const setSidebarCollapsed = (collapsed) => {
    $("#app-shell").classList.toggle("sidebar-collapsed", collapsed);
    if (expandSideBtn) expandSideBtn.classList.toggle("hidden", !collapsed);
    try { localStorage.setItem("cs_sidebar_collapsed", collapsed ? "1" : "0"); } catch (_) {}
  };
  if (toggleSideBtn) {
    try {
      if (localStorage.getItem("cs_sidebar_collapsed") === "1") setSidebarCollapsed(true);
    } catch (_) {}
    toggleSideBtn.addEventListener("click", () => {
      setSidebarCollapsed(!$("#app-shell").classList.contains("sidebar-collapsed"));
    });
  }
  if (expandSideBtn) {
    expandSideBtn.addEventListener("click", () => setSidebarCollapsed(false));
  }
  const navNotifBtn = $("#nav-notifications");
  if (navNotifBtn) {
    navNotifBtn.addEventListener("click", () => $("#btn-notifications")?.click());
  }
  const refreshBtn = $("#btn-refresh-view");
  if (refreshBtn) {
    refreshBtn.addEventListener("click", async () => {
      await loadView(state.view);
      toast("تم تحديث البيانات.", "success");
    });
  }

  $("#login-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const err = $("#login-error");
    err.classList.add("hidden");
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/auth/login", { method: "POST", body: Object.fromEntries(fd.entries()) });
      if (res && res.token) setToken(res.token);
      e.target.reset();
      await bootstrap();
    } catch (ex) {
      err.textContent = ex.message;
      err.classList.remove("hidden");
    }
  });

  $("#firstrun-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    const err = $("#firstrun-error");
    err.classList.add("hidden");
    const fd = new FormData(e.target);
    try {
      const res = await api("/api/auth/first-run", { method: "POST", body: Object.fromEntries(fd.entries()) });
      if (res && res.token) setToken(res.token);
      e.target.reset();
      await bootstrap();
    } catch (ex) {
      err.textContent = ex.message;
      err.classList.remove("hidden");
    }
  });

  $("#btn-logout").addEventListener("click", async () => {
    await api("/api/auth/logout", { method: "POST" });
    setToken("");
    await bootstrap();
  });

  $("#btn-scope-mine").addEventListener("click", async () => {
    await api("/api/scope/mode", { method: "POST", body: { mode: "mine" } });
    await bootstrap();
  });
  $("#btn-scope-all").addEventListener("click", async () => {
    await api("/api/scope/mode", { method: "POST", body: { mode: "all" } });
    await bootstrap();
  });

  async function openViewAsModal() {
    try {
      const res = await api("/api/scope/accounts");
      const accounts = res.accounts || [];
      let selectedId = state.boot?.view_as?.id || null;
      openModal("عرض حساب شخص", `
        <div class="form-stack">
          <div class="muted" style="font-size:12px">اختر حساباً لمعاينة بياناته ومتأخراته (للعرض فقط — لا يغيّر حسابك ولا ينفّذ أي إجراء نيابةً عنه). اضغط مرتين على أي صف للاختيار.</div>
          <input type="search" id="va-search-inp" class="rec-search-input" placeholder="🔍 ابحث باسم الشخص أو الحساب أو الفرع أو العمل الإضافي..." />
          <div class="table-wrap" style="max-height:360px;overflow:auto">
            <table>
              <thead><tr><th>الحساب</th><th>الشخص</th><th>الفرع</th><th>العمل الإضافي</th></tr></thead>
              <tbody id="va-tbody"></tbody>
            </table>
          </div>
          <div class="actions-row" style="justify-content:space-between;align-items:center">
            <span id="va-count-lbl" class="muted" style="font-size:12px"></span>
            <div class="actions-row">
              ${state.boot?.view_as ? `<button type="button" id="btn-va-clear" class="btn btn-secondary btn-sm">إنهاء المعاينة</button>` : ""}
              <button type="button" id="btn-va-cancel" class="btn btn-secondary btn-sm">إلغاء</button>
              <button type="button" id="btn-va-apply" class="btn btn-success btn-sm">عرض متأخرات هذا الحساب</button>
            </div>
          </div>
        </div>
      `);
      const tbody = $("#va-tbody", modal);
      const countLbl = $("#va-count-lbl", modal);
      const applySelection = async (uid) => {
        await api("/api/scope/view-as", { method: "POST", body: { user_id: uid } });
        closeModal();
        toast(uid ? "تم تفعيل وضع عرض حساب الشخص (للمتابعة والتوزيعات)." : "تم إلغاء وضع عرض حساب الشخص.", "success");
        await bootstrap();
      };
      const draw = (q = "") => {
        const needle = q.trim().toLowerCase();
        const filtered = accounts.filter((a) => {
          const hay = `${a.username || ""} ${a.full_name || ""} ${a.person || ""} ${a.branch || ""} ${(a.positions || []).join(" ")}`.toLowerCase();
          return !needle || hay.includes(needle);
        });
        countLbl.textContent = `${filtered.length} من ${accounts.length} حساب`;
        tbody.innerHTML = filtered.length ? filtered.map((a) => `
          <tr class="va-row ${selectedId === a.id ? "rec-selected" : ""}" data-id="${a.id}" style="cursor:pointer">
            <td><strong>${esc(a.username || a.full_name || "")}</strong></td>
            <td>${esc(a.person || "غير مرتبط")}</td>
            <td>${esc(a.branch || "غير مرتبط")}</td>
            <td>${esc((a.positions || []).length ? a.positions.join("، ") : "—")}</td>
          </tr>
        `).join("") : `<tr><td colspan="4" class="empty-cell">لا توجد حسابات مطابقة.</td></tr>`;
        $$(".va-row", tbody).forEach((tr) => {
          tr.addEventListener("click", () => {
            selectedId = Number(tr.dataset.id);
            $$(".va-row", tbody).forEach((r) => r.classList.toggle("rec-selected", Number(r.dataset.id) === selectedId));
          });
          tr.addEventListener("dblclick", () => applySelection(Number(tr.dataset.id)));
        });
      };
      draw();
      $("#va-search-inp", modal).addEventListener("input", (e) => draw(e.target.value));
      $("#btn-va-cancel", modal).addEventListener("click", closeModal);
      $("#btn-va-clear", modal)?.addEventListener("click", () => applySelection(null));
      $("#btn-va-apply", modal).addEventListener("click", () => {
        if (!selectedId) { toast("اختر حساباً من الجدول أولاً.", "error"); return; }
        applySelection(selectedId);
      });
    } catch (ex) { toast(ex.message, "error"); }
  }

  $("#btn-scope-view-as")?.addEventListener("click", openViewAsModal);

  $("#view-as-select").addEventListener("change", async (e) => {
    const val = e.target.value ? Number(e.target.value) : null;
    await api("/api/scope/view-as", { method: "POST", body: { user_id: val } });
    toast(val ? "تم تفعيل وضع عرض حساب الشخص (للمتابعة والتوزيعات)." : "تم إلغاء وضع عرض حساب الشخص.");
    await bootstrap();
  });

  $("#btn-change-pass").addEventListener("click", () => {
    openModal("تغيير كلمة المرور", `
      <form id="chg-pass-form" class="form-stack">
        <label class="field"><span>كلمة المرور الحالية</span><input type="password" name="old_password" required /></label>
        <label class="field"><span>كلمة المرور الجديدة (8 أحرف فأكثر: حروف وأرقام)</span><input type="password" name="new_password" required minlength="8" /></label>
        <button class="btn btn-primary" type="submit">حفظ كلمة المرور</button>
      </form>
    `);
    $("#chg-pass-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        await api("/api/auth/password", { method: "POST", body: Object.fromEntries(new FormData(e.target).entries()) });
        toast("تم تغيير كلمة المرور بنجاح.", "success");
        closeModal();
      } catch (ex) { toast(ex.message, "error"); }
    });
  });

  $("#btn-notifications").addEventListener("click", () => loadView("notifications"));

  // Topbar Refresh, Dark Mode, Manual Lock & Ctrl+L
  $("#btn-refresh-top")?.addEventListener("click", async () => {
    try {
      invalidateLookupsCache();
      const b = await api("/api/bootstrap");
      if (b.authenticated) {
        state.boot.unread_notifications = b.unread_notifications;
        state.boot.idle_lock_minutes = b.idle_lock_minutes;
        updateNotifBadge();
      }
      await loadView(state.view);
      toast("تم تحديث البيانات.", "success");
    } catch (ex) { toast(ex.message, "error"); }
  });

  $("#btn-theme-toggle")?.addEventListener("click", () => {
    const isDark = document.documentElement.classList.toggle("dark-theme");
    try { localStorage.setItem("cs_theme", isDark ? "dark" : "light"); } catch (_) {}
    const btn = $("#btn-theme-toggle");
    if (btn) btn.textContent = isDark ? "☀" : "🌙";
  });

  $("#btn-lock-top")?.addEventListener("click", () => {
    showLockScreen("تم قفل الشاشة يدوياً لحماية البيانات.");
  });

  document.addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "l" && state.boot?.authenticated && !state.locked) {
      e.preventDefault();
      showLockScreen("تم قفل الشاشة بالاختصار Ctrl+L.");
    }
  });

  $("#lock-form")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const errEl = $("#lock-error");
    errEl?.classList.add("hidden");
    const pwd = String($("#lock-password")?.value || "");
    if (!pwd) return;
    try {
      const res = await api("/api/auth/verify-password", { method: "POST", body: { password: pwd } });
      if (res && res.ok) {
        hideLockScreen();
        toast("تم فتح الشاشة بنجاح.", "success");
      } else {
        if (errEl) { errEl.textContent = "كلمة المرور غير صحيحة."; errEl.classList.remove("hidden"); }
      }
    } catch (ex) {
      if (errEl) { errEl.textContent = ex.message || "كلمة المرور غير صحيحة."; errEl.classList.remove("hidden"); }
    }
  });

  $("#btn-lock-switch")?.addEventListener("click", async () => {
    try { await api("/api/auth/logout", { method: "POST" }); } catch (_) {}
    setToken("");
    hideLockScreen();
    await bootstrap();
  });

  // Navigation
  $$("#main-nav .nav-item").forEach((btn) => {
    if (btn.dataset.view) {
      btn.addEventListener("click", () => loadView(btn.dataset.view));
    }
  });

  const notifState = { seg: "new" };

  async function renderNotifications(root) {
    const data = await api("/api/notifications?limit=200");
    const allItems = data.items || [];
    state.boot.unread_notifications = data.unread ?? 0;
    updateNotifBadge();

    const isCo = Boolean(data.is_commander || state.boot?.is_commander);
    const seenLabel = isCo ? "✔ Seen by CO" : "✔ Seen";
    const isNew = (n) => Boolean(n.unread);
    const isSeen = (n) => !n.unread;
    const filtered = allItems.filter((n) => {
      if (notifState.seg === "new") return isNew(n);
      if (notifState.seg === "seen") return isSeen(n);
      return true;
    });
    const newCnt = allItems.filter(isNew).length;
    const seenCnt = allItems.filter(isSeen).length;

    root.innerHTML = `
      <div class="dash-header">
        <div>
          <h2 style="margin:0">الإشعارات <span class="badge badge-info">${allItems.length}</span></h2>
          <div class="dash-sub">إشعارات الفرع والشخص والعمل الإضافي — تحديث لحظي صامت</div>
        </div>
        <div class="actions-row">
          <button type="button" id="btn-notifs-read-all" class="btn btn-success btn-sm">✔ تعليم الكل كمقروء</button>
          <button type="button" id="btn-notifs-refresh" class="btn btn-secondary btn-sm">تحديث</button>
        </div>
      </div>

      <div class="dash-seg-bar" role="tablist">
        <button type="button" class="dash-seg-btn notif-seg-btn ${notifState.seg === "new" ? "active" : ""}" data-seg="new">🆕 الجديد (${newCnt})</button>
        <button type="button" class="dash-seg-btn notif-seg-btn ${notifState.seg === "seen" ? "active" : ""}" data-seg="seen">${seenLabel} (${seenCnt})</button>
        <button type="button" class="dash-seg-btn notif-seg-btn ${notifState.seg === "all" ? "active" : ""}" data-seg="all">🔔 الكل (${allItems.length})</button>
      </div>

      <div class="table-wrap">
        <table>
          <thead><tr><th style="width:92px">الحالة</th><th>الإشعار والتفاصيل</th><th>المستخدم</th><th>الوقت</th><th>إجراءات</th></tr></thead>
          <tbody>
            ${filtered.length ? filtered.map((n) => {
              const recKind = (n.kind === "signal" || n.entity === "signal") ? "signal"
                : ((n.kind === "correspondence" || n.entity === "correspondence") ? "correspondence" : "");
              const recId = n.record_id || n.entity_id || "";
              return `
                <tr style="${n.unread ? "background:#eff6ff;font-weight:600" : ""}">
                  <td>${n.unread ? `<span class="badge badge-info">جديد</span>` : `<span class="badge badge-success">${isCo ? "Seen by CO" : "Seen"}</span>`}</td>
                  <td>${esc(n.icon || "")} ${esc(n.text || "")}</td>
                  <td>${esc(n.who || "—")}</td>
                  <td style="font-size:12px">${esc(n.when || "—")}</td>
                  <td>
                    <div class="actions-row">
                      ${recKind && recId ? `<button class="btn btn-sm btn-success notif-open-rec" data-id="${n.id}" data-kind="${recKind}" data-rid="${recId}">📎 فتح التفاصيل</button>` : ""}
                      ${recKind && recId && can("edit") ? `<button class="btn btn-sm btn-secondary notif-edit-rec" data-id="${n.id}" data-kind="${recKind}" data-rid="${recId}">تعديل السجل</button>` : ""}
                      ${n.unread ? `<button class="btn btn-sm btn-ghost notif-mark-one" data-id="${n.id}">✔ تعليم كمقروء</button>` : ""}
                    </div>
                  </td>
                </tr>
              `;
            }).join("") : `<tr><td colspan="5" class="empty-cell">لا توجد إشعارات مطابقة حالياً.</td></tr>`}
          </tbody>
        </table>
      </div>
    `;

    $$(".notif-seg-btn", root).forEach((b) => b.addEventListener("click", () => {
      notifState.seg = b.dataset.seg;
      renderNotifications(root);
    }));
    $("#btn-notifs-refresh", root).addEventListener("click", () => renderNotifications(root));
    $("#btn-notifs-read-all", root).addEventListener("click", async () => {
      await api("/api/notifications/read-all", { method: "POST" });
      state.boot.unread_notifications = 0;
      updateNotifBadge();
      toast("تم تعليم كل الإشعارات كمقروءة.", "success");
      renderNotifications(root);
    });
    $$(".notif-mark-one", root).forEach((b) => b.addEventListener("click", async () => {
      const res = await api(`/api/notifications/${b.dataset.id}/read`, { method: "POST" });
      state.boot.unread_notifications = res.unread;
      updateNotifBadge();
      renderNotifications(root);
    }));
    $$(".notif-open-rec", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        const res = await api(`/api/notifications/${b.dataset.id}/read`, { method: "POST" });
        state.boot.unread_notifications = res.unread;
        updateNotifBadge();
      } catch (_) {}
      openRecordDetails(b.dataset.kind, Number(b.dataset.rid), () => renderNotifications(root));
    }));
    $$(".notif-edit-rec", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        const res = await api(`/api/notifications/${b.dataset.id}/read`, { method: "POST" });
        state.boot.unread_notifications = res.unread;
        updateNotifBadge();
      } catch (_) {}
      openRecordForm(b.dataset.kind, Number(b.dataset.rid), () => renderNotifications(root));
    }));
  }

  // ---- Universal Desktop Table Behavior (ui_table.py Parity: Sort + Resize + Save) ----
  function enableDesktopTables(root, viewKey = state.view) {
    if (!root) return;
    const uname = state.boot?.user?.username || "anon";
    const tables = $$("table", root);
    tables.forEach((tbl, tIdx) => {
      if (tbl.dataset.dtInit === "1") return;
      const thead = tbl.querySelector("thead");
      const tbody = tbl.querySelector("tbody");
      if (!thead || !tbody) return;
      const ths = $$("tr:first-child th", thead);
      if (!ths.length) return;
      tbl.dataset.dtInit = "1";

      const storeKey = `cs_tbl_w_${uname}_${viewKey}_${tIdx}_${ths.length}`;
      let savedWidths = null;
      try { savedWidths = JSON.parse(localStorage.getItem(storeKey) || "null"); } catch (_) {}
      if (Array.isArray(savedWidths) && savedWidths.length === ths.length) {
        const maxTotal = Math.max(400, (tbl.parentElement?.clientWidth || window.innerWidth) - 4);
        const sum = savedWidths.reduce((a, b) => a + (Number(b) || 80), 0);
        const ratio = sum > maxTotal ? (maxTotal / sum) : 1;
        ths.forEach((th, i) => {
          const w = Math.max(44, Math.round((Number(savedWidths[i]) || 90) * ratio));
          th.style.width = `${w}px`;
        });
      }

      ths.forEach((th, colIdx) => {
        const txt = (th.textContent || "").trim();
        const isActionOrChk = !txt || txt === "إجراءات" || txt === "إجراء" || th.querySelector("input[type='checkbox']");
        if (!isActionOrChk) {
          th.classList.add("sortable-th");
          const ind = document.createElement("span");
          ind.className = "sort-ind";
          th.appendChild(ind);
          th.addEventListener("click", (e) => {
            if (e.target.closest(".col-resizer, input, button")) return;
            const dir = th.dataset.sortDir === "asc" ? "desc" : "asc";
            ths.forEach((h) => {
              h.dataset.sortDir = "";
              const si = h.querySelector(".sort-ind");
              if (si) si.textContent = "";
            });
            th.dataset.sortDir = dir;
            ind.textContent = dir === "asc" ? " ▲" : " ▼";
            const rows = Array.from(tbody.querySelectorAll("tr")).filter((tr) => !tr.querySelector(".empty-cell"));
            const parseVal = (cell) => {
              const s = (cell?.textContent || "").trim();
              if (!s || s === "—") return { n: Number.NEGATIVE_INFINITY, s: "" };
              const num = Number(s.replace(/[,،\s]/g, ""));
              if (!Number.isNaN(num) && /^-?[\d.,،]+$/.test(s)) return { n: num, s };
              return { n: null, s };
            };
            rows.sort((a, b) => {
              const va = parseVal(a.children[colIdx]);
              const vb = parseVal(b.children[colIdx]);
              let cmp = 0;
              if (va.n !== null && vb.n !== null) cmp = va.n - vb.n;
              else cmp = va.s.localeCompare(vb.s, "ar", { numeric: true });
              return dir === "asc" ? cmp : -cmp;
            });
            rows.forEach((r) => tbody.appendChild(r));
          });
        }

        const resizer = document.createElement("span");
        resizer.className = "col-resizer";
        resizer.title = "اسحب لتغيير عرض العمود";
        th.style.position = "relative";
        th.appendChild(resizer);
        resizer.addEventListener("mousedown", (e) => {
          e.preventDefault();
          e.stopPropagation();
          const startX = e.clientX;
          const startW = th.getBoundingClientRect().width;
          const wrapW = tbl.parentElement?.clientWidth || window.innerWidth;
          resizer.classList.add("resizing");
          const onMove = (ev) => {
            // RTL: dragging left increases width
            const delta = startX - ev.clientX;
            const nextW = Math.max(48, Math.min(Math.round(startW + delta), Math.max(220, wrapW - 80)));
            th.style.width = `${nextW}px`;
            th.style.minWidth = `${nextW}px`;
          };
          const onUp = () => {
            resizer.classList.remove("resizing");
            document.removeEventListener("mousemove", onMove);
            document.removeEventListener("mouseup", onUp);
            try {
              const widths = ths.map((h) => Math.round(h.getBoundingClientRect().width));
              localStorage.setItem(storeKey, JSON.stringify(widths));
            } catch (_) {}
          };
          document.addEventListener("mousemove", onMove);
          document.addEventListener("mouseup", onUp);
        });
      });
    });
  }

  let _dtObserver = null;
  function ensureTableObserver() {
    if (_dtObserver) return;
    const vc = $("#view-container");
    if (!vc || typeof MutationObserver === "undefined") return;
    _dtObserver = new MutationObserver(() => {
      enableDesktopTables(vc, state.view);
    });
    _dtObserver.observe(vc, { childList: true, subtree: true });
  }

  async function loadView(view) {
    state.view = view;
    $$("#main-nav .nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === view));
    const root = $("#view-container");
    ensureTableObserver();
    root.innerHTML = `<div class="card muted">جارٍ التحميل...</div>`;
    try {
      if (view === "dashboard") await renderDashboard(root);
      else if (view === "correspondence" || view === "signal") await renderRecords(root, view);
      else if (view === "followup") await renderFollowup(root);
      else if (view === "distribution") await renderDistribution(root);
      else if (view === "visits") await renderVisits(root);
      else if (view === "voyages") await renderVoyages(root);
      else if (view === "notifications") await renderNotifications(root);
      else if (view === "lookups") await renderLookups(root);
      else if (view === "backup") await renderBackupPage(root);
      else if (view === "users" || view === "admin") await renderUsersPage(root);
      else if (view === "audit") await renderAuditPage(root);
      enableDesktopTables(root, view);
    } catch (ex) {
      root.innerHTML = `<div class="alert alert-danger">${esc(ex.message)}</div>`;
    }
  }

  function openDrillModal(title, items) {
    const list = items || [];
    openModal(`${title} (${list.length})`, `
      <div class="table-wrap">
        <table>
          <thead><tr><th>النوع</th><th>الرقم</th><th>العنوان</th><th>الجهة / المستهدف</th><th>التاريخ / الحالة</th><th>إجراء</th></tr></thead>
          <tbody>
            ${list.length ? list.map((it) => {
              const k = it.kind === "signal" ? "signal" : "correspondence";
              const rid = it.record_id || it.id;
              return `
                <tr>
                  <td>${esc(k === "signal" ? "إشارة" : "مكاتبة")} ${it.type ? `<span class="badge badge-neutral">${esc(it.type)}</span>` : ""}</td>
                  <td><strong>${esc(it.number || "")}</strong></td>
                  <td>${esc(it.title || "")}</td>
                  <td>${esc(it.target || it.party || "—")}</td>
                  <td>${esc(it.state_label || it.date || it.status || "—")}</td>
                  <td>${rid ? `<button class="btn btn-sm btn-secondary drill-open-btn" data-kind="${k}" data-id="${rid}">تفاصيل</button>` : "—"}</td>
                </tr>
              `;
            }).join("") : `<tr><td colspan="6" class="empty-cell">لا توجد عناصر مطابقة.</td></tr>`}
          </tbody>
        </table>
      </div>
    `);
    $$(".drill-open-btn", modal).forEach((b) => b.addEventListener("click", () => {
      openRecordDetails(b.dataset.kind, Number(b.dataset.id), () => loadView(state.view));
    }));
  }

  function openFollowReportDialog() {
    openModal("تخصيص تقرير المتابعة (الأعمال المتأخرة وغير المكتملة)", `
      <form id="follow-rep-form" class="form-stack">
        <div>
          <div class="muted" style="font-size:12px;margin-bottom:6px">الأقسام المشمولة في التقرير:</div>
          <div class="chip-list">
            <label class="chip-check"><input type="checkbox" name="types" value="correspondence" checked /> المكاتبات</label>
            <label class="chip-check"><input type="checkbox" name="types" value="signal" checked /> الإشارات</label>
            <label class="chip-check"><input type="checkbox" name="types" value="distribution" checked /> التوزيعات الإلكترونية</label>
            <label class="chip-check"><input type="checkbox" name="types" value="visit" checked /> الزيارات</label>
            <label class="chip-check"><input type="checkbox" name="types" value="voyage" checked /> طلعات الإبحار</label>
          </div>
        </div>
        <div class="form-grid">
          <label class="field"><span>من تاريخ</span><input type="date" name="date_from" /></label>
          <label class="field"><span>إلى تاريخ</span><input type="date" name="date_to" /></label>
          <label class="field"><span>تصفية بالجهة / الاسم (اختياري)</span><input type="text" name="party" placeholder="اسم جهة أو شخص..." /></label>
        </div>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-frep-cancel" class="btn btn-ghost">إلغاء</button>
          <button type="button" id="btn-frep-word" class="btn btn-secondary">📝 تصدير Word</button>
          <button type="submit" class="btn btn-primary">🖨️ عرض / طباعة PDF</button>
        </div>
      </form>
    `);
    const buildQuery = () => {
      const fd = new FormData($("#follow-rep-form", modal));
      const p = new URLSearchParams();
      const types = fd.getAll("types").map(String).filter(Boolean);
      if (types.length) p.set("types", types.join(","));
      if (fd.get("date_from")) p.set("date_from", String(fd.get("date_from")));
      if (fd.get("date_to")) p.set("date_to", String(fd.get("date_to")));
      if (String(fd.get("party") || "").trim()) p.set("party", String(fd.get("party")).trim());
      return p.toString();
    };
    $("#btn-frep-cancel", modal).addEventListener("click", closeModal);
    $("#btn-frep-word", modal).addEventListener("click", () => {
      const q = buildQuery();
      window.location.href = authedUrl(`/api/followup/report-word${q ? "?" + q : ""}`);
    });
    $("#follow-rep-form", modal).addEventListener("submit", (e) => {
      e.preventDefault();
      const q = buildQuery();
      window.open(authedUrl(`/api/followup/report-html${q ? "?" + q : ""}`), "_blank");
    });
  }

  // ---------------------------------------------------------------- 1. Dashboard (Desktop Parity)
  const dashState = {
    section: "overview", // overview | correspondence | signal | visits | voyages | branches | entities
    seen: "",            // "" | "seen" | "unseen"
    showFilters: false,
    text: "",
    date_from: "",
    date_to: "",
    selBranch: "",
    selEntity: "",
  };

  async function renderDashboard(root) {
    const sec = dashState.section || "overview";
    const isRecSec = ["overview", "correspondence", "signal", "branches", "entities"].includes(sec);
    const showSeen = ["overview", "correspondence", "signal"].includes(sec);

    const buildDashQuery = (extra = {}) => {
      const p = new URLSearchParams();
      if (sec === "correspondence" || sec === "signal") p.set("kind", sec);
      if (showSeen && dashState.seen) p.set("seen", dashState.seen);
      if (dashState.text) p.set("text", dashState.text);
      if (dashState.date_from) p.set("date_from", dashState.date_from);
      if (dashState.date_to) p.set("date_to", dashState.date_to);
      if (sec === "branches" && dashState.selBranch) p.set("branch_id", dashState.selBranch);
      Object.entries(extra).forEach(([k, v]) => { if (v) p.set(k, String(v)); });
      return p;
    };

    const reqs = [api(`/api/dashboard?${buildDashQuery().toString()}`)];
    if (sec === "branches") reqs.push(api("/api/lookups/branch?active_only=false"));
    if (sec === "entities") reqs.push(api("/api/lookups/entity?active_only=false"));
    if (sec === "entities" && dashState.selEntity) {
      reqs.push(
        api(`/api/dashboard?${buildDashQuery({ origin_entity_id: dashState.selEntity }).toString()}`),
        api(`/api/dashboard?${buildDashQuery({ intended_entity_id: dashState.selEntity }).toString()}`),
        api(`/api/dashboard?${buildDashQuery({ recipient_entity_id: dashState.selEntity }).toString()}`)
      );
    }

    const resArr = await Promise.all(reqs);
    const data = resArr[0] || {};
    const d = data.dashboard || {};
    const inds = d.indicators || {};
    const charts = d.charts || {};
    const vs = data.visits_summary || {};
    const vo = data.voyages_summary || {};
    const sc = data.seen_counts || { all: d.total ?? 0, seen: 0, unseen: 0 };
    const distPending = data.dist_pending ?? 0;
    const indCount = (k) => (inds[k]?.items || []).length;

    const SECTIONS = [
      ["overview", "🏠 العرض العام"],
      ["correspondence", "📨 المكاتبات"],
      ["signal", "📡 الإشارات"],
      ["visits", "🏢 الزيارات"],
      ["voyages", "⚓ طلعات الإبحار"],
      ["branches", "🏬 الأفرع"],
      ["entities", "🏛 الجهات"],
    ];

    const renderBarCard = (title, chartKey) => {
      const rows = charts[chartKey] || [];
      if (!rows.length) return "";
      const maxVal = Math.max(1, ...rows.map((r) => (r.series || []).reduce((a, s) => a + (Number(s[2]) || 0), 0)));
      return `
        <div class="card">
          <h3 style="margin-top:0">${esc(title)}</h3>
          <div class="bar-list">
            ${rows.map((r, idx) => {
              const total = (r.series || []).reduce((a, s) => a + (Number(s[2]) || 0), 0);
              const segs = (r.series || []).map((s) => {
                const pct = Math.round(((Number(s[2]) || 0) / maxVal) * 100);
                return `<div class="bar-fill" style="width:${pct}%;background:${esc(s[1] || "#2563eb")}" title="${esc(s[0])}: ${esc(s[2])}"></div>`;
              }).join("");
              return `
                <div class="bar-row" data-chart="${chartKey}" data-idx="${idx}">
                  <div class="bar-meta">
                    <span>${esc(r.label)}</span>
                    <strong>${total}</strong>
                  </div>
                  <div class="bar-track">${segs}</div>
                </div>
              `;
            }).join("")}
          </div>
        </div>
      `;
    };

    const renderSubHeader = (title, openView, openCaption) => `
      <div class="dash-sub-header">
        <div class="dash-section-title" style="margin:0">${title}</div>
        <div class="actions-row">
          ${openView ? `<button type="button" class="btn btn-secondary btn-sm dash-open-page" data-view="${openView}">${esc(openCaption)} ←</button>` : ""}
          <button type="button" class="btn btn-ghost btn-sm dash-back-overview">↩ العودة إلى العرض العام</button>
        </div>
      </div>
    `;

    const renderIndGrid = (indMap, keys, tagPrefix = "main") => {
      const valid = keys.filter((k) => indMap[k]);
      if (!valid.length) return "";
      return `
        <div class="kpi-grid">
          ${valid.map((k) => {
            const it = indMap[k];
            return `
              <div class="kpi-card clickable dash-ind-card" data-src="${tagPrefix}" data-key="${esc(k)}" style="border-top:4px solid ${esc(it.color || "#1d4ed8")}">
                <div class="kpi-label">${esc(it.label)}</div>
                <div class="kpi-value">${(it.items || []).length}</div>
              </div>
            `;
          }).join("")}
        </div>
      `;
    };

    const GROUPS = [
      ["ملخص السجلات", ["correspondence_وارد", "correspondence_صادر", "signal_وارد", "signal_صادر", "resp_required", "resp_done", "resp_pending", "with_attachments"]],
      ["العرض على الأفرع والأقسام والضباط", ["rec_wait_branch", "rec_wait_dept", "rec_wait_person", "task_done", "task_pending"]],
      ["الرد — كل فرع / قسم / ضابط مسؤول عن الرد = مهمة", ["rtask_done", "rtask_pending"]],
    ];

    const renderGroups = (kindOnly) => GROUPS.map(([gTitle, keys]) => {
      const filtered = keys.filter((k) => !kindOnly || (!k.startsWith("correspondence_") && !k.startsWith("signal_")) || k.startsWith(`${kindOnly}_`));
      const html = renderIndGrid(inds, filtered);
      return html ? `<div class="dash-section-title">${esc(gTitle)}</div>${html}` : "";
    }).join("");

    let bodyHtml = "";
    const extraIndSources = { main: inds };

    if (sec === "overview") {
      bodyHtml = `
        <div class="dash-hero-grid">
          <button type="button" class="dash-hero-tile" data-sec="correspondence" style="background:linear-gradient(90deg,#1d4ed8,#1e3a8a)">
            <div class="dash-hero-title">📨 المكاتبات</div>
            <div class="dash-hero-line">وارد ${indCount("correspondence_وارد")} | صادر ${indCount("correspondence_صادر")}</div>
          </button>
          <button type="button" class="dash-hero-tile" data-sec="signal" style="background:linear-gradient(90deg,#6d28d9,#4c1d95)">
            <div class="dash-hero-title">📡 الإشارات</div>
            <div class="dash-hero-line">وارد ${indCount("signal_وارد")} | صادر ${indCount("signal_صادر")}</div>
          </button>
          <button type="button" class="dash-hero-tile" data-sec="visits" style="background:linear-gradient(90deg,#0f766e,#134e4a)">
            <div class="dash-hero-title">🏢 الزيارات</div>
            <div class="dash-hero-line">قادمة ${vs.upcoming ?? 0} | جارية ${vs.ongoing ?? 0} | تحتاج تقريراً ${vs.needs_report ?? 0}</div>
          </button>
          <button type="button" class="dash-hero-tile" data-sec="voyages" style="background:linear-gradient(90deg,#0369a1,#075985)">
            <div class="dash-hero-title">⚓ طلعات الإبحار</div>
            <div class="dash-hero-line">جارية ${vo.ongoing ?? 0} | تحتاج استكمال ${vo.needs_completion ?? 0} | الإجمالي ${vo.count ?? 0}</div>
          </button>
        </div>

        <div class="dash-section-title">يحتاج انتباهك الآن</div>
        <div class="dash-alerts-grid">
          <button type="button" class="dash-alert-card dash-ind-card" data-src="main" data-key="resp_pending" style="--accent:#d97706">
            <div>
              <div class="dash-alert-num">${indCount("resp_pending")}</div>
              <div class="dash-alert-lbl">بانتظار الرد</div>
            </div>
            <div class="dash-alert-icon">⏳</div>
          </button>
          <button type="button" class="dash-alert-card" data-jump-visit="missing" style="--accent:#c62828">
            <div>
              <div class="dash-alert-num">${vs.needs_report ?? 0}</div>
              <div class="dash-alert-lbl">زيارات انتهت ولم يُسجّل تقريرها</div>
            </div>
            <div class="dash-alert-icon">⚠️</div>
          </button>
          <button type="button" class="dash-alert-card" data-jump-voyage="needs_completion" style="--accent:#c62828">
            <div>
              <div class="dash-alert-num">${vo.needs_completion ?? 0}</div>
              <div class="dash-alert-lbl">طلعات تحتاج استكمال</div>
            </div>
            <div class="dash-alert-icon">⚠️</div>
          </button>
          <button type="button" class="dash-alert-card dash-ind-card" data-src="main" data-key="task_pending" style="--accent:#d97706">
            <div>
              <div class="dash-alert-num">${indCount("task_pending")}</div>
              <div class="dash-alert-lbl">متأخرات في الاطلاع (عرض لم يتم)</div>
            </div>
            <div class="dash-alert-icon">⏳</div>
          </button>
          <button type="button" class="dash-alert-card" data-jump-dist="pending" style="--accent:#c62828">
            <div>
              <div class="dash-alert-num">${distPending}</div>
              <div class="dash-alert-lbl">توزيعات بانتظار التأكيد</div>
            </div>
            <div class="dash-alert-icon">📬</div>
          </button>
        </div>
      `;
    } else if (sec === "correspondence" || sec === "signal") {
      const lbl = sec === "correspondence" ? "المكاتبات" : "الإشارات";
      bodyHtml = `
        ${renderSubHeader((sec === "correspondence" ? "📨 " : "📡 ") + lbl, sec, `فتح صفحة ${lbl}`)}
        ${renderGroups(sec)}
        <div class="charts-grid">
          ${renderBarCard("الوارد والصادر شهرياً", "monthly")}
          ${renderBarCard("أكثر الجهات الوارد منها", "origin")}
          ${renderBarCard("أكثر الجهات الصادر لها", "recipient")}
          ${renderBarCard("العرض حسب الفرع (مهام)", "branch")}
          ${renderBarCard("العرض حسب القسم (مهام)", "department")}
          ${renderBarCard("العرض حسب الضابط (مهام)", "person")}
        </div>
      `;
    } else if (sec === "visits") {
      const near = vs.nearest;
      bodyHtml = `
        ${renderSubHeader("🏢 الزيارات", "visits", "فتح صفحة الزيارات")}
        <div class="dash-section-title">الزيارات (لا تتأثر بالفلاتر أعلاه)</div>
        <div class="dash-alerts-grid">
          <button type="button" class="dash-alert-card" data-jump-visit="" style="--accent:#1d4ed8"><div><div class="dash-alert-num">${vs.upcoming ?? 0}</div><div class="dash-alert-lbl">الزيارات القادمة</div></div><div class="dash-alert-icon">📅</div></button>
          <button type="button" class="dash-alert-card" data-jump-visit="" style="--accent:#0f766e"><div><div class="dash-alert-num">${vs.ongoing ?? 0}</div><div class="dash-alert-lbl">الزيارات الجارية حالياً</div></div><div class="dash-alert-icon">🏢</div></button>
          <button type="button" class="dash-alert-card" data-jump-visit="missing" style="--accent:#c62828"><div><div class="dash-alert-num">${vs.needs_report ?? 0}</div><div class="dash-alert-lbl">انتهت ولم يُسجّل تقريرها</div></div><div class="dash-alert-icon">⚠️</div></button>
          <button type="button" class="dash-alert-card" data-jump-visit="has" style="--accent:#15803d"><div><div class="dash-alert-num">${vs.completed ?? 0}</div><div class="dash-alert-lbl">الزيارات المكتملة</div></div><div class="dash-alert-icon">✅</div></button>
          <button type="button" class="dash-alert-card" data-jump-visit="" style="--accent:#d97706"><div><div class="dash-alert-num">${vs.followup ?? 0}</div><div class="dash-alert-lbl">زيارات تحتاج متابعة</div></div><div class="dash-alert-icon">⏳</div></button>
        </div>
        <div class="card" style="border-right:4px solid #6d28d9;cursor:pointer" data-jump-visit="">
          <div style="display:flex;justify-content:space-between;align-items:center">
            <div><strong>أقرب زيارة قادمة:</strong> ${near ? `${esc(near.company || near.company_name || "")} (${esc(near.start_date || "")})` : "لا توجد زيارات قادمة"}</div>
            <span class="badge badge-info">${near ? esc(near.state?.label || "قادمة") : "—"}</span>
          </div>
        </div>
      `;
    } else if (sec === "voyages") {
      bodyHtml = `
        ${renderSubHeader("⚓ طلعات الإبحار", "voyages", "فتح صفحة الطلعات")}
        <div class="dash-section-title">طلعات الإبحار (إجماليات كل التاريخ)</div>
        <div class="dash-alerts-grid">
          <button type="button" class="dash-alert-card" data-jump-voyage="stats" style="--accent:#1d4ed8"><div><div class="dash-alert-num">${vo.count ?? 0}</div><div class="dash-alert-lbl">إجمالي عدد الطلعات</div></div><div class="dash-alert-icon">⚓</div></button>
          <button type="button" class="dash-alert-card" data-jump-voyage="stats" style="--accent:#0f766e"><div><div class="dash-alert-num">${vo.hours ?? 0}</div><div class="dash-alert-lbl">إجمالي ساعات الإبحار</div></div><div class="dash-alert-icon">⏱</div></button>
          <button type="button" class="dash-alert-card" data-jump-voyage="stats" style="--accent:#6d28d9"><div><div class="dash-alert-num">${vo.miles ?? 0}</div><div class="dash-alert-lbl">إجمالي الأميال البحرية</div></div><div class="dash-alert-icon">🧭</div></button>
          <button type="button" class="dash-alert-card" data-jump-voyage="ongoing" style="--accent:#0f766e"><div><div class="dash-alert-num">${vo.ongoing ?? 0}</div><div class="dash-alert-lbl">طلعات جارية</div></div><div class="dash-alert-icon">🚢</div></button>
          <button type="button" class="dash-alert-card" data-jump-voyage="needs_completion" style="--accent:#c62828"><div><div class="dash-alert-num">${vo.needs_completion ?? 0}</div><div class="dash-alert-lbl">طلعات تحتاج استكمال</div></div><div class="dash-alert-icon">⚠️</div></button>
        </div>
        <button type="button" class="btn btn-secondary btn-sm" data-jump-voyage="stats">📊 الإحصاءات التفصيلية للطلعات (فترات ورسوم)</button>
      `;
    } else if (sec === "branches") {
      const branches = resArr[1]?.rows || [];
      bodyHtml = `
        ${renderSubHeader("🏬 الأفرع", null, "")}
        <div class="filter-bar">
          <label class="field" style="flex-direction:row;align-items:center;gap:8px">
            <span>اختر الفرع:</span>
            <select id="dash-pick-branch" style="min-width:240px">
              <option value="">— كل الأفرع —</option>
              ${branches.map((b) => `<option value="${b.id}" ${String(dashState.selBranch) === String(b.id) ? "selected" : ""}>${esc(b.name)}</option>`).join("")}
            </select>
          </label>
          ${dashState.selBranch ? `<button type="button" id="dash-clear-branch" class="btn btn-ghost btn-sm">إلغاء اختيار الفرع</button>` : ""}
        </div>
        ${dashState.selBranch ? `
          ${renderGroups(null)}
          <div class="charts-grid">
            ${renderBarCard("الوارد والصادر شهرياً (الفرع)", "monthly")}
            ${renderBarCard("العرض حسب القسم (الفرع)", "department")}
            ${renderBarCard("العرض حسب الضابط (الفرع)", "person")}
          </div>
        ` : `
          <div class="muted" style="margin-bottom:10px;font-size:13px">اختر فرعاً لعرض مؤشراته، أو اضغط أي عمود في الرسوم لعرض سجلاته.</div>
          <div class="charts-grid">
            ${renderBarCard("العرض حسب الفرع (مهام)", "branch")}
            ${renderBarCard("العرض حسب القسم (مهام)", "department")}
            ${renderBarCard("العرض حسب الضابط (مهام)", "person")}
          </div>
        `}
      `;
    } else if (sec === "entities") {
      const entities = resArr[1]?.rows || [];
      if (dashState.selEntity && resArr[2]) {
        extraIndSources.e_in = resArr[2]?.dashboard?.indicators || {};
        extraIndSources.e_to = resArr[3]?.dashboard?.indicators || {};
        extraIndSources.e_out = resArr[4]?.dashboard?.indicators || {};
      }
      bodyHtml = `
        ${renderSubHeader("🏛 الجهات", null, "")}
        <div class="filter-bar">
          <label class="field" style="flex-direction:row;align-items:center;gap:8px">
            <span>اختر الجهة:</span>
            <select id="dash-pick-entity" style="min-width:240px">
              <option value="">— كل الجهات —</option>
              ${entities.map((e) => `<option value="${e.id}" ${String(dashState.selEntity) === String(e.id) ? "selected" : ""}>${esc(e.name)}</option>`).join("")}
            </select>
          </label>
          ${dashState.selEntity ? `<button type="button" id="dash-clear-entity" class="btn btn-ghost btn-sm">إلغاء اختيار الجهة</button>` : ""}
        </div>
        ${dashState.selEntity ? `
          <div class="dash-section-title">الوارد من هذه الجهة</div>
          ${renderIndGrid(extraIndSources.e_in || {}, ["correspondence_وارد", "signal_وارد", "resp_required", "resp_done", "resp_pending"], "e_in")}
          <div class="dash-section-title">الوارد إلى هذه الجهة</div>
          ${renderIndGrid(extraIndSources.e_to || {}, ["correspondence_وارد", "signal_وارد"], "e_to")}
          <div class="dash-section-title">الصادر إلى هذه الجهة</div>
          ${renderIndGrid(extraIndSources.e_out || {}, ["correspondence_صادر", "signal_صادر"], "e_out")}
        ` : `
          <div class="muted" style="margin-bottom:10px;font-size:13px">اختر جهة لعرض ما ورد منها وما ورد إليها وما صدر إليها، أو اضغط أي عمود في الرسوم.</div>
          <div class="charts-grid">
            ${renderBarCard("أكثر الجهات الوارد منها", "origin")}
            ${renderBarCard("أكثر الجهات الصادر لها", "recipient")}
          </div>
        `}
      `;
    }

    root.innerHTML = `
      <div class="dash-header">
        <div>
          <h2 style="margin:0">لوحة المعلومات</h2>
          <div class="dash-sub">اختر قسماً لعرض معلوماته فقط، أو ابدأ من العرض العام. اضغط أي رقم لعرض تفاصيله</div>
        </div>
        <div class="actions-row" style="flex-wrap:wrap">
          ${isRecSec ? `<button type="button" id="btn-dash-filters" class="btn btn-secondary btn-sm">🔎 فلاتر</button>` : ""}
          <button type="button" id="btn-dash-refresh" class="btn btn-secondary btn-sm">تحديث</button>
          ${can("export") ? `<a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/dashboard/export-excel?${buildDashQuery().toString()}`)}">تصدير الملخص</a>` : ""}
          <button type="button" id="btn-dash-follow-report" class="btn btn-ghost btn-sm">📝 تقرير المتابعة</button>
        </div>
      </div>

      <div class="dash-seg-bar" role="tablist">
        ${SECTIONS.map(([k, lbl]) => `<button type="button" class="dash-seg-btn ${sec === k ? "active" : ""}" data-sec="${k}">${lbl}</button>`).join("")}
      </div>

      ${showSeen ? `
        <div class="dash-seen-row">
          <div class="seen-bar" role="group" aria-label="حالة الاطلاع">
            <button type="button" class="seen-seg dash-seen-btn ${!dashState.seen ? "active" : ""}" data-seen="">📚 الكل (${sc.all ?? 0})</button>
            <button type="button" class="seen-seg dash-seen-btn ${dashState.seen === "seen" ? "active" : ""}" data-seen="seen">✓ Seen by CO (${sc.seen ?? 0})</button>
            <button type="button" class="seen-seg dash-seen-btn ${dashState.seen === "unseen" ? "active" : ""}" data-seen="unseen">🆕 الجديد (${sc.unseen ?? 0})</button>
          </div>
        </div>
      ` : ""}

      ${isRecSec ? `
        <form id="dash-filter-form" class="adv-filters ${dashState.showFilters ? "" : "hidden"}">
          <label class="field"><span>بحث نصي</span><input type="search" name="text" value="${esc(dashState.text)}" placeholder="رقم / عنوان / جهة..." /></label>
          <label class="field"><span>من تاريخ</span><input type="date" name="date_from" value="${esc(dashState.date_from)}" /></label>
          <label class="field"><span>إلى تاريخ</span><input type="date" name="date_to" value="${esc(dashState.date_to)}" /></label>
          <div class="actions-row" style="align-self:end">
            <button type="submit" class="btn btn-primary btn-sm">تطبيق</button>
            <button type="button" id="btn-dash-f-reset" class="btn btn-ghost btn-sm">مسح</button>
          </div>
        </form>
      ` : ""}

      ${bodyHtml}
    `;

    $$(".dash-seg-btn, .dash-hero-tile", root).forEach((b) => b.addEventListener("click", () => {
      dashState.section = b.dataset.sec;
      renderDashboard(root);
    }));
    $$(".dash-back-overview", root).forEach((b) => b.addEventListener("click", () => {
      dashState.section = "overview";
      renderDashboard(root);
    }));
    $$(".dash-open-page", root).forEach((b) => b.addEventListener("click", () => loadView(b.dataset.view)));
    $$(".dash-seen-btn", root).forEach((b) => b.addEventListener("click", () => {
      dashState.seen = b.dataset.seen || "";
      renderDashboard(root);
    }));
    $("#btn-dash-filters", root)?.addEventListener("click", () => {
      dashState.showFilters = !dashState.showFilters;
      $("#dash-filter-form", root)?.classList.toggle("hidden", !dashState.showFilters);
    });
    $("#btn-dash-refresh", root)?.addEventListener("click", () => renderDashboard(root));
    $("#btn-dash-follow-report", root)?.addEventListener("click", openFollowReportDialog);

    $("#dash-filter-form", root)?.addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      dashState.text = String(fd.get("text") || "").trim();
      dashState.date_from = String(fd.get("date_from") || "");
      dashState.date_to = String(fd.get("date_to") || "");
      renderDashboard(root);
    });
    $("#btn-dash-f-reset", root)?.addEventListener("click", () => {
      dashState.text = ""; dashState.date_from = ""; dashState.date_to = "";
      renderDashboard(root);
    });

    $("#dash-pick-branch", root)?.addEventListener("change", (e) => {
      dashState.selBranch = e.target.value;
      renderDashboard(root);
    });
    $("#dash-clear-branch", root)?.addEventListener("click", () => {
      dashState.selBranch = "";
      renderDashboard(root);
    });
    $("#dash-pick-entity", root)?.addEventListener("change", (e) => {
      dashState.selEntity = e.target.value;
      renderDashboard(root);
    });
    $("#dash-clear-entity", root)?.addEventListener("click", () => {
      dashState.selEntity = "";
      renderDashboard(root);
    });

    $$(".dash-ind-card", root).forEach((card) => {
      card.addEventListener("click", () => {
        const src = extraIndSources[card.dataset.src || "main"] || inds;
        const ind = src[card.dataset.key];
        if (ind) openDrillModal(ind.label, ind.items || []);
      });
    });
    $$("[data-jump-visit]", root).forEach((el) => el.addEventListener("click", () => {
      visitFilter.report = el.dataset.jumpVisit || "";
      loadView("visits");
    }));
    $$("[data-jump-voyage]", root).forEach((el) => el.addEventListener("click", () => {
      const target = el.dataset.jumpVoyage;
      if (target === "stats") {
        voyageState.tab = "stats";
      } else {
        voyageState.tab = "list";
        voyageState.state = target || "";
      }
      loadView("voyages");
    }));
    $$("[data-jump-dist]", root).forEach((el) => el.addEventListener("click", () => {
      distFilter.status = el.dataset.jumpDist || "all";
      loadView("distribution");
    }));
    $$(".bar-row", root).forEach((row) => {
      row.addEventListener("click", () => {
        const rows = charts[row.dataset.chart] || [];
        const entry = rows[Number(row.dataset.idx)];
        if (!entry) return;
        const allItems = (entry.series || []).flatMap((s) => s[3] || []);
        openDrillModal(entry.label, allItems);
      });
    });
  }

  // ---------------------------------------------------------------- 2. Correspondence & Signals
  function buildRecQueryParams(f) {
    const params = new URLSearchParams();
    if (f.text) params.set("text", f.text);
    if (f.ctype) params.set("ctype", f.ctype);
    if (f.status) params.set("status", f.status);
    if (f.seen) params.set("seen", f.seen);
    if (f.year) params.set("year", f.year);
    if (f.overdue) params.set("overdue", "true");
    if (f.favorites_only) params.set("favorites_only", "true");
    if (f.origin_entity_id) params.set("origin_entity_id", f.origin_entity_id);
    if (f.recipient_entity_id) params.set("recipient_entity_id", f.recipient_entity_id);
    if (f.intended_entity_id) params.set("intended_entity_id", f.intended_entity_id);
    if (f.branch_id) params.set("branch_id", f.branch_id);
    if (f.department_id) params.set("department_id", f.department_id);
    if (f.person_id) params.set("person_id", f.person_id);
    if (f.position_id) params.set("position_id", f.position_id);
    if (f.is_copy) params.set("is_copy", f.is_copy);
    if (f.response_required) params.set("response_required", f.response_required);
    if (f.response_status) params.set("response_status", f.response_status);
    if (f.presentation_state) params.set("presentation_state", f.presentation_state);
    if (f.has_attachments) params.set("has_attachments", f.has_attachments);
    if (f.has_links) params.set("has_links", f.has_links);
    if (f.date_from) params.set("date_from", f.date_from);
    if (f.date_to) params.set("date_to", f.date_to);
    if (f.sort) params.set("sort", f.sort);
    return params;
  }

  async function openRecordAttachments(kind, cid) {
    try {
      const r = await api(`/api/records/${kind}/${cid}`);
      const items = (r.attachments || []).map((a) => ({
        id: a.id,
        label: `${r.type === "صادر" ? "مرفق الصادر" : "مرفق الوارد"} — رقم ${r.number || cid}: ${a.file_name || a.display_path}`,
        is_url: a.is_url,
        display_path: a.display_path,
        url: a.is_url ? a.display_path : authedUrl(`/api/attachments/${kind}/${a.id}/file`),
      }));
      // Also include reply outgoing attachments if linked in resp_tasks
      const replyIds = Array.from(new Set((r.resp_tasks || []).map((t) => t.reply_id).filter(Boolean)));
      for (const rid of replyIds) {
        try {
          const rep = await api(`/api/records/${kind}/${rid}`);
          for (const a of rep.attachments || []) {
            items.push({
              id: a.id,
              label: `مرفق الصادر (الرد) — رقم ${rep.number || rid}: ${a.file_name || a.display_path}`,
              is_url: a.is_url,
              display_path: a.display_path,
              url: a.is_url ? a.display_path : authedUrl(`/api/attachments/${kind}/${a.id}/file`),
            });
          }
        } catch {}
      }
      if (!items.length) {
        toast("لا توجد مرفقات لهذا السجل.", "warning");
        return;
      }
      if (items.length === 1) {
        window.open(items[0].url, "_blank", "noopener");
        return;
      }
      openModal(`مرفقات السجل رقم ${r.number || cid}`, `
        <div class="form-stack">
          <div class="muted" style="font-size:12px">اختر المرفق الذي تريد فتحه:</div>
          ${items.map((it) => `
            <a class="btn btn-secondary" style="justify-content:flex-start;text-align:right" href="${esc(it.url)}" target="_blank" rel="noopener">📎 ${esc(it.label)}</a>
          `).join("")}
          <div class="actions-row" style="justify-content:flex-end;margin-top:8px">
            <button type="button" id="btn-close-files-dlg" class="btn btn-ghost">إغلاق</button>
          </div>
        </div>
      `);
      $("#btn-close-files-dlg", modal)?.addEventListener("click", closeModal);
    } catch (ex) {
      toast(ex.message, "error");
    }
  }

  async function loadAvailableYears() {
    if (Array.isArray(state.yearsCache)) return state.yearsCache;
    try {
      const res = await api("/api/years");
      state.yearsCache = res.years || [];
      return state.yearsCache;
    } catch (_) {
      return [];
    }
  }

  function invalidateLookupsCache() {
    state.lookupsCache = null;
    state.yearsCache = null;
  }

  async function loadRecordLookups(force = false) {
    if (!force && state.lookupsCache) return state.lookupsCache;
    const [ent, br, dep, per, pos] = await Promise.all([
      api("/api/lookups/entity?active_only=true"),
      api("/api/lookups/branch?active_only=true"),
      api("/api/lookups/department?active_only=true"),
      api("/api/lookups/person?active_only=true"),
      api("/api/lookups/position?active_only=true"),
    ]);
    state.lookupsCache = {
      entities: ent.rows || [],
      branches: br.rows || [],
      departments: dep.rows || [],
      persons: per.rows || [],
      positions: pos.rows || [],
    };
    return state.lookupsCache;
  }

  const REC_COLUMNS = [
    { key: "id", label: "#", locked: false, defaultHidden: true },
    { key: "fav", label: "⭐", locked: false },
    { key: "type", label: "النوع", locked: false },
    { key: "number", label: "الرقم", locked: true },
    { key: "date", label: "التاريخ", locked: false },
    { key: "received", label: "تاريخ الاستلام", locked: false, defaultHidden: true },
    { key: "title", label: "العنوان", locked: false },
    { key: "seen", label: "اطلاع القائد", locked: false },
    { key: "from", label: "الجهة الوارد منها", locked: false },
    { key: "directed", label: "الجهة الوارد إليها", locked: false },
    { key: "to", label: "الجهة الصادر إليها", locked: false },
    { key: "response", label: "الرد", locked: false },
    { key: "responsible", label: "المسؤول عن الرد", locked: false },
    { key: "present", label: "العرض", locked: false },
    { key: "branches", label: "الأفرع", locked: false },
    { key: "department", label: "الأقسام", locked: false },
    { key: "attachments", label: "المرفقات", locked: false },
    { key: "links", label: "المراسلات المرتبطة", locked: false },
    { key: "actions", label: "إجراءات", locked: true },
  ];

  function getRecColPrefs(kind) {
    const uname = state.boot?.user?.username || "anon";
    const storageKey = `cs_cols_v2_${uname}_${kind}`;
    const defOrder = REC_COLUMNS.map((c) => c.key);
    const defHidden = new Set(REC_COLUMNS.filter((c) => c.defaultHidden).map((c) => c.key));
    try {
      const raw = JSON.parse(localStorage.getItem(storageKey) || "null");
      if (raw && Array.isArray(raw.order)) {
        const valid = raw.order.filter((k) => defOrder.includes(k));
        defOrder.forEach((k) => { if (!valid.includes(k)) valid.push(k); });
        const hidden = new Set((raw.hidden || []).filter((k) => {
          const def = REC_COLUMNS.find((c) => c.key === k);
          return def && !def.locked;
        }));
        return { order: valid, hidden };
      }
    } catch (_) {}
    return { order: defOrder, hidden: defHidden };
  }

  function saveRecColPrefs(kind, order, hiddenSet) {
    const uname = state.boot?.user?.username || "anon";
    const storageKey = `cs_cols_v2_${uname}_${kind}`;
    try {
      localStorage.setItem(storageKey, JSON.stringify({ order, hidden: Array.from(hiddenSet) }));
    } catch (_) {}
  }

  function openColumnsModal(kind, onDone) {
    const prefs = getRecColPrefs(kind);
    let order = [...prefs.order];
    const hidden = new Set(prefs.hidden);

    const draw = () => {
      const colMap = Object.fromEntries(REC_COLUMNS.map((c) => [c.key, c]));
      openModal("تخصيص أعمدة الجدول (يُحفظ لحسابك)", `
        <div class="form-stack">
          <div class="muted" style="font-size:12px">اختر الأعمدة الظاهرة ورتّبها بالأسهم.</div>
          ${order.map((k, idx) => {
            const c = colMap[k];
            const isVis = !hidden.has(k);
            return `
              <div class="att-item">
                <label class="check-field">
                  <input type="checkbox" class="col-vis-chk" data-key="${k}" ${isVis ? "checked" : ""} ${c.locked ? "disabled" : ""} />
                  <strong>${esc(c.label)}</strong> ${c.locked ? `<span class="muted" style="font-size:11px">(أساسي)</span>` : ""}
                </label>
                <div class="actions-row">
                  ${idx > 0 ? `<button type="button" class="btn btn-sm btn-ghost col-mv-btn" data-idx="${idx}" data-dir="-1">▲</button>` : ""}
                  ${idx < order.length - 1 ? `<button type="button" class="btn btn-sm btn-ghost col-mv-btn" data-idx="${idx}" data-dir="1">▼</button>` : ""}
                </div>
              </div>
            `;
          }).join("")}
          <div class="actions-row" style="justify-content:space-between;margin-top:8px">
            <button type="button" id="btn-cols-reset" class="btn btn-ghost btn-sm">استعادة الافتراضي</button>
            <div class="actions-row">
              <button type="button" id="btn-cols-cancel" class="btn btn-ghost">إلغاء</button>
              <button type="button" id="btn-cols-save" class="btn btn-primary">حفظ الترتيب</button>
            </div>
          </div>
        </div>
      `);
      $$(".col-vis-chk", modal).forEach((chk) => chk.addEventListener("change", () => {
        if (chk.checked) hidden.delete(chk.dataset.key);
        else hidden.add(chk.dataset.key);
      }));
      $$(".col-mv-btn", modal).forEach((btn) => btn.addEventListener("click", () => {
        const i = Number(btn.dataset.idx);
        const j = i + Number(btn.dataset.dir);
        if (j >= 0 && j < order.length) {
          [order[i], order[j]] = [order[j], order[i]];
          draw();
        }
      }));
      $("#btn-cols-reset", modal).addEventListener("click", () => {
        order = REC_COLUMNS.map((c) => c.key);
        hidden.clear();
        draw();
      });
      $("#btn-cols-cancel", modal).addEventListener("click", closeModal);
      $("#btn-cols-save", modal).addEventListener("click", () => {
        saveRecColPrefs(kind, order, hidden);
        toast("تم حفظ تخصيص الأعمدة لحسابك.", "success");
        closeModal();
        onDone();
      });
    };
    draw();
  }

  async function renderRecords(root, kind) {
    const label = kind === "signal" ? "الإشارات" : "المكاتبات";
    const f = state.filters[kind];
    const params = buildRecQueryParams(f);

    const [data, lks, years] = await Promise.all([
      api(`/api/records/${kind}?${params.toString()}`),
      loadRecordLookups(),
      loadAvailableYears(),
    ]);

    const colPrefs = getRecColPrefs(kind);
    const colMap = Object.fromEntries(REC_COLUMNS.map((c) => [c.key, c]));
    const visibleCols = colPrefs.order.filter((k) => !colPrefs.hidden.has(k));
    const canSeen = can("mark_seen") || state.boot.is_commander;
    const canCompWf = can("complete_workflow");
    const canCompResp = can("complete_response");

    const activeAdvCount = [
      f.origin_entity_id, f.recipient_entity_id, f.intended_entity_id,
      f.branch_id, f.department_id, f.person_id, f.position_id,
      f.is_copy, f.response_status, f.presentation_state, f.has_attachments, f.has_links,
      f.date_from, f.date_to,
    ].filter(Boolean).length;

    const entName = (id) => lks.entities.find((x) => String(x.id) === String(id))?.name || `#${id}`;
    const brName = (id) => lks.branches.find((x) => String(x.id) === String(id))?.name || `#${id}`;
    const depName = (id) => lks.departments.find((x) => String(x.id) === String(id))?.name || `#${id}`;
    const perName = (id) => lks.persons.find((x) => String(x.id) === String(id))?.name || `#${id}`;
    const posName = (id) => lks.positions.find((x) => String(x.id) === String(id))?.name || `#${id}`;

    const chips = [];
    if (f.text) chips.push({ key: "text", label: `بحث: ${f.text}` });
    if (f.year) chips.push({ key: "year", label: `السنة: ${f.year}` });
    if (f.ctype) chips.push({ key: "ctype", label: `النوع: ${f.ctype}` });
    if (f.status) chips.push({ key: "status", label: `الحالة: ${f.status}` });
    if (f.seen) chips.push({ key: "seen", label: f.seen === "seen" ? "شاهدها القائد" : "لم يُشاهد" });
    if (f.overdue) chips.push({ key: "overdue", label: "متأخرة فقط", bool: true });
    if (f.favorites_only) chips.push({ key: "favorites_only", label: "⭐ المهمة فقط", bool: true });
    if (f.date_from) chips.push({ key: "date_from", label: `من: ${f.date_from}` });
    if (f.date_to) chips.push({ key: "date_to", label: `إلى: ${f.date_to}` });
    if (f.origin_entity_id) chips.push({ key: "origin_entity_id", label: `مرسِلة: ${entName(f.origin_entity_id)}` });
    if (f.recipient_entity_id) chips.push({ key: "recipient_entity_id", label: `صادر إليها: ${entName(f.recipient_entity_id)}` });
    if (f.intended_entity_id) chips.push({ key: "intended_entity_id", label: `وارد إليها: ${entName(f.intended_entity_id)}` });
    if (f.branch_id) chips.push({ key: "branch_id", label: `الفرع: ${brName(f.branch_id)}` });
    if (f.department_id) chips.push({ key: "department_id", label: `القسم: ${depName(f.department_id)}` });
    if (f.person_id) chips.push({ key: "person_id", label: `الشخص: ${perName(f.person_id)}` });
    if (f.position_id) chips.push({ key: "position_id", label: `عمل إضافي: ${posName(f.position_id)}` });
    if (f.is_copy) chips.push({ key: "is_copy", label: f.is_copy === "true" ? "صورة فقط" : "أصل فقط" });
    if (f.response_status) chips.push({ key: "response_status", label: `الرد: ${f.response_status}` });
    if (f.presentation_state) chips.push({ key: "presentation_state", label: `العرض: ${f.presentation_state}` });
    if (f.has_attachments) chips.push({ key: "has_attachments", label: f.has_attachments === "true" ? "بها مرفقات" : "بدون مرفقات" });
    if (f.has_links) chips.push({ key: "has_links", label: f.has_links === "true" ? "مرتبطة" : "غير مرتبطة" });

    const oneLbl = kind === "signal" ? "إشارة" : "مكاتبة";
    if (!f.seen) {
      const unseenCnt = (data.rows || []).filter((r) => !r.seen).length;
      const badgeEl = $(kind === "signal" ? "#side-sig-badge" : "#side-corr-badge");
      if (badgeEl) {
        badgeEl.textContent = unseenCnt > 0 ? String(unseenCnt) : "";
        badgeEl.classList.toggle("hidden", unseenCnt <= 0);
      }
    }
    root.innerHTML = `
      <div class="page-header" style="margin-bottom:4px">
        <div style="display:flex;align-items:baseline;gap:12px;flex-wrap:wrap">
          <h2 style="margin:0">${label} والبحث</h2>
          <span class="muted" style="font-size:12px">ضغطتان لفتح المرفق • كليك يمين لخيارات السجل • اسحب حافة العمود لتغيير عرضه</span>
        </div>
        <div class="muted" style="font-size:12.5px;font-weight:700">معروض ${data.rows.length} من ${data.total}</div>
      </div>

      <div style="display:flex;justify-content:flex-start;margin-bottom:6px">
        <div class="seen-bar" role="group" aria-label="تصفية الاطلاع">
          <button type="button" class="seen-seg ${f.seen === "unseen" ? "active" : ""}" data-seen="unseen">🆕 الجديد</button>
          <button type="button" class="seen-seg ${f.seen === "seen" ? "active" : ""}" data-seen="seen">✔ Seen by CO</button>
          <button type="button" class="seen-seg ${!f.seen ? "active" : ""}" data-seen="">📚 الكل (${data.total})</button>
        </div>
      </div>

      <form id="rec-filter-form" class="rec-search-card">
        <input type="search" class="rec-search-input" name="text" value="${esc(f.text)}" placeholder="ابحث في ${label}: رقم، عنوان، جهة، فرع، قسم، ضابط... (اضغط Enter للبحث)" />
        <div class="rec-filter-row">
          <label class="field"><span>النوع</span>
            <select name="ctype">
              <option value="">وارد وصادر</option>
              <option value="وارد" ${f.ctype === "وارد" ? "selected" : ""}>وارد</option>
              <option value="صادر" ${f.ctype === "صادر" ? "selected" : ""}>صادر</option>
            </select>
          </label>
          <label class="field"><span>الفرع</span>
            <select name="branch_id">
              <option value="">كل الأفرع</option>
              ${lks.branches.map((b) => `<option value="${b.id}" ${String(f.branch_id) === String(b.id) ? "selected" : ""}>${esc(b.name)}</option>`).join("")}
            </select>
          </label>
          <label class="field"><span>القسم</span>
            <select name="department_id">
              <option value="">كل الأقسام</option>
              ${lks.departments.map((d) => `<option value="${d.id}" ${String(f.department_id) === String(d.id) ? "selected" : ""}>${esc(d.name)}</option>`).join("")}
            </select>
          </label>
          <label class="field"><span>الضابط المختص</span>
            <select name="person_id">
              <option value="">كل الضباط</option>
              ${lks.persons.map((p) => `<option value="${p.id}" ${String(f.person_id) === String(p.id) ? "selected" : ""}>${esc(p.name)}</option>`).join("")}
            </select>
          </label>
          <label class="field"><span>العمل الإضافي</span>
            <select name="position_id">
              <option value="">كل الأعمال الإضافية</option>
              ${lks.positions.map((p) => `<option value="${p.id}" ${String(f.position_id) === String(p.id) ? "selected" : ""}>${esc(p.name)}</option>`).join("")}
            </select>
          </label>
        </div>
        <div class="actions-row" style="flex-wrap:wrap;justify-content:space-between">
          <div class="actions-row" style="flex-wrap:wrap">
            <select name="year" id="rec-year-select" class="select-sm" title="تصفية بالسنة">
              <option value="">السنة: كل السنوات</option>
              ${years.map((y) => `<option value="${esc(y)}" ${String(f.year) === String(y) ? "selected" : ""}>📅 ${esc(y)}</option>`).join("")}
            </select>
            <select name="status" class="select-sm">
              <option value="">الحالة: الكل</option>
              ${(state.boot.statuses || []).map((s) => `<option value="${esc(s)}" ${f.status === s ? "selected" : ""}>${esc(s)}</option>`).join("")}
            </select>
            <select name="sort" class="select-sm" title="ترتيب النتائج">
              <option value="date_desc" ${f.sort === "date_desc" ? "selected" : ""}>الأحدث تاريخاً</option>
              <option value="date_asc" ${f.sort === "date_asc" ? "selected" : ""}>الأقدم تاريخاً</option>
              <option value="number_desc" ${f.sort === "number_desc" ? "selected" : ""}>الرقم (تنازلي)</option>
              <option value="number_asc" ${f.sort === "number_asc" ? "selected" : ""}>الرقم (تصاعدي)</option>
              <option value="updated_desc" ${f.sort === "updated_desc" ? "selected" : ""}>آخر تحديث</option>
            </select>
            <label class="check-field" style="font-size:12.5px"><input type="checkbox" name="favorites_only" ${f.favorites_only ? "checked" : ""} /> ⭐ المفضلة</label>
            <label class="check-field" style="font-size:12.5px"><input type="checkbox" name="overdue" ${f.overdue ? "checked" : ""} /> متأخرة فقط</label>
          </div>
          <div class="actions-row" style="flex-wrap:wrap">
            <button type="submit" class="btn btn-primary btn-sm">🔍 بحث</button>
            <button type="button" id="btn-toggle-adv" class="btn btn-secondary btn-sm">
              فلاتر متقدمة ${activeAdvCount ? `(${activeAdvCount})` : ""} ${f.showAdvanced ? "▴" : "▾"}
            </button>
            <button type="button" id="btn-reset-filters" class="btn btn-secondary btn-sm">مسح الفلاتر</button>
          </div>
        </div>

        <div id="adv-filters-panel" class="rec-adv-3col ${f.showAdvanced ? "" : "hidden"}">
          <div class="rec-adv-box" style="--adv-c:#0f766e">
            <div class="rec-adv-box-title">📥 فلاتر الوارد</div>
            <label class="field"><span>الجهة الوارد منها</span>
              <select name="origin_entity_id">
                <option value="">كل الجهات</option>
                ${lks.entities.map((e) => `<option value="${e.id}" ${String(f.origin_entity_id) === String(e.id) ? "selected" : ""}>${esc(e.name)}</option>`).join("")}
              </select>
            </label>
            <label class="field"><span>الجهة الوارد إليها</span>
              <select name="intended_entity_id">
                <option value="">كل الجهات</option>
                ${lks.entities.map((e) => `<option value="${e.id}" ${String(f.intended_entity_id) === String(e.id) ? "selected" : ""}>${esc(e.name)}</option>`).join("")}
              </select>
            </label>
            <label class="field"><span>الرد</span>
              <select name="response_required">
                <option value="">الكل</option>
                <option value="true" ${f.response_required === "true" ? "selected" : ""}>تحتاج رد</option>
                <option value="false" ${f.response_required === "false" ? "selected" : ""}>لا تحتاج رد</option>
              </select>
            </label>
            <label class="field"><span>حالة الرد</span>
              <select name="response_status">
                <option value="">الكل</option>
                <option value="pending" ${f.response_status === "pending" ? "selected" : ""}>بانتظار الرد</option>
                <option value="overdue" ${f.response_status === "overdue" ? "selected" : ""}>رد متأخر</option>
                <option value="issued" ${f.response_status === "issued" ? "selected" : ""}>تم الرد</option>
                <option value="closed" ${f.response_status === "closed" ? "selected" : ""}>مغلق</option>
                <option value="missing_deadline" ${f.response_status === "missing_deadline" ? "selected" : ""}>بدون موعد رد</option>
              </select>
            </label>
            <label class="field"><span>حالة العرض</span>
              <select name="presentation_state">
                <option value="">الكل</option>
                <option value="pending" ${f.presentation_state === "pending" ? "selected" : ""}>عرض معلّق</option>
                <option value="overdue" ${f.presentation_state === "overdue" ? "selected" : ""}>عرض متأخر</option>
                <option value="completed" ${f.presentation_state === "completed" ? "selected" : ""}>تم العرض</option>
                <option value="none" ${f.presentation_state === "none" ? "selected" : ""}>بدون عروض</option>
              </select>
            </label>
          </div>

          <div class="rec-adv-box" style="--adv-c:#6d28d9">
            <div class="rec-adv-box-title">📤 فلاتر الصادر</div>
            <label class="field"><span>الجهة الصادر إليها</span>
              <select name="recipient_entity_id">
                <option value="">كل الجهات</option>
                ${lks.entities.map((e) => `<option value="${e.id}" ${String(f.recipient_entity_id) === String(e.id) ? "selected" : ""}>${esc(e.name)}</option>`).join("")}
              </select>
            </label>
            <label class="field"><span>من تاريخ</span><input type="date" name="date_from" value="${esc(f.date_from)}" /></label>
            <label class="field"><span>إلى تاريخ</span><input type="date" name="date_to" value="${esc(f.date_to)}" /></label>
          </div>

          <div class="rec-adv-box" style="--adv-c:#14284b">
            <div class="rec-adv-box-title">⚙️ فلاتر عامة</div>
            <label class="field"><span>المرفقات</span>
              <select name="has_attachments">
                <option value="">الكل</option>
                <option value="true" ${f.has_attachments === "true" ? "selected" : ""}>بها مرفقات</option>
                <option value="false" ${f.has_attachments === "false" ? "selected" : ""}>بدون مرفقات</option>
              </select>
            </label>
            <label class="field"><span>الربط بسجلات</span>
              <select name="has_links">
                <option value="">الكل</option>
                <option value="true" ${f.has_links === "true" ? "selected" : ""}>مرتبطة بسجلات</option>
                <option value="false" ${f.has_links === "false" ? "selected" : ""}>غير مرتبطة</option>
              </select>
            </label>
            <label class="field"><span>أصل / صورة</span>
              <select name="is_copy">
                <option value="">الكل</option>
                <option value="false" ${f.is_copy === "false" ? "selected" : ""}>أصل فقط</option>
                <option value="true" ${f.is_copy === "true" ? "selected" : ""}>صورة فقط</option>
              </select>
            </label>
          </div>
        </div>
      </form>

      ${chips.length ? `
        <div class="active-chips-bar">
          <span class="active-chips-lbl">الفلاتر النشطة:</span>
          ${chips.map((c) => `<span class="filter-chip">${esc(c.label)} <button type="button" class="rm-chip-btn" data-key="${c.key}" data-bool="${c.bool ? "1" : ""}" title="إزالة">✕</button></span>`).join("")}
          <button type="button" id="btn-clear-all-chips" class="filter-chip-clear">✕ مسح الفلاتر</button>
        </div>
      ` : ""}

      <div class="rec-action-bar">
        ${can("create") ? `<button id="btn-add-rec" class="btn btn-success btn-sm">+ إضافة ${oneLbl}</button>` : ""}
        ${can("edit") ? `<button type="button" id="btn-bar-edit" class="btn btn-primary btn-sm">✏️ تعديل السجل</button>` : ""}
        <button type="button" id="btn-bar-atts" class="btn btn-secondary btn-sm">📎 المرفقات</button>
        <button type="button" id="btn-bar-fav" class="btn btn-secondary btn-sm">⭐ المفضلة</button>
        <button type="button" id="btn-bar-details" class="btn btn-secondary btn-sm">📋 التفاصيل</button>
        <button id="btn-rec-cols" class="btn btn-secondary btn-sm" title="تخصيص وترتيب أعمدة الجدول">⚙️ الأعمدة</button>
        ${can("export") ? `<a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/records/${kind}/export-excel?${params.toString()}`)}">📊 تصدير Excel</a>` : ""}
      </div>

      ${canSeen ? `
        <div id="rec-bulk-bar" class="bulk-bar hidden">
          <span>تم تحديد <strong id="rec-bulk-count">0</strong> سجل</span>
          <div class="actions-row">
            <button type="button" id="btn-bulk-mark-seen" class="btn btn-primary btn-sm">👁 تعليم المحدد (شاهدها القائد)</button>
            <button type="button" id="btn-bulk-clear" class="btn btn-ghost btn-sm">إلغاء التحديد</button>
          </div>
        </div>
      ` : ""}

      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              ${canSeen ? `<th style="width:32px"><input type="checkbox" id="rec-select-all" title="تحديد الكل" /></th>` : ""}
              ${visibleCols.map((k) => `<th>${esc(colMap[k].label)}</th>`).join("")}
            </tr>
          </thead>
          <tbody>
            ${data.rows.length ? data.rows.map((r) => {
              const wf = r.wf || {};
              const tasks = wf.tasks || [];
              const respTasks = wf.resp_tasks || [];
              const openPres = tasks.find((t) => t.status !== "completed" && t.id);
              const openResp = respTasks.find((t) => t.status !== "completed" && t.id);

              // الجهات (وارد منها / وارد إليها / صادر إليها)
              const fromTxt = r.type === "وارد"
                ? (r.origin_entity_id ? entName(r.origin_entity_id) : (r.party || "—"))
                : "—";
              const directedTxt = r.type === "وارد"
                ? (wf.directed || wf.intended || (r.intended_entity_id ? entName(r.intended_entity_id) : "—"))
                : "—";
              const toTxt = r.type === "صادر"
                ? (wf.recipients || (r.recipient_entity_id ? entName(r.recipient_entity_id) : (r.party || "—")))
                : "—";

              // الرد والمسؤول عن الرد
              const respInfo = wf.response || {};
              let respHtml = `<span class="muted">—</span>`;
              if (r.response_required || respInfo.label) {
                const rLbl = respInfo.label || (r.response_status === "issued" ? "تم الرد" : (r.response_status === "closed" ? "مغلق" : "مطلوب رد"));
                const rState = respInfo.state || r.response_status || "";
                const rCls = (rState === "overdue") ? "badge-danger" : (rState === "issued" || rState === "closed" || rState === "completed") ? "badge-success" : "badge-warning";
                respHtml = `<span class="badge ${rCls}">${esc(rLbl)}</span>${r.response_deadline ? `<div class="muted" style="font-size:11px">${esc(r.response_deadline)}</div>` : ""}`;
              }
              const responsibleTxt = wf.responsible_with_replies || wf.responsible || "—";

              // العرض
              let presHtml = `<span class="muted">—</span>`;
              if (tasks.length) {
                const doneP = tasks.filter((t) => t.status === "completed").length;
                const allDoneP = doneP === tasks.length;
                presHtml = `<span class="badge ${allDoneP ? "badge-success" : "badge-warning"}">${allDoneP ? "✔ تم العرض" : `⏳ ${doneP}/${tasks.length}`}</span>`;
              } else if (r.presentation_required) {
                presHtml = `<span class="badge badge-warning">مطلوب عرض</span>`;
              }

              // الأفرع والأقسام (wf.targets هو dict: {branch: [...], department: [...], ...})
              const rawTargets = wf.targets;
              let branchNames = [];
              let deptNames = [];
              if (Array.isArray(rawTargets)) {
                branchNames = rawTargets
                  .filter((t) => t.type === "branch" || t.target_type === "branch")
                  .map((t) => t.name || t.target_name || brName(t.id || t.target_id))
                  .filter(Boolean);
              } else if (rawTargets && typeof rawTargets === "object") {
                if (Array.isArray(rawTargets.branch)) branchNames = rawTargets.branch.filter(Boolean);
                if (Array.isArray(rawTargets.department)) deptNames = rawTargets.department.filter(Boolean);
              }
              const branchesTxt = branchNames.length ? branchNames.join("، ") : "—";
              const deptTxt = deptNames.length ? deptNames.join("، ") : (r.department || (r.department_id ? depName(r.department_id) : "—"));

              // اطلع القائد
              const seenHtml = r.seen_by_co
                ? `<span class="badge badge-success">✔ Seen by CO</span>`
                : `<span class="badge badge-neutral">جديد</span>`;

              // المراسلات المرتبطة
              const linksTxt = wf.links || (r.related_count ? `🔗 ${r.related_count}` : "—");

              const cells = {
                id: `<span class="muted">${r.id}</span>`,
                type: `<span class="badge ${r.type === "وارد" ? "badge-info" : "badge-neutral"}">${esc(r.type)}</span>${r.is_copy ? ` <span class="badge badge-neutral" title="صورة">صورة</span>` : ""}`,
                number: `<strong>${esc(r.number)}</strong>`,
                date: esc(r.correspondence_date || r.date || "—"),
                received: esc(r.received_at ? String(r.received_at).slice(0, 10) : "—"),
                title: `<strong>${esc(r.title)}</strong>`,
                seen: seenHtml,
                from: esc(fromTxt),
                directed: esc(directedTxt),
                to: esc(toTxt),
                response: respHtml,
                responsible: `<span style="font-size:12px">${esc(responsibleTxt)}</span>`,
                present: presHtml,
                branches: `<span style="font-size:12px">${esc(branchesTxt)}</span>`,
                department: `<span style="font-size:12px">${esc(deptTxt)}</span>`,
                attachments: r.attachments.length ? `<span class="badge badge-info">📎 ${r.attachments.length}</span>` : `<span class="muted">—</span>`,
                links: linksTxt !== "—" ? `<span class="badge badge-neutral" style="white-space:normal">${esc(linksTxt)}</span>` : `<span class="muted">—</span>`,
                fav: `<button class="btn btn-ghost btn-sm fav-btn" data-id="${r.id}" title="تمييز كمهمة">${r.favorites.length ? "⭐" : "☆"}</button>`,
                actions: `<div class="actions-row" style="flex-wrap:wrap">
                  <button class="btn btn-sm btn-secondary view-rec-btn" data-id="${r.id}">تفاصيل</button>
                  ${openPres && canCompWf ? `<button class="btn btn-sm btn-success quick-done-btn" data-pid="${openPres.id}" title="إتمام العرض المعلّق">📋 تم العرض</button>` : ""}
                  ${openResp && canCompResp ? `<button class="btn btn-sm btn-primary quick-done-btn" data-pid="${openResp.id}" title="إتمام الرد المعلّق">↩ تم الرد</button>` : ""}
                  ${can("edit") ? `<button class="btn btn-sm btn-ghost edit-rec-btn" data-id="${r.id}">تعديل</button>` : ""}
                  ${can("delete") ? `<button class="btn btn-sm btn-danger-outline del-rec-btn" data-id="${r.id}">حذف</button>` : ""}
                </div>`,
              };
              return `<tr class="rec-data-row" data-rec-id="${r.id}" title="اضغط مرتين لفتح المرفق">${canSeen ? `<td><input type="checkbox" class="rec-row-chk" value="${r.id}" /></td>` : ""}${visibleCols.map((k) => `<td>${cells[k] ?? "—"}</td>`).join("")}</tr>`;
            }).join("") : `<tr><td colspan="${visibleCols.length + (canSeen ? 1 : 0)}" class="empty-cell">
              <div style="margin-bottom:8px">لا توجد سجلات مطابقة.</div>
              <div class="actions-row" style="justify-content:center;flex-wrap:wrap">
                ${f.seen ? `<button type="button" id="btn-empty-seen-all" class="btn btn-sm btn-secondary">عرض الكل (الاطلاع)</button>` : ""}
                ${chips.length ? `<button type="button" id="btn-empty-clear-filters" class="btn btn-sm btn-primary">مسح الفلاتر</button>` : ""}
                ${state.boot.view_mode === "mine" ? `<button type="button" id="btn-empty-scope-all" class="btn btn-sm btn-secondary">عرض جميع البيانات</button>` : ""}
              </div>
            </td></tr>`}
          </tbody>
        </table>
      </div>
    `;

    $$(".seen-seg", root).forEach((btn) => btn.addEventListener("click", () => {
      f.seen = btn.dataset.seen || "";
      renderRecords(root, kind);
    }));
    $$(".rm-chip-btn", root).forEach((btn) => btn.addEventListener("click", () => {
      f[btn.dataset.key] = btn.dataset.bool ? false : "";
      renderRecords(root, kind);
    }));
    $("#btn-clear-all-chips", root)?.addEventListener("click", () => {
      const keepAdv = f.showAdvanced;
      Object.assign(f, defaultRecFilters(), { showAdvanced: keepAdv });
      renderRecords(root, kind);
    });
    $("#btn-empty-seen-all", root)?.addEventListener("click", () => { f.seen = ""; renderRecords(root, kind); });
    $("#btn-empty-clear-filters", root)?.addEventListener("click", () => {
      Object.assign(f, defaultRecFilters());
      renderRecords(root, kind);
    });
    $("#btn-empty-scope-all", root)?.addEventListener("click", async () => {
      await api("/api/scope/mode", { method: "POST", body: { mode: "all" } });
      await bootstrap();
    });

    if (canSeen) {
      const bulkBar = $("#rec-bulk-bar", root);
      const bulkCount = $("#rec-bulk-count", root);
      const selAll = $("#rec-select-all", root);
      const syncBulk = () => {
        const ids = $$(".rec-row-chk:checked", root).map((c) => Number(c.value));
        if (bulkCount) bulkCount.textContent = String(ids.length);
        if (bulkBar) bulkBar.classList.toggle("hidden", ids.length === 0);
        return ids;
      };
      selAll?.addEventListener("change", () => {
        $$(".rec-row-chk", root).forEach((c) => { c.checked = selAll.checked; });
        syncBulk();
      });
      $$(".rec-row-chk", root).forEach((c) => c.addEventListener("change", syncBulk));
      $("#btn-bulk-clear", root)?.addEventListener("click", () => {
        if (selAll) selAll.checked = false;
        $$(".rec-row-chk", root).forEach((c) => { c.checked = false; });
        syncBulk();
      });
      $("#btn-bulk-mark-seen", root)?.addEventListener("click", async () => {
        const ids = syncBulk();
        if (!ids.length) return;
        try {
          await api(`/api/records/${kind}/mark-seen`, { method: "POST", body: { ids } });
          toast(`تم تعليم ${ids.length} سجل كـ شاهدها القائد.`, "success");
          renderRecords(root, kind);
        } catch (ex) { toast(ex.message, "error"); }
      });
    }

    $$(".quick-done-btn", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/presentations/${b.dataset.pid}/complete`, { method: "POST", body: { no_outgoing_note: "تم الإنجاز" } });
        toast("تم تسجيل الإتمام بنجاح.", "success");
        renderRecords(root, kind);
      } catch (ex) { toast(ex.message, "error"); }
    }));

    $("#btn-rec-cols", root).addEventListener("click", () => openColumnsModal(kind, () => renderRecords(root, kind)));
    $("#btn-toggle-adv", root).addEventListener("click", () => {
      f.showAdvanced = !f.showAdvanced;
      $("#adv-filters-panel", root).classList.toggle("hidden", !f.showAdvanced);
      $("#btn-toggle-adv", root).textContent = `فلاتر متقدمة ${activeAdvCount ? `(${activeAdvCount})` : ""} ${f.showAdvanced ? "▴" : "▾"}`;
    });

    $("#rec-year-select", root)?.addEventListener("change", (e) => {
      f.year = String(e.target.value || "");
      renderRecords(root, kind);
    });

    $("#rec-filter-form", root).addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      f.text = String(fd.get("text") || "").trim();
      f.year = String(fd.get("year") || "");
      f.ctype = String(fd.get("ctype") || "");
      f.status = String(fd.get("status") || "");
      f.sort = String(fd.get("sort") || "date_desc");
      f.overdue = fd.get("overdue") === "on";
      f.favorites_only = fd.get("favorites_only") === "on";
      f.date_from = String(fd.get("date_from") || "");
      f.date_to = String(fd.get("date_to") || "");
      f.origin_entity_id = String(fd.get("origin_entity_id") || "");
      f.recipient_entity_id = String(fd.get("recipient_entity_id") || "");
      f.intended_entity_id = String(fd.get("intended_entity_id") || "");
      f.branch_id = String(fd.get("branch_id") || "");
      f.department_id = String(fd.get("department_id") || "");
      f.person_id = String(fd.get("person_id") || "");
      f.position_id = String(fd.get("position_id") || "");
      f.is_copy = String(fd.get("is_copy") || "");
      f.response_required = String(fd.get("response_required") || "");
      f.response_status = String(fd.get("response_status") || "");
      f.presentation_state = String(fd.get("presentation_state") || "");
      f.has_attachments = String(fd.get("has_attachments") || "");
      f.has_links = String(fd.get("has_links") || "");
      renderRecords(root, kind);
    });
    $("#btn-reset-filters", root).addEventListener("click", () => {
      const keepAdv = f.showAdvanced;
      Object.assign(f, defaultRecFilters(), { showAdvanced: keepAdv });
      renderRecords(root, kind);
    });
    const addBtn = $("#btn-add-rec", root);
    if (addBtn) addBtn.addEventListener("click", () => openRecordForm(kind, null, () => renderRecords(root, kind)));

    let selectedRecId = data.rows.length ? data.rows[0].id : null;
    const syncSelectedRow = () => {
      $$(".rec-data-row", root).forEach((tr) => tr.classList.toggle("rec-selected", Number(tr.dataset.recId) === selectedRecId));
    };
    const requireSelected = () => {
      if (!selectedRecId) { toast("اختر سجلاً من الجدول أولاً.", "error"); return null; }
      return selectedRecId;
    };
    const closeCtxMenu = () => { document.querySelectorAll(".ctx-menu").forEach((m) => m.remove()); };
    document.addEventListener("click", closeCtxMenu, { once: false });

    $$(".rec-data-row", root).forEach((tr) => {
      tr.addEventListener("click", (e) => {
        if (e.target.closest("button, a, input, select, label")) return;
        selectedRecId = Number(tr.dataset.recId);
        syncSelectedRow();
      });
      tr.addEventListener("dblclick", (e) => {
        if (e.target.closest("button, a, input, select, label")) return;
        openRecordAttachments(kind, Number(tr.dataset.recId));
      });
      tr.addEventListener("contextmenu", (e) => {
        e.preventDefault();
        closeCtxMenu();
        const rid = Number(tr.dataset.recId);
        selectedRecId = rid;
        syncSelectedRow();
        const rec = data.rows.find((x) => x.id === rid);
        const menu = document.createElement("div");
        menu.className = "ctx-menu";
        menu.style.left = `${Math.min(e.clientX, window.innerWidth - 210)}px`;
        menu.style.top = `${Math.min(e.clientY, window.innerHeight - 280)}px`;
        menu.innerHTML = `
          <button type="button" class="ctx-menu-item" data-act="att">📎 فتح المرفق</button>
          ${can("edit") ? `<button type="button" class="ctx-menu-item" data-act="edit">✏️ تعديل السجل</button>` : ""}
          <button type="button" class="ctx-menu-item" data-act="fav">⭐ مهم للغاية</button>
          <div class="ctx-menu-sep"></div>
          <button type="button" class="ctx-menu-item" data-act="details">📋 تفاصيل السجل</button>
          <button type="button" class="ctx-menu-item" data-act="history">📜 سجل التغييرات</button>
          ${can("delete") ? `<div class="ctx-menu-sep"></div><button type="button" class="ctx-menu-item danger" data-act="del">🗑 حذف</button>` : ""}
        `;
        document.body.appendChild(menu);
        menu.addEventListener("click", async (ev) => {
          const act = ev.target.closest(".ctx-menu-item")?.dataset.act;
          closeCtxMenu();
          if (!act) return;
          if (act === "att") openRecordAttachments(kind, rid);
          else if (act === "edit") openRecordForm(kind, rid, () => renderRecords(root, kind));
          else if (act === "fav") { await api(`/api/records/${kind}/${rid}/favorite`, { method: "POST" }); renderRecords(root, kind); }
          else if (act === "details") openRecordDetails(kind, rid, () => renderRecords(root, kind));
          else if (act === "history") openRecordHistoryModal(kind, rid, rec?.number || "", () => renderRecords(root, kind));
          else if (act === "del") {
            if (!(await confirmAction("هل تريد حذف هذا السجل؟"))) return;
            try { await api(`/api/records/${kind}/${rid}`, { method: "DELETE" }); toast("تم حذف السجل.", "success"); renderRecords(root, kind); } catch (ex) { toast(ex.message, "error"); }
          }
        });
      });
    });

    $("#btn-bar-edit", root)?.addEventListener("click", () => { const id = requireSelected(); if (id) openRecordForm(kind, id, () => renderRecords(root, kind)); });
    $("#btn-bar-atts", root)?.addEventListener("click", () => { const id = requireSelected(); if (id) openRecordAttachments(kind, id); });
    $("#btn-bar-details", root)?.addEventListener("click", () => { const id = requireSelected(); if (id) openRecordDetails(kind, id, () => renderRecords(root, kind)); });
    $("#btn-bar-fav", root)?.addEventListener("click", async () => {
      const id = requireSelected();
      if (!id) return;
      await api(`/api/records/${kind}/${id}/favorite`, { method: "POST" });
      renderRecords(root, kind);
    });

    $$(".fav-btn", root).forEach((b) => b.addEventListener("click", async () => {
      await api(`/api/records/${kind}/${b.dataset.id}/favorite`, { method: "POST" });
      renderRecords(root, kind);
    }));
    $$(".view-rec-btn", root).forEach((b) => b.addEventListener("click", () => openRecordDetails(kind, Number(b.dataset.id), () => renderRecords(root, kind))));
    $$(".edit-rec-btn", root).forEach((b) => b.addEventListener("click", () => openRecordForm(kind, Number(b.dataset.id), () => renderRecords(root, kind))));
    $$(".del-rec-btn", root).forEach((b) => b.addEventListener("click", async () => {
      if (!(await confirmAction("هل تريد حذف هذا السجل؟"))) return;
      try {
        await api(`/api/records/${kind}/${b.dataset.id}`, { method: "DELETE" });
        toast("تم حذف السجل.", "success");
        renderRecords(root, kind);
      } catch (ex) { toast(ex.message, "error"); }
    }));
  }

  async function openRecordHistoryModal(kind, cid, recNumber, onBack) {
    const data = await api(`/api/records/${kind}/${cid}/history`);
    const rows = data.items || [];
    openModal(`سجل تعديلات ${kind === "signal" ? "الإشارة" : "المكاتبة"} رقم ${recNumber}`, `
      <div class="form-stack">
        <div class="actions-row">
          <button type="button" id="btn-back-to-rec" class="btn btn-secondary btn-sm">← العودة لتفاصيل السجل</button>
        </div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>الوقت</th><th>المستخدم</th><th>الإجراء</th><th>التفاصيل</th></tr></thead>
            <tbody>
              ${rows.length ? rows.map((h) => `
                <tr>
                  <td>${esc(h.at)}</td>
                  <td>${esc(h.username)}</td>
                  <td><span class="badge badge-neutral">${esc(h.action)}</span></td>
                  <td style="font-size:12px;word-break:break-word">${esc(h.details)}</td>
                </tr>
              `).join("") : `<tr><td colspan="4" class="empty-cell">لا يوجد سجل تعديلات.</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    `);
    $("#btn-back-to-rec", modal).addEventListener("click", onBack);
  }

  async function openCreateReplyModal(kind, cid, recNumber, onDone) {
    const staged = [];
    openModal(`تسجيل رد صادر على ${kind === "signal" ? "الإشارة" : "المكاتبة"} رقم ${recNumber}`, `
      <form id="reply-rec-form" class="form-stack">
        <label class="field">
          <span>رقم الصادر (الرد)</span>
          <input name="number" required placeholder="مثال: 205/2026" />
        </label>
        <div class="card" style="background:var(--surface-alt)">
          <div style="font-weight:700;margin-bottom:6px">مرفق الرد (مطلوب مرفق واحد على الأقل)</div>
          <div class="form-grid">
            <label class="field"><span>رفع ملف</span><input id="reply-file-up" type="file" /></label>
            <label class="field"><span>أو مسار/رابط</span><input id="reply-manual-link" type="text" placeholder="Z:\\ملفات\\reply.pdf" /></label>
          </div>
          <div id="reply-staged" class="muted" style="font-size:12px;margin-top:6px"></div>
        </div>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-reply-cancel" class="btn btn-ghost">إلغاء</button>
          <button type="submit" class="btn btn-primary">إنشاء سجل الرد وربطه</button>
        </div>
      </form>
    `);
    $("#btn-reply-cancel", modal).addEventListener("click", onDone);
    $("#reply-file-up", modal).addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      try {
        const up = await api(`/api/attachments/upload?kind=${kind}`, { method: "POST", body: fd });
        staged.push({ name: up.name, link: up.link, description: "" });
        $("#reply-staged", modal).textContent = `جاهز: ${staged.map((x) => x.name).join("، ")}`;
      } catch (ex) { toast(ex.message, "error"); }
    });
    $("#reply-rec-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const num = String(new FormData(e.target).get("number") || "").trim();
      const ml = $("#reply-manual-link", modal).value.trim();
      const atts = [...staged];
      if (ml) atts.push({ name: "", link: ml, description: "" });
      try {
        const res = await api(`/api/records/${kind}/${cid}/reply`, {
          method: "POST",
          body: { number: num, attachments: atts.length ? atts : null },
        });
        toast(`تم إنشاء الرد الصادر رقم ${num} وربطه بالسجل.`, "success");
        onDone(res.id);
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  async function openRecordDetails(kind, cid, onRefresh) {
    const [r, lks, vv, allVisits, allVoyages] = await Promise.all([
      api(`/api/records/${kind}/${cid}`),
      loadRecordLookups(),
      api(`/api/records/${kind}/${cid}/visits-voyages`).catch(() => ({ visits: [], voyages: [] })),
      api("/api/visits").catch(() => ({ rows: [] })),
      api("/api/voyages").catch(() => ({ rows: [] })),
    ]);
    const linkedVisits = vv.visits || [];
    const linkedVoyages = vv.voyages || [];
    const canSeen = can("mark_seen") || state.boot.is_commander;
    const canEdit = can("edit");
    const canCompleteWf = can("complete_workflow");
    const canCompleteResp = can("complete_response");
    const reloadThis = () => openRecordDetails(kind, cid, onRefresh);

    const renderTaskList = (items, isResponse) => {
      if (!items.length) return `<div class="muted" style="font-size:12px">لا توجد مهام مسجلة.</div>`;
      return items.map((t) => {
        const isDone = t.status === "completed";
        const canComp = isResponse ? canCompleteResp : canCompleteWf;
        return `
          <div class="att-item">
            <div>
              <div><strong>${esc(t.target_name || t.label || `#${t.id}`)}</strong>
                <span class="badge ${isDone ? "badge-success" : "badge-warning"}">${isDone ? "مكتمل" : "معلّق"}</span>
              </div>
              <div class="muted" style="font-size:11px">
                ${t.deadline ? `الموعد: ${esc(t.deadline)}` : "بدون موعد محدد"}
                ${t.no_outgoing_note ? ` • ملاحظة: ${esc(t.no_outgoing_note)}` : ""}
              </div>
            </div>
            <div class="actions-row">
              ${!isDone && canComp ? `<button class="btn btn-sm btn-primary wf-complete-btn" data-pid="${t.id}">✔ إتمام</button>` : ""}
              ${isDone && canCompleteWf ? `<button class="btn btn-sm btn-secondary wf-reopen-btn" data-pid="${t.id}">↺ إعادة فتح</button>` : ""}
              ${canEdit ? `<button class="btn btn-sm btn-ghost wf-deadline-btn" data-pid="${t.id}" data-dl="${esc(t.deadline || "")}">📅 موعد</button>` : ""}
              ${canEdit ? `<button class="btn btn-sm btn-danger-outline wf-del-btn" data-pid="${t.id}">🗑</button>` : ""}
            </div>
          </div>
        `;
      }).join("");
    };

    openModal(`${kind === "signal" ? "إشارة" : "مكاتبة"} رقم ${r.number}`, `
      <div class="form-stack">
        <div class="form-grid">
          <div><span class="muted">النوع:</span> <strong>${esc(r.type)}${r.is_copy ? " (صورة)" : ""}</strong></div>
          <div><span class="muted">التاريخ:</span> <strong>${esc(r.correspondence_date || "—")}</strong></div>
          <div><span class="muted">الجهة:</span> <strong>${esc(r.party || "—")}</strong></div>
          <div><span class="muted">الحالة:</span> <strong>${esc(r.status)}</strong></div>
          ${r.received_at ? `<div><span class="muted">تاريخ الاستلام:</span> <strong>${esc(r.received_at)} ${esc(r.received_time || "")}</strong></div>` : ""}
          ${r.response_required ? `<div><span class="muted">الرد:</span> <strong>${r.response_immediate ? "فوري" : (r.response_deadline || "مطلوب")}</strong></div>` : ""}
          ${r.presentation_required ? `<div><span class="muted">العرض:</span> <strong>${r.presentation_immediate ? "فوري" : (r.presentation_deadline || "مطلوب")}</strong></div>` : ""}
          ${r.created_by ? `<div><span class="muted">أُنشئ بواسطة:</span> <strong>${esc(r.created_by)}</strong></div>` : ""}
        </div>
        <div><span class="muted">العنوان:</span> <strong>${esc(r.title)}</strong></div>
        ${r.notes ? `<div><span class="muted">ملاحظات:</span><div>${esc(r.notes)}</div></div>` : ""}

        <div class="actions-row" style="flex-wrap:wrap">
          ${canSeen && !r.seen_by_co ? `<button id="btn-mark-seen-one" class="btn btn-primary btn-sm">👁 تعليم (شاهدها القائد)</button>` : ""}
          ${canSeen && r.seen_by_co ? `<button id="btn-unmark-seen-one" class="btn btn-ghost btn-sm">إلغاء (شاهدها القائد)</button>` : ""}
          ${canEdit ? `<button id="btn-detail-edit" class="btn btn-secondary btn-sm">✏️ تعديل السجل</button>` : ""}
          ${can("create") && r.type === "وارد" ? `<button id="btn-create-reply" class="btn btn-secondary btn-sm">↩️ تسجيل رد صادر</button>` : ""}
          <button id="btn-rec-history" class="btn btn-ghost btn-sm">📜 سجل التعديلات</button>
        </div>

        <div class="detail-section">
          <h4>المرفقات (${r.attachments.length})</h4>
          <div class="form-stack">
            ${r.attachments.length ? r.attachments.map((a) => `
              <div class="att-item">
                <div>
                  <div><strong>📎 ${esc(a.file_name || a.display_path)}</strong></div>
                  ${a.description ? `<div class="muted" style="font-size:11px">${esc(a.description)}</div>` : ""}
                  <div class="muted" style="font-size:11px;word-break:break-all">${esc(a.display_path)}</div>
                </div>
                <div class="actions-row">
                  <button type="button" class="btn btn-sm btn-primary preview-att-btn" data-url="/api/attachments/${kind}/${a.id}/file" data-name="${esc(a.file_name || a.display_path)}">👁 معاينة</button>
                  <a class="btn btn-sm btn-secondary" href="${authedUrl(`/api/attachments/${kind}/${a.id}/file?download=true`)}">تنزيل</a>
                  <button class="btn btn-sm btn-ghost open-local-btn" data-id="${a.id}" title="فتح الملف على جهازك المحلي">فتح على الجهاز</button>
                  ${canEdit ? `<button class="btn btn-sm btn-ghost edit-att-btn" data-id="${a.id}" data-name="${esc(a.file_name)}" data-desc="${esc(a.description)}" data-link="${esc(a.display_path)}">✏️</button>` : ""}
                  ${canEdit ? `<button class="btn btn-sm btn-danger-outline del-att-btn" data-id="${a.id}">🗑</button>` : ""}
                </div>
              </div>
            `).join("") : `<div class="muted" style="font-size:12px">لا توجد مرفقات.</div>`}
            ${canEdit ? `
              <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
                <input id="quick-att-file" type="file" style="max-width:220px" />
                <input id="quick-att-link" type="text" placeholder="أو مسار/رابط مرفق..." style="flex:1;min-width:180px" />
                <button type="button" id="btn-quick-att-add" class="btn btn-sm btn-secondary">+ إضافة مرفق</button>
              </div>
            ` : ""}
          </div>
        </div>

        <div class="detail-section">
          <h4>العروض (${(r.presentations || []).length}) ومهام الرد (${(r.resp_tasks || []).length})</h4>
          <div class="form-stack">
            <div class="muted" style="font-size:12px;font-weight:700">العروض:</div>
            ${renderTaskList(r.presentations || [], false)}
            <div class="muted" style="font-size:12px;font-weight:700;margin-top:6px">مهام الرد:</div>
            ${renderTaskList(r.resp_tasks || [], true)}
            ${canEdit ? `
              <form id="assign-task-form" class="actions-row" style="margin-top:8px;flex-wrap:wrap">
                <select name="purpose" class="select-sm">
                  <option value="present">عرض</option>
                  <option value="response">مهمة رد</option>
                </select>
                <select name="target_type" id="assign-target-type" class="select-sm">
                  <option value="person">شخص</option>
                  <option value="branch">فرع</option>
                  <option value="position">عمل إضافي</option>
                </select>
                <select name="target_id" id="assign-target-id" class="select-sm" style="min-width:160px">
                  ${lks.persons.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("")}
                </select>
                <button type="submit" class="btn btn-sm btn-primary">+ إسناد</button>
              </form>
            ` : ""}
          </div>
        </div>

        <div class="detail-section">
          <h4>السجلات المرتبطة (${(r.related || []).length})</h4>
          <div class="form-stack">
            ${(r.related || []).length ? (r.related || []).map((rel) => `
              <div class="att-item">
                <div>
                  <button type="button" class="btn btn-ghost btn-sm jump-rel-btn" data-id="${rel.id}">
                    🔗 <strong>${esc(rel.type)} ${esc(rel.number)}</strong> — ${esc(rel.title)}
                  </button>
                  <span class="muted" style="font-size:11px">${esc(rel.date || "")}</span>
                </div>
                ${canEdit ? `<button type="button" class="btn btn-sm btn-danger-outline unlink-rel-btn" data-id="${rel.id}">فك الربط</button>` : ""}
              </div>
            `).join("") : `<div class="muted" style="font-size:12px">لا توجد سجلات مرتبطة.</div>`}
            ${canEdit ? `
              <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
                <input id="rel-search-input" type="search" placeholder="ابحث برقم أو عنوان سجل لربطه..." style="flex:1;min-width:180px" />
                <button type="button" id="btn-rel-search" class="btn btn-sm btn-secondary">بحث للربط</button>
              </div>
              <div id="rel-search-results" class="form-stack"></div>
            ` : ""}
          </div>
        </div>

        <div class="detail-section">
          <h4>🏢 الزيارات المرتبطة (${linkedVisits.length})</h4>
          <div class="form-stack">
            ${linkedVisits.length ? linkedVisits.map((v) => `
              <div class="att-item">
                <button type="button" class="btn btn-ghost btn-sm rec-open-visit" data-id="${v.id}">
                  🏢 <strong>${esc(v.company || v.company_name || `#${v.id}`)}</strong> ${v.subject ? `— ${esc(v.subject)}` : ""} <span class="muted" style="font-size:11px">(${esc(v.start_date || "")})</span>
                </button>
                ${canEdit ? `<button type="button" class="btn btn-sm btn-danger-outline rec-unlink-visit" data-id="${v.id}" data-role="${esc((v.roles && v.roles[0]) || "related")}">فك الربط</button>` : ""}
              </div>
            `).join("") : `<div class="muted" style="font-size:12px">لا توجد زيارات مرتبطة.</div>`}
            ${canEdit && (allVisits.rows || []).length ? `
              <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
                <select id="rec-link-visit-id" class="select-sm" style="flex:1;min-width:180px">
                  <option value="">— اختر زيارة لربطها —</option>
                  ${(allVisits.rows || []).map((v) => `<option value="${v.id}">${esc(v.company || v.company_name || `#${v.id}`)} — ${esc(v.subject || "")} (${esc(v.start_date || "")})</option>`).join("")}
                </select>
                <select id="rec-link-visit-role" class="select-sm">
                  <option value="related">سجل مرتبط</option>
                  <option value="success_report">تقرير نجاح الزيارة</option>
                </select>
                <button type="button" id="btn-rec-link-visit" class="btn btn-sm btn-secondary">+ ربط بزيارة</button>
              </div>
            ` : ""}
          </div>
        </div>

        <div class="detail-section">
          <h4>⚓ طلعات الإبحار المرتبطة (${linkedVoyages.length})</h4>
          <div class="form-stack">
            ${linkedVoyages.length ? linkedVoyages.map((v) => `
              <div class="att-item">
                <button type="button" class="btn btn-ghost btn-sm rec-open-voyage" data-id="${v.id}">
                  ⚓ <strong>${esc(v.name || `#${v.id}`)}</strong> ${v.topic ? `— ${esc(v.topic)}` : ""} ${v.is_report ? `<span class="badge badge-success">تقرير نجاح</span>` : ""}
                </button>
                ${canEdit ? `<button type="button" class="btn btn-sm btn-danger-outline rec-unlink-voyage" data-id="${v.id}">فك الربط</button>` : ""}
              </div>
            `).join("") : `<div class="muted" style="font-size:12px">لا توجد طلعات إبحار مرتبطة.</div>`}
            ${canEdit ? `
              <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
                ${(allVoyages.rows || []).length ? `
                  <select id="rec-link-voyage-id" class="select-sm" style="flex:1;min-width:180px">
                    <option value="">— اختر طلعة إبحار لربطها —</option>
                    ${(allVoyages.rows || []).map((v) => `<option value="${v.id}">${esc(v.name)} — ${esc(v.topic || "")} (${esc((v.start_at || "").slice(0, 10))})</option>`).join("")}
                  </select>
                  <button type="button" id="btn-rec-link-voyage" class="btn btn-sm btn-secondary">+ ربط بطلعة</button>
                ` : ""}
                <button type="button" id="btn-rec-new-voyage" class="btn btn-sm btn-primary">+ إضافة طلعة إبحار جديدة</button>
              </div>
            ` : ""}
          </div>
        </div>
      </div>
    `);

    const seenBtn = $("#btn-mark-seen-one", modal);
    if (seenBtn) {
      seenBtn.addEventListener("click", async () => {
        try {
          await api(`/api/records/${kind}/mark-seen`, { method: "POST", body: { ids: [cid] } });
          toast("تم التعليم كـ شاهدها القائد.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }
    const unseenBtn = $("#btn-unmark-seen-one", modal);
    if (unseenBtn) {
      unseenBtn.addEventListener("click", async () => {
        try {
          await api(`/api/records/${kind}/${cid}/unmark-seen`, { method: "POST" });
          toast("تم إلغاء علامة المشاهدة.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }
    const editBtn = $("#btn-detail-edit", modal);
    if (editBtn) editBtn.addEventListener("click", () => openRecordForm(kind, cid, () => { onRefresh(); reloadThis(); }));

    const replyBtn = $("#btn-create-reply", modal);
    if (replyBtn) replyBtn.addEventListener("click", () => openCreateReplyModal(kind, cid, r.number, () => { onRefresh(); reloadThis(); }));

    $("#btn-rec-history", modal).addEventListener("click", () => openRecordHistoryModal(kind, cid, r.number, reloadThis));

    $$(".preview-att-btn", modal).forEach((b) => b.addEventListener("click", () => {
      openAttachmentPreview(b.dataset.url, b.dataset.name);
    }));
    $$(".open-local-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/attachments/${kind}/${b.dataset.id}/open-local`, { method: "POST" });
        toast("تم فتح الملف على جهازك.", "success");
      } catch (ex) { toast(ex.message, "error"); }
    }));

    $$(".edit-att-btn", modal).forEach((b) => b.addEventListener("click", () => {
      openModal("تعديل بيانات المرفق", `
        <form id="edit-att-form" class="form-stack">
          <label class="field"><span>اسم المرفق</span><input name="name" required value="${esc(b.dataset.name)}" /></label>
          <label class="field"><span>الوصف</span><input name="description" value="${esc(b.dataset.desc)}" /></label>
          <label class="field"><span>المسار / الرابط</span><input name="link" value="${esc(b.dataset.link)}" /></label>
          <div class="actions-row" style="justify-content:flex-end">
            <button type="button" id="btn-att-cancel" class="btn btn-ghost">إلغاء</button>
            <button type="submit" class="btn btn-primary">حفظ</button>
          </div>
        </form>
      `);
      $("#btn-att-cancel", modal).addEventListener("click", reloadThis);
      $("#edit-att-form", modal).addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
          await api(`/api/attachments/${kind}/${b.dataset.id}`, { method: "PUT", body: Object.fromEntries(new FormData(e.target).entries()) });
          toast("تم تحديث المرفق.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }));

    $$(".del-att-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      if (!(await confirmAction("حذف هذا المرفق من السجل؟"))) return;
      try {
        await api(`/api/attachments/${kind}/${b.dataset.id}`, { method: "DELETE" });
        toast("تم حذف المرفق.", "success");
        onRefresh();
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));

    const quickAddBtn = $("#btn-quick-att-add", modal);
    if (quickAddBtn) {
      quickAddBtn.addEventListener("click", async () => {
        const fInput = $("#quick-att-file", modal);
        const lInput = $("#quick-att-link", modal);
        try {
          if (fInput.files?.[0]) {
            const fd = new FormData();
            fd.append("file", fInput.files[0]);
            const up = await api(`/api/attachments/upload?kind=${kind}`, { method: "POST", body: fd });
            await api(`/api/records/${kind}/${cid}/attachments`, { method: "POST", body: { name: up.name, link: up.link, description: "" } });
          } else if (lInput.value.trim()) {
            await api(`/api/records/${kind}/${cid}/attachments`, { method: "POST", body: { name: "", link: lInput.value.trim(), description: "" } });
          } else {
            toast("اختر ملفاً أو اكتب مساراً أولاً.", "error");
            return;
          }
          toast("تمت إضافة المرفق.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }

    // Presentations & Response Tasks actions
    const targetTypeSel = $("#assign-target-type", modal);
    const targetIdSel = $("#assign-target-id", modal);
    if (targetTypeSel && targetIdSel) {
      targetTypeSel.addEventListener("change", () => {
        const map = { person: lks.persons, branch: lks.branches, position: lks.positions };
        const arr = map[targetTypeSel.value] || [];
        targetIdSel.innerHTML = arr.map((x) => `<option value="${x.id}">${esc(x.name)}</option>`).join("");
      });
    }
    const assignForm = $("#assign-task-form", modal);
    if (assignForm) {
      assignForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        const tid = Number(fd.get("target_id") || 0);
        if (!tid) return;
        try {
          await api(`/api/records/${kind}/${cid}/presentations`, {
            method: "POST",
            body: { purpose: fd.get("purpose"), target_type: fd.get("target_type"), target_ids: [tid] },
          });
          toast("تم الإسناد بنجاح.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }

    $$(".wf-complete-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/presentations/${b.dataset.pid}/complete`, { method: "POST", body: { no_outgoing_note: "تم الإنجاز" } });
        toast("تم الإتمام.", "success");
        onRefresh();
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $$(".wf-reopen-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/presentations/${b.dataset.pid}/reopen`, { method: "POST", body: { reason: "إعادة فتح للمراجعة" } });
        toast("تمت إعادة الفتح.", "success");
        onRefresh();
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $$(".wf-deadline-btn", modal).forEach((b) => b.addEventListener("click", () => {
      const cur = (b.dataset.dl || "").slice(0, 10);
      openModal("تحديد موعد نهائي", `
        <form id="dl-form" class="form-stack">
          <label class="field"><span>التاريخ (اتركه فارغاً لإلغاء الموعد)</span><input type="date" name="deadline" value="${esc(cur)}" /></label>
          <div class="actions-row" style="justify-content:flex-end">
            <button type="button" id="btn-dl-cancel" class="btn btn-ghost">إلغاء</button>
            <button type="submit" class="btn btn-primary">حفظ الموعد</button>
          </div>
        </form>
      `);
      $("#btn-dl-cancel", modal).addEventListener("click", reloadThis);
      $("#dl-form", modal).addEventListener("submit", async (e) => {
        e.preventDefault();
        const dl = String(new FormData(e.target).get("deadline") || "").trim();
        try {
          await api(`/api/presentations/${b.dataset.pid}/deadline`, { method: "PUT", body: { deadline: dl || null } });
          toast("تم تحديث الموعد.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }));
    $$(".wf-del-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      if (!(await confirmAction("حذف هذه المهمة؟"))) return;
      try {
        await api(`/api/presentations/${b.dataset.pid}`, { method: "DELETE" });
        toast("تم حذف المهمة.", "success");
        onRefresh();
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));

    // Related records actions
    $$(".jump-rel-btn", modal).forEach((b) => b.addEventListener("click", () => openRecordDetails(kind, Number(b.dataset.id), onRefresh)));
    $$(".unlink-rel-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/records/${kind}/${cid}/related/${b.dataset.id}`, { method: "DELETE" });
        toast("تم فك الربط.", "success");
        onRefresh();
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));
    const relSearchBtn = $("#btn-rel-search", modal);
    if (relSearchBtn) {
      relSearchBtn.addEventListener("click", async () => {
        const q = $("#rel-search-input", modal).value.trim();
        if (!q) return;
        const found = await api(`/api/records/${kind}?text=${encodeURIComponent(q)}&limit=10`);
        const box = $("#rel-search-results", modal);
        const candidates = (found.rows || []).filter((x) => x.id !== cid);
        box.innerHTML = candidates.length ? candidates.map((c) => `
          <div class="att-item">
            <span><strong>${esc(c.type)} ${esc(c.number)}</strong> — ${esc(c.title)}</span>
            <button type="button" class="btn btn-sm btn-primary do-link-btn" data-id="${c.id}">+ ربط</button>
          </div>
        `).join("") : `<div class="muted" style="font-size:12px">لا توجد نتائج مطابقة.</div>`;
        $$(".do-link-btn", box).forEach((lb) => lb.addEventListener("click", async () => {
          try {
            await api(`/api/records/${kind}/${cid}/related`, { method: "POST", body: { other_id: Number(lb.dataset.id) } });
            toast("تم ربط السجل بنجاح.", "success");
            onRefresh();
            reloadThis();
          } catch (ex) { toast(ex.message, "error"); }
        }));
      });
    }

    // Linked Visits & Voyages actions
    $$(".rec-open-visit", modal).forEach((b) => b.addEventListener("click", () => openVisitDetails(Number(b.dataset.id), reloadThis)));
    $$(".rec-unlink-visit", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/visits/${b.dataset.id}/links?kind=${encodeURIComponent(kind)}&record_id=${cid}&role=${encodeURIComponent(b.dataset.role || "related")}`, { method: "DELETE" });
        toast("تم فك الربط بالزيارة.", "success");
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $("#btn-rec-link-visit", modal)?.addEventListener("click", async () => {
      const vid = Number($("#rec-link-visit-id", modal)?.value || 0);
      const role = $("#rec-link-visit-role", modal)?.value || "related";
      if (!vid) return;
      try {
        await api(`/api/visits/${vid}/links`, { method: "POST", body: { kind, record_id: cid, role } });
        toast("تم ربط السجل بالزيارة.", "success");
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    });

    $$(".rec-open-voyage", modal).forEach((b) => b.addEventListener("click", () => openVoyageDetails(Number(b.dataset.id), reloadThis)));
    $$(".rec-unlink-voyage", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/voyages/${b.dataset.id}/links?kind=${encodeURIComponent(kind)}&record_id=${cid}`, { method: "DELETE" });
        toast("تم فك الربط بالطلعة.", "success");
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $("#btn-rec-link-voyage", modal)?.addEventListener("click", async () => {
      const vid = Number($("#rec-link-voyage-id", modal)?.value || 0);
      if (!vid) return;
      try {
        await api(`/api/voyages/${vid}/links`, { method: "POST", body: { kind, record_id: cid } });
        toast("تم ربط السجل بطلعة الإبحار.", "success");
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    });
    $("#btn-rec-new-voyage", modal)?.addEventListener("click", () => {
      openVoyageForm(null, reloadThis);
    });
  }

  async function openRecordForm(kind, cid, onSaved) {
    const [lks, existing] = await Promise.all([
      loadRecordLookups(),
      cid ? api(`/api/records/${kind}/${cid}`) : Promise.resolve(null),
    ]);
    const today = new Date().toISOString().slice(0, 10);
    const r = existing || { type: "وارد", status: "قيد المتابعة", correspondence_date: today };
    const maxDate = r.correspondence_date && r.correspondence_date > today ? r.correspondence_date : today;
    const maxRecv = r.received_at && r.received_at > today ? r.received_at : today;
    const stagedLinks = [];
    const curTargets = r.target_ids || { branch: [], department: [], person: [], position: [] };
    const selBranches = new Set(curTargets.branch || []);
    const selDepts = new Set(curTargets.department || []);
    const selPersons = new Set(curTargets.person || []);
    const selPositions = new Set(curTargets.position || []);
    const curPres = r.task_selection_present || { branch: [], department: [], person: [], position: [] };
    const selPresB = new Set(curPres.branch || []);
    const selPresD = new Set(curPres.department || []);
    const selPresP = new Set(curPres.person || []);
    const selPresPos = new Set(curPres.position || []);
    const hasPresSel = selPresB.size + selPresD.size + selPresP.size + selPresPos.size > 0;
    const curResp = r.task_selection_response || { branch: [], department: [], person: [], position: [] };
    const selRespB = new Set(curResp.branch || []);
    const selRespD = new Set(curResp.department || []);
    const selRespP = new Set(curResp.person || []);
    const selRespPos = new Set(curResp.position || []);
    const hasRespSel = selRespB.size + selRespD.size + selRespP.size + selRespPos.size > 0;
    const entIds = r.entity_ids || {};
    const selDirected = new Set(entIds.directed || (r.directed_entity_id ? [r.directed_entity_id] : []));
    const selRecipients = new Set(entIds.recipient || (r.recipient_entity_id ? [r.recipient_entity_id] : []));
    const canQuickAdd = can("manage_lists") || can("create");
    const rev = r.review && r.review.total > 0 ? r.review : null;

    openModal(cid ? "تعديل سجل" : `إضافة ${kind === "signal" ? "إشارة" : "مكاتبة"} جديدة`, `
      <form id="rec-edit-form" class="form-stack">
        ${rev ? `
          <div style="display:flex;align-items:center;gap:8px;padding:8px 12px;border-radius:8px;background:var(--surface-alt);border:1px solid var(--border);font-size:13px">
            <strong>📬 تأكيد الاطلاع:</strong>
            <span class="badge ${rev.confirmed >= rev.total ? "badge-success" : "badge-danger"}">${rev.confirmed} / ${rev.total}</span>
            ${rev.pending ? `<span class="muted">متبقي ${rev.pending} لم يؤكد الاطلاع</span>` : `<span class="muted">أكد الجميع الاطلاع</span>`}
          </div>
        ` : ""}
        <div id="rf-dup-warn" class="hidden" style="padding:8px 12px;border-radius:8px;background:#fff7ed;border:1px solid #f59e0b;color:#92400e;font-size:12px"></div>
        <div class="form-grid">
          <label class="field">
            <span>النوع</span>
            <select name="type" id="rf-type">
              <option value="وارد" ${r.type === "وارد" ? "selected" : ""}>وارد</option>
              <option value="صادر" ${r.type === "صادر" ? "selected" : ""}>صادر</option>
            </select>
          </label>
          <label class="field">
            <span>الرقم</span>
            <input name="number" id="rf-number" required value="${esc(r.number || "")}" />
          </label>
          <label class="field">
            <span>الكود (اختياري)</span>
            <input name="code" value="${esc(r.code || "")}" placeholder="مثال: كود السجل" />
          </label>
          <label class="field">
            <span>التاريخ</span>
            <input name="correspondence_date" id="rf-date" type="date" max="${maxDate}" required value="${esc(r.correspondence_date || "")}" />
          </label>
          <label class="field">
            <span>الحالة</span>
            <select name="status">
              ${(state.boot.statuses || []).map((s) => `<option value="${esc(s)}" ${r.status === s ? "selected" : ""}>${esc(s)}</option>`).join("")}
            </select>
          </label>
        </div>
        <label class="field">
          <span>العنوان / الموضوع</span>
          <input name="title" id="rf-title" required value="${esc(r.title || "")}" />
        </label>
        <div class="form-grid">
          <label class="field" id="rf-origin-wrap">
            <span>الجهة المرسِلة (للوارد)</span>
            <div class="input-with-add">
              <select name="origin_entity_id" id="rf-origin-sel">
                <option value="">— اختر جهة —</option>
                ${lks.entities.map((e) => `<option value="${e.id}" ${r.origin_entity_id === e.id ? "selected" : ""}>${esc(e.name)}</option>`).join("")}
              </select>
              ${canQuickAdd ? `<button type="button" id="btn-qadd-entity" class="btn btn-sm btn-secondary" title="إضافة جهة جديدة">+</button>` : ""}
            </div>
          </label>
          <label class="field">
            <span>القسم</span>
            <div class="input-with-add">
              <select name="department_id" id="rf-dept-sel">
                <option value="">— اختياري —</option>
                ${lks.departments.map((d) => `<option value="${d.id}" ${r.department_id === d.id ? "selected" : ""}>${esc(d.name)}</option>`).join("")}
              </select>
              ${canQuickAdd ? `<button type="button" id="btn-qadd-dept" class="btn btn-sm btn-secondary" title="إضافة قسم جديد">+</button>` : ""}
            </div>
          </label>
          <label class="field">
            <span>تاريخ الاستلام (للوارد)</span>
            <input name="received_at" type="date" max="${maxRecv}" value="${esc(r.received_at || "")}" />
          </label>
          <label class="field">
            <span>وقت الاستلام</span>
            <input name="received_time" type="time" value="${esc(r.received_time || "")}" />
          </label>
          <label class="check-field" style="align-self:end;padding-bottom:8px">
            <input type="checkbox" name="is_copy" ${r.is_copy ? "checked" : ""} /> صورة / نسخة
          </label>
        </div>

        <div class="detail-section" id="rf-directed-wrap" style="${r.type === "وارد" ? "" : "display:none"}">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <h4 style="margin:0">الجهات الوارد إليها (متعدد — للوارد)</h4>
          </div>
          <div class="chip-list" id="rf-directed-chips">
            ${lks.entities.map((e) => `<label class="chip-check"><input type="checkbox" name="directed_entity_ids" value="${e.id}" ${selDirected.has(e.id) ? "checked" : ""} /> ${esc(e.name)}</label>`).join("") || `<span class="muted">لا توجد جهات</span>`}
          </div>
        </div>

        <div class="detail-section" id="rf-recipient-wrap" style="${r.type === "صادر" ? "" : "display:none"}">
          <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:6px">
            <h4 style="margin:0">الجهات الصادر إليها (متعدد — للصادر)</h4>
            ${canQuickAdd ? `<button type="button" id="btn-qadd-entity-2" class="btn btn-sm btn-secondary" title="إضافة جهة جديدة">+ جهة جديدة</button>` : ""}
          </div>
          <div class="chip-list" id="rf-recipient-chips">
            ${lks.entities.map((e) => `<label class="chip-check"><input type="checkbox" name="recipient_entity_ids" value="${e.id}" ${selRecipients.has(e.id) ? "checked" : ""} /> ${esc(e.name)}</label>`).join("") || `<span class="muted">لا توجد جهات</span>`}
          </div>
        </div>

        <div class="detail-section">
          <h4>الرد والعرض والمواعيد النهائية</h4>
          <div class="form-grid">
            <label class="check-field"><input type="checkbox" name="response_required" id="rf-resp-req" ${r.response_required ? "checked" : ""} /> يتطلب رد</label>
            <label class="check-field"><input type="checkbox" name="response_immediate" ${r.response_immediate ? "checked" : ""} /> رد فوري</label>
            <label class="field"><span>موعد الرد</span><input type="date" name="response_deadline" value="${esc((r.response_deadline || "").slice(0, 10))}" /></label>
          </div>
          <details id="rf-resp-targets-box" ${hasRespSel || r.response_required ? "open" : ""} style="margin-top:6px;padding:8px;border:1px dashed var(--border);border-radius:8px">
            <summary style="cursor:pointer;font-size:12px;font-weight:700">تحديد المسؤولين عن الرد (الأفرع / الأقسام / الأشخاص / الأعمال الإضافية)</summary>
            <div class="form-stack" style="margin-top:8px">
              <div><div class="muted" style="font-size:11px">الأفرع:</div><div class="chip-list">${lks.branches.map((b) => `<label class="chip-check"><input type="checkbox" name="resp_branch" value="${b.id}" ${selRespB.has(b.id) ? "checked" : ""} /> ${esc(b.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
              <div><div class="muted" style="font-size:11px">الأقسام:</div><div class="chip-list">${lks.departments.map((d) => `<label class="chip-check"><input type="checkbox" name="resp_department" value="${d.id}" ${selRespD.has(d.id) ? "checked" : ""} /> ${esc(d.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
              <div><div class="muted" style="font-size:11px">الأشخاص:</div><div class="chip-list">${lks.persons.map((p) => `<label class="chip-check"><input type="checkbox" name="resp_person" value="${p.id}" ${selRespP.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
              <div><div class="muted" style="font-size:11px">الأعمال الإضافية:</div><div class="chip-list">${lks.positions.map((p) => `<label class="chip-check"><input type="checkbox" name="resp_position" value="${p.id}" ${selRespPos.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
            </div>
          </details>
          <div class="form-grid" style="margin-top:10px">
            <label class="check-field"><input type="checkbox" name="presentation_required" id="rf-pres-req" ${r.presentation_required ? "checked" : ""} /> يتطلب عرض</label>
            <label class="check-field"><input type="checkbox" name="presentation_immediate" ${r.presentation_immediate ? "checked" : ""} /> عرض فوري</label>
            <label class="field"><span>موعد العرض</span><input type="date" name="presentation_deadline" value="${esc((r.presentation_deadline || "").slice(0, 10))}" /></label>
          </div>
          <details id="rf-pres-targets-box" ${hasPresSel || r.presentation_required ? "open" : ""} style="margin-top:6px;padding:8px;border:1px dashed var(--border);border-radius:8px">
            <summary style="cursor:pointer;font-size:12px;font-weight:700">تحديد من يُعرض عليه (الأفرع / الأقسام / الأشخاص / الأعمال الإضافية)</summary>
            <div class="form-stack" style="margin-top:8px">
              <div><div class="muted" style="font-size:11px">الأفرع:</div><div class="chip-list">${lks.branches.map((b) => `<label class="chip-check"><input type="checkbox" name="pres_branch" value="${b.id}" ${selPresB.has(b.id) ? "checked" : ""} /> ${esc(b.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
              <div><div class="muted" style="font-size:11px">الأقسام:</div><div class="chip-list">${lks.departments.map((d) => `<label class="chip-check"><input type="checkbox" name="pres_department" value="${d.id}" ${selPresD.has(d.id) ? "checked" : ""} /> ${esc(d.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
              <div><div class="muted" style="font-size:11px">الأشخاص:</div><div class="chip-list">${lks.persons.map((p) => `<label class="chip-check"><input type="checkbox" name="pres_person" value="${p.id}" ${selPresP.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
              <div><div class="muted" style="font-size:11px">الأعمال الإضافية:</div><div class="chip-list">${lks.positions.map((p) => `<label class="chip-check"><input type="checkbox" name="pres_position" value="${p.id}" ${selPresPos.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">—</span>`}</div></div>
            </div>
          </details>
        </div>

        <div class="detail-section">
          <h4>التوزيع الإلكتروني (الأفرع / الأقسام / الأشخاص / الأعمال الإضافية)</h4>
          <div class="form-stack">
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأفرع:</div>
              <div class="chip-list">
                ${lks.branches.map((b) => `<label class="chip-check"><input type="checkbox" name="target_branch" value="${b.id}" ${selBranches.has(b.id) ? "checked" : ""} /> ${esc(b.name)}</label>`).join("") || `<span class="muted">لا توجد أفرع</span>`}
              </div>
            </div>
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأقسام:</div>
              <div class="chip-list">
                ${lks.departments.map((d) => `<label class="chip-check"><input type="checkbox" name="target_department" value="${d.id}" ${selDepts.has(d.id) ? "checked" : ""} /> ${esc(d.name)}</label>`).join("") || `<span class="muted">لا توجد أقسام</span>`}
              </div>
            </div>
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأشخاص:</div>
              <div class="chip-list">
                ${lks.persons.map((p) => `<label class="chip-check"><input type="checkbox" name="target_person" value="${p.id}" ${selPersons.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا يوجد أشخاص</span>`}
              </div>
            </div>
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأعمال الإضافية:</div>
              <div class="chip-list">
                ${lks.positions.map((p) => `<label class="chip-check"><input type="checkbox" name="target_position" value="${p.id}" ${selPositions.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا توجد أعمال إضافية</span>`}
              </div>
            </div>
          </div>
        </div>

        <label class="field">
          <span>ملاحظات</span>
          <textarea name="notes">${esc(r.notes || "")}</textarea>
        </label>

        ${(r.attachments || []).length ? `
          <div class="detail-section">
            <h4>المرفقات الحالية (حدد لحذفها عند الحفظ)</h4>
            <div class="form-stack">
              ${r.attachments.map((a) => `
                <label class="check-field">
                  <input type="checkbox" name="remove_att" value="${a.id}" />
                  🗑 حذف: <strong>${esc(a.file_name || a.display_path)}</strong>
                </label>
              `).join("")}
            </div>
          </div>
        ` : ""}

        <div class="card" style="background:var(--surface-alt)">
          <div style="font-weight:700;margin-bottom:8px">${cid ? "إضافة مرفق إضافي (اختياري)" : "إضافة مرفق <span style=\"color:var(--danger)\">*</span> <span class=\"muted\" style=\"font-weight:400;font-size:12px\">(مطلوب مرفق واحد على الأقل عند الإنشاء)</span>"}</div>
          <div class="form-grid">
            <label class="field">
              <span>رفع ملف من جهازك</span>
              <input id="rec-file-upload" type="file" />
            </label>
            <label class="field">
              <span>أو مسار/رابط مباشر</span>
              <input id="rec-link-input" type="text" placeholder="مثال: Z:\\ملفات\\file.pdf" />
            </label>
          </div>
          <div id="staged-links-list" class="muted" style="font-size:12px;margin-top:6px"></div>
        </div>

        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" class="btn btn-ghost" id="btn-cancel-rec">إلغاء</button>
          <button type="submit" class="btn btn-primary">حفظ</button>
        </div>
      </form>
    `);

    const typeSel = $("#rf-type", modal);
    const syncTypeBlocks = () => {
      const isIn = typeSel.value === "وارد";
      $("#rf-origin-wrap", modal).style.display = isIn ? "" : "none";
      $("#rf-directed-wrap", modal).style.display = isIn ? "" : "none";
      $("#rf-recipient-wrap", modal).style.display = isIn ? "none" : "";
    };
    syncTypeBlocks();
    typeSel.addEventListener("change", syncTypeBlocks);

    const quickAddEntity = async () => {
      const name = (window.prompt("اسم الجهة الجديدة:") || "").trim();
      if (!name) return;
      try {
        const res = await api("/api/lookups/entity", { method: "POST", body: { name } });
        const newId = res.id;
        const opt = document.createElement("option");
        opt.value = String(newId);
        opt.textContent = name;
        const sel = $("#rf-origin-sel", modal);
        sel.appendChild(opt);
        if (typeSel.value === "وارد") sel.value = String(newId);
        const mkChip = (fieldName, checked) => {
          const lbl = document.createElement("label");
          lbl.className = "chip-check";
          lbl.innerHTML = `<input type="checkbox" name="${fieldName}" value="${newId}" ${checked ? "checked" : ""} /> ${esc(name)}`;
          return lbl;
        };
        $("#rf-directed-chips", modal).appendChild(mkChip("directed_entity_ids", false));
        $("#rf-recipient-chips", modal).appendChild(mkChip("recipient_entity_ids", typeSel.value === "صادر"));
        toast(`تمت إضافة الجهة «${name}».`, "success");
      } catch (ex) { toast(ex.message, "error"); }
    };
    $("#btn-qadd-entity", modal)?.addEventListener("click", quickAddEntity);
    $("#btn-qadd-entity-2", modal)?.addEventListener("click", quickAddEntity);

    $("#btn-qadd-dept", modal)?.addEventListener("click", async () => {
      const name = (window.prompt("اسم القسم الجديد:") || "").trim();
      if (!name) return;
      try {
        const res = await api("/api/lookups/department", { method: "POST", body: { name } });
        const sel = $("#rf-dept-sel", modal);
        const opt = document.createElement("option");
        opt.value = String(res.id);
        opt.textContent = name;
        sel.appendChild(opt);
        sel.value = String(res.id);
        toast(`تمت إضافة القسم «${name}».`, "success");
      } catch (ex) { toast(ex.message, "error"); }
    });

    $("#rf-resp-req", modal)?.addEventListener("change", (e) => {
      if (e.target.checked) $("#rf-resp-targets-box", modal)?.setAttribute("open", "");
    });
    $("#rf-pres-req", modal)?.addEventListener("change", (e) => {
      if (e.target.checked) $("#rf-pres-targets-box", modal)?.setAttribute("open", "");
    });

    const checkDup = async () => {
      const numVal = ($("#rf-number", modal)?.value || "").trim();
      const box = $("#rf-dup-warn", modal);
      if (!box) return;
      if (!numVal) { box.classList.add("hidden"); box.innerHTML = ""; return; }
      try {
        const q = new URLSearchParams({
          ctype: typeSel.value || "وارد",
          number: numVal,
        });
        if (cid) q.set("exclude_id", String(cid));
        const dVal = $("#rf-date", modal)?.value || "";
        if (dVal) q.set("date", dVal);
        const tVal = ($("#rf-title", modal)?.value || "").trim();
        if (tVal) q.set("title", tVal);
        const res = await api(`/api/records/${kind}/check-duplicate?${q.toString()}`);
        const dups = res.duplicates || [];
        if (dups.length) {
          box.innerHTML = `<strong>⚠ تنبيه تكرار محتمل:</strong> يوجد ${dups.length} سجل مشابه (${dups.map((d) => `${esc(d.type)} رقم ${esc(d.number)}: ${esc(d.title)}`).join(" | ")}) — يمكنك المتابعة إن كان مقصوداً.`;
          box.classList.remove("hidden");
        } else {
          box.classList.add("hidden");
          box.innerHTML = "";
        }
      } catch {}
    };
    $("#rf-number", modal)?.addEventListener("blur", checkDup);
    typeSel.addEventListener("change", checkDup);

    $("#btn-cancel-rec", modal).addEventListener("click", closeModal);
    $("#rec-file-upload", modal).addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      const fd = new FormData();
      fd.append("file", file);
      try {
        const up = await api(`/api/attachments/upload?kind=${kind}`, { method: "POST", body: fd });
        stagedLinks.push({ name: up.name, link: up.link, description: "" });
        $("#staged-links-list", modal).textContent = `مرفقات جاهزة للحفظ: ${stagedLinks.map((x) => x.name).join("، ")}`;
        toast("تم تجهيز المرفق.", "success");
      } catch (ex) { toast(ex.message, "error"); }
    });

    $("#rec-edit-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const ctype = String(fd.get("type") || "وارد");
      const originId = fd.get("origin_entity_id") ? Number(fd.get("origin_entity_id")) : null;
      const directedIds = fd.getAll("directed_entity_ids").map(Number).filter(Boolean);
      const recipientIds = fd.getAll("recipient_entity_ids").map(Number).filter(Boolean);
      const deptId = fd.get("department_id") ? Number(fd.get("department_id")) : null;
      const manualLink = $("#rec-link-input", modal).value.trim();
      const newLinks = [...stagedLinks];
      if (manualLink) newLinks.push({ name: "", link: manualLink, description: "" });
      const removedIds = fd.getAll("remove_att").map(Number).filter(Boolean);
      const targets = {
        branch: fd.getAll("target_branch").map(Number).filter(Boolean),
        department: fd.getAll("target_department").map(Number).filter(Boolean),
        person: fd.getAll("target_person").map(Number).filter(Boolean),
        position: fd.getAll("target_position").map(Number).filter(Boolean),
      };
      const tasks = {
        present: ctype === "وارد" ? {
          branch: fd.getAll("pres_branch").map(Number).filter(Boolean),
          department: fd.getAll("pres_department").map(Number).filter(Boolean),
          person: fd.getAll("pres_person").map(Number).filter(Boolean),
          position: fd.getAll("pres_position").map(Number).filter(Boolean),
        } : { branch: [], department: [], person: [], position: [] },
        response: {
          branch: fd.getAll("resp_branch").map(Number).filter(Boolean),
          department: fd.getAll("resp_department").map(Number).filter(Boolean),
          person: fd.getAll("resp_person").map(Number).filter(Boolean),
          position: fd.getAll("resp_position").map(Number).filter(Boolean),
        },
      };

      const payload = {
        type: ctype,
        number: String(fd.get("number") || "").trim(),
        code: String(fd.get("code") || "").trim(),
        title: String(fd.get("title") || "").trim(),
        correspondence_date: String(fd.get("correspondence_date") || ""),
        status: String(fd.get("status") || "قيد المتابعة"),
        notes: String(fd.get("notes") || "").trim(),
        is_copy: fd.get("is_copy") === "on",
        department_id: deptId,
        received_at: ctype === "وارد" ? (String(fd.get("received_at") || "") || null) : null,
        received_time: ctype === "وارد" ? (String(fd.get("received_time") || "") || null) : null,
        origin_entity_id: ctype === "وارد" ? originId : null,
        directed_entity_ids: ctype === "وارد" ? directedIds : [],
        recipient_entity_id: ctype === "صادر" ? (recipientIds[0] || null) : null,
        recipient_entity_ids: ctype === "صادر" ? recipientIds : [],
        response_required: fd.get("response_required") === "on",
        response_immediate: fd.get("response_immediate") === "on",
        response_deadline: String(fd.get("response_deadline") || "") || null,
        presentation_required: fd.get("presentation_required") === "on",
        presentation_immediate: fd.get("presentation_immediate") === "on",
        presentation_deadline: String(fd.get("presentation_deadline") || "") || null,
        targets,
        tasks,
        new_links: newLinks,
        removed_ids: removedIds,
      };
      try {
        await api(cid ? `/api/records/${kind}/${cid}` : `/api/records/${kind}`, {
          method: cid ? "PUT" : "POST",
          body: payload,
        });
        toast("تم الحفظ بنجاح.", "success");
        closeModal();
        onSaved();
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  // ---------------------------------------------------------------- 3. Follow-up Center (Desktop PendingPage Parity)
  const fuState = { seg: "all", showFilters: false, text: "", kind: "", morningMode: false };
  const mrState = { group: "branch", activeType: null, onlyDelayed: false, search: "", selectedId: null };

  function renderViewAsBannerHtml(va) {
    if (!va) return "";
    const pos = Array.isArray(va.positions) ? va.positions : [];
    return `
      <div class="card" style="background:#eff6ff;border:1px solid #93c5fd;margin-bottom:12px;padding:10px 14px">
        <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap">
          <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;font-size:13px">
            <span class="badge badge-info">👤 عرض حساب شخص (قراءة فقط)</span>
            <strong>${esc(va.full_name || va.username || "")}</strong>
            ${va.username ? `<span class="muted">(${esc(va.username)})</span>` : ""}
            ${va.role_label || va.role ? `<span class="badge badge-neutral">${esc(va.role_label || va.role)}</span>` : ""}
            <span class="muted">| الشخص: <strong>${esc(va.person || "غير مرتبط")}</strong></span>
            <span class="muted">| الفرع: <strong>${esc(va.branch || "غير مرتبط")}</strong></span>
            ${pos.length ? `<span class="muted">| الأعمال الإضافية: ${pos.map((p) => `<span class="badge badge-neutral">${esc(p)}</span>`).join(" ")}</span>` : `<span class="muted">| الأعمال الإضافية: لا يوجد</span>`}
          </div>
          <button type="button" class="btn btn-sm btn-secondary btn-exit-view-as">✕ إنهاء العرض</button>
        </div>
      </div>
    `;
  }

  function wireExitViewAs(root) {
    $$(".btn-exit-view-as", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api("/api/scope/view-as", { method: "POST", body: { user_id: null } });
        await bootstrap();
      } catch (ex) { toast(ex.message, "error"); }
    }));
  }

  async function renderFollowup(root) {
    if (fuState.morningMode) {
      await renderMorningReportInline(root);
      return;
    }
    const [data, distRes, visitsRes, voyagesRes] = await Promise.all([
      api("/api/followup"),
      api("/api/distribution?status=pending").catch(() => ({ rows: [] })),
      api("/api/visits").catch(() => ({ rows: [] })),
      api("/api/voyages").catch(() => ({ rows: [] })),
    ]);
    const viewAs = data.view_as || state.boot?.view_as || null;
    const isViewAs = Boolean(viewAs);
    const rawPending = data.pending || [];
    const done = data.done || [];
    const distRows = distRes.rows || [];
    const needVisits = (visitsRes.rows || []).filter((v) => v.state?.key === "needs_report" || v.state?.key === "ongoing");
    const needVoyages = (voyagesRes.rows || []).filter((v) => v.state?.key === "needs_completion" || v.state?.key === "ongoing");

    const isResp = (p) => p.purpose === "response" || String(p.category || p.task_label || p.label || "").includes("رد");
    const isPres = (p) => p.purpose === "present" || String(p.category || p.task_label || p.label || "").includes("عرض");
    const isLate = (p) => Boolean(p.overdue || p.state === "overdue");
    const isUnassigned = (p) => !p.presentation_id && !p.pid;

    const textQ = fuState.text.trim().toLowerCase();
    const matchText = (s) => !textQ || String(s || "").toLowerCase().includes(textQ);
    const matchKind = (k) => !fuState.kind || k === fuState.kind;

    const respList = rawPending.filter((p) => isResp(p) && matchKind(p.kind) && matchText(`${p.number} ${p.title} ${p.target || p.task_label}`));
    const presList = rawPending.filter((p) => isPres(p) && matchKind(p.kind) && matchText(`${p.number} ${p.title} ${p.target || p.task_label}`));
    const unassList = rawPending.filter((p) => isUnassigned(p) && matchKind(p.kind) && matchText(`${p.number} ${p.title} ${p.target || p.task_label}`));
    const pendFiltered = rawPending.filter((p) => matchKind(p.kind) && matchText(`${p.number} ${p.title} ${p.target || p.task_label}`));
    const distFiltered = distRows.filter((r) => matchKind(r.kind) && matchText(`${r.number} ${r.title} ${r.target_name}`));
    const visitsFiltered = needVisits.filter((v) => matchText(`${v.company || v.company_name} ${v.subject}`));
    const voyagesFiltered = needVoyages.filter((v) => matchText(`${v.name} ${v.topic}`));
    const doneFiltered = done.filter((d) => matchKind(d.kind) && matchText(`${d.number} ${d.title} ${d.target || d.task_label}`));

    const totalAll = pendFiltered.length + distFiltered.length + visitsFiltered.length + voyagesFiltered.length;

    const SEGS = [
      ["all", `📋 الكل (${totalAll})`],
      ["response", `↩ الردود (${respList.length})`],
      ["present", `👁 العرض (${presList.length})`],
      ["unassigned", `❓ لم يُسند (${unassList.length})`],
      ["dist", `📬 التوزيعات الإلكترونية (${distFiltered.length})`],
      ["visits", `🏢 زيارات تحتاج تقريراً / متابعة (${visitsFiltered.length})`],
      ["voyages", `⚓ طلعات إبحار تحتاج متابعة (${voyagesFiltered.length})`],
      ["done", `✅ المكتملة حديثاً (${doneFiltered.length})`],
    ];

    const fuChips = [];
    if (fuState.text) fuChips.push({ key: "text", label: `بحث: ${fuState.text}` });
    if (fuState.kind) fuChips.push({ key: "kind", label: fuState.kind === "signal" ? "النوع: الإشارات فقط" : "النوع: المكاتبات فقط" });

    const renderRecCards = (list) => list.map((p) => {
      const k = p.kind === "signal" ? "signal" : "correspondence";
      const rid = p.record_id || p.id;
      const pid = p.presentation_id || p.pid;
      const respFlag = isResp(p);
      const late = isLate(p);
      const accent = late ? "#c62828" : (respFlag ? "#d97706" : "#1d4ed8");
      const kindPillBg = k === "signal" ? "#ede9fe" : "#ccfbf1";
      const kindPillFg = k === "signal" ? "#6d28d9" : "#0f766e";
      const stateBg = late ? "#fee2e2" : "#fef3c7";
      const stateFg = late ? "#b91c1c" : "#b45309";
      return `
        <div class="fu-card fu-rec-row" style="--fu-accent:${accent}" data-kind="${k}" data-rec-id="${rid || ""}" title="اضغط مرتين لفتح المرفق">
          <div class="fu-card-head">
            <div class="fu-card-head-main">
              <span class="fu-pill" style="background:${kindPillBg};color:${kindPillFg}">${k === "signal" ? "📡 إشارة" : "📨 مكاتبة"}</span>
              <span class="fu-card-title">رقم ${esc(p.number || "—")} — ${esc(p.title || "")}</span>
            </div>
            <span class="fu-pill" style="background:${stateBg};color:${stateFg}">${late ? "⏳ " : ""}${esc(p.state_label || (late ? "متأخر" : "قيد المتابعة"))}</span>
          </div>
          <div class="fu-card-meta">
            <span>🎯 <strong>المهمة / المستهدف:</strong> ${esc(p.target || p.task_label || p.label || p.category || "—")}</span>
            ${p.deadline ? `<span>📅 <strong>الموعد:</strong> ${esc(p.deadline)}</span>` : ""}
          </div>
          <div class="fu-card-foot">
            <span class="muted" style="font-size:11.5px">${respFlag ? "↩ مطلوب رد" : "👁 مطلوب عرض"}</span>
            <div class="actions-row" style="flex-wrap:wrap">
              ${rid ? `<button class="btn btn-sm btn-secondary fu-open-rec" data-kind="${k}" data-id="${rid}">📎 تفاصيل</button>` : ""}
              ${rid && !isViewAs && can("create") ? `<button class="btn btn-sm btn-ghost fu-reply-rec" data-kind="${k}" data-id="${rid}" data-num="${esc(p.number || "")}">↩ رد</button>` : ""}
              ${pid && !isViewAs && (respFlag ? can("complete_response") : can("complete_workflow")) ? `<button class="btn btn-sm btn-success complete-pres-btn" data-id="${pid}">${respFlag ? "✔ تم الرد" : "✔ تم العرض"}</button>` : ""}
            </div>
          </div>
        </div>
      `;
    }).join("");

    let bodyHtml = "";
    const seg = fuState.seg === "late_reply" ? "response" : fuState.seg;
    if (["all", "response", "present", "unassigned"].includes(seg)) {
      const list = seg === "response" ? respList : seg === "present" ? presList : seg === "unassigned" ? unassList : pendFiltered;
      bodyHtml += `
        <div class="dash-section-title">📨 المكاتبات والإشارات المعلّقة (${list.length})</div>
        <div class="fu-cards-list">
          ${list.length ? renderRecCards(list) : `<div class="card empty-cell">👍 لا توجد بنود معلّقة مطابقة حالياً.</div>`}
        </div>
      `;
    }
    if (seg === "dist") {
      bodyHtml = `<div id="fu-embedded-dist"></div>`;
    } else if (seg === "all" && distFiltered.length) {
      bodyHtml += `
        <div class="page-header" style="margin-top:8px">
          <div class="dash-section-title" style="margin:0">📬 التوزيعات الإلكترونية بانتظار التأكيد (${distFiltered.length})</div>
          <button type="button" id="btn-fu-go-dist" class="btn btn-secondary btn-sm">📬 فتح في التوزيعات الإلكترونية</button>
        </div>
        <div class="fu-cards-list">
          ${distFiltered.map((r) => `
            <div class="fu-tagged-wrap">
              <span class="fu-tag-pill" style="background:#0369a1">توزيعة إلكترونية</span>
              <div class="fu-card fu-rec-row" style="--fu-accent:#c62828" data-kind="${esc(r.kind)}" data-rec-id="${r.record_id}">
                <div class="fu-card-head">
                  <div class="fu-card-head-main">
                    <span class="fu-pill" style="background:${r.kind === "signal" ? "#ede9fe" : "#ccfbf1"};color:${r.kind === "signal" ? "#6d28d9" : "#0f766e"}">${r.kind === "signal" ? "إشارة" : "مكاتبة"}</span>
                    <span class="fu-card-title">رقم ${esc(r.number)} — ${esc(r.title)}</span>
                  </div>
                  <span class="fu-pill" style="background:#fee2e2;color:#b91c1c">⏳ بانتظار تأكيد الاطلاع</span>
                </div>
                <div class="fu-card-foot">
                  <span class="fu-card-meta">📬 <strong>المستلم:</strong> ${esc(r.target_name || "—")}</span>
                  <button class="btn btn-sm btn-secondary fu-open-rec" data-kind="${esc(r.kind)}" data-id="${r.record_id}">📎 تفاصيل</button>
                </div>
              </div>
            </div>
          `).join("")}
        </div>
      `;
    }
    if (seg === "all" || seg === "visits") {
      if (seg === "visits" || visitsFiltered.length) {
        bodyHtml += `
          <div class="dash-section-title">🏢 زيارات تحتاج تقريراً أو متابعة (${visitsFiltered.length})</div>
          <div class="fu-cards-list">
            ${visitsFiltered.length ? visitsFiltered.map((v) => `
              <div class="fu-tagged-wrap">
                <span class="fu-tag-pill" style="background:#6d28d9">زيارة</span>
                <div class="fu-card" style="--fu-accent:${v.state?.key === "needs_report" ? "#c62828" : "#6d28d9"}">
                  <div class="fu-card-head">
                    <span class="fu-card-title">🏢 ${esc(v.company || v.company_name || "—")} — ${esc(v.subject || "")}</span>
                    <span class="fu-pill" style="background:${v.state?.key === "needs_report" ? "#fee2e2" : "#dbeafe"};color:${v.state?.key === "needs_report" ? "#b91c1c" : "#1d4ed8"}">${esc(v.state?.label || "")}</span>
                  </div>
                  <div class="fu-card-foot">
                    <span class="muted" style="font-size:12px">📅 ${esc(v.start_date)} — ${esc(v.end_date)}</span>
                    <button class="btn btn-sm btn-secondary fu-open-visit" data-id="${v.id}">فتح الزيارة</button>
                  </div>
                </div>
              </div>
            `).join("") : `<div class="card empty-cell">لا توجد زيارات تحتاج متابعة.</div>`}
          </div>
        `;
      }
    }
    if (seg === "all" || seg === "voyages") {
      if (seg === "voyages" || voyagesFiltered.length) {
        bodyHtml += `
          <div class="dash-section-title">⚓ طلعات إبحار تحتاج استكمالاً أو متابعة (${voyagesFiltered.length})</div>
          <div class="fu-cards-list">
            ${voyagesFiltered.length ? voyagesFiltered.map((v) => `
              <div class="fu-tagged-wrap">
                <span class="fu-tag-pill" style="background:#0f766e">طلعة إبحار</span>
                <div class="fu-card" style="--fu-accent:${v.state?.key === "needs_completion" ? "#c62828" : "#0f766e"}">
                  <div class="fu-card-head">
                    <span class="fu-card-title">⚓ ${esc(v.name)} ${v.topic ? `— ${esc(v.topic)}` : ""}</span>
                    <span class="fu-pill" style="background:${v.state?.key === "needs_completion" ? "#fee2e2" : "#ccfbf1"};color:${v.state?.key === "needs_completion" ? "#b91c1c" : "#0f766e"}">${esc(v.state?.label || "")}</span>
                  </div>
                  <div class="fu-card-foot">
                    <span class="muted" style="font-size:12px">🕒 ${esc(v.start_at)} — ${esc(v.end_at)}</span>
                    <button class="btn btn-sm btn-secondary fu-open-voyage" data-id="${v.id}">فتح الطلعة</button>
                  </div>
                </div>
              </div>
            `).join("") : `<div class="card empty-cell">لا توجد طلعات تحتاج متابعة.</div>`}
          </div>
        `;
      }
    }
    if (seg === "done") {
      bodyHtml = `
        <div class="dash-section-title">✅ المكتملة حديثاً (${doneFiltered.length})</div>
        <div class="fu-cards-list">
          ${doneFiltered.slice(0, 80).map((d) => {
            const k = d.kind === "signal" ? "signal" : "correspondence";
            const rid = d.record_id || d.id;
            return `
              <div class="fu-card fu-rec-row" style="--fu-accent:#15803d" data-kind="${k}" data-rec-id="${rid || ""}">
                <div class="fu-card-head">
                  <div class="fu-card-head-main">
                    <span class="fu-pill" style="background:#dcfce7;color:#15803d">${k === "signal" ? "إشارة" : "مكاتبة"}</span>
                    <span class="fu-card-title">رقم ${esc(d.number || "")} — ${esc(d.title || "")}</span>
                  </div>
                  <span class="fu-pill" style="background:#dcfce7;color:#15803d">✅ مكتمل</span>
                </div>
                <div class="fu-card-foot">
                  <span class="muted" style="font-size:12px">${esc(d.target || d.task_label || d.label || "مكتمل")}</span>
                  ${rid ? `<button class="btn btn-sm btn-secondary fu-open-rec" data-kind="${k}" data-id="${rid}">📎 تفاصيل</button>` : ""}
                </div>
              </div>
            `;
          }).join("") || `<div class="card empty-cell">لا توجد عناصر مكتملة.</div>`}
        </div>
      `;
    }

    const expParams = new URLSearchParams({ tab: seg });
    if (fuState.kind) expParams.set("kind", fuState.kind);
    if (fuState.text) expParams.set("text", fuState.text);

    root.innerHTML = `
      ${renderViewAsBannerHtml(viewAs)}
      <div class="dash-header">
        <div>
          <h2 style="margin:0">مركز المتابعة <span class="badge badge-warning">${totalAll} معلّق</span></h2>
          <div class="dash-sub">جميع الردود والعروض والتوزيعات والزيارات والطلعات التي تحتاج متابعة أو إنجاز</div>
        </div>
        <div class="actions-row" style="flex-wrap:wrap">
          <button type="button" id="btn-fu-morning" class="btn btn-morning btn-sm">☀ التقرير الصباحي</button>
          <button type="button" id="btn-fu-filters" class="btn btn-secondary btn-sm">🔎 فلاتر</button>
          <button type="button" id="btn-fu-refresh" class="btn btn-secondary btn-sm">تحديث</button>
          ${can("export") ? (isViewAs
            ? `<button type="button" class="btn btn-secondary btn-sm" disabled title="تصدير مركز المتابعة معطّل أثناء وضع عرض حساب شخص">📊 تصدير Excel</button>`
            : `<a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/followup/export-excel?${expParams.toString()}`)}">📊 تصدير Excel</a>`) : ""}
          <button type="button" id="btn-fu-report-opts" class="btn btn-success btn-sm" ${isViewAs ? `disabled title="تقرير المتابعة معطّل أثناء وضع عرض حساب شخص"` : ""}>🖨 تقرير المتابعة</button>
          ${isViewAs
            ? `<button type="button" class="btn btn-secondary btn-sm" disabled title="معطّل أثناء وضع عرض حساب شخص">📝 Word</button>`
            : `<a class="btn btn-secondary btn-sm" href="${authedUrl("/api/followup/report-word")}">📝 Word</a>`}
        </div>
      </div>

      <div class="dash-seg-bar" role="tablist">
        ${SEGS.map(([k, lbl]) => `<button type="button" class="dash-seg-btn fu-seg-btn ${seg === k ? "active" : ""}" data-seg="${k}">${lbl}</button>`).join("")}
      </div>

      ${fuChips.length ? `
        <div class="active-chips-bar">
          <span class="active-chips-lbl">الفلاتر النشطة:</span>
          ${fuChips.map((c) => `<span class="filter-chip">${esc(c.label)} <button type="button" class="fu-rm-chip" data-key="${c.key}" title="إزالة">✕</button></span>`).join("")}
          <button type="button" id="btn-fu-clear-chips" class="filter-chip-clear">✕ مسح الفلاتر</button>
        </div>
      ` : ""}

      <form id="fu-filter-form" class="adv-filters ${fuState.showFilters ? "" : "hidden"}">
        <label class="field"><span>بحث نصي</span><input type="search" name="text" value="${esc(fuState.text)}" placeholder="رقم / عنوان / مستهدف..." /></label>
        <label class="field"><span>النوع</span>
          <select name="kind">
            <option value="">الكل (مكاتبات وإشارات)</option>
            <option value="correspondence" ${fuState.kind === "correspondence" ? "selected" : ""}>المكاتبات فقط</option>
            <option value="signal" ${fuState.kind === "signal" ? "selected" : ""}>الإشارات فقط</option>
          </select>
        </label>
        <div class="actions-row" style="align-self:end">
          <button type="submit" class="btn btn-primary btn-sm">تطبيق</button>
          <button type="button" id="btn-fu-f-reset" class="btn btn-ghost btn-sm">مسح</button>
        </div>
      </form>

      ${bodyHtml}
    `;

    wireExitViewAs(root);
    if (seg === "dist") {
      const host = $("#fu-embedded-dist", root);
      if (host) await renderDistribution(host, { embedded: true, initialStatus: "pending" });
    }
    $$(".fu-rec-row", root).forEach((tr) => tr.addEventListener("dblclick", (e) => {
      if (e.target.closest("button, a, input, select, label")) return;
      const rid = Number(tr.dataset.recId || 0);
      if (rid) openRecordAttachments(tr.dataset.kind || "correspondence", rid);
    }));
    $("#btn-fu-morning", root).addEventListener("click", () => {
      fuState.morningMode = true;
      renderFollowup(root);
    });
    $$(".fu-seg-btn", root).forEach((b) => b.addEventListener("click", () => {
      fuState.seg = b.dataset.seg;
      renderFollowup(root);
    }));
    $$(".fu-rm-chip", root).forEach((b) => b.addEventListener("click", () => {
      fuState[b.dataset.key] = "";
      renderFollowup(root);
    }));
    $("#btn-fu-clear-chips", root)?.addEventListener("click", () => {
      fuState.text = ""; fuState.kind = "";
      renderFollowup(root);
    });
    $("#btn-fu-filters", root).addEventListener("click", () => {
      fuState.showFilters = !fuState.showFilters;
      $("#fu-filter-form", root).classList.toggle("hidden", !fuState.showFilters);
    });
    $("#btn-fu-refresh", root).addEventListener("click", () => renderFollowup(root));
    $("#fu-filter-form", root).addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      fuState.text = String(fd.get("text") || "").trim();
      fuState.kind = String(fd.get("kind") || "");
      renderFollowup(root);
    });
    $("#btn-fu-f-reset", root).addEventListener("click", () => {
      fuState.text = ""; fuState.kind = "";
      renderFollowup(root);
    });
    $("#btn-fu-go-dist", root)?.addEventListener("click", () => { distFilter.status = "pending"; loadView("distribution"); });
    $("#btn-fu-report-opts", root)?.addEventListener("click", () => { if (!isViewAs) openFollowReportDialog(); });
    $$(".fu-open-rec", root).forEach((b) => b.addEventListener("click", () => openRecordDetails(b.dataset.kind, Number(b.dataset.id), () => renderFollowup(root))));
    $$(".fu-reply-rec", root).forEach((b) => b.addEventListener("click", () => openCreateReplyModal(b.dataset.kind, Number(b.dataset.id), b.dataset.num, () => renderFollowup(root))));
    $$(".fu-open-visit", root).forEach((b) => b.addEventListener("click", () => openVisitDetails(Number(b.dataset.id), () => renderFollowup(root))));
    $$(".fu-open-voyage", root).forEach((b) => b.addEventListener("click", () => openVoyageDetails(Number(b.dataset.id), () => renderFollowup(root))));

    $$(".complete-pres-btn", root).forEach((b) => b.addEventListener("click", () => {
      openModal("إنجاز المهمة", `
        <form id="complete-pres-form" class="form-stack">
          <label class="field">
            <span>ملاحظة الإنجاز / سبب الإغلاق بدون صادر</span>
            <input name="no_outgoing_note" required placeholder="مثال: تم التنفيذ والمتابعة" />
          </label>
          <button class="btn btn-success" type="submit">تأكيد الإنجاز</button>
        </form>
      `);
      $("#complete-pres-form", modal).addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
          await api(`/api/presentations/${b.dataset.id}/complete`, {
            method: "POST",
            body: { no_outgoing_note: new FormData(e.target).get("no_outgoing_note") },
          });
          toast("تم تسجيل الإنجاز.", "success");
          closeModal();
          renderFollowup(root);
        } catch (ex) { toast(ex.message, "error"); }
      });
    }));
  }

  // ---- Embedded Morning Report (التقرير الصباحي المدمج داخل مركز المتابعة) ----
  async function renderMorningReportInline(root) {
    const data = await api("/api/morning-report?scoped=false");
    const totals = data.totals || { total: 0, reply: 0, present: 0, dist: 0, visit: 0 };
    const sections = data.sections || {};
    const GROUPS = [
      ["branch", "الأفرع", "الفرع", false],
      ["department", "الأقسام", "القسم", true],
      ["person", "الضباط", "الضابط", true],
      ["position", "الأعمال الإضافية", "العمل الإضافي", false],
    ];
    const activeGroup = GROUPS.find((g) => g[0] === mrState.group) || GROUPS[0];
    const [gkey, gtitle, gsingle, hasBranchCol] = activeGroup;
    const rawRows = sections[gkey] || [];
    const q = mrState.search.trim().toLowerCase();

    const rows = rawRows.filter((r) => {
      if (mrState.onlyDelayed && !(r.total > 0)) return false;
      if (mrState.activeType && !(r[mrState.activeType] > 0)) return false;
      if (q && !(`${r.name || ""} ${r.branch_name || ""}`.toLowerCase().includes(q))) return false;
      return true;
    });

    const selectedRow = rows.find((r) => r.id === mrState.selectedId) || rows.find((r) => r.total > 0) || rows[0] || null;
    if (selectedRow) mrState.selectedId = selectedRow.id;
    const detailItems = selectedRow
      ? (selectedRow.items || []).filter((it) => !mrState.activeType || it.type === mrState.activeType)
      : [];

    const kpiDefs = [
      { key: null, cls: "mr-kpi-total", label: "إجمالي المتأخرات", val: totals.total || 0 },
      { key: "reply", cls: "mr-kpi-reply", label: "ردود مطلوبة", val: totals.reply || 0 },
      { key: "present", cls: "mr-kpi-present", label: "عرض على القائد", val: totals.present || 0 },
      { key: "dist", cls: "mr-kpi-dist", label: "توزيع إلكتروني", val: totals.dist || 0 },
      { key: "visit", cls: "mr-kpi-visit", label: "زيارات / تقارير", val: totals.visit || 0 },
    ];

    const typeBadge = (t, lbl) => {
      const m = { reply: "badge-danger", present: "badge-warning", dist: "badge-info", visit: "badge-success" };
      return `<span class="badge ${m[t] || "badge-neutral"}">${esc(lbl || t)}</span>`;
    };

    const fmtCell = (val, cls) => val > 0 ? `<td class="mr-num ${cls}">${val}</td>` : `<td class="mr-num mr-cell-zero">—</td>`;

    root.innerHTML = `
      <div class="mr-banner">
        <div>
          <h2>☀ التقرير الصباحي — بيان متأخرات المركب</h2>
          <div class="mr-sub">ملخص لحظي مقسّم حسب الأفرع والأقسام والضباط والأعمال الإضافية — ${esc(data.generated_at ? String(data.generated_at).slice(0, 16).replace("T", " ") : "")}</div>
        </div>
        <div class="actions-row" style="flex-wrap:wrap">
          <button type="button" id="btn-mr-pdf" class="btn btn-sm" style="background:#dc2626;color:#fff;border-color:#b91c1c">📕 طباعة / PDF (مخصّص)</button>
          <button type="button" id="btn-mr-excel" class="btn btn-sm" style="background:#059669;color:#fff;border-color:#047857">📊 تصدير Excel</button>
          <button type="button" id="btn-mr-refresh" class="btn btn-sm" style="background:rgba(255,255,255,0.16);color:#fff;border-color:rgba(255,255,255,0.3)">🔄 تحديث</button>
          <button type="button" id="btn-mr-back" class="btn btn-sm" style="background:#f59e0b;color:#111827;border-color:#d97706;font-weight:700">← العودة لبطاقات المتابعة</button>
        </div>
      </div>

      <div class="mr-kpi-grid">
        ${kpiDefs.map((k) => `
          <button type="button" class="mr-kpi ${k.cls} ${mrState.activeType === k.key ? "active" : ""}" data-type="${k.key || ""}">
            <div class="mr-kpi-val">${k.val}</div>
            <div class="mr-kpi-lbl">${k.label}</div>
          </button>
        `).join("")}
      </div>

      <div class="mr-ctrl-bar">
        <div class="dash-seg-bar" style="margin:0">
          ${GROUPS.map(([k, title]) => {
            const cnt = (sections[k] || []).filter((x) => x.total > 0).length;
            return `<button type="button" class="dash-seg-btn mr-grp-btn ${gkey === k ? "active" : ""}" data-grp="${k}">${title} (${cnt})</button>`;
          }).join("")}
        </div>
        <div class="actions-row" style="flex-wrap:wrap">
          <label class="check-field" style="font-size:13px"><input type="checkbox" id="chk-mr-delayed" ${mrState.onlyDelayed ? "checked" : ""} /> متأخرون فقط</label>
          <input type="search" id="inp-mr-search" value="${esc(mrState.search)}" placeholder="بحث داخل ${gtitle}..." style="min-width:190px;padding:6px 10px;border-radius:8px;border:1px solid var(--border)" />
        </div>
      </div>

      <div class="card" style="padding:0;overflow:hidden;margin-bottom:14px">
        <div class="table-wrap" style="border:none;border-radius:0">
          <table class="mr-table">
            <thead>
              <tr>
                <th style="width:48px;text-align:center">#</th>
                <th>${gsingle}</th>
                ${hasBranchCol ? `<th>الفرع</th>` : ""}
                <th style="text-align:center;width:105px">إجمالي</th>
                <th style="text-align:center;width:105px">ردود</th>
                <th style="text-align:center;width:105px">عرض</th>
                <th style="text-align:center;width:115px">توزيع إلكتروني</th>
                <th style="text-align:center;width:105px">زيارات</th>
              </tr>
            </thead>
            <tbody>
              ${rows.length ? rows.map((r, i) => `
                <tr class="mr-summary-row ${selectedRow && selectedRow.id === r.id ? "selected" : ""}" data-id="${r.id}" style="cursor:pointer">
                  <td style="text-align:center;color:var(--muted)">${i + 1}</td>
                  <td><strong>${esc(r.name)}</strong></td>
                  ${hasBranchCol ? `<td>${esc(r.branch_name || "—")}</td>` : ""}
                  ${fmtCell(r.total, "mr-cell-total")}
                  ${fmtCell(r.reply, "mr-cell-reply")}
                  ${fmtCell(r.present, "mr-cell-present")}
                  ${fmtCell(r.dist, "mr-cell-dist")}
                  ${fmtCell(r.visit, "mr-cell-visit")}
                </tr>
              `).join("") : `<tr><td colspan="${hasBranchCol ? 8 : 7}" class="empty-cell">لا توجد بيانات مطابقة 🎉</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>

      <div class="card" style="padding:0;overflow:hidden">
        <div style="padding:12px 16px;background:var(--surface-alt);border-bottom:1px solid var(--border);display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px">
          <h3 style="margin:0;font-size:15px">
            📋 تفاصيل المتأخرات: ${selectedRow ? `<span style="color:var(--primary)">${esc(selectedRow.name)}</span> (${detailItems.length})` : "اختر صفاً من الجدول أعلاه"}
          </h3>
          ${mrState.activeType ? `<button type="button" id="btn-mr-clear-type" class="filter-chip-clear">✕ إظهار كل الأنواع</button>` : ""}
        </div>
        <div class="table-wrap" style="border:none;border-radius:0">
          <table class="mr-table">
            <thead>
              <tr>
                <th style="width:120px">التصنيف</th>
                <th style="width:95px">السجل</th>
                <th style="width:110px">الرقم</th>
                <th>الموضوع / العنوان</th>
                <th style="width:140px">مدة التأخير</th>
                <th style="width:140px">الحالة</th>
                <th style="width:90px">إجراء</th>
              </tr>
            </thead>
            <tbody>
              ${detailItems.length ? detailItems.map((it) => `
                <tr>
                  <td>${typeBadge(it.type, it.type_label)}</td>
                  <td><span class="badge badge-neutral">${esc(it.kind_label || it.kind)}</span></td>
                  <td><strong>${esc(it.number || "")}</strong></td>
                  <td>${esc(it.title || "")}</td>
                  <td><strong>${esc(it.wait_text || "—")}</strong></td>
                  <td>${esc(it.state_label || "—")}</td>
                  <td>
                    <button type="button" class="btn btn-sm btn-secondary mr-open-item" data-kind="${esc(it.kind)}" data-id="${it.record_id}">فتح</button>
                  </td>
                </tr>
              `).join("") : `<tr><td colspan="7" class="empty-cell">${selectedRow ? "لا توجد متأخرات لهذا البند 🎉" : "اختر صفاً من الجدول أعلاه لعرض تفاصيله."}</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    `;

    $("#btn-mr-back", root).addEventListener("click", () => {
      fuState.morningMode = false;
      renderFollowup(root);
    });
    $("#btn-mr-refresh", root).addEventListener("click", () => renderMorningReportInline(root));
    $("#btn-mr-pdf", root).addEventListener("click", () => openMorningPdfModal(selectedRow));
    $("#btn-mr-excel", root).addEventListener("click", async () => {
      try {
        const tok = getToken();
        const headers = { "Content-Type": "application/json" };
        if (tok) headers["X-Session-Token"] = tok;
        const res = await fetch("/api/morning-report/export-excel", {
          method: "POST",
          credentials: "same-origin",
          headers,
          body: JSON.stringify({ scoped: false, only_delayed: mrState.onlyDelayed }),
        });
        if (!res.ok) throw new Error("تعذّر تصدير ملف Excel.");
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `morning_report_${new Date().toISOString().slice(0, 10)}.xlsx`;
        a.click();
        URL.revokeObjectURL(url);
        toast("تم تصدير التقرير الصباحي إلى Excel.", "success");
      } catch (ex) { toast(ex.message, "error"); }
    });
    $$(".mr-kpi", root).forEach((btn) => btn.addEventListener("click", () => {
      const t = btn.dataset.type || null;
      mrState.activeType = (mrState.activeType === t) ? null : t;
      renderMorningReportInline(root);
    }));
    $("#btn-mr-clear-type", root)?.addEventListener("click", () => {
      mrState.activeType = null;
      renderMorningReportInline(root);
    });
    $$(".mr-grp-btn", root).forEach((btn) => btn.addEventListener("click", () => {
      mrState.group = btn.dataset.grp;
      mrState.selectedId = null;
      renderMorningReportInline(root);
    }));
    $("#chk-mr-delayed", root).addEventListener("change", (e) => {
      mrState.onlyDelayed = Boolean(e.target.checked);
      renderMorningReportInline(root);
    });
    const srch = $("#inp-mr-search", root);
    let srchTimer = null;
    srch.addEventListener("input", () => {
      clearTimeout(srchTimer);
      srchTimer = setTimeout(() => {
        mrState.search = srch.value;
        renderMorningReportInline(root);
      }, 260);
    });
    $$(".mr-summary-row", root).forEach((tr) => tr.addEventListener("click", () => {
      mrState.selectedId = Number(tr.dataset.id);
      renderMorningReportInline(root);
    }));
    $$(".mr-open-item", root).forEach((btn) => btn.addEventListener("click", () => {
      const k = btn.dataset.kind;
      const id = Number(btn.dataset.id);
      if (k === "visit") openVisitDetails(id, () => renderMorningReportInline(root));
      else openRecordDetails(k === "signal" ? "signal" : "correspondence", id, () => renderMorningReportInline(root));
    }));
  }

  function openMorningPdfModal(selectedRow) {
    openModal("📕 تخصيص طباعة / PDF التقرير الصباحي", `
      <form id="mr-pdf-form" class="form-stack">
        <label class="field">
          <span>عنوان التقرير</span>
          <input name="title" value="التقرير الصباحي — بيان متأخرات المركب" />
        </label>
        <div class="form-grid">
          <div>
            <div class="muted" style="font-size:12px;font-weight:700;margin-bottom:6px">الأقسام المشمولة:</div>
            <label class="check-field"><input type="checkbox" name="sec" value="branch" checked /> الأفرع</label>
            <label class="check-field"><input type="checkbox" name="sec" value="department" checked /> الأقسام</label>
            <label class="check-field"><input type="checkbox" name="sec" value="person" checked /> الضباط</label>
            <label class="check-field"><input type="checkbox" name="sec" value="position" checked /> الأعمال الإضافية</label>
          </div>
          <div>
            <div class="muted" style="font-size:12px;font-weight:700;margin-bottom:6px">أنواع المتأخرات:</div>
            <label class="check-field"><input type="checkbox" name="typ" value="reply" checked /> ردود مطلوبة</label>
            <label class="check-field"><input type="checkbox" name="typ" value="present" checked /> عرض على القائد</label>
            <label class="check-field"><input type="checkbox" name="typ" value="dist" checked /> توزيع إلكتروني</label>
            <label class="check-field"><input type="checkbox" name="typ" value="visit" checked /> زيارات / تقارير</label>
          </div>
        </div>
        <div class="form-grid">
          <label class="check-field"><input type="checkbox" name="only_delayed" checked /> المتأخرون فقط</label>
          <label class="check-field"><input type="checkbox" name="include_kpis" checked /> تضمين بطاقات الإجمالي</label>
          <label class="check-field"><input type="checkbox" name="include_details" checked /> تضمين جدول التفاصيل</label>
          ${selectedRow ? `<label class="check-field"><input type="checkbox" name="only_selected" /> طباعة «${esc(selectedRow.name)}» فقط</label>` : ""}
        </div>
        <label class="field">
          <span>توقيع / ملاحظة أسفل التقرير (اختياري)</span>
          <input name="signature" placeholder="مثال: يُعرض على السيد قائد السفينة" />
        </label>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" class="btn btn-ghost" id="btn-mr-pdf-cancel">إلغاء</button>
          <button type="submit" class="btn btn-primary">🖨 فتح للطباعة / حفظ PDF</button>
        </div>
      </form>
    `);
    $("#btn-mr-pdf-cancel", modal)?.addEventListener("click", closeModal);
    $("#mr-pdf-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const sections = fd.getAll("sec");
      const types = fd.getAll("typ");
      const onlySel = fd.get("only_selected") === "on";
      const payload = {
        scoped: false,
        title: String(fd.get("title") || "").trim() || "التقرير الصباحي — بيان متأخرات المركب",
        sections: onlySel && selectedRow ? [mrState.group] : (sections.length ? sections : ["branch"]),
        types: types.length ? types : ["reply", "present", "dist", "visit"],
        only_delayed: fd.get("only_delayed") === "on",
        include_kpis: fd.get("include_kpis") === "on",
        include_details: fd.get("include_details") === "on",
        signature: String(fd.get("signature") || "").trim(),
        selected_only: onlySel && selectedRow ? [mrState.group, selectedRow.id] : null,
      };
      try {
        const res = await api("/api/morning-report/html", { method: "POST", body: payload });
        const htmlDoc = typeof res === "string" ? res : (res?.html || "");
        const blob = new Blob([htmlDoc], { type: "text/html;charset=utf-8" });
        const url = URL.createObjectURL(blob);
        window.open(url, "_blank");
        closeModal();
        toast("تم تجهيز التقرير الصباحي — اضغط طباعة / حفظ كـ PDF.", "success");
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  // ---------------------------------------------------------------- 4. Electronic Distribution
  const distFilter = { status: "all", kind: "", text: "" };

  async function openDistributionTimelineModal(kind, recordId, targetType, targetId, titleLabel) {
    const data = await api(`/api/distribution/timeline?kind=${encodeURIComponent(kind)}&record_id=${recordId}&target_type=${encodeURIComponent(targetType)}&target_id=${targetId}`);
    const events = data.events || [];
    openModal(`السجل الزمني للتوزيع — ${titleLabel}`, `
      <div class="table-wrap">
        <table>
          <thead><tr><th>الوقت</th><th>الحدث</th><th>المستخدم</th><th>ملاحظات</th></tr></thead>
          <tbody>
            ${events.length ? events.map((ev) => `
              <tr>
                <td>${esc(ev.at || ev.timestamp || "—")}</td>
                <td><span class="badge badge-info">${esc(ev.label || ev.event || ev.action || "—")}</span></td>
                <td>${esc(ev.username || ev.user || ev.by || "—")}</td>
                <td style="font-size:12px">${esc(ev.note || ev.details || ev.attachment || "—")}</td>
              </tr>
            `).join("") : `<tr><td colspan="4" class="empty-cell">لا توجد أحداث مسجلة بعد.</td></tr>`}
          </tbody>
        </table>
      </div>
    `);
  }

  async function openFixedTargetsModal() {
    const [cur, lks] = await Promise.all([
      api("/api/distribution/fixed-targets"),
      loadRecordLookups(),
    ]);
    const selB = new Set(cur.branch || []);
    const selP = new Set(cur.person || []);
    const selPos = new Set(cur.position || []);

    openModal("إدارة التوزيعات الثابتة (تُضاف تلقائياً للسجلات الجديدة)", `
      <form id="fixed-targets-form" class="form-stack">
        <div>
          <div class="muted" style="font-size:12px;margin-bottom:4px">الأفرع الثابتة:</div>
          <div class="chip-list">
            ${lks.branches.map((b) => `<label class="chip-check"><input type="checkbox" name="branch" value="${b.id}" ${selB.has(b.id) ? "checked" : ""} /> ${esc(b.name)}</label>`).join("") || `<span class="muted">لا توجد أفرع</span>`}
          </div>
        </div>
        <div>
          <div class="muted" style="font-size:12px;margin-bottom:4px">الأشخاص الثابتون:</div>
          <div class="chip-list">
            ${lks.persons.map((p) => `<label class="chip-check"><input type="checkbox" name="person" value="${p.id}" ${selP.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا يوجد أشخاص</span>`}
          </div>
        </div>
        <div>
          <div class="muted" style="font-size:12px;margin-bottom:4px">الأعمال الإضافية الثابتة:</div>
          <div class="chip-list">
            ${lks.positions.map((p) => `<label class="chip-check"><input type="checkbox" name="position" value="${p.id}" ${selPos.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا توجد أعمال إضافية</span>`}
          </div>
        </div>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-ft-cancel" class="btn btn-ghost">إلغاء</button>
          <button type="submit" class="btn btn-primary">حفظ التوزيعات الثابتة</button>
        </div>
      </form>
    `);
    $("#btn-ft-cancel", modal).addEventListener("click", closeModal);
    $("#fixed-targets-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      try {
        await api("/api/distribution/fixed-targets", {
          method: "PUT",
          body: {
            branch: fd.getAll("branch").map(Number).filter(Boolean),
            person: fd.getAll("person").map(Number).filter(Boolean),
            position: fd.getAll("position").map(Number).filter(Boolean),
          },
        });
        toast("تم حفظ التوزيعات الثابتة بنجاح.", "success");
        closeModal();
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  async function renderDistribution(root, opts = {}) {
    const embedded = Boolean(opts.embedded);
    if (embedded && opts.initialStatus && !opts._inited) {
      distFilter.status = opts.initialStatus;
      opts = { ...opts, _inited: true };
    }
    const p = new URLSearchParams();
    p.set("status", distFilter.status || "all");
    if (distFilter.kind) p.set("kind", distFilter.kind);
    if (distFilter.text) p.set("text", distFilter.text);

    // Also fetch all-status summary counts for clickable stat cards
    const pAll = new URLSearchParams();
    pAll.set("status", "all");
    if (distFilter.kind) pAll.set("kind", distFilter.kind);
    if (distFilter.text) pAll.set("text", distFilter.text);

    const [data, allData] = await Promise.all([
      api(`/api/distribution?${p.toString()}`),
      distFilter.status && distFilter.status !== "all" ? api(`/api/distribution?${pAll.toString()}`) : Promise.resolve(null),
    ]);
    const viewAs = data.view_as || state.boot?.view_as || null;
    const isViewAs = Boolean(viewAs);
    const rows = data.rows || [];
    const allRows = allData ? (allData.rows || []) : rows;
    const totalCnt = allRows.length;
    const pendingCnt = allRows.filter((x) => !x.confirmed_at).length;
    const confirmedCnt = allRows.filter((x) => Boolean(x.confirmed_at)).length;

    // Group rows by record (kind:record_id)
    const groupsMap = new Map();
    rows.forEach((r) => {
      const gk = `${r.kind}:${r.record_id}`;
      if (!groupsMap.has(gk)) {
        groupsMap.set(gk, {
          key: gk,
          kind: r.kind,
          record_id: r.record_id,
          number: r.number || "",
          title: r.title || "",
          items: [],
        });
      }
      groupsMap.get(gk).items.push(r);
    });
    const groups = Array.from(groupsMap.values());
    if (!distFilter.viewMode) distFilter.viewMode = "cards";

    root.innerHTML = `
      ${!embedded ? renderViewAsBannerHtml(viewAs) : ""}
      <div class="page-header">
        ${embedded
          ? `<h3 style="margin:0">📬 التوزيعات الإلكترونية <span class="badge badge-info">${rows.length}</span></h3>`
          : `<h2>التوزيع الإلكتروني <span class="badge badge-info">${rows.length}</span></h2>`}
        <div class="actions-row" style="flex-wrap:wrap">
          <div class="seen-bar" role="group" aria-label="طريقة العرض">
            <button type="button" class="seen-seg dist-mode-btn ${distFilter.viewMode === "cards" ? "active" : ""}" data-mode="cards">🗂 بطاقات مجمّعة</button>
            <button type="button" class="seen-seg dist-mode-btn ${distFilter.viewMode === "table" ? "active" : ""}" data-mode="table">📋 جدول</button>
          </div>
          ${!embedded && can("manage_lists") ? `<button id="btn-fixed-targets" class="btn btn-secondary btn-sm">⚙️ التوزيعات الثابتة</button>` : ""}
          ${can("export") ? (isViewAs
            ? `<button type="button" class="btn btn-secondary btn-sm" disabled title="معطّل أثناء وضع عرض حساب شخص">📊 تصدير Excel</button>`
            : `<a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/distribution/export-excel?status=${encodeURIComponent(distFilter.status)}`)}">📊 تصدير Excel</a>`) : ""}
        </div>
      </div>

      <div class="dist-stats-3">
        <button type="button" class="dist-stat-big dist-stat-card ${distFilter.status === "all" ? "active" : ""}" style="--ds-c:#1d4ed8" data-status="all">
          <div class="ds-num">${totalCnt}</div>
          <div class="ds-lbl">إجمالي التوزيعات</div>
        </button>
        <button type="button" class="dist-stat-big dist-stat-card ${distFilter.status === "confirmed" ? "active" : ""}" style="--ds-c:#15803d" data-status="confirmed">
          <div class="ds-num">${confirmedCnt}</div>
          <div class="ds-lbl">تم الاطلاع</div>
        </button>
        <button type="button" class="dist-stat-big dist-stat-card ${distFilter.status === "pending" ? "active" : ""}" style="--ds-c:#dc2626" data-status="pending">
          <div class="ds-num">${pendingCnt}</div>
          <div class="ds-lbl">متأخر (لم يتم الاطلاع)</div>
        </button>
      </div>

      <form id="dist-filter-form" class="filter-bar">
        <input type="search" name="text" value="${esc(distFilter.text)}" placeholder="بحث بالرقم أو العنوان أو المستلم..." />
        <select name="status">
          <option value="all" ${distFilter.status === "all" ? "selected" : ""}>كل الحالات</option>
          <option value="pending" ${distFilter.status === "pending" ? "selected" : ""}>بانتظار التأكيد فقط</option>
          <option value="confirmed" ${distFilter.status === "confirmed" ? "selected" : ""}>تم الاطلاع فقط</option>
        </select>
        <select name="kind">
          <option value="">المكاتبات والإشارات</option>
          <option value="correspondence" ${distFilter.kind === "correspondence" ? "selected" : ""}>المكاتبات فقط</option>
          <option value="signal" ${distFilter.kind === "signal" ? "selected" : ""}>الإشارات فقط</option>
        </select>
        <button type="submit" class="btn btn-primary btn-sm">تصفية</button>
        <button type="button" id="btn-dist-reset" class="btn btn-secondary btn-sm">مسح الفلاتر</button>
      </form>

      ${distFilter.viewMode === "cards" ? `
        <div class="muted" style="font-size:12.5px;font-weight:700;margin:4px 0 8px">${groups.length} سجل معروض — تبدأ متابعة كل مستلم من وقت إضافته ولا مهلة للتأكيد</div>
        ${groups.length ? groups.map((g, gIdx) => {
          const doneC = g.items.filter((x) => x.confirmed_at).length;
          const pendC = g.items.length - doneC;
          const allDone = pendC === 0;
          const kindBg = g.kind === "signal" ? "#ccfbf1" : "#dbeafe";
          const kindFg = g.kind === "signal" ? "#0f766e" : "#1d4ed8";
          const distDt = g.items[0]?.distributed_at ? String(g.items[0].distributed_at).slice(0, 10) : "";
          return `
            <div class="dist-row-card" style="--dr-c:${allDone ? "#15803d" : "#dc2626"}">
              <div class="dist-row-head">
                <div class="dist-row-main">
                  <span class="fu-pill" style="background:${kindBg};color:${kindFg}">${g.kind === "signal" ? "📡 إشارة" : "📨 مكاتبة"}</span>
                  <strong style="font-size:14px">${esc(g.number)} — ${esc(g.title)}</strong>
                  ${distDt ? `<span class="muted" style="font-size:12px">تاريخ التوزيع: ${esc(distDt)}</span>` : ""}
                </div>
                <div class="actions-row">
                  <span class="fu-pill" style="background:#e0e7ff;color:#3730a3">👥 ${g.items.length} مستلم</span>
                  ${allDone
                    ? `<span class="fu-pill" style="background:#15803d;color:#fff">✔ تم تأكيد الاطلاع</span>`
                    : `<span class="fu-pill" style="background:#dc2626;color:#fff">⏳ بانتظار التأكيد (${pendC})</span>`}
                  <button type="button" class="btn btn-sm btn-secondary dist-open-rec" data-kind="${esc(g.kind)}" data-rid="${g.record_id}">تفاصيل</button>
                  <button type="button" class="btn btn-sm btn-primary dist-toggle-group" data-gidx="${gIdx}">▾ المستلمون</button>
                </div>
              </div>
              <div class="dist-row-body hidden" id="dist-grp-${gIdx}">
                <div class="table-wrap">
                  <table>
                    <thead><tr><th>المستلم</th><th>الحالة</th><th>مدة الانتظار</th><th>تأكيد الاطلاع</th><th>الحساب المؤكد</th><th>إجراءات</th></tr></thead>
                    <tbody>
                      ${g.items.map((r) => {
                        const confDate = r.confirmed_at ? String(r.confirmed_at).slice(0, 10) : "—";
                        const waitTxt = r.confirmed_at ? "—" : (r.waiting_text || (typeof r.waiting_for === "number" && r.waiting_for > 0
                          ? (r.waiting_for >= 86400 ? `${Math.floor(r.waiting_for / 86400)} يوم` : r.waiting_for >= 3600 ? `${Math.floor(r.waiting_for / 3600)} ساعة` : `${Math.max(1, Math.floor(r.waiting_for / 60))} دقيقة`)
                          : (typeof r.waiting_for === "string" && r.waiting_for ? r.waiting_for : "لحظات")));
                        return `
                        <tr>
                          <td><strong>${esc(r.target_name || "—")}</strong></td>
                          <td><span class="badge ${r.confirmed_at ? "badge-success" : "badge-danger"}">${r.confirmed_at ? "✔ تم الاطلاع" : "⏳ بانتظار التأكيد"}</span></td>
                          <td>${esc(waitTxt)}</td>
                          <td>${esc(confDate)}</td>
                          <td>${esc(r.confirmed_by || "—")}</td>
                          <td>
                            <div class="actions-row">
                              <button class="btn btn-sm btn-ghost dist-timeline-btn"
                                data-kind="${esc(r.kind)}" data-rid="${r.record_id}"
                                data-tt="${esc(r.target_type)}" data-tid="${r.target_id}"
                                data-label="${esc(r.target_name || r.number || "")}">🕒 السجل الزمني</button>
                              ${!r.confirmed_at && !isViewAs && r.can_confirm ? `
                                <button class="btn btn-sm btn-success confirm-dist-btn"
                                  data-kind="${esc(r.kind)}" data-rid="${r.record_id}"
                                  data-tt="${esc(r.target_type)}" data-tid="${r.target_id}">✔ تأكيد الاطلاع</button>
                              ` : ""}
                            </div>
                          </td>
                        </tr>
                      `;
                      }).join("")}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>
          `;
        }).join("") : `<div class="card"><div class="empty-cell">لا توجد توزيعات حالياً.</div></div>`}
      ` : `
        <div class="table-wrap">
          <table>
            <thead><tr><th>النوع</th><th>الرقم</th><th>العنوان</th><th>الجهة المستلمة</th><th>الحالة</th><th>مدة الانتظار</th><th>تأكيد الاطلاع</th><th>الحساب المؤكد</th><th>إجراءات</th></tr></thead>
            <tbody>
              ${rows.length ? rows.map((r) => {
                const confDate = r.confirmed_at ? String(r.confirmed_at).slice(0, 10) : "—";
                const waitTxt = r.confirmed_at ? "—" : (r.waiting_text || (typeof r.waiting_for === "number" && r.waiting_for > 0
                  ? (r.waiting_for >= 86400 ? `${Math.floor(r.waiting_for / 86400)} يوم` : r.waiting_for >= 3600 ? `${Math.floor(r.waiting_for / 3600)} ساعة` : `${Math.max(1, Math.floor(r.waiting_for / 60))} دقيقة`)
                  : (typeof r.waiting_for === "string" && r.waiting_for ? r.waiting_for : "لحظات")));
                return `
                <tr>
                  <td>${esc(r.kind === "signal" ? "إشارة" : "مكاتبة")}</td>
                  <td><strong>${esc(r.number || "")}</strong></td>
                  <td>${esc(r.title || "")}</td>
                  <td>${esc(r.target_name || "—")}</td>
                  <td><span class="badge ${r.confirmed_at ? "badge-success" : "badge-warning"}">${r.confirmed_at ? "تم الاطلاع" : "بانتظار التأكيد"}</span></td>
                  <td>${esc(waitTxt)}</td>
                  <td>${esc(confDate)}</td>
                  <td>${esc(r.confirmed_by || "—")}</td>
                  <td>
                    <div class="actions-row">
                      <button class="btn btn-sm btn-secondary dist-open-rec" data-kind="${esc(r.kind)}" data-rid="${r.record_id}">تفاصيل</button>
                      <button class="btn btn-sm btn-ghost dist-timeline-btn"
                        data-kind="${esc(r.kind)}" data-rid="${r.record_id}"
                        data-tt="${esc(r.target_type)}" data-tid="${r.target_id}"
                        data-label="${esc(r.target_name || r.number || "")}">🕒 السجل الزمني</button>
                      ${!r.confirmed_at && r.can_confirm ? `
                        <button class="btn btn-sm btn-primary confirm-dist-btn"
                          data-kind="${esc(r.kind)}" data-rid="${r.record_id}"
                          data-tt="${esc(r.target_type)}" data-tid="${r.target_id}">✔ تأكيد الاطلاع</button>
                      ` : ""}
                    </div>
                  </td>
                </tr>
              `;
              }).join("") : `<tr><td colspan="9" class="empty-cell">لا توجد توزيعات حالياً.</td></tr>`}
            </tbody>
          </table>
        </div>
      `}
    `;

    wireExitViewAs(root);
    $$(".dist-mode-btn", root).forEach((b) => b.addEventListener("click", () => {
      distFilter.viewMode = b.dataset.mode;
      renderDistribution(root, opts);
    }));
    $$(".dist-stat-card", root).forEach((c) => c.addEventListener("click", () => {
      distFilter.status = c.dataset.status || "all";
      renderDistribution(root, opts);
    }));
    $$(".dist-toggle-group", root).forEach((b) => b.addEventListener("click", () => {
      const body = $(`#dist-grp-${b.dataset.gidx}`, root);
      if (!body) return;
      const hidden = body.classList.toggle("hidden");
      b.textContent = (hidden ? "▸ " : "▾ ") + b.textContent.slice(2);
    }));

    const ftBtn = $("#btn-fixed-targets", root);
    if (ftBtn) ftBtn.addEventListener("click", openFixedTargetsModal);

    $("#dist-filter-form", root).addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      distFilter.text = String(fd.get("text") || "").trim();
      distFilter.status = String(fd.get("status") || "all");
      distFilter.kind = String(fd.get("kind") || "");
      renderDistribution(root, opts);
    });
    $("#btn-dist-reset", root).addEventListener("click", () => {
      Object.assign(distFilter, { status: embedded ? "pending" : "all", kind: "", text: "" });
      renderDistribution(root, opts);
    });
    $$(".dist-open-rec", root).forEach((b) => b.addEventListener("click", () => openRecordDetails(b.dataset.kind, Number(b.dataset.rid), () => renderDistribution(root, opts))));
    $$(".dist-timeline-btn", root).forEach((b) => b.addEventListener("click", () => openDistributionTimelineModal(b.dataset.kind, Number(b.dataset.rid), b.dataset.tt, Number(b.dataset.tid), b.dataset.label)));
    $$(".confirm-dist-btn", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api("/api/distribution/confirm", {
          method: "POST",
          body: {
            kind: b.dataset.kind,
            record_id: Number(b.dataset.rid),
            target_type: b.dataset.tt,
            target_id: Number(b.dataset.tid),
          },
        });
        toast("تم تأكيد الاطلاع بنجاح.", "success");
        renderDistribution(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
  }

  // ---------------------------------------------------------------- 5. Visits (Desktop VisitsPage Parity)
  const visitFilter = { seg: "all", showFilters: false, text: "", company_id: "", visit_type_id: "", responsible_id: "", branch_id: "", department_id: "", scope: "", report: "", date_from: "", date_to: "" };

  async function renderVisits(root) {
    const p = new URLSearchParams();
    if (visitFilter.text) p.set("text", visitFilter.text);
    if (visitFilter.company_id) p.set("company_id", visitFilter.company_id);
    if (visitFilter.visit_type_id) p.set("visit_type_id", visitFilter.visit_type_id);
    if (visitFilter.responsible_id) p.set("responsible_id", visitFilter.responsible_id);
    if (visitFilter.branch_id) p.set("branch_id", visitFilter.branch_id);
    if (visitFilter.department_id) p.set("department_id", visitFilter.department_id);
    if (visitFilter.scope) p.set("scope", visitFilter.scope);
    if (visitFilter.report) p.set("report", visitFilter.report);
    if (visitFilter.date_from) p.set("date_from", visitFilter.date_from);
    if (visitFilter.date_to) p.set("date_to", visitFilter.date_to);

    const [data, companies, types, lks] = await Promise.all([
      api(`/api/visits?${p.toString()}`),
      api("/api/lookups/company?active_only=true"),
      api("/api/lookups/visit_type?active_only=true"),
      loadRecordLookups(),
    ]);
    const allRows = data.rows || [];
    const matchSeg = (v, s) => {
      const k = v.state?.key || "";
      if (s === "upcoming") return k === "upcoming";
      if (s === "ongoing") return k === "ongoing" || k === "today";
      if (s === "needs_report") return k === "needs_report";
      if (s === "completed") return k === "completed";
      if (s === "followup") return k === "needs_report" || k === "ongoing" || k === "today";
      return true;
    };
    const seg = visitFilter.seg || "all";
    const rows = allRows.filter((v) => matchSeg(v, seg));
    const cnt = (s) => allRows.filter((v) => matchSeg(v, s)).length;

    const VSEGS = [
      ["all", `📋 الكل (${allRows.length})`],
      ["upcoming", `📅 قادمة (${cnt("upcoming")})`],
      ["ongoing", `🛠 جارية (${cnt("ongoing")})`],
      ["needs_report", `⚠ تحتاج تقريراً (${cnt("needs_report")})`],
      ["completed", `✅ مكتملة (${cnt("completed")})`],
      ["followup", `🔔 تحتاج متابعة (${cnt("followup")})`],
    ];

    root.innerHTML = `
      <div class="dash-header">
        <div>
          <h2 style="margin:0">الزيارات <span class="badge badge-neutral">${rows.length}</span></h2>
          <div class="dash-sub">متابعة الزيارات القادمة والجارية وتقارير النجاح المرتبطة بها</div>
        </div>
        <div class="actions-row" style="flex-wrap:wrap">
          <button type="button" id="btn-visit-filters" class="btn btn-secondary btn-sm">🔎 فلاتر</button>
          <button type="button" id="btn-visit-refresh" class="btn btn-secondary btn-sm">تحديث</button>
          ${(can("visits_manage") || can("create")) ? `<button id="btn-add-visit" class="btn btn-success btn-sm">➕ زيارة جديدة</button>` : ""}
        </div>
      </div>

      <div class="dash-seg-bar" role="tablist">
        ${VSEGS.map(([k, lbl]) => `<button type="button" class="dash-seg-btn visit-seg-btn ${seg === k ? "active" : ""}" data-seg="${k}">${lbl}</button>`).join("")}
      </div>

      <form id="visit-filter-form" class="adv-filters ${visitFilter.showFilters ? "" : "hidden"}">
        <label class="field"><span>بحث</span><input type="search" name="text" value="${esc(visitFilter.text)}" placeholder="الشركة أو الموضوع..." /></label>
        <label class="field"><span>الشركة</span>
          <select name="company_id">
            <option value="">كل الشركات</option>
            ${(companies.rows || []).map((c) => `<option value="${c.id}" ${String(visitFilter.company_id) === String(c.id) ? "selected" : ""}>${esc(c.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>نوع الزيارة</span>
          <select name="visit_type_id">
            <option value="">كل الأنواع</option>
            ${(types.rows || []).map((t) => `<option value="${t.id}" ${String(visitFilter.visit_type_id) === String(t.id) ? "selected" : ""}>${esc(t.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>الشخص (المسؤول/هدف)</span>
          <select name="responsible_id">
            <option value="">الكل</option>
            ${lks.persons.map((p) => `<option value="${p.id}" ${String(visitFilter.responsible_id) === String(p.id) ? "selected" : ""}>${esc(p.label || p.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>الفرع</span>
          <select name="branch_id">
            <option value="">كل الأفرع</option>
            ${lks.branches.map((b) => `<option value="${b.id}" ${String(visitFilter.branch_id) === String(b.id) ? "selected" : ""}>${esc(b.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>القسم</span>
          <select name="department_id">
            <option value="">كل الأقسام</option>
            ${lks.departments.map((d) => `<option value="${d.id}" ${String(visitFilter.department_id) === String(d.id) ? "selected" : ""}>${esc(d.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>النطاق</span>
          <select name="scope">
            <option value="">الكل</option>
            <option value="general" ${visitFilter.scope === "general" ? "selected" : ""}>زيارة عامة</option>
            <option value="specific" ${visitFilter.scope === "specific" ? "selected" : ""}>محددة لجهات</option>
          </select>
        </label>
        <label class="field"><span>حالة التقرير</span>
          <select name="report">
            <option value="">الكل</option>
            <option value="without" ${visitFilter.report === "without" ? "selected" : ""}>بدون تقرير نجاح</option>
            <option value="with" ${visitFilter.report === "with" ? "selected" : ""}>لها تقرير نجاح</option>
          </select>
        </label>
        <label class="field"><span>من تاريخ</span><input type="date" name="date_from" value="${esc(visitFilter.date_from)}" /></label>
        <label class="field"><span>إلى تاريخ</span><input type="date" name="date_to" value="${esc(visitFilter.date_to)}" /></label>
        <div class="actions-row" style="align-self:end">
          <button type="submit" class="btn btn-primary btn-sm">تصفية</button>
          <button type="button" id="btn-visit-reset" class="btn btn-ghost btn-sm">مسح الفلاتر</button>
        </div>
      </form>

      <div class="muted" style="font-size:12.5px;font-weight:700;margin:4px 0 8px">${rows.length} زيارة</div>
      <div>
        ${rows.length ? rows.map((v) => {
          const stKey = v.state?.key || "";
          const accent = stKey === "completed" ? "#15803d" : stKey === "needs_report" ? "#dc2626" : stKey === "ongoing" ? "#d97706" : "#1d4ed8";
          const pillBg = stKey === "completed" ? "#15803d" : stKey === "needs_report" ? "#dc2626" : stKey === "ongoing" ? "#d97706" : "#1d4ed8";
          const recs = v.records || [];
          return `
            <div class="visit-desk-card" style="--vc-c:${accent}">
              <div class="fu-card-head">
                <div class="fu-card-head-main">
                  <span style="font-size:15px;font-weight:800;color:#0f172a">🏢 ${esc(v.company || v.company_name || "—")}</span>
                  <span class="fu-pill" style="background:${pillBg};color:#fff">${esc(v.state?.label || "")}</span>
                </div>
                <span class="muted" style="font-size:12px">📅 ${esc(v.start_date)}${v.end_date && v.end_date !== v.start_date ? ` ← ${esc(v.end_date)}` : ""}</span>
              </div>
              ${v.subject ? `<div style="font-size:13px;color:#0f172a"><strong>الموضوع:</strong> ${esc(v.subject)}</div>` : ""}
              <div class="fu-card-meta">
                <span><strong>التوصيف:</strong> ${esc(v.visit_type || v.visit_type_name || "—")}</span>
                ${(v.responsible || v.responsible_name) ? `<span><strong>المسؤول:</strong> ${esc(v.responsible || v.responsible_name)}</span>` : ""}
                <span><strong>تقرير النجاح:</strong> ${v.has_success_report ? "✔ تم تسجيله" : "لم يُسجَّل"}</span>
                <span><strong>مسؤول التقرير:</strong> ${esc(v.report_owner_text || v.report_owner_name || "غير محدد")}</span>
              </div>
              <div class="visit-inner-box">
                <div style="font-weight:700;color:#14284b;margin-bottom:2px">المكاتبات والإشارات المرتبطة (${recs.length})</div>
                ${recs.length
                  ? recs.slice(0, 3).map((r) => `<div style="font-size:12px">• ${esc(r.kind_label || "")} رقم <strong>${esc(r.number || "")}</strong>: ${esc(r.title || "")}</div>`).join("")
                  : `<div class="muted" style="font-size:12px">لا توجد سجلات مرتبطة بهذه الزيارة بعد.</div>`}
              </div>
              <div class="actions-row" style="justify-content:flex-end">
                <button class="btn btn-sm btn-secondary view-visit-btn" data-id="${v.id}">🔗 تفاصيل / ربط مكاتبة</button>
                ${(can("visits_manage") || can("edit")) ? `<button class="btn btn-sm btn-secondary edit-visit-btn" data-id="${v.id}">✏️ تعديل</button>` : ""}
                ${can("delete") ? `<button class="btn btn-sm btn-danger del-visit-btn" data-id="${v.id}">🗑 حذف</button>` : ""}
              </div>
            </div>
          `;
        }).join("") : `<div class="card empty-cell">لا توجد زيارات مسجلة.</div>`}
      </div>
    `;

    $$(".visit-seg-btn", root).forEach((b) => b.addEventListener("click", () => {
      visitFilter.seg = b.dataset.seg;
      renderVisits(root);
    }));
    $("#btn-visit-filters", root).addEventListener("click", () => {
      visitFilter.showFilters = !visitFilter.showFilters;
      $("#visit-filter-form", root).classList.toggle("hidden", !visitFilter.showFilters);
    });
    $("#btn-visit-refresh", root).addEventListener("click", () => renderVisits(root));

    $("#visit-filter-form", root).addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      visitFilter.text = String(fd.get("text") || "").trim();
      visitFilter.company_id = String(fd.get("company_id") || "");
      visitFilter.visit_type_id = String(fd.get("visit_type_id") || "");
      visitFilter.responsible_id = String(fd.get("responsible_id") || "");
      visitFilter.branch_id = String(fd.get("branch_id") || "");
      visitFilter.department_id = String(fd.get("department_id") || "");
      visitFilter.scope = String(fd.get("scope") || "");
      visitFilter.report = String(fd.get("report") || "");
      visitFilter.date_from = String(fd.get("date_from") || "");
      visitFilter.date_to = String(fd.get("date_to") || "");
      renderVisits(root);
    });
    $("#btn-visit-reset", root).addEventListener("click", () => {
      Object.assign(visitFilter, { seg: "all", text: "", company_id: "", visit_type_id: "", responsible_id: "", branch_id: "", department_id: "", scope: "", report: "", date_from: "", date_to: "" });
      renderVisits(root);
    });
    const addBtn = $("#btn-add-visit", root);
    if (addBtn) addBtn.addEventListener("click", () => openVisitForm(null, () => renderVisits(root)));
    $$(".view-visit-btn", root).forEach((b) => b.addEventListener("click", () => openVisitDetails(Number(b.dataset.id), () => renderVisits(root))));
    $$(".edit-visit-btn", root).forEach((b) => b.addEventListener("click", () => openVisitForm(Number(b.dataset.id), () => renderVisits(root))));
    $$(".del-visit-btn", root).forEach((b) => b.addEventListener("click", async () => {
      if (!(await confirmAction("حذف هذه الزيارة؟"))) return;
      try {
        await api(`/api/visits/${b.dataset.id}`, { method: "DELETE" });
        toast("تم حذف الزيارة.", "success");
        renderVisits(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
  }

  async function openVisitDetails(vid, onRefresh) {
    const v = await api(`/api/visits/${vid}`);
    const canEdit = can("visits_manage") || can("edit");
    const reloadThis = () => openVisitDetails(vid, onRefresh);
    const allRecs = v.records || [];
    const reportsList = allRecs.filter((r) => (r.roles || []).includes("success_report"));
    const relatedList = allRecs.filter((r) => (r.roles || []).includes("related"));

    openModal(`تفاصيل الزيارة — ${v.company || v.company_name || `#${vid}`}`, `
      <div class="form-stack">
        <div class="form-grid">
          <div><span class="muted">الشركة:</span> <strong>${esc(v.company || v.company_name || "—")}</strong></div>
          <div><span class="muted">نوع الزيارة:</span> <strong>${esc(v.visit_type || v.visit_type_name || "—")}</strong></div>
          <div><span class="muted">الموضوع:</span> <strong>${esc(v.subject || "—")}</strong></div>
          <div><span class="muted">من:</span> <strong>${esc(v.start_date)}</strong></div>
          <div><span class="muted">إلى:</span> <strong>${esc(v.end_date)}</strong></div>
          <div><span class="muted">المسؤول:</span> <strong>${esc(v.responsible || v.responsible_name || "—")}</strong></div>
          <div><span class="muted">مسؤول التقرير:</span> <strong>${esc(v.report_owner_text || v.report_owner_name || "—")}</strong></div>
          <div><span class="muted">الحالة:</span> <span class="badge ${v.state?.key === "completed" ? "badge-success" : v.state?.key === "needs_report" ? "badge-danger" : "badge-info"}">${esc(v.state?.label || "—")}</span></div>
        </div>
        ${v.notes ? `<div><span class="muted">ملاحظات:</span><div>${esc(v.notes)}</div></div>` : ""}

        <div class="actions-row">
          ${canEdit ? `<button id="btn-vd-edit" class="btn btn-secondary btn-sm">✏️ تعديل الزيارة</button>` : ""}
        </div>

        <div class="detail-section">
          <h4>تقرير نجاح الزيارة (${reportsList.length})</h4>
          <div class="form-stack">
            ${reportsList.length ? reportsList.map((rl) => `
              <div class="att-item">
                <button type="button" class="btn btn-ghost btn-sm visit-jump-rec" data-kind="${esc(rl.kind || "correspondence")}" data-id="${rl.record_id}">
                  📄 <strong>${esc(rl.number || `#${rl.record_id}`)}</strong> — ${esc(rl.title || "")}
                </button>
                ${canEdit ? `<button type="button" class="btn btn-sm btn-danger-outline visit-unlink-btn" data-kind="${esc(rl.kind || "correspondence")}" data-id="${rl.record_id}" data-role="success_report">فك الربط</button>` : ""}
              </div>
            `).join("") : `<div class="muted" style="font-size:12px">لم يُربط تقرير نجاح بعد.</div>`}
            ${canEdit ? `
              <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
                <select id="vlink-kind-rep" class="select-sm"><option value="correspondence">مكاتبة</option><option value="signal">إشارة</option></select>
                <input id="vlink-q-rep" type="search" placeholder="ابحث برقم أو عنوان تقرير النجاح (صادر)..." style="flex:1;min-width:160px" />
                <button type="button" id="btn-vlink-search-rep" class="btn btn-sm btn-primary">بحث وربط تقرير</button>
              </div>
              <div id="vlink-res-rep" class="form-stack"></div>
            ` : ""}
          </div>
        </div>

        <div class="detail-section">
          <h4>المكاتبات والإشارات المرتبطة بالزيارة (${relatedList.length})</h4>
          <div class="form-stack">
            ${relatedList.length ? relatedList.map((rl) => `
              <div class="att-item">
                <button type="button" class="btn btn-ghost btn-sm visit-jump-rec" data-kind="${esc(rl.kind || "correspondence")}" data-id="${rl.record_id}">
                  🔗 <strong>${esc(rl.number || `#${rl.record_id}`)}</strong> — ${esc(rl.title || "")}
                </button>
                ${canEdit ? `<button type="button" class="btn btn-sm btn-danger-outline visit-unlink-btn" data-kind="${esc(rl.kind || "correspondence")}" data-id="${rl.record_id}" data-role="related">فك الربط</button>` : ""}
              </div>
            `).join("") : `<div class="muted" style="font-size:12px">لا توجد سجلات مرتبطة.</div>`}
            ${canEdit ? `
              <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
                <select id="vlink-kind-rel" class="select-sm"><option value="correspondence">مكاتبة</option><option value="signal">إشارة</option></select>
                <input id="vlink-q-rel" type="search" placeholder="ابحث برقم أو عنوان سجل لربطه..." style="flex:1;min-width:160px" />
                <button type="button" id="btn-vlink-search-rel" class="btn btn-sm btn-secondary">بحث للربط</button>
              </div>
              <div id="vlink-res-rel" class="form-stack"></div>
            ` : ""}
          </div>
        </div>
      </div>
    `);

    const editBtn = $("#btn-vd-edit", modal);
    if (editBtn) editBtn.addEventListener("click", () => openVisitForm(vid, () => { onRefresh(); reloadThis(); }));

    $$(".visit-jump-rec", modal).forEach((b) => b.addEventListener("click", () => openRecordDetails(b.dataset.kind, Number(b.dataset.id), reloadThis)));
    $$(".visit-unlink-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/visits/${vid}/links?kind=${encodeURIComponent(b.dataset.kind)}&record_id=${b.dataset.id}&role=${encodeURIComponent(b.dataset.role)}`, { method: "DELETE" });
        toast("تم فك الربط.", "success");
        onRefresh();
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));

    const wireVisitLinkSearch = (suffix, role) => {
      const btn = $(`#btn-vlink-search-${suffix}`, modal);
      if (!btn) return;
      btn.addEventListener("click", async () => {
        const k = $(`#vlink-kind-${suffix}`, modal).value;
        const q = $(`#vlink-q-${suffix}`, modal).value.trim();
        if (!q) return;
        const found = await api(`/api/records/${k}?text=${encodeURIComponent(q)}&limit=10`);
        const box = $(`#vlink-res-${suffix}`, modal);
        box.innerHTML = (found.rows || []).length ? found.rows.map((c) => `
          <div class="att-item">
            <span><strong>${esc(c.type)} ${esc(c.number)}</strong> — ${esc(c.title)}</span>
            <button type="button" class="btn btn-sm btn-primary do-vlink" data-id="${c.id}">+ ربط</button>
          </div>
        `).join("") : `<div class="muted" style="font-size:12px">لا توجد نتائج.</div>`;
        $$(".do-vlink", box).forEach((lb) => lb.addEventListener("click", async () => {
          try {
            await api(`/api/visits/${vid}/links`, { method: "POST", body: { kind: k, record_id: Number(lb.dataset.id), role } });
            toast(role === "success_report" ? "تم ربط تقرير نجاح الزيارة." : "تم ربط السجل بالزيارة.", "success");
            onRefresh();
            reloadThis();
          } catch (ex) { toast(ex.message, "error"); }
        }));
      });
    };
    wireVisitLinkSearch("rep", "success_report");
    wireVisitLinkSearch("rel", "related");
  }

  async function openVisitForm(vid, onSaved) {
    const [companies, types, lks, existing] = await Promise.all([
      api("/api/lookups/company?active_only=true"),
      api("/api/lookups/visit_type?active_only=true"),
      loadRecordLookups(),
      vid ? api(`/api/visits/${vid}`) : Promise.resolve(null),
    ]);
    const today = new Date().toISOString().slice(0, 10);
    const v = existing || { start_date: today, end_date: today };
    const tArr = Array.isArray(v.targets) ? v.targets : [];
    const selB = new Set(tArr.filter((x) => x.type === "branch").map((x) => x.id));
    const selD = new Set(tArr.filter((x) => x.type === "department").map((x) => x.id));
    const selP = new Set(tArr.filter((x) => x.type === "person").map((x) => x.id));
    const selPos = new Set(tArr.filter((x) => x.type === "position").map((x) => x.id));
    const curRoType = v.report_owner?.type || v.report_owner_type || "";
    const curRoId = v.report_owner?.id || v.report_owner_id || null;

    openModal(vid ? "تعديل زيارة" : "إضافة زيارة جديدة", `
      <form id="visit-form" class="form-stack">
        <div class="form-grid">
          <label class="field"><span>الشركة</span>
            <select name="company_id" required>
              <option value="">— اختر شركة —</option>
              ${(companies.rows || []).map((c) => `<option value="${c.id}" ${v.company_id === c.id ? "selected" : ""}>${esc(c.name)}</option>`).join("")}
            </select>
          </label>
          <label class="field"><span>نوع الزيارة</span>
            <select name="visit_type_id" required>
              <option value="">— اختر النوع —</option>
              ${(types.rows || []).map((t) => `<option value="${t.id}" ${v.visit_type_id === t.id ? "selected" : ""}>${esc(t.name)}</option>`).join("")}
            </select>
          </label>
          <label class="field"><span>تاريخ البداية</span><input name="start_date" type="date" required value="${esc(v.start_date || today)}" /></label>
          <label class="field"><span>تاريخ النهاية</span><input name="end_date" type="date" required value="${esc(v.end_date || today)}" /></label>
        </div>
        <div class="form-grid">
          <label class="field"><span>موضوع الزيارة / الوصف</span><input name="subject" required value="${esc(v.subject || "")}" placeholder="مثال: صيانة أجهزة الملاحة" /></label>
          <label class="check-field" style="align-self:end;padding-bottom:8px"><input type="checkbox" name="is_general" ${v.is_general ? "checked" : ""} /> زيارة عامة (لكل السفينة)</label>
        </div>
        <div class="form-grid">
          <label class="field"><span>المسؤول</span>
            <select name="responsible_person_id">
              <option value="">— اختياري —</option>
              ${lks.persons.map((p) => `<option value="${p.id}" ${v.responsible_person_id === p.id ? "selected" : ""}>${esc(p.label || p.name)}</option>`).join("")}
            </select>
          </label>
          <label class="field"><span>نوع مسؤول التقرير</span>
            <select name="report_owner_type" id="vf-ro-type">
              <option value="">— غير محدد —</option>
              <option value="person" ${curRoType === "person" ? "selected" : ""}>شخص</option>
              <option value="branch" ${curRoType === "branch" ? "selected" : ""}>فرع</option>
              <option value="department" ${curRoType === "department" ? "selected" : ""}>قسم</option>
              <option value="position" ${curRoType === "position" ? "selected" : ""}>عمل إضافي</option>
            </select>
          </label>
          <label class="field"><span>مسؤول تقرير النجاح</span>
            <select name="report_owner_id" id="vf-ro-id">
              <option value="">— اختر —</option>
            </select>
          </label>
        </div>

        <div class="detail-section">
          <h4>جهات الزيارة (الأفرع / الأقسام / الأشخاص / الأعمال الإضافية)</h4>
          <div class="form-stack">
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأفرع:</div>
              <div class="chip-list">
                ${lks.branches.map((b) => `<label class="chip-check"><input type="checkbox" name="t_branch" value="${b.id}" ${selB.has(b.id) ? "checked" : ""} /> ${esc(b.name)}</label>`).join("") || `<span class="muted">لا توجد أفرع</span>`}
              </div>
            </div>
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأقسام:</div>
              <div class="chip-list">
                ${lks.departments.map((d) => `<label class="chip-check"><input type="checkbox" name="t_department" value="${d.id}" ${selD.has(d.id) ? "checked" : ""} /> ${esc(d.name)}</label>`).join("") || `<span class="muted">لا توجد أقسام</span>`}
              </div>
            </div>
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأشخاص:</div>
              <div class="chip-list">
                ${lks.persons.map((p) => `<label class="chip-check"><input type="checkbox" name="t_person" value="${p.id}" ${selP.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا يوجد أشخاص</span>`}
              </div>
            </div>
            <div>
              <div class="muted" style="font-size:12px;margin-bottom:4px">الأعمال الإضافية:</div>
              <div class="chip-list">
                ${lks.positions.map((p) => `<label class="chip-check"><input type="checkbox" name="t_position" value="${p.id}" ${selPos.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا توجد أعمال إضافية</span>`}
              </div>
            </div>
          </div>
        </div>

        <label class="field"><span>ملاحظات</span><textarea name="notes">${esc(v.notes || "")}</textarea></label>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-vf-cancel" class="btn btn-ghost">إلغاء</button>
          <button class="btn btn-primary" type="submit">حفظ الزيارة</button>
        </div>
      </form>
    `);

    const roType = $("#vf-ro-type", modal);
    const roId = $("#vf-ro-id", modal);
    const fillOwnerOpts = (preselectId) => {
      const map = { person: lks.persons, branch: lks.branches, department: lks.departments, position: lks.positions };
      const arr = map[roType.value] || [];
      roId.innerHTML = `<option value="">— اختر —</option>` + arr.map((x) => `<option value="${x.id}" ${String(preselectId || "") === String(x.id) ? "selected" : ""}>${esc(x.name)}</option>`).join("");
    };
    fillOwnerOpts(curRoId);
    roType.addEventListener("change", () => fillOwnerOpts(null));
    $("#btn-vf-cancel", modal).addEventListener("click", closeModal);

    $("#visit-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const targets = {
        branch: fd.getAll("t_branch").map(Number).filter(Boolean),
        department: fd.getAll("t_department").map(Number).filter(Boolean),
        person: fd.getAll("t_person").map(Number).filter(Boolean),
        position: fd.getAll("t_position").map(Number).filter(Boolean),
      };
      const rot = String(fd.get("report_owner_type") || "") || null;
      const roid = fd.get("report_owner_id") ? Number(fd.get("report_owner_id")) : null;
      try {
        await api(vid ? `/api/visits/${vid}` : "/api/visits", {
          method: vid ? "PUT" : "POST",
          body: {
            company_id: Number(fd.get("company_id")),
            visit_type_id: Number(fd.get("visit_type_id")),
            subject: String(fd.get("subject") || "").trim(),
            is_general: fd.get("is_general") === "on",
            start_date: fd.get("start_date"),
            end_date: fd.get("end_date"),
            responsible_person_id: fd.get("responsible_person_id") ? Number(fd.get("responsible_person_id")) : null,
            report_owner_type: rot && roid ? rot : null,
            report_owner_id: rot && roid ? roid : null,
            notes: fd.get("notes"),
            targets,
          },
        });
        toast(vid ? "تم تحديث الزيارة." : "تمت إضافة الزيارة.", "success");
        closeModal();
        onSaved();
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  // ---------------------------------------------------------------- 6. Voyages & Crew Reports
  const voyageState = {
    tab: "list", // "list" | "stats"
    text: "", state: "", category_id: "",
    statsPeriod: "all", statsSort: "voyages", statsBranch: "", statsText: "", includeZero: false, includeUpcoming: false,
  };

  async function openCrewReportDialog(voyagesList) {
    const crewRes = await api("/api/lookups/voyage_crew?active_only=true");
    const crew = crewRes.rows || [];
    openModal("تخصيص تقرير الطاقم (PDF / Word)", `
      <form id="crew-rep-form" class="form-stack">
        <div class="form-grid">
          <label class="field"><span>نوع التقرير</span>
            <select name="kind" id="cr-kind">
              <option value="totals">إجماليات الطاقم الكلي</option>
              <option value="person">تقرير فرد محدد</option>
              <option value="voyage">تقرير طلعة محددة</option>
            </select>
          </label>
          <label class="field"><span>الفترة</span>
            <select name="period">
              <option value="all">كل الفترات</option>
              <option value="year">العام الحالي</option>
              <option value="quarter">الربع الحالي</option>
              <option value="month">الشهر الحالي</option>
            </select>
          </label>
        </div>
        <label class="field hidden" id="cr-person-wrap"><span>اختر الفرد</span>
          <select name="person_id">
            <option value="">— اختر —</option>
            ${crew.map((p) => `<option value="${p.id}">${esc(p.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field hidden" id="cr-voyage-wrap"><span>اختر الطلعة</span>
          <select name="voyage_id">
            <option value="">— اختر —</option>
            ${(voyagesList || []).map((v) => `<option value="${v.id}">${esc(v.name)} (${esc((v.start_at || "").slice(0, 10))})</option>`).join("")}
          </select>
        </label>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-cr-cancel" class="btn btn-ghost">إلغاء</button>
          <button type="button" id="btn-cr-word" class="btn btn-secondary">📝 تصدير Word</button>
          <button type="submit" class="btn btn-primary">🖨️ عرض / طباعة PDF</button>
        </div>
      </form>
    `);
    const kindSel = $("#cr-kind", modal);
    const syncVis = () => {
      $("#cr-person-wrap", modal).classList.toggle("hidden", kindSel.value !== "person");
      $("#cr-voyage-wrap", modal).classList.toggle("hidden", kindSel.value !== "voyage");
    };
    kindSel.addEventListener("change", syncVis);
    const buildQ = () => {
      const fd = new FormData($("#crew-rep-form", modal));
      const p = new URLSearchParams();
      p.set("kind", String(fd.get("kind") || "totals"));
      p.set("period", String(fd.get("period") || "all"));
      if (fd.get("kind") === "person" && fd.get("person_id")) p.set("person_id", String(fd.get("person_id")));
      if (fd.get("kind") === "voyage" && fd.get("voyage_id")) p.set("voyage_id", String(fd.get("voyage_id")));
      return p.toString();
    };
    $("#btn-cr-cancel", modal).addEventListener("click", closeModal);
    $("#btn-cr-word", modal).addEventListener("click", () => {
      window.location.href = authedUrl(`/api/crew-report/word?${buildQ()}`);
    });
    $("#crew-rep-form", modal).addEventListener("submit", (e) => {
      e.preventDefault();
      window.open(authedUrl(`/api/crew-report/html?${buildQ()}`), "_blank");
    });
  }

  function renderOdometerGauge(title, value, unit, maxRef, color) {
    const num = Number(value) || 0;
    const pct = Math.max(0.06, Math.min(1, num / Math.max(1, maxRef)));
    const arcLen = 157; // semi-circle radius 50: pi*50 ~ 157
    const dash = (arcLen * pct).toFixed(1);
    return `
      <div class="gauge-card">
        <svg viewBox="0 0 120 70" width="132" height="76" aria-hidden="true">
          <path d="M 10 60 A 50 50 0 0 1 110 60" fill="none" stroke="#e2e8f0" stroke-width="10" stroke-linecap="round" />
          <path d="M 10 60 A 50 50 0 0 1 110 60" fill="none" stroke="${color}" stroke-width="10" stroke-linecap="round"
                stroke-dasharray="${dash} ${arcLen}" />
        </svg>
        <div class="gauge-val">${esc(num)} <span style="font-size:12px;font-weight:600;color:var(--muted)">${esc(unit)}</span></div>
        <div class="gauge-title">${esc(title)}</div>
      </div>
    `;
  }

  async function renderVoyages(root) {
    if (voyageState.tab === "stats") {
      await renderVoyageStats(root);
      return;
    }
    const p = new URLSearchParams();
    if (voyageState.text) p.set("text", voyageState.text);
    if (voyageState.category_id) p.set("category_id", voyageState.category_id);
    if (voyageState.person_id) p.set("person_id", voyageState.person_id);
    if (voyageState.report) p.set("report", voyageState.report);
    if (voyageState.crew) p.set("crew", voyageState.crew);
    if (voyageState.data_state) p.set("data_state", voyageState.data_state);
    if (voyageState.date_from) p.set("date_from", voyageState.date_from);
    if (voyageState.date_to) p.set("date_to", voyageState.date_to);

    const [data, cats, crewRes] = await Promise.all([
      api(`/api/voyages?${p.toString()}`),
      api("/api/lookups/voyage_category?active_only=true"),
      api("/api/lookups/voyage_crew?active_only=true").catch(() => ({ rows: [] })),
    ]);
    const allRows = data.rows || [];
    const curState = voyageState.state || "";
    const rows = curState ? allRows.filter((v) => v.state?.key === curState) : allRows;
    const sum = data.summary || {};
    const cnt = (k) => allRows.filter((v) => v.state?.key === k).length;

    const YSEGS = [
      ["", `📋 الكل (${allRows.length})`],
      ["upcoming", `📅 الطلعات القادمة (${cnt("upcoming")})`],
      ["ongoing", `🛠 الطلعات الجارية (${cnt("ongoing")})`],
      ["completed", `✅ الطلعات المكتملة (${cnt("completed")})`],
      ["needs_completion", `⚠ الطلعات التي تحتاج استكمالاً (${cnt("needs_completion")})`],
    ];

    root.innerHTML = `
      <div class="dash-header">
        <div>
          <h2 style="margin:0">طلعات الإبحار <span class="badge badge-neutral">${sum.count ?? allRows.length} طلعة</span></h2>
          <div class="dash-sub">سجل طلعات الإبحار وساعات البحر والأميال البحرية والطاقم المشارك</div>
        </div>
        <div class="actions-row" style="flex-wrap:wrap">
          <button id="tab-voy-list" class="btn btn-primary btn-sm">⚓ الطلعات</button>
          <button id="tab-voy-stats" class="btn btn-secondary btn-sm">📊 الإحصاءات</button>
          <button type="button" id="btn-voy-filters" class="btn btn-secondary btn-sm">🔎 فلاتر</button>
          <button type="button" id="btn-voy-refresh" class="btn btn-secondary btn-sm">تحديث</button>
          ${(can("voyages_manage") || can("create")) ? `<button id="btn-add-voyage" class="btn btn-success btn-sm">➕ إضافة طلعة</button>` : ""}
          <button id="btn-crew-report-dlg" class="btn btn-secondary btn-sm">📝 تقارير الطاقم</button>
        </div>
      </div>

      <div class="gauge-grid">
        ${renderOdometerGauge("عدد الطلعات", sum.count ?? allRows.length, "طلعة", Math.max(20, (sum.count ?? allRows.length) * 1.25), "#1d4ed8")}
        ${renderOdometerGauge("إجمالي الأميال البحرية", sum.miles ?? 0, "ميل بحري", Math.max(500, (sum.miles ?? 0) * 1.25), "#d97706")}
        ${renderOdometerGauge("إجمالي ساعات الإبحار", sum.hours ?? 0, "ساعة", Math.max(100, (sum.hours ?? 0) * 1.25), "#15803d")}
      </div>

      <div class="dash-seg-bar" role="tablist">
        ${YSEGS.map(([k, lbl]) => `<button type="button" class="dash-seg-btn voy-seg-btn ${curState === k ? "active" : ""}" data-state="${k}">${lbl}</button>`).join("")}
      </div>

      <form id="voy-filter-form" class="adv-filters ${voyageState.showFilters ? "" : "hidden"}">
        <label class="field"><span>بحث نصي</span><input type="search" name="text" value="${esc(voyageState.text || "")}" placeholder="الاسم أو الموضوع أو رقم البند..." /></label>
        <label class="field"><span>البند</span>
          <select name="category_id">
            <option value="">كل البنود</option>
            ${(cats.rows || []).map((c) => `<option value="${c.id}" ${String(voyageState.category_id || "") === String(c.id) ? "selected" : ""}>${esc(c.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>المشارك</span>
          <select name="person_id">
            <option value="">كل الطاقم</option>
            ${(crewRes.rows || []).map((p) => `<option value="${p.id}" ${String(voyageState.person_id || "") === String(p.id) ? "selected" : ""}>${esc(p.label || p.name)}</option>`).join("")}
          </select>
        </label>
        <label class="field"><span>تقرير النجاح</span>
          <select name="report">
            <option value="">الكل</option>
            <option value="with" ${voyageState.report === "with" ? "selected" : ""}>بتقرير نجاح</option>
            <option value="without" ${voyageState.report === "without" ? "selected" : ""}>بلا تقرير نجاح</option>
          </select>
        </label>
        <label class="field"><span>كشف المشاركين</span>
          <select name="crew">
            <option value="">الكل</option>
            <option value="with" ${voyageState.crew === "with" ? "selected" : ""}>بها مشاركون</option>
            <option value="without" ${voyageState.crew === "without" ? "selected" : ""}>بلا مشاركين</option>
          </select>
        </label>
        <label class="field"><span>بيانات الإبحار</span>
          <select name="data_state">
            <option value="">الكل</option>
            <option value="complete" ${voyageState.data_state === "complete" ? "selected" : ""}>مكتملة (ساعات وأميال)</option>
            <option value="missing" ${voyageState.data_state === "missing" ? "selected" : ""}>ناقصة</option>
          </select>
        </label>
        <label class="field"><span>من تاريخ</span><input type="date" name="date_from" value="${esc(voyageState.date_from || "")}" /></label>
        <label class="field"><span>إلى تاريخ</span><input type="date" name="date_to" value="${esc(voyageState.date_to || "")}" /></label>
        <div class="actions-row" style="align-self:end">
          <button type="submit" class="btn btn-primary btn-sm">تصفية</button>
          <button type="button" id="btn-voy-reset" class="btn btn-ghost btn-sm">مسح الفلاتر</button>
        </div>
      </form>

      <div class="voy-list">
        ${rows.length ? rows.map((v) => {
          const stKey = v.state?.key || "";
          const borderCol = stKey === "completed" ? "#15803d" : stKey === "needs_completion" ? "#dc2626" : stKey === "ongoing" ? "#d97706" : "#1d4ed8";
          const stCls = stKey === "completed" ? "badge-success" : stKey === "needs_completion" ? "badge-danger" : stKey === "ongoing" ? "badge-warning" : "badge-info";
          const reqs = v.requirements || {};
          const comp = v.completion || {};
          const doneCnt = comp.done ?? Object.values(reqs).filter(Boolean).length;
          const totalCnt = comp.total ?? 4;
          const hoursTxt = v.sea_hours != null ? `${v.sea_hours} ساعة` : "غير مسجل";
          const milesTxt = v.nautical_miles != null ? `${v.nautical_miles} ميل بحري` : "غير مسجل";
          const membersCnt = Array.isArray(v.members) ? v.members.length : null;
          const recsCnt = Array.isArray(v.records) ? v.records.length : null;
          return `
            <div class="voy-desk-card" style="--vc-c:${borderCol}">
              <div style="display:flex;justify-content:space-between;align-items:flex-start;gap:10px;flex-wrap:wrap">
                <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
                  <span class="badge ${stCls}">${esc(v.state?.label || "—")}</span>
                  <strong style="font-size:15px;color:#14284b">${esc(v.name)}</strong>
                  ${v.category ? `<span class="badge badge-neutral">البند: ${esc(v.category)}${v.item_number ? ` (#${esc(v.item_number)})` : ""}</span>` : ""}
                  <span class="badge ${doneCnt >= totalCnt ? "badge-success" : "badge-warning"}">الاستكمال: ${doneCnt} / ${totalCnt}</span>
                  ${(v.warnings || []).length ? `<span class="badge badge-danger" title="${esc(v.warnings.join(" | "))}">⚠ ${v.warnings.length} تنبيه بيانات</span>` : ""}
                </div>
                <div class="muted" style="font-size:12px">📅 ${esc(v.start_at || "—")} ← ${esc(v.end_at || "—")}</div>
              </div>
              ${v.topic ? `<div style="font-size:13px;color:#334155"><strong>الموضوع:</strong> ${esc(v.topic)}</div>` : ""}
              ${v.notes ? `<div class="muted" style="font-size:12px">📝 ${esc(v.notes)}</div>` : ""}
              <div class="voy-subgrid">
                <div class="voy-subcard">
                  <div class="voy-subcard-title">📄 تقرير النجاح</div>
                  <div class="${reqs.success_report ? "text-success" : "muted"}">${reqs.success_report ? "✅ مربوط بتقرير نجاح صادر" : "⚠ لم يُربط تقرير نجاح بعد"}</div>
                </div>
                <div class="voy-subcard">
                  <div class="voy-subcard-title">📋 كشف الطاقم</div>
                  <div class="${reqs.crew_list ? "text-success" : "muted"}">${reqs.crew_list ? "✅ ملف كشف الطاقم مرفق" : "⚠ لم يُرفق كشف الطاقم بعد"}</div>
                </div>
                <div class="voy-subcard">
                  <div class="voy-subcard-title">⏱ الإبحار الفعلي</div>
                  <div><strong>الساعات:</strong> ${esc(hoursTxt)} &nbsp;|&nbsp; <strong>الأميال:</strong> ${esc(milesTxt)}</div>
                </div>
                <div class="voy-subcard">
                  <div class="voy-subcard-title">📨 المكاتبات والإشارات المرتبطة</div>
                  <div class="muted">${recsCnt !== null ? `${recsCnt} سجل مرتبط` : "عرض وربط المكاتبات والإشارات من التفاصيل"}</div>
                </div>
                <div class="voy-subcard">
                  <div class="voy-subcard-title">👥 الأفراد المشاركون</div>
                  <div class="muted">${membersCnt !== null ? `${membersCnt} مشارك مسجل` : "إدارة الطاقم والمشاركين من التفاصيل"}</div>
                </div>
                <div class="voy-subcard">
                  <div class="voy-subcard-title">📊 حالة المتطلبات</div>
                  <div>${doneCnt >= totalCnt ? `<span class="badge badge-success">✅ مكتملة المتطلبات (${doneCnt}/${totalCnt})</span>` : `<span class="badge badge-warning">⏳ متبقي ${totalCnt - doneCnt} من ${totalCnt}</span>`}</div>
                </div>
              </div>
              <div class="actions-row" style="justify-content:flex-end;margin-top:2px">
                <button class="btn btn-sm btn-primary view-voyage-btn" data-id="${v.id}">🔗 التفاصيل / الطاقم والربط</button>
                ${(can("voyages_manage") || can("edit")) ? `<button class="btn btn-sm btn-secondary edit-voyage-btn" data-id="${v.id}">✏️ تعديل</button>` : ""}
                ${can("delete") ? `<button class="btn btn-sm btn-danger del-voyage-btn" data-id="${v.id}">🗑 حذف</button>` : ""}
              </div>
            </div>
          `;
        }).join("") : `<div class="card empty-cell">لا توجد طلعات مسجلة.</div>`}
      </div>
    `;

    $$(".voy-seg-btn", root).forEach((b) => b.addEventListener("click", () => {
      voyageState.state = b.dataset.state || "";
      renderVoyages(root);
    }));
    $("#btn-voy-filters", root).addEventListener("click", () => {
      voyageState.showFilters = !voyageState.showFilters;
      $("#voy-filter-form", root).classList.toggle("hidden", !voyageState.showFilters);
    });
    $("#btn-voy-refresh", root).addEventListener("click", () => renderVoyages(root));
    $("#tab-voy-stats", root).addEventListener("click", () => { voyageState.tab = "stats"; renderVoyages(root); });
    $("#btn-crew-report-dlg", root).addEventListener("click", () => openCrewReportDialog(rows));
    $("#voy-filter-form", root).addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      voyageState.text = String(fd.get("text") || "").trim();
      voyageState.category_id = String(fd.get("category_id") || "");
      voyageState.person_id = String(fd.get("person_id") || "");
      voyageState.report = String(fd.get("report") || "");
      voyageState.crew = String(fd.get("crew") || "");
      voyageState.data_state = String(fd.get("data_state") || "");
      voyageState.date_from = String(fd.get("date_from") || "");
      voyageState.date_to = String(fd.get("date_to") || "");
      renderVoyages(root);
    });
    $("#btn-voy-reset", root).addEventListener("click", () => {
      Object.assign(voyageState, { text: "", state: "", category_id: "", person_id: "", report: "", crew: "", data_state: "", date_from: "", date_to: "" });
      renderVoyages(root);
    });
    const addBtn = $("#btn-add-voyage", root);
    if (addBtn) addBtn.addEventListener("click", () => openVoyageForm(null, () => renderVoyages(root)));
    $$(".view-voyage-btn", root).forEach((b) => b.addEventListener("click", () => openVoyageDetails(Number(b.dataset.id), () => renderVoyages(root))));
    $$(".edit-voyage-btn", root).forEach((b) => b.addEventListener("click", () => openVoyageForm(Number(b.dataset.id), () => renderVoyages(root))));
    $$(".del-voyage-btn", root).forEach((b) => b.addEventListener("click", async () => {
      if (!(await confirmAction("حذف هذه الطلعة؟"))) return;
      try {
        await api(`/api/voyages/${b.dataset.id}`, { method: "DELETE" });
        toast("تم حذف الطلعة.", "success");
        renderVoyages(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
  }

  async function renderVoyageStats(root) {
    const p = new URLSearchParams();
    p.set("period", voyageState.statsPeriod);
    p.set("sort_by", voyageState.statsSort);
    if (voyageState.statsBranch) p.set("branch_id", voyageState.statsBranch);
    if (voyageState.statsText) p.set("text", voyageState.statsText);
    if (voyageState.includeZero) p.set("include_zero", "true");
    if (voyageState.includeUpcoming) p.set("include_upcoming", "true");

    const [stRes, brRes] = await Promise.all([
      api(`/api/voyages/stats?${p.toString()}`),
      api("/api/lookups/branch?active_only=true"),
    ]);
    const ship = stRes.ship || {};
    const sp = ship.period || ship.lifetime || ship;
    const personsData = stRes.persons || {};
    const personRows = personsData.persons || personsData.rows || [];
    const byCat = ship.by_category || [];

    root.innerHTML = `
      <div class="page-header">
        <h2>إحصاءات طلعات الإبحار والطاقم</h2>
        <div class="actions-row">
          <button id="tab-voy-list" class="btn btn-secondary btn-sm">⚓ الطلعات</button>
          <button id="tab-voy-stats" class="btn btn-primary btn-sm">📊 الإحصاءات</button>
          ${can("export") ? `<a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/voyages/stats/export-excel?${p.toString()}`)}">📊 تصدير Excel للأفراد</a>` : ""}
        </div>
      </div>

      <form id="vstats-filter-form" class="filter-bar">
        <select name="period">
          <option value="all" ${voyageState.statsPeriod === "all" ? "selected" : ""}>كل الفترات</option>
          <option value="year" ${voyageState.statsPeriod === "year" ? "selected" : ""}>العام الحالي</option>
          <option value="quarter" ${voyageState.statsPeriod === "quarter" ? "selected" : ""}>الربع الحالي</option>
          <option value="month" ${voyageState.statsPeriod === "month" ? "selected" : ""}>الشهر الحالي</option>
        </select>
        <select name="sort_by">
          <option value="voyages" ${voyageState.statsSort === "voyages" ? "selected" : ""}>ترتيب بعدد الطلعات</option>
          <option value="hours" ${voyageState.statsSort === "hours" ? "selected" : ""}>ترتيب بساعات الإبحار</option>
          <option value="miles" ${voyageState.statsSort === "miles" ? "selected" : ""}>ترتيب بالأميال</option>
        </select>
        <select name="branch_id">
          <option value="">كل الأفرع</option>
          ${(brRes.rows || []).map((b) => `<option value="${b.id}" ${String(voyageState.statsBranch) === String(b.id) ? "selected" : ""}>${esc(b.name)}</option>`).join("")}
        </select>
        <input type="search" name="text" value="${esc(voyageState.statsText)}" placeholder="بحث باسم الفرد..." />
        <label class="check-field"><input type="checkbox" name="include_zero" ${voyageState.includeZero ? "checked" : ""} /> تضمين (0 طلعة)</label>
        <label class="check-field"><input type="checkbox" name="include_upcoming" ${voyageState.includeUpcoming ? "checked" : ""} /> تضمين القادمة</label>
        <button type="submit" class="btn btn-primary btn-sm">تطبيق</button>
      </form>

      <div class="gauge-grid">
        ${renderOdometerGauge("إجمالي الطلعات", sp.count ?? 0, "طلعة", Math.max(20, (sp.count ?? 0) * 1.25), "#2563eb")}
        ${renderOdometerGauge("إجمالي ساعات الإبحار", sp.hours ?? 0, "ساعة", Math.max(100, (sp.hours ?? 0) * 1.25), "#059669")}
        ${renderOdometerGauge("إجمالي الأميال البحرية", sp.miles ?? 0, "ميل بحري", Math.max(500, (sp.miles ?? 0) * 1.25), "#d97706")}
        ${renderOdometerGauge("الأفراد في التقرير", personRows.length, "فرد", Math.max(20, personRows.length * 1.25), "#7c3aed")}
      </div>

      ${byCat.length ? `
        <div class="card" style="margin-top:14px">
          <h3 style="margin-top:0">إحصائيات السفينة حسب البند</h3>
          <div class="table-wrap">
            <table>
              <thead><tr><th>البند</th><th>عدد الطلعات</th></tr></thead>
              <tbody>
                ${byCat.map((c) => {
                  const cname = Array.isArray(c) ? c[0] : (c.name || c.category || "—");
                  const ccnt = Array.isArray(c) ? c[1] : (c.count ?? 0);
                  return `<tr><td><strong>${esc(cname)}</strong></td><td>${esc(ccnt)}</td></tr>`;
                }).join("")}
              </tbody>
            </table>
          </div>
        </div>
      ` : ""}

      <div class="card" style="margin-top:14px">
        <h3 style="margin-top:0">إحصائيات الأفراد (${personRows.length})</h3>
        <div class="table-wrap">
          <table>
            <thead><tr><th>الاسم</th><th>الفرع</th><th>الطلعات</th><th>الساعات</th><th>الأميال</th><th>تقرير</th></tr></thead>
            <tbody>
              ${personRows.length ? personRows.map((pr) => `
                <tr>
                  <td><strong>${esc(pr.label || pr.name || "—")}</strong></td>
                  <td>${esc(pr.branch || pr.branch_name || "—")}</td>
                  <td>${esc(pr.count ?? 0)}</td>
                  <td>${esc(pr.hours ?? 0)}</td>
                  <td>${esc(pr.miles ?? 0)}</td>
                  <td>
                    <a class="btn btn-sm btn-secondary" href="${authedUrl(`/api/crew-report/html?kind=person&period=${encodeURIComponent(voyageState.statsPeriod)}&person_id=${pr.person_id || pr.id}`)}" target="_blank">🖨️ PDF</a>
                  </td>
                </tr>
              `).join("") : `<tr><td colspan="6" class="empty-cell">لا توجد إحصائيات أفراد لهذه الفترة.</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    `;

    $("#tab-voy-list", root).addEventListener("click", () => { voyageState.tab = "list"; renderVoyages(root); });
    $("#vstats-filter-form", root).addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      voyageState.statsPeriod = String(fd.get("period") || "all");
      voyageState.statsSort = String(fd.get("sort_by") || "voyages");
      voyageState.statsBranch = String(fd.get("branch_id") || "");
      voyageState.statsText = String(fd.get("text") || "").trim();
      voyageState.includeZero = fd.get("include_zero") === "on";
      voyageState.includeUpcoming = fd.get("include_upcoming") === "on";
      renderVoyageStats(root);
    });
  }

  async function openVoyageDetails(vid, onRefresh) {
    const [v, crewLookup] = await Promise.all([
      api(`/api/voyages/${vid}`),
      api("/api/lookups/voyage_crew?active_only=true"),
    ]);
    const canEdit = can("voyages_manage") || can("edit");
    const reloadThis = () => openVoyageDetails(vid, onRefresh);
    const members = v.members || [];
    const memberIds = new Set(members.map((m) => m.person_id || m.id));
    const linksObj = v.links || {};
    const linkedRecs = [
      ...(linksObj.correspondence || []),
      ...(linksObj.signal || []),
      ...(linksObj.related || []),
    ];
    const repRec = linksObj.report || null;

    openModal(`تفاصيل الطلعة — ${v.name}`, `
      <div class="form-stack">
        <div class="form-grid">
          <div><span class="muted">البند:</span> <strong>${esc(v.category || v.category_name || "—")}</strong></div>
          <div><span class="muted">الموضوع:</span> <strong>${esc(v.topic || "—")}</strong></div>
          <div><span class="muted">البداية:</span> <strong>${esc(v.start_at)}</strong></div>
          <div><span class="muted">النهاية:</span> <strong>${esc(v.end_at)}</strong></div>
          <div><span class="muted">ساعات الإبحار:</span> <strong>${esc(v.sea_hours ?? v.hours ?? "—")}</strong></div>
          <div><span class="muted">الأميال البحرية:</span> <strong>${esc(v.nautical_miles ?? v.miles ?? "—")}</strong></div>
          <div><span class="muted">الحالة:</span> <span class="badge ${v.state?.key === "completed" ? "badge-success" : v.state?.key === "needs_completion" ? "badge-danger" : "badge-info"}">${esc(v.state?.label || "—")}</span></div>
        </div>
        ${(v.warnings || []).length ? `
          <div style="padding:8px 12px;border-radius:8px;background:#fff7ed;border:1px solid #f59e0b;color:#92400e;font-size:12px">
            <strong>⚠ تنبيهات بيانات الإبحار:</strong>
            <ul style="margin:4px 0 0;padding-right:18px">${v.warnings.map((w) => `<li>${esc(w)}</li>`).join("")}</ul>
          </div>
        ` : ""}
        ${v.notes ? `<div><span class="muted">ملاحظات:</span><div>${esc(v.notes)}</div></div>` : ""}

        <div class="actions-row" style="flex-wrap:wrap">
          ${canEdit ? `<button id="btn-voy-edit" class="btn btn-secondary btn-sm">✏️ تعديل البيانات</button>` : ""}
          <a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/crew-report/html?kind=voyage&voyage_id=${vid}`)}" target="_blank">🖨️ تقرير طاقم الطلعة</a>
          <a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/crew-report/word?kind=voyage&voyage_id=${vid}`)}">📝 Word</a>
        </div>

        ${canEdit ? `
          <div class="detail-section">
            <h4>بيانات الإبحار (الساعات والأميال)</h4>
            <form id="voy-sea-form" class="actions-row" style="flex-wrap:wrap">
              <input name="sea_hours" type="number" step="0.1" min="0" value="${esc(v.sea_hours ?? "")}" placeholder="ساعات الإبحار" style="width:150px" />
              <input name="nautical_miles" type="number" step="0.1" min="0" value="${esc(v.nautical_miles ?? "")}" placeholder="الأميال البحرية" style="width:150px" />
              <button type="submit" class="btn btn-sm btn-primary">حفظ بيانات الإبحار</button>
            </form>
          </div>

          <div class="detail-section">
            <h4>كشف الطاقم واختيار المشاركين (${members.length})</h4>
            <form id="voy-crew-link-form" class="actions-row" style="margin-bottom:8px;flex-wrap:wrap">
              <input name="link" type="text" value="${esc(v.crew_list_link || "")}" placeholder="مسار أو رابط ملف كشف الطاقم..." style="flex:1;min-width:200px" />
              <button type="submit" class="btn btn-sm btn-secondary">حفظ رابط الكشف</button>
            </form>
            <form id="voy-members-form" class="form-stack">
              <div class="chip-list">
                ${(crewLookup.rows || []).map((p) => `<label class="chip-check"><input type="checkbox" name="pid" value="${p.id}" ${memberIds.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا يوجد أفراد في قائمة طاقم الطلعات</span>`}
              </div>
              <div class="actions-row" style="justify-content:flex-end">
                <button type="submit" class="btn btn-sm btn-primary">حفظ المشاركين</button>
              </div>
            </form>
          </div>
        ` : `
          <div class="detail-section">
            <h4>المشاركون (${members.length})</h4>
            <div class="muted" style="font-size:12px">${members.map((m) => esc(m.name || m.label)).join("، ") || "—"}</div>
          </div>
        `}

        <div class="detail-section">
          <h4>تقرير نجاح الطلعة</h4>
          ${repRec ? `
            <div class="att-item">
              <button type="button" class="btn btn-ghost btn-sm voy-jump-rec" data-kind="correspondence" data-id="${repRec.record_id || repRec.id}">
                📄 <strong>${esc(repRec.number || "")}</strong> — ${esc(repRec.title || "")}
              </button>
              ${canEdit ? `<button type="button" id="btn-voy-clear-rep" class="btn btn-sm btn-danger-outline">إزالة</button>` : ""}
            </div>
          ` : `<div class="muted" style="font-size:12px">لم يُربط تقرير نجاح بعد.</div>`}
          ${canEdit ? `
            <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
              <input id="voy-rep-q" type="search" placeholder="ابحث برقم أو عنوان مكاتبة تقرير النجاح..." style="flex:1;min-width:180px" />
              <button type="button" id="btn-voy-rep-search" class="btn btn-sm btn-primary">بحث وربط</button>
            </div>
            <div id="voy-rep-results" class="form-stack"></div>
          ` : ""}
        </div>

        <div class="detail-section">
          <h4>السجلات المرتبطة بالطلعة (${linkedRecs.length})</h4>
          <div class="form-stack">
            ${linkedRecs.length ? linkedRecs.map((lr) => `
              <div class="att-item">
                <button type="button" class="btn btn-ghost btn-sm voy-jump-rec" data-kind="${esc(lr.kind || "correspondence")}" data-id="${lr.record_id}">
                  🔗 <strong>${esc(lr.number || `#${lr.record_id}`)}</strong> — ${esc(lr.title || "")}
                </button>
                ${canEdit ? `<button type="button" class="btn btn-sm btn-danger-outline voy-unlink-btn" data-kind="${esc(lr.kind || "correspondence")}" data-id="${lr.record_id}">فك الربط</button>` : ""}
              </div>
            `).join("") : `<div class="muted" style="font-size:12px">لا توجد سجلات مرتبطة.</div>`}
            ${canEdit ? `
              <div class="actions-row" style="margin-top:6px;flex-wrap:wrap">
                <select id="voy-link-kind" class="select-sm"><option value="correspondence">مكاتبة</option><option value="signal">إشارة</option></select>
                <input id="voy-link-q" type="search" placeholder="ابحث برقم أو عنوان سجل لربطه..." style="flex:1;min-width:160px" />
                <button type="button" id="btn-voy-link-search" class="btn btn-sm btn-secondary">بحث للربط</button>
              </div>
              <div id="voy-link-results" class="form-stack"></div>
            ` : ""}
          </div>
        </div>
      </div>
    `);

    const editBtn = $("#btn-voy-edit", modal);
    if (editBtn) editBtn.addEventListener("click", () => openVoyageForm(vid, () => { onRefresh(); reloadThis(); }));

    $$(".voy-jump-rec", modal).forEach((b) => b.addEventListener("click", () => openRecordDetails(b.dataset.kind, Number(b.dataset.id), reloadThis)));

    const seaForm = $("#voy-sea-form", modal);
    if (seaForm) {
      seaForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        try {
          await api(`/api/voyages/${vid}/sea-data`, {
            method: "PUT",
            body: { sea_hours: fd.get("sea_hours") || null, nautical_miles: fd.get("nautical_miles") || null },
          });
          toast("تم حفظ بيانات الإبحار.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }

    const clForm = $("#voy-crew-link-form", modal);
    if (clForm) {
      clForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        try {
          await api(`/api/voyages/${vid}/crew-list`, { method: "PUT", body: { link: new FormData(e.target).get("link") || "" } });
          toast("تم تحديث رابط كشف الطاقم.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }

    const memForm = $("#voy-members-form", modal);
    if (memForm) {
      memForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const pids = new FormData(e.target).getAll("pid").map(Number).filter(Boolean);
        try {
          await api(`/api/voyages/${vid}/members`, { method: "PUT", body: { person_ids: pids } });
          toast("تم حفظ طاقم الطلعة.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }

    const clearRepBtn = $("#btn-voy-clear-rep", modal);
    if (clearRepBtn) {
      clearRepBtn.addEventListener("click", async () => {
        try {
          await api(`/api/voyages/${vid}/report`, { method: "PUT", body: { record_id: null } });
          toast("تمت إزالة تقرير النجاح.", "success");
          onRefresh();
          reloadThis();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }

    const repSearchBtn = $("#btn-voy-rep-search", modal);
    if (repSearchBtn) {
      repSearchBtn.addEventListener("click", async () => {
        const q = $("#voy-rep-q", modal).value.trim();
        if (!q) return;
        const found = await api(`/api/records/correspondence?text=${encodeURIComponent(q)}&limit=10`);
        const box = $("#voy-rep-results", modal);
        box.innerHTML = (found.rows || []).length ? found.rows.map((c) => `
          <div class="att-item">
            <span><strong>${esc(c.type)} ${esc(c.number)}</strong> — ${esc(c.title)}</span>
            <button type="button" class="btn btn-sm btn-primary set-voy-rep" data-id="${c.id}">تعيين كتقرير</button>
          </div>
        `).join("") : `<div class="muted" style="font-size:12px">لا توجد نتائج.</div>`;
        $$(".set-voy-rep", box).forEach((lb) => lb.addEventListener("click", async () => {
          try {
            await api(`/api/voyages/${vid}/report`, { method: "PUT", body: { record_id: Number(lb.dataset.id) } });
            toast("تم ربط تقرير نجاح الطلعة.", "success");
            onRefresh();
            reloadThis();
          } catch (ex) { toast(ex.message, "error"); }
        }));
      });
    }

    $$(".voy-unlink-btn", modal).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/voyages/${vid}/links?kind=${encodeURIComponent(b.dataset.kind)}&record_id=${b.dataset.id}`, { method: "DELETE" });
        toast("تم فك الربط.", "success");
        onRefresh();
        reloadThis();
      } catch (ex) { toast(ex.message, "error"); }
    }));

    const linkSearchBtn = $("#btn-voy-link-search", modal);
    if (linkSearchBtn) {
      linkSearchBtn.addEventListener("click", async () => {
        const k = $("#voy-link-kind", modal).value;
        const q = $("#voy-link-q", modal).value.trim();
        if (!q) return;
        const found = await api(`/api/records/${k}?text=${encodeURIComponent(q)}&limit=10`);
        const box = $("#voy-link-results", modal);
        box.innerHTML = (found.rows || []).length ? found.rows.map((c) => `
          <div class="att-item">
            <span><strong>${esc(c.type)} ${esc(c.number)}</strong> — ${esc(c.title)}</span>
            <button type="button" class="btn btn-sm btn-primary do-voy-link" data-id="${c.id}">+ ربط</button>
          </div>
        `).join("") : `<div class="muted" style="font-size:12px">لا توجد نتائج.</div>`;
        $$(".do-voy-link", box).forEach((lb) => lb.addEventListener("click", async () => {
          try {
            await api(`/api/voyages/${vid}/links`, { method: "POST", body: { kind: k, record_id: Number(lb.dataset.id) } });
            toast("تم ربط السجل بالطلعة.", "success");
            onRefresh();
            reloadThis();
          } catch (ex) { toast(ex.message, "error"); }
        }));
      });
    }
  }

  async function openVoyageForm(vid, onSaved) {
    const [cats, crewRes, existing] = await Promise.all([
      api("/api/lookups/voyage_category?active_only=true"),
      api("/api/lookups/voyage_crew?active_only=true"),
      vid ? api(`/api/voyages/${vid}`) : Promise.resolve(null),
    ]);
    const v = existing || {};
    const crewRows = crewRes.rows || [];
    const curMembers = new Set((v.members || []).map((m) => Number(m.person_id || m.id)));
    const fmtDtLocal = (s) => (s ? String(s).replace(" ", "T").slice(0, 16) : "");
    openModal(vid ? "تعديل طلعة إبحار" : "إضافة طلعة إبحار", `
      <form id="voyage-form" class="form-stack">
        <div class="form-grid">
          <label class="field"><span>اسم الطلعة</span><input name="name" required value="${esc(v.name || "")}" /></label>
          <label class="field"><span>البند</span>
            <select name="category_id" required>
              <option value="">— اختر بنداً —</option>
              ${(cats.rows || []).map((c) => `<option value="${c.id}" ${v.category_id === c.id ? "selected" : ""}>${esc(c.name)}</option>`).join("")}
            </select>
          </label>
          <label class="field"><span>رقم البند (اختياري)</span><input name="item_number" value="${esc(v.item_number || "")}" /></label>
          <label class="field"><span>البداية</span><input name="start_at" type="datetime-local" required value="${esc(fmtDtLocal(v.start_at))}" /></label>
          <label class="field"><span>النهاية</span><input name="end_at" type="datetime-local" required value="${esc(fmtDtLocal(v.end_at))}" /></label>
          <label class="field"><span>ساعات الإبحار</span><input name="sea_hours" type="number" step="0.1" min="0" value="${esc(v.sea_hours ?? "")}" /></label>
          <label class="field"><span>الأميال البحرية</span><input name="nautical_miles" type="number" step="0.1" min="0" value="${esc(v.nautical_miles ?? "")}" /></label>
        </div>
        <label class="field"><span>الموضوع</span><input name="topic" required value="${esc(v.topic || "")}" /></label>
        <div class="detail-section">
          <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;flex-wrap:wrap;margin-bottom:6px">
            <h4 style="margin:0">👥 اختيار الطاقم المشارك من «طاقم السفينة» (${curMembers.size} محدد)</h4>
            <div class="actions-row">
              <input type="search" id="voy-crew-filter" placeholder="بحث بالاسم..." style="padding:4px 8px;font-size:12px;width:150px" />
              <button type="button" id="voy-crew-all" class="btn btn-sm btn-ghost">تحديد الكل</button>
              <button type="button" id="voy-crew-none" class="btn btn-sm btn-ghost">مسح</button>
            </div>
          </div>
          <div class="chip-list" id="voy-crew-list" style="max-height:170px">
            ${crewRows.map((p) => `<label class="chip-check voy-crew-item" data-name="${esc((p.label || p.name || "").toLowerCase())}"><input type="checkbox" name="member_ids" value="${p.id}" ${curMembers.has(p.id) ? "checked" : ""} /> ${esc(p.label || p.name)}</label>`).join("") || `<span class="muted">لا يوجد أفراد في طاقم الطلعات.</span>`}
          </div>
        </div>
        <label class="field"><span>ملاحظات</span><textarea name="notes">${esc(v.notes || "")}</textarea></label>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-voyf-cancel" class="btn btn-ghost">إلغاء</button>
          <button class="btn btn-primary" type="submit">حفظ الطلعة</button>
        </div>
      </form>
    `);
    $("#voy-crew-filter", modal)?.addEventListener("input", (e) => {
      const q = String(e.target.value || "").trim().toLowerCase();
      $$(".voy-crew-item", modal).forEach((el) => {
        el.style.display = !q || (el.dataset.name || "").includes(q) ? "" : "none";
      });
    });
    $("#voy-crew-all", modal)?.addEventListener("click", () => {
      $$(".voy-crew-item", modal).forEach((el) => {
        if (el.style.display !== "none") { const cb = $("input", el); if (cb) cb.checked = true; }
      });
    });
    $("#voy-crew-none", modal)?.addEventListener("click", () => {
      $$("#voy-crew-list input", modal).forEach((cb) => { cb.checked = false; });
    });
    $("#btn-voyf-cancel", modal).addEventListener("click", closeModal);
    $("#voyage-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const memberIds = fd.getAll("member_ids").map(Number).filter(Boolean);
      try {
        const res = await api(vid ? `/api/voyages/${vid}` : "/api/voyages", {
          method: vid ? "PUT" : "POST",
          body: {
            name: fd.get("name"),
            topic: fd.get("topic"),
            item_number: fd.get("item_number") || "",
            category_id: Number(fd.get("category_id")),
            start_at: fd.get("start_at"),
            end_at: fd.get("end_at"),
            sea_hours: fd.get("sea_hours") || null,
            nautical_miles: fd.get("nautical_miles") || null,
            notes: fd.get("notes"),
          },
        });
        const savedId = vid || res?.id;
        if (savedId && (vid || memberIds.length)) {
          await api(`/api/voyages/${savedId}/members`, { method: "PUT", body: { person_ids: memberIds } });
        }
        toast(vid ? "تم تحديث الطلعة." : "تمت إضافة الطلعة.", "success");
        closeModal();
        onSaved();
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  // ---------------------------------------------------------------- 7. Lookups
  const LOOKUP_TABS = [
    ["entity", "الجهات"],
    ["branch", "الأفرع"],
    ["department", "الأقسام"],
    ["person", "الأفراد والضباط"],
    ["position", "الأعمال الإضافية"],
    ["company", "الشركات"],
    ["visit_type", "أنواع الزيارات"],
    ["voyage_category", "بنود الطلعات"],
    ["voyage_crew", "طاقم الطلعات"],
  ];

  async function openPositionHoldersModal(posId, posName) {
    const [holdersRes, personsRes, histRes] = await Promise.all([
      api(`/api/lookups/position/${posId}/holders`),
      api("/api/lookups/person?active_only=true"),
      api(`/api/lookups/position/${posId}/history`).catch(() => ({ history: [] })),
    ]);
    const curIds = new Set((holdersRes.holders || []).map((h) => h.person_id || h.id));
    const history = histRes.history || [];
    openModal(`المصرّح لهم بالعمل الإضافي — ${posName}`, `
      <form id="pos-holders-form" class="form-stack">
        <div class="chip-list" style="max-height:220px">
          ${(personsRes.rows || []).map((p) => `
            <label class="chip-check"><input type="checkbox" name="pid" value="${p.id}" ${curIds.has(p.id) ? "checked" : ""} /> ${esc(p.label || p.name)}</label>
          `).join("") || `<span class="muted">لا يوجد أفراد.</span>`}
        </div>
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-ph-cancel" class="btn btn-ghost">إلغاء</button>
          <button type="submit" class="btn btn-primary">حفظ المصرّح لهم</button>
        </div>
      </form>
      <div class="detail-section" style="margin-top:14px">
        <h4>📜 سجل التعيينات السابقة والحالية (${history.length})</h4>
        <div class="table-wrap">
          <table>
            <thead><tr><th>الشخص</th><th>من</th><th>إلى</th><th>بواسطة</th></tr></thead>
            <tbody>
              ${history.length ? history.map((h) => `
                <tr>
                  <td><strong>${esc(h.name || `#${h.person_id}`)}</strong></td>
                  <td>${esc(h.valid_from || "—")}</td>
                  <td>${h.valid_to ? esc(h.valid_to) : `<span class="badge badge-success">حالي</span>`}</td>
                  <td style="font-size:12px">${esc(h.assigned_by || "—")}${h.ended_by ? ` • أنهى: ${esc(h.ended_by)}` : ""}</td>
                </tr>
              `).join("") : `<tr><td colspan="4" class="empty-cell">لا يوجد سجل تعيينات بعد.</td></tr>`}
            </tbody>
          </table>
        </div>
      </div>
    `);
    $("#btn-ph-cancel", modal).addEventListener("click", closeModal);
    $("#pos-holders-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const pids = new FormData(e.target).getAll("pid").map(Number).filter(Boolean);
      try {
        await api(`/api/lookups/position/${posId}/holders`, { method: "PUT", body: { person_ids: pids } });
        toast("تم حفظ المصرّح لهم بالعمل الإضافي.", "success");
        closeModal();
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  async function openLookupEditModal(kind, item, onSaved) {
    const isPerson = kind === "person" || kind === "voyage_crew";
    const isDept = kind === "department";
    const [brRes, depRes, posRes, curPosRes, usageRes] = await Promise.all([
      (isPerson || isDept) ? api("/api/lookups/branch?active_only=true") : Promise.resolve({ rows: [] }),
      isPerson ? api("/api/lookups/department?active_only=true") : Promise.resolve({ rows: [] }),
      isPerson ? api("/api/lookups/position?active_only=true") : Promise.resolve({ rows: [] }),
      isPerson ? api(`/api/lookups/person/${item.id}/positions`) : Promise.resolve({ position_ids: [] }),
      api(`/api/lookups/${kind}/${item.id}/usage`).catch(() => ({ usage: [] })),
    ]);
    const selPos = new Set(curPosRes.position_ids || []);
    const usageList = usageRes.usage || [];
    const curPool = item.pool || (kind === "voyage_crew" ? "voyage" : "main");
    const curCat = item.crew_category || "other";

    openModal(`تعديل عنصر — ${item.label || item.name}`, `
      <form id="lk-edit-form" class="form-stack">
        ${usageList.length ? `
          <div style="padding:8px 12px;border-radius:8px;background:var(--surface-alt);border:1px solid var(--border);font-size:12px">
            <strong>📊 مستخدم حالياً في:</strong> ${usageList.map((u) => esc(u)).join(" • ")}
          </div>
        ` : `<div class="muted" style="font-size:12px">غير مرتبط بسجلات حالياً.</div>`}
        <label class="field"><span>الاسم</span><input name="name" required value="${esc(item.name)}" /></label>
        ${isDept ? `
          <label class="field"><span>الفرع التابع له</span>
            <select name="branch_id">
              <option value="">— غير محدد —</option>
              ${(brRes.rows || []).map((b) => `<option value="${b.id}" ${item.branch_id === b.id ? "selected" : ""}>${esc(b.name)}</option>`).join("")}
            </select>
          </label>
        ` : ""}
        ${isPerson ? `
          <div class="form-grid">
            <label class="field"><span>التصنيف</span>
              <select name="crew_category">
                <option value="officer" ${curCat === "officer" ? "selected" : ""}>ضباط</option>
                <option value="enlisted" ${curCat === "enlisted" ? "selected" : ""}>أفراد</option>
                <option value="other" ${curCat === "other" ? "selected" : ""}>درجات أخرى</option>
              </select>
            </label>
            <label class="field"><span>الرتبة / الدرجة</span><input name="rank" value="${esc(item.rank || "")}" placeholder="مثال: رائد / نقيب..." /></label>
            <label class="field"><span>الفرع</span>
              <select name="branch_id">
                <option value="">— غير محدد —</option>
                ${(brRes.rows || []).map((b) => `<option value="${b.id}" ${item.branch_id === b.id ? "selected" : ""}>${esc(b.name)}</option>`).join("")}
              </select>
            </label>
            <label class="field"><span>القسم</span>
              <select name="department_id">
                <option value="">— غير محدد —</option>
                ${(depRes.rows || []).map((d) => `<option value="${d.id}" ${item.department_id === d.id ? "selected" : ""}>${esc(d.name)}</option>`).join("")}
              </select>
            </label>
            <label class="field"><span>الظهور في القوائم</span>
              <select name="pool">
                <option value="main" ${curPool === "main" ? "selected" : ""}>طاقم السفينة (المكاتبات) فقط</option>
                <option value="voyage" ${curPool === "voyage" ? "selected" : ""}>طاقم طلعات الإبحار فقط</option>
                <option value="both" ${curPool === "both" ? "selected" : ""}>القائمتان معاً (متاح في الطلعات والمكاتبات)</option>
              </select>
            </label>
          </div>
          <div>
            <div class="muted" style="font-size:12px;margin-bottom:4px">الأعمال الإضافية للشخص:</div>
            <div class="chip-list">
              ${(posRes.rows || []).map((p) => `<label class="chip-check"><input type="checkbox" name="pos_id" value="${p.id}" ${selPos.has(p.id) ? "checked" : ""} /> ${esc(p.name)}</label>`).join("") || `<span class="muted">لا توجد أعمال إضافية</span>`}
            </div>
          </div>
        ` : ""}
        <div class="actions-row" style="justify-content:flex-end">
          <button type="button" id="btn-lke-cancel" class="btn btn-ghost">إلغاء</button>
          <button type="submit" class="btn btn-primary">حفظ التعديلات</button>
        </div>
      </form>
    `);
    $("#btn-lke-cancel", modal).addEventListener("click", closeModal);
    $("#lk-edit-form", modal).addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const body = { name: String(fd.get("name") || "").trim() };
      if (isDept || isPerson) body.branch_id = fd.get("branch_id") ? Number(fd.get("branch_id")) : null;
      if (isPerson) {
        body.department_id = fd.get("department_id") ? Number(fd.get("department_id")) : null;
        body.rank = String(fd.get("rank") || "").trim();
        body.crew_category = String(fd.get("crew_category") || "other");
        const poolVal = String(fd.get("pool") || "main");
        body.pool = poolVal;
        body.in_both = poolVal === "both";
      }
      try {
        await api(`/api/lookups/${kind}/${item.id}`, { method: "PUT", body });
        if (isPerson) {
          const pids = fd.getAll("pos_id").map(Number).filter(Boolean);
          await api(`/api/lookups/person/${item.id}/positions`, { method: "PUT", body: { position_ids: pids } });
        }
        toast("تم حفظ التعديلات.", "success");
        closeModal();
        onSaved();
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  async function renderLookups(root) {
    const kind = state.lookupKind;
    const isPerson = kind === "person" || kind === "voyage_crew";
    const isDept = kind === "department";
    const isManualOrder = kind === "entity" || kind === "branch" || kind === "position";
    const [data, brRes] = await Promise.all([
      api(`/api/lookups/${kind}?active_only=false`),
      (isPerson || isDept) ? api("/api/lookups/branch?active_only=true") : Promise.resolve({ rows: [] }),
    ]);
    const rows = data.rows || [];
    const brMap = Object.fromEntries((brRes.rows || []).map((b) => [b.id, b.name]));

    root.innerHTML = `
      <div class="page-header">
        <h2>إدارة القوائم</h2>
        <div class="actions-row">
          <button id="btn-lk-fixed-targets" class="btn btn-secondary btn-sm">⚙️ التوزيعات الثابتة</button>
        </div>
      </div>
      <div class="tabs">
        ${LOOKUP_TABS.map(([k, lbl]) => `<button class="tab-btn ${k === kind ? "active" : ""}" data-kind="${k}">${lbl}</button>`).join("")}
      </div>
      <form id="lookup-add-form" class="filter-bar">
        <input name="name" type="text" required placeholder="أضف عنصراً جديداً في القائمة..." />
        ${(isDept || isPerson) ? `
          <select name="branch_id">
            <option value="">— الفرع (اختياري) —</option>
            ${(brRes.rows || []).map((b) => `<option value="${b.id}">${esc(b.name)}</option>`).join("")}
          </select>
        ` : ""}
        ${isPerson ? `<input name="rank" type="text" placeholder="الرتبة (اختياري)" style="max-width:160px" />` : ""}
        <button class="btn btn-primary btn-sm" type="submit">+ إضافة</button>
      </form>
      <div class="table-wrap">
        <table>
          <thead><tr>${isManualOrder ? `<th style="width:52px;text-align:center">#</th>` : ""}<th>الاسم</th>${(isDept || isPerson) ? "<th>الفرع</th>" : ""}<th>الحالة</th><th>إجراءات</th></tr></thead>
          <tbody>
            ${rows.length ? rows.map((r, idx) => `
              <tr>
                ${isManualOrder ? `<td style="text-align:center;font-weight:700;color:var(--navy)">${idx + 1}</td>` : ""}
                <td><strong>${esc(r.label || r.name)}</strong></td>
                ${(isDept || isPerson) ? `<td>${esc(brMap[r.branch_id] || "—")}</td>` : ""}
                <td><span class="badge ${r.is_active ? "badge-success" : "badge-neutral"}">${r.is_active ? "نشط" : "معطّل"}</span></td>
                <td>
                  <div class="actions-row">
                    ${isManualOrder && idx > 0 ? `<button class="btn btn-sm btn-ghost moveto-lk-btn" data-id="${r.id}" data-pos="0" title="نقل للأول">⤒</button>` : ""}
                    ${isManualOrder && idx > 0 ? `<button class="btn btn-sm btn-ghost move-lk-btn" data-id="${r.id}" data-dir="-1" title="تحريك لأعلى">▲</button>` : ""}
                    ${isManualOrder && idx < rows.length - 1 ? `<button class="btn btn-sm btn-ghost move-lk-btn" data-id="${r.id}" data-dir="1" title="تحريك لأسفل">▼</button>` : ""}
                    ${isManualOrder ? `<button class="btn btn-sm btn-ghost jump-lk-btn" data-id="${r.id}" data-cur="${idx + 1}" data-max="${rows.length}" title="نقل إلى ترتيب محدد">🔢 #</button>` : ""}
                    <button class="btn btn-sm btn-secondary edit-lk-btn" data-idx="${idx}">✏️ تعديل</button>
                    ${kind === "position" ? `<button class="btn btn-sm btn-primary holders-lk-btn" data-id="${r.id}" data-name="${esc(r.name)}">👥 المصرّح لهم</button>` : ""}
                    <button class="btn btn-sm btn-ghost toggle-lk-btn" data-id="${r.id}" data-active="${r.is_active ? "0" : "1"}">${r.is_active ? "تعطيل" : "تفعيل"}</button>
                    <button class="btn btn-sm btn-danger-outline del-lk-btn" data-id="${r.id}">حذف</button>
                  </div>
                </td>
              </tr>
            `).join("") : `<tr><td colspan="${(isDept || isPerson) ? 4 : (isManualOrder ? 4 : 3)}" class="empty-cell">القائمة فارغة.</td></tr>`}
          </tbody>
        </table>
      </div>
    `;

    $("#btn-lk-fixed-targets", root).addEventListener("click", openFixedTargetsModal);
    $$(".tab-btn", root).forEach((b) => b.addEventListener("click", () => {
      state.lookupKind = b.dataset.kind;
      renderLookups(root);
    }));
    $("#lookup-add-form", root).addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      const body = { name: String(fd.get("name") || "").trim() };
      if (fd.get("branch_id")) body.branch_id = Number(fd.get("branch_id"));
      if (fd.get("rank")) body.rank = String(fd.get("rank")).trim();
      try {
        await api(`/api/lookups/${kind}`, { method: "POST", body });
        invalidateLookupsCache();
        toast("تمت الإضافة.", "success");
        renderLookups(root);
      } catch (ex) { toast(ex.message, "error"); }
    });
    $$(".move-lk-btn", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/lookups/${kind}/${b.dataset.id}/move`, { method: "POST", body: { direction: Number(b.dataset.dir) } });
        invalidateLookupsCache();
        renderLookups(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $$(".moveto-lk-btn", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/lookups/${kind}/${b.dataset.id}/move-to`, { method: "POST", body: { target_index: Number(b.dataset.pos) } });
        invalidateLookupsCache();
        renderLookups(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $$(".jump-lk-btn", root).forEach((b) => b.addEventListener("click", async () => {
      const maxN = Number(b.dataset.max) || 1;
      const val = window.prompt(`أدخل الترتيب المطلوب (من 1 إلى ${maxN}):`, b.dataset.cur);
      if (val === null) return;
      const idx1 = parseInt(val, 10);
      if (Number.isNaN(idx1) || idx1 < 1 || idx1 > maxN) {
        toast(`أدخل رقماً صحيحاً بين 1 و ${maxN}.`, "error");
        return;
      }
      try {
        await api(`/api/lookups/${kind}/${b.dataset.id}/move-to`, { method: "POST", body: { target_index: idx1 - 1 } });
        invalidateLookupsCache();
        renderLookups(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $$(".edit-lk-btn", root).forEach((b) => b.addEventListener("click", () => openLookupEditModal(kind, rows[Number(b.dataset.idx)], () => { invalidateLookupsCache(); renderLookups(root); })));
    $$(".holders-lk-btn", root).forEach((b) => b.addEventListener("click", () => openPositionHoldersModal(Number(b.dataset.id), b.dataset.name)));
    $$(".toggle-lk-btn", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/lookups/${kind}/${b.dataset.id}/active`, { method: "POST", body: { active: b.dataset.active === "1" } });
        invalidateLookupsCache();
        renderLookups(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
    $$(".del-lk-btn", root).forEach((b) => b.addEventListener("click", async () => {
      if (!(await confirmAction("حذف العنصر؟"))) return;
      try {
        await api(`/api/lookups/${kind}/${b.dataset.id}`, { method: "DELETE" });
        invalidateLookupsCache();
        toast("تم الحذف.", "success");
        renderLookups(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
  }

  // ---------------------------------------------------------------- 8. Backup, Users & Audit (Desktop Separate Pages)
  const auditFilter = { text: "", date_from: "", date_to: "" };

  async function renderBackupPage(root) {
    const [bakInfo, secSet] = await Promise.all([
      api("/api/backup/info").catch(() => null),
      api("/api/settings/security").catch(() => ({ auto_backup_keep: 14, idle_lock_minutes: 15 })),
    ]);
    const paths = bakInfo?.paths || {};
    const sessions = bakInfo?.active_sessions || [];
    const bstat = bakInfo?.backup_status || {};
    const keepDays = Number(secSet?.auto_backup_keep ?? 14);
    const idleMins = Number(secSet?.idle_lock_minutes ?? 15);

    root.innerHTML = `
      <div class="dash-header">
        <div>
          <h2 style="margin:0">النسخ الاحتياطي والصيانة</h2>
          <div class="dash-sub">إنشاء نسخة احتياطية سريعة أو مشفّرة (AES-256)، النسخ اليومي التلقائي، قفل الشاشة، وصيانة المرفقات</div>
        </div>
        <div class="actions-row">
          <button type="button" id="btn-bak-refresh" class="btn btn-secondary btn-sm">تحديث</button>
        </div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">💾 أخذ نسخة احتياطية</h3>
        <div class="form-stack">
          <div class="actions-row" style="flex-wrap:wrap">
            <label class="check-field" style="font-size:13px"><input type="checkbox" id="chk-bak-files" checked /> تضمين المرفقات</label>
            <input type="password" id="inp-bak-pass" placeholder="كلمة تشفير النسخة (اختياري AES-256)" style="width:240px;padding:6px 10px;font-size:13px" autocomplete="new-password" />
            <button id="btn-quick-backup" class="btn btn-primary btn-sm">💾 حفظ وتنزيل نسخة احتياطية</button>
            <button id="btn-daily-backup" class="btn btn-success btn-sm">📆 أخذ نسخة يومية الآن</button>
            <button id="btn-weekly-backup" class="btn btn-secondary btn-sm">📅 أخذ نسخة أسبوعية الآن</button>
          </div>
          ${bstat.last_backup ? `<div class="muted" style="font-size:12px">آخر نسخة احتياطية مسجلة: <strong>${esc(bstat.last_backup)}</strong></div>` : ""}
        </div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">🛡 إعدادات النسخ اليومي التلقائي وقفل الشاشة عند الخمول</h3>
        <form id="sec-settings-form" class="actions-row" style="flex-wrap:wrap;gap:14px;align-items:flex-end">
          <label class="field" style="min-width:210px">
            <span>الاحتفاظ بالنسخ اليومية التلقائية</span>
            <select name="auto_backup_keep">
              <option value="7" ${keepDays === 7 ? "selected" : ""}>آخر 7 أيام</option>
              <option value="14" ${keepDays === 14 ? "selected" : ""}>آخر 14 يوماً (موصى به)</option>
              <option value="30" ${keepDays === 30 ? "selected" : ""}>آخر 30 يوماً</option>
              <option value="0" ${keepDays === 0 ? "selected" : ""}>إيقاف النسخ اليومي التلقائي</option>
            </select>
          </label>
          <label class="field" style="min-width:210px">
            <span>قفل الشاشة تلقائياً بعد خمول</span>
            <select name="idle_lock_minutes">
              <option value="5" ${idleMins === 5 ? "selected" : ""}>5 دقائق</option>
              <option value="10" ${idleMins === 10 ? "selected" : ""}>10 دقائق</option>
              <option value="15" ${idleMins === 15 ? "selected" : ""}>15 دقيقة (افتراضي)</option>
              <option value="30" ${idleMins === 30 ? "selected" : ""}>30 دقيقة</option>
              <option value="60" ${idleMins === 60 ? "selected" : ""}>ساعة واحدة</option>
              <option value="0" ${idleMins === 0 ? "selected" : ""}>إيقاف القفل التلقائي</option>
            </select>
          </label>
          <button type="submit" class="btn btn-primary btn-sm">✔ حفظ الإعدادات</button>
        </form>
      </div>

      <div class="card">
        <h3 style="margin-top:0">🔧 صيانة المرفقات والمسارات النسبية</h3>
        <p class="muted" style="font-size:13px;margin-top:0">
          فحص صحة جميع المرفقات واكتشاف الروابط المكسورة، تحويل المسارات إلى نسبية لتسهيل نقل السيرفر، وإعادة الربط الذكي.
        </p>
        <div class="actions-row" style="flex-wrap:wrap;margin-bottom:10px">
          <button type="button" id="btn-att-health" class="btn btn-primary btn-sm">🔍 فحص صحة المرفقات</button>
          <button type="button" id="btn-att-rel" class="btn btn-secondary btn-sm">🔗 تحويل إلى مسارات نسبية</button>
          <button type="button" id="btn-att-prefix" class="btn btn-secondary btn-sm">✏ تبديل بادئة المسار</button>
          <button type="button" id="btn-att-smart" class="btn btn-secondary btn-sm">🧠 إعادة ربط ذكي من مجلد</button>
          <button type="button" id="btn-att-collect" class="btn btn-secondary btn-sm">📥 تجميع المرفقات الخارجية</button>
          <a class="btn btn-success btn-sm" href="${authedUrl("/api/attachments/export-health")}">📊 تصدير تقرير الفحص Excel</a>
        </div>
        <div id="att-health-box"></div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">♻️ استعادة من ملف نسخة احتياطية</h3>
        <p class="muted" style="font-size:13px;margin-top:0">يتم فحص سلامة النسخة وعرض محتوياتها (عدد المكاتبات والإشارات والمستخدمين) قبل الاستعادة.</p>
        <label class="btn btn-danger-outline btn-sm" style="cursor:pointer">
          ⟲ فحص واستعادة نسخة احتياطية (ZIP / CSBAK)
          <input id="input-restore-zip" type="file" accept=".zip,.csbak" class="hidden" />
        </label>
      </div>

      ${bakInfo ? `
        <div class="card">
          <h3 style="margin-top:0">📂 مسارات التخزين والمتصلون الآن <span class="badge badge-info">جلسات الويب النشطة: ${esc(bakInfo.active_web_sessions ?? 1)}</span></h3>
          <div class="form-grid" style="font-size:12px;margin-bottom:10px">
            <div><span class="muted">قاعدة البيانات:</span> <code dir="ltr" style="unicode-bidi:isolate;word-break:break-all">${esc(paths.database || "")}</code></div>
            <div><span class="muted">المرفقات:</span> <code dir="ltr" style="unicode-bidi:isolate;word-break:break-all">${esc(paths.attachments || "")}</code></div>
            <div><span class="muted">النسخ الاحتياطية:</span> <code dir="ltr" style="unicode-bidi:isolate;word-break:break-all">${esc(paths.backups || "")}</code></div>
            <div><span class="muted">التصديرات:</span> <code dir="ltr" style="unicode-bidi:isolate;word-break:break-all">${esc(paths.exports || "")}</code></div>
          </div>
          <form id="auto-bak-dir-form" class="actions-row" style="margin-bottom:12px;flex-wrap:wrap">
            <span class="muted" style="font-size:12px">مجلد النسخ الأسبوعي:</span>
            <input id="inp-auto-bak-dir" type="text" dir="ltr" value="${esc(paths.auto_backup_dir || paths.backups || "")}" style="flex:1;min-width:240px;padding:6px 10px;font-size:12px" placeholder="اتركه فارغاً للمسار الافتراضي" />
            <button type="submit" class="btn btn-secondary btn-sm">حفظ المسار</button>
          </form>
          ${sessions.length ? `
            <div class="table-wrap">
              <table>
                <thead><tr><th>المستخدم (سطح المكتب)</th><th>الجهاز</th><th>بدأ في</th><th>آخر نشاط</th></tr></thead>
                <tbody>
                  ${sessions.map((s) => `<tr><td>${esc(s.username)}</td><td>${esc(s.machine)}</td><td>${esc(s.started_at)}</td><td>${esc(s.last_seen)}</td></tr>`).join("")}
                </tbody>
              </table>
            </div>
          ` : `<div class="muted" style="font-size:12px">لا توجد جلسات سطح مكتب نشطة حالياً.</div>`}
        </div>
      ` : ""}
    `;

    $("#btn-bak-refresh", root).addEventListener("click", () => renderBackupPage(root));
    $("#btn-daily-backup", root)?.addEventListener("click", async () => {
      try {
        const res = await api("/api/backup/daily-now", { method: "POST" });
        toast(`تم أخذ النسخة اليومية بنجاح${res.filename ? `: ${res.filename}` : ""}.`, "success");
        renderBackupPage(root);
      } catch (ex) { toast(ex.message, "error"); }
    });
    $("#auto-bak-dir-form", root)?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const val = ($("#inp-auto-bak-dir", root)?.value || "").trim();
      try {
        const res = await api("/api/backup/auto-dir", { method: "PUT", body: { path: val } });
        toast(`تم تحديث مجلد النسخ الأسبوعي: ${res.auto_backup_dir || val}`, "success");
        renderBackupPage(root);
      } catch (ex) { toast(ex.message, "error"); }
    });
    $("#btn-weekly-backup", root)?.addEventListener("click", async () => {
      try {
        const res = await api("/api/backup/weekly-now", { method: "POST" });
        toast(`تم حفظ النسخة الأسبوعية بنجاح${res.filename ? `: ${res.filename}` : ""}.`, "success");
        renderBackupPage(root);
      } catch (ex) { toast(ex.message, "error"); }
    });

    $("#sec-settings-form", root)?.addEventListener("submit", async (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      try {
        const res = await api("/api/settings/security", {
          method: "POST",
          body: {
            auto_backup_keep: Number(fd.get("auto_backup_keep") ?? 14),
            idle_lock_minutes: Number(fd.get("idle_lock_minutes") ?? 15),
          },
        });
        if (state.boot) state.boot.idle_lock_minutes = res.idle_lock_minutes;
        resetIdleTimer();
        toast("تم حفظ إعدادات النسخ اليومي وقفل الشاشة.", "success");
      } catch (ex) { toast(ex.message, "error"); }
    });

    const renderAttHealth = async () => {
      const box = $("#att-health-box", root);
      if (!box) return;
      box.innerHTML = `<div class="muted" style="font-size:13px">جارٍ فحص المرفقات...</div>`;
      try {
        const h = await api("/api/attachments/health");
        const s = h.summary || h;
        const rows = h.rows || [];
        const broken = rows.filter((r) => r.status === "missing" || r.broken);
        box.innerHTML = `
          <div class="actions-row" style="flex-wrap:wrap;margin-bottom:10px">
            <span class="badge badge-neutral">الإجمالي: ${s.total ?? rows.length}</span>
            <span class="badge badge-success">سليم (نسبي): ${s.ok_relative ?? 0}</span>
            <span class="badge badge-info">سليم (مطلق): ${s.ok_absolute ?? 0}</span>
            <span class="badge badge-warning">روابط ويب: ${s.url ?? 0}</span>
            <span class="badge badge-danger">مكسور / مفقود: ${s.missing ?? broken.length}</span>
          </div>
          ${broken.length ? `
            <div class="table-wrap" style="max-height:280px;overflow:auto">
              <table>
                <thead><tr><th>السجل</th><th>اسم الملف</th><th>المسار المسجّل</th><th>الحالة</th></tr></thead>
                <tbody>
                  ${broken.slice(0, 100).map((r) => `
                    <tr>
                      <td>${esc(r.kind_label || r.kind || "")} ${esc(r.record_number || r.record_id || "")}</td>
                      <td><strong>${esc(r.file_name || "—")}</strong></td>
                      <td style="font-size:11px;word-break:break-all">${esc(r.stored_path || r.path || "—")}</td>
                      <td><span class="badge badge-danger">مفقود</span></td>
                    </tr>
                  `).join("")}
                </tbody>
              </table>
            </div>
          ` : `<div class="badge badge-success" style="padding:8px 12px">✔ جميع المرفقات سليمة ولا توجد مسارات مكسورة!</div>`}
        `;
      } catch (ex) {
        box.innerHTML = `<div class="alert alert-danger">${esc(ex.message)}</div>`;
      }
    };

    $("#btn-att-health", root)?.addEventListener("click", renderAttHealth);
    $("#btn-att-rel", root)?.addEventListener("click", async () => {
      try {
        const res = await api("/api/attachments/convert-relative", { method: "POST" });
        toast(`تم تحويل ${res.converted ?? 0} مسار إلى مسار نسبي بنجاح.`, "success");
        renderAttHealth();
      } catch (ex) { toast(ex.message, "error"); }
    });
    $("#btn-att-prefix", root)?.addEventListener("click", () => {
      openModal("✏ تبديل بادئة المسار للمرفقات", `
        <form id="att-prefix-form" class="form-stack">
          <label class="field"><span>البادئة القديمة (المسار القديم على السيرفر)</span><input name="old_prefix" required placeholder="مثال: D:\\OldServer\\Attachments" /></label>
          <label class="field"><span>البادئة الجديدة (المسار الجديد)</span><input name="new_prefix" required placeholder="مثال: E:\\NewShare\\Attachments" /></label>
          <button class="btn btn-primary" type="submit">تبديل المسارات</button>
        </form>
      `);
      $("#att-prefix-form", modal).addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        try {
          const res = await api("/api/attachments/relink-prefix", {
            method: "POST",
            body: { old_prefix: String(fd.get("old_prefix") || ""), new_prefix: String(fd.get("new_prefix") || "") },
          });
          toast(`تم تحديث ${res.updated ?? 0} مرفق بنجاح.`, "success");
          closeModal();
          renderAttHealth();
        } catch (ex) { toast(ex.message, "error"); }
      });
    });
    $("#btn-att-smart", root)?.addEventListener("click", () => {
      openModal("🧠 إعادة ربط ذكي من مجلد", `
        <form id="att-smart-form" class="form-stack">
          <label class="field"><span>مسار المجلد للبحث فيه عن الملفات المفقودة</span><input name="search_dir" required placeholder="مثال: /mnt/share/attachments أو E:\\Attachments" /></label>
          <button class="btn btn-primary" type="submit">بدء البحث وإعادة الربط</button>
        </form>
      `);
      $("#att-smart-form", modal).addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        try {
          const res = await api("/api/attachments/smart-relink", {
            method: "POST",
            body: { search_dir: String(fd.get("search_dir") || "") },
          });
          toast(`تمت إعادة ربط ${res.relinked ?? 0} مرفق بنجاح.`, "success");
          closeModal();
          renderAttHealth();
        } catch (ex) { toast(ex.message, "error"); }
      });
    });
    $("#btn-att-collect", root)?.addEventListener("click", async () => {
      if (!(await confirmAction("سيتم نسخ المرفقات الخارجية الموجودة خارج مجلد النظام إلى مجلد المرفقات الموحد وتحويل مساراتها إلى نسبية. هل تريد المتابعة؟"))) return;
      try {
        const res = await api("/api/attachments/collect-external", { method: "POST" });
        toast(`تم تجميع ${res.collected ?? 0} مرفق خارجي بنجاح.`, "success");
        renderAttHealth();
      } catch (ex) { toast(ex.message, "error"); }
    });

    $("#btn-quick-backup", root).addEventListener("click", async () => {
      try {
        const inc = $("#chk-bak-files", root)?.checked !== false;
        const bakPass = String($("#inp-bak-pass", root)?.value || "").trim();
        if (bakPass && bakPass.length < 8) {
          toast("كلمة مرور تشفير النسخة يجب ألا تقل عن 8 أحرف.", "error");
          return;
        }
        const tok = getToken();
        const headers = {};
        if (tok) headers["X-Session-Token"] = tok;
        if (bakPass) headers["X-Backup-Password"] = bakPass;
        const res = await fetch(`/api/backup/quick?include_files=${inc ? "true" : "false"}`, { method: "POST", credentials: "same-origin", headers });
        if (!res.ok) {
          let errMsg = "تعذّر إنشاء النسخة الاحتياطية.";
          try { const j = await res.json(); if (j?.detail) errMsg = j.detail; } catch {}
          throw new Error(errMsg);
        }
        const blob = await res.blob();
        const url = URL.createObjectURL(blob);
        const a = document.createElement("a");
        a.href = url;
        a.download = `backup_${new Date().toISOString().slice(0, 10)}.${bakPass ? "csbak" : "zip"}`;
        a.click();
        URL.revokeObjectURL(url);
        if ($("#inp-bak-pass", root)) $("#inp-bak-pass", root).value = "";
        toast(bakPass ? "تم تنزيل النسخة الاحتياطية المشفّرة (AES-256)." : "تم تنزيل النسخة الاحتياطية.", "success");
      } catch (ex) { toast(ex.message, "error"); }
    });

    $("#input-restore-zip", root).addEventListener("change", async (e) => {
      const file = e.target.files?.[0];
      if (!file) return;
      try {
        let bakPass = "";
        const inspectWith = async (pwd) => {
          const inspectFd = new FormData();
          inspectFd.append("file", file);
          if (pwd) inspectFd.append("password", pwd);
          return api("/api/backup/inspect", { method: "POST", body: inspectFd });
        };
        let info = await inspectWith("");
        if (info.requires_password) {
          bakPass = window.prompt("هذه النسخة الاحتياطية مشفّرة (AES-256). أدخل كلمة مرور فك التشفير:") || "";
          if (!bakPass) { e.target.value = ""; return; }
          info = await inspectWith(bakPass);
        }
        const recs = info.records || {};
        const encTag = info.encrypted ? " • 🔒 مشفّرة AES-256" : "";
        const summary = `ملف النسخة سليم (${file.name}${encTag}).\nإصدار القاعدة: ${info.schema_version ?? "—"} • مكاتبات: ${recs.correspondence ?? 0} • إشارات: ${recs.signals ?? 0} • مستخدمون: ${recs.users ?? 0} • مرفقات مضمّنة: ${info.includes_files ? "نعم" : "لا"}.\nتحذير: الاستعادة ستستبدل البيانات الحالية بالكامل. هل تريد المتابعة؟`;
        if (!(await confirmAction(summary))) { e.target.value = ""; return; }
        const fd = new FormData();
        fd.append("file", file);
        if (bakPass) fd.append("password", bakPass);
        await api("/api/backup/restore", { method: "POST", body: fd });
        toast("تمت استعادة النسخة الاحتياطية بنجاح.", "success");
        await bootstrap();
      } catch (ex) {
        toast(ex.message, "error");
        e.target.value = "";
      }
    });
  }

  async function renderUsersPage(root) {
    const [usersData, lks] = await Promise.all([
      api("/api/users"),
      loadRecordLookups(),
    ]);
    const perMap = Object.fromEntries(lks.persons.map((p) => [p.id, p.label || p.name]));
    const brMap = Object.fromEntries(lks.branches.map((b) => [b.id, b.name]));
    let curFontSize = "14";
    let curFontFam = '"Cairo", "Segoe UI", Tahoma, Arial, sans-serif';
    try {
      curFontSize = localStorage.getItem("cs_font_size") || "14";
      curFontFam = localStorage.getItem("cs_font_family") || curFontFam;
    } catch (_) {}

    root.innerHTML = `
      <div class="dash-header">
        <div>
          <h2 style="margin:0">المستخدمون <span class="badge badge-info">${usersData.rows.length}</span></h2>
          <div class="dash-sub">إدارة حسابات المستخدمين والأدوار وربط كل حساب بشخص أو فرع وتعيين حساب القائد</div>
        </div>
        <div class="actions-row">
          <button id="btn-users-refresh" class="btn btn-secondary btn-sm">تحديث</button>
          <button id="btn-new-user" class="btn btn-success btn-sm">➕ إضافة مستخدم</button>
        </div>
      </div>

      <div class="card">
        <div class="table-wrap">
          <table>
            <thead><tr><th>اسم المستخدم</th><th>الاسم الكامل</th><th>الدور</th><th>الشخص</th><th>الفرع</th><th>الحالة</th><th>آخر دخول</th><th>القائد</th><th>إجراءات</th></tr></thead>
            <tbody>
              ${usersData.rows.map((u, idx) => {
                const pName = u.person_name || (u.person_id ? (perMap[u.person_id] || `#${u.person_id}`) : "");
                const bDirect = u.branch_name || (u.branch_id ? (brMap[u.branch_id] || `#${u.branch_id}`) : "");
                const bVia = u.person_branch_name || "";
                const branchCell = bDirect
                  ? `🏛 ${esc(bDirect)}`
                  : (bVia ? `🏛 ${esc(bVia)} <span class="muted" style="font-size:11px">(عبر الشخص)</span>` : `<span class="muted">—</span>`);
                const lastLogin = u.last_login ? String(u.last_login).slice(0, 16).replace("T", " ") : "—";
                return `
                <tr>
                  <td><strong>${esc(u.username)}</strong></td>
                  <td>${esc(u.full_name)}</td>
                  <td>${esc(u.role_label)}</td>
                  <td style="font-size:12px">${pName ? `👤 ${esc(pName)}` : `<span class="muted">—</span>`}</td>
                  <td style="font-size:12px">${branchCell}</td>
                  <td><span class="badge ${u.is_active ? "badge-success" : "badge-neutral"}">${u.is_active ? "نشط" : "معطّل"}</span></td>
                  <td style="font-size:12px" class="muted">${esc(lastLogin)}</td>
                  <td>${u.is_commander ? `<span class="badge badge-info">⭐ القائد</span>` : `<span class="muted">—</span>`}</td>
                  <td>
                    <div class="actions-row">
                      <button class="btn btn-sm btn-primary edit-user-btn" data-idx="${idx}">✏️ تعديل / ربط</button>
                      <button class="btn btn-sm btn-secondary toggle-user-btn" data-id="${u.id}" data-active="${u.is_active ? "0" : "1"}">${u.is_active ? "تعطيل" : "تفعيل"}</button>
                    </div>
                  </td>
                </tr>
              `;
              }).join("")}
            </tbody>
          </table>
        </div>
      </div>

      <div class="card">
        <h3 style="margin-top:0">🔤 إعدادات الخط وحجم العرض</h3>
        <form id="inline-font-form" class="actions-row" style="flex-wrap:wrap;gap:12px">
          <label class="field" style="min-width:180px">
            <span>حجم الخط: <strong id="inl-font-val">${esc(curFontSize)}</strong>px</span>
            <input type="range" name="font_size" id="inl-font-range" min="11" max="20" step="1" value="${esc(curFontSize)}" />
          </label>
          <label class="field" style="min-width:200px">
            <span>نوع الخط</span>
            <select name="font_family">
              <option value='"Cairo", "Segoe UI", Tahoma, Arial, sans-serif' ${curFontFam.includes("Cairo") ? "selected" : ""}>Cairo / الافتراضي</option>
              <option value='Tahoma, Arial, sans-serif' ${curFontFam.startsWith("Tahoma") ? "selected" : ""}>Tahoma (كلاسيكي)</option>
              <option value='"Segoe UI", Arial, sans-serif' ${curFontFam.startsWith('"Segoe UI"') ? "selected" : ""}>Segoe UI</option>
              <option value='Arial, sans-serif' ${curFontFam.startsWith("Arial") ? "selected" : ""}>Arial</option>
            </select>
          </label>
          <button type="submit" class="btn btn-success btn-sm" style="align-self:end">✔ حفظ وتطبيق الخط</button>
        </form>
      </div>
    `;

    $("#btn-users-refresh", root).addEventListener("click", () => renderUsersPage(root));
    const inlRng = $("#inl-font-range", root);
    inlRng?.addEventListener("input", () => { $("#inl-font-val", root).textContent = inlRng.value; });
    $("#inline-font-form", root)?.addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      try {
        localStorage.setItem("cs_font_size", String(fd.get("font_size") || "14"));
        localStorage.setItem("cs_font_family", String(fd.get("font_family") || '"Cairo", "Segoe UI", Tahoma, Arial, sans-serif'));
      } catch (_) {}
      applySavedFont();
      toast("تم حفظ وتطبيق الخط.", "success");
    });

    $("#btn-new-user", root).addEventListener("click", () => {
      openModal("إضافة مستخدم جديد", `
        <form id="new-user-form" class="form-stack">
          <div class="form-grid">
            <label class="field"><span>اسم المستخدم</span><input name="username" required /></label>
            <label class="field"><span>الاسم الكامل</span><input name="full_name" required /></label>
            <label class="field"><span>كلمة المرور (8 أحرف: حروف وأرقام)</span><input name="password" type="password" required minlength="8" /></label>
            <label class="field"><span>الدور</span>
              <select name="role">
                <option value="viewer">مشاهد</option>
                <option value="editor">محرر</option>
                <option value="admin">مدير النظام</option>
              </select>
            </label>
            <label class="field"><span>ربط بشخص (اختياري)</span>
              <select name="person_id">
                <option value="">— غير مربوط —</option>
                ${lks.persons.map((p) => `<option value="${p.id}">${esc(p.label || p.name)}</option>`).join("")}
              </select>
            </label>
            <label class="field"><span>ربط بفرع (اختياري)</span>
              <select name="branch_id">
                <option value="">— غير مربوط —</option>
                ${lks.branches.map((b) => `<option value="${b.id}">${esc(b.name)}</option>`).join("")}
              </select>
            </label>
          </div>
          <button class="btn btn-primary" type="submit">إنشاء المستخدم</button>
        </form>
      `);
      $("#new-user-form", modal).addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        try {
          await api("/api/users", {
            method: "POST",
            body: {
              username: fd.get("username"),
              full_name: fd.get("full_name"),
              password: fd.get("password"),
              role: fd.get("role"),
              person_id: fd.get("person_id") ? Number(fd.get("person_id")) : null,
              branch_id: fd.get("branch_id") ? Number(fd.get("branch_id")) : null,
            },
          });
          toast("تم إنشاء المستخدم.", "success");
          closeModal();
          renderUsersPage(root);
        } catch (ex) { toast(ex.message, "error"); }
      });
    });

    $$(".edit-user-btn", root).forEach((b) => b.addEventListener("click", () => {
      const u = usersData.rows[Number(b.dataset.idx)];
      openModal(`تعديل وربط الحساب — ${u.username}`, `
        <form id="edit-user-form" class="form-stack">
          <div class="form-grid">
            <label class="field"><span>اسم المستخدم</span><input name="username" required value="${esc(u.username)}" /></label>
            <label class="field"><span>الاسم الكامل</span><input name="full_name" required value="${esc(u.full_name)}" /></label>
            <label class="field"><span>الدور</span>
              <select name="role">
                <option value="viewer" ${u.role === "viewer" ? "selected" : ""}>مشاهد</option>
                <option value="editor" ${u.role === "editor" ? "selected" : ""}>محرر</option>
                <option value="admin" ${u.role === "admin" ? "selected" : ""}>مدير النظام</option>
              </select>
            </label>
            <label class="field"><span>إعادة تعيين كلمة المرور (اختياري)</span><input name="new_password" type="password" minlength="8" placeholder="اتركه فارغاً للإبقاء على الحالية" /></label>
            <label class="field"><span>ربط الحساب بشخص</span>
              <select name="person_id">
                <option value="">— غير مربوط —</option>
                ${lks.persons.map((p) => `<option value="${p.id}" ${u.person_id === p.id ? "selected" : ""}>${esc(p.label || p.name)}</option>`).join("")}
              </select>
            </label>
            <label class="field"><span>ربط الحساب بفرع</span>
              <select name="branch_id">
                <option value="">— غير مربوط —</option>
                ${lks.branches.map((br) => `<option value="${br.id}" ${u.branch_id === br.id ? "selected" : ""}>${esc(br.name)}</option>`).join("")}
              </select>
            </label>
          </div>
          <label class="check-field"><input type="checkbox" name="is_commander" ${u.is_commander ? "checked" : ""} /> تعيين كحساب القائد (CO)</label>
          <div class="actions-row" style="justify-content:flex-end">
            <button type="button" id="btn-eu-cancel" class="btn btn-ghost">إلغاء</button>
            <button type="submit" class="btn btn-primary">حفظ التعديلات</button>
          </div>
        </form>
      `);
      $("#btn-eu-cancel", modal).addEventListener("click", closeModal);
      $("#edit-user-form", modal).addEventListener("submit", async (e) => {
        e.preventDefault();
        const fd = new FormData(e.target);
        const body = {
          username: String(fd.get("username") || "").trim(),
          full_name: String(fd.get("full_name") || "").trim(),
          role: String(fd.get("role") || u.role),
          person_id: fd.get("person_id") ? Number(fd.get("person_id")) : null,
          branch_id: fd.get("branch_id") ? Number(fd.get("branch_id")) : null,
          is_commander: fd.get("is_commander") === "on",
        };
        const np = String(fd.get("new_password") || "");
        if (np) body.new_password = np;
        try {
          await api(`/api/users/${u.id}`, { method: "PUT", body });
          toast("تم تحديث بيانات المستخدم.", "success");
          closeModal();
          await bootstrap();
        } catch (ex) { toast(ex.message, "error"); }
      });
    }));

    $$(".toggle-user-btn", root).forEach((b) => b.addEventListener("click", async () => {
      try {
        await api(`/api/users/${b.dataset.id}`, { method: "PUT", body: { is_active: b.dataset.active === "1" } });
        renderUsersPage(root);
      } catch (ex) { toast(ex.message, "error"); }
    }));
  }

  async function renderAuditPage(root) {
    const ap = new URLSearchParams({ limit: "250" });
    if (auditFilter.text) ap.set("text", auditFilter.text);
    if (auditFilter.date_from) ap.set("date_from", auditFilter.date_from);
    if (auditFilter.date_to) ap.set("date_to", auditFilter.date_to);

    const auditData = await api(`/api/audit?${ap.toString()}`);

    root.innerHTML = `
      <div class="dash-header">
        <div>
          <h2 style="margin:0">سجل التدقيق <span class="badge badge-info">${auditData.rows.length}</span></h2>
          <div class="dash-sub">سجل موثّق وموقّع إلكترونياً لجميع العمليات الأمنية والتعديلات داخل النظام</div>
        </div>
        <div class="actions-row" style="flex-wrap:wrap">
          <button id="btn-audit-refresh" class="btn btn-secondary btn-sm">تحديث</button>
          ${can("view_audit") ? `<button id="btn-audit-verify" class="btn btn-secondary btn-sm">🛡️ التحقق من سلامة السجل</button>` : ""}
          ${can("view_audit") ? `<a class="btn btn-secondary btn-sm" href="${authedUrl(`/api/audit/export-excel?${ap.toString()}`)}">📊 تصدير إلى Excel</a>` : ""}
        </div>
      </div>

      <div id="audit-verify-result"></div>

      <form id="audit-filter-form" class="filter-bar">
        <input type="search" name="text" value="${esc(auditFilter.text)}" placeholder="بحث بالمستخدم أو الإجراء أو التفاصيل..." />
        <input type="date" name="date_from" value="${esc(auditFilter.date_from)}" title="من تاريخ" />
        <input type="date" name="date_to" value="${esc(auditFilter.date_to)}" title="إلى تاريخ" />
        <button type="submit" class="btn btn-primary btn-sm">تصفية</button>
        <button type="button" id="btn-audit-reset" class="btn btn-ghost btn-sm">مسح</button>
      </form>

      <div class="table-wrap">
        <table>
          <thead><tr><th>الوقت</th><th>المستخدم</th><th>الإجراء</th><th>النوع</th><th>التفاصيل</th></tr></thead>
          <tbody>
            ${auditData.rows.length ? auditData.rows.map((a) => `
              <tr>
                <td>${esc(a.timestamp)}</td>
                <td>${esc(a.username)}</td>
                <td><span class="badge badge-neutral">${esc(a.action)}</span></td>
                <td>${esc(a.entity)} #${esc(a.entity_id ?? "")}</td>
                <td style="max-width:420px;overflow:hidden;text-overflow:ellipsis">${esc(a.details)}</td>
              </tr>
            `).join("") : `<tr><td colspan="5" class="empty-cell">لا توجد سجلات مطابقة.</td></tr>`}
          </tbody>
        </table>
      </div>
    `;

    $("#btn-audit-refresh", root).addEventListener("click", () => renderAuditPage(root));
    $("#audit-filter-form", root).addEventListener("submit", (e) => {
      e.preventDefault();
      const fd = new FormData(e.target);
      auditFilter.text = String(fd.get("text") || "").trim();
      auditFilter.date_from = String(fd.get("date_from") || "");
      auditFilter.date_to = String(fd.get("date_to") || "");
      renderAuditPage(root);
    });
    $("#btn-audit-reset", root).addEventListener("click", () => {
      Object.assign(auditFilter, { text: "", date_from: "", date_to: "" });
      renderAuditPage(root);
    });
    $("#btn-audit-verify", root)?.addEventListener("click", async () => {
      try {
        const res = await api("/api/audit/verify");
        const box = $("#audit-verify-result", root);
        if (box) {
          box.innerHTML = res.ok
            ? `<div class="badge badge-success" style="display:block;padding:8px 12px;margin-bottom:10px">🛡️ سجل العمليات سليم 100% — تم التحقق من ${res.verified_rows} / ${res.chained_rows} سطر موقّع (إجمالي السجل: ${res.total_audit_rows}). لا يوجد أي تلاعب.</div>`
            : `<div class="badge badge-danger" style="display:block;padding:8px 12px;margin-bottom:10px">⚠️ تنبيه أمني: تم اكتشاف ${res.issues_count} خلل في سلسلة سلامة سجل العمليات!</div>`;
        }
        toast(res.ok ? "سجل العمليات سليم تماماً." : "تم اكتشاف تلاعب محتمل في سجل العمليات!", res.ok ? "success" : "error");
      } catch (ex) { toast(ex.message, "error"); }
    });
  }

  bootstrap().catch((ex) => toast(ex.message, "error"));
})();
