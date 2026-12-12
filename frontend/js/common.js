window.OS = {
  tokenKey: "objshard_token",
  getToken() {
    try { return sessionStorage.getItem(this.tokenKey) || ""; } catch (_) { return ""; }
  },
  setToken(token) {
    try {
      if (token) sessionStorage.setItem(this.tokenKey, token);
      else sessionStorage.removeItem(this.tokenKey);
    } catch (_) {}
  },
  headers(extra) {
    const h = Object.assign({}, extra || {});
    const token = this.getToken();
    if (token) h["X-Objshard-Token"] = token;
    return h;
  },
  wireChrome() {
    const btn = document.getElementById("btn-logout");
    if (btn && !btn.dataset.bound) {
      btn.dataset.bound = "1";
      btn.onclick = async () => {
        try { await this.post("/api/logout", {}); } catch (_) {}
        this.setToken("");
        location.href = "/login";
      };
    }
    document.querySelectorAll("nav.os-top a").forEach((a) => {
      const href = a.getAttribute("href") || "";
      if (location.pathname.endsWith(href)) a.classList.add("active");
    });
  },
  chipForStatus(st) {
    const s = String(st || "");
    if (["缺口", "摘要不符", "尺寸越界", "已中止", "已过期", "失败"].some((x) => s.indexOf(x) >= 0)) {
      return '<span class="chip warn">' + s + "</span>";
    }
    if (["已签发", "已合并", "已核对", "已完成", "策略生效", "待出站"].some((x) => s.indexOf(x) >= 0)) {
      return '<span class="chip ok">' + s + "</span>";
    }
    return '<span class="chip">' + s + "</span>";
  },
  async boot(title) {
    this.wireChrome();
    let me = null;
    try { me = await this.get("/api/me"); } catch (_) { me = null; }
    if (!me || !me.user) { location.href = "/login"; return; }
    this.user = me.user;
    const banner = document.getElementById("session-banner");
    if (banner) banner.textContent = me.user.username + " · " + me.user.role + (title ? " · " + title : "");
    if (me.user.role !== "dispatcher") {
      document.querySelectorAll("[data-write-only]").forEach((el) => {
        el.style.opacity = "0.55";
        el.querySelectorAll("input,button,select,textarea").forEach((node) => { node.disabled = true; });
      });
    }
    this.renderChainHint();
  },
  renderChainHint() {
    const box = document.getElementById("triage-hint");
    if (!box) return;
    this.get("/api/gate/triage").then((data) => {
      if (!data.items || !data.items.length) {
        box.innerHTML = '<span class="chip ok">当前无阻断提示</span>';
        return;
      }
      box.innerHTML = "<p class=\"muted\">共 " + data.count + " 条</p><ul>" +
        data.items.slice(0, 12).map((item) => "<li>" + this.chipForStatus(item.kind) + " " + item.ref + " · " + item.text + "</li>").join("") +
        "</ul>";
    }).catch((err) => { box.textContent = err.message || String(err); });
  },
  renderReadiness(el, readiness) {
    if (!el || !readiness) return;
    el.innerHTML = "<p>" + (readiness.summary_zh || "") + "</p>" + (readiness.checks || []).map((item) =>
      '<div class="chip ' + (item.ok ? "ok" : "warn") + '">' + item.title + (item.ok ? " 可继续" : " 阻断") + "</div> <span class=\"muted\">" + item.detail + "</span><br/>"
    ).join("");
  },
  async get(url) {
    const r = await fetch(url, { credentials: "same-origin", headers: this.headers() });
    if (r.status === 401) { this.setToken(""); location.href = "/login"; throw new Error("未登录"); }
    return r.json();
  },
  async post(url, body) {
    const r = await fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: this.headers({ "Content-Type": "application/json" }),
      body: JSON.stringify(body || {})
    });
    const data = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(data.error || data.reason || ("HTTP " + r.status));
    return data;
  },
  async api(method, url, body) {
    if (method === "GET") return this.get(url);
    const data = await this.post(url, body);
    if (data.token) this.setToken(data.token);
    return data;
  },
  renderTable(el, rows, prefer) {
    if (!el) return;
    if (!rows || !rows.length) { el.innerHTML = "<p class=\"muted\">暂无数据</p>"; return; }
    const keys = prefer && prefer.length ? [...new Set([...prefer, ...Object.keys(rows[0])])] : Object.keys(rows[0]);
    el.innerHTML = "<table><thead><tr>" + keys.map((key) => "<th>" + key + "</th>").join("") + "</tr></thead><tbody>" +
      rows.map((row) => "<tr>" + keys.map((key) => {
        if (key === "status") return "<td>" + OS.chipForStatus(row[key]) + "</td>";
        return "<td>" + (row[key] ?? "") + "</td>";
      }).join("") + "</tr>").join("") + "</tbody></table>";
  },
  flash(msg, err) {
    const bar = document.getElementById("flash-bar");
    if (!bar) { alert(msg); return; }
    bar.classList.remove("hidden");
    bar.classList.toggle("err", !!err);
    bar.textContent = String(msg && msg.message ? msg.message : msg);
  },
  escapeHtml(value) {
    return String(value == null ? "" : value)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  },
  /* 三页共用的防重放冷却状态卡：数值只来自 /api/reopen/state 的同一投影 */
  renderCooldownBox(box, view, opts) {
    if (!box || !view) return;
    const cfg = opts || {};
    const locked = !!view.cooldown_locked;
    const n = Number(view.remaining_seconds || 0);
    const key = view.object_key || cfg.key || "";
    box.className = "cooldown-box " + (locked ? "is-locked" : "is-open");
    box.setAttribute("data-cooldown-surface", cfg.surface || "generic");
    box.setAttribute("data-cooldown-key", key);
    box.setAttribute("data-cooldown-state", locked ? "cooling" : "open");
    box.setAttribute("data-remaining-seconds", String(n));
    box.innerHTML =
      '<div class="cooldown-line">' +
        '<span class="chip ' + (locked ? "warn" : "ok") + '" data-cooldown-chip>' +
          (locked ? "防重放冷却中 · 重开驳回" : "冷却已归零 · 可重开") + "</span>" +
        '<span class="cooldown-count">冷却剩余 <b data-cooldown-remaining>' + n + "</b> 秒</span>" +
        '<span class="muted cooldown-anchor">现行会话：' + this.escapeHtml(view.anchor_session_no || "—") + "</span>" +
      "</div>" +
      '<p class="cooldown-reason" data-cooldown-reason>' + this.escapeHtml(view.reason || "") + "</p>";
  },
  /* 轮询统一快照；三页每秒各取一次同一事实源，剩余秒数保持同值 */
  startCooldownPoll(box, opts) {
    const cfg = Object.assign({ key: "reports/2026/daily.bin", interval: 1000, onView: null }, opts || {});
    let stopped = false;
    let timer = null;
    async function pollOnce() {
      try {
        const st = await OS.get("/api/reopen/state?object_key=" + encodeURIComponent(cfg.key));
        const view = st.target || st;
        OS.renderCooldownBox(box, view, { surface: cfg.surface });
        if (typeof cfg.onView === "function") cfg.onView(view, st);
      } catch (_) { /* 401 已由 OS.get 跳转；其余等下一轮 */ }
    }
    function scheduleNext() {
      timer = setTimeout(async () => {
        await pollOnce();
        if (!stopped) scheduleNext();
      }, cfg.interval);
    }
    // 立即拉一次，之后按“上一次完成 + interval”节拍轮询，避免请求堆积
    pollOnce();
    scheduleNext();
    return {
      // refresh 只补拉一次，绝不再派生一条定时链（重开 after 会调用它）
      refresh: pollOnce,
      stop() { stopped = true; if (timer) clearTimeout(timer); }
    };
  },
  /* 分片落盘进度对账卡：冷却期 next_round.prelight 恒为 false（不预亮） */
  renderProgressBox(box, p) {
    if (!box || !p) return;
    const nr = p.next_round || {};
    const locked = !!nr.locked;
    const prelight = !!nr.prelight;
    const rp = p.round_progress || {};
    const pct = Number(rp.percent || 0);
    const stateClass = prelight ? "ok" : "warn";
    box.className = "progress-box " + (prelight ? "is-prelit" : "is-locked");
    box.setAttribute("data-progress-key", p.object_key || "");
    box.setAttribute("data-progress-state", nr.state || "");
    box.setAttribute("data-progress-prelight", prelight ? "true" : "false");
    box.setAttribute("data-remaining-seconds", String(p.remaining_seconds || 0));
    box.innerHTML =
      '<div class="cooldown-line">' +
        '<span class="chip ' + stateClass + '" data-progress-chip>' + this.escapeHtml(nr.state || "—") + "</span>" +
        '<span class="cooldown-count">冷却剩余 <b data-progress-remaining>' +
          Number(p.remaining_seconds || 0) + "</b> 秒</span>" +
        '<span class="muted">现行会话 <b data-progress-current>' + this.escapeHtml(p.current_session_no || "—") + "</b></span>" +
      "</div>" +
      '<div class="progress-track" aria-label="当前轮落盘进度"><div class="progress-bar" style="width:' + pct + '%"></div></div>' +
      '<p class="muted progress-meta">本轮分片 ' + (rp.part_count || 0) + " / " + (rp.declared_parts || 0) +
        " 片 · 字节合计 " + (rp.byte_total || 0) + " · 进度 " + pct + "% · " +
        (rp.parts_complete ? "片数已齐" : "仍在落盘") + "</p>" +
      '<div class="next-round" data-next-round="' + this.escapeHtml(nr.state || "") + '" data-prelight-badge="' + (prelight ? "true" : "false") + '">' +
        '<span class="chip ' + (prelight ? "ok" : "warn") + '" data-prelight-badge-text>' +
          (prelight ? "下一轮写入准备态：已放行预亮" : "下一轮写入准备态：锁定（不预亮）") + "</span>" +
        '<span class="cooldown-reason" data-progress-reason>' + this.escapeHtml(nr.label || p.reason || "") + "</span>" +
      "</div>" +
      ((p.shadow_sessions && p.shadow_sessions.length)
        ? '<p class="flash err" data-shadow-warn>对账发现 ' + p.shadow_sessions.length +
          " 条冷却期影子新会话，已排除出现行进度：" +
          this.escapeHtml(p.shadow_sessions.map((s) => s.session_no).join(", ")) + "</p>"
        : '<p class="muted" data-shadow-ok>三方对账：会话主行 / 桶册边 / 落盘进度边账实一致，无影子会话。</p>');
  },
  /* 统一的重开按钮行为：业务驳回（200+status失败）与 HTTP 4xx 都就地展示 */
  bindReopenButton(btn, cfg) {
    if (!btn || btn.dataset.reopenBound === "1") return;
    btn.dataset.reopenBound = "1";
    btn.addEventListener("click", async () => {
      const body = Object.assign({ object_key: cfg.key }, cfg.body || {});
      if (cfg.bucket) body.bucket = cfg.bucket;
      btn.disabled = true;
      try {
        const data = await this.post(cfg.url, body);
        if (data && data.status === "失败") {
          this.flash(data.reason || "冷却期拒绝重开", true);
          if (cfg.out) cfg.out.textContent = JSON.stringify(data, null, 2);
          if (cfg.onRejected) cfg.onRejected(data);
        } else {
          this.flash((data && (data.reason || data.message)) || "重开会话已落库", false);
          if (cfg.out) cfg.out.textContent = JSON.stringify(data, null, 2);
          if (cfg.onOpened) cfg.onOpened(data);
        }
      } catch (ex) {
        this.flash(ex, true);
        if (cfg.out) cfg.out.textContent = String(ex && ex.message ? ex.message : ex);
      } finally {
        btn.disabled = false;
        if (typeof cfg.after === "function") {
          try { await cfg.after(); } catch (_) {}
        }
      }
    });
  }
};
OS.wireChrome();
