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
  const DEFAULTS = ["mute_off", "play_cmd_reset", "sd_mount"];
  const EXTRAS = ["restart_capd", "time_sync", "clean_logs", "reboot"];

  const KIND_META = {
    bino: {
      eyebrow: "BINOCULAR FIRMWARE · 双目专用",
      title: "双目设备固件升级",
      heading: "双目升级目标",
      pickLabel: "选择双目升级包（ZIP）",
      manualLabel: "双目 ZIP 文件路径",
      bundledLabel: "内置 OrbbecCap 双目包",
      extLabel: "外部双目升级包",
      ctaTitle: "开始核对并升级双目固件",
      ctaSub: "先读取设备编号与当前版本，二次确认后写入",
      runningTitle: "双目固件升级进行中…",
      runningSub: "正在传输并写入固件，请保持连接不断电",
    },
    six: {
      eyebrow: "CYBERCAP2 FIRMWARE · 六目专用",
      title: "六目设备固件升级",
      heading: "六目升级目标",
      pickLabel: "选择六目安装包（.tar.gz / .zip）",
      manualLabel: "六目安装包文件路径",
      bundledLabel: "内置 CyberCap2 六目包",
      extLabel: "自定义六目安装包",
      ctaTitle: "开始核对并升级六目固件",
      ctaSub: "先读取设备编号与系统版本，校验通过后收敛升级",
      runningTitle: "六目固件升级进行中…",
      runningSub: "正在推送安装包并执行 converge.sh，请勿断电",
    },
    yolo: {
      eyebrow: "YOLO NPU MODEL · 六目 AI 模型",
      title: "YOLO 手部检测模型安装",
      heading: "YOLO 部署目标（六目设备）",
      pickLabel: "选择 YOLO 模型（.rknn / .zip）",
      manualLabel: "RKNN 模型文件路径",
      bundledLabel: "内置 hand_yolo_640x416.rknn",
      extLabel: "自定义 YOLO .rknn 模型",
      ctaTitle: "开始核对并安装 YOLO 模型",
      ctaSub: "部署至 /var/lib/cyber-cap/ml_models/hand_yolo.rknn",
      runningTitle: "正在部署 YOLO 模型…",
      runningSub: "正在上传校验并热加载 RKNN 模型，请稍等",
    },
  };

  const S = {
    diag: null, pw: "", busy: false, tab: "doctor", inv: null, invPw: "", demo: false, lan: null,
    upg: {
      kind: "bino",
      mode: "head_wrists",
      pkgs: { bino: null, six: null, yolo: null },
      bundled: null,
      running: false,
      scanning: false,
      lastOutcome: "", // "" | "done" | "failed"
      startedMs: 0,
      timerId: null,
    },
    cam: {
      ctx: null,
      lastProbe: null,
      probing: false,
      scanning: false,
    },
  };

  function _verLt(v, target) {
    const a = String(v || "").match(/^(\d+)\.(\d+)\.(\d+)/);
    const b = String(target || "").match(/^(\d+)\.(\d+)\.(\d+)/);
    if (!a || !b) return false;
    for (let i = 1; i <= 3; i += 1) {
      const av = Number(a[i]), bv = Number(b[i]);
      if (av !== bv) return av < bv;
    }
    return false;
  }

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

  function setBusy(on, title, overlay = true) {
    S.busy = on;
    $("#progress").classList.toggle("hidden", !on || !overlay);
    if (title) $("#pTitle").textContent = title;
    if (!on) $("#pLog").textContent = "";
    $("#connectBtn").disabled = on;
    $("#scanBtn").disabled = on;
    $("#recheckBtn").disabled = on;
    $("#repairBtn").disabled = on;
    $("#reportBtn").disabled = on;
    $("#invScanBtn").disabled = on;
    upgSync();
  }

  function showLog(lines) {
    const box = $("#pLog");
    box.textContent = (lines || []).slice(-12).join("\n");
    box.scrollTop = box.scrollHeight;
  }

  function scoreColor(v) {
    if (v >= 90) return "#00e676";
    if (v >= 70) return "#f59e0b";
    return "#ef4444";
  }

  function devNoPill(name) {
    const n = String(name || "").trim();
    if (!n) return `<span class="devno-pill empty">-</span>`;
    const isUnassigned = /^(OC|CC)0+$/i.test(n);
    return `<span class="devno-pill${isUnassigned ? " warn" : ""}">${esc(n)}</span>`;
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

  function formatScanBanner(raw) {
    const b = String(raw || "").trim();
    if (!b) return "SSH 在线";
    const m = b.match(/^SSH-2\.0-([^\s]+)/i);
    if (m) {
      return m[1].split("_")[0] + (m[1].includes("_") ? " " + m[1].split("_").slice(1).join("_") : "");
    }
    return b;
  }

  function renderScanItem(h, attrName) {
    const roleMap = { head: "头戴", left: "左腕", right: "右腕" };
    const familyMap = { cybercap2: "六目", orbbec: "双目", cyberwrist: "腕表" };
    const meta = [familyMap[h.family] || "", roleMap[h.role] || "", h.version ? `v${h.version}` : ""]
      .filter(Boolean).join(" · ");
    const wrists = (h.wrists || []).filter((w) => w && (w.name || w.ip));
    const wristHtml = wrists.length
      ? `<span class="scan-wrists"><span>下联腕部</span>${wrists.map((w) =>
          `${devNoPill(w.name || w.ip)}`).join("")}</span>`
      : "";
    const rightTxt = meta || formatScanBanner(h.banner);
    return `<button ${attrName}="${esc(h.ip)}">
      <span class="scan-left">
        <span class="scan-main"><span>${esc(h.ip)}</span>${devNoPill(h.name)}</span>
        ${wristHtml}
      </span>
      <span class="banner" title="${esc(rightTxt)}">${esc(rightTxt)}</span>
    </button>`;
  }

  function renderScan(res) {
    const box = $("#scanResult");
    if (res && res.error) {
      box.innerHTML = `<p class="muted" style="font-size:12px;margin-top:10px;color:#fca5a5">扫描失败：${esc(res.error)}</p>`;
      return;
    }
    const found = res.found || [];
    const nets = (res.nets || []).join("、");
    const hint = nets
      ? `<p class="muted" style="font-size:12px;margin-top:10px">本机所在网段：${esc(nets)}</p>`
      : "";
    if (!found.length) {
      box.innerHTML = hint + `<p class="muted" style="font-size:12px;margin-top:6px">没有发现 SSH 设备。确认设备已连到本机热点，或改填设备 AP 的 IP。</p>`;
      return;
    }
    box.innerHTML = hint + found.map((h) => renderScanItem(h, "data-ip")).join("");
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
      ["当前编号", d.id_name || "-"], ["序列号", d.serial], ["版本", d.version], ["角色", d.role_name],
      ["系统时间", d.now], ["运行时长", d.uptime], ["SD 卡", d.sd_mounted ? "已挂载" : "未挂载"],
      ["ego_capd", d.capd ? "运行中" : "未运行"], ["功放补丁", d.ampfix ? "已加载" : "未加载"],
      ["静音标记", d.mute ? "存在" : "无"], ["play_command", d.play_cmd || "空（正确）"],
      ["提示音数量", d.sound_count], ["输出目录", d.out_dir],
      ["时钟同步", d.sync || "未知"], ["头戴 PPS", d.sync_head || "未知"],
      ["/customer 余量", d.cust_free_mb == null ? "未知" : d.cust_free_mb + " MB"],
      ["负载", d.load], ["设备身份", d.identity],
      ["device_id", d.id_uuid || "空"],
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

    const titleId = (dev.id_name && dev.id_name !== "未读到")
      ? dev.id_name
      : (dev.label && dev.label !== "未读到" ? dev.label : "");
    $("#devLabel").textContent = titleId ? `${titleId} · ${d.host}` : ("设备 " + d.host);
    $("#devMeta").textContent = `${dev.role_name || "?"} · ${dev.now || ""}`;
    if ($("#devNo")) $("#devNo").textContent = dev.id_name || "未配号";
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
        gradeEl.style.color = "#5efca7";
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
      if (!$("#upgPw").value) $("#upgPw").value = S.pw || "";
    }
  }

  async function doScan() {
    if (S.busy) return;
    const btn = $("#scanBtn");
    const lbl = btn.querySelector("span") || btn;
    btn.disabled = true;
    const old = lbl.textContent;
    lbl.textContent = "正在扫描并读取编号…";
    $("#scanResult").innerHTML = "";
    try {
      const r = await post("/api/scan", { password: S.pw || undefined, enrich: true });
      renderScan(r || {});
      if ((r.found || []).length) toast(`发现 ${r.found.length} 台设备`);
      else if (r.error) toast(r.error);
      else toast("没有发现设备");
    } catch (_) {
      $("#scanResult").innerHTML = `<p class="muted" style="font-size:12px;margin-top:10px;color:#fca5a5">扫描失败：本地后台无响应或网络异常，请重试。</p>`;
      toast("扫描失败");
    } finally {
      btn.disabled = false;
      lbl.textContent = old;
    }
  }

  // ---------- 身份核验与编号表格 ----------
  function renderInv(data) {
    S.inv = data || {};
    const items = S.inv.items || [];
    const errors = S.inv.errors || [];
    const wrap = $("#invSummaryWrap");
    wrap.classList.remove("hidden");
    const bad = items.filter((x) => !x.ok).length;
    $("#invSummary").textContent = items.length
      ? `识别 ${items.length} 台 · 异常 ${bad} 台` : "未发现设备";

    const tableWrap = $("#invTableWrap");
    tableWrap.classList.toggle("hidden", items.length === 0);
    $("#invTableBody").innerHTML = items.map((it, i) => `
      <tr class="${it.ok ? "ok" : "bad"}" data-invrow="${i}">
        <td class="mono">${esc(it.host || "-")}</td>
        <td>${esc(it.via || "直连")}</td>
        <td><span class="kindbadge ${esc(it.kind)}">${esc(it.kind_name || "设备")}</span></td>
        <td>${devNoPill(it.name)}</td>
        <td class="mono">${esc(it.version || "-")}</td>
        <td class="mono">${esc(it.serial || "-")}</td>
        <td><span class="badge ${it.ok ? "ok" : "bad"}">${it.ok ? "通过" : "异常"}</span></td>
      </tr>
    `).join("");

    $("#invList").innerHTML = items.length ? items.map((it, i) => {
      const issues = (it.issues || []).map((x) =>
        `<li class="${esc(x.level)}">${esc(x.text)}</li>`).join("")
        || `<li class="info">未发现问题</li>`;
      return `<article class="invcart ${it.ok ? "" : "bad"}" id="invc${i}">
        <div class="invhead">
          <div class="who">
            <span class="kindbadge ${esc(it.kind)}">${esc(it.kind_name || "设备")}</span>
            ${devNoPill(it.name)}
            <b>${esc(it.host || "")}</b>
          </div>
          <span class="badge ${it.ok ? "ok" : "bad"}">${it.ok ? "身份通过" : "身份未通过"}</span>
        </div>
        <div class="invgrid">
          <div><span>连接路径</span><b>${esc(it.via || "直连")}</b></div>
          <div><span>当前版本</span><b>${esc(it.version || "-")}</b></div>
          <div><span>机身序列号</span><b>${esc(it.serial || "-")}</b></div>
          <div><span>身份序列号</span><b>${esc(it.serial_id || "-")}</b></div>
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
    }).join("") : `<div class="card"><p class="detail">没有发现设备。确认设备已连到手机热点或设备 AP，再点“扫描设备并读取编号”。</p></div>`;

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
    setBusy(true, "正在扫描设备与读取编号…");
    showLog(["扫描本机网段及头戴热点下联腕部 ..."]);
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
    toast(n ? `识别 ${n} 台设备，异常 ${bad} 台` : "没有发现设备");
    if (S.tab === "inv") window.scrollTo({ top: 0, behavior: "smooth" });
  }

  // ---------- 升级与 YOLO 模型安装 ----------
  function upgCurrentPkg() {
    return S.upg.pkgs[S.upg.kind] || null;
  }

  function upgCurrentBundled() {
    const b = S.upg.bundled;
    if (!b) return null;
    return b[S.upg.kind] || (S.upg.kind === "bino" ? { available: b.available, version: b.version } : null);
  }

  function upgEffectiveSupportsWrists() {
    const u = S.upg;
    if (u.kind === "yolo") return false;
    if (u.kind === "six") return true;
    const pkg = upgCurrentPkg();
    if (pkg && pkg.source && pkg.source !== "bundled" && pkg.supports_wrists === false) return false;
    return true;
  }

  function setUpgMode(mode) {
    if (S.upg.running || S.busy || S.upg.kind !== "six") return;
    S.upg.mode = mode === "head_only" ? "head_only" : "head_wrists";
    upgRenderFirmware();
    upgRenderConfig();
    upgSync();
  }

  function upgRenderConfig() {
    const u = S.upg;
    const kind = u.kind;
    const pkg = upgCurrentPkg();
    const isSix = kind === "six";
    const supportsWrists = upgEffectiveSupportsWrists();

    if ($("#upgBinoCompatBanner")) $("#upgBinoCompatBanner").classList.toggle("hidden", kind !== "bino");
    if ($("#upgConfigCard")) $("#upgConfigCard").classList.toggle("hidden", !isSix);
    if ($("#upgModeBlock")) $("#upgModeBlock").classList.toggle("hidden", !isSix);
    if ($("#upgWristPreset")) $("#upgWristPreset").classList.toggle("hidden", kind !== "bino");

    if (!isSix) return;

    document.querySelectorAll("[data-upg-mode]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.upgMode === u.mode);
    });
    if ($("#upgModeHeadWrists")) {
      $("#upgModeHeadWrists").disabled = u.running || S.busy || !supportsWrists;
    }
    if ($("#upgModeWristsSub")) {
      const sv = u.bundled?.six?.version || "2.6.99";
      const wv = u.bundled?.six?.wrist_version || "1.8.92";
      $("#upgModeWristsSub").textContent = `头戴 v${sv} + 腕部 v${wv}`;
    }
    if ($("#upgModeOnlySub")) {
      const sv = u.bundled?.six?.version || "2.6.99";
      $("#upgModeOnlySub").textContent = `内置 v${sv} · 仅升级六目头戴`;
    }
    if ($("#upgModeNote")) {
      const external = pkg && pkg.source && pkg.source !== "bundled";
      if (external) {
        $("#upgModeNote").textContent = `当前使用自定义包 v${pkg.version}（下方可切回内置）`;
      } else {
        $("#upgModeNote").textContent = u.mode === "head_only" ? "六目单头戴内置 v2.6.99" : "六目头戴 v2.6.99 + 腕部 v1.8.92";
      }
    }
  }

  function setUpgKind(kind) {
    if (!KIND_META[kind] || S.upg.running) return;
    S.upg.kind = kind;
    S.upg.lastOutcome = "";
    document.querySelectorAll("[data-upg-kind]").forEach((btn) => {
      const on = btn.dataset.upgKind === kind;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", on ? "true" : "false");
    });
    $("#upgWristPreset").classList.toggle("hidden", kind !== "bino");
    $("#upgWiredPreset").classList.toggle("hidden", kind === "bino");
    upgRenderDevices(null);
    upgRenderFirmware();
    upgRenderConfig();
    upgSync();
  }

  function upgSync() {
    const u = S.upg;
    const busy = u.running || S.busy;
    const meta = KIND_META[u.kind] || KIND_META.bino;
    const supportsWrists = upgEffectiveSupportsWrists();

    for (const id of ["upgStartBtn", "upgScanBtn", "upgQuickBtn"]) {
      $("#" + id).disabled = busy || u.scanning;
    }
    for (const id of ["upgPickBtn", "upgLoadBtn", "upgUseBundled", "upgIp", "upgPw"]) {
      $("#" + id).disabled = busy;
    }
    document.querySelectorAll("[data-upg-kind]").forEach((b) => { b.disabled = busy; });
    if ($("#upgModeHeadOnly")) $("#upgModeHeadOnly").disabled = busy;
    if ($("#upgModeHeadWrists")) $("#upgModeHeadWrists").disabled = busy || !supportsWrists;

    const btn = $("#upgStartBtn");
    const spin = $("#upgBtnSpin");
    const icon = btn.querySelector(".cta-icon");
    btn.classList.toggle("is-running", u.running);
    btn.classList.toggle("is-success", !u.running && u.lastOutcome === "done");
    btn.classList.toggle("is-failed", !u.running && u.lastOutcome === "failed");
    spin.classList.toggle("hidden", !u.running);
    icon.classList.toggle("hidden", u.running);

    const modeHint = u.kind === "yolo" ? meta.ctaSub
      : (u.mode === "head_only" ? "当前为「单头戴模式」：仅升级头戴，不改动腕部"
        : "当前为「头戴+腕部模式」：先升头戴，再并行升腕部");

    if (u.running) {
      $("#upgStartLabel").textContent = meta.runningTitle;
      $("#upgStartSub").textContent = meta.runningSub;
    } else if (u.lastOutcome === "done") {
      $("#upgStartLabel").textContent = "安装已完成（点此可重新检查）";
      $("#upgStartSub").textContent = modeHint;
    } else if (u.lastOutcome === "failed") {
      $("#upgStartLabel").textContent = "未完成或需复核（点此重试）";
      $("#upgStartSub").textContent = modeHint;
    } else {
      $("#upgStartLabel").textContent = meta.ctaTitle;
      $("#upgStartSub").textContent = modeHint;
    }
  }

  function upgRenderPkg(pkg) {
    if (pkg && pkg.target_kind && KIND_META[pkg.target_kind]) {
      S.upg.pkgs[pkg.target_kind] = pkg;
      if (pkg.target_kind === "bino") {
        if (pkg.source === "bundled" && pkg.bundle_id) {
          S.upg.binoBundle = pkg.bundle_id;
        }
        if (pkg.supports_wrists === false) {
          S.upg.mode = "head_only";
        }
      }
    } else {
      S.upg.pkgs[S.upg.kind] = pkg || null;
    }
    upgRenderFirmware();
    upgRenderConfig();
    upgSync();
  }

  function upgRenderFirmware() {
    const kind = S.upg.kind;
    const meta = KIND_META[kind];
    const pkg = upgCurrentPkg();
    const bundled = upgCurrentBundled();
    const bInfo = S.upg.bundled;

    $("#upgHeroEyebrow").textContent = meta.eyebrow;
    $("#upgHeroTitle").textContent = meta.title;
    $("#upgTargetHeading").textContent = meta.heading;
    $("#upgPickBtn").textContent = meta.pickLabel;
    $("#upgManualLabel").textContent = meta.manualLabel;

    const hero = $("#upgHero");
    hero.classList.toggle("is-six", kind === "six");
    hero.classList.toggle("is-yolo", kind === "yolo");

    const external = pkg && pkg.source && pkg.source !== "bundled";
    const version = pkg?.version || bundled?.version;
    $("#upgPkgVer").hidden = !version;
    $("#upgPkgVer").textContent = version ? (kind === "yolo" ? version : `v${version}`) : "";
    let hintPrefix = external ? meta.extLabel : meta.bundledLabel;
    if (kind === "six" && !external) {
      const wv = pkg?.wrist_version || bundled?.wrist_version;
      hintPrefix = (S.upg.mode === "head_wrists" && wv)
        ? `内置 CyberCap2 六目头戴（含腕部 v${wv}）`
        : "内置 CyberCap2 六目头戴";
    } else if (kind === "bino" && !external) {
      hintPrefix = "双目统一兼容包（头戴 + 在线腕部）";
    }
    $("#upgPkgHint").textContent = version
      ? `${hintPrefix}${pkg ? " · 校验通过" : ""}`
      : bundled ? "请选择对应安装包文件" : "正在读取可用包…";
    $("#upgUseBundled").classList.toggle("hidden", !(external && bundled?.available));

    // 同步三联卡片与首页快捷入口版本显示（窄卡内用精简格式防溢出）
    const bv = bInfo?.bino?.version;
    const sv = bInfo?.six?.version;
    const yv = bInfo?.yolo?.version;
    const yShort = yv ? yv.split("-")[0] : "";
    if (bv) $("#kindVerBino").textContent = `v${bv}`;
    if (sv) $("#kindVerSix").textContent = `v${sv}`;
    if (yShort) $("#kindVerYolo").textContent = yShort;
    if ($("#homeBinoVer")) $("#homeBinoVer").textContent = bv ? `内置 v${bv}` : "OrbbecCap";
    if ($("#homeSixVer")) $("#homeSixVer").textContent = sv ? `内置 v${sv}` : "CyberCap2";
    if ($("#homeYoloVer")) $("#homeYoloVer").textContent = yShort ? `内置 ${yShort}` : "RKNN 模型";

    const qVer = S.upg.pkgs.bino?.version || bv;
    $("#homeFirmware").textContent = (bv || sv)
      ? `双目 ${bv ? "v" + bv : "-"} · 六目 ${sv ? "v" + sv : "-"} · YOLO ${yv || "-"}`
      : "支持双目固件、六目固件与 YOLO 模型安装";
    $("#upgQuickPkg").hidden = !qVer;
    $("#upgQuickPkg").textContent = qVer ? `v${qVer}` : "";
  }

  function upgVersions(devices, warning = "", target = "", kind = S.upg.kind) {
    if (!devices || !devices.length) return "";
    const roles = { head: kind === "bino" ? "头戴" : "六目头戴", left: "左腕", right: "右腕", unknown: "所选设备" };
    const statuses = { missing: "未发现", unreachable: "暂未连接", unknown: "未读到版本" };
    const outcomes = {
      verified: "安装已核验", version_updated: "已读到新版本",
      old_version: "仍为原版本或其他版本", pending: "待复核",
    };
    const rows = devices.map((dev) => {
      let rightTxt;
      if (kind === "yolo") {
        const msha = dev.model_sha ? `模型 ${dev.model_sha.slice(0, 10)}…` : "未安装模型";
        rightTxt = dev.status === "unreachable" ? "暂未连接" : msha;
      } else {
        const version = dev.version ? `v${dev.version}` : statuses[dev.status] || "未读到版本";
        const mismatch = !dev.upgrade_status && target && dev.version && dev.version !== target ? " · 与包版本不同" : "";
        rightTxt = version + mismatch;
      }
      const devNo = dev.name ? `编号 ${dev.name}` : "编号 -";
      const identity = [devNo, dev.host, dev.serial && `SN ${dev.serial}`].filter(Boolean).join(" · ");
      const outcome = outcomes[dev.upgrade_status];
      return `<div class="version-row" data-result="${esc(dev.upgrade_status || "")}"><div><strong>${esc(roles[dev.role] || roles.unknown)}</strong>${
        identity ? `<small>${esc(identity)}</small>` : ""}${
        outcome ? `<small>${esc(outcome)}</small>` : ""}</div><b class="mono">${esc(rightTxt)}</b></div>`;
    });
    return `<div class="version-list">${rows.join("")}</div>${
      warning ? `<p class="muted version-note">${esc(warning)}</p>` : ""}`;
  }

  function upgRenderDevices(devices, warning = "", state = "待检查") {
    const ds = $("#upgDevState");
    ds.textContent = state;
    ds.className = "status-pill" + (state === "已核对" ? " ok" : (state === "读取失败" ? " warn" : ""));
    $("#upgDevVersions").classList.toggle("hidden", !devices?.length);
    $("#upgDevVersions").innerHTML = upgVersions(devices, warning, "", S.upg.kind);
  }

  async function upgPrepare(path, kind = S.upg.kind) {
    if (!path) { toast("没有拿到文件路径"); return; }
    if (S.upg.running || S.busy) return;
    setBusy(true, "正在校验安装包…");
    let r;
    try { r = await post("/api/upgrade/prepare", { path, target_kind: kind }); }
    catch (_) { setBusy(false); toast("后台不可用"); return; }
    setBusy(false);
    if (r.error) { toast(r.error); return; }
    upgRenderPkg(r.pkg);
    $("#upgPackageOptions").open = false;
    toast(`已加载：${r.pkg.filename || ("v" + r.pkg.version)}`);
  }

  async function upgEnsureBundled(force = false, kind = S.upg.kind) {
    const cur = S.upg.pkgs[kind];
    if (cur && !force) {
      return true;
    }
    if (S.upg.running || S.busy) return false;
    const bInfo = S.upg.bundled?.[kind];
    if (bInfo?.available === false) {
      $("#upgPackageOptions").open = true;
      toast("当前无内置包，请手动选择文件");
      return false;
    }
    setBusy(true, "正在校验内置安装包…");
    let r;
    try {
      const payload = { target_kind: kind, upgrade_mode: kind === "six" ? S.upg.mode : "head_wrists" };
      r = await post("/api/upgrade/prepare_bundled", payload);
    }
    catch (_) { r = { error: "后台不可用" }; }
    setBusy(false);
    if (r.error) { toast(r.error); return false; }
    upgRenderPkg(r.pkg);
    return true;
  }

  function upgEnter() {
    if (!$("#upgIp").value && S.diag?.host) $("#upgIp").value = S.diag.host;
    if (!$("#upgPw").value) $("#upgPw").value = S.pw || S.invPw || "";
    upgRenderFirmware();
    upgRenderConfig();
    upgSync();
  }

  function upgQuickStart(kind = "bino") {
    if (S.upg.running || S.busy) return;
    const connected = S.diag?.host;
    setUpgKind(kind);
    setTab("upg");
    if (connected && kind === "bino") upgOneClick(connected);
  }

  async function upgLoadBundledInfo() {
    try { S.upg.bundled = await get("/api/upgrade/bundled"); }
    catch (_) { return; }
    upgRenderFirmware();
    upgRenderConfig();
    upgSync();
  }

  async function upgScan() {
    if (S.upg.running || S.busy || S.upg.scanning) return;
    const btn = $("#upgScanBtn");
    const lbl = btn.querySelector("span") || btn;
    S.upg.scanning = true;
    upgSync();
    const old = lbl.textContent;
    lbl.textContent = "正在扫描设备…";
    $("#upgFound").innerHTML = "";
    try {
      const pw = ($("#upgPw").value || S.pw || S.invPw || "").trim() || undefined;
      const r = await post("/api/scan", { password: pw, enrich: true });
      if (r && r.error) {
        $("#upgFound").innerHTML = `<p class="muted" style="font-size:12px;margin-top:8px;color:#fca5a5">扫描失败：${esc(r.error)}</p>`;
        toast(r.error);
        return;
      }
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
      $("#upgFound").innerHTML = found.map((h) => renderScanItem(h, "data-upgip")).join("") + hint;
      toast(`发现 ${found.length} 台设备，点选要操作的设备`);
    } catch (_) {
      $("#upgFound").innerHTML = `<p class="muted" style="font-size:12px;margin-top:8px;color:#fca5a5">扫描失败，请重试。</p>`;
      toast("扫描失败");
    } finally {
      S.upg.scanning = false;
      upgSync();
      lbl.textContent = old;
    }
  }

  async function upgOneClick(ip = $("#upgIp").value.trim()) {
    const kind = S.upg.kind;
    if (S.upg.running || S.busy || S.upg.scanning) return;
    if (!/^\d{1,3}(?:\.\d{1,3}){3}$/.test(ip) || ip.split(".").some((part) => Number(part) > 255)) {
      toast("请输入设备 IP，或先搜索设备");
      $("#upgIp").focus();
      return;
    }
    $("#upgIp").value = ip;
    if (!await upgEnsureBundled(false, kind) || S.busy || S.upg.running) return;
    const pkg = S.upg.pkgs[kind];
    const password = $("#upgPw").value || undefined;
    upgRenderDevices(null, "", "正在检查");
    setBusy(true, "正在核对设备编号与当前状态…");
    let r;
    try {
      r = await post("/api/upgrade/precheck", { ip, password, target_kind: kind });
    } catch (_) {
      r = { error: "后台不可用" };
    }
    setBusy(false);
    if (r.error) {
      upgRenderDevices(null, "", "读取失败");
      toast(r.error);
      return;
    }
    upgRenderDevices(r.devices, r.version_warning, "已核对");
    upgShowConfirm(r, pkg, password, kind);
  }

  function upgShowConfirm(dev, pkg, password, kind) {
    const isYolo = kind === "yolo";
    const isSix = kind === "six";
    const mode = isYolo ? "head_only" : (isSix ? S.upg.mode : "head_wrists");
    const isHeadOnly = isYolo || (isSix && mode === "head_only");
    const visibleDevices = isHeadOnly
      ? (dev.devices || []).filter((item) => item.role === "head" || item.role === "unknown")
      : (dev.devices || []);
    const onlineWrists = (dev.devices || []).filter(
      (item) => (item.role === "left" || item.role === "right") && item.serial && item.status !== "unreachable"
    );
    const sameVer = isYolo
      ? (dev.model_sha && pkg.model_sha && dev.model_sha === pkg.model_sha)
      : visibleDevices.some((item) => item.version && item.version === pkg.version);

    const kindLabel = isYolo ? "YOLO 模型部署" : (isSix ? "六目设备固件升级" : "双目设备固件升级");
    $("#upgConfirmTitle").textContent = `确认：${kindLabel}`;

    const rows = [
      ["目标设备", `${dev.name ? dev.name + " · " : ""}${dev.host}${dev.serial ? `（SN ${dev.serial}）` : ""}`],
      [isYolo ? "目标模型" : "目标版本",
       `${pkg.source === "bundled" ? "内置 " : ""}${isYolo ? (pkg.filename || pkg.version) : ("v" + (pkg.version || "—"))}`],
    ];
    if (isSix) {
      rows.push(["升级模式", isHeadOnly ? "仅升六目头戴（不改动腕部）" : "头戴 + 腕部（先升头戴，再并行升腕部）"]);
    } else if (!isYolo) {
      rows.push(["兼容策略", pkg.supports_wrists === false ? "旧版 ZIP 兼容单节点模式" : "v0.4.17+ 统一兼容（先头戴，后在线腕部）"]);
    }
    if (isSix && !isHeadOnly) {
      const wv = pkg.wrist_version || S.upg.bundled?.six?.wrist_version || "";
      rows.push(["配套腕部包", wv ? `CyberWrist v${wv}` : "未携带腕部包"]);
    }
    if (isYolo) {
      rows.push(["设备目标路径", "/var/lib/cyber-cap/ml_models/hand_yolo.rknn"]);
    }

    let note = "升级和复核期间请保持供电，手机留在设备网络。";
    let legacyHint = "";
    if (kind === "bino") {
      if (pkg.version && _verLt(pkg.version, "0.4.17")) {
        legacyHint = `提示：当前所选安装包（v${pkg.version}）低于 v0.4.17，将按传统单节点包流程写入；如需头腕统一升级建议使用内置 v0.4.19。`;
      } else if (visibleDevices.some((item) => item.version && _verLt(item.version, "0.4.17"))) {
        legacyHint = "提示：检测到设备当前版本低于 v0.4.17，升级头戴过程中将自动完成跨版本平滑迁移并重启一次。";
      }
      note = onlineWrists.length
        ? `v0.4.17+ 统一兼容流程：先升级头戴，待热点恢复后并行升级 ${onlineWrists.length} 台在线腕部。`
        : "v0.4.17+ 统一兼容流程：当前仅检测到单头戴（无下联腕部），将直接完成头戴升级。";
    } else if (kind === "six") {
      if (isHeadOnly) {
        note = "当前为「仅升六目头戴」：将升级六目头戴设备（converge.sh），跳过下联腕部。";
      } else if (onlineWrists.length) {
        note = `将先升级六目头戴，再经头戴热点并行升级 ${onlineWrists.length} 台 CyberWrist 腕部。`;
      } else {
        note = "当前头戴热点下未发现在线腕部，本次将仅升级六目头戴；若需同时升腕部请先让腕部连上头戴热点。";
      }
    } else if (kind === "yolo") {
      note = "将校验并覆盖 RKNN 手部检测模型，完成后自动尝试热重启录制服务使其生效。";
    }

    const goBtn = $("#upgConfirmGo");
    goBtn.disabled = !!dev.family_mismatch;
    goBtn.textContent = isYolo ? "确认安装 YOLO 模型" : (isSix ? "确认开始升级六目设备" : "确认开始升级双目设备");

    $("#upgConfirmBody").innerHTML =
      rows.map(([k, v]) => `<div class="lanrow"><span>${esc(k)}</span><b class="mono">${esc(v)}</b></div>`).join("") +
      upgVersions(visibleDevices, isHeadOnly ? "" : dev.version_warning, isYolo ? "" : pkg.version, kind) +
      (dev.family_mismatch ? `<div class="mismatch-note">${esc(dev.family_mismatch)}</div>` : "") +
      (legacyHint ? `<div class="same-ver-note">${esc(legacyHint)}</div>` : "") +
      (sameVer ? `<div class="same-ver-note">${isYolo ? "设备当前已安装相同 SHA-256 的 YOLO 模型，继续将跳过重复传输并复核。" : `已有设备运行 v${esc(pkg.version)}，继续会覆盖重装同版本。`}</div>` : "") +
      `<p class="muted version-note">${esc(note)}</p>`;

    goBtn.onclick = () => {
      $("#upgConfirmSheet").classList.add("hidden");
      upgStart(dev, pkg, password, kind, mode);
    };
    $("#upgConfirmSheet").classList.remove("hidden");
  }

  function formatElapsed(sec) {
    const s = Math.max(0, Math.floor(sec || 0));
    const mm = String(Math.floor(s / 60)).padStart(2, "0");
    const ss = String(s % 60).padStart(2, "0");
    return `${mm}:${ss}`;
  }

  function startUpgTimer(baseSec = 0) {
    stopUpgTimer();
    S.upg.startedMs = Date.now() - Math.max(0, baseSec) * 1000;
    const tick = () => {
      if ($("#upgElapsed")) {
        $("#upgElapsed").textContent = formatElapsed((Date.now() - S.upg.startedMs) / 1000);
      }
    };
    tick();
    S.upg.timerId = setInterval(tick, 1000);
  }

  function stopUpgTimer(finalSec) {
    if (S.upg.timerId) {
      clearInterval(S.upg.timerId);
      S.upg.timerId = null;
    }
    if (finalSec != null && $("#upgElapsed")) {
      $("#upgElapsed").textContent = formatElapsed(finalSec);
    }
  }

  function renderUpgProgress(st) {
    const prog = (st && st.progress) || null;
    const pct = prog && prog.percent != null ? Math.max(0, Math.min(100, Number(prog.percent))) : (st.state === "done" ? 100 : 0);
    const headline = (prog && prog.headline) || st.phase || "处理中…";
    const sub = (prog && prog.detail) || "";
    $("#upgPhase").textContent = headline;
    if ($("#upgSubPhase")) $("#upgSubPhase").textContent = sub && sub !== headline ? sub : "";
    if ($("#upgPct")) $("#upgPct").textContent = `${pct}%`;
    if ($("#upgBarFill")) $("#upgBarFill").style.width = `${pct}%`;

    const devs = (prog && prog.devices) || [];
    const box = $("#upgDevProgress");
    if (!box) return;
    if (!devs.length) {
      box.innerHTML = "";
      return;
    }
    box.innerHTML = devs.map((d) => {
      const stKey = d.status || "pending";
      const cardCls = stKey === "done" ? "is-done" : (stKey === "error" ? "is-error" : (stKey !== "pending" ? "is-active" : ""));
      const pillCls = stKey === "done" ? "done" : (stKey === "error" ? "error" : (["waiting", "rebooting"].includes(stKey) ? "warn" : (stKey !== "pending" ? "active" : "")));
      const dpct = Math.max(0, Math.min(100, Number(d.pct || 0)));
      const metaTxt = [d.name, d.host].filter(Boolean).join(" · ");
      return `<div class="upg-dev-card ${cardCls}">
        <div class="upg-dev-top">
          <div class="upg-dev-id">
            <b>${esc(d.label || "设备")}</b>
            ${metaTxt ? `<small class="mono">${esc(metaTxt)}</small>` : ""}
          </div>
          <span class="upg-dev-pill ${pillCls}">${esc(d.status_zh || "等待中")}</span>
        </div>
        <div class="upg-dev-mini-track"><i class="upg-dev-mini-fill" style="width:${dpct}%"></i></div>
        ${d.detail ? `<div class="upg-dev-detail">${esc(d.detail)}</div>` : ""}
      </div>`;
    }).join("");
  }

  async function upgStart(dev, pkg, password, kind, mode = S.upg.mode) {
    if (S.upg.running || S.busy) return;
    const { host: ip, serial, devices = [] } = dev;
    const upgradeMode = kind === "yolo" ? "head_only" : (kind === "six" ? (mode || "head_wrists") : "head_wrists");
    const wrists = (kind === "bino" || kind === "six") && upgradeMode === "head_wrists"
      ? devices.filter((row) => (row.role === "left" || row.role === "right") &&
          row.serial && row.status !== "unreachable").map((row) => row.serial)
      : undefined;
    S.upg.running = true;
    S.upg.lastOutcome = "";
    upgSync();
    $("#upgRunState").textContent = kind === "yolo" ? "模型部署中" : "升级中";
    $("#upgLogCard").classList.remove("hidden");
    $("#upgLogCard").dataset.state = "running";
    $("#upgLastResult").classList.add("hidden");
    $("#upgLog").textContent = "";
    renderUpgProgress({ state: "running", phase: "正在连接并核验目标设备…", progress: { percent: 2, headline: "正在连接并核验目标设备…", detail: "", devices: [] } });
    startUpgTimer(0);
    window.scrollTo({ top: 0, behavior: "smooth" });
    if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(true);
    setBusy(true, undefined, false);
    let r;
    try {
      r = await post("/api/upgrade/start", {
        ip, serial, wrists, password, package_sha256: pkg.sha256, confirm: true,
        target_kind: kind, upgrade_mode: upgradeMode,
      });
    } catch (_) { r = { error: "后台不可用" }; }
    if (r.error) {
      S.upg.running = false;
      S.upg.lastOutcome = "failed";
      stopUpgTimer(0);
      setBusy(false);
      $("#upgPhase").textContent = "未开始";
      $("#upgLogCard").dataset.state = "error";
      $("#upgRunState").textContent = "未能启动";
      if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(false);
      toast(r.error);
      return;
    }
    await upgPoll(true, password);
  }

  async function upgPoll(fromStart, password) {
    while (S.upg.running) {
      await sleep(900);
      let st;
      try { st = await get("/api/upgrade/state"); } catch (_) { continue; }
      if (st.state === "running") {
        renderUpgProgress(st);
        $("#upgLog").textContent = (st.log || []).slice(-80).join("\n");
        $("#upgLog").scrollTop = $("#upgLog").scrollHeight;
        continue;
      }
      S.upg.running = false;
      S.upg.lastOutcome = st.state === "done" ? "done" : "failed";
      stopUpgTimer(st.elapsed);
      if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(false);
      setBusy(false);
      upgRenderOutcome(st, password);
      if ((fromStart || st.result) && S.tab === "upg") upgShowResult(st, password);
      return;
    }
  }

  function upgOutcomeTitle(st) {
    const isYolo = (st.result?.target_kind || st.target_kind) === "yolo";
    if (st.state === "done") {
      if (isYolo) return "YOLO 模型安装完成";
      return st.result?.outcome === "updated" ? "版本已更新" : "升级完成";
    }
    if (st.state === "partial") return "部分设备已更新";
    if (st.state === "unconfirmed") return "结果待复核";
    return st.result?.readback ? (isYolo ? "模型安装未完成" : "升级未完成") : "操作未开始";
  }

  function upgRenderOutcome(st, password) {
    const kind = st.result?.target_kind || st.target_kind || S.upg.kind;
    $("#upgLogCard").classList.remove("hidden");
    $("#upgLogCard").dataset.state = st.state;
    $("#upgLog").textContent = (st.log || []).slice(-80).join("\n");
    const result = st.result || {};
    stopUpgTimer(st.elapsed);
    renderUpgProgress(st);
    if (!st.progress) {
      $("#upgPhase").textContent = st.state === "unconfirmed" ? "设备上线后可复核本次结果。" :
        result.version ? (kind === "yolo" ? `目标模型 ${result.version}` : `目标版本 v${result.version}`) : "";
    }
    $("#upgRunState").textContent = upgOutcomeTitle(st);
    $("#upgLastResult").classList.toggle("hidden", !st.result);
    $("#upgLastResult").onclick = () => upgShowResult(st, password);
    if (result.readback && $("#upgIp").value === st.host) {
      upgRenderDevices(result.devices, result.version_warning, st.state === "done" ? "已核对" : "待复核");
    }
  }

  function upgShowResult(st, password) {
    const result = st.result || {};
    const kind = result.target_kind || st.target_kind || S.upg.kind;
    const ver = result.version || (st.pkg && st.pkg.version) || "—";
    $("#upgResultTitle").textContent = upgOutcomeTitle(st);
    const rows = [
      ["设备", (st.host || "—") + (st.serial ? `（SN ${st.serial}）` : "")],
      [kind === "yolo" ? "目标模型" : "包版本", ver],
      ["耗时", st.elapsed ? `${Math.floor(st.elapsed / 60)} 分 ${st.elapsed % 60} 秒` : "—"],
    ];
    if (result.reboot_required) {
      rows.push(["需重启生效", result.reboot_required]);
    }
    let html = rows.map(([k, v]) => `<div class="lanrow"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join("");
    if (result.readback) {
      html += `<h3 class="version-heading">${kind === "yolo" ? "设备端模型核验" : "升级后实测版本"}</h3>` +
        upgVersions(result.devices, result.version_warning, ver, kind);
    }
    const error = result.engine_error || st.error;
    if (error || st.state !== "done" || result.outcome === "updated") {
      let hint = result.readback ? "请查看上方设备实测状态。" : "确认设备可连接后，再次检查。";
      if (/recording or installing|device busy|installer busy|录制/i.test(error || "")) {
        hint = "设备仍在录制或处理其他安装任务，请先停录后再重试。";
      }
      if (result.outcome === "updated") {
        hint = error ? "已核对目标版本，异常详情可在下方展开查看。" : "已读取到目标设备的新版本。";
      } else if (st.state === "unconfirmed") {
        hint = "设备可能正在重启，上线后点「复核结果」重新读取。";
      }
      html += `<p class="version-note">${esc(hint)}</p>`;
      if (error) html += `<details><summary>详细日志 / 错误信息</summary><p class="muted">${esc(error)}</p></details>`;
    }
    $("#upgResultBody").innerHTML = html;
    const btn = $("#upgResultRefresh");
    const recheck = !!result.readback && st.state !== "done";
    btn.classList.toggle("hidden", !recheck);
    btn.parentElement.classList.toggle("single", !recheck);
    btn.disabled = false;
    btn.onclick = async () => {
      if (S.upg.running || S.busy) return;
      btn.disabled = true;
      btn.textContent = "复核中…";
      try {
        const checked = await post("/api/upgrade/recheck", {
          started: st.started, password: $("#upgPw").value || password,
        });
        if (checked.error && !checked.result) {
          toast(checked.error);
          return;
        }
        S.upg.lastOutcome = checked.state === "done" ? "done" : "failed";
        upgSync();
        upgRenderOutcome(checked, password);
        if (!$("#upgResult").classList.contains("hidden")) upgShowResult(checked, password);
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
    if (st.target_kind && KIND_META[st.target_kind]) {
      S.upg.kind = st.target_kind;
    }
    if (st.upgrade_mode === "head_only" || st.upgrade_mode === "head_wrists") {
      S.upg.mode = st.upgrade_mode;
    }
    if (st.pkgs) {
      Object.assign(S.upg.pkgs, st.pkgs);
      if (st.pkgs.bino?.source === "bundled" && st.pkgs.bino?.bundle_id) {
        S.upg.binoBundle = st.pkgs.bino.bundle_id;
      }
    } else if (st.pkg) {
      upgRenderPkg(st.pkg);
    }
    setUpgKind(S.upg.kind);
    if (st.state === "running") {
      S.upg.running = true;
      upgSync();
      $("#upgRunState").textContent = S.upg.kind === "yolo" ? "模型部署中" : "升级中";
      $("#upgLogCard").classList.remove("hidden");
      $("#upgLogCard").dataset.state = "running";
      renderUpgProgress(st);
      startUpgTimer(st.elapsed || 0);
      if (!$("#upgIp").value && st.host) $("#upgIp").value = st.host;
      if (window.AndroidDoctor && AndroidDoctor.keepAwake) AndroidDoctor.keepAwake(true);
      setBusy(true, undefined, false);
      upgPoll(false);
    } else if (st.result) {
      S.upg.lastOutcome = st.state === "done" ? "done" : "failed";
      if (!$("#upgIp").value && st.host) $("#upgIp").value = st.host;
      upgRenderOutcome(st);
      upgSync();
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

  function camRecentList() {
    try { return JSON.parse(localStorage.getItem("orbdoc_cam_recent") || "[]").slice(0, 5); }
    catch (_) { return []; }
  }

  function camSaveRecent(ip) {
    if (!ip) return;
    localStorage.setItem("orbdoc_cam_ip", ip);
    const list = [ip, ...camRecentList().filter((x) => x !== ip)].slice(0, 5);
    localStorage.setItem("orbdoc_cam_recent", JSON.stringify(list));
    camRenderRecent();
  }

  function camRenderRecent() {
    const row = $("#camRecentRow");
    if (!row) return;
    const list = camRecentList();
    row.classList.toggle("hidden", !list.length);
    row.innerHTML = list.map((ip) =>
      `<button type="button" class="cam-chip mono" data-cam-target="${esc(ip)}">最近：${esc(ip)}</button>`
    ).join("");
  }

  function camUpdateInlineFullscreen(on) {
    const card = $("#camInlineCard");
    if (!card) return;
    card.classList.toggle("is-full", !!on);
    if ($("#camInlineFull")) $("#camInlineFull").textContent = on ? "退出全屏" : "全屏";
  }

  async function camRefreshContext(autoFill = true) {
    if (S.demo) return;
    try {
      const ctx = await get("/api/camera/context");
      S.cam.ctx = ctx;
      const pill = $("#camNetBadge");
      if (pill) {
        pill.textContent = ctx.net_mode === "ap" ? "头戴热点" : (ctx.net_mode === "lan" ? "局域网" : "未连网");
        pill.className = "status-pill " + (ctx.net_mode === "none" ? "bad" : "ok");
      }
      if ($("#camNetLabel")) $("#camNetLabel").textContent = ctx.net_label || "已识别网络";
      if ($("#camNetDesc")) $("#camNetDesc").textContent = ctx.net_desc || "";

      const activeIp = (S.diag && S.diag.host) || ctx.active_host || "";
      const activeChip = $("#camActiveChip");
      if (activeChip) {
        if (activeIp) {
          const nm = (S.diag && S.diag.id_name) || ctx.active_name || "";
          activeChip.textContent = `当前头戴 ${nm ? nm + " · " : ""}${activeIp}`;
          activeChip.dataset.camTarget = activeIp;
          activeChip.classList.remove("hidden");
        } else {
          activeChip.classList.add("hidden");
        }
      }

      if (autoFill && $("#camTarget") && !$("#camTarget").value.trim()) {
        const pick = activeIp || ctx.suggested_ip || localStorage.getItem("orbdoc_cam_ip") || "";
        if (pick) $("#camTarget").value = pick;
      }
    } catch (_) {
      if ($("#camNetLabel")) $("#camNetLabel").textContent = "网络信息读取失败";
    }
  }

  function camBuildViewerUrl(res) {
    if (res && res.stream_kind === "cybercap_preview") {
      const params = new URLSearchParams({
        host: res.host || "",
        port: String(res.port || 80),
        scheme: res.scheme || "http",
        net_mode: (S.cam.ctx && S.cam.ctx.net_mode) || (res.context && res.context.net_mode) || "",
        name: res.device_name || "",
        raw: res.url || "",
        refresh: String(res.raw_refresh_ms || 1000),
        cams: JSON.stringify(res.cameras || [{ id: 0, name: "左目" }, { id: 1, name: "右目" }]),
      });
      return `${location.origin}/cam_player.html?${params.toString()}`;
    }
    return (res && res.url) || "";
  }

  function camCloseInline() {
    const frame = $("#camInlineFrame");
    if (frame && frame.hasAttribute("src")) frame.removeAttribute("src");
    const img = $("#camInlineImg");
    if (img) img.removeAttribute("src");
    const card = $("#camInlineCard");
    if (card) card.classList.add("hidden");
    camUpdateInlineFullscreen(false);
  }

  function camOpenUrl(res) {
    if (!res || !res.url) return;
    camCloseInline();
    const url = res.url;
    const viewUrl = camBuildViewerUrl(res);
    const title = `实时镜头 · ${res.device_name ? res.device_name + " (" + res.host + ")" : res.host}`;
    if (res.stream_kind !== "rtsp" && window.AndroidDoctor && AndroidDoctor.openCameraPreview) {
      AndroidDoctor.openCameraPreview(viewUrl, title);
      return;
    }
    const card = $("#camInlineCard");
    const img = $("#camInlineImg");
    const frame = $("#camInlineFrame");
    const empty = $("#camInlineEmpty");
    if (!card) return;
    card.classList.remove("hidden");
    if ($("#camInlineTitle")) $("#camInlineTitle").textContent = title;
    img.classList.add("hidden");
    frame.classList.add("hidden");
    empty.classList.add("hidden");
    frame.src = "about:blank";
    img.removeAttribute("src");

    if (res.stream_kind === "mjpeg" || res.stream_kind === "image") {
      const sep = url.includes("?") ? "&" : "?";
      img.src = `${url}${sep}_ts=${Date.now()}`;
      img.classList.remove("hidden");
    } else if (res.stream_kind === "rtsp" || !res.inline_supported) {
      empty.innerHTML = `检测到 RTSP 视频流（<code>${esc(url)}</code>），内嵌网页无法直接解码 RTSP。<br>请点击右上角「浏览器打开」调用手机播放器打开。`;
      empty.classList.remove("hidden");
    } else {
      frame.src = viewUrl;
      frame.classList.remove("hidden");
    }
  }

  async function camRunProbe(autoOpen = true) {
    if (S.cam.probing) return;
    const target = ($("#camTarget").value || "").trim();
    const port = ($("#camPort").value || "").trim();
    const path = ($("#camPath").value || "/").trim() || "/";
    if (!target) {
      toast("请先输入头戴 IP 或点击「扫描头戴设备」");
      return;
    }

    camCloseInline();
    S.cam.probing = true;
    const openBtn = $("#camOpenBtn");
    const probeBtn = $("#camProbeOnlyBtn");
    openBtn.disabled = true;
    probeBtn.disabled = true;
    openBtn.textContent = "正在探测镜头服务…";

    const card = $("#camProbeCard");
    card.classList.remove("hidden");
    $("#camProbePill").textContent = "探测中";
    $("#camProbePill").className = "status-pill";
    $("#camProbeMsg").textContent = `正在检测 ${target} 的连通性与视频流服务…`;
    $("#camProbeMeta").textContent = "";
    $("#camProbeHint").classList.add("hidden");
    $("#camProbeActions").classList.add("hidden");

    let r;
    try {
      r = await post("/api/camera/probe", { target, port: port || undefined, path });
    } catch (_) {
      r = { ok: false, error: "后台接口不可用", hint: "请稍后重试或重新打开设备医生服务。" };
    }
    S.cam.probing = false;
    openBtn.disabled = false;
    probeBtn.disabled = false;
    openBtn.textContent = "检测并打开实时镜头";

    if (r && r.context) {
      S.cam.ctx = r.context;
    }

    if (r && r.ok) {
      S.cam.lastProbe = r;
      camSaveRecent(r.host);
      $("#camProbePill").textContent = "已连通";
      $("#camProbePill").className = "status-pill ok";
      $("#camProbeMsg").textContent = r.message || `已连通 ${r.url}`;
      $("#camProbeMeta").textContent = `${r.url} · HTTP ${r.status_code}${r.content_type ? " · " + r.content_type : ""}`;
      if (r.stream_kind === "rtsp") {
        $("#camProbeHint").textContent = "提示：RTSP 流需调用外部播放器打开，可点击下方「外部浏览器打开」。";
        $("#camProbeHint").classList.remove("hidden");
      } else if (r.stream_kind === "cybercap_preview") {
        $("#camProbeHint").textContent = r.recording === false
          ? "设备尚未录制。开始录制后，左右目会在同一屏显示。"
          : "默认双目同屏。手机依次取帧，连接较慢时会降低刷新频率。";
        $("#camProbeHint").classList.remove("hidden");
      } else {
        $("#camProbeHint").classList.add("hidden");
      }
      $("#camProbeActions").classList.remove("hidden");
      if (autoOpen) camOpenUrl(r);
      return;
    }

    S.cam.lastProbe = null;
    if ($("#camInlineCard")) $("#camInlineCard").classList.add("hidden");
    $("#camProbePill").textContent = "不可达";
    $("#camProbePill").className = "status-pill bad";
    $("#camProbeMsg").textContent = (r && r.error) || "无法访问头戴镜头服务";
    $("#camProbeMeta").textContent = (r && r.url) ? `检测地址：${r.url}` : "";
    if (r && r.hint) {
      $("#camProbeHint").textContent = r.hint;
      $("#camProbeHint").classList.remove("hidden");
    }
    toast((r && r.error) || "镜头服务不可达");
  }

  async function camScanHeadsets() {
    if (S.cam.scanning || S.cam.probing) return;
    const btn = $("#camScanBtn");
    S.cam.scanning = true;
    btn.disabled = true;
    btn.textContent = "正在扫描…";
    $("#camFoundList").innerHTML = "";
    try {
      const pw = (S.pw || S.invPw || "").trim() || undefined;
      const r = await post("/api/scan", { password: pw, enrich: true });
      const items = (r && r.found) || [];
      if (!items.length) {
        $("#camFoundList").innerHTML = `<p class="muted" style="font-size:12px;margin:4px 0 0">未扫描到头戴设备，请确认手机已接入设备 Wi-Fi 或热点（192.168.50.1）。</p>`;
        return;
      }
      const heads = items.filter((d) => d.role === "head");
      const list = heads.length ? heads : items;
      $("#camFoundList").innerHTML = list.map((d) => {
        const meta = [d.name ? `编号 ${d.name}` : "", d.role === "head" ? "头戴" : (d.role || ""), d.version ? `v${d.version}` : ""].filter(Boolean).join(" · ") || d.banner || "SSH 设备";
        return `<button type="button" class="scanitem" data-cam-pick="${esc(d.ip)}">
          <b class="mono">${esc(d.ip)}</b><span>${esc(meta)}</span>
        </button>`;
      }).join("");
    } catch (_) {
      $("#camFoundList").innerHTML = `<p class="muted" style="font-size:12px;margin:4px 0 0;color:#fca5a5">扫描失败，请确认设备网络已连接。</p>`;
    } finally {
      S.cam.scanning = false;
      btn.disabled = false;
      btn.textContent = "扫描头戴设备";
    }
  }

  function camEnter() {
    camRenderRecent();
    camRefreshContext(true);
  }

  function setTab(tab) {
    S.tab = tab;
    document.querySelectorAll(".tabbtn").forEach((b) => {
      b.classList.toggle("active", b.dataset.tab === tab);
      b.setAttribute("aria-selected", b.dataset.tab === tab ? "true" : "false");
    });
    const inv = tab === "inv";
    const upg = tab === "upg";
    const cam = tab === "cam";
    if (!cam) camCloseInline();
    $("#invScreen").classList.toggle("hidden", !inv);
    $("#upgScreen").classList.toggle("hidden", !upg);
    if ($("#camScreen")) $("#camScreen").classList.toggle("hidden", !cam);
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
    } else if (cam) {
      $("#connectScreen").classList.add("hidden");
      $("#resultScreen").classList.add("hidden");
      $("#actionBar").classList.add("hidden");
      camEnter();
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
    const t = ev.target.closest("[data-ip],[data-expand],[data-fix],[data-close],[data-tab],[data-invexpand],[data-invrow],[data-eye],[data-upg-kind],[data-quick-kind],[data-upg-mode]");
    if (!t) return;
    if (t.dataset.eye) {
      const inp = document.getElementById(t.dataset.eye);
      if (inp) inp.type = inp.type === "password" ? "text" : "password";
    } else if (t.dataset.tab) {
      setTab(t.dataset.tab);
    } else if (t.dataset.upgKind) {
      setUpgKind(t.dataset.upgKind);
    } else if (t.dataset.upgMode) {
      setUpgMode(t.dataset.upgMode);
    } else if (t.dataset.quickKind) {
      upgQuickStart(t.dataset.quickKind);
    } else if (t.dataset.invrow != null) {
      const card = document.getElementById("invc" + t.dataset.invrow);
      if (card) {
        document.querySelectorAll(".invcart.highlight").forEach((c) => c.classList.remove("highlight"));
        card.classList.add("highlight");
        card.scrollIntoView({ behavior: "smooth", block: "center" });
      }
    } else if (t.dataset.invexpand != null) {
      const el = document.getElementById("invr" + t.dataset.invexpand);
      if (el) el.classList.toggle("hidden");
    } else if (t.dataset.ip) {
      $("#ipInput").value = t.dataset.ip;
      if (t.closest("#scanResult")) doConnect(t.dataset.ip);
    } else if (t.dataset.expand != null) {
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
    if (window.AndroidDoctor && AndroidDoctor.pickPackage) {
      AndroidDoctor.pickPackage(S.upg.kind);
    } else if (window.AndroidDoctor && AndroidDoctor.pickZip) {
      AndroidDoctor.pickZip();
    }
  });
  $("#upgLoadBtn").addEventListener("click", () => upgPrepare(($("#upgZipPath").value || "").trim(), S.upg.kind));
  $("#upgUseBundled").addEventListener("click", async () => {
    if (await upgEnsureBundled(true, S.upg.kind)) $("#upgPackageOptions").open = false;
  });
  $("#upgScanBtn").addEventListener("click", upgScan);
  $("#upgFound").addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-upgip]");
    if (b) upgOneClick(b.dataset.upgip);
  });
  $("#upgTargetForm").addEventListener("submit", (ev) => {
    ev.preventDefault();
    upgOneClick();
  });
  $("#upgIp").addEventListener("input", () => { S.upg.lastOutcome = ""; upgRenderDevices(null); upgSync(); });
  document.querySelectorAll("[data-upg-preset]").forEach((b) => b.addEventListener("click", () => {
    if (S.busy || S.upg.running) return;
    $("#upgIp").value = b.dataset.upgPreset;
    S.upg.lastOutcome = "";
    upgRenderDevices(null);
    upgSync();
  }));
  $("#upgQuickBtn").addEventListener("click", () => upgQuickStart("bino"));
  $("#homeUpgBtn").addEventListener("click", () => upgQuickStart(S.upg.kind));
  if ($("#resCameraBtn")) {
    $("#resCameraBtn").addEventListener("click", () => {
      const host = (S.diag && S.diag.host) || "";
      setTab("cam");
      if (host) {
        $("#camTarget").value = host;
        camRunProbe(true);
      }
    });
  }
  if ($("#camForm")) {
    $("#camForm").addEventListener("submit", (ev) => {
      ev.preventDefault();
      camRunProbe(true);
    });
    $("#camProbeOnlyBtn").addEventListener("click", () => camRunProbe(false));
    $("#camCtxRefreshBtn").addEventListener("click", () => camRefreshContext(false));
    $("#camApChip").addEventListener("click", () => {
      $("#camTarget").value = "192.168.50.1";
      camRunProbe(true);
    });
    $("#camActiveChip").addEventListener("click", () => {
      const ip = $("#camActiveChip").dataset.camTarget || "";
      if (ip) {
        $("#camTarget").value = ip;
        camRunProbe(true);
      }
    });
    $("#camRecentRow").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-cam-target]");
      if (btn) {
        $("#camTarget").value = btn.dataset.camTarget;
        camRunProbe(true);
      }
    });
    $("#camScanBtn").addEventListener("click", camScanHeadsets);
    $("#camFoundList").addEventListener("click", (ev) => {
      const btn = ev.target.closest("[data-cam-pick]");
      if (btn) {
        $("#camTarget").value = btn.dataset.camPick;
        camRunProbe(true);
      }
    });
    $("#camLaunchBtn").addEventListener("click", () => {
      if (S.cam.lastProbe) camOpenUrl(S.cam.lastProbe);
    });
    const openExt = () => {
      const url = (S.cam.lastProbe && S.cam.lastProbe.url) || "";
      if (!url) return;
      if (window.AndroidDoctor && AndroidDoctor.openExternalUrl) {
        AndroidDoctor.openExternalUrl(url);
      } else {
        window.open(url, "_blank", "noopener");
      }
    };
    $("#camExtBtn").addEventListener("click", openExt);
    $("#camInlineExt").addEventListener("click", openExt);
    $("#camInlineReload").addEventListener("click", () => {
      if (S.cam.lastProbe) camOpenUrl(S.cam.lastProbe);
    });
    $("#camInlineFull").addEventListener("click", () => {
      const on = !$("#camInlineCard").classList.contains("is-full");
      camUpdateInlineFullscreen(on);
    });
  }
  window.onDoctorZip = (path) => upgPrepare(path, "bino");
  window.onDoctorPackage = (path, kind) => upgPrepare(path, kind || S.upg.kind);
  if (!(window.AndroidDoctor && (AndroidDoctor.pickPackage || AndroidDoctor.pickZip))) {
    $("#upgPickBtn").classList.add("hidden");
    $("#upgManual").classList.remove("hidden");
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
    $("#invTableBody").innerHTML = "";
    S.inv = null;
    window.scrollTo({ top: 0, behavior: "smooth" });
  });

  // 初始化
  const savedIp = localStorage.getItem("orbdoc_ip");
  if (savedIp) $("#ipInput").value = savedIp;
  renderRecent();
  setUpgKind("bino");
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
