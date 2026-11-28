/* ============================================================
   FEAMS - live password rules + strength meter
   Usage:
     const rules = PasswordRules.attach({
       input:   document.getElementById("newPassword"),
       confirm: document.getElementById("confirmPassword"),   // optional
       current: document.getElementById("currentPassword"),   // optional
       mount:   document.getElementById("pwRules"),
       username: "EMP001"                                      // optional, or a function
     });
     rules.problem()  -> "" when the password is acceptable, else a message
   The server checks the same rules again.
   ============================================================ */
(function () {
  const MIN_LENGTH = 8;
  const SPECIAL = /[^A-Za-z0-9\s]/;

  const RULES = [
    { id: "len",     text: `At least ${MIN_LENGTH} characters`,            test: p => p.length >= MIN_LENGTH },
    { id: "upper",   text: "One uppercase letter (A-Z)",                   test: p => /[A-Z]/.test(p) },
    { id: "lower",   text: "One lowercase letter (a-z)",                   test: p => /[a-z]/.test(p) },
    { id: "number",  text: "One number (0-9)",                             test: p => /[0-9]/.test(p) },
    { id: "special", text: "One special character (!@#$%&*)",    test: p => SPECIAL.test(p) }
  ];

  const LEVELS = [
    { name: "Too weak", color: "#d6303a" },
    { name: "Weak",     color: "#d6303a" },
    { name: "Fair",     color: "#f39200" },
    { name: "Good",     color: "#1fa6a0" },
    { name: "Strong",   color: "#1f9d55" }
  ];

  function injectStyles() {
    if (document.getElementById("pwr-styles")) return;
    const css = `
    .pwr { margin: 2px 0 16px; padding: 14px 16px 12px; border-radius: 14px;
           background: linear-gradient(160deg, #f7fbfc 0%, #eef6f7 100%);
           border: 1px solid #d5e6e8; border-left: 5px solid var(--brand-orange, #f39200);
           box-shadow: 0 6px 18px rgba(18, 64, 79, 0.08); }
    .pwr-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; }
    .pwr-title { font-size: 0.78rem; font-weight: 800; letter-spacing: 0.06em; text-transform: uppercase;
                 color: var(--brand-navy, #12404f); display: flex; align-items: center; gap: 7px; }
    .pwr-title svg { width: 16px; height: 16px; fill: none; stroke: var(--brand-orange, #f39200);
                     stroke-width: 2.2; stroke-linecap: round; stroke-linejoin: round; }
    .pwr-level { font-size: 0.8rem; font-weight: 800; color: #94a3b8; transition: color .25s; }
    .pwr-meter { display: grid; grid-template-columns: repeat(4, 1fr); gap: 5px; margin-bottom: 12px; }
    .pwr-seg { height: 7px; border-radius: 99px; background: #dbe6e8; overflow: hidden; position: relative; }
    .pwr-seg::after { content: ""; position: absolute; inset: 0; border-radius: 99px; background: var(--c, #dbe6e8);
                      transform: scaleX(0); transform-origin: left; transition: transform .35s ease, background .25s; }
    .pwr-seg.on::after { transform: scaleX(1); }
    .pwr-list { list-style: none; margin: 0; padding: 0; display: grid; grid-template-columns: 1fr 1fr; gap: 7px 14px; }
    .pwr-item { display: flex; align-items: center; gap: 9px; font-size: 0.82rem; color: #64748b;
                transition: color .2s; line-height: 1.25; }
    .pwr-item.wide { grid-column: 1 / -1; }
    .pwr-dot { flex: 0 0 20px; width: 20px; height: 20px; border-radius: 50%; display: grid; place-items: center;
               border: 2px solid #c3d3d6; background: #fff; transition: all .25s; }
    .pwr-dot svg { width: 12px; height: 12px; fill: none; stroke: #fff; stroke-width: 3.2;
                   stroke-linecap: round; stroke-linejoin: round; opacity: 0; transform: scale(.4); transition: all .25s; }
    .pwr-item.ok { color: #14532d; font-weight: 600; }
    .pwr-item.ok .pwr-dot { background: #1f9d55; border-color: #1f9d55; animation: pwr-pop .35s ease; }
    .pwr-item.ok .pwr-dot svg { opacity: 1; transform: scale(1); }
    .pwr-item.bad { color: #a8151e; }
    .pwr-item.bad .pwr-dot { border-color: #d6303a; }
    @keyframes pwr-pop { 0% { transform: scale(.7); } 60% { transform: scale(1.18); } 100% { transform: scale(1); } }
    @media (max-width: 480px) { .pwr-list { grid-template-columns: 1fr; } }
    @media (prefers-reduced-motion: reduce) { .pwr *, .pwr *::after { animation: none !important; transition: none !important; } }`;
    const style = document.createElement("style");
    style.id = "pwr-styles";
    style.textContent = css;
    document.head.appendChild(style);
  }

  const CHECK = '<svg viewBox="0 0 24 24" aria-hidden="true"><polyline points="20 6 9 17 4 12"/></svg>';
  const SHIELD = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></svg>';

  function attach(options) {
    injectStyles();

    const input = options.input;
    const confirm = options.confirm || null;
    const current = options.current || null;
    const mount = options.mount;
    const nameOf = () => String(typeof options.username === "function" ? options.username() : (options.username || ""));

    const extra = [];
    if (confirm) extra.push({ id: "match", text: "Both passwords match", wide: true,
      test: p => p.length > 0 && p === confirm.value });
    if (current) extra.push({ id: "diff", text: "Different from your current password", wide: true,
      test: p => p.length > 0 && p !== current.value });

    const all = RULES.concat(extra);

    mount.innerHTML = `
      <div class="pwr" role="group" aria-label="Password requirements">
        <div class="pwr-head">
          <span class="pwr-title">${SHIELD} Password strength</span>
          <span class="pwr-level" aria-live="polite">Start typing</span>
        </div>
        <div class="pwr-meter" aria-hidden="true">
          <span class="pwr-seg"></span><span class="pwr-seg"></span><span class="pwr-seg"></span><span class="pwr-seg"></span>
        </div>
        <ul class="pwr-list">
          ${all.map(r => `<li class="pwr-item${r.wide ? " wide" : ""}" data-rule="${r.id}"><span class="pwr-dot">${CHECK}</span><span>${r.text}</span></li>`).join("")}
        </ul>
      </div>`;

    const level = mount.querySelector(".pwr-level");
    const segs = mount.querySelectorAll(".pwr-seg");
    let touched = false;

    function state() {
      const p = input.value;
      const results = {};
      all.forEach(r => { results[r.id] = !!r.test(p); });
      return { p, results };
    }

    function score(p, results) {
      if (!p) return 0;
      const passed = RULES.filter(r => results[r.id]).length;     // 0..5
      let s = passed <= 2 ? 1 : passed === 3 ? 2 : passed === 4 ? 3 : 3;
      if (passed === RULES.length) s = p.length >= 12 ? 4 : 3;
      if (passed === RULES.length && p.length >= 10) s = Math.max(s, 3);
      return s;
    }

    function render() {
      const { p, results } = state();
      all.forEach(r => {
        const el = mount.querySelector(`[data-rule="${r.id}"]`);
        const good = results[r.id];
        el.classList.toggle("ok", good);
        // Only shout in red once the person has started typing in that box.
        const watching = (r.id === "match" || r.id === "diff") ? (confirm && confirm.value.length > 0 && p.length > 0) || (current && current.value.length > 0 && p.length > 0) : (touched && p.length > 0);
        el.classList.toggle("bad", !good && !!watching);
      });

      const s = score(p, results);
      const lv = LEVELS[s];
      level.textContent = p ? lv.name : "Start typing";
      level.style.color = p ? lv.color : "#94a3b8";
      segs.forEach((seg, i) => {
        seg.classList.toggle("on", i < s);
        seg.style.setProperty("--c", lv.color);
      });
    }

    [input, confirm, current].forEach(el => {
      if (!el) return;
      el.addEventListener("input", () => { if (el === input) touched = true; render(); });
    });
    render();

    return {
      refresh: render,
      problem() {
        const { p, results } = state();
        for (const r of RULES) {
          if (!results[r.id]) return `Password rule not met: ${r.text.toLowerCase()}.`;
        }
        const u = nameOf().toLowerCase();
        if (u && p.toLowerCase() === u) return "Your password cannot be the same as your ID.";
        if (current && p === current.value) return "New password must be different from the current password.";
        if (confirm && p !== confirm.value) return "The two passwords do not match.";
        return "";
      }
    };
  }

  window.PasswordRules = { attach, MIN_LENGTH };
})();
