(() => {
  "use strict";
  const $ = (s) => document.querySelector(s);
  const CATS = ["放音", "录制", "同步", "系统", "存储", "网络"];
  const SEV_ORDER = { blocker: 0, warn: 1, info: 2 };
  const FIX_TITLE = {
    mute_off: "解除静音标记",
    play_cmd_reset: "恢复内置 MI_AO 放音",
    sd_mount: "挂载 SD 卡",
    restart_capd: "重启音频采集进程",
    stop_observiced: "停用 observ 服务",
    time_sync: "联网校时",
    clean_logs: "清理 7 天前日志",
    reboot: "重启设备",
  };
  const FIX_LEVEL = {
    mute_off: "confirm", play_cmd_reset: "confirm", sd_mount: "confirm",
    restart_capd: "confirm", stop_observiced: "confirm", time_sync: "confirm",
    clean_logs: "confirm", reboot: "confirm",
  };
  const DEFAULTS = ["mute_off", "play_cmd_reset", "sd_mount"];
  const EXTRAS = ["restart_capd", "time_sync", "clean_logs", "reboot"];
  const S = { diag: null, pw: "", busy: false, tab: "doctor", inv: null, invPw: "", demo: false, lan: null,
              upg: { pkg: null, dev: null, running: false, bundled: null } };

  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const esc = (v) => String(v == null ? "" : v)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");

  async function get(url) {
    const r = await fetch(url, { cache: "no-store" });
    return r.json();
  }
  async function post(url, body) {
    const r = await fetch(url, {
      method: "POST", headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body || {}),
    });
    return r.json();
  }

  let toastTimer = null;
  function toast(msg) {
    const el = $("#toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  function setConn(state, text) {
    const el = $("#connBadge");
    el.className = "conn" + (state ? " " + state : "");
    el.querySelector("span").textContent = text;
  }

  function setBusy(on, title) {
    S.busy = on;
    $("#progress").classList.toggle("hidden", !on);
    if (title) $("#pTitle").textContent = title;
    if (!on) $("#pLog").textContent = "";
    $("#connectBtn").disabled = on;
    $("#scanBtn").disabled = on;
    $("#recheckBtn").disabled = on;
    $("#repairBtn").disabled = on;
    $("#reportBtn").disabled = on;
    $("#invScanBtn").disabled = on;
    $("#upgPickBtn").disabled = on;
    $("#upgScanBtn").disabled = on;
    $("#upgLoadBtn").disabled = on;
    if (on) $("#upgStartBtn").disabled = true;
    else if (typeof upgSync === "function") upgSync();
  }

  function showLog(lines) {
    const box = $("#pLog");
    box.textContent = (lines || []).slice(-12).join("\n");
    box.scrollTop = box.scrollHeight;
  }

  function scoreColor(v) {
    if (v >= 90) return "#22c55e";
    if (v >= 70) return "#f59e0b";
    return "#ef4444";
  }

  function recentLoad() {
    try { return JSON.parse(localStorage.getItem("orbdoc_recent") || "[]"); }
    catch (_) { return []; }
  }
  function recentAdd(ip) {
    const list = recentLoad().filter((x) => x !== ip);
    list.unshift(ip);
    localStorage.setItem("orbdoc_recent", JSON.stringify(list.slice(0, 5)));
    renderRecent();
  }
  function renderRecent() {
    const list = recentLoad();
    const wrap = $("#recentWrap");
    wrap.classList.toggle("hidden", list.length === 0);
    $("#recentList").innerHTML = list.map((ip) =>
      `<button data-ip="${esc(ip)}"><span>${esc(ip)}</span><span class="muted">点选</span></button>`).join("");
  }

  function renderScan(res) {
    const box = $("#scanResult");
    const found = res.found || [];
    const nets = (res.nets || []).join("、");
    const hint = nets
      ? `<p class="muted" style="font-size:12px;margin-top:10px">本机所在网段：${esc(nets)}</p>`
      : "";
    if (!found.length) {
      box.innerHTML = hint + `<p class="muted" style="font-size:12px;margin-top:6px">没有发现 SSH 设备。确认设备已连到本机热点，或改填设备 AP 的 IP。</p>`;
      return;
    }
    box.innerHTML = hint + found.map((h) =>
      `<button data-ip="${esc(h.ip)}"><span>${esc(h.ip)}</span><span class="banner">${esc(h.banner)}</span></button>`).join("");
  }

  function renderLan(st) {
    S.lan = st || null;
    const on = !!(st && st.enabled);
    const pill = $("#lanState");
    pill.textContent = on ? "已开启" : "未开启";
    pill.className = "status-pill" + (on ? " ok" : "");
    $("#lanBtn").textContent = on ? "关闭局域网共享" : "开启局域网共享";
    $("#lanInfo").classList.toggle("hidden", !on);
    if (on) {
      $("#lanUrl").textContent = ((st.urls || [])[0]) || "本机未联网，连上热点后再看";
      $("#lanPin").textContent = st.pin || "—";
    }
  }

  async function loadLan() {
    try { renderLan(await get("/api/lan")); } catch (_) {}
  }

  function ring(overall) {
    const C = 339.29;
    const arc = $("#ringArc");
    arc.style.strokeDashoffset = String(C * (1 - overall / 100));
    arc.style.stroke = scoreColor(overall);
    $("#scoreVal").textContent = overall;
    $("#scoreVal").style.color = scoreColor(overall);
  }

  function renderBars(scores) {
    $("#bars").innerHTML = CATS.map((c) => {
      const v = scores[c] == null ? 0 : scores[c];
      const col = scoreColor(v);
      return `<div class="bar"><span>${c}</span><span class="b"><i style="width:${v}%;background:${col}"></i></span><span class="n">${v}</span></div>`;
    }).join("");
  }

  function renderFindings(findings) {
    const sorted = [...findings].sort((a, b) =>
      (SEV_ORDER[a.sev] ?? 3) - (SEV_ORDER[b.sev] ?? 3) ||
      CATS.indexOf(a.cat) - CATS.indexOf(b.cat));
    $("#findCount").textContent = sorted.length ? `${sorted.length} 项` : "无异常";
    if (!sorted.length) {
      $("#findings").innerHTML = `<div class="card"><p class="detail">未发现明显问题。</p></div>`;
      return;
    }
    $("#findings").innerHTML = sorted.map((f, i) => {
      const fixes = (f.fixes || []).filter((x) => x.level !== "manual");
      const fixBtns = fixes.map((x) =>
        `<button class="fixbtn" data-fix="${esc(x.key)}">修复：${esc(x.title)}</button>`).join("");
      return `<article class="finding ${esc(f.sev)}">
        <div class="fhead">
          <span class="sev ${esc(f.sev)}">${esc(f.sev_label)}</span>
          <h3>${esc(f.title)}</h3><span class="cat">${esc(f.cat)}</span>
        </div>
        <div class="fbody">
          <p class="detail">${esc(f.detail)}</p>
          ${f.impact ? `<span class="impact">${esc(f.impact)}</span>` : ""}
          <div class="expand">
            <button data-expand="${i}">证据 / 原因 / 步骤</button>${fixBtns}
          </div>
          <div class="fdetail hidden" id="fd${i}">
            ${(f.evidence || []).length ? `<h4>证据</h4>${f.evidence.map((e) => `<pre>${esc(e)}</pre>`).join("")}` : ""}
            ${(f.causes || []).length ? `<h4>可能原因</h4><ul>${f.causes.map((e) => `<li>${esc(e)}</li>`).join("")}</ul>` : ""}
            ${(f.steps || []).length ? `<h4>处理步骤</h4><ol>${f.steps.map((e) => `<li>${esc(e)}</li>`).join("")}</ol>` : ""}
          </div>
        </div>
      </article>`;
    }).join("");
  }

  function renderDevData(d) {
    const rows = [
      ["序列号", d.serial], ["版本", d.version], ["角色", d.role_name],
      ["系统时间", d.now], ["运行时长", d.uptime], ["SD 卡", d.sd_mounted ? "已挂载" : "未挂载"],
      ["ego_capd", d.capd ? "运行中" : "未运行"], ["功放补丁", d.ampfix ? "已加载" : "未加载"],
      ["静音标记", d.mute ? "存在" : "无"], ["play_command", d.play_cmd || "空（正确）"],
      ["提示音数量", d.sound_count], ["输出目录", d.out_dir],
      ["时钟同步", d.sync || "未知"], ["头戴 PPS", d.sync_head || "未知"],
      ["/customer 余量", d.cust_free_mb == null ? "未知" : d.cust_free_mb + " MB"],
      ["负载", d.load], ["设备身份", d.identity],
      ["身份编号", d.id_name || "空"], ["device_id", d.id_uuid || "空"],
    ];
    $("#devData").innerHTML = rows.map(([k, v]) =>
      `<div><span>${esc(k)}</span><b>${esc(v == null ? "—" : v)}</b></div>`).join("");
  }

  function render() {
    const d = S.diag;
    if (!d) return;
    const dev = d.device || {};
    if (S.tab === "doctor") {
      $("#connectScreen").classList.add("hidden");
      $("#resultScreen").classList.remove("hidden");
      $("#actionBar").classList.remove("hidden");
    }
    setConn("on", "已连接");

    $("#devLabel").textContent = dev.label && dev.label !== "未读到" ? dev.label : "设备 " + d.host;
    $("#devMeta").textContent = `${dev.role_name || "?"} · ${dev.now || ""}`;
    $("#devSn").textContent = dev.serial || "—";
    $("#devVer").textContent = dev.version || "—";
    $("#devRole").textContent = dev.role_name || "—";
    $("#devIp").textContent = d.host || "—";
    const idEl = $("#devIdentity");
    idEl.textContent = "身份" + (dev.identity || "未知");
    idEl.className = "badge " + (dev.identity === "通过" ? "ok"
      : (["异常", "缺失"].includes(dev.identity) ? "bad" : ""));

    ring(d.overall);
    const counts = { blocker: 0, warn: 0, info: 0 };
    (d.findings || []).forEach((f) => { counts[f.sev] = (counts[f.sev] || 0) + 1; });
    const gradeEl = $("#scoreGrade");
    if (gradeEl) {
      if (counts.blocker > 0) {
        gradeEl.textContent = "存在阻断项，请优先排查";
        gradeEl.style.color = "#fca5a5";
      } else if (d.overall >= 90) {
        gradeEl.textContent = "设备运行状态良好";
        gradeEl.style.color = "#6ee7b7";
      } else {
        gradeEl.textContent = "存在一般告警项";
        gradeEl.style.color = "#fcd34d";
      }
    }
    $("#sumLine").innerHTML =
      `<span class="sum-pill b">阻断 ${counts.blocker || 0}</span>` +
      `<span class="sum-pill w">警告 ${counts.warn || 0}</span>` +
      `<span class="sum-pill i">提示 ${counts.info || 0}</span>`;
    renderBars(d.scores || {});
    $("#vSound").textContent = (d.verdict || {}).sound || "—";
    $("#vRecord").textContent = (d.verdict || {}).record || "—";
    $("#vSync").textContent = (d.verdict || {}).sync || "—";
    renderFindings(d.findings || []);
    renderDevData(dev);
    if (S.tab === "doctor") window.scrollTo({ top: 0, behavior: "smooth" });
  }

  async function refreshState() {
    const r = await get("/api/state");
    if (r.connected && r.diag) {
      S.diag = r.diag;
      render();
    }
    return r;
  }

  async function pollJob(kind) {
    while (true) {
      await sleep(800);
      let j;
      try { j = await get("/api/job"); }
      catch (_) { continue; }
      showLog(j.log);
      if (j.state === "error") {
        setBusy(false);
        if (kind !== "inventory") setConn("err", "连接失败");
        toast(j.error || "操作失败");
        return null;
      }
      if (j.state === "done") {
        if (kind === "inventory") await refreshInv();
        else await refreshState();
        setBusy(false);
        return j;
      }
    }
  }

  async function doConnect(ip) {
    if (S.busy) return;
    if (!ip) { toast("请填写设备 IP"); return; }
    recentAdd(ip);
    localStorage.setItem("orbdoc_ip", ip);
    setConn("", "连接中…");
    setBusy(true, "正在连接并体检…");
    showLog(["连接 " + ip + " ..."]);
    let r;
    try { r = await post("/api/connect", { ip, password: S.pw || undefined }); }
    catch (e) { setBusy(false); setConn("err", "连接失败"); toast("后台不可用"); return; }
    if (r.error) { setBusy(false); setConn("err", "连接失败"); toast(r.error); return; }
    const j = await pollJob();
    if (j) {
      toast("体检完成");
      if (!S.upg.dev && !$("#upgPw").value) $("#upgPw").value = S.pw || "";
    }
  }

  async function doScan() {
    if (S.busy) return;
    const btn = $("#scanBtn");
    const lbl = btn.querySelector("span") || btn;
    btn.disabled = true;
    const old = lbl.textContent;
    lbl.textContent = "正在扫描同一网络…";
    $("#scanResult").innerHTML = "";
    try {
      const r = await post("/api/scan", {});
      renderScan(r || {});
      if ((r.found || []).length) toast(`发现 ${r.found.length} 台设备`);
      else toast("没有发现设备");
    } catch (_) {
      toast("扫描失败");
    } finally {
      btn.disabled = false;
      lbl.textContent = old;
    }
  }

  // ---------- 身份核验 ----------
  function renderInv(data) {
    S.inv = data || {};
    const items = S.inv.items || [];
    const errors = S.inv.errors || [];
    const wrap = $("#invSummaryWrap");
    wrap.classList.remove("hidden");
    const bad = items.filter((x) => !x.ok).length;
    $("#invSummary").textContent = items.length
      ? `识别 ${items.length} 台 · 未通过 ${bad} 台` : "未发现设备";
    $("#invList").innerHTML = items.length ? items.map((it, i) => {
      const issues = (it.issues || []).map((x) =>
        `<li class="${esc(x.level)}">${esc(x.text)}</li>`).join("")
        || `<li class="info">未发现问题</li>`;
      return `<article class="invcart ${it.ok ? "" : "bad"}">
        <div class="invhead">
          <div class="who">
            <span class="kindbadge ${esc(it.kind)}">${esc(it.kind_name || "设备")}</span>
            <b>${esc(it.name || "未配号")}</b>
          </div>
          <span class="badge ${it.ok ? "ok" : "bad"}">${it.ok ? "身份通过" : "身份未通过"}</span>
        </div>
        <div class="invgrid">
          <div><span>IP</span><b>${esc(it.host)}</b></div>
          <div><span>版本</span><b>${esc(it.version || "未读到")}</b></div>
          <div><span>机身序列号</span><b>${esc(it.serial || "未读到")}</b></div>
          <div><span>身份序列号</span><b>${esc(it.serial_id || "空")}</b></div>
        </div>
        <ul class="invissues">${issues}</ul>
        <div class="invmore"><button data-invexpand="${i}">身份明细</button></div>
        <div class="invraw hidden" id="invr${i}">
          suit_id：${esc(it.suit_id || "空")}<br>
          device_id：${esc(it.device_id || "空")}<br>
          身份文件：${esc(it.idfile || "缺失")}<br>
          核验时间：${esc(it.checked || "")}
        </div>
      </article>`;
    }).join("") : `<div class="card"><p class="detail">没有发现设备。确认设备已连到手机热点或设备 AP，再点“查询”或“扫描本网段”。</p></div>`;
    $("#invErrors").innerHTML = errors.map((e) =>
      `<div>${esc(e.host)}：${esc(e.error)}</div>`).join("");
    const hasResult = items.length || errors.length;
    $("#invBar").classList.toggle("hidden", S.tab !== "inv" || !hasResult);
  }

  async function refreshInv() {
    const r = await get("/api/inventory/state");
    renderInv(r);
    return r;
  }

  async function doInv() {
    if (S.busy) return;
    S.invPw = $("#invPw").value;
    setBusy(true, "正在扫描并核验…");
    showLog(["扫描本机网段 ..."]);
    let r;
    try {
      r = await post("/api/inventory", { mode: "scan", ip: "", password: S.invPw || undefined });
    } catch (_) { setBusy(false); toast("后台不可用"); return; }
    if (r.error) { setBusy(false); toast(r.error); return; }
    const j = await pollJob("inventory");
    if (!j) return;
    const n = ((S.inv || {}).items || []).length;
    const bad = ((S.inv || {}).items || []).filter((x) => !x.ok).length;
    if (n) setConn("on", "已连接");
    if (!$("#upgPw").value) $("#upgPw").value = S.invPw || "";
    toast(n ? `核验完成：${n} 台，未通过 ${bad} 台` : "没有发现设备");
    if (S.tab === "inv") window.scrollTo({ top: 0, behavior: "smooth" });
  }

  function upgSync() {
    const u = S.upg;
    const ready = !!(u.pkg && !u.running && !S.busy);
    $("#upgStartBtn").disabled = !ready;
    $("#upgRefreshVersions").disabled = !u.dev || u.running || S.busy;
    $("#upgPickBtn").disabled = u.running;
    $("#upgScanBtn").disabled = u.running || S.busy;
    $("#upgLoadBtn").disabled = u.running;
    const startLbl = $("#upgStartBtn").querySelector("span") || $("#upgStartBtn");
    startLbl.textContent = u.running ? "升级进行中…" : "一键升级";
    const qb = $("#upgQuickBtn");
    if (qb) {
      qb.disabled = u.running;
      qb.textContent = u.running ? "升级进行中…" :
        ("一键升级" + (u.pkg && u.pkg.version ? `到 ${u.pkg.version}` : ""));
    }
  }

  function upgRenderPkg(pkg) {
    S.upg.pkg = pkg || null;
    const bundled = !!(pkg && pkg.source === "bundled");
    const ps = $("#upgPkgState");
    ps.textContent = pkg ? (bundled ? "内置已就绪" : "已加载") : "未加载";
    ps.className = "status-pill" + (pkg ? " ok" : "");
    $("#upgPkgInfo").classList.toggle("hidden", !pkg);
    if (pkg) {
      $("#upgPkgVer").textContent =
        `${bundled ? "内置 " : ""}v${pkg.version} · ${(pkg.bytes / 1048576).toFixed(1)} MB`;
      $("#upgPkgHint").textContent = bundled
        ? `已内置供应商 ${pkg.version} 部署包，签名校验通过。连上设备点下方“一键升级”即可。`
        : `已加载外部升级包 v${pkg.version}（部署必需部分），签名校验通过。`;
    }
    upgSync();
  }

  function upgVersions(devices, warning = "", target = "") {
    if (!devices || !devices.length) return "";
    const roles = { head: "头戴", left: "左腕", right: "右腕", unknown: "所选设备" };
    const statuses = { missing: "未发现", unreachable: "暂未连接", unknown: "未读到版本" };
    const outcomes = { verified: "安装已核验", version_updated: "版本已更新",
      old_version: "当前版本与升级包不同", pending: "本次安装待复核", not_done: "本次安装未确认完成" };
    const rows = devices.map((dev) => {
      const version = dev.version ? `v${dev.version}` : statuses[dev.status] || "未读到版本";
      const mismatch = !dev.upgrade_status && target && dev.version && dev.version !== target ? " · 与包版本不同" : "";
      const identity = [dev.host, dev.serial && `SN ${dev.serial}`].filter(Boolean).join(" · ");
      const outcome = outcomes[dev.upgrade_status];
      return `<div class="version-row"><div><strong>${esc(roles[dev.role] || roles.unknown)}</strong>${
        identity ? `<small>${esc(identity)}</small>` : ""}${
        outcome ? `<small>${esc(outcome)}</small>` : ""}</div><b class="mono">${esc(version + mismatch)}</b></div>`;
    });
    return `<div class="version-list">${rows.join("")}</div>${
      warning ? `<p class="muted version-note">${esc(warning)}</p>` : ""}`;
  }

  function upgRenderDev(dev) {
    S.upg.dev = dev || null;
    const ds = $("#upgDevState");
    ds.textContent = dev ? "已选择" : "未发现";
    ds.className = "status-pill" + (dev ? " ok" : "");
    $("#upgDevInfo").classList.toggle("hidden", !dev);
    if (dev) {
      $("#upgDevVersions").innerHTML = upgVersions(dev.devices, dev.version_warning);
    }
    upgSync();
  }

  async function upgPrepare(path) {
    if (!path) { toast("没有拿到文件路径"); return; }
    if (S.upg.running) return;
    setBusy(true, "正在解析升级包…");
    let r;
    try { r = await post("/api/upgrade/prepare", { path }); }
    catch (_) { setBusy(false); toast("后台不可用"); return; }
    setBusy(false);
    if (r.error) { toast(r.error); return; }
    upgRenderPkg(r.pkg);
    toast(`升级包已加载：v${r.pkg.version}`);
  }

  async function upgEnsureBundled() {
    if (S.upg.running || S.busy || S.upg.pkg) return;
    if (!S.upg.bundled) {
      try { S.upg.bundled = await get("/api/upgrade/bundled"); }
      catch (_) { S.upg.bundled = { available: false }; }
    }
    if (!(S.upg.bundled && S.upg.bundled.available)) return;
    if (S.upg.running || S.busy) return;
    setBusy(true, "正在加载内置升级包…");
    $("#upgPkgState").textContent = "加载中…";
    let r;
    try { r = await post("/api/upgrade/prepare_bundled", {}); }
    catch (_) { r = { error: "后台不可用" }; }
    setBusy(false);
    if (r.error) { $("#upgPkgState").textContent = "未加载"; toast(r.error); return; }
    upgRenderPkg(r.pkg);
  }

  function upgEnter() {
    if (!$("#upgPw").value) $("#upgPw").value = S.pw || S.invPw || "";
    if (!S.upg.pkg) upgEnsureBundled();
    if (!S.upg.dev && !S.upg.scanned) upgScan();
  }

  async function upgQuickStart() {
    if (S.upg.running || S.busy) return;
    const connected = (S.diag && S.diag.host) || "";
    S.upg.scanned = true;
    setTab("upg");
    for (let i = 0; i < 40 && !S.upg.pkg; i++) await sleep(250);
    if (!S.upg.pkg) { toast("升级包未就绪，请检查内置包"); return; }
    if (connected) {
      const r = await upgSelect(connected);
      if (r && !r.error) upgShowConfirm(r);
    } else {
      toast("正在自动发现同一网络里的设备…");
      upgScan();
    }
  }

  async function upgLoadBundledInfo() {
    try { S.upg.bundled = await get("/api/upgrade/bundled"); }
    catch (_) { S.upg.bundled = { available: false }; }
    const b = S.upg.bundled || {};
    const hasPicker = !!(window.AndroidDoctor && window.AndroidDoctor.pickZip);
    if (b.available) {
      $("#upgPickBtn").classList.remove("primary");
      $("#upgPickBtn").classList.add("ghost");
      $("#upgPickBtn").textContent = "更换外部升级包（zip）";
      $("#upgPkgHint").textContent =
        `已内置供应商 ${b.version} 部署包，连上设备点下方“一键升级”即可。需要换版本时再选 zip。`;
      $("#upgQuickPkg").textContent = `内置 ${b.version}`;
      $("#upgQuickHint").textContent =
        `内置供应商 ${b.version} 部署包。点按钮自动检查当前设备，弹窗确认后开始，约 5–15 分钟，设备自动重启。`;
      $("#upgQuickBtn").textContent = `一键升级到 ${b.version}`;
      if (!hasPicker && $("#upgManualToggle")) {
        $("#upgManual").classList.add("hidden");
        $("#upgManualToggle").classList.remove("hidden");
      }
    } else {
      $("#upgPkgHint").textContent = "请选择供应商升级包（zip），只解压部署必需部分（约 15MB）。";
      if (!hasPicker) $("#upgManual").classList.remove("hidden");
    }
  }

  async function upgScan() {
    if (S.upg.running || S.busy) return;
    const btn = $("#upgScanBtn");
    const lbl = btn.querySelector("span") || btn;
    S.upg.scanned = true;
    btn.disabled = true;
    const old = lbl.textContent;
    lbl.textContent = "正在扫描同一网络…";
    $("#upgFound").innerHTML = "";
    try {
      const r = await post("/api/scan", {});
      const found = (r && r.found) || [];
      const nets = ((r && r.nets) || []).join("、");
      const hint = nets
        ? `<p class="muted" style="font-size:12px;margin-top:8px">本机所在网段：${esc(nets)}</p>`
        : "";
      if (!found.length) {
        $("#upgFound").innerHTML = hint +
          `<p class="muted" style="font-size:12px;margin-top:6px">没有发现设备。确认设备已连到手机热点或设备 AP 后再扫。</p>`;
        toast("没有发现设备");
        return;
      }
      $("#upgFound").innerHTML = found.map((h) =>
        `<button data-upgip="${esc(h.ip)}"><span>${esc(h.ip)}</span><span class="banner">${esc(h.banner)}</span></button>`).join("") + hint;
      toast(`发现 ${found.length} 台设备，点选要升级的`);
    } catch (_) {
      toast("扫描失败");
    } finally {
      btn.disabled = false;
      lbl.textContent = old;
    }
  }

  async function upgSelect(ip, keepSelection = false, serial = "") {
    if (S.upg.running || S.busy) return;
    if (!/^\d{1,3}(?:\.\d{1,3}){3}$/.test(ip)) { toast("请先发现并选择设备"); return; }
    document.querySelectorAll("#upgFound [data-upgip]").forEach((b) => {
      b.classList.toggle("sel", b.dataset.upgip === ip);
    });
    if (!keepSelection) upgRenderDev(null);
    setBusy(true, "正在读取头戴及腕部版本…");
    $("#upgDevState").textContent = "检查中…";
    let r;
    try {
      r = await post("/api/upgrade/precheck", { ip, serial, password: $("#upgPw").value || undefined });
    } catch (_) {
      setBusy(false);
      $("#upgDevState").textContent = "读取失败";
      toast("后台不可用");
      return;
    }
    setBusy(false);
    if (r.error) {
      $("#upgDevState").textContent = "读取失败";
      toast(r.error);
      return;
    }
    upgRenderDev(r);
    toast(`已选 ${ip}：SN ${r.serial || "未知"}，当前 ${r.version || "未知"}`);
    return r;
  }

  async function upgOneClick() {
    if (S.upg.running || S.busy) return;
    if (!S.upg.pkg) {
      await upgEnsureBundled();
      if (!S.upg.pkg) { toast("升级包未就绪，请先选择升级包"); return; }
    }
    const ip = (S.upg.dev && S.upg.dev.host) || "";
    if (!ip) {
      toast("请先点“自动发现同一网络里的设备”，选中要升级的设备");
      upgScan();
      return;
    }
    const dev = await upgSelect(ip, true);
    if (dev) upgShowConfirm(dev);
  }

  function upgShowConfirm(dev) {
    const pkg = S.upg.pkg || {};
    const sameVer = (dev.devices || []).some((item) => item.version && item.version === pkg.version);
    const rows = [
      ["设备", `${dev.host}${dev.serial ? `（SN ${dev.serial}）` : ""}`],
      ["升级到", `${pkg.source === "bundled" ? "内置 " : ""}v${pkg.version || "—"}`],
    ];
    $("#upgConfirmBody").innerHTML =
      rows.map(([k, v]) => `<div class="lanrow"><span>${esc(k)}</span><b class="mono">${esc(v)}</b></div>`).join("") +
      upgVersions(dev.devices, dev.version_warning) +
      (sameVer ? `<div class="same-ver-note">已有设备运行 v${esc(pkg.version)}，继续会覆盖重装同版本。</div>` : "") +
      `<p class="muted version-note">${pkg.source === "bundled" ? "连接的腕部先升级，头戴随后升级。" : ""}升级期间请保持 App、网络及电源连接。</p>`;
    $("#upgConfirmSheet").classList.remove("hidden");
  }

  async function upgStart() {
    if (S.upg.running || !S.upg.pkg || !S.upg.dev) return;
    const { host: ip, serial, devices = [] } = S.upg.dev;
    const wrists = devices.filter((row) => (row.role === "left" || row.role === "right") &&
      row.serial && row.status !== "unreachable").map((row) => row.serial);
    const pw = $("#upgPw").value || undefined;
    S.upg.running = true;
    upgSync();
    $("#upgRunState").textContent = "升级中";
    $("#upgLogCard").classList.remove("hidden");
    $("#upgLastResult").classList.add("hidden");
    $("#upgLog").textContent = "";
    $("#upgPhase").textContent = "启动中…";
    if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(true);
    setBusy(true, "正在升级设备…");
    let r;
    try { r = await post("/api/upgrade/start", { ip, serial, wrists, password: pw, confirm: true }); }
    catch (_) { r = { error: "后台不可用" }; }
    if (r.error) {
      S.upg.running = false;
      setBusy(false);
      $("#upgPhase").textContent = "未开始";
      $("#upgRunState").textContent = "待执行";
      if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(false);
      toast(r.error);
      return;
    }
    await upgPoll(true);
  }

  async function upgPoll(fromStart) {
    while (S.upg.running) {
      await sleep(1500);
      let st;
      try { st = await get("/api/upgrade/state"); } catch (_) { continue; }
      $("#upgPhase").textContent = st.phase || (st.state === "running" ? "处理中…" : "—");
      if (st.state === "running") {
        $("#pTitle").textContent = "正在升级设备… " + (st.phase || "");
        showLog(st.log || []);
        $("#upgLog").textContent = (st.log || []).slice(-80).join("\n");
        $("#upgLog").scrollTop = $("#upgLog").scrollHeight;
        continue;
      }
      S.upg.running = false;
      if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(false);
      setBusy(false);
      upgRenderOutcome(st);
      if (fromStart || st.result) upgShowResult(st);
      return;
    }
  }

  function upgOutcomeTitle(st) {
    if (st.state === "done") return st.result?.outcome === "updated" ? "版本已更新" : "升级完成";
    if (st.state === "partial") return "部分设备已更新";
    if (st.state === "unconfirmed") return "升级结果待复核";
    return "升级失败";
  }

  function upgRenderOutcome(st) {
    $("#upgLogCard").classList.remove("hidden");
    $("#upgLog").textContent = (st.log || []).slice(-80).join("\n");
    $("#upgPhase").textContent = st.phase || upgOutcomeTitle(st);
    $("#upgRunState").textContent = upgOutcomeTitle(st);
    $("#upgLastResult").classList.toggle("hidden", !st.result);
    $("#upgLastResult").onclick = () => upgShowResult(st);
  }

  function upgShowResult(st) {
    const ver = (st.result && st.result.version) || (st.pkg && st.pkg.version) || "—";
    $("#upgResultTitle").textContent = upgOutcomeTitle(st);
    const rows = [
      ["设备", (st.host || "—") + (st.serial ? `（SN ${st.serial}）` : "")],
      ["包版本", ver],
      ["耗时", st.elapsed ? `${Math.floor(st.elapsed / 60)} 分 ${st.elapsed % 60} 秒` : "—"],
    ];
    let html = rows.map(([k, v]) => `<div class="lanrow"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join("");
    const result = st.result || {};
    if (result.readback) {
      html += '<h3 class="version-heading">升级后实测版本</h3>' +
        upgVersions(result.devices, result.version_warning, ver);
      const primary = (result.devices || [])[0];
      if (primary && (!S.upg.dev || S.upg.dev.host === st.host)) {
        upgRenderDev({ ...primary, devices: result.devices, version_warning: result.version_warning });
      }
    }
    const error = result.engine_error || st.error;
    if (error || st.state !== "done") {
      let hint = "查看各设备的实测版本。设备重新上线后，可复核本次升级结果。";
      if (/recording or installing|device busy|installer busy/i.test(error)) {
        hint = "有设备仍在录制或处理升级。结束录制或等当前任务完成，再刷新版本。";
      } else if (/engineering deployment unavailable/i.test(error)) {
        hint = "设备的安装服务暂不可用。请确认报错设备在线并已完成启动，刷新版本后再检查日志。";
      }
      if (result.outcome === "updated") {
        hint = "已确认目标设备装上了目标版本。部署引擎仍报告异常，详情可展开查看。";
      } else if (st.state === "unconfirmed") {
        hint = "暂时无法确认本次安装。设备重新上线后，点「复核结果」继续检查。";
      }
      html += `<p class="version-note">${esc(hint)}</p>`;
      if (error) html += `<details><summary>部署引擎详情</summary><p class="muted">${esc(error)}</p></details>`;
    }
    $("#upgResultBody").innerHTML = html;
    const btn = $("#upgResultRefresh");
    btn.classList.toggle("hidden", !result.readback);
    btn.disabled = false;
    btn.onclick = async () => {
      if (S.upg.running || S.busy) return;
      btn.disabled = true;
      btn.textContent = "复核中…";
      try {
        const checked = await post("/api/upgrade/recheck", {
          started: st.started, password: $("#upgPw").value || undefined,
        });
        if (checked.error && !checked.result) {
          toast(checked.error);
          return;
        }
        upgRenderOutcome(checked);
        if (!$("#upgResult").classList.contains("hidden")) upgShowResult(checked);
      } catch (_) {
        toast("暂时无法复核，请稍后再试");
      } finally {
        btn.disabled = false;
        btn.textContent = "复核结果";
      }
    };
    $("#upgResult").classList.remove("hidden");
  }

  async function upgResume() {
    let st;
    try { st = await get("/api/upgrade/state"); } catch (_) { return; }
    if (st.pkg) upgRenderPkg(st.pkg);
    if (st.state === "running") {
      S.upg.running = true;
      upgSync();
      $("#upgRunState").textContent = "升级中";
      $("#upgLogCard").classList.remove("hidden");
      if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(true);
      setBusy(true, "正在升级设备…");
      upgPoll(false);
    } else if (st.result) {
      upgRenderOutcome(st);
      const result = st.result || {};
      const primary = (result.devices || [])[0];
      if (primary && !S.upg.dev) {
        upgRenderDev({ ...primary, devices: result.devices, version_warning: result.version_warning });
      }
    }
  }

  async function exportInvReport() {
    let r;
    try { r = await get("/api/inventory/report"); }
    catch (_) { toast("导出失败"); return; }
    if (r.error) { toast(r.error); return; }
    if (window.AndroidDoctor && window.AndroidDoctor.saveHtml) {
      window.AndroidDoctor.saveHtml(r.filename || "身份核验.html", r.html);
      toast("核验报告已保存到手机“下载”");
      return;
    }
    const blob = new Blob([r.html], { type: "text/html;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = r.filename || "身份核验.html";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1500);
    toast("核验报告已开始下载");
  }

  function setTab(tab) {
    S.tab = tab;
    document.querySelectorAll(".tabbtn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
    });
    const inv = tab === "inv";
    const upg = tab === "upg";
    $("#invScreen").classList.toggle("hidden", !inv);
    $("#upgScreen").classList.toggle("hidden", !upg);
    $("#invBar").classList.add("hidden");
    if (inv) {
      $("#connectScreen").classList.add("hidden");
      $("#resultScreen").classList.add("hidden");
      $("#actionBar").classList.add("hidden");
      const has = S.inv && (((S.inv.items || []).length) || ((S.inv.errors || []).length));
      $("#invBar").classList.toggle("hidden", !has);
    } else if (upg) {
      $("#connectScreen").classList.add("hidden");
      $("#resultScreen").classList.add("hidden");
      $("#actionBar").classList.add("hidden");
      upgEnter();
    } else {
      if (S.diag) {
        $("#connectScreen").classList.add("hidden");
        $("#resultScreen").classList.remove("hidden");
        $("#actionBar").classList.remove("hidden");
      } else {
        $("#connectScreen").classList.remove("hidden");
        $("#resultScreen").classList.add("hidden");
        $("#actionBar").classList.add("hidden");
      }
    }
    window.scrollTo({ top: 0 });
  }

  function fixCandidates() {
    const map = new Map();
    for (const f of (S.diag && S.diag.findings) || []) {
      for (const fx of f.fixes || []) {
        if (fx.level === "manual") continue;
        if (!map.has(fx.key)) map.set(fx.key, fx);
      }
    }
    return map;
  }

  let repSelected = new Set();
  function openRepair(preselect) {
    if (!S.diag) return;
    const map = fixCandidates();
    repSelected = new Set(DEFAULTS.filter((k) => map.has(k)));
    (preselect || []).forEach((k) => { if (map.has(k)) repSelected.add(k); });

    const row = (key, title, desc, level) => {
      const checked = repSelected.has(key) ? "checked" : "";
      const lv = level === "safe" ? `<span class="lvl safe">安全</span>` : `<span class="lvl confirm">需确认</span>`;
      return `<label class="fixrow"><input type="checkbox" data-fixkey="${esc(key)}" ${checked}>
        <span class="t"><b>${esc(title)}${lv}</b><small>${esc(desc || "")}</small></span></label>`;
    };

    let html = "";
    if (map.size) {
      html += `<div class="grouptitle">针对当前问题</div>`;
      for (const [k, fx] of map) html += row(k, fx.title, fx.desc, fx.level);
    }
    html += `<div class="grouptitle">更多动作（默认不勾选）</div>`;
    for (const k of EXTRAS) {
      const desc = {
        restart_capd: "重启音频采集进程，不动其他服务",
        time_sync: "优先 ntpdate，其次 ntpd -q，需要联网",
        clean_logs: "只删 current/logs 与 logspool 下 7 天前 *.log",
        reboot: "sync 后重启设备，安装结果才会生效",
      }[k];
      html += row(k, FIX_TITLE[k], desc, "confirm");
    }
    $("#fixList").innerHTML = html;
    $("#extraList").innerHTML = "";
    $("#repConfirm").checked = false;
    $("#repairExec").disabled = true;
    $("#repairSheet").classList.remove("hidden");
  }

  function collectRepair() {
    const actions = [];
    document.querySelectorAll("#fixList input[data-fixkey]").forEach((el) => {
      if (el.checked) actions.push(el.dataset.fixkey);
    });
    return actions;
  }

  async function doRepair() {
    const actions = collectRepair();
    if (!actions.length) { toast("没有勾选修复项"); return; }
    $("#repairSheet").classList.add("hidden");
    setBusy(true, "正在修复…");
    showLog(["执行 " + actions.length + " 项修复 ..."]);
    let r;
    try { r = await post("/api/repair", { actions, confirm: true }); }
    catch (_) { setBusy(false); toast("后台不可用"); return; }
    if (r.error) { setBusy(false); toast(r.error); return; }
    const j = await pollJob();
    if (!j) return;
    const st = await get("/api/state");
    renderRepairResults(st.repair_results || []);
  }

  function renderRepairResults(results) {
    if (!results || !results.length) return;
    $("#repairResultBody").innerHTML = results.map((r) =>
      `<div class="resrow ${r.ok ? "ok" : "bad"}"><span class="dot"></span>
        <div><b>${esc(FIX_TITLE[r.key] || r.key)} · ${r.ok ? "成功" : "失败"}</b>
        <p>${esc(r.msg)}</p></div></div>`).join("") +
      `<p class="muted" style="font-size:12px;margin-top:10px">已自动重新体检，返回结果页可看最新健康分和问题清单。</p>`;
    $("#repairResult").classList.remove("hidden");
  }

  async function exportReport() {
    let r;
    try { r = await get("/api/report"); }
    catch (_) { toast("导出失败"); return; }
    if (r.error) { toast(r.error); return; }
    if (window.AndroidDoctor && window.AndroidDoctor.saveHtml) {
      window.AndroidDoctor.saveHtml(r.filename || "体检报告.html", r.html);
      toast("报告已保存到手机“下载”");
      return;
    }
    const blob = new Blob([r.html], { type: "text/html;charset=utf-8" });
    const a = document.createElement("a");
    a.href = URL.createObjectURL(blob);
    a.download = r.filename || "体检报告.html";
    document.body.appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 1500);
    toast("报告已开始下载");
  }

  // 事件绑定
  document.addEventListener("click", (ev) => {
    const t = ev.target.closest("[data-ip],[data-expand],[data-fix],[data-close],[data-tab],[data-invexpand],[data-eye]");
    if (!t) return;
    if (t.dataset.eye) {
      const inp = document.getElementById(t.dataset.eye);
      if (inp) inp.type = inp.type === "password" ? "text" : "password";
    } else if (t.dataset.tab) { setTab(t.dataset.tab); }
    else if (t.dataset.invexpand != null) {
      const el = document.getElementById("invr" + t.dataset.invexpand);
      if (el) el.classList.toggle("hidden");
    } else if (t.dataset.ip) { $("#ipInput").value = t.dataset.ip; if (t.closest("#scanResult")) doConnect(t.dataset.ip); }
    else if (t.dataset.expand != null) {
      const el = document.getElementById("fd" + t.dataset.expand);
      if (el) el.classList.toggle("hidden");
    } else if (t.dataset.fix) {
      openRepair([t.dataset.fix]);
    } else if (t.dataset.close) {
      $("#" + t.dataset.close).classList.add("hidden");
    }
  });

  $("#connectBtn").addEventListener("click", () => doConnect($("#ipInput").value.trim()));
  $("#scanBtn").addEventListener("click", doScan);
  $("#lanBtn").addEventListener("click", async () => {
    const on = !!(S.lan && S.lan.enabled);
    $("#lanBtn").disabled = true;
    try {
      const r = await post("/api/lan", { enabled: !on });
      if (r && r.error) {
        toast(r.error);
      } else {
        renderLan(r);
        toast(r.enabled ? "已开启：用 iPhone 打开上面的地址" : "已关闭局域网共享");
      }
    } catch (_) {
      toast("操作失败");
    } finally {
      $("#lanBtn").disabled = false;
    }
  });
  $("#pwInput").addEventListener("input", (e) => { S.pw = e.target.value; });
  $("#repairBtn").addEventListener("click", () => openRepair([]));
  $("#reportBtn").addEventListener("click", exportReport);
  $("#recheckBtn").addEventListener("click", () => {
    const ip = ($("#ipInput").value || "").trim() || (S.diag && S.diag.host) || "";
    doConnect(ip);
  });
  $("#repConfirm").addEventListener("change", (e) => { $("#repairExec").disabled = !e.target.checked; });
  $("#repairExec").addEventListener("click", doRepair);
  $("#invScanBtn").addEventListener("click", doInv);
  $("#upgPickBtn").addEventListener("click", () => {
    if (window.AndroidDoctor && AndroidDoctor.pickZip) AndroidDoctor.pickZip();
    else { $("#upgManual").classList.remove("hidden"); $("#upgZipPath").focus(); }
  });
  $("#upgLoadBtn").addEventListener("click", () => upgPrepare(($("#upgZipPath").value || "").trim()));
  $("#upgScanBtn").addEventListener("click", upgScan);
  $("#upgRefreshVersions").addEventListener("click", () => {
    if (S.upg.dev) upgSelect(S.upg.dev.host, true, S.upg.dev.serial);
  });
  $("#upgFound").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-upgip]");
    if (b) upgSelect(b.dataset.upgip);
  });
  $("#upgStartBtn").addEventListener("click", upgOneClick);
  $("#upgQuickBtn").addEventListener("click", upgQuickStart);
  $("#homeUpgBtn").addEventListener("click", upgQuickStart);
  $("#upgConfirmGo").addEventListener("click", () => {
    $("#upgConfirmSheet").classList.add("hidden");
    upgStart();
  });
  window.onDoctorZip = (path) => upgPrepare(path);
  if (!(window.AndroidDoctor && window.AndroidDoctor.pickZip)) {
    $("#upgPickBtn").classList.add("hidden");
    if ($("#upgManualToggle")) $("#upgManualToggle").classList.remove("hidden");
  }
  if ($("#upgManualToggle")) {
    $("#upgManualToggle").addEventListener("click", () => {
      const box = $("#upgManual");
      const open = box.classList.toggle("hidden");
      $("#upgManualToggle").textContent = open ? "使用指定路径的外部 zip ▾" : "收起外部 zip 路径 ▴";
      if (!open) $("#upgZipPath").focus();
    });
  }
  if ($("#lanCopyBtn")) {
    $("#lanCopyBtn").addEventListener("click", async () => {
      const txt = ($("#lanUrl").textContent || "").trim();
      if (!txt || txt === "—") return;
      try {
        await navigator.clipboard.writeText(txt);
        toast("已复制局域网共享地址");
      } catch (_) {
        toast("请长按上方地址手动复制");
      }
    });
  }
  if ($("#switchDevBtn")) {
    $("#switchDevBtn").addEventListener("click", () => {
      $("#resultScreen").classList.add("hidden");
      $("#actionBar").classList.add("hidden");
      $("#connectScreen").classList.remove("hidden");
      window.scrollTo({ top: 0, behavior: "smooth" });
    });
  }
  $("#invReportBtn").addEventListener("click", exportInvReport);
  $("#invAgainBtn").addEventListener("click", () => {
    $("#invSummaryWrap").classList.add("hidden");
    $("#invBar").classList.add("hidden");
    $("#invErrors").innerHTML = "";
    $("#invList").innerHTML = "";
    S.inv = null;
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  // 初始化
  const savedIp = localStorage.getItem("orbdoc_ip");
  if (savedIp) $("#ipInput").value = savedIp;
  renderRecent();
  if (!S.demo) loadLan();
  if (!S.demo) upgLoadBundledInfo();
  if (!S.demo) upgResume();
  if (!S.demo) refreshState().catch(() => {});

  const qs = new URLSearchParams(location.search);
  if (qs.has("demo")) {
    S.demo = true;
    fetch("demo.json").then((r) => r.json()).then((d) => {
      S.diag = d;
      render();
    }).catch(() => {});
    fetch("demo_inv.json").then((r) => r.json()).then((d) => {
      renderInv(d);
    }).catch(() => {});
  }
})();
