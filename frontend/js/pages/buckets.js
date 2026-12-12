/* 分片完整性台 · 桶册登记（含桶册登记策略附页 · 同键重开槽位） */
(function () {
  const api = "/api/buckets";
  const title = "桶册登记";
  const TARGET_KEY = "reports/2026/daily.bin";
  let cooldownPoll = null;

  async function refresh() {
    const rows = await OS.get(api);
    OS.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "bucket_code"]);
    const sum = await OS.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
    const chk = await OS.get(api + "/checks");
    document.getElementById("checks-box").textContent = "已跑 " + chk.checks + " 项核对\n" + (chk.sample || []).join("\n");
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

    // 桶册登记策略附页：与分片会话列表共用同一冷却事实源，但走本页路由
    const reopenBtn = document.getElementById("btn-reopen-bucket");
    const outEl = document.getElementById("policy-reopen-out");
    OS.bindReopenButton(reopenBtn, {
      url: "/api/buckets/reopen",
      key: TARGET_KEY,
      bucket: "BKT-HOT",
      out: outEl,
      after: async () => {
        await refresh();
        if (cooldownPoll) await cooldownPoll.refresh();
      }
    });
    cooldownPoll = OS.startCooldownPoll(document.getElementById("policy-cooldown"), {
      key: TARGET_KEY,
      surface: "buckets",
      onView: (view) => {
        const locked = !!view.cooldown_locked;
        const readonly = OS.user && OS.user.role !== "dispatcher";
        if (reopenBtn) {
          reopenBtn.disabled = locked || !!readonly;
          reopenBtn.textContent = locked
            ? "策略附页重开被冷却锁定 · 剩余 " + view.remaining_seconds + " 秒"
            : "策略附页放行重开（冷却已归零）";
        }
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
