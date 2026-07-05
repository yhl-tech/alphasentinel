/* ═══════════════════════════════════════════════════════════
   AlphaSentinel V3.1 前端逻辑
   零外部依赖:图表为手绘 canvas,离线可用
   ═══════════════════════════════════════════════════════════ */
"use strict";

const $ = (id) => document.getElementById(id);
const API = "";  // 同源

let COINS = ["BTC", "ETH", "BNB", "SOL", "XRP", "ADA", "AVAX", "DOT", "MATIC", "LINK"];
let currentPage = "overview";
let overviewTimer = null;

/* ── 基础工具 ─────────────────────────────────────────── */
function authHeaders() {
  const t = localStorage.getItem("as_token");
  return t ? { "X-Auth-Token": t } : {};
}
function promptToken() {
  const t = prompt("此面板已启用访问令牌(DASHBOARD_TOKEN),请输入:");
  if (t) { localStorage.setItem("as_token", t.trim()); location.reload(); }
}
async function jget(path) {
  const r = await fetch(API + path, { headers: authHeaders() });
  if (r.status === 401) { promptToken(); throw new Error("需要访问令牌"); }
  if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || `HTTP ${r.status}`);
  return r.json();
}
async function jsend(path, method, body) {
  const r = await fetch(API + path, {
    method, headers: { "Content-Type": "application/json", ...authHeaders() },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (r.status === 401) { promptToken(); throw new Error("需要访问令牌"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `HTTP ${r.status}`);
  return data;
}
function toast(msg, ms = 2600) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(t._h);
  t._h = setTimeout(() => t.classList.remove("show"), ms);
}
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function fmtPrice(v) {
  if (v == null || isNaN(v)) return "--";
  v = Number(v);
  if (v >= 1000) return v.toLocaleString("en-US", { maximumFractionDigits: 2 });
  if (v >= 1) return v.toFixed(3).replace(/\.?0+$/, "");
  return v.toFixed(8).replace(/\.?0+$/, "");
}
function fmtPct(v, digits = 2) {
  if (v == null || isNaN(v)) return "--";
  const n = Number(v);
  return (n > 0 ? "+" : "") + n.toFixed(digits) + "%";
}
function pctClass(v) { return v == null ? "" : (Number(v) > 0 ? "pos" : Number(v) < 0 ? "neg" : ""); }
function fmtTime(iso, withDate = true) {
  if (!iso) return "--";
  const d = new Date(iso);
  const hm = d.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit", hour12: false });
  if (!withDate) return hm;
  return `${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")} ${hm}`;
}
function ago(iso) {
  if (!iso) return "--";
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 90) return "刚刚";
  if (s < 3600) return Math.round(s / 60) + " 分钟前";
  if (s < 86400) return Math.round(s / 3600) + " 小时前";
  return Math.round(s / 86400) + " 天前";
}

const SIG_LABEL = {
  STRONG_BUY: ["强烈买入", "b-buy"], BUY: ["买入", "b-buy"],
  SELL: ["卖出", "b-sell"], STRONG_SELL: ["强烈卖出", "b-sell"],
  EMERGENCY: ["紧急", "b-l0"], HOLD: ["观望", "b-gray"],
};
const REGIME_LABEL = {
  trend_up: ["趋势↑", "b-buy"], trend_down: ["趋势↓", "b-sell"],
  range: ["震荡", "b-info"], unknown: ["未知", "b-gray"],
};
function sigBadge(t) {
  const [label, cls] = SIG_LABEL[t] || [t, "b-gray"];
  return `<span class="badge ${cls}">${label}</span>`;
}
function regimeBadge(r) {
  const [label, cls] = REGIME_LABEL[r] || REGIME_LABEL.unknown;
  return `<span class="badge ${cls}">${label}</span>`;
}
function levelBadge(l) {
  return `<span class="badge ${l === "L0" ? "b-l0" : l === "L1" ? "b-warn" : "b-gray"}">${esc(l)}</span>`;
}
function gauge(score) {
  if (score == null) return '<span style="color:var(--faint)">--</span>';
  const s = Math.max(0, Math.min(100, Number(score)));
  const cls = s <= 40 ? "buy" : s >= 60 ? "sell" : "";
  return `<div class="gauge-row"><div class="gauge" style="flex:1">
    <span class="pin ${cls}" style="left:${s}%"></span></div>
    <span class="gauge-val ${cls === "buy" ? "pos" : cls === "sell" ? "neg" : ""}">${s.toFixed(1)}</span></div>`;
}
function dimBars(t, f, s, d) {
  const one = (v) => {
    if (v == null) return '<span class="dim na" title="无数据"></span>';
    const x = Math.max(0, Math.min(100, v));
    const color = x <= 40 ? "var(--buy)" : x >= 60 ? "var(--sell)" : "var(--faint)";
    return `<span class="dim" title="${x.toFixed(0)}"><i style="width:${x}%;background:${color}"></i></span>`;
  };
  return `<div class="dims">${one(t)}${one(f)}${one(s)}${one(d)}</div>`;
}

/* ── 手绘折线图 ───────────────────────────────────────── */
function drawLineChart(canvas, seriesList, opts = {}) {
  const dpr = window.devicePixelRatio || 1;
  const W = canvas.clientWidth || canvas.parentElement.clientWidth || 600;
  const H = canvas.getAttribute("height") ? Number(canvas.getAttribute("height")) : 230;
  canvas.width = W * dpr; canvas.height = H * dpr;
  canvas.style.height = H + "px";
  const ctx = canvas.getContext("2d");
  ctx.scale(dpr, dpr);
  ctx.clearRect(0, 0, W, H);

  const padL = 48, padR = 12, padT = 12, padB = 24;
  const all = seriesList.flatMap((s) => s.data).filter((v) => v != null && !isNaN(v));
  if (!all.length) {
    ctx.fillStyle = "#9CA3AF"; ctx.font = "13px sans-serif"; ctx.textAlign = "center";
    ctx.fillText("暂无数据", W / 2, H / 2);
    return;
  }
  let lo = opts.min != null ? opts.min : Math.min(...all);
  let hi = opts.max != null ? opts.max : Math.max(...all);
  if (hi === lo) { hi += 1; lo -= 1; }
  const pad = (hi - lo) * 0.06;
  if (opts.min == null) lo -= pad;
  if (opts.max == null) hi += pad;

  const n = Math.max(...seriesList.map((s) => s.data.length));
  const x = (i) => padL + (i / Math.max(1, n - 1)) * (W - padL - padR);
  const y = (v) => padT + (1 - (v - lo) / (hi - lo)) * (H - padT - padB);

  // 网格 + 纵轴
  ctx.strokeStyle = "#F0F1F3"; ctx.fillStyle = "#9CA3AF";
  ctx.font = "10px 'JetBrains Mono',Consolas,monospace"; ctx.textAlign = "right";
  const ticks = 4;
  for (let i = 0; i <= ticks; i++) {
    const v = lo + ((hi - lo) * i) / ticks, yy = y(v);
    ctx.beginPath(); ctx.moveTo(padL, yy); ctx.lineTo(W - padR, yy); ctx.stroke();
    ctx.fillText(opts.fmt ? opts.fmt(v) : v.toFixed(hi - lo < 5 ? 1 : 0), padL - 6, yy + 3);
  }
  // 参考带(评分图:40/60阈值)
  if (opts.zones) {
    ctx.fillStyle = "rgba(11,138,92,.05)"; ctx.fillRect(padL, y(40), W - padL - padR, y(lo) - y(40));
    ctx.fillStyle = "rgba(214,69,69,.05)"; ctx.fillRect(padL, y(hi), W - padL - padR, y(60) - y(hi));
  }
  // 横轴首尾时间
  if (opts.labels && opts.labels.length) {
    ctx.textAlign = "left"; ctx.fillStyle = "#9CA3AF";
    ctx.fillText(opts.labels[0], padL, H - 8);
    ctx.textAlign = "right";
    ctx.fillText(opts.labels[opts.labels.length - 1], W - padR, H - 8);
  }
  // 折线
  for (const s of seriesList) {
    ctx.strokeStyle = s.color; ctx.lineWidth = s.width || 1.8;
    ctx.lineJoin = "round"; ctx.beginPath();
    let started = false;
    s.data.forEach((v, i) => {
      if (v == null || isNaN(v)) return;
      const xx = x(i), yy = y(v);
      if (!started) { ctx.moveTo(xx, yy); started = true; } else ctx.lineTo(xx, yy);
    });
    ctx.stroke();
    // 终点标记
    const last = [...s.data].reverse().find((v) => v != null && !isNaN(v));
    if (last != null && s.dot !== false) {
      const li = s.data.length - 1 - [...s.data].reverse().findIndex((v) => v != null && !isNaN(v));
      ctx.fillStyle = s.color;
      ctx.beginPath(); ctx.arc(x(li), y(last), 3, 0, Math.PI * 2); ctx.fill();
    }
  }
}

/* ── 导航 ─────────────────────────────────────────────── */
function go(page) {
  currentPage = page;
  document.querySelectorAll(".nav button").forEach((b) =>
    b.classList.toggle("active", b.dataset.page === page));
  document.querySelectorAll(".page").forEach((p) =>
    p.classList.toggle("active", p.id === "page-" + page));
  if (page === "overview") loadOverview();
  if (page === "signals" && !$("sigTable")._loaded) loadSignals();
  if (page === "coin" && !$("coinDetail")._loaded) loadCoin();
  if (page === "scanner") { loadScanner(); loadManualWatch(); }
  if (page === "paper") loadPaper();
  if (page === "settings") loadSettings();
}
$("nav").addEventListener("click", (e) => {
  const b = e.target.closest("button[data-page]");
  if (b) go(b.dataset.page);
});

/* ── 时钟 ─────────────────────────────────────────────── */
setInterval(() => {
  $("clock").textContent = new Date().toLocaleTimeString("zh-CN", { hour12: false });
}, 1000);

/* ═══════════ 总览 ═══════════ */
async function loadOverview() {
  try {
    const [dash, health] = await Promise.all([jget("/api/dashboard"), jget("/health")]);
    $("apiDot").className = "dot " + (health.status === "healthy" ? "ok" : "bad");
    $("ovPush").textContent = health.daily_push_count ?? "--";
    $("ovPushLimit").textContent = "上限 " + (health.daily_push_limit ?? "--");

    const scores = dash.latest_scores || {};
    const coins = Object.keys(scores);
    if (coins.length) COINS = coins;

    // 恐惧贪婪:取任一币种快照里的值
    const anyFg = coins.map((c) => scores[c].fear_greed).find((v) => v != null);
    $("ovFg").textContent = anyFg != null ? anyFg : "--";
    $("ovFgLabel").textContent = anyFg == null ? "等待数据" :
      anyFg <= 25 ? "极度恐惧" : anyFg <= 45 ? "恐惧" : anyFg <= 55 ? "中性" : anyFg <= 75 ? "贪婪" : "极度贪婪";

    $("ovSigCount").textContent = (dash.recent_signals || []).length;

    // 评分表
    const tb = $("scoreTable").querySelector("tbody");
    if (!coins.length) {
      tb.innerHTML = '<tr><td colspan="7" class="empty">暂无评分数据 —— 调度器启动后约2分钟出现第一批快照</td></tr>';
    } else {
      tb.innerHTML = coins.map((c) => {
        const s = scores[c];
        return `<tr class="clickable" onclick="openCoin('${c}')">
          <td style="font-weight:600">${c}</td>
          <td>${gauge(s.composite_score)}</td>
          <td>${dimBars(s.score_technical, s.score_funding, s.score_sentiment, s.score_fundamental)}</td>
          <td>${regimeBadge(s.regime)}</td>
          <td class="num">${s.rsi_14 != null ? s.rsi_14.toFixed(1) : "--"}</td>
          <td class="num">${s.funding_rate != null ? (s.funding_rate * 100).toFixed(4) + "%" : "--"}</td>
          <td class="num" style="color:var(--faint)">${ago(s.ts)}</td>
        </tr>`;
      }).join("");
    }

    // 最近信号
    const sigs = dash.recent_signals || [];
    $("ovSignals").className = "";
    $("ovSignals").innerHTML = !sigs.length
      ? '<div class="empty">24小时内无信号 —— 市场处于中性区间时属正常</div>'
      : `<table><tbody>${sigs.slice(0, 6).map((s) => `<tr class="clickable" onclick="go('signals')">
          <td style="font-weight:600;width:52px">${esc(s.coin_id)}</td>
          <td>${sigBadge(s.signal_type)}</td>
          <td class="num">${s.composite_score?.toFixed(1) ?? "--"}</td>
          <td class="num" style="color:var(--faint);text-align:right">${fmtTime(s.created_at)}</td>
        </tr>`).join("")}</tbody></table>`;

    // 数据源健康
    const cs = dash.crawler_status || [];
    $("ovCrawlers").className = "";
    $("ovCrawlers").innerHTML = !cs.length
      ? '<div class="empty">暂无采集记录</div>'
      : `<table><tbody>${cs.map((c) => `<tr>
          <td><span class="dot ${c.status === "ok" || c.status === "success" ? "ok" : "bad"}"></span>
              <span style="margin-left:6px">${esc(c.source)}</span></td>
          <td class="num" style="color:var(--faint);text-align:right">${ago(c.last_success)}</td>
        </tr>`).join("")}</tbody></table>`;

    // 近30日胜率(用信号验证结果)
    loadWinRate();
  } catch (e) {
    $("apiDot").className = "dot bad";
    toast("总览加载失败: " + e.message);
  }
  loadExecBadge();
}

async function loadWinRate() {
  try {
    const d = await jget("/api/signals?hours=168&limit=200");
    const verified = (d.signals || []).filter((s) => s.is_win != null);
    if (!verified.length) { $("ovWinRate").textContent = "--"; $("ovWinDetail").textContent = "尚无已验证信号"; return; }
    const wins = verified.filter((s) => s.is_win).length;
    $("ovWinRate").textContent = ((wins / verified.length) * 100).toFixed(0) + "%";
    $("ovWinDetail").textContent = `近7天 ${wins}/${verified.length} · 按SL/TP路径扣成本`;
  } catch (e) { /* 静默 */ }
}

async function loadExecBadge() {
  try {
    const d = await jget("/api/execution/status");
    const b = $("execModeBadge");
    if (d.mode === "paper") { b.className = "badge b-info"; b.textContent = "模拟交易"; }
    else if (d.mode === "live") { b.className = "badge b-l0"; b.textContent = "实盘"; }
    else { b.className = "badge b-gray"; b.textContent = "仅推送"; }
  } catch (e) { /* 静默 */ }
}

function openCoin(c) { go("coin"); $("coinSel").value = c; loadCoin(); }

/* ═══════════ 信号 ═══════════ */
async function loadSignals() {
  $("sigTable")._loaded = true;
  const q = new URLSearchParams({ hours: $("sigHours").value, limit: 200 });
  if ($("sigCoin").value) q.set("coin_id", $("sigCoin").value);
  if ($("sigLevel").value) q.set("level", $("sigLevel").value);
  if ($("sigType").value) q.set("signal_type", $("sigType").value);
  const tb = $("sigTable").querySelector("tbody");
  tb.innerHTML = '<tr><td colspan="9" class="skel">加载中…</td></tr>';
  try {
    const d = await jget("/api/signals?" + q);
    const sigs = d.signals || [];
    $("sigCount").textContent = `共 ${sigs.length} 条`;
    if (!sigs.length) {
      tb.innerHTML = '<tr><td colspan="9" class="empty">该条件下没有信号</td></tr>';
      return;
    }
    window._sigCache = {};
    tb.innerHTML = sigs.map((s) => {
      window._sigCache[s.id] = s;
      const win = s.is_win == null
        ? '<span style="color:var(--faint)">--</span>'
        : s.is_win ? '<span class="badge b-buy">✓ 赢</span>' : '<span class="badge b-sell">✗ 输</span>';
      return `<tr class="clickable" onclick="toggleSig(${s.id}, this)">
        <td class="num" style="white-space:nowrap">${fmtTime(s.created_at)}</td>
        <td style="font-weight:600">${esc(s.coin_id)}</td>
        <td>${sigBadge(s.signal_type)}</td>
        <td>${levelBadge(s.level)}</td>
        <td class="num">${s.composite_score?.toFixed(1) ?? "--"}</td>
        <td class="num">$${fmtPrice(s.price_at_signal)}</td>
        <td class="num ${pctClass(s.outcome_4h_pct)}">${fmtPct(s.outcome_4h_pct)}</td>
        <td class="num ${pctClass(s.outcome_24h_pct)}">${fmtPct(s.outcome_24h_pct)}</td>
        <td>${win}</td>
      </tr>`;
    }).join("");
  } catch (e) {
    tb.innerHTML = `<tr><td colspan="9" class="empty">加载失败:${esc(e.message)}</td></tr>`;
  }
}

function toggleSig(id, tr) {
  const existing = tr.nextElementSibling;
  if (existing && existing.classList.contains("detail-row")) { existing.remove(); return; }
  document.querySelectorAll("#sigTable .detail-row").forEach((r) => r.remove());
  const s = window._sigCache[id];
  if (!s) return;
  const row = document.createElement("tr");
  row.className = "detail-row";
  row.innerHTML = `<td colspan="9">
    <div class="detail-grid">
      <div><div class="k">四维评分 技/资/情/基</div><div class="v">${[s.score_technical, s.score_funding, s.score_sentiment, s.score_fundamental].map((v) => v != null ? v.toFixed(0) : "--").join(" / ")}</div></div>
      <div><div class="k">参考止损</div><div class="v">$${fmtPrice(s.stop_loss)}</div></div>
      <div><div class="k">参考目标</div><div class="v">$${fmtPrice(s.take_profit)}</div></div>
      <div><div class="k">建议仓位</div><div class="v">${s.position_pct != null ? s.position_pct + "%" : "--"}</div></div>
      <div><div class="k">LLM置信度</div><div class="v">${s.llm_confidence != null ? (s.llm_confidence * 100).toFixed(0) + "%" : "--"}</div></div>
      <div><div class="k">8h 变化</div><div class="v ${pctClass(s.outcome_8h_pct)}">${fmtPct(s.outcome_8h_pct)}</div></div>
    </div>
    ${s.llm_reason ? `<div class="reason">📋 ${esc(s.llm_reason)}</div>` : ""}
    <div class="fb-btns">
      <button class="btn small" onclick="feedback(${id},'executed_long',event)">✅ 已执行多</button>
      <button class="btn small" onclick="feedback(${id},'executed_short',event)">🔻 已执行空</button>
      <button class="btn small" onclick="feedback(${id},'ignored',event)">⏭ 忽略</button>
    </div>
  </td>`;
  tr.after(row);
}

async function feedback(id, action, ev) {
  ev.stopPropagation();
  try {
    await jsend(`/api/signals/${id}/feedback`, "POST", { action });
    toast("反馈已记录,用于统计信号执行率");
  } catch (e) { toast("反馈失败: " + e.message); }
}

/* ═══════════ 币种分析 ═══════════ */
async function loadCoin() {
  $("coinDetail")._loaded = true;
  const coin = $("coinSel").value || COINS[0];
  const hours = $("coinHours").value;
  $("coinMeta").textContent = "加载中…";
  try {
    const [ind, kl] = await Promise.all([
      jget(`/api/indicators/${coin}?hours=${hours}`),
      jget(`/api/klines/${coin}?limit=300`).catch(() => null),
    ]);
    const rows = (ind.indicators || []).slice().reverse(); // 时间正序
    $("coinMeta").textContent = `${coin} · ${rows.length} 个快照`;

    // 评分走势
    drawLineChart($("scoreChart"), [
      { data: rows.map((r) => r.score_technical), color: "#c9d4f5", width: 1.4, dot: false },
      { data: rows.map((r) => r.composite_score), color: "#1F4FD8" },
    ], {
      min: 0, max: 100, zones: true,
      labels: rows.length ? [fmtTime(rows[0].ts), fmtTime(rows[rows.length - 1].ts)] : [],
    });

    // 价格(真实K线)
    const klines = kl?.klines || [];
    $("klineMeta").textContent = klines.length
      ? `${kl.interval} · ${klines.length} 根`
      : "尚无真实K线(等待调度器采集)";
    drawLineChart($("priceChart"), [
      { data: klines.map((k) => k.close), color: "#14181F" },
    ], {
      fmt: (v) => fmtPrice(v),
      labels: klines.length ? [fmtTime(klines[0].ts), fmtTime(klines[klines.length - 1].ts)] : [],
    });

    // 最新指标明细
    const last = rows[rows.length - 1];
    const grid = $("coinDetail");
    if (!last) {
      grid.innerHTML = '<span class="skel">暂无指标快照 —— 调度器每2分钟生成一次</span>';
      return;
    }
    const items = [
      ["综合评分", last.composite_score?.toFixed(1)],
      ["技术面", last.score_technical?.toFixed(1)],
      ["资金面", last.score_funding?.toFixed(1)],
      ["情绪面", last.score_sentiment?.toFixed(1)],
      ["基本面", last.score_fundamental?.toFixed(1)],
      ["RSI(14)", last.rsi_14?.toFixed(1)],
      ["MACD 柱", last.macd_histogram?.toFixed(2)],
      ["布林位置", last.bb_position != null ? (last.bb_position * 100).toFixed(0) + "%" : null],
      ["资金费率", last.funding_rate != null ? (last.funding_rate * 100).toFixed(4) + "%" : null],
      ["恐惧贪婪", last.fear_greed_index],
      ["快照时间", fmtTime(last.ts)],
    ];
    grid.innerHTML = items.map(([k, v]) =>
      `<div><div class="k">${k}</div><div class="v">${v ?? "--"}</div></div>`).join("");
  } catch (e) {
    $("coinMeta").textContent = "加载失败: " + e.message;
  }
}

/* ═══════════ 回测 ═══════════ */
async function runBacktest() {
  const btn = $("btRun");
  const wSum = ["btWt", "btWf", "btWs", "btWd"].reduce((a, id) => a + Number($(id).value || 0), 0);
  if (Math.abs(wSum - 1) > 0.001) { toast(`四维权重之和必须=1.0,当前=${wSum.toFixed(2)}`); return; }
  btn.disabled = true;
  btn.innerHTML = '<span class="spin"></span>回测运行中(拉取真实数据,请稍候)…';
  try {
    const body = {
      coin_id: $("btCoin").value,
      start_date: $("btStart").value,
      end_date: $("btEnd").value,
      initial_capital: Number($("btCap").value),
      fee_rate: Number($("btFee").value),
      slippage_rate: Number($("btSlip").value),
      buy_threshold: Number($("btBuy").value),
      sell_threshold: Number($("btSell").value),
      stop_loss_pct: Number($("btSl").value) / 100,
      take_profit_pct: Number($("btTp").value) / 100,
      weight_technical: Number($("btWt").value),
      weight_funding: Number($("btWf").value),
      weight_sentiment: Number($("btWs").value),
      weight_fundamental: Number($("btWd").value),
      position_mode: "signal_strength",
    };
    const d = await jsend("/api/backtest", "POST", body);
    renderBacktest(d);
    toast(`回测完成 · 数据源:${d.data_source} · ${d.data_rows} 根K线`);
  } catch (e) {
    toast("回测失败: " + e.message, 5000);
  } finally {
    btn.disabled = false;
    btn.textContent = "运行回测";
  }
}

function statCard(k, v, d, cls = "") {
  return `<div class="card stat"><div class="k">${k}</div>
    <div class="v ${cls}">${v}</div><div class="d">${d || ""}</div></div>`;
}

function renderBacktest(d) {
  const m = d.metrics;
  $("btResult").style.display = "block";
  $("btStats").innerHTML =
    statCard("策略净收益", fmtPct(m.total_return_pct), `年化 ${fmtPct(m.annualized_return_pct)}`, pctClass(m.total_return_pct)) +
    statCard("每笔净期望", fmtPct(m.expectancy_pct, 3), "这是最重要的数字", pctClass(m.expectancy_pct)) +
    statCard("净胜率", (m.signal_win_rate ?? 0) + "%", `${m.winning_trades}赢 / ${m.losing_trades}输 · 盈亏比 ${m.profit_loss_ratio}`) +
    statCard("最大回撤", "-" + m.max_drawdown_pct + "%", `夏普 ${m.sharpe_ratio} · 最长连亏 ${m.max_consecutive_losses} 笔`, "neg") +
    statCard("Alpha(vs买入持有)", fmtPct(m.alpha), `基准 ${fmtPct(m.benchmark_return_pct)}`, pctClass(m.alpha)) +
    statCard("信号频率", m.avg_signals_per_day + "/天", `共 ${m.total_signals} 个信号`) +
    statCard("成本合计", "$" + fmtPrice(m.total_costs_paid), "手续费+滑点,已从收益扣除", "neg") +
    statCard("数据", d.data_rows + " 根", d.data_source);
  $("btBench").textContent = `策略 ${fmtPct(m.total_return_pct)} vs 买入持有 ${fmtPct(m.benchmark_return_pct)}`;

  // 净值曲线 + 基准
  const eq = d.equity_curve || [];
  const cap = eq.length ? eq[0].equity : 10000;
  const p0 = eq.length ? eq[0].price : 1;
  drawLineChart($("btChart"), [
    { data: eq.map((e) => (cap * e.price) / p0), color: "#d9dde3", width: 1.3, dot: false },
    { data: eq.map((e) => e.equity), color: "#1F4FD8" },
  ], {
    fmt: (v) => "$" + Math.round(v).toLocaleString(),
    labels: eq.length ? [fmtTime(eq[0].ts), fmtTime(eq[eq.length - 1].ts)] : [],
  });

  // regime 分层
  const rb = d.regime_breakdown || {};
  const rtb = $("btRegime").querySelector("tbody");
  const keys = Object.keys(rb);
  rtb.innerHTML = !keys.length
    ? '<tr><td colspan="4" class="empty">无分层数据</td></tr>'
    : keys.map((k) => {
        const s = rb[k];
        return `<tr><td>${regimeBadge(k)}</td><td class="num">${s.trades}</td>
          <td class="num">${s.win_rate}%</td>
          <td class="num ${s.net_pnl > 0 ? "pos" : "neg"}">$${fmtPrice(s.net_pnl)}</td></tr>`;
      }).join("");

  // 交易明细
  const ttb = $("btTrades").querySelector("tbody");
  const trades = (d.trades || []).slice().reverse();
  ttb.innerHTML = !trades.length
    ? '<tr><td colspan="7" class="empty">无成交</td></tr>'
    : trades.map((t) => `<tr>
        <td class="num" style="white-space:nowrap">${fmtTime(t.open_time)}</td>
        <td>${t.direction === "long" ? '<span class="badge b-buy">多</span>' : '<span class="badge b-sell">空</span>'}</td>
        <td class="num">$${fmtPrice(t.entry_price)}</td>
        <td class="num">$${fmtPrice(t.exit_price)}</td>
        <td style="font-size:.76rem;color:var(--muted)">${
          { stop_loss: "止损", take_profit: "止盈", opposite_signal: "反向信号", end_of_backtest: "期末平仓" }[t.exit_reason] || esc(t.exit_reason)}</td>
        <td>${regimeBadge(t.regime)}</td>
        <td class="num ${t.net_pnl_usd > 0 ? "pos" : "neg"}">$${fmtPrice(t.net_pnl_usd)} <span style="color:var(--faint)">(${fmtPct(t.net_pnl_pct)})</span></td>
      </tr>`).join("");
  $("btResult").scrollIntoView({ behavior: "smooth", block: "start" });
}

/* ═══════════ 模拟交易 ═══════════ */
async function loadPaper() {
  try {
    const d = await jget("/api/execution/status");
    const off = d.mode === "off" || !d.state;
    $("paperOff").style.display = off ? "block" : "none";
    $("paperOn").style.display = off ? "none" : "block";
    $("paperOff").querySelector(".note").innerHTML = d.mode === "off"
      ? '当前执行模式为 <b>off</b>(只推送不执行)。要开启模拟交易:在 <code>.env</code> 中设置 <code>EXECUTION_MODE=paper</code> 后重启调度器。模拟交易用真实信号+模拟成交(含手续费和滑点),建议连续运行 4~8 周、净期望为正后再考虑其他选项。'
      : `模式已为 <b>${esc(d.mode)}</b>,调度器正在运行,尚未产生第一笔成交,等待下一个通过风控的信号即可。`;
    if (off) return;

    const st = d.state;
    const positions = st.positions || {};
    const init = st.initial_capital || 10000;
    // 净值/收益率由后端按持仓最新现价折算浮动盈亏计算(见 /api/execution/status)
    const equity = d.equity ?? st.cash;
    const ret = d.return_pct ?? (((equity - init) / init) * 100);
    $("ppEquity").textContent = "$" + fmtPrice(equity);
    $("ppReturn").innerHTML = `<span class="${pctClass(ret)}">${fmtPct(ret)}</span> · 初始 $${fmtPrice(init)}`;

    const s = d.stats;
    $("ppTrades").textContent = s ? s.total_trades : 0;
    $("ppWin").textContent = s ? `胜率 ${s.win_rate_pct}%` : "尚无平仓记录";
    $("ppPnl").textContent = s ? (s.total_net_pnl_usd >= 0 ? "+$" : "-$") + fmtPrice(Math.abs(s.total_net_pnl_usd)) : "--";
    $("ppPnl").className = "v " + (s && s.total_net_pnl_usd >= 0 ? "pos" : "neg");
    $("ppExp").textContent = s ? fmtPct(s.expectancy_pct, 3) : "--";
    $("ppExp").className = "v " + (s ? pctClass(s.expectancy_pct) : "");

    // 持仓
    const ptb = $("ppPos").querySelector("tbody");
    const coins = Object.keys(positions);
    $("ppRisk").textContent = `现金 $${fmtPrice(st.cash)} · 持仓 ${coins.length}`;
    ptb.innerHTML = !coins.length
      ? '<tr><td colspan="9" class="empty">当前无持仓 —— 等待下一个通过风控的信号</td></tr>'
      : coins.map((c) => {
          const p = positions[c];
          const pnl = p.unrealized_pnl_usd;
          const pnlCell = pnl == null
            ? '<span style="color:var(--faint)">--</span>'
            : `<span class="${pnl >= 0 ? "pos" : "neg"}">${pnl >= 0 ? "+$" : "-$"}${fmtPrice(Math.abs(pnl))} (${fmtPct(p.unrealized_pnl_pct)})</span>`;
          return `<tr>
            <td style="font-weight:600">${esc(c)}</td>
            <td>${p.direction === "long" ? '<span class="badge b-buy">多</span>' : '<span class="badge b-sell">空</span>'}</td>
            <td class="num">$${fmtPrice(p.entry_price)}</td>
            <td class="num">${p.current_price != null ? "$" + fmtPrice(p.current_price) : "--"}</td>
            <td class="num">$${fmtPrice(p.notional)}</td>
            <td class="num">${pnlCell}</td>
            <td class="num">$${fmtPrice(p.stop_loss)}</td>
            <td class="num">$${fmtPrice(p.take_profit)}</td>
            <td class="num" style="color:var(--faint)">${fmtTime(p.opened_at)}</td>
          </tr>`;
        }).join("");

    // 成交记录
    const ltb = $("ppLog").querySelector("tbody");
    const trades = d.trades || [];
    ltb.innerHTML = !trades.length
      ? '<tr><td colspan="7" class="empty">尚无平仓记录</td></tr>'
      : trades.map((t) => `<tr>
          <td class="num" style="white-space:nowrap">${fmtTime(t.closed_at)}</td>
          <td style="font-weight:600">${esc(t.coin)}</td>
          <td>${t.direction === "long" ? '<span class="badge b-buy">多</span>' : '<span class="badge b-sell">空</span>'}</td>
          <td class="num">$${fmtPrice(t.entry_price)}</td>
          <td class="num">$${fmtPrice(t.exit_price)}</td>
          <td style="font-size:.76rem;color:var(--muted)">${
            { stop_loss: "止损", take_profit: "止盈", opposite_signal: "反向信号" }[t.exit_reason] || esc(t.exit_reason)}</td>
          <td class="num ${t.net_pnl_usd > 0 ? "pos" : "neg"}">$${fmtPrice(t.net_pnl_usd)} <span style="color:var(--faint)">(${fmtPct(t.net_pnl_pct)})</span></td>
        </tr>`).join("");
  } catch (e) {
    $("paperOff").style.display = "block";
    $("paperOn").style.display = "none";
    toast("模拟交易状态加载失败: " + e.message);
  }
}

/* ═══════════ 设置 ═══════════ */
let strategyCache = null;
async function loadSettings() {
  try {
    const [cfg, health] = await Promise.all([jget("/api/strategy"), jget("/health")]);
    strategyCache = cfg;
    $("stWt").value = cfg.weights.technical;
    $("stWf").value = cfg.weights.funding;
    $("stWs").value = cfg.weights.sentiment;
    $("stWd").value = cfg.weights.fundamental;
    $("stBuy").value = cfg.thresholds.buy;
    $("stSell").value = cfg.thresholds.sell;
    $("stConf").value = cfg.thresholds.llm_confidence_min;
    $("stLimit").value = cfg.push.daily_limit;
    $("stQuietStart").value = cfg.push.quiet_start;
    $("stQuietEnd").value = cfg.push.quiet_end;
    $("stCoins").value = (cfg.watched_coins || []).join(" ");
    $("stExecMode").value = cfg.execution_mode || "off";
    $("stMsg").textContent = cfg.updated_at ? "上次修改 " + fmtTime(cfg.updated_at) : "";

    const exec = await jget("/api/execution/status").catch(() => ({ mode: "?" }));
    $("sysInfo").innerHTML = [
      ["系统状态", health.status === "healthy" ? "正常" : "降级"],
      ["版本", "V3.1"],
      ["已设置执行模式", { off: "仅推送", paper: "模拟交易", live: "实盘" }[cfg.execution_mode] || cfg.execution_mode],
      ["调度器当前生效", { off: "仅推送", paper: "模拟交易", live: "实盘" }[exec.mode] || exec.mode],
      ["今日推送", `${health.daily_push_count} / ${health.daily_push_limit}`],
      ["监控币种", (cfg.watched_coins || []).join(" ") || "--"],
      ["免打扰", `${cfg.push.quiet_start}:00 ~ ${cfg.push.quiet_end}:00`],
    ].map(([k, v]) => `<div><div class="k">${k}</div><div class="v">${esc(v)}</div></div>`).join("");
  } catch (e) {
    $("stMsg").textContent = "加载失败: " + e.message;
  }
}

async function saveStrategy() {
  const wSum = ["stWt", "stWf", "stWs", "stWd"].reduce((a, id) => a + Number($(id).value || 0), 0);
  if (Math.abs(wSum - 1) > 0.001) { toast(`四维权重之和必须=1.0,当前=${wSum.toFixed(2)}`); return; }

  const coins = $("stCoins").value.split(/[\s,]+/).map((s) => s.trim().toUpperCase()).filter(Boolean);
  if (!coins.length) { toast("监控币种不能为空"); return; }

  const execMode = $("stExecMode").value;
  if (execMode === "live" && strategyCache?.execution_mode !== "live") {
    const ok = confirm(
      "⚠️ 即将切换为【实盘交易】模式，将使用真实资金下单。\n" +
      "请确认：已完成至少4~8周模拟交易验证、已在 .env 配置交易所API密钥和 LIVE_TRADING_CONFIRM。\n" +
      "未满足以上条件系统会自动降级为模拟交易。\n是否继续？"
    );
    if (!ok) return;
  }

  const c = strategyCache || { push: {} };
  try {
    await jsend("/api/strategy", "PUT", {
      weight_technical: Number($("stWt").value),
      weight_funding: Number($("stWf").value),
      weight_sentiment: Number($("stWs").value),
      weight_fundamental: Number($("stWd").value),
      buy_threshold: Number($("stBuy").value),
      sell_threshold: Number($("stSell").value),
      llm_confidence_min: Number($("stConf").value),
      push_min_level: c.push.min_level || "L1",
      daily_push_limit: Number($("stLimit").value),
      quiet_start_hour: Number($("stQuietStart").value),
      quiet_end_hour: Number($("stQuietEnd").value),
      watched_coins: coins,
      execution_mode: execMode,
    });
    toast("已保存,将在≤2分钟内生效");
    loadSettings();
  } catch (e) { toast("保存失败: " + e.message, 4500); }
}

async function testPush(channel) {
  toast("发送中…");
  try {
    const d = await jsend(`/api/push/test?channel=${channel}`, "POST");
    toast(d.message || (d.success ? "推送成功" : "推送失败"));
  } catch (e) { toast("推送失败: " + e.message); }
}

/* ═══════════ 初始化 ═══════════ */
function initSelectors() {
  const fill = (id, withAll) => {
    const el = $(id);
    const keep = withAll ? '<option value="">全部</option>' : "";
    el.innerHTML = keep + COINS.map((c) => `<option>${c}</option>`).join("");
  };
  fill("sigCoin", true);
  fill("coinSel", false);
  fill("btCoin", false);

  // 回测默认最近一年
  const today = new Date();
  const yearAgo = new Date(today.getTime() - 365 * 864e5);
  $("btEnd").value = today.toISOString().slice(0, 10);
  $("btStart").value = yearAgo.toISOString().slice(0, 10);
}

window.addEventListener("resize", () => {
  // 图表随窗口重绘(仅当前页)
  if (currentPage === "coin" && $("coinDetail")._loaded) loadCoin();
});

initSelectors();
loadOverview();
overviewTimer = setInterval(() => { if (currentPage === "overview") loadOverview(); }, 60000);

/* ═══════════ 市场扫描 ═══════════ */
const DETECTOR_LABEL = {
  breakout: ["横盘突破", "b-info"], spike_up: ["急涨", "b-buy"],
  spike_down: ["急跌", "b-sell"], listing_recovery: ["新币回升", "b-warn"],
};
function detBadge(d) {
  const [label, cls] = DETECTOR_LABEL[d] || [d, "b-gray"];
  return `<span class="badge ${cls}">${label}</span>`;
}

async function loadScanner() {
  $("scTable")._loaded = true;
  // 模式有效性统计
  try {
    const st = await jget("/api/scanner/stats?days=90");
    for (const det of ["breakout", "spike_up", "spike_down", "listing_recovery"]) {
      const s = (st.by_detector || {})[det];
      const v = $("scS_" + det), d = $("scD_" + det);
      if (!s) { v.textContent = "0"; d.textContent = "90天内无触发"; continue; }
      v.textContent = s.total_alerts;
      if (s.avg_24h_pct != null) {
        v.innerHTML = `${s.total_alerts} <span style="font-size:.9rem" class="${pctClass(s.avg_24h_pct)}">${fmtPct(s.avg_24h_pct)}</span>`;
        d.textContent = `触发后24h均值 · 上涨占比 ${s.up_rate_24h_pct}% (${s.verified}已验证)`;
      } else {
        d.textContent = "已触发,等待事后验证";
      }
    }
  } catch (e) { /* 静默 */ }

  // 警报流
  const tb = $("scTable").querySelector("tbody");
  try {
    const q = new URLSearchParams({ hours: $("scHours").value, limit: 150 });
    if ($("scDetector").value) q.set("detector", $("scDetector").value);
    const d = await jget("/api/scanner/alerts?" + q);
    const alerts = d.alerts || [];
    tb.innerHTML = !alerts.length
      ? '<tr><td colspan="11" class="empty">该时间段无异动警报 —— 扫描器每5分钟(急涨)和每小时(突破)各跑一轮</td></tr>'
      : alerts.map((a) => {
          const attr = a.attribution_type === "news_driven"
            ? `<span class="badge b-info" title="${esc(a.attribution || "")}">📰 消息驱动</span>`
            : a.attribution_type === "flow_driven"
            ? '<span class="badge b-warn" title="未检索到相关消息,回落风险更高">🌊 资金推动</span>'
            : '<span class="badge b-gray">--</span>';
          return `<tr title="${esc((a.summary || "") + (a.attribution ? "\\n归因: " + a.attribution : ""))}">
            <td class="num" style="white-space:nowrap">${fmtTime(a.triggered_at)}</td>
            <td style="font-weight:600">${esc(a.coin_id)}</td>
            <td>${detBadge(a.detector)}</td>
            <td class="num">${a.score?.toFixed(0) ?? "--"}</td>
            <td class="num">$${fmtPrice(a.price_at_alert)}</td>
            <td class="num ${pctClass(a.change_24h_pct)}">${fmtPct(a.change_24h_pct, 1)}</td>
            <td class="num">${a.volume_multiple ? a.volume_multiple + "×" : "--"}</td>
            <td>${attr}</td>
            <td class="num ${pctClass(a.outcome_24h_pct)}">${fmtPct(a.outcome_24h_pct, 1)}</td>
            <td class="num ${pctClass(a.outcome_72h_pct)}">${fmtPct(a.outcome_72h_pct, 1)}</td>
            <td class="num ${pctClass(a.outcome_7d_pct)}">${fmtPct(a.outcome_7d_pct, 1)}</td>
          </tr>`;
        }).join("");
  } catch (e) {
    tb.innerHTML = `<tr><td colspan="11" class="empty">加载失败:${esc(e.message)}</td></tr>`;
  }

  // 监控池
  const wb = $("scWatch").querySelector("tbody");
  try {
    const d = await jget("/api/scanner/watchlist");
    const coins = d.coins || [];
    const PHASE = { initial: "上市初期", washout: "洗盘中", ranging: "整理中", recovery: "回升确认", mature: "已成熟" };
    const REASON = { breakout: "横盘突破", spike_up: "急涨", new_listing: "新币", listing_recovery: "洗盘回升", manual: "手动" };
    wb.innerHTML = !coins.length
      ? '<tr><td colspan="7" class="empty">监控池为空 —— 扫描命中后自动加入</td></tr>'
      : coins.map((c) => `<tr>
          <td style="font-weight:600">${esc(c.symbol)}</td>
          <td><span class="badge b-gray">${REASON[c.reason] || esc(c.reason)}</span></td>
          <td>${c.lifecycle_phase ? `<span class="badge ${c.lifecycle_phase === "recovery" ? "b-warn" : "b-gray"}">${PHASE[c.lifecycle_phase] || esc(c.lifecycle_phase)}</span>` : "--"}</td>
          <td class="num">${c.age_days ?? "--"}</td>
          <td class="num ${c.drawdown_pct != null ? "neg" : ""}">${c.drawdown_pct != null ? "-" + c.drawdown_pct + "%" : "--"}</td>
          <td class="num" style="color:var(--faint)">${ago(c.last_hit_at)}</td>
          <td class="num" style="color:var(--faint)">${c.expires_at ? fmtTime(c.expires_at) : "--"}</td>
        </tr>`).join("");
  } catch (e) {
    wb.innerHTML = `<tr><td colspan="7" class="empty">加载失败:${esc(e.message)}</td></tr>`;
  }
}

/* ═══════════ 手动长期监控 ═══════════ */
async function addManualWatch() {
  const inp = $("mwInput");
  const coin = (inp.value || "").trim().toUpperCase();
  if (!coin) { toast("请输入币种代码"); return; }
  const btn = $("mwBtn");
  btn.disabled = true; btn.innerHTML = '<span class="spin"></span>校验中…';
  try {
    const d = await jsend("/api/watchlist/manual", "POST", { coin });
    toast(d.message || `${coin} 已加入监控`);
    inp.value = "";
    loadManualWatch();
  } catch (e) {
    toast("添加失败: " + e.message, 4000);
  } finally {
    btn.disabled = false; btn.textContent = "添加监控";
  }
}

async function removeManualWatch(symbol) {
  if (!confirm(`确定将 ${symbol.replace("USDT", "")} 移出长期监控?`)) return;
  try {
    await jsend(`/api/watchlist/manual/${symbol}`, "DELETE");
    toast("已移出监控");
    loadManualWatch();
  } catch (e) { toast("移除失败: " + e.message); }
}

async function loadManualWatch() {
  const tb = $("mwTable").querySelector("tbody");
  try {
    const d = await jget("/api/watchlist/manual");
    const coins = d.coins || [];
    tb.innerHTML = !coins.length
      ? '<tr><td colspan="7" class="empty">还没有手动监控的币种 —— 上方输入代码添加,比如 PEPE、WIF、ONDO</td></tr>'
      : coins.map((c) => `<tr>
          <td style="font-weight:600">${esc(c.coin_id)}</td>
          <td>${c.composite_score != null ? gauge(c.composite_score) : '<span style="color:var(--faint)">采集中</span>'}</td>
          <td class="num">${c.rsi_14 != null ? c.rsi_14.toFixed(1) : "--"}</td>
          <td>${c.regime ? regimeBadge(c.regime) : "--"}</td>
          <td>${c.has_data ? '<span class="badge b-buy">已有评分</span>' : '<span class="badge b-gray">等待首次采集</span>'}</td>
          <td class="num" style="color:var(--faint)">${fmtTime(c.added_at)}</td>
          <td><button class="btn small" onclick="removeManualWatch('${esc(c.symbol)}')">移除</button></td>
        </tr>`).join("");
  } catch (e) {
    tb.innerHTML = `<tr><td colspan="7" class="empty">加载失败:${esc(e.message)}</td></tr>`;
  }
}
