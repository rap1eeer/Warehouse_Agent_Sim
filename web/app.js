/* 仓库调度 Agent · 2D 场景渲染 + 面板 */

const W = 64, H = 36;
const canvas = document.getElementById('scene');
const ctx = canvas.getContext('2d');
const view = { S: 18, OX: 0, OY: 0 };

let snapA = null, snapB = null, tA = 0, tB = 0;
let lastLogKey = '';

/* ---------------------------------------------------------------- 工具 */

const clamp = (v, a, b) => Math.min(b, Math.max(a, v));
const lerp = (a, b, t) => a + (b - a) * t;
function lerpAng(a, b, t) {
  let d = (b - a + Math.PI) % (Math.PI * 2) - Math.PI;
  if (d < -Math.PI) d += Math.PI * 2;
  return a + d * t;
}
const X = x => view.OX + x * view.S;
const Y = y => view.OY + y * view.S;
const M = m => m * view.S;

function roundRect(x, y, w, h, r) {
  const rr = Math.min(r, Math.abs(w) / 2, Math.abs(h) / 2);
  ctx.beginPath();
  ctx.moveTo(x + rr, y);
  ctx.arcTo(x + w, y, x + w, y + h, rr);
  ctx.arcTo(x + w, y + h, x, y + h, rr);
  ctx.arcTo(x, y + h, x, y, rr);
  ctx.arcTo(x, y, x + w, y, rr);
  ctx.closePath();
}

function resize() {
  const box = canvas.parentElement.getBoundingClientRect();
  const dpr = Math.min(2, window.devicePixelRatio || 1);
  canvas.width = Math.round(box.width * dpr);
  canvas.height = Math.round(box.height * dpr);
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  const pad = 18;
  const s = Math.min((box.width - pad * 2) / W, (box.height - pad * 2) / H);
  view.S = s;
  view.OX = (box.width - W * s) / 2;
  view.OY = (box.height - H * s) / 2;
}

/* ---------------------------------------------------------------- 场景绘制 */

function drawFloor() {
  ctx.fillStyle = '#FBFAF7';
  ctx.fillRect(X(0), Y(0), M(W), M(H));

  ctx.strokeStyle = '#F1EEE6';
  ctx.lineWidth = 1;
  ctx.beginPath();
  for (let x = 4; x < W; x += 4) { ctx.moveTo(X(x), Y(0)); ctx.lineTo(X(x), Y(H)); }
  for (let y = 4; y < H; y += 4) { ctx.moveTo(X(0), Y(y)); ctx.lineTo(X(W), Y(y)); }
  ctx.stroke();

  ctx.fillStyle = '#B6AF9C';
  const fs = Math.max(10, M(0.62));
  ctx.font = `500 ${fs}px system-ui,-apple-system,"Microsoft YaHei",sans-serif`;
  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  ctx.fillText('出库 / 拣选区', X(1.2), Y(2.2));
  ctx.textAlign = 'center';
  ctx.fillText('存 储 区', X(36), Y(2.2));

  ctx.strokeStyle = '#E4E0D6';
  ctx.strokeRect(X(0.5), Y(0.5), M(W) - 1, M(H) - 1);
}

function drawDock(d) {
  roundRect(X(d.x), Y(d.y), M(d.w), M(d.h), M(0.5));
  ctx.fillStyle = '#E6F1FB';
  ctx.fill();
  ctx.setLineDash([M(0.35), M(0.22)]);
  ctx.strokeStyle = '#378ADD';
  ctx.lineWidth = Math.max(1, M(0.06));
  ctx.stroke();
  ctx.setLineDash([]);

  const fs = Math.max(9, M(0.5));
  ctx.font = `500 ${fs}px system-ui,-apple-system,"Microsoft YaHei",sans-serif`;
  ctx.fillStyle = '#185FA5';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText('出库口 D1', X(d.x + d.w / 2), Y(d.y + d.h / 2));

  // 出库箭头
  ctx.strokeStyle = '#85B7EB';
  ctx.lineWidth = Math.max(1, M(0.07));
  for (let i = 0; i < 3; i++) {
    const yy = Y(d.y + 1.1 + i * 1.9);
    const x0 = X(d.x + d.w - 0.7), x1 = X(d.x + 0.9);
    ctx.beginPath();
    ctx.moveTo(x0, yy);
    ctx.lineTo(x1, yy);
    ctx.stroke();
    ctx.beginPath();
    ctx.moveTo(x1, yy);
    ctx.lineTo(X(d.x + 1.4), yy - M(0.28));
    ctx.moveTo(x1, yy);
    ctx.lineTo(X(d.x + 1.4), yy + M(0.28));
    ctx.stroke();
  }
}

const SKU_ORDER = ['A', 'B', 'C'];

function drawRacks(s) {
  const colors = s.colors || {};
  for (const r of s.racks) {
    const x = X(r.x), y = Y(r.y), w = M(r.w), h = M(r.h);

    ctx.fillStyle = 'rgba(60,55,45,.05)';
    roundRect(x + M(0.05), y + M(0.1), w, h, Math.min(3, M(0.1)));
    ctx.fill();

    roundRect(x, y, w, h, Math.min(3, M(0.1)));
    ctx.fillStyle = '#C7C0AF';
    ctx.fill();
    ctx.strokeStyle = '#A79F8C';
    ctx.lineWidth = Math.max(1, M(0.04));
    ctx.stroke();

    // 库存块：每种 SKU 占一个货位，最多画 3 件
    const chip = M(0.4);
    const present = SKU_ORDER.filter(k => (r.stock[k] || 0) > 0);
    present.forEach((sku, i) => {
      const n = Math.min(3, r.stock[sku] || 0);
      const slot = ((i + 1) * 3) / (present.length + 1);
      const cx = X(r.x + (r.w * slot) / 3);
      for (let k = 0; k < n; k++) {
        const py = Y(r.y + 0.3 + k * 0.46);
        roundRect(cx - chip / 2, py, chip, chip * 0.82, 1.5);
        ctx.fillStyle = colors[sku] || '#888780';
        ctx.fill();
        ctx.strokeStyle = 'rgba(255,255,255,.55)';
        ctx.lineWidth = 1;
        ctx.stroke();
      }
    });

    const fs = Math.max(8, M(0.34));
    ctx.font = `${fs}px ui-monospace,Consolas,monospace`;
    ctx.fillStyle = '#9C9687';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    ctx.fillText(r.id, x + w / 2, y + h + M(0.1));
  }
}

function drawStations(s) {
  for (const st of s.stations) {
    const pw = 6.6, ph = 3.6;
    roundRect(X(st.x - pw / 2), Y(st.y - ph / 2), M(pw), M(ph), M(0.35));
    ctx.fillStyle = '#F0F5EC';
    ctx.fill();
    ctx.strokeStyle = '#CFDBC7';
    ctx.lineWidth = Math.max(1, M(0.05));
    ctx.stroke();

    const fs = Math.max(8.5, M(0.42));
    ctx.font = `500 ${fs}px system-ui,-apple-system,"Microsoft YaHei",sans-serif`;
    ctx.fillStyle = '#7E8B74';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    ctx.fillText(st.label || ('工位 ' + st.id), X(st.x - 3.1), Y(st.y - 1.95));

    // 停靠位
    for (const b of st.bays) {
      ctx.beginPath();
      ctx.arc(X(b[0]), Y(b[1]), M(0.62), 0, Math.PI * 2);
      ctx.setLineDash([M(0.16), M(0.14)]);
      ctx.strokeStyle = '#C7C2B2';
      ctx.lineWidth = Math.max(1, M(0.05));
      ctx.stroke();
      ctx.setLineDash([]);
    }

    // 订单箱
    const items = st.bin_items || {};
    const total = Object.values(items).reduce((a, b) => a + b, 0);
    const bs = M(0.95);
    roundRect(X(st.bin[0]) - bs / 2, Y(st.bin[1]) - bs / 2, bs, bs, M(0.14));
    ctx.fillStyle = total ? '#EAF3DE' : '#EDEAE1';
    ctx.fill();
    ctx.strokeStyle = total ? '#97C459' : '#D5D0C2';
    ctx.lineWidth = Math.max(1, M(0.06));
    ctx.stroke();

    if (total) {
      const cap = s.bin_capacity || 6;
      const fs2 = Math.max(7, M(0.32));
      ctx.font = `500 ${fs2}px ui-monospace,Consolas,monospace`;
      ctx.fillStyle = total >= cap ? '#0F6E56' : '#3B6D11';
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.fillText(`${total}/${cap}`, X(st.bin[0]), Y(st.bin[1]));
    }
  }
}

function drawPath(e, color) {
  if (!e.path || !e.path.length) return;
  ctx.beginPath();
  ctx.moveTo(X(e.x), Y(e.y));
  for (const p of e.path) ctx.lineTo(X(p[0]), Y(p[1]));
  ctx.setLineDash([M(0.28), M(0.26)]);
  ctx.strokeStyle = color;
  ctx.lineWidth = Math.max(1, M(0.055));
  ctx.stroke();
  ctx.setLineDash([]);
}

function drawShuttle(s) {
  const body = M(1.62), wide = M(1.04);
  ctx.save();
  ctx.translate(X(s.x), Y(s.y));

  // 影子
  ctx.fillStyle = 'rgba(60,55,45,.09)';
  ctx.beginPath();
  ctx.ellipse(0, M(0.08), body * 0.5, wide * 0.48, 0, 0, Math.PI * 2);
  ctx.fill();

  ctx.rotate(s.heading);

  // 轮子
  ctx.fillStyle = '#3A382F';
  for (const sy of [-1, 1]) {
    roundRect(-body * 0.34, sy * wide * 0.45 - M(0.08), body * 0.62, M(0.16), M(0.05));
    ctx.fill();
  }

  // 车体
  roundRect(-body / 2, -wide / 2, body, wide, M(0.22));
  ctx.fillStyle = '#185FA5';
  ctx.fill();
  ctx.strokeStyle = '#0C447C';
  ctx.lineWidth = Math.max(1, M(0.04));
  ctx.stroke();

  // 前灯
  ctx.fillStyle = '#B5D4F4';
  roundRect(body * 0.26, -wide * 0.22, body * 0.16, wide * 0.44, M(0.06));
  ctx.fill();

  // 载货
  if (s.load) {
    const sku = Object.keys(s.load)[0];
    const c = (window.__colors || {})[sku] || '#D85A30';
    const cs = M(0.62);
    roundRect(-cs * 0.9, -cs / 2, cs, cs, M(0.08));
    ctx.fillStyle = c;
    ctx.fill();
    ctx.strokeStyle = 'rgba(255,255,255,.75)';
    ctx.lineWidth = Math.max(1, M(0.035));
    ctx.stroke();
  }
  ctx.restore();

  label(s.id, X(s.x), Y(s.y) - M(0.78), '#185FA5');
}

function drawArm(a) {
  const L1 = M(1.68), L2 = M(1.14);
  ctx.save();
  ctx.translate(X(a.x), Y(a.y));

  ctx.fillStyle = 'rgba(60,55,45,.08)';
  ctx.beginPath();
  ctx.arc(0, M(0.08), M(0.52), 0, Math.PI * 2);
  ctx.fill();

  ctx.rotate(a.angle);
  ctx.lineCap = 'round';

  // 大臂
  ctx.strokeStyle = '#4A4841';
  ctx.lineWidth = Math.max(3, M(0.2));
  ctx.beginPath();
  ctx.moveTo(0, 0);
  ctx.lineTo(L1, 0);
  ctx.stroke();

  // 肘关节
  ctx.beginPath();
  ctx.arc(L1, 0, Math.max(2.5, M(0.11)), 0, Math.PI * 2);
  ctx.fillStyle = '#8A8577';
  ctx.fill();

  ctx.translate(L1, 0);
  ctx.rotate(0.62);

  // 小臂
  ctx.strokeStyle = '#5A574F';
  ctx.lineWidth = Math.max(2.5, M(0.16));
  ctx.beginPath();
  ctx.moveTo(0, 0);
  ctx.lineTo(L2, 0);
  ctx.stroke();

  // 夹爪
  ctx.translate(L2, 0);
  ctx.strokeStyle = a.phase === 'picking' ? '#D85A30' : '#8A8577';
  ctx.lineWidth = Math.max(2, M(0.1));
  for (const sy of [-1, 1]) {
    ctx.beginPath();
    ctx.moveTo(0, 0);
    ctx.lineTo(M(0.24), sy * M(0.18));
    ctx.stroke();
  }
  ctx.restore();

  // 基座
  ctx.beginPath();
  ctx.arc(X(a.x), Y(a.y), M(0.44), 0, Math.PI * 2);
  ctx.fillStyle = '#B3AC9B';
  ctx.fill();
  ctx.strokeStyle = '#8A8577';
  ctx.lineWidth = Math.max(1, M(0.05));
  ctx.stroke();
  ctx.beginPath();
  ctx.arc(X(a.x), Y(a.y), M(0.18), 0, Math.PI * 2);
  ctx.fillStyle = '#4A4841';
  ctx.fill();

  label(a.id, X(a.x), Y(a.y) - M(0.96), '#5A574F');
}

function drawHumanoid(h) {
  const moving = h.state === 'moving';
  const sw = moving ? Math.sin(h.walked * 3.4) : 0;
  ctx.save();
  ctx.translate(X(h.x), Y(h.y));
  ctx.scale(1.5, 1.5);

  ctx.fillStyle = 'rgba(60,55,45,.09)';
  ctx.beginPath();
  ctx.ellipse(0, M(0.1), M(0.36), M(0.3), 0, 0, Math.PI * 2);
  ctx.fill();

  ctx.rotate(h.heading + Math.PI / 2);

  // 腿
  ctx.strokeStyle = '#0B5A46';
  ctx.lineWidth = Math.max(1.5, M(0.11));
  ctx.lineCap = 'round';
  for (const sx of [-1, 1]) {
    ctx.beginPath();
    ctx.moveTo(sx * M(0.13), M(0.05));
    ctx.lineTo(sx * M(0.13), M(0.34) + sw * sx * M(0.12));
    ctx.stroke();
  }

  // 手臂
  for (const sx of [-1, 1]) {
    ctx.beginPath();
    ctx.moveTo(sx * M(0.24), -M(0.02));
    ctx.lineTo(sx * M(0.3), M(0.26) - sw * sx * M(0.1));
    ctx.stroke();
  }

  // 躯干
  ctx.beginPath();
  ctx.ellipse(0, 0, M(0.25), M(0.29), 0, 0, Math.PI * 2);
  ctx.fillStyle = '#0F6E56';
  ctx.fill();

  // 头
  ctx.beginPath();
  ctx.arc(0, -M(0.13), M(0.17), 0, Math.PI * 2);
  ctx.fillStyle = '#E1F5EE';
  ctx.fill();
  ctx.strokeStyle = '#0B5A46';
  ctx.lineWidth = Math.max(1, M(0.05));
  ctx.stroke();
  ctx.restore();

  // 手上有箱子
  if (h.carrying) {
    const total = Object.values(h.carrying).reduce((a, b) => a + b, 0);
    const bs = M(0.62);
    roundRect(X(h.x) + M(0.34), Y(h.y) - bs / 2, bs, bs, M(0.1));
    ctx.fillStyle = '#EAF3DE';
    ctx.fill();
    ctx.strokeStyle = '#97C459';
    ctx.lineWidth = Math.max(1, M(0.05));
    ctx.stroke();
    const fs = Math.max(7, M(0.32));
    ctx.font = `500 ${fs}px ui-monospace,Consolas,monospace`;
    ctx.fillStyle = '#3B6D11';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    ctx.fillText(String(total), X(h.x) + M(0.34) + bs / 2, Y(h.y));
  }

  label(h.id, X(h.x), Y(h.y) - M(0.72), '#0F6E56');
}

function label(text, x, y, color) {
  const fs = Math.max(8.5, M(0.36));
  ctx.font = `${fs}px ui-monospace,Consolas,monospace`;
  ctx.textAlign = 'center';
  ctx.textBaseline = 'bottom';
  ctx.lineWidth = 3;
  ctx.strokeStyle = 'rgba(251,250,247,.92)';
  ctx.strokeText(text, x, y);
  ctx.fillStyle = color;
  ctx.fillText(text, x, y);
}

/* ---------------------------------------------------------------- 帧循环 */

function blend(now) {
  if (!snapB) return null;
  const span = Math.max(1, tB - tA);
  const t = snapA ? clamp((now - tA) / span, 0, 1) : 1;
  const pick = (arr, id) => {
    if (!snapA) return null;
    return (snapA.shuttles || []).concat(snapA.humanoids || []).find(e => e.id === id) || null;
  };
  return {
    shuttles: snapB.shuttles.map(e => {
      const p = pick(0, e.id) || e;
      return { ...e, x: lerp(p.x, e.x, t), y: lerp(p.y, e.y, t), heading: lerpAng(p.heading, e.heading, t) };
    }),
    humanoids: snapB.humanoids.map(e => {
      const p = pick(0, e.id) || e;
      return { ...e, x: lerp(p.x, e.x, t), y: lerp(p.y, e.y, t), heading: lerpAng(p.heading, e.heading, t) };
    }),
  };
}

function frame(now) {
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  drawFloor();
  if (snapB) {
    window.__colors = snapB.colors || {};
    drawDock(snapB.dock);
    drawRacks(snapB);
    drawStations(snapB);

    const b = blend(now);
    for (const e of b.shuttles) drawPath(e, 'rgba(24,95,165,.30)');
    for (const e of b.humanoids) drawPath(e, 'rgba(15,110,86,.28)');

    for (const a of snapB.arms) drawArm(a);
    for (const e of b.shuttles) drawShuttle(e);
    for (const e of b.humanoids) drawHumanoid(e);
  }
  requestAnimationFrame(frame);
}

/* ---------------------------------------------------------------- 面板 */

const PHASE = {
  idle: '待命', to_rack: '前往货架', loading: '装载货箱', to_station: '送往工位', unloading: '卸载货箱',
  to_bin: '去取订单箱', pick_bin: '取订单箱', to_dock: '送往出库口', deliver: '交接出库', return: '返回待命',
  to_stand: '前往工位待命', stand: '工位待命',
  picking: '拣选中',
};

function el(tag, cls, html) {
  const d = document.createElement(tag);
  if (cls) d.className = cls;
  if (html !== undefined) d.innerHTML = html;
  return d;
}

function renderPanel(s) {
  // ---- 订单（两个工位可并行，所以可能同时有两单）
  const tag = document.getElementById('orderTag');
  const body = document.getElementById('orderBody');
  const colors = s.colors || {};
  const active = (s.orders || []).filter(o => o.status === 'running');
  const recent = (s.history || []).slice(-1);
  const shown = active.length ? active : recent;

  tag.textContent = active.length ? `${active.length} 单执行中` : (s.queued ? `排队 ${s.queued}` : '空闲');
  tag.className = 'tag' + (active.length ? '' : ' ghost');

  if (!shown.length) {
    body.innerHTML = s.queued
      ? `<p class="empty">${s.queued} 条命令在排队，等工位腾空……</p>`
      : '<p class="empty">等待命令……</p>';
  } else {
    body.innerHTML = shown.map(o => {
      const st = (s.stations || []).find(x => x.id === o.station) || {};
      let need = 0;
      for (const k in o.req) need += o.req[k];
      const shipped = o.shipped || {};
      let got = 0;
      for (const k in shipped) got += shipped[k];
      for (const k in o.req) got += (st.bin_items && st.bin_items[k]) || 0;
      for (const h of (s.humanoids || [])) {
        if (h.carrying && h.job_station === o.station) {
          for (const k in h.carrying) got += h.carrying[k] || 0;
        }
      }
      const done = o.status === 'done';
      const partial = o.status === 'partial';
      const closed = done || partial || o.status === 'failed';
      if (done) got = need;
      const picked = Math.min(need, got);
      const pct = need ? Math.min(100, (picked / need) * 100) : 0;
      const chips = Object.keys(o.req).map(k =>
        `<span class="req" style="background:${colors[k] || '#888'}">SKU-${k} ×${o.req[k]}</span>`
      ).join('');
      const tagTxt = done ? '已完成' : partial ? '部分交付' : o.status === 'failed' ? '异常' : '执行中';
      const tagCls = done ? ' done' : partial ? ' partial' : '';
      const prio = o.priority === 'urgent' ? '<span class="prio">优先</span>'
        : o.priority === 'low' ? '<span class="prio low">低</span>' : '';
      const binTotal = Object.values(st.bin_items || {}).reduce((a, b) => a + b, 0);
      const cap = s.bin_capacity || 6;
      const trips = o.trips_total || Math.ceil(need / cap);
      return `
        <div class="ord${closed ? ' dim' : ''}">
          <div class="ordhd">
            <span class="oid">${o.id}</span>
            <span class="sta">${o.station || ''}</span>
            ${prio}
            <span class="tag${tagCls}">${tagTxt}</span>
          </div>
          <p class="cmd">${o.text}</p>
          <div class="reqs">${chips}</div>
          <div class="bar"><i style="width:${pct}%"></i></div>
          <div class="meta"><span>${picked}/${need} 件</span><span>${(o.elapsed || 0).toFixed(1)} s</span></div>
          <div class="meta sub"><span>待派 ${o.pending || 0} 趟 · 共 ${trips} 趟</span><span>箱 ${binTotal}/${cap}</span></div>
          ${o.reason ? `<div class="meta sub"><span>${o.reason}</span></div>` : ''}
        </div>`;
    }).join('');
  }

  // ---- 要素
  const fleet = document.getElementById('fleet');
  const rows = [];
  for (const sh of s.shuttles) rows.push(['AGV', sh.id, sh.state, PHASE[sh.phase] || sh.phase]);
  for (const a of s.arms) rows.push(['ARM', a.id, a.phase === 'picking' ? 'working' : 'idle', a.phase === 'picking' ? '拣选中' : '待命']);
  for (const h of s.humanoids) rows.push(['HR', h.id, h.state, PHASE[h.phase] || h.phase]);

  fleet.innerHTML = rows.map(([kind, id, state, txt]) =>
    `<div class="fi"><i class="led ${state}"></i><span class="nm">${id}</span><span class="st">${txt}</span></div>`
  ).join('');

  const working = rows.filter(r => r[2] !== 'idle').length;
  const pending = s.pending_tasks || 0;
  document.getElementById('fleetStat').textContent =
    `${working}/${rows.length} 在作业${pending ? ` · 待派 ${pending} 趟` : ''}`;
  document.getElementById('sub').textContent =
    `AGV ×${s.shuttles.length} · 机械臂 ×${s.arms.length} · 人形机器人 ×${s.humanoids.length}`
    + (s.stats && s.stats.done ? ` · 已完成 ${s.stats.done} 单` : '');
  document.getElementById('llmTag').textContent = s.llm || '规则解析';

  // ---- 决策内核
  renderAgent(s);

  // ---- 日志
  const logEl = document.getElementById('log');
  const logs = s.log || [];
  const key = logs.length + '|' + (logs.length ? logs[logs.length - 1].text : '');
  if (key !== lastLogKey) {
    lastLogKey = key;
    logEl.innerHTML = logs.slice(-24).map(l =>
      `<div class="li k-${l.kind}"><time>${l.t.toFixed(1)}</time><b>${l.text}</b></div>`
    ).join('');
    logEl.scrollTop = logEl.scrollHeight;
  }

  // ---- 时钟
  const t = s.time || 0;
  document.getElementById('clock').textContent =
    `T+${String(Math.floor(t / 60)).padStart(2, '0')}:${(t % 60).toFixed(1).padStart(4, '0')}`;
}

/* ---------------------------------------------------------------- 决策内核 */

function renderAgent(s) {
  const ag = s.agent;
  const statsEl = document.getElementById('agentStats');
  const modelEl = document.getElementById('agentModel');
  const reasonEl = document.getElementById('agentReason');

  if (!ag) {
    modelEl.textContent = '规则模式';
    statsEl.innerHTML = ['决策', '模型', '记忆', '修复'].map((k, i) =>
      `<div><b>${['规则', '—', '—', s.stats.repaired || 0][i]}</b><span>${k}</span></div>`).join('');
    reasonEl.textContent = '';
    return;
  }

  const llm = (ag.llm && ag.llm.stats) || {};
  const mem = ag.memory || {};
  const adv = (ag.advisor && ag.advisor.stats) || {};
  const tok = llm.total_tokens || 0;
  modelEl.textContent = ag.enabled ? ag.model : '规则模式';

  const cells = [
    [ag.decision_count || 0, '模型决策'],
    [tok >= 1000 ? (tok / 1000).toFixed(1) + 'k' : tok, 'token'],
    [(llm.calls || 0), adv.invalid ? `${llm.calls}（弃 ${adv.invalid}）` : '模型调用'],
    [mem.m2_episodes || 0, '情景记忆'],
  ];
  statsEl.innerHTML = cells.map(([v, k]) => `<div><b>${v}</b><span>${k}</span></div>`).join('');

  const last = (ag.decisions || []).slice(-1)[0];
  if (!last) {
    reasonEl.textContent = '';
  } else if (last.kind === 'parse') {
    reasonEl.textContent = `解析 ${Object.entries(last.req).map(([k, v]) => k + '×' + v).join('、')}｜优先级 ${last.priority}`;
  } else if (last.kind === 'rank') {
    const w = Object.entries(last.weights).map(([k, v]) => `${k}→${v.toFixed(2)}`).join(' ');
    reasonEl.textContent = `派工权重 ${w}｜${last.reason || ''}`;
  } else {
    reasonEl.textContent = `${last.order} 归因 ${last.cause} → ${last.action}（${(last.confidence * 100).toFixed(0)}%）｜${last.reason || ''}`;
  }
}

/* ---------------------------------------------------------------- 通信 */

async function poll() {
  try {
    const s = await fetch('/api/state').then(r => r.json());
    snapA = snapB; tA = tB;
    snapB = s; tB = performance.now();
    renderPanel(s);
    document.getElementById('err').style.display = 'none';
  } catch (e) {
    const err = document.getElementById('err');
    err.textContent = '与服务端断开，正在重试……';
    err.style.display = 'block';
  }
}

async function sendCommand(text) {
  if (!text.trim()) return;
  snapA = null;
  await fetch('/api/command', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ text }),
  });
  document.getElementById('cmd').value = '';
  poll();
}

function boot() {
  resize();
  new ResizeObserver(resize).observe(canvas.parentElement);

  const PRESETS = [
    '取 2 件 SKU-A 和 1 件 SKU-B 送到出库口',
    '取 5 件 SKU-A、5 件 SKU-B、4 件 SKU-C、3 件 SKU-D、3 件 SKU-E 送到出库口',
    '取 4 件 SKU-A、3 件 SKU-B、4 件 SKU-C、2 件 SKU-D 送到出库口',
  ];
  const presetEl = document.getElementById('presets');
  const LABELS = ['简单单', '复杂单（8 个货架）', '中等单'];
  PRESETS.forEach((p, i) => {
    const b = el('button', '', LABELS[i] || `示例 ${i + 1}`);
    b.onclick = () => sendCommand(p);
    b.title = p;
    presetEl.appendChild(b);
  });

  document.getElementById('send').onclick = () => sendCommand(document.getElementById('cmd').value);
  document.getElementById('cmd').addEventListener('keydown', e => {
    if (e.key === 'Enter') sendCommand(e.target.value);
  });

  let paused = false;
  document.getElementById('pause').onclick = async () => {
    paused = !paused;
    document.getElementById('pause').textContent = paused ? '继续' : '暂停';
    await fetch('/api/control', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ paused }),
    });
  };

  document.querySelectorAll('.spd').forEach(btn => {
    btn.onclick = async () => {
      document.querySelectorAll('.spd').forEach(b => b.classList.remove('on'));
      btn.classList.add('on');
      await fetch('/api/control', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ speed: Number(btn.dataset.speed) }),
      });
    };
  });

  requestAnimationFrame(frame);
  poll();
  setInterval(poll, 60);

  if (location.search.includes('auto')) {
    setTimeout(() => sendCommand(PRESETS[0]), 700);
  }
}

window.addEventListener('error', e => {
  const err = document.getElementById('err');
  err.textContent = '前端异常：' + e.message;
  err.style.display = 'block';
});

boot();
