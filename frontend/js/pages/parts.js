/* 分片完整性台 · 分片落盘（含落盘进度对账 · 下一轮准备态） */
(function () {
  const api = "/api/parts";
  const title = "分片落盘";
  const TARGET_KEY = "reports/2026/daily.bin";
  let progressTimer = null;

  async function refresh() {
    const rows = await OS.get(api);
    OS.renderTable(document.getElementById("data-table"), rows.items || [], ["id", "status", "part_no"]);
    const sum = await OS.get(api + "/summary");
    document.getElementById("summary-box").textContent = JSON.stringify(sum, null, 2);
    const chk = await OS.get(api + "/checks");
    document.getElementById("checks-box").textContent = "已跑 " + chk.checks + " 项核对\n" + (chk.sample || []).join("\n");
  }

  async function loadProgress(verbose) {
    const box = document.getElementById("parts-progress");
    const out = document.getElementById("parts-progress-out");
    try {
      const p = await OS.get("/api/parts/progress?object_key=" + encodeURIComponent(TARGET_KEY));
      OS.renderProgressBox(box, p);
      const reopenBtn = document.getElementById("btn-reopen-parts");
      const locked = !!p.next_round.locked;
      const readonly = OS.user && OS.user.role !== "dispatcher";
      if (reopenBtn) {
        reopenBtn.disabled = locked || !!readonly;
        reopenBtn.textContent = locked
          ? "下一轮准备锁定 · 冷却剩余 " + p.remaining_seconds + " 秒"
          : "同键申请重开（冷却已归零）";
      }
      if (verbose && out) {
        const rec = await OS.get("/api/reopen/reconcile?object_key=" + encodeURIComponent(TARGET_KEY));
        out.textContent = JSON.stringify(p, null, 2) + "\n\n===== 三方对账 =====\n" + JSON.stringify(rec, null, 2);
      }
      return p;
    } catch (ex) {
      if (box) box.textContent = "进度加载失败：" + (ex.message || ex);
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
        const declared = document.getElementById("probe-size").value.trim();
        const body = {
          part_number: document.getElementById("probe-no").value.trim(),
          hex: document.getElementById("probe-hex").value.trim(),
          is_last: document.getElementById("probe-last").value.trim() === "1"
        };
        if (declared) body.declared_size = Number(declared);
        const out = await OS.post("/api/shard/accept", body);
        document.getElementById("probe-out").textContent = JSON.stringify(out, null, 2);
      } catch (ex) { OS.flash(ex, true); }
    };

    // 落盘进度对账：手动对账输出三方账实报告
    const reconcileBtn = document.getElementById("btn-progress-reconcile");
    if (reconcileBtn) {
      reconcileBtn.onclick = () => loadProgress(true).then(() => OS.flash("落盘进度对账完成", false))
        .catch((err) => OS.flash(err, true));
    }
    // 本页同键重开入口：与另两面同闸，冷却期后端整单驳回、按钮同步锁定
    OS.bindReopenButton(document.getElementById("btn-reopen-parts"), {
      url: "/api/parts/reopen",
      key: TARGET_KEY,
      bucket: "BKT-HOT",
      out: document.getElementById("parts-progress-out"),
      after: async () => {
        await refresh();
        await loadProgress(false);
      }
    });
    // 每秒刷新进度卡，剩余秒数与另两面同源同值；冷却期 prelight 恒 false
    loadProgress(false).catch(() => {});
    progressTimer = setInterval(() => { loadProgress(false).catch(() => {}); }, 1000);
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
