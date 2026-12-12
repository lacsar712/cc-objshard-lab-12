/* 分片完整性台 · 分片会话 */
(function () {
  const api = "/api/sessions";
  const title = "分片会话";
  const TARGET_KEY = "reports/2026/daily.bin";
  let cooldownPoll = null;
  let stateKeys = {};

  function writable() {
    return !OS.user || OS.user.role === "dispatcher";
  }

  function renderSessionTable(rows) {
    const el = document.getElementById("data-table");
    if (!el) return;
    if (!rows || !rows.length) { el.innerHTML = '<p class="muted">暂无数据</p>'; return; }
    const prefer = ["id", "status", "session_no", "bucket_code", "object_key"];
    const keys = [...new Set([...prefer, ...Object.keys(rows[0])])];
    el.innerHTML = "<table><thead><tr>" +
      keys.map((key) => "<th>" + key + "</th>").join("") +
      "<th>重开</th></tr></thead><tbody>" +
      rows.map((row) => {
        const cells = keys.map((key) => {
          if (key === "status") return "<td>" + OS.chipForStatus(row[key]) + "</td>";
          return "<td>" + (row[key] ?? "") + "</td>";
        }).join("");
        const key = String(row.object_key || "");
        const canReopen = !!key;
        const lockedView = stateKeys[key];
        const locked = lockedView ? !!lockedView.cooldown_locked : false;
        const btn = canReopen
          ? '<button type="button" class="btn-row-reopen" data-row-reopen="1" ' +
            'data-row-key="' + OS.escapeHtml(key) + '" ' +
            'data-row-bucket="' + OS.escapeHtml(String(row.bucket_code || "")) + '" ' +
            'data-row-no="' + OS.escapeHtml(String(row.session_no || "")) + '" ' +
            (locked || !writable() ? "disabled" : "") + ">" +
            (locked ? "冷却" + Number(lockedView.remaining_seconds || 0) + "s" : "重开") + "</button>"
          : '<span class="muted">—</span>';
        return "<tr>" + cells + "<td>" + btn + "</td></tr>";
      }).join("") + "</tbody></table>";
  }

  async function refresh() {
    const rows = await OS.get(api);
    renderSessionTable(rows.items || []);
    const sum = await OS.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
    const chk = await OS.get(api + "/checks");
    document.getElementById("checks-box").textContent = "已跑 " + chk.checks + " 项核对\n" + (chk.sample || []).join("\n");
  }

  async function postReopen(url, body, outEl) {
    if (outEl) outEl.textContent = "提交中…";
    try {
      const data = await OS.post(url, body);
      if (outEl) outEl.textContent = JSON.stringify(data, null, 2);
      if (data && data.status === "失败") {
        OS.flash(data.reason || "冷却期拒绝重开", true);
      } else {
        OS.flash("分片会话重开已落库：" + (data.session_no || ""), false);
      }
      await refresh();
      if (cooldownPoll) await cooldownPoll.refresh();
      return data;
    } catch (ex) {
      if (outEl) outEl.textContent = String(ex && ex.message ? ex.message : ex);
      OS.flash(ex, true);
      if (cooldownPoll) await cooldownPoll.refresh();
      throw ex;
    }
  }

  function bind() {
    OS.wireChrome();
    document.getElementById("btn-refresh").onclick = () => refresh().catch((err) => OS.flash(err, true));
    document.getElementById("action-form").onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        const fd = new FormData(ev.target);
        const body = {};
        fd.forEach((value, key) => { body[key] = value; });
        await OS.post(api, body);
        OS.flash(title + "已写入", false);
        ev.target.reset();
        await refresh();
      } catch (ex) { OS.flash(ex, true); }
    };
    document.getElementById("btn-cross").onclick = async () => {
      try {
        const ref = document.getElementById("cross-ref").value.trim();
        const out = await OS.get("/api/gate/snapshot?ref=" + encodeURIComponent(ref));
        document.getElementById("cross-out").textContent = JSON.stringify(out, null, 2);
        OS.renderReadiness(document.getElementById("readiness-box"), out.readiness);
      } catch (ex) { OS.flash(ex, true); }
    };

    const bp = document.getElementById("btn-probe");
    if (bp) bp.onclick = async () => {
      try {
        const raw = document.getElementById("probe-json").value.trim();
        const body = raw ? JSON.parse(raw) : {};
        const out = await OS.post("/api/shard/probe", body);
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { OS.flash(ex, true); }
    };

    // 列表行内重开（事件委托，表格每次重绘后依然有效）
    const tableEl = document.getElementById("data-table");
    tableEl.addEventListener("click", async (ev) => {
      const btn = ev.target.closest("[data-row-reopen]");
      if (!btn || btn.disabled) return;
      const body = { bucket: btn.dataset.rowBucket, object_key: btn.dataset.rowKey };
      btn.disabled = true;
      try {
        await postReopen("/api/sessions/reopen", body, document.getElementById("reopen-out"));
      } catch (_) { /* flash 已处理 */ }
    });

    // 顶部主重开按钮：状态由共享轮询驱动，冷却中禁用并显示一致剩余秒数
    const mainBtn = document.getElementById("btn-reopen-session");
    OS.bindReopenButton(mainBtn, {
      url: "/api/sessions/reopen",
      key: TARGET_KEY,
      bucket: "BKT-HOT",
      out: document.getElementById("reopen-out"),
      after: async () => {
        await refresh();
        if (cooldownPoll) await cooldownPoll.refresh();
      }
    });

    const box = document.getElementById("reopen-cooldown");
    cooldownPoll = OS.startCooldownPoll(box, {
      key: TARGET_KEY,
      surface: "sessions",
      onView: (view, st) => {
        stateKeys = (st && st.keys) || {};
        const locked = !!view.cooldown_locked;
        if (mainBtn) {
          mainBtn.disabled = locked || !writable();
          mainBtn.textContent = locked
            ? "冷却锁定 · 剩余 " + view.remaining_seconds + " 秒"
            : "重开同键会话（已放行）";
        }
        // 同步行内按钮的冷却禁用态与秒数
        tableEl.querySelectorAll("[data-row-reopen]").forEach((b) => {
          const kv = stateKeys[b.dataset.rowKey];
          const lk = kv ? !!kv.cooldown_locked : false;
          b.disabled = lk || !writable();
          b.textContent = lk ? "冷却" + Number(kv.remaining_seconds || 0) + "s" : "重开";
        });
      }
    });
  }
  function start() {
    bind();
    setTimeout(async () => {
      try { await OS.boot(title); await refresh(); }
      catch (err) { OS.flash(err, true); }
    }, 40);
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
