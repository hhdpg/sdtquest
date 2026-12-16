/* 顺店通运营控制台 · 单页应用（零依赖）
 * 视图：总览 / 问答明细 / 知识运营 / 运行指标
 * 数据来自 /api/ops/*；详情用右侧抽屉，列表原地分页，不整页刷新。
 */

"use strict";

/* ── 状态 ── */
const state = {
  view: "overview",
  days: 7,
  q: { page: 1, pageSize: 20, status: "", reason: "", keyword: "", total: 0 },
  cache: {},
  openDrafts: new Set(),
  review: null,
};

const VIEW_META = {
  overview: ["总览", "运营概况与知识健康"],
  questions: ["问答明细", "逐条查看问答、检索链路与接地情况"],
  knowledge: ["知识运营", "补卡审核 · 集合版本与索引"],
  metrics: ["运行指标", "检索 / 生成 / 基础设施健康"],
};

/* ── 工具 ── */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

function esc(s) {
  return String(s == null ? "" : s)
    .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;").replace(/'/g, "&#39;");
}

function fmtNum(n) {
  if (n == null || Number.isNaN(n)) return "—";
  return Number(n).toLocaleString("zh-CN");
}

function fmtPct(v) {
  if (v == null || Number.isNaN(v)) return "—";
  return (Number(v) * 100).toFixed(1) + "%";
}

function fmtTime(iso) {
  if (!iso) return "—";
  const s = String(iso).replace("T", " ").replace("Z", "");
  return s.length > 19 ? s.slice(0, 19) : s;
}

function fmtTimeSafe(iso) {
  // 时间戳同样来自库，统一转义后再拼进 HTML
  return esc(fmtTime(iso));
}

function fmtDur(sec) {
  if (!sec) return "—";
  return sec < 1 ? `${Math.round(sec * 1000)}ms` : `${sec.toFixed(2)}s`;
}

async function api(path, opts) {
  const res = await fetch(path, Object.assign({
    headers: { "Content-Type": "application/json" },
  }, opts || {}));
  let body = null;
  try { body = await res.json(); } catch (e) { body = null; }
  if (!res.ok) {
    const msg = (body && (body.detail || body.message)) || `请求失败（${res.status}）`;
    throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
  }
  return body;
}

function toast(msg, kind) {
  const el = document.createElement("div");
  el.className = "toast " + (kind || "");
  el.textContent = msg;
  $("#toasts").appendChild(el);
  // 失败/警告提示常带「怎么修」（如 409 的建库命令），3200ms 读不完；
  // 成功提示保持原有时长，避免堆积刷屏。
  const hold = (kind === "bad" || kind === "warn") ? 8000 : 3200;
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .3s"; }, hold);
  setTimeout(() => el.remove(), hold + 400);
}

function emptyState(text, icon) {
  return `<div class="empty"><div class="big">${icon || "○"}</div><span>${esc(text)}</span></div>`;
}

function skeleton(rows) {
  const n = rows || 3;
  return `<div class="card">` + Array.from({ length: n }).map(() =>
    `<div style="height:16px;margin:12px 0;border-radius:6px;background:linear-gradient(90deg,#171b22,#222834,#171b22);background-size:200% 100%;animation:shimmer 1.2s infinite"></div>`
  ).join("") + `</div>`;
}

/* ── 抽屉 ── */
function openDrawer(title, html) {
  $("#drawer-title").textContent = title;
  $("#drawer-body").innerHTML = html;
  $("#drawer").hidden = false;
  $("#drawer-mask").hidden = false;
}
function closeDrawer() {
  $("#drawer").hidden = true;
  $("#drawer-mask").hidden = true;
  $("#drawer-body").innerHTML = "";
}

/* ── 迷你趋势图（SVG 面积折线） ── */
function sparkline(points, w = 320, h = 52) {
  if (!points || !points.length) return "";
  const max = Math.max(...points, 1);
  const step = points.length > 1 ? w / (points.length - 1) : w;
  const ys = points.map((v, i) => {
    const x = i * step;
    const y = h - 6 - (v / max) * (h - 12);
    return [x, y];
  });
  const line = ys.map(([x, y], i) => (i ? "L" : "M") + x.toFixed(1) + " " + y.toFixed(1)).join(" ");
  const area = `M0 ${h} ` + ys.map(([x, y]) => `L${x.toFixed(1)} ${y.toFixed(1)}`).join(" ") + ` L${w} ${h} Z`;
  return `<svg class="spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
    <defs><linearGradient id="sparkFill" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0%" stop-color="rgba(240,180,41,.28)"/>
      <stop offset="100%" stop-color="rgba(240,180,41,0)"/>
    </linearGradient></defs>
    <path class="area" d="${area}"/><path class="line" d="${line}"/>
  </svg>`;
}

function deltaTag(cur, prev, opts) {
  const inverse = opts && opts.inverse;
  if (prev == null || prev === 0) return `<span class="delta flat">—</span>`;
  const change = (cur - prev) / prev;
  if (!isFinite(change)) return `<span class="delta flat">—</span>`;
  if (Math.abs(change) < 0.005) return `<span class="delta flat">持平</span>`;
  const up = change > 0;
  const good = inverse ? !up : up;
  return `<span class="delta ${good ? "up" : "down"}">${up ? "▲" : "▼"} ${(Math.abs(change) * 100).toFixed(0)}%</span>`;
}

function statusTag(status) {
  const map = { success: ["ok", "已解答"], no_match: ["bad", "未命中"], error: ["bad", "出错"], timeout: ["warn", "超时"] };
  const [cls, label] = map[status] || ["mute", status || "—"];
  return `<span class="tag ${cls}">${esc(label)}</span>`;
}

/* ── 导航 / 刷新 ── */
function setStatus(kind, text) {
  $("#status-dot").className = "dot " + (kind || "");
  $("#status-text").textContent = text;
}

function switchView(view) {
  state.view = view;
  $$(".nav-item").forEach(b => b.classList.toggle("is-active", b.dataset.view === view));
  ["overview", "questions", "knowledge", "metrics"].forEach(v => {
    $("#view-" + v).hidden = v !== view;
  });
  const [title, sub] = VIEW_META[view];
  $("#view-title").textContent = title;
  $("#view-sub").textContent = sub;
  $("#range").style.visibility = view === "overview" || view === "questions" ? "visible" : "hidden";
  renderView(view);
}

function renderView(view) {
  if (view === "overview") renderOverview();
  else if (view === "questions") renderQuestions();
  else if (view === "knowledge") renderKnowledge();
  else if (view === "metrics") renderMetrics();
}

/* ── 总览 ── */
async function renderOverview() {
  const root = $("#view-overview");
  root.innerHTML = skeleton(4);
  try {
    const [data, health] = await Promise.all([
      api(`/api/ops/overview?days=${state.days}`),
      api("/api/ops/health"),
    ]);
    state.cache.overview = data;
    root.innerHTML = overviewHtml(data, health);
    bindOverview(root);
  } catch (e) {
    root.innerHTML = emptyState("加载失败：" + e.message, "!");
    setStatus("bad", "数据不可达");
  }
}

function overviewHtml(data, health) {
  const s = data.summary || {};
  const prev = data.previous || {};
  const days = data.by_day || [];
  const spark = sparkline(days.map(d => d.count));

  if (!data.available) {
    return `<div class="card">${emptyState("未读到业务库，请确认已产生问答记录", "∅")}</div>`;
  }

  const kpi = `
  <div class="grid kpi-row">
    <div class="card kpi">
      <div class="kpi-label">问答总量</div>
      <div class="kpi-value">${fmtNum(s.total)}</div>
      <div class="kpi-foot">${deltaTag(s.total, prev.total)}<span>较上一周期</span></div>
      ${spark}
    </div>
    <div class="card kpi">
      <div class="kpi-label">解答成功率</div>
      <div class="kpi-value">${fmtPct(s.success_rate)}</div>
      <div class="kpi-foot">${deltaTag(s.success_rate, prev.success_rate)}<span>${fmtNum(s.success)} / ${fmtNum(s.total)} 已解答</span></div>
    </div>
    <div class="card kpi">
      <div class="kpi-label">用户满意度</div>
      <div class="kpi-value">${s.feedback_count ? fmtPct(s.satisfaction) : "—"}</div>
      <div class="kpi-foot"><span>${fmtNum(s.feedback_count)} 条有效反馈</span></div>
    </div>
    <div class="card kpi">
      <div class="kpi-label">未命中</div>
      <div class="kpi-value" style="color:${s.no_match ? "var(--bad)" : "var(--text)"}">${fmtNum(s.no_match)}</div>
      <div class="kpi-foot">${deltaTag(s.no_match, prev.no_match, { inverse: true })}<span>较上一周期</span></div>
    </div>
  </div>`;

  const catTotal = Object.values(data.categories || {}).reduce((a, b) => a + b, 0) || 1;
  const catBars = Object.entries(data.categories || {}).map(([k, v]) => {
    const label = ({ operation_guide: "操作指南", process_inquiry: "流程咨询",
      anomaly_troubleshoot: "异常排查", general: "其他" })[k] || k;
    return `<div class="bar-row">
      <span class="name">${esc(label)}</span>
      <div class="bar-track"><div class="bar-fill" style="width:${(v / catTotal * 100).toFixed(1)}%"></div></div>
      <span class="val">${fmtNum(v)}</span>
    </div>`;
  }).join("");

  const nmTotal = Object.values(data.no_match_reason || {}).reduce((a, b) => a + b, 0) || 1;
  const nmLabels = { gap: "检索无结果", refusal: "命中却拒答", low_relevance: "候选未确认",
    clarify: "缺上下文澄清", unknown: "旧记录未分型" };
  const nmBars = Object.entries(data.no_match_reason || {}).map(([k, v]) =>
    `<div class="bar-row">
      <span class="name">${esc(nmLabels[k] || k)}</span>
      <div class="bar-track"><div class="bar-fill" style="width:${(v / nmTotal * 100).toFixed(1)}%;background:linear-gradient(90deg,#8a2d26,#f0483e)"></div></div>
      <span class="val">${fmtNum(v)}</span>
    </div>`).join("");

  const topRows = (data.top_questions || []).map((q, i) => `
    <tr data-q="${esc(q.question)}">
      <td class="mono muted">${i + 1}</td>
      <td class="q-text">${esc(q.question)}</td>
      <td class="mono num-right">${fmtNum(q.count)}</td>
    </tr>`).join("");

  const h = health.health || {};
  const comps = h.components || {};
  const compLabels = { app: "应用", database: "数据库", chromadb: "向量库",
    llm: "大模型", redis: "Redis", index: "索引一致性" };
  const compHtml = Object.entries(comps).map(([k, v]) => {
    const ok = v.status === "ok";
    return `<div class="health-item">
      <div class="h-name"><i class="dot ${ok ? "ok" : "warn"}"></i>${esc(compLabels[k] || k)}</div>
      <div class="health-line">${ok ? "正常" : "降级"}</div>
      ${v.reason ? `<div class="m-expect">${esc(v.reason)}</div>` : ""}
    </div>`;
  }).join("");

  return `
  ${kpi}
  <div class="section-title"><h2>分布与热点</h2><div class="rule"></div></div>
  <div class="grid cols-2">
    <div class="card">
      <div class="card-head"><h3>问题分布</h3><span class="hint">近 ${state.days} 天 · 共 ${fmtNum(catTotal)} 条</span></div>
      <div class="bars">${catBars || emptyState("无数据")}</div>
    </div>
    <div class="card">
      <div class="card-head"><h3>未命中分型</h3><span class="hint">决定补卡还是调检索</span></div>
      <div class="bars">${nmBars || emptyState("没有未命中记录", "✓")}</div>
    </div>
  </div>
  <div class="grid cols-2 gap-top">
    <div class="card">
      <div class="card-head"><h3>高频问题 Top 10</h3><span class="hint">点击查看明细</span></div>
      ${topRows ? `<table class="table"><tbody>${topRows}</tbody></table>` : emptyState("无数据")}
    </div>
    <div class="card">
      <div class="card-head"><h3>系统健康</h3><span class="hint">${h.status === "ok" ? "全部正常" : "存在降级"}</span></div>
      <div class="health-grid">${compHtml || emptyState("无数据")}</div>
    </div>
  </div>`;
}

function bindOverview(root) {
  $$("tr[data-q]", root).forEach(tr => {
    tr.addEventListener("click", () => {
      state.q.keyword = tr.dataset.q;
      state.q.page = 1;
      switchView("questions");
    });
  });
}

/* ── 问答明细 ── */
function questionsToolbar(total) {
  const st = state.q.status, rn = state.q.reason;
  return `<div class="toolbar">
    <input class="search" id="q-search" placeholder="搜索问题关键字…" value="${esc(state.q.keyword)}" />
    <select id="q-status">
      <option value="">全部状态</option>
      <option value="success" ${st === "success" ? "selected" : ""}>已解答</option>
      <option value="no_match" ${st === "no_match" ? "selected" : ""}>未命中</option>
      <option value="error" ${st === "error" ? "selected" : ""}>出错</option>
    </select>
    <select id="q-reason" ${st === "no_match" ? "" : "disabled"}>
      <option value="">全部分型</option>
      <option value="gap" ${rn === "gap" ? "selected" : ""}>检索无结果</option>
      <option value="refusal" ${rn === "refusal" ? "selected" : ""}>命中却拒答</option>
      <option value="low_relevance" ${rn === "low_relevance" ? "selected" : ""}>候选未确认</option>
      <option value="clarify" ${rn === "clarify" ? "selected" : ""}>缺上下文澄清</option>
    </select>
    <span class="count">共 ${fmtNum(total)} 条</span>
  </div>`;
}

async function renderQuestions() {
  const root = $("#view-questions");
  root.innerHTML = skeleton(3);
  try {
    const p = state.q;
    const qs = new URLSearchParams({
      days: state.days, page: p.page, page_size: p.pageSize,
    });
    if (p.status) qs.set("status", p.status);
    if (p.reason) qs.set("reason", p.reason);
    if (p.keyword) qs.set("keyword", p.keyword);
    const data = await api("/api/ops/questions?" + qs.toString());
    state.q.total = data.total;

    const rows = (data.items || []).map(it => `
      <tr data-id="${esc(it.id)}">
        <td class="q-text" title="${esc(it.question)}">${esc(it.question)}</td>
        <td>${statusTag(it.status)}</td>
        <td><span class="tag mute">${esc(it.category_label || "—")}</span></td>
        <td>${it.no_match_reason ? `<span class="tag warn">${esc(it.no_match_label)}</span>` : '<span class="muted">—</span>'}</td>
        <td>${it.grounding_flagged ? `<span class="tag bad">${Number(it.grounding_flagged)} 项存疑</span>` : '<span class="muted">—</span>'}</td>
        <td class="mono muted nowrap">${fmtTimeSafe(it.created_at)}</td>
      </tr>`).join("");

    const pages = Math.max(1, Math.ceil(data.total / data.page_size));
    root.innerHTML = `
      ${questionsToolbar(data.total)}
      <div class="card tight">
        ${rows ? `<table class="table">
          <thead><tr><th>问题</th><th>状态</th><th>分类</th><th>未命中分型</th><th>接地</th><th>时间</th></tr></thead>
          <tbody>${rows}</tbody></table>` : emptyState("没有符合条件的问答记录", "∅")}
      </div>
      ${pages > 1 ? `<div class="pager">
        <button class="btn small" id="page-prev" ${p.page <= 1 ? "disabled" : ""}>上一页</button>
        <span>第 ${p.page} / ${pages} 页</span>
        <button class="btn small" id="page-next" ${p.page >= pages ? "disabled" : ""}>下一页</button>
      </div>` : ""}`;
    bindQuestions(root);
  } catch (e) {
    root.innerHTML = emptyState("加载失败：" + e.message, "!");
  }
}

function bindQuestions(root) {
  $("#q-search").addEventListener("keydown", e => {
    if (e.key === "Enter") { state.q.keyword = e.target.value.trim(); state.q.page = 1; renderQuestions(); }
  });
  $("#q-status").addEventListener("change", e => {
    state.q.status = e.target.value; state.q.page = 1;
    if (state.q.status !== "no_match") state.q.reason = "";
    renderQuestions();
  });
  $("#q-reason").addEventListener("change", e => {
    state.q.reason = e.target.value; state.q.page = 1; renderQuestions();
  });
  const prev = $("#page-prev"), next = $("#page-next");
  if (prev) prev.addEventListener("click", () => { state.q.page--; renderQuestions(); });
  if (next) next.addEventListener("click", () => { state.q.page++; renderQuestions(); });
  $$("tr[data-id]", root).forEach(tr => {
    tr.addEventListener("click", () => openQuestionDetail(tr.dataset.id));
  });
}

async function openQuestionDetail(id) {
  openDrawer("问答详情", skeleton(3));
  try {
    const d = await api("/api/ops/questions/" + encodeURIComponent(id));
    const t = d.trace || {};
    const stage = (label, arr) => {
      if (!arr || !arr.length) return "";
      return `<div class="step"><span class="step-name">${label}</span>
        <div class="step-nums">${arr.map(c =>
          `<span class="chip" title="分数 ${c.score}">${esc(c.card_id)}${c.score ? ` · ${c.score}` : ""}</span>`
        ).join("")}</div></div>`;
    };
    const promptCards = (t.prompt_cards || []).map(c =>
      `<span class="chip hot">${esc(c)}</span>`).join("");

    openDrawer("问答详情", `
      <div class="block">
        <h4>用户问题</h4>
        <div class="answer-box">${esc(d.question)}</div>
      </div>
      <div class="block">
        <h4>机器人回答</h4>
        <div class="answer-box">${esc(d.answer) || '<span class="muted">（无）</span>'}</div>
      </div>
      <div class="block">
        <h4>基本信息</h4>
        <dl class="kv">
          <dt>状态</dt><dd>${statusTag(d.status)}</dd>
          <dt>分类</dt><dd>${esc(d.category_label || "—")}</dd>
          ${d.status === "no_match" ? `<dt>未命中分型</dt><dd>${esc(d.no_match_label || "—")}</dd>` : ""}
          <dt>置信度</dt><dd class="mono">${(d.confidence || 0).toFixed(2)}</dd>
          <dt>时间</dt><dd class="mono">${fmtTimeSafe(d.created_at)}</dd>
          ${d.feedback ? `<dt>用户反馈</dt><dd>${esc(d.feedback === "resolved" ? "已解决" : "未解决")} ${d.feedback_reason ? "· " + esc(d.feedback_reason) : ""}</dd>` : ""}
        </dl>
      </div>
      ${(d.sources || []).length ? `<div class="block"><h4>命中卡片</h4>
        <div class="chip-list">${d.sources.map(s => `<span class="chip">${esc(s)}</span>`).join("")}</div></div>` : ""}
      ${(t.reference_links || []).length ? `<div class="block"><h4>参考资料</h4>
        <div class="chip-list">${t.reference_links.map(l => `<a class="chip" href="${esc(l.url)}" target="_blank" rel="noopener">${esc(l.name)}</a>`).join("")}</div></div>` : ""}
      ${(t.grounding_unsupported || []).length ? `<div class="block"><h4 class="bad-text">接地校验：资料中未提到</h4>
        <div class="chip-list">${t.grounding_unsupported.map(s => `<span class="chip bad">${esc(s)}</span>`).join("")}</div></div>` : ""}
      <div class="block">
        <h4>检索链路</h4>
        <div class="steps">
          ${stage("Dense", t.dense)}
          ${stage("Sparse", t.sparse)}
          ${stage("RRF", (t.rrf || []).map(x => ({ card_id: x, score: 0 })))}
          ${stage("Rerank", t.rerank)}
          ${promptCards ? `<div class="step"><span class="step-name">喂给模型</span><div class="step-nums">${promptCards}</div></div>` : ""}
        </div>
        ${t.prompt_truncated ? `<div class="help warn warn-note">提示：上下文已达长度上限，部分卡片被截断</div>` : ""}
      </div>
      ${t.prompt_preview ? `<div class="block"><h4>模型输入（Prompt ${t.prompt_total_chars} 字，显示前 ${t.prompt_preview.length} 字）</h4>
        <pre class="code">${esc(t.prompt_preview)}</pre></div>` : ""}
    `);
  } catch (e) {
    openDrawer("问答详情", emptyState("加载失败：" + e.message, "!"));
  }
}

/* ── 知识运营 ── */
async function renderKnowledge() {
  const root = $("#view-knowledge");
  root.innerHTML = skeleton(3);
  try {
    const [review, kb, fieldHealth, evalCases] = await Promise.all([
      api("/api/ops/review"), api("/api/ops/kb"),
      api("/api/ops/kb/health").catch(() => null),
      api("/api/ops/eval-cases?limit=20").catch(() => null),
    ]);
    state.review = review;
    $("#nav-pending").hidden = !(review.stats && review.stats.pending);
    $("#nav-pending").textContent = (review.stats && review.stats.pending) || 0;

    root.innerHTML = `
      <div class="stat-row">
        ${statCard("待审草稿", review.stats.pending, "var(--accent)")}
        ${statCard("已通过", review.stats.approved, "var(--ok)")}
        ${statCard("已拒绝", review.stats.rejected, "var(--text-mute)")}
      </div>

      <div class="section-title">
        <h2>文档导入</h2><div class="rule"></div>
      </div>
      <p class="hint section-hint">
        上传 Word / PDF / Markdown / 文本，解析成章节后生成待审草稿。草稿只带原文与占位符，
        业务结论仍需人工在下方「补卡待审」补全后通过。
      </p>
      <div class="card" id="import-card">${importHtml()}</div>

      <div class="section-title">
        <h2>补卡待审</h2><div class="rule"></div>
        <button class="btn primary small" id="rebuild-btn">重建索引</button>
      </div>
      <p class="hint section-hint">
        机器人答不上来的问题在这里补答案；能并入老卡就并入，避免同质卡膨胀。通过后需重建索引生效。
      </p>
      <div class="review-list" id="review-list">${reviewHtml(review)}</div>

      <div class="section-title"><h2>知识字段健康</h2><div class="rule"></div></div>
      ${fieldHealthHtml(fieldHealth)}

      <div class="section-title"><h2>反馈评测样本</h2><div class="rule"></div></div>
      ${evalCasesHtml(evalCases)}

      <div class="section-title"><h2>集合版本与索引</h2><div class="rule"></div></div>
      ${kbHtml(kb)}
    `;
    bindKnowledge(root, review, kb);
    bindImport(root);
    bindEvalCases(root);
  } catch (e) {
    root.innerHTML = emptyState("加载失败：" + e.message, "!");
  }
}

function statCard(label, value, color) {
  return `<div class="stat">
    <span class="stat-label">${label}</span>
    <span class="stat-value" style="color:${color}">${fmtNum(value)}</span>
  </div>`;
}

/* ── 文档导入（#24） ── */
function importHtml() {
  return `
    <div class="import-grid">
      <div class="field">
        <label>选择文件（docx / pdf / md / txt，≤20MB）</label>
        <input type="file" id="import-file" accept=".docx,.doc,.pdf,.md,.markdown,.txt" />
      </div>
      <div class="field"><label>业务模块（可空）</label>
        <input id="import-module" placeholder="如 订单 / 顺店通" /></div>
      <div class="field"><label>负责人（可空）</label>
        <input id="import-owner" placeholder="工号或姓名" /></div>
    </div>
    <div class="import-actions">
      <button class="btn small" id="import-parse-btn">解析预览</button>
      <span class="hint" id="import-status"></span>
    </div>
    <div id="import-result"></div>`;
}

function importResultHtml(res) {
  const rows = (res.sections || []).map(s => `
    <label class="import-sec">
      <input type="checkbox" checked data-sec="${s.index}" />
      <span class="import-sec-title">${esc(s.title)}</span>
      <span class="tag mute">${esc(s.suggested_type)}</span>
      <span class="mono muted">${fmtNum(s.text.length)} 字</span>
      <div class="import-sec-prev">${esc(s.preview || "")}</div>
    </label>`).join("");
  const warn = (res.warnings || []).length
    ? `<p class="help warn">${res.warnings.map(esc).join("；")}</p>` : "";
  return `<div class="card tight">
    <div class="card-head"><h3>${esc(res.filename)}</h3>
      <span class="hint">${res.sections.length} 节 · ${fmtNum(res.char_count)} 字</span></div>
    ${warn}
    <div class="import-secs">${rows}</div>
    <div class="import-actions">
      <button class="btn primary small" id="import-draft-btn"
        data-upload="${esc(res.upload_id)}">生成待审草稿（选中节）</button>
    </div>
  </div>`;
}

function bindImport(root) {
  const fileEl = $("#import-file", root);
  const parseBtn = $("#import-parse-btn", root);
  if (!parseBtn) return;
  parseBtn.addEventListener("click", async () => {
    const file = fileEl && fileEl.files && fileEl.files[0];
    if (!file) { toast("请先选择文件", "warn"); return; }
    parseBtn.disabled = true;
    $("#import-status").textContent = "解析中…（大文档可能需要十几秒）";
    try {
      const b64 = await fileToBase64(file);
      const res = await api("/api/ops/import/parse", {
        method: "POST",
        body: JSON.stringify({ filename: file.name, content_b64: b64 }),
      });
      $("#import-result").innerHTML = importResultHtml(res);
      $("#import-status").textContent = "";
      const btn = $("#import-draft-btn", root);
      if (btn) btn.addEventListener("click", () => submitImport(btn.dataset.upload, root));
    } catch (e) {
      $("#import-status").textContent = "";
      toast("解析失败：" + e.message, "bad");
    } finally {
      parseBtn.disabled = false;
    }
  });
}

async function submitImport(uploadId, root) {
  const indices = $$("[data-sec]", root)
    .filter(el => el.checked)
    .map(el => Number(el.dataset.sec));
  if (!indices.length) { toast("至少勾选一节", "warn"); return; }
  const btn = $("#import-draft-btn", root);
  btn.disabled = true; btn.textContent = "生成中…";
  try {
    const res = await api("/api/ops/import/drafts", {
      method: "POST",
      body: JSON.stringify({
        upload_id: uploadId,
        indices,
        module: ($("#import-module", root).value || "").trim(),
        owner: ($("#import-owner", root).value || "").trim(),
      }),
    });
    toast(res.message || "已生成草稿", "ok");
    renderKnowledge();
  } catch (e) {
    toast("生成失败：" + e.message, "bad");
    btn.disabled = false; btn.textContent = "生成待审草稿（选中节）";
  }
}

function fileToBase64(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      const s = String(reader.result || "");
      resolve(s.includes(",") ? s.slice(s.indexOf(",") + 1) : s);
    };
    reader.onerror = () => reject(new Error("读取文件失败"));
    reader.readAsDataURL(file);
  });
}

/* ── 知识字段健康（#25） ── */
function fieldHealthHtml(health) {
  if (!health || !health.available) return emptyState("字段健康不可用", "∅");
  const rows = (health.fields || []).map(f => `
    <tr>
      <td class="mono">${esc(f.field)}</td>
      <td class="mono num-right">${fmtNum(f.filled)}/${fmtNum(f.total)}</td>
      <td class="mono num-right">${fmtPct(f.rate)}</td>
      <td>${f.active ? '<span class="tag ok">已接入</span>' : '<span class="tag bad">未生效</span>'}</td>
      <td class="help">${esc(f.note)}</td>
    </tr>`).join("");
  const orphan = health.orphans && health.orphans.length
    ? `<p class="hint footnote">另有 ${health.orphans.length} 张厚卡 body≥550 且无 detail，
        建议把流程细节下沉到 detail（最长：${esc(health.orphans[0].title)} ${fmtNum(health.orphans[0].body_len)} 字）</p>`
    : "";
  return `<div class="card">
    <div class="card-head"><h3>字段填充率</h3>
      <span class="hint">共 ${fmtNum(health.total)} 张卡</span></div>
    <table class="table">
      <thead><tr><th>字段</th><th>已填</th><th>比例</th><th>状态</th><th>说明</th></tr></thead>
      <tbody>${rows}</tbody></table>
    ${orphan}
  </div>`;
}

/* ── 反馈评测样本（#27） ── */
function evalCasesHtml(data) {
  if (!data || !data.available) return emptyState("评测样本不可用", "∅");
  const s = data.stats || {};
  const statusLabel = {
    needs_gold: '<span class="tag warn">待回填 gold</span>',
    labeled: '<span class="tag ok">可评测</span>',
    excluded: '<span class="tag mute">已排除</span>',
  };
  const rows = (data.cases || []).map(c => `
    <tr>
      <td class="q-text">${esc(c.question)}</td>
      <td class="mono">${esc(c.gold_card || "—")}</td>
      <td>${statusLabel[c.status] || esc(c.status)}</td>
      <td class="muted">${esc(c.reason || "")}</td>
      <td class="mono muted">${fmtTimeSafe(c.updated_at)}</td>
      <td>${c.status !== "excluded" ? `<button class="btn small danger" data-exclude="${esc(c.case_id)}">排除</button>` : ""}</td>
    </tr>`).join("");
  return `<div class="card">
    <div class="card-head"><h3>反馈回流样本</h3>
      <span class="hint">用户点「已解决」自动标 gold；点「没解决」等草稿通过后回填</span></div>
    <div class="stat-row compact">
      ${statCard("可评测", s.labeled || 0, "var(--ok)")}
      ${statCard("待回填", s.needs_gold || 0, "var(--accent)")}
      ${statCard("已排除", s.excluded || 0, "var(--text-mute)")}
    </div>
    ${rows ? `<table class="table">
      <thead><tr><th>问题</th><th>gold 卡</th><th>状态</th><th>原因</th><th>更新</th><th></th></tr></thead>
      <tbody>${rows}</tbody></table>` : emptyState("暂无反馈样本（用户反馈后自动累积）", "∅")}
    <p class="hint footnote">评测脚本 <span class="mono">eval_real.py</span> 会自动并入「可评测」样本并单列报告；
      默认不改变发布门禁口径。</p>
  </div>`;
}

function bindEvalCases(root) {
  $$("[data-exclude]", root).forEach(btn => {
    btn.addEventListener("click", async () => {
      const reason = prompt("排除原因（该样本将不再进入评测集）：");
      if (reason === null) return;
      try {
        await api(`/api/ops/eval-cases/${encodeURIComponent(btn.dataset.exclude)}/exclude`, {
          method: "POST", body: JSON.stringify({ reason: reason.trim() }),
        });
        toast("已排除", "ok");
        renderKnowledge();
      } catch (e) {
        toast("排除失败：" + e.message, "bad");
      }
    });
  });
}

function reviewHtml(review) {
  if (!review.pending || !review.pending.length) {
    return emptyState("没有待审草稿。夜间任务会在次日 3:00 自动生成。", "✓");
  }
  return review.pending.map(d => {
    const open = state.openDrafts.has(d.draft_id);
    const f = d.form || {};
    return `<div class="review-item" data-draft="${esc(d.draft_id)}">
      <div class="review-head" data-toggle="${esc(d.draft_id)}">
        <span class="tag ${d.mode === "amend" ? "info" : "warn"}">${esc(d.mode_label)}</span>
        <span class="review-q">${esc(d.question)}</span>
        <span class="tag mute">被问 ${Number(d.count)} 次</span>
        <span class="muted">${open ? "▲" : "▼"}</span>
      </div>
      <div class="review-body ${open ? "open" : ""}" data-body="${esc(d.draft_id)}">
        ${oldCardPanel(d)}
        ${reviewForm(d, f)}
      </div>
    </div>`;
  }).join("");
}

/* 老卡现状：审核人判「只并问法 / 换答案 / 其实是另一件事」的唯一依据。
 * 结构固定为两层：
 *   [data-oldcard]  详情区，切换目标卡时只替换这里
 *   [data-merge-pick] 下拉框，常驻不随详情替换，避免切换后事件/提交丢失选中值
 * 之前只回一个 card_id，页面上看不到老卡答案，等于瞎判。 */
function oldCardPanel(d) {
  if (d.mode !== "amend") return "";
  return `<div class="old-card-wrap" data-oldcard="${esc(d.draft_id)}">${oldCardBody(d, d.context || null)}</div>
    ${mergePicker(d)}`;
}

/* 目标卡下拉：始终保留「草稿判定卡」和「新建」两个出口，另附查重候选。
 * 候选以草稿问题为准（与目标卡无关），所以切换目标后下拉内容保持不变。 */
function mergePicker(d) {
  const cur = d.similar_card || "";
  const seen = new Set(cur ? [cur] : []);
  const alt = [];
  for (const s of (d.context && d.context.similar) || []) {
    if (!s || !s.card_id || seen.has(s.card_id)) continue;
    seen.add(s.card_id);
    alt.push(s);
  }
  const opt = (cid, label) => `<option value="${esc(cid)}"${cid === cur ? " selected" : ""}>${esc(label)}</option>`;
  return `<div class="field old-card-pick">
    <label>并入目标卡</label>
    <select data-merge-pick="${esc(d.draft_id)}">
      ${cur ? opt(cur, `${cur}（草稿判定）`) : ""}
      ${alt.map(s => opt(s.card_id, `${s.card_id} · ${s.title || ""}（${s.score}）`)).join("")}
      <option value="__new__">其实是另一件事 → 新建卡</option>
    </select>
  </div>`;
}

function oldCardBody(d, c) {
  // 后端未返回 context（旧版本进程）时不能说「卡池找不到」——那是误报。
  if (!c) {
    return `<div class="old-card"><p class="help warn">
      服务端未返回老卡数据，通常是接口进程还是旧版本：请重启服务后刷新本页。</p></div>`;
  }
  const t = c.target;
  if (!t) {
    return `<div class="old-card"><p class="help warn">
      ${esc(d.similar_card || "所指定的卡")} 已不在卡池中${c.warning ? "：" + esc(c.warning) : ""}。
      可从下方换一张目标卡，或选「其实是另一件事」新建。</p></div>`;
  }
  const list = arr => arr && arr.length
    ? arr.map(x => `<span class="chip">${esc(x)}</span>`).join("")
    : '<span class="help">（无）</span>';
  const newA = (c.new_anchors || []).length + (c.new_patterns || []).length;
  return `<div class="old-card">
    <div class="old-card-head">
      <span class="tag info">老卡现状</span>
      <span class="mono">${esc(t.card_id)}</span>
      <span class="tag mute">${esc(t.type || "—")} · ${esc(t.module || "—")}</span>
      <span class="tag ${newA ? "ok" : "mute"}">本次新增问法 ${newA} 条</span>
    </div>
    <p class="old-card-title">${esc(t.title)}</p>
    <p class="old-card-answer"><b>一句话答案：</b>${esc(t.one_liner || "（空）")}</p>
    <details class="old-card-body">
      <summary>展开老卡正文（${(t.body || "").length} 字）</summary>
      <pre class="code">${esc(t.body || "（空）")}</pre>
    </details>
    <div class="old-card-terms"><span class="help">已有问法：</span>${list(t.anchors.concat(t.question_patterns || []))}</div>
    <div class="old-card-terms"><span class="help">本次要并入：</span>${
      newA ? list((c.new_anchors || []).concat(c.new_patterns || []))
           : '<span class="help warn">没有新问法，并入将是空操作</span>'}</div>
    <p class="help old-card-meta">来源：${esc((t.source_ref || []).join("；") || "（空）")}
      · 负责人 ${esc(t.owner || "—")} · 有效期至 ${esc(t.expires_at || "—")}</p>
  </div>`;
}

function reviewForm(d, f) {
  const kindOpt = f.kind === "full";
  return `<div class="review-form-grid">
    <div class="field full">
      <label>知识类型</label>
      <div class="seg" data-kind="${esc(d.draft_id)}">
        <button class="${kindOpt ? "" : "is-active"}" data-kind="simple">简单问答</button>
        <button class="${kindOpt ? "is-active" : ""}" data-kind="full">完整业务卡</button>
      </div>
    </div>
    <div class="field full">
      <label>问题标题</label>
      <input data-f="title" value="${esc(f.title || d.question)}" />
    </div>
    <div class="field full">
      <label>一句话答案（≤80 字）</label>
      <input data-f="one_liner" value="${esc(f.one_liner || "")}" placeholder="直接给结论" />
    </div>
    <div class="field full">
      <label>详细说明</label>
      <textarea data-f="body" placeholder="完整业务卡需写清流程/规则/排障">${esc(f.body || "")}</textarea>
    </div>
    <div class="field"><label>所属模块</label><input data-f="module" value="${esc(f.module || "")}" /></div>
    <div class="field"><label>负责人</label><input data-f="owner" value="${esc(f.owner || "")}" /></div>
    <div class="field full"><label>其它问法（一行一个，自动生成）</label>
      <textarea class="compact" data-f="question_patterns">${esc(f.question_patterns || "")}</textarea></div>
    <div class="field full"><label>来源（文档名或后端模块，一行一个）</label>
      <textarea class="compact" data-f="source_ref">${esc(f.source_ref || "")}</textarea></div>
    ${d.similar_card ? `<div class="field full" data-answer-mode="${esc(d.draft_id)}">
      <label>答案处理</label>
      <select data-f="answer_mode">
        <option value="keep">只并问法（老卡答案正确，保持不变）</option>
        <option value="replace">用上面的答案更新老卡</option>
      </select>
      <span class="help">判 keep 时上面的「一句话答案/详细说明」不会采用，可留原样；判 replace 必须先填好答案。</span>
    </div>` : ""}
  </div>
  <div class="review-actions">
    <button class="btn small" data-act="reject" data-id="${esc(d.draft_id)}">拒绝</button>
    <button class="btn small" data-act="save" data-id="${esc(d.draft_id)}">保存草稿</button>
    <button class="btn primary small" data-act="approve" data-id="${esc(d.draft_id)}">${d.similar_card ? "通过并处理" : "通过并新建卡"}</button>
  </div>`;
}

function kbHtml(kb) {
  // 集合对应的 provider：glm 集合名含 _glm，其余为 local
  const provOf = name => (/glm/i.test(name) ? "glm" : "local");
  const rows = (kb.items || []).map(it => {
    const provInUse = provOf(it.collection) === kb.embedding_provider;
    // active 由服务端按「指针优先、缺省默认」判定，表示「该 provider 的当前集合」；
    // 只有与在用的 embedding provider 一致时，才是线上真正生效的集合。
    const state = it.active
      ? (provInUse ? '<span class="tag ok">活跃</span>' : '<span class="tag mute">备用</span>')
      : '<span class="tag mute">历史</span>';
    const dimmed = !provInUse ? ' class="dim"' : "";
    return `
    <tr${dimmed}>
      <td class="mono">${esc(it.collection)}</td>
      <td class="mono">${fmtNum(it.count)}</td>
      <td>${state}${it.default ? '<span class="tag mute">默认</span>' : ""}</td>
      <td>
        ${!it.active && it.count > 0 ? `<button class="btn small" data-switch="${esc(it.collection)}">切换</button>` : ""}
        ${it.deletable ? `<button class="btn small danger" data-del="${esc(it.collection)}">删除</button>` : ""}
      </td>
    </tr>`;
  }).join("");
  const cur = kb.pointer && kb.pointer[kb.embedding_provider];
  return `<div class="card">
    <div class="card-head"><h3>blue-green 集合</h3>
      <span class="hint">当前 embedding：${esc(kb.embedding_provider)}${cur ? " · 指针 " + esc(cur) : ""}</span></div>
    ${rows ? `<table class="table">
      <thead><tr><th>集合</th><th>条数</th><th>状态</th><th>操作</th></tr></thead>
      <tbody>${rows}</tbody></table>` : emptyState("没有集合", "∅")}
    <p class="hint footnote">
      「活跃」= 当前 embedding 正在使用的集合；「备用」= 另一 provider 的集合（切换 embedding 后才生效）；
      「历史」= 旧版本，可删除回收磁盘。切换立即生效、不重启，旧集合保留可回滚。
    </p>
  </div>`;
}

function bindKnowledge(root, review, kb) {
  bindMergePick(root);
  $$("[data-toggle]", root).forEach(h => {
    h.addEventListener("click", () => {
      const id = h.dataset.toggle;
      if (state.openDrafts.has(id)) state.openDrafts.delete(id); else state.openDrafts.add(id);
      const body = $(`[data-body="${CSS.escape(id)}"]`, root);
      body.classList.toggle("open");
    });
  });
  $$("[data-kind]", root).forEach(seg => {
    const id = seg.dataset.kind;
    $$("button", seg).forEach(b => {
      b.addEventListener("click", () => {
        $$("button", seg).forEach(x => x.classList.remove("is-active"));
        b.classList.add("is-active");
        seg.dataset.selected = b.dataset.kind;
      });
    });
    seg.dataset.selected = f_defaultKind(review, id);
  });

  $$("[data-act]", root).forEach(btn => {
    btn.addEventListener("click", () => submitDraft(btn.dataset.act, btn.dataset.id, root));
  });
  $("#rebuild-btn").addEventListener("click", rebuildIndex);
  $$("[data-switch]", root).forEach(b => b.addEventListener("click", () => switchCollection(b.dataset.switch)));
  $$("[data-del]", root).forEach(b => b.addEventListener("click", () => deleteCollection(b.dataset.del)));
}

function f_defaultKind(review, id) {
  const d = (review.pending || []).find(x => x.draft_id === id);
  return d && d.form && d.form.kind === "full" ? "full" : "simple";
}

/* 切换「并入目标卡」：拉目标卡详情，只替换详情区 [data-oldcard]，
 * 下拉框与表单原样保留——既不丢已填内容，也保证提交时读得到选中值。 */
function bindMergePick(root) {
  $$("[data-merge-pick]", root).forEach(sel => {
    sel.addEventListener("change", async () => {
      const id = sel.dataset.mergePick;
      const wrap = $(`[data-oldcard="${CSS.escape(id)}"]`, root);
      const d = (state.review.pending || []).find(x => x.draft_id === id);
      if (!wrap || !d) return;
      const modeField = $(`[data-answer-mode="${CSS.escape(id)}"]`, root);

      if (sel.value === "__new__") {
        wrap.innerHTML = `<div class="old-card"><p class="help">
          已判定为<b>另一件事</b>：通过后将新建独立卡片，不并入任何老卡。可从下拉框改回。
        </p></div>`;
        if (modeField) modeField.hidden = true;   // 新建卡没有「只并问法/换答案」之分
        return;
      }
      if (modeField) modeField.hidden = false;

      const cid = sel.value;
      wrap.innerHTML = `<div class="old-card"><p class="help">正在读取 ${esc(cid)} …</p></div>`;
      try {
        const c = await api(
          `/api/ops/cards/${encodeURIComponent(cid)}?draft_id=${encodeURIComponent(id)}`,
        );
        // 用户可能在请求返回前又换了一张，过期响应直接丢弃
        if (sel.value !== cid) return;
        wrap.innerHTML = oldCardBody(d, c);
      } catch (e) {
        if (sel.value !== cid) return;
        wrap.innerHTML = `<div class="old-card"><p class="help warn">读取 ${esc(cid)} 失败：${esc(e.message)}</p></div>`;
      }
    });
  });
}

function collectForm(root, id) {
  const scope = $(`[data-body="${CSS.escape(id)}"]`, root);
  const form = { card_id_hint: "" };
  $$("[data-f]", scope).forEach(el => { form[el.dataset.f] = el.value; });
  const seg = $(`[data-kind="${CSS.escape(id)}"]`, scope);
  form.kind = seg && seg.dataset.selected ? seg.dataset.selected : "simple";
  const d = (state.review.pending || []).find(x => x.draft_id === id);
  form._question = (d && d.form && d.form._question) || (d && d.question) || "";
  return form;
}

async function submitDraft(action, id, root) {
  const form = collectForm(root, id);
  const d = (state.review.pending || []).find(x => x.draft_id === id);
  // 并入目标以审核人在「老卡现状」面板里的选择为准；选「另一件事」则走新建。
  const pick = $(`[data-merge-pick="${CSS.escape(id)}"]`, root);
  let mergeTarget = "";
  let targetMode = "";
  if (action === "approve") {
    if (pick && pick.value === "__new__") {
      targetMode = "new";
    } else {
      mergeTarget = (pick && pick.value) || (d && d.similar_card) || "";
    }
  }
  let reason = "";
  if (action === "reject") {
    const input = prompt("拒绝原因（夜跑将不再为同一问题生成草稿）：");
    if (input === null) return;  // 取消则不提交
    reason = input.trim();
  }
  try {
    const payload = {
      action, form, merge_target: mergeTarget, target_mode: targetMode,
      answer_mode: form.answer_mode || "keep", reason,
    };
    delete form.answer_mode;
    const res = await api("/api/ops/review/" + encodeURIComponent(id), {
      method: "POST", body: JSON.stringify(payload),
    });
    if (!res.ok) {
      toast(res.message + (res.errors ? "：" + res.errors.join("；") : ""), "bad");
      return;
    }
    toast(res.message || "操作成功", "ok");
    state.openDrafts.delete(id);
    renderKnowledge();
  } catch (e) {
    toast("操作失败：" + e.message, "bad");
  }
}

/* 重建索引：后端已改为后台任务，这里先启动再轮询进度。
 * 重建可能要几十秒到十几分钟，不能靠一个长请求等（网关会超时），
 * 也不能让按钮一直「重建中…」却看不到进展。 */
async function rebuildIndex() {
  const btn = $("#rebuild-btn");
  btn.disabled = true; btn.textContent = "重建中…";
  try {
    await api("/api/ops/kb/rebuild", { method: "POST" });
  } catch (e) {
    btn.disabled = false; btn.textContent = "重建索引";
    toast("重建启动失败：" + e.message, "bad");
    return;
  }
  // 轮询状态：running 变 False 即结束，最多轮询 40 分钟兜底防死循环
  const deadline = Date.now() + 40 * 60 * 1000;
  try {
    for (;;) {
      await new Promise(r => setTimeout(r, 2000));
      let s = null;
      try {
        s = await api("/api/ops/kb/rebuild/status");
      } catch (e) {
        // 单次查询失败（如后端重启）不立即判定失败，继续轮询到兜底时间
        if (Date.now() > deadline) throw e;
        continue;
      }
      btn.textContent = s.running ? "重建中…" : "重建索引";
      if (s.running) {
        if (Date.now() > deadline) {
          toast("重建任务耗时过长，请稍后在面板或日志确认结果", "warn");
          break;
        }
        continue;
      }
      if (s.ok) {
        const failPart = (s.failed && s.failed.length)
          ? `（${s.failed.map(f => f.provider + " 未建").join("、")}）` : "";
        const skipPart = (s.skipped && s.skipped.length)
          ? `（已跳过 ${s.skipped.join("、")}）` : "";
        toast((s.message || "索引已重建并切换") + failPart + skipPart,
              (s.failed && s.failed.length) ? "warn" : "ok");
      } else {
        toast("重建失败：" + (s.message || "未知原因"), "bad");
      }
      break;
    }
    renderKnowledge();
  } catch (e) {
    toast("重建任务查询失败：" + e.message, "bad");
  } finally {
    btn.disabled = false; btn.textContent = "重建索引";
  }
}

async function switchCollection(name) {
  if (!confirm(`把在线检索切换到集合 ${name}？\n立即生效，旧集合保留可回滚。`)) return;
  try {
    const res = await api("/api/ops/kb/switch", { method: "POST", body: JSON.stringify({ collection: name }) });
    toast(res.persisted ? `已切换到 ${name}（重启后保持）` : `已切换 ${name}（指针未落盘）`, res.persisted ? "ok" : "warn");
    renderKnowledge();
  } catch (e) {
    toast("切换失败：" + e.message, "bad");
  }
}

async function deleteCollection(name) {
  if (!confirm(`删除旧集合 ${name}？此操作不可恢复。`)) return;
  try {
    const res = await api("/api/ops/kb/delete", { method: "POST", body: JSON.stringify({ collections: [name] }) });
    if (res.deleted && res.deleted.length) toast("已删除：" + res.deleted.join(", "), "ok");
    if (res.skipped && res.skipped.length) toast("跳过：" + res.skipped.map(s => s.reason).join("；"), "warn");
    renderKnowledge();
  } catch (e) {
    toast("删除失败：" + e.message, "bad");
  }
}

/* ── 运行指标 ── */
async function renderMetrics() {
  const root = $("#view-metrics");
  root.innerHTML = skeleton(3);
  try {
    const [m, health] = await Promise.all([
      api("/api/ops/metrics"), api("/api/ops/health"),
    ]);
    const p = m.p95 || {};
    const idx = m.index || {};
    const llm = health.llm || {};

    const p95Cards = `
    <div class="grid cols-3">
      ${p95Card("问答耗时 p95", p.qa, "从收到问题到生成回答（含 LLM）")}
      ${p95Card("检索耗时 p95", p.retrieval, "Dense + Sparse + 融合")}
      ${p95Card("精排耗时 p95", p.rerank, "cross-encoder 打分")}
    </div>`;

    const presetBtns = (llm.presets || []).map(name => `
      <button class="btn preset-btn${name === llm.preset ? " is-active" : ""}"
              data-preset="${esc(name)}">${esc(name)}</button>`).join("");

    const llmCard = `<div class="card">
      <div class="card-head"><h3>模型与索引</h3><span class="hint">${llm.ready ? "就绪" : "有告警"}</span></div>
      <dl class="kv">
        <dt>对话模型</dt><dd>${esc(llm.model || "—")} <span class="tag mute">${esc(llm.provider || "")}</span></dd>
        <dt>向量模型</dt><dd>${esc(llm.embedding_model || "—")} <span class="tag mute">${esc(llm.embedding_provider || "")}</span></dd>
        <dt>当前集合</dt><dd class="mono">${esc(llm.collection || idx.provider || "—")}</dd>
        <dt>向量条数</dt><dd class="mono">${fmtNum(llm.document_count != null ? llm.document_count : idx.vectors)}</dd>
        <dt>索引一致性</dt><dd>${idx.consistent ? '<span class="tag ok">一致</span>' : '<span class="tag warn">需重建（卡片已变更）</span>'}</dd>
      </dl>
      ${presetBtns ? `<div class="preset-row">
        <span class="hint">场景（同时决定对话与向量模型）：</span>
        ${presetBtns}
        ${llm.preset ? "" : '<span class="tag mute">自定义组合</span>'}
      </div>` : ""}
      ${(llm.warnings || []).map(w => `<div class="help warn warn-note">⚠ ${esc(w)}</div>`).join("")}
    </div>`;

    const groups = (m.groups || []).map(g => `
      <div class="metric-group card">
        <h3>${esc(g.title)}</h3>
        ${g.rows.map(r => `
          <div class="metric-row">
            <div>
              <div class="m-label">${esc(r.label)} <span class="tag mute">${esc(r.detail)}</span></div>
              <div class="m-desc">${esc(r.desc)}</div>
            </div>
            <div class="m-expect">${esc(r.expect)}</div>
            <div class="m-val${r.value ? "" : " empty"}">${fmtNum(r.value)}</div>
          </div>`).join("")}
      </div>`).join("");

    root.innerHTML = `
      ${p95Cards}
      <div class="gap-top">${llmCard}</div>
      <div class="section-title"><h2>指标明细</h2><div class="rule"></div>
        <span class="hint">计数类为进程启动以来累计，重启清零，看趋势为主</span></div>
      ${groups || emptyState("暂无指标", "∅")}`;

    root.querySelectorAll(".preset-btn").forEach(btn => {
      btn.addEventListener("click", () => switchPreset(btn.dataset.preset));
    });
  } catch (e) {
    root.innerHTML = emptyState("加载失败：" + e.message, "!");
  }
}

async function switchPreset(name) {
  if (!confirm(`切到场景「${name}」？\n会同时切换对话模型与向量模型，立即生效。`)) return;
  try {
    const res = await api("/api/llm/switch", {
      method: "POST", body: JSON.stringify({ preset: name }),
    });
    toast(`已切到 ${name}（${res.to} / ${res.embedding_provider}，索引 ${fmtNum(res.indexed)} 条）`, "ok");
    renderMetrics();
  } catch (e) {
    toast("切换失败：" + e.message, "bad");
  }
}

function p95Card(label, val, desc) {
  const color = !val ? "var(--text-mute)" : val > 30 ? "var(--bad)" : val > 5 ? "var(--warn)" : "var(--ok)";
  return `<div class="card kpi">
    <div class="kpi-label">${label}</div>
    <div class="kpi-value" style="color:${color}">${fmtDur(val)}</div>
    <div class="kpi-foot"><span>${esc(desc)}</span></div>
  </div>`;
}

/* ── 启动 ── */
function bindChrome() {
  $$(".nav-item").forEach(b => b.addEventListener("click", () => switchView(b.dataset.view)));
  $$("#range button").forEach(b => b.addEventListener("click", () => {
    $$("#range button").forEach(x => x.classList.remove("is-active"));
    b.classList.add("is-active");
    state.days = Number(b.dataset.days);
    state.q.page = 1;
    renderView(state.view);
  }));
  $("#refresh-btn").addEventListener("click", () => renderView(state.view));
  $("#drawer-close").addEventListener("click", closeDrawer);
  $("#drawer-mask").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", e => { if (e.key === "Escape") closeDrawer(); });
}

async function boot() {
  bindChrome();
  const style = document.createElement("style");
  style.textContent = "@keyframes shimmer{0%{background-position:200% 0}100%{background-position:-200% 0}}";
  document.head.appendChild(style);
  await refreshStatus();
  switchView("overview");
}

/* 后端比代码旧时自动重启会短暂断连：轮询直到新进程回来。
 * 只在页面上提示并重试，不整页刷新打断正在编辑的表单。 */
async function waitForRestart() {
  for (let i = 0; i < 20; i++) {
    await new Promise(r => setTimeout(r, 2000));
    try {
      const h = await api("/api/ops/health");
      const code = (h.health || {}).code || {};
      if (code.stale) { setStatus("warn", `代码已更新，自动重启中…（${i + 1}）`); continue; }
      setStatus("ok", "服务正常");
      toast("服务已自动重启，代码版本已更新", "ok");
      renderView(state.view);
      return;
    } catch (e) { /* 重启窗口内连接失败，继续等 */ }
  }
  setStatus("bad", "自动重启未见效，请手动重启");
}

async function refreshStatus() {
  try {
    const h = await api("/api/ops/health");
    const health = h.health || {};
    const st = health.status;
    // 降级时优先指出具体是哪个组件，运维一眼知道该看什么
    let detail = "";
    if (st !== "ok") {
      const bad = Object.entries(health.components || {})
        .filter(([, v]) => v.status !== "ok")
        .map(([k]) => ({ app: "应用", database: "数据库", chromadb: "向量库",
          llm: "大模型", redis: "Redis", index: "索引" })[k] || k);
      detail = bad.length ? ` · ${bad.join("、")}` : "";
    }
    // 进程比代码旧：接口可能缺新字段，页面表现会与代码不一致
    const code = health.code || {};
    if (code.stale) {
      if (code.auto_restart) { setStatus("warn", "代码已更新，自动重启中…"); waitForRestart(); }
      else setStatus("warn", "后端比代码旧，请重启服务");
      return;
    }
    setStatus(st === "ok" ? "ok" : "warn", st === "ok" ? "服务正常" : "降级" + detail);
  } catch (e) {
    setStatus("bad", "服务不可达");
  }
}

document.addEventListener("DOMContentLoaded", boot);

