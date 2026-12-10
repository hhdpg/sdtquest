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
  setTimeout(() => { el.style.opacity = "0"; el.style.transition = "opacity .3s"; }, 3200);
  setTimeout(() => el.remove(), 3600);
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
      <td class="mono" style="color:var(--text-mute)">${i + 1}</td>
      <td class="q-text">${esc(q.question)}</td>
      <td class="mono" style="text-align:right">${fmtNum(q.count)}</td>
    </tr>`).join("");

  const h = health.health || {};
  const comps = h.components || {};
  const compLabels = { app: "应用", database: "数据库", chromadb: "向量库",
    llm: "大模型", redis: "Redis", index: "索引一致性" };
  const compHtml = Object.entries(comps).map(([k, v]) => {
    const ok = v.status === "ok";
    return `<div class="health-item">
      <div class="h-name"><i class="dot ${ok ? "ok" : "warn"}"></i>${esc(compLabels[k] || k)}</div>
      <div style="margin-top:6px;font-size:12.5px">${ok ? "正常" : "降级"}</div>
      ${v.reason ? `<div class="m-expect" style="margin-top:4px">${esc(v.reason)}</div>` : ""}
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
  <div class="grid cols-2" style="margin-top:16px">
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
        <td>${it.no_match_reason ? `<span class="tag warn">${esc(it.no_match_label)}</span>` : '<span style="color:var(--text-mute)">—</span>'}</td>
        <td>${it.grounding_flagged ? `<span class="tag bad">${Number(it.grounding_flagged)} 项存疑</span>` : '<span style="color:var(--text-mute)">—</span>'}</td>
        <td class="mono" style="color:var(--text-mute);white-space:nowrap">${fmtTimeSafe(it.created_at)}</td>
      </tr>`).join("");

    const pages = Math.max(1, Math.ceil(data.total / data.page_size));
    root.innerHTML = `
      ${questionsToolbar(data.total)}
      <div class="card" style="padding:6px 8px">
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
        <div class="answer-box">${esc(d.answer) || '<span style="color:var(--text-mute)">（无）</span>'}</div>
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
      ${(t.grounding_unsupported || []).length ? `<div class="block"><h4 style="color:var(--bad)">接地校验：资料中未提到</h4>
        <div class="chip-list">${t.grounding_unsupported.map(s => `<span class="chip" style="color:var(--bad);border-color:rgba(240,72,62,.4)">${esc(s)}</span>`).join("")}</div></div>` : ""}
      <div class="block">
        <h4>检索链路</h4>
        <div class="steps">
          ${stage("Dense", t.dense)}
          ${stage("Sparse", t.sparse)}
          ${stage("RRF", (t.rrf || []).map(x => ({ card_id: x, score: 0 })))}
          ${stage("Rerank", t.rerank)}
          ${promptCards ? `<div class="step"><span class="step-name">喂给模型</span><div class="step-nums">${promptCards}</div></div>` : ""}
        </div>
        ${t.prompt_truncated ? `<div class="help" style="margin-top:8px;color:var(--warn)">提示：上下文已达长度上限，部分卡片被截断</div>` : ""}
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
    const [review, kb] = await Promise.all([
      api("/api/ops/review"), api("/api/ops/kb"),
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
        <h2>补卡待审</h2><div class="rule"></div>
        <button class="btn primary small" id="rebuild-btn">重建索引</button>
      </div>
      <p class="hint" style="margin:-6px 0 14px;color:var(--text-mute);font-size:12px">
        机器人答不上来的问题在这里补答案；能并入老卡就并入，避免同质卡膨胀。通过后需重建索引生效。
      </p>
      <div class="review-list" id="review-list">${reviewHtml(review)}</div>

      <div class="section-title"><h2>集合版本与索引</h2><div class="rule"></div></div>
      ${kbHtml(kb)}
    `;
    bindKnowledge(root, review, kb);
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
        <span style="color:var(--text-mute)">${open ? "▲" : "▼"}</span>
      </div>
      <div class="review-body ${open ? "open" : ""}" data-body="${esc(d.draft_id)}">
        ${d.similar_card ? `<p class="help" style="color:var(--info)">相似卡：${esc(d.similar_card)}（优先并入）</p>` : ""}
        ${reviewForm(d, f)}
      </div>
    </div>`;
  }).join("");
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
      <textarea data-f="question_patterns" style="min-height:60px">${esc(f.question_patterns || "")}</textarea></div>
    <div class="field full"><label>来源（文档名或后端模块，一行一个）</label>
      <textarea data-f="source_ref" style="min-height:60px">${esc(f.source_ref || "")}</textarea></div>
  </div>
  <div class="field full">
    <label>答案处理</label>
    <select data-f="answer_mode">
      <option value="keep">只并问法（老卡答案正确，保持不变）</option>
      <option value="replace">用上面的答案更新老卡</option>
    </select>
  </div>
  <div class="review-actions">
    <button class="btn small" data-act="reject" data-id="${esc(d.draft_id)}">拒绝</button>
    <button class="btn small" data-act="save" data-id="${esc(d.draft_id)}">保存草稿</button>
    <button class="btn primary small" data-act="approve" data-id="${esc(d.draft_id)}">${d.similar_card ? "通过并并入老卡" : "通过并新建卡"}</button>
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
    const dimmed = !provInUse ? ' style="opacity:.6"' : "";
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
    <p class="hint" style="margin:12px 0 0;color:var(--text-mute);font-size:11.5px">
      「活跃」= 当前 embedding 正在使用的集合；「备用」= 另一 provider 的集合（切换 embedding 后才生效）；
      「历史」= 旧版本，可删除回收磁盘。切换立即生效、不重启，旧集合保留可回滚。
    </p>
  </div>`;
}

function bindKnowledge(root, review, kb) {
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
  const mergeTarget = action === "approve" && d && d.similar_card ? d.similar_card : "";
  let reason = "";
  if (action === "reject") {
    const input = prompt("拒绝原因（夜跑将不再为同一问题生成草稿）：");
    if (input === null) return;  // 取消则不提交
    reason = input.trim();
  }
  try {
    const payload = {
      action, form, merge_target: mergeTarget,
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

async function rebuildIndex() {
  const btn = $("#rebuild-btn");
  btn.disabled = true; btn.textContent = "重建中…";
  try {
    const res = await api("/api/ops/kb/rebuild", { method: "POST" });
    if (res.ok) {
      toast(res.message, res.failed && res.failed.length ? "warn" : "ok");
    } else {
      toast("重建失败：" + (res.detail || "").slice(0, 200), "bad");
    }
    renderKnowledge();
  } catch (e) {
    toast("重建失败：" + e.message, "bad");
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

    const llmCard = `<div class="card">
      <div class="card-head"><h3>模型与索引</h3><span class="hint">${llm.ready ? "就绪" : "有告警"}</span></div>
      <dl class="kv">
        <dt>对话模型</dt><dd>${esc(llm.model || "—")} <span class="tag mute">${esc(llm.provider || "")}</span></dd>
        <dt>向量模型</dt><dd>${esc(llm.embedding_model || "—")} <span class="tag mute">${esc(llm.embedding_provider || "")}</span></dd>
        <dt>当前集合</dt><dd class="mono">${esc(llm.collection || idx.provider || "—")}</dd>
        <dt>向量条数</dt><dd class="mono">${fmtNum(llm.document_count != null ? llm.document_count : idx.vectors)}</dd>
        <dt>索引一致性</dt><dd>${idx.consistent ? '<span class="tag ok">一致</span>' : '<span class="tag warn">需重建（卡片已变更）</span>'}</dd>
      </dl>
      ${(llm.warnings || []).map(w => `<div class="help" style="margin-top:8px;color:var(--warn)">⚠ ${esc(w)}</div>`).join("")}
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
            <div class="m-val" style="color:${r.value ? "var(--text)" : "var(--text-mute)"}">${fmtNum(r.value)}</div>
          </div>`).join("")}
      </div>`).join("");

    root.innerHTML = `
      ${p95Cards}
      <div style="margin-top:16px">${llmCard}</div>
      <div class="section-title"><h2>指标明细</h2><div class="rule"></div>
        <span class="hint" style="color:var(--text-mute);font-size:11.5px">计数类为进程启动以来累计，重启清零，看趋势为主</span></div>
      ${groups || emptyState("暂无指标", "∅")}`;
  } catch (e) {
    root.innerHTML = emptyState("加载失败：" + e.message, "!");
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
  try {
    const h = await api("/api/ops/health");
    const st = h.health && h.health.status;
    // 降级时优先指出具体是哪个组件，运维一眼知道该看什么
    let detail = "";
    if (st !== "ok") {
      const bad = Object.entries((h.health && h.health.components) || {})
        .filter(([, v]) => v.status !== "ok")
        .map(([k]) => ({ app: "应用", database: "数据库", chromadb: "向量库",
          llm: "大模型", redis: "Redis", index: "索引" })[k] || k);
      detail = bad.length ? ` · ${bad.join("、")}` : "";
    }
    setStatus(st === "ok" ? "ok" : "warn", st === "ok" ? "服务正常" : "降级" + detail);
  } catch (e) {
    setStatus("bad", "服务不可达");
  }
  switchView("overview");
}

document.addEventListener("DOMContentLoaded", boot);

