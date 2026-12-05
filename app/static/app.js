/* NFSv3 READDIRPLUS 演练台前端（零依赖原生 JS） */
"use strict";

const CFG = JSON.parse(document.getElementById("boot-config").textContent);
const SC = CFG.scenario;

const $ = (id) => document.getElementById(id);

const scan = { history: [], viewIndex: -1 };
let pollTimer = null;

/* ------------------------------------------------------------- utilities */
function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
function sleep(ms) { return new Promise((r) => setTimeout(r, ms)); }

let toastTimer = null;
function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = `toast ${kind}`;
  t.textContent = msg;
  document.body.appendChild(t);
  requestAnimationFrame(() => t.classList.add("show"));
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.classList.remove("show"); setTimeout(() => t.remove(), 300); }, 3200);
}

async function api(path, options = {}) {
  const resp = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...options,
    body: options.body ? JSON.stringify(options.body) : undefined,
  });
  let data = null;
  try { data = await resp.json(); } catch (_) { /* non-json */ }
  if (!resp.ok) {
    const err = new Error(data?.error || `HTTP ${resp.status} ${resp.statusText}`);
    err.status = resp.status;
    err.data = data;
    throw err;
  }
  return data;
}

async function waitForHealth(timeoutMs = 60000) {
  const deadline = Date.now() + timeoutMs;
  let lastErr = null;
  while (Date.now() < deadline) {
    try {
      const resp = await fetch("/api/health", { cache: "no-store" });
      const h = await resp.json();
      if (h && h.ok) return h;
    } catch (e) { lastErr = e; }
    await sleep(800);
  }
  throw lastErr || new Error("等待服务恢复超时");
}

async function rpcReadDirPlus(payload) {
  return api("/api/nfs/readdirplus", { method: "POST", body: payload });
}
async function rpcRead(fh) {
  return api("/api/nfs/read", { method: "POST", body: { fh } });
}
async function rpcLookup(name) {
  return api("/api/nfs/lookup", { method: "POST", body: { name } });
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("句柄 hex 已复制", "ok");
  } catch (_) {
    const ta = document.createElement("textarea");
    ta.value = text; document.body.appendChild(ta); ta.select();
    document.execCommand("copy"); ta.remove();
    toast("句柄 hex 已复制（降级方式）", "ok");
  }
}

function currentPolicy() {
  return document.querySelector('input[name="policy"]:checked')?.value || CFG.default_policy;
}
function currentPageSize() { return parseInt($("page-size").value, 10) || 2; }

/* ------------------------------------------------------------- scan panel */
function renderRaw(req, res) {
  $("raw-request").textContent = JSON.stringify(req, null, 2);
  $("raw-response").textContent = JSON.stringify(res, null, 2);
}

function renderCursor(req, res) {
  $("cur-cookie").textContent = String(req.cookie ?? 0);
  $("cur-verf").textContent = res?.cookieverf || "（零 verifier，首页）";
  $("cur-mode").textContent = res?.verifier_mode
    ? `${res.verifier_mode}${res.verifier_mode === "snapshot" ? ` #${res.snapshot_seq}` : ""}`
    : (res?.status_name || "—");
  $("cur-version").textContent = res?.dir_version != null ? `gen=${res.dir_version}` : "—";
}

function renderEntriesTable(res) {
  const tbody = $("entries-body");
  tbody.innerHTML = "";
  if (!res || res.ok === false) {
    const tr = document.createElement("tr");
    tr.className = "row-bad-cookie";
    tr.innerHTML = `<td colspan="6">
      <strong style="color:var(--bad)">${esc(res?.status_name || "NFS 错误")}（status=${esc(res?.status)}）</strong><br>
      ${esc(res?.error || "请求失败")}<br>
      <span class="hint">${esc(res?.next_action || "请从 cookie=0 重新扫描")}</span>
    </td>`;
    tbody.appendChild(tr);
    return;
  }
  if (!res.entries || res.entries.length === 0) {
    tbody.innerHTML = `<tr class="placeholder"><td colspan="6">本页没有条目（eof=${res.eof}）。</td></tr>`;
    return;
  }
  for (const e of res.entries) {
    const tr = document.createElement("tr");
    const shortFh = e.fh.length > 20 ? `${e.fh.slice(0, 12)}…${e.fh.slice(-8)}` : e.fh;
    tr.innerHTML = `
      <td><span class="cookie-badge">${esc(e.cookie)}</span></td>
      <td class="name-cell">${esc(e.name)}</td>
      <td>${esc(e.fileid)}</td>
      <td><span class="fh-cell" title="${esc(e.fh)}">${esc(shortFh)}</span>
          <button class="btn ghost small copy-fh" data-fh="${esc(e.fh)}">复制</button></td>
      <td>${esc(e.attributes.size)} B</td>
      <td><button class="btn small primary read-fh" data-fh="${esc(e.fh)}" data-name="${esc(e.name)}">读正文</button></td>`;
    tbody.appendChild(tr);
  }
  tbody.querySelectorAll(".read-fh").forEach((btn) => {
    btn.addEventListener("click", () => {
      $("read-fh").value = btn.dataset.fh;
      readHandle(btn.dataset.fh);
    });
  });
  tbody.querySelectorAll(".copy-fh").forEach((btn) => {
    btn.addEventListener("click", () => copyText(btn.dataset.fh));
  });
}

function renderScanView() {
  const item = scan.history[scan.viewIndex];
  if (!item) {
    $("page-indicator").textContent = "尚未扫描";
    $("btn-prev").disabled = true;
    $("btn-next").disabled = true;
    return;
  }
  const { req, res } = item;
  renderCursor(req, res);
  renderEntriesTable(res);
  renderRaw(req, res);
  const totalPagesHint = res.ok && res.total_in_version != null
    ? `版本内共 ${res.total_in_version} 条` : "";
  if (res.ok === false) {
    $("page-indicator").textContent = `第 ${scan.viewIndex + 1} 次请求 · ${res.status_name} —— 需重扫`;
  } else {
    const pageNo = scan.viewIndex + 1;
    const tail = res.eof
      ? "EOF（列表结束）"
      : `下一页 cookie=${res.next_cookie}`;
    $("page-indicator").textContent = `第 ${pageNo} 页 · 本页 ${res.returned} 条 · ${totalPagesHint} · ${tail}`;
  }
  $("btn-prev").disabled = scan.viewIndex <= 0;
  $("btn-next").disabled = !(res.ok && !res.eof);
}

async function startScan() {
  const req = { cookie: 0, cookieverf: "", page_size: currentPageSize(), policy: currentPolicy() };
  const res = await rpcReadDirPlus(req);
  scan.history = [{ req, res }];
  scan.viewIndex = 0;
  renderScanView();
  return res;
}

async function nextPage() {
  const cur = scan.history[scan.viewIndex];
  if (!cur || cur.res.ok === false || cur.res.eof) return;
  const req = {
    cookie: cur.res.next_cookie,
    cookieverf: cur.res.cookieverf,
    page_size: currentPageSize(),
  };
  const res = await rpcReadDirPlus(req);
  scan.history.push({ req, res });
  scan.viewIndex = scan.history.length - 1;
  renderScanView();
  if (res.ok === false && res.status === 10003) {
    toast("旧游标被拒：NFS3ERR_BAD_COOKIE，请点「开始 / 回到首页」重扫", "err");
  }
}

async function prevPage() {
  if (scan.viewIndex <= 0) return;
  scan.viewIndex -= 1;
  const item = scan.history[scan.viewIndex];
  // 用原成对游标重新发一次请求（幂等），刷新原始报文
  try {
    const res = await rpcReadDirPlus(item.req);
    scan.history[scan.viewIndex] = { req: item.req, res };
  } catch (e) { /* 保留缓存渲染 */ }
  renderScanView();
}

/* ------------------------------------------------------------- reader */
async function readHandle(fh) {
  const box = $("reader-result");
  box.innerHTML = `<p class="hint">正在 READ ${esc(fh.slice(0, 24))}…</p>`;
  try {
    const res = await rpcRead(fh);
    if (res.ok === false) {
      box.innerHTML = `<div class="error-box">${esc(res.status_name)}（${esc(res.status)}）<br>${esc(res.error)}</div>`;
      return;
    }
    const content = res.text_utf8 != null ? res.text_utf8 : `（非 UTF-8 数据，${res.bytes_read} 字节，base64 已在 API 响应中）`;
    box.innerHTML = `
      <div class="reader-meta">
        <span class="chip">解析到当前名: ${esc(res.resolved_name)}</span>
        <span class="chip">fileid/inode: ${esc(res.fileid)}</span>
        <span class="chip">size: ${esc(res.size)} B</span>
        <span class="chip">eof: ${esc(res.eof)}</span>
        <button class="btn ghost small" id="reader-copy-fh">复制句柄</button>
      </div>
      <pre class="content">${esc(content)}</pre>`;
    $("reader-copy-fh").addEventListener("click", () => copyText(fh));
  } catch (e) {
    box.innerHTML = `<div class="error-box">READ 失败：${esc(e.message)}</div>`;
  }
}

/* ------------------------------------------------------------- state panel */
async function refreshState() {
  try {
    const s = await api("/api/state");
    const badge = $("health-badge");
    badge.className = "health ok";
    $("health-text").textContent = `服务正常 · 目录代际 ${s.dir_version} · ${s.entries.length} 个目录项`;

    const live = $("live-body");
    live.innerHTML = "";
    for (const e of s.entries) {
      const tr = document.createElement("tr");
      tr.innerHTML = `<td>${esc(e.name)}</td><td>${esc(e.fileid)}</td>
        <td><span class="cookie-badge">${esc(e.cookie ?? "—")}</span></td><td>${esc(e.attributes.size)}</td>`;
      live.appendChild(tr);
    }

    const snap = $("snap-list");
    if (!s.snapshots.length) {
      snap.innerHTML = `<p class="hint">暂无快照（选择「快照一致扫描」并开始后出现）。</p>`;
    } else {
      snap.innerHTML = "";
      for (const sn of s.snapshots.slice(0, 8)) {
        const div = document.createElement("div");
        div.className = "snap-item";
        div.innerHTML = `<strong>快照 #${sn.seq}</strong> <span class="tl-tag">${esc(sn.verifier)}</span>
          <div class="hint">${esc(sn.created_at)} · 创建于 gen=${sn.dir_version_at_create} · 冻结 ${sn.count} 条：${esc(sn.names.join(", "))}</div>`;
        snap.appendChild(div);
      }
    }

    const ev = $("event-list");
    ev.innerHTML = "";
    for (const e of [...s.events].reverse().slice(0, 40)) {
      const li = document.createElement("li");
      li.className = `kind-${esc(e.kind)}`;
      li.innerHTML = `<span class="ev-ts">${esc(e.ts.slice(11, 19))}</span>${esc(e.message)}`;
      ev.appendChild(li);
    }
  } catch (e) {
    $("health-badge").className = "health bad";
    $("health-text").textContent = `连接失败：${e.message}`;
  }
}

/* ------------------------------------------------------------- fault panel */
async function refreshFaults() {
  const box = $("fault-status");
  if (!box) return;
  try {
    const r = await api("/api/debug/faults");
    const f = r.faults || {};
    const armed = !!(f.meta_write_fail_once || f.crash_point);
    box.classList.toggle("armed", armed);
    box.textContent =
      `enabled=${f.enabled} · meta_write_fail_once=${f.meta_write_fail_once} · crash_point=${f.crash_point || "（未武装）"}\n` +
      `可选崩溃点：${(f.valid_crash_points || []).join(", ")}`;
  } catch (e) {
    box.classList.remove("armed");
    box.textContent = `故障注入接口不可用：${e.message}（若服务以 NFS_ENABLE_FAULTS=0 启动则该卡停用）`;
  }
}

/* ------------------------------------------------------------- timeline */
function addTlStep(tl, title, kind = "info", body = "", payload = null) {
  const div = document.createElement("div");
  div.className = `tl-step ${kind}`;
  const titleEl = document.createElement("div");
  titleEl.className = "tl-title";
  titleEl.textContent = title;
  div.appendChild(titleEl);
  if (body) {
    const b = document.createElement("div");
    b.className = "tl-body";
    b.textContent = body;
    div.appendChild(b);
  }
  if (payload != null) {
    const pre = document.createElement("pre");
    pre.textContent = typeof payload === "string" ? payload : JSON.stringify(payload, null, 2);
    div.appendChild(pre);
  }
  tl.appendChild(div);
  tl.scrollTop = tl.scrollHeight;
  return div;
}

function addConclusion(tl, pass, text) {
  const div = document.createElement("div");
  div.className = `tl-conclusion ${pass ? "pass" : "fail"}`;
  div.textContent = `${pass ? "✅ 核对通过" : "❌ 核对失败"}：${text}`;
  tl.appendChild(div);
  tl.scrollTop = tl.scrollHeight;
}

function setScenarioButtonsBusy(busy) {
  $("btn-run-selected").disabled = busy;
  $("btn-run-dual").disabled = busy;
  $("btn-run-selected").textContent = busy ? "执行中…" : "按当前策略执行";
}

async function freshFullScan(policy) {
  const pages = [];
  const reqs = [];
  let cookie = 0;
  let verf = "";
  for (let i = 0; i < 20; i++) {
    const req = { cookie, cookieverf: verf, page_size: 2, policy: i === 0 ? policy : undefined };
    const res = await rpcReadDirPlus(req);
    reqs.push(req);
    if (res.ok === false) { pages.push(res); break; }
    pages.push(res);
    if (res.eof) break;
    cookie = res.next_cookie;
    verf = res.cookieverf;
  }
  return { pages, reqs, names: pages.filter((p) => p.ok).flatMap((p) => p.entries.map((e) => e.name)) };
}

async function runOneRound(policy, tl) {
  const checks = [];
  const check = (name, ok, detail) => { checks.push({ name, ok, detail }); };

  addTlStep(tl, `■ 第一轮 / 策略=${policy}：重置并准备 a/b/c/d`, "info", `标准场景：${SC.files.join(", ")}，每页 ${SC.page_size} 条`);
  const resetRes = await api("/api/reset", { method: "POST", body: {} });
  addTlStep(tl, "步骤 0 · POST /api/reset", "ok",
    `已播种 ${resetRes.seeded.join(", ")}；dir_version=${resetRes.dir_version}；旧快照已清空`);
  await sleep(80);

  // 1) 首页
  const p1Req = { cookie: 0, cookieverf: "", page_size: SC.page_size, policy };
  const p1 = await rpcReadDirPlus(p1Req);
  scan.history = [{ req: p1Req, res: p1 }]; scan.viewIndex = 0; renderScanView();
  const page1Names = (p1.entries || []).map((e) => e.name);
  check("首页返回 [a, b]", p1.ok && page1Names.join(",") === "a,b", `实际：[${page1Names.join(", ")}]，verf=${p1.cookieverf}`);
  addTlStep(tl, "步骤 1 · 读首页 READDIRPLUS(cookie=0)", p1.ok ? "ok" : "bad",
    `条目 [${page1Names.join(", ")}]；next_cookie=${p1.next_cookie}；cookieverf=${p1.cookieverf}（${p1.verifier_mode}）；eof=${p1.eof}`,
    p1);
  const bOld = p1.entries.find((e) => e.name === SC.rename_src);
  const fhOld = bOld.fh;
  const oldRead = await rpcRead(fhOld);
  const oldText = oldRead.text_utf8 || "";
  check("旧 b 句柄可 READ 且含原始标记", oldRead.ok && oldText.includes(SC.old_b_marker),
    `fh=${fhOld.slice(0, 20)}… resolved=${oldRead.resolved_name}，含标记=${oldText.includes(SC.old_b_marker)}`);
  addTlStep(tl, "步骤 2 · 凭 b 旧句柄 READ（变异前）", "ok",
    `fileid=${oldRead.fileid}，${oldRead.size} 字节；正文首行：${oldText.split("\n")[0]}`);

  // 2) 改名
  const ren = await api("/api/ops/rename", { method: "POST", body: { src: SC.rename_src, dst: SC.rename_dst } });
  check("rename 后句柄不变", ren.ok && ren.handle_unchanged === true,
    `${SC.rename_src} -> ${SC.rename_dst}；handle_unchanged=${ren.handle_unchanged}；dir_version=${ren.dir_version}`);
  addTlStep(tl, `步骤 3 · RENAME ${SC.rename_src} -> ${SC.rename_dst}`, "warn",
    `inode/fileid=${ren.dst_entry.fileid} 不变，句柄 ${ren.handle_after_rename.slice(0, 20)}… 与旧句柄相同；目录代际 -> ${ren.dir_version}`);

  // 3) 新建 b
  const cre = await api("/api/ops/create", { method: "POST", body: { name: SC.recreate_name, content: SC.new_b_content } });
  check("新建 b 成功（O_EXCL）", cre.ok && cre.entry.name === "b",
    `新 b fileid=${cre.entry.fileid}，fh=${cre.entry.fh.slice(0, 20)}…，${cre.entry.attributes.size} 字节`);
  addTlStep(tl, `步骤 4 · CREATE 新 ${SC.recreate_name}（不同正文）`, "warn",
    `新 inode=${cre.entry.fileid}；内容标记 ${SC.new_b_marker}`);

  // 4) 句柄对照
  const readOldAfter = await rpcRead(fhOld);
  const lookup0b = await rpcLookup(SC.rename_dst);
  const lookupB = await rpcLookup(SC.recreate_name);
  const readNewB = await rpcRead(lookupB.entry.fh);
  const oldKept = readOldAfter.ok && readOldAfter.resolved_name === SC.rename_dst && readOldAfter.text_utf8 === oldText;
  check("旧句柄读到原文件（现名 0-b，正文逐字不变）", oldKept,
    `resolved=${readOldAfter.resolved_name}；正文与变异前完全一致=${readOldAfter.text_utf8 === oldText}`);
  check("0-b 的句柄 == b 旧句柄", lookup0b.ok && lookup0b.entry.fh === fhOld,
    `lookup(${SC.rename_dst}).fh == 首页 b.fh`);
  check("新 b 的句柄 != 旧 b 句柄", lookupB.ok && lookupB.entry.fh !== fhOld,
    `新 b fh=${lookupB.entry.fh.slice(0, 20)}… vs 旧 fh=${fhOld.slice(0, 20)}…`);
  check("新 b 正文是新内容标记", readNewB.ok && (readNewB.text_utf8 || "").includes(SC.new_b_marker),
    `新 b 正文首行：${(readNewB.text_utf8 || "").split("\n")[0]}`);
  addTlStep(tl, "步骤 5 · 打开 b 的旧句柄 + 对照新 b / 0-b", oldKept ? "ok" : "bad",
    `旧句柄 READ -> 当前名「${readOldAfter.resolved_name}」，正文仍是 ${SC.old_b_marker}\n` +
    `lookup(0-b) 句柄 == 旧句柄；lookup(b) 是新 inode ${lookupB.entry.fileid}，正文含 ${SC.new_b_marker}`,
    { old_handle_read: readOldAfter, lookup_0b: lookup0b, lookup_new_b: lookupB, read_new_b: readNewB });

  // 5) 旧游标续读（关键分叉）
  const contReq = { cookie: p1.next_cookie, cookieverf: p1.cookieverf, page_size: SC.page_size };
  const cont = await rpcReadDirPlus(contReq);
  let rescanHappened = false;
  let cursorPathNames = null; // 走旧游标路径得到的完整列表
  let rescanNames = null;

  if (policy === "strict") {
    const bad = cont.ok === false && cont.status === 10003;
    check("旧 cookie+verf 续读返回 NFS3ERR_BAD_COOKIE(10003)", bad,
      cont.ok ? `意外成功：[${(cont.entries||[]).map(e=>e.name).join(",")}]` : `${cont.status_name}：${cont.error}`);
    addTlStep(tl, "步骤 6 · 用旧成对游标续读（cookie=2 + 旧 verifier）", bad ? "bad" : "warn",
      bad ? `收到 ${cont.status_name}（${cont.status}）：${cont.error}` : "未返回 BAD_COOKIE",
      cont);
    if (bad) {
      rescanHappened = true;
      const fresh = await freshFullScan("strict");
      rescanNames = fresh.names;
      cursorPathNames = null; // 旧游标被拒，原列表未能续完
      scan.history = fresh.reqs.map((req, i) => ({ req, res: fresh.pages[i] }));
      scan.viewIndex = 0; renderScanView();
      const expected = ["0-b", "a", "b", "c", "d"];
      check("重扫完整列表 == [0-b, a, b, c, d]（字典序，0-b 排最前）",
        JSON.stringify(rescanNames) === JSON.stringify(expected),
        `实际重扫列表：[${rescanNames.join(", ")}]`);
      addTlStep(tl, "步骤 7 · 客户端从 cookie=0 重扫并逐页读完", "info",
        `重扫共 ${fresh.pages.filter(p=>p.ok).length} 页，完整列表：[${rescanNames.join(", ")}]\n` +
        `首页即 [0-b, a]（改名后的 0-b 因 '0' < 'a' 排在最前），新 b 与 c、d 在后。`,
        fresh.pages);
    }
  } else {
    const okCont = cont.ok === true && cont.status === 0;
    const contNames = (cont.entries || []).map((e) => e.name);
    check("快照旧游标续读成功，返回原版第二页 [c, d] 且 eof=true",
      okCont && contNames.join(",") === "c,d" && cont.eof === true,
      `实际：[${contNames.join(", ")}] eof=${cont.eof} mode=${cont.verifier_mode}`);
    addTlStep(tl, "步骤 6 · 用旧成对游标续读快照（cookie=2 + 快照 verifier）", okCont ? "ok" : "bad",
      okCont ? `返回 [${contNames.join(", ")}]，eof=true；${cont.note}` : JSON.stringify(cont), cont);
    if (okCont) {
      scan.history.push({ req: contReq, res: cont });
      scan.viewIndex = scan.history.length - 1; renderScanView();
      cursorPathNames = [...page1Names, ...contNames];
      check("一次扫描完整取自同一版目录 == [a, b, c, d]",
        cursorPathNames.join(",") === "a,b,c,d", `旧游标拼出的完整列表：[${cursorPathNames.join(", ")}]`);
      const fresh = await freshFullScan("snapshot");
      rescanNames = fresh.names;
      check("变更后全新扫描反映新目录 == [0-b, a, b, c, d]",
        JSON.stringify(rescanNames) === JSON.stringify(["0-b", "a", "b", "c", "d"]),
        `新扫描列表：[${rescanNames.join(", ")}]`);
      addTlStep(tl, "步骤 7 · 另起全新快照扫描对照当前目录", "info",
        `新列表：[${rescanNames.join(", ")}]；旧快照 #${cont.snapshot_seq} 仍冻结 [a,b,c,d]。`,
        fresh.pages);
    }
  }

  const pass = checks.every((c) => c.ok);
  const summary = { policy, checks, pass, rescanHappened, cursorPathNames, rescanNames,
    oldText, newText: readNewB.text_utf8 || "", fhOld, fhNew: lookupB.entry?.fh };
  addConclusion(tl, pass,
    `策略 ${policy}：${rescanHappened ? "旧游标被拒 → 已重扫" : "旧游标继续原列表，未重扫"}；` +
    `关键核对 ${checks.filter((c) => c.ok).length}/${checks.length} 通过。`);
  return summary;
}

function renderDualConclusion(tl, r1, r2) {
  const allPass = r1.pass && r2.pass;
  const div = document.createElement("div");
  div.className = `tl-conclusion ${allPass ? "pass" : "fail"}`;
  div.innerHTML = "";
  div.textContent =
    `双策略对照完成：严格模式 ${r1.pass ? "✓" : "✗"}（${r1.rescanHappened ? "发生重扫，新列表 [" + r1.rescanNames.join(", ") + "]" : "未重扫"}）；` +
    `快照模式 ${r2.pass ? "✓" : "✗"}（旧游标续完原列表 [${(r2.cursorPathNames || []).join(", ")}]，未重扫；新扫描 [${r2.rescanNames.join(", ")}]）。` +
    `两种模式下旧 b 句柄都读到原始正文，新 b 都是新 inode。`;
  tl.appendChild(div);
}

/* ------------------------------------------------- overwrite b->c drill */
async function runOverwriteRound(tl) {
  const checks = [];
  const check = (name, ok, detail) => { checks.push({ name, ok, detail }); };

  addTlStep(tl, "■ 覆盖改名可靠性专项：重置并准备 a/b/c/d", "info",
    `场景 b → c（目标 c 已存在），每页 ${SC.page_size} 条，strict 代际游标`);
  const resetRes = await api("/api/reset", { method: "POST", body: {} });
  addTlStep(tl, "步骤 0 · POST /api/reset", "ok",
    `已播种 ${resetRes.seeded.join(", ")}；dir_version=${resetRes.dir_version}；旧快照已清空`);
  await sleep(80);

  // 1) 首页 + 第二页：拿到旧 strict 成对游标与 b/c 句柄、原文
  const p1Req = { cookie: 0, cookieverf: "", page_size: SC.page_size, policy: "strict" };
  const p1 = await rpcReadDirPlus(p1Req);
  scan.history = [{ req: p1Req, res: p1 }]; scan.viewIndex = 0; renderScanView();
  const bEntry = p1.entries.find((e) => e.name === "b");
  const fhB = bEntry.fh;
  const oldCursorReq = { cookie: p1.next_cookie, cookieverf: p1.cookieverf, page_size: SC.page_size };
  const p2 = await rpcReadDirPlus(oldCursorReq);
  scan.history.push({ req: oldCursorReq, res: p2 }); scan.viewIndex = 1; renderScanView();
  const cEntry = p2.entries.find((e) => e.name === "c");
  const fhC = cEntry.fh;
  const readB0 = await rpcRead(fhB);
  const textB = readB0.text_utf8 || "";
  const readC0 = await rpcRead(fhC);
  const textC = readC0.text_utf8 || "";
  check("前置：首页 [a,b]、旧游标第二页 [c,d]",
    p1.ok && p2.ok && p2.entries.map((e) => e.name).join(",") === "c,d",
    `p1=[${p1.entries.map((e) => e.name).join(",")}] p2=[${p2.entries.map((e) => e.name).join(",")}] verf=${p1.cookieverf}`);
  check("前置：b 含原始标记、c 含 C-CONTENT",
    textB.includes(SC.old_b_marker) && textC.includes("C-CONTENT-v1"),
    `b 首行：${textB.split("\n")[0]}；c 首行：${textC.split("\n")[0]}`);
  addTlStep(tl, "步骤 1 · 捕获旧 strict 游标与 b/c 句柄（变异前）", "info",
    `旧成对游标 cookie=${oldCursorReq.cookie} + cookieverf=${oldCursorReq.cookieverf}（gen=${p1.dir_version}）\n` +
    `fh_b=${fhB}\nfh_c=${fhC}`, { p1: { cookieverf: p1.cookieverf, entries: p1.entries.map((e) => e.name) }, p2 });

  // 2) 不显式覆盖 -> 409 闸门，状态不变
  let gateStatus = 0;
  let gateData = null;
  try {
    await api("/api/ops/rename", { method: "POST", body: { src: "b", dst: "c" } });
  } catch (e) { gateStatus = e.status || 0; gateData = e.data || {}; }
  const gateOk = gateStatus === 409 && gateData.nfs_status === 17 && gateData.overwrite_required === true;
  check("未勾选覆盖 → HTTP 409 / NFS3ERR_EXIST(17) 且要求显式 overwrite", gateOk,
    `HTTP ${gateStatus}；${gateData.error || "意外成功"}`);
  addTlStep(tl, "步骤 2 · 不带 overwrite 执行 b→c（明确覆盖选项的闸门）", gateOk ? "ok" : "bad",
    gateOk ? "服务拒绝覆盖：409 NFS3ERR_EXIST，返回 overwrite_required=true；事务未创建"
      : `意外结果 HTTP ${gateStatus}`, gateData);
  const lbGate = await rpcLookup("b");
  const lcGate = await rpcLookup("c");
  check("409 闸门后 b/c 名字与句柄均不变",
    lbGate.ok && lbGate.entry.fh === fhB && lcGate.ok && lcGate.entry.fh === fhC,
    `lookup(b).fh==fh_b: ${lbGate.entry?.fh === fhB}；lookup(c).fh==fh_c: ${lcGate.entry?.fh === fhC}`);

  // 3) 显式覆盖成功
  const ren = await api("/api/ops/rename", {
    method: "POST", body: { src: "b", dst: "c", overwrite: true },
  });
  check("显式 overwrite=true 覆盖成功，源句柄/inode 不变",
    ren.ok === true && ren.overwrite === true && ren.handle_unchanged === true,
    `dir_version=${ren.dir_version}；backup_mode=${ren.backup_mode}；op=${ren.op_id}`);
  addTlStep(tl, "步骤 3 · 事务化覆盖 RENAME b → c（overwrite=true）", "warn",
    `事务 ${ren.op_id}：硬链备份旧 c inode ${ren.replaced_target?.old_fileid} → 原子替换 → 代际提交 gen=${ren.dir_version}\n` +
    `源句柄 ${ren.old_handle.slice(0, 24)}… 改名前后相同；旧目标句柄 ${ren.replaced_target?.old_handle?.slice(0, 24)}…`,
    ren);

  // 4) 三项关键语义
  const lcAfter = await rpcLookup("c");
  check("改名后 LOOKUP c 的句柄 == 旧 b 源句柄（源句柄在目标名下）",
    lcAfter.ok && lcAfter.entry.fh === fhB,
    `lookup(c).fh=${lcAfter.entry?.fh?.slice(0, 24)}… vs fh_b=${fhB.slice(0, 24)}…`);
  const readSourceAfter = await rpcRead(fhB);
  const sourceKept = readSourceAfter.ok && readSourceAfter.resolved_name === "c"
    && readSourceAfter.text_utf8 === textB;
  check("源句柄 READ 解析到 c 且正文与改名前逐字一致（B-ORIGINAL）", sourceKept,
    `resolved_name=${readSourceAfter.resolved_name}；正文逐字一致=${readSourceAfter.text_utf8 === textB}；` +
    `含标记=${(readSourceAfter.text_utf8 || "").includes(SC.old_b_marker)}`);
  const readOldTarget = await rpcRead(fhC);
  const staleOk = readOldTarget.ok === false && readOldTarget.status === 70;
  check("原目标 c 的旧句柄 READ → NFS3ERR_STALE(70)", staleOk,
    readOldTarget.ok ? `意外成功解析到 ${readOldTarget.resolved_name}`
      : `${readOldTarget.status_name}(${readOldTarget.status})：${readOldTarget.error}`);
  const cont = await rpcReadDirPlus(oldCursorReq);
  const badCookie = cont.ok === false && cont.status === 10003;
  check("旧 strict 成对游标续读 → NFS3ERR_BAD_COOKIE(10003)", badCookie,
    cont.ok ? `意外成功：[${(cont.entries || []).map((e) => e.name).join(",")}]`
      : `${cont.status_name}(${cont.status})：${cont.error}`);
  const st = await api("/api/state");
  const liveNames = st.entries.map((e) => e.name);
  check("覆盖后实时目录恰为 [a, c, d]（b 名消失，c 指向 b 的 inode）",
    JSON.stringify(liveNames) === JSON.stringify(["a", "c", "d"]),
    `实际 [${liveNames.join(", ")}]；当前代际 gen=${st.dir_version}`);
  addTlStep(tl, "步骤 4 · 成功覆盖后的句柄 / 游标 / 目录核对", staleOk && badCookie && sourceKept ? "ok" : "bad",
    `源句柄 → c 读源正文：${sourceKept}；原 c 句柄 → STALE：${staleOk}；旧游标 → BAD_COOKIE：${badCookie}\n` +
    `实时目录 [${liveNames.join(", ")}]`,
    { source_handle_read: readSourceAfter, old_target_handle_read: readOldTarget, old_cursor_continue: cont, live_names: liveNames });

  const pass = checks.every((c) => c.ok);
  addConclusion(tl, pass,
    `覆盖改名专项：${checks.filter((c) => c.ok).length}/${checks.length} 项核对通过` +
    (pass ? "（409 闸门 → 事务覆盖 → 源句柄读源正文 → 旧目标 STALE → 旧游标 BAD_COOKIE）" : "，存在失败项，见上方红行"));
  return { pass, checks };
}

/* ------------------------------------------------------------- wiring */
function init() {
  $("create-content").value = SC.new_b_content;
  $("write-content").value = "这是通过 WRITE 接口覆盖 a 的演示正文（inode 不变，目录代际不变）。\n";

  $("btn-start").addEventListener("click", async () => {
    try { await startScan(); toast("首页已加载：a、b（每页 2 条）", "ok"); }
    catch (e) { toast(e.message, "err"); }
  });
  $("btn-next").addEventListener("click", () => nextPage().catch((e) => toast(e.message, "err")));
  $("btn-prev").addEventListener("click", () => prevPage().catch((e) => toast(e.message, "err")));
  $("btn-reset-scan").addEventListener("click", () => {
    scan.history = []; scan.viewIndex = -1;
    $("entries-body").innerHTML = `<tr class="placeholder"><td colspan="6">游标显示已清空。点击「开始 / 回到首页」重新扫描。</td></tr>`;
    $("raw-request").textContent = "// 尚无请求";
    $("raw-response").textContent = "// 尚无响应";
    $("cur-cookie").textContent = "—"; $("cur-verf").textContent = "—";
    $("cur-mode").textContent = "—"; $("cur-version").textContent = "—";
    $("page-indicator").textContent = "尚未扫描";
    $("btn-prev").disabled = true; $("btn-next").disabled = true;
  });

  $("btn-read-fh").addEventListener("click", () => {
    const fh = $("read-fh").value.trim();
    if (!fh) return toast("请先填写或选择一个句柄", "err");
    readHandle(fh);
  });
  $("read-fh").addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); $("btn-read-fh").click(); } });

  function renderRenameFeedback(kind, title, detailObj) {
    const box = $("rename-feedback");
    box.innerHTML = "";
    const div = document.createElement("div");
    div.className = `fb-box ${kind}`;
    const strong = document.createElement("strong");
    strong.textContent = title;
    div.appendChild(strong);
    if (detailObj != null) {
      const pre = document.createElement("pre");
      pre.textContent = typeof detailObj === "string" ? detailObj : JSON.stringify(detailObj, null, 2);
      div.appendChild(pre);
    }
    box.appendChild(div);
  }

  $("form-rename").addEventListener("submit", async (e) => {
    e.preventDefault();
    const payload = {
      src: $("rename-src").value.trim(),
      dst: $("rename-dst").value.trim(),
      overwrite: $("rename-overwrite").checked,
    };
    renderRenameFeedback("warn",
      `正在执行 RENAME ${payload.src} → ${payload.dst}（overwrite=${payload.overwrite}）…`);
    try {
      const r = await api("/api/ops/rename", { method: "POST", body: payload });
      toast(r.message, "ok");
      if (r.overwrite && r.replaced_target) {
        renderRenameFeedback("ok",
          `✅ 覆盖改名成功：${r.src} → ${r.dst} · 目录代际 gen=${r.dir_version}`,
          {
            handle_unchanged: r.handle_unchanged,
            source_handle_under_target: r.old_handle,
            replaced_target: r.replaced_target,
            transaction_id: r.op_id,
            dir_version: r.dir_version,
          });
      } else {
        renderRenameFeedback("ok",
          `✅ 改名成功：${r.src} → ${r.dst} · 句柄不变 · gen=${r.dir_version}`, r);
      }
      refreshState();
    } catch (err) {
      const data = err.data || {};
      if (data.rolled_back) {
        renderRenameFeedback("err",
          `❌ 目录代际写盘失败（HTTP ${err.status || 500}），事务已回滚：两份文件保持原名/句柄/正文`,
          data);
        toast("改名失败但已自动回滚，b/c 均未受损", "err");
      } else if (data.overwrite_required) {
        renderRenameFeedback("warn",
          "⚠️ 目标已存在，且未勾选「明确允许覆盖」→ 409 NFS3ERR_EXIST；目录未做任何改动",
          data);
        toast("目标已存在：请勾选改名表单里的覆盖选项后再执行", "err");
        $("rename-overwrite").focus();
      } else if (err instanceof TypeError || /fetch|network|failed to fetch|load failed|网络/i.test(err.message)) {
        renderRenameFeedback("err",
          "💥 连接中断：服务很可能在事务中途退出（崩溃注入），且客户端没有收到回包。",
          { hint: "服务/容器会由重启策略拉起，启动时按事务日志收敛；可点右侧「等待服务恢复并刷新」" });
        toast("连接中断，正在等待服务重启恢复…", "err");
        waitForHealth(60000)
          .then(() => { toast("服务已恢复，rename 事务已收敛", "ok"); refreshState(); refreshFaults(); })
          .catch(() => toast("等待服务恢复超时，请手动 docker compose restart web", "err"));
      } else {
        renderRenameFeedback("err", `❌ 改名失败：${err.message}`, data || null);
        toast(err.message, "err");
      }
      refreshState();
    }
  });
  $("form-create").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/create", { method: "POST", body: { name: $("create-name").value, content: $("create-content").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("form-write").addEventListener("submit", async (e) => {
    e.preventDefault();
    try {
      const r = await api("/api/ops/write", { method: "POST", body: { name: $("write-name").value, content: $("write-content").value } });
      toast(r.message, "ok"); refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("btn-reset").addEventListener("click", async () => {
    try {
      const r = await api("/api/reset", { method: "POST", body: {} });
      toast(r.message, "ok");
      scan.history = []; scan.viewIndex = -1; renderScanView();
      refreshState();
    } catch (err) { toast(err.message, "err"); }
  });
  $("btn-refresh-state").addEventListener("click", refreshState);

  $("btn-run-selected").addEventListener("click", async () => {
    const tl = $("timeline");
    try { setScenarioButtonsBusy(true); await runOneRound(currentPolicy(), tl); }
    catch (e) { addTlStep(tl, "场景执行异常", "bad", e.stack || String(e)); }
    finally { setScenarioButtonsBusy(false); refreshState(); }
  });
  $("btn-run-dual").addEventListener("click", async () => {
    const tl = $("timeline");
    tl.innerHTML = "";
    try {
      setScenarioButtonsBusy(true);
      const r1 = await runOneRound("strict", tl);
      await sleep(200);
      const r2 = await runOneRound("snapshot", tl);
      renderDualConclusion(tl, r1, r2);
    } catch (e) { addTlStep(tl, "双策略执行异常", "bad", e.stack || String(e)); }
    finally { setScenarioButtonsBusy(false); refreshState(); }
  });

  const btnOverwrite = $("btn-run-overwrite");
  btnOverwrite.addEventListener("click", async () => {
    const tl = $("timeline");
    tl.innerHTML = "";
    try {
      btnOverwrite.disabled = true;
      btnOverwrite.textContent = "覆盖专项执行中…";
      await runOverwriteRound(tl);
    } catch (e) {
      addTlStep(tl, "覆盖改名专项执行异常", "bad", e.stack || String(e));
    } finally {
      btnOverwrite.disabled = false;
      btnOverwrite.textContent = "🧪 执行覆盖改名专项核对";
      refreshState();
      refreshFaults();
    }
  });

  /* 故障注入 / 重启恢复面板 */
  $("btn-fault-refresh").addEventListener("click", refreshFaults);
  $("btn-arm-meta-fail").addEventListener("click", async () => {
    try {
      await api("/api/debug/faults", { method: "POST", body: { meta_write_fail_once: true } });
      toast("已武装：下一次 rename 的代际写盘将失败，服务会自动回滚", "err");
      refreshFaults();
    } catch (e) { toast(e.message, "err"); }
  });
  $("btn-arm-crash").addEventListener("click", async () => {
    const point = $("crash-point").value;
    try {
      await api("/api/debug/faults", { method: "POST", body: { crash: point } });
      toast(`已武装崩溃点 ${point}：随后在改名表单执行 b→c 并勾选覆盖，服务将退出且无回包`, "err");
      refreshFaults();
    } catch (e) { toast(e.message, "err"); }
  });
  $("btn-fault-clear").addEventListener("click", async () => {
    try {
      await api("/api/debug/faults", { method: "POST", body: { clear: true } });
      toast("已解除全部故障武装", "ok");
      refreshFaults();
    } catch (e) { toast(e.message, "err"); }
  });
  $("btn-wait-health").addEventListener("click", async (ev) => {
    const btn = ev.currentTarget;
    btn.disabled = true;
    btn.textContent = "等待中…";
    try {
      const h = await waitForHealth(60000);
      toast(`服务已恢复（gen=${h.dir_version}）`, "ok");
      await refreshState();
      await refreshFaults();
    } catch (e) {
      toast(`等待恢复失败：${e.message}（可执行 docker compose restart web）`, "err");
    } finally {
      btn.disabled = false;
      btn.textContent = "等待服务恢复并刷新";
    }
  });

  refreshState();
  refreshFaults();
  pollTimer = setInterval(refreshState, 3000);
}

document.addEventListener("DOMContentLoaded", init);
