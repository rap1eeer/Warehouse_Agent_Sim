const $ = id => document.getElementById(id);
let lastSignature = '';
function detail(parent, key, title, value) {
  const d = document.createElement('details'); d.dataset.key = key;
  const s = document.createElement('summary'); s.textContent = title;
  const p = document.createElement('pre'); p.textContent = JSON.stringify(value, null, 2);
  d.append(s, p); parent.append(d);
}
function render(data) {
  $('identity').textContent = `运行 ${data.run_id} | 配置 ${data.scope_id}\n数据库 ${data.db_path}`;
  $('shortCount').textContent = data.summary.short_orders;
  $('longCount').textContent = data.summary.long_episodes;
  $('ultraCount').textContent = `${data.summary.validated} 已验证 / ${data.summary.candidate} 候选`;
  // 保留已展开的节点，轮询不会把用户正在看的JSON折叠。
  const open = new Set([...document.querySelectorAll('details[open]')].map(d => d.dataset.key));
  const scroll = new Map([...document.querySelectorAll('details')].map(d => [d.dataset.key,d.querySelector('pre').scrollTop]));
  ['shortData','longData','ultraData','contexts','flow'].forEach(id => $(id).replaceChildren());
  data.short_term.orders.forEach(o => detail($('shortData'), 'order'+o.id, `${o.id} · 缺口 ${JSON.stringify(o.remaining)}`, o));
  detail($('shortData'), 'frames', '最近两帧关键观察', data.short_term.observations);
  detail($('longData'), 'knowledge', '当前配置的稳定事实（含版本）', data.long_term.knowledge);
  data.long_term.episodes.forEach(e => detail($('longData'), e.episode_id, `${e.order_id} · ${e.status} · ${e.elapsed_sim_s}s · ${e.run_id.slice(0,8)}`, e));
  data.ultra_long_term.forEach(s => detail($('ultraData'), s.strategy_id, `${s.status} · v${s.version} · ${s.support_count}笔证据`, s));
  if (!data.ultra_long_term.length) $('ultraData').textContent = '暂无经验。需要多个成功订单作为证据。';
  data.contexts.slice().reverse().forEach(c => detail($('contexts'), c.context_id,
    `${c.kind} · ${c.delivery} · 历史${c.episode_ids.length} / 经验${c.strategy_ids.length}`, c));
  data.flow.slice().reverse().forEach(e => {
    const p = document.createElement('div'); p.className = 'event';
    p.textContent = `${e.time}s · ${e.kind}：${e.text}`; $('flow').append(p);
  });
  document.querySelectorAll('details').forEach(d => {
    d.open = open.has(d.dataset.key);
    d.querySelector('pre').scrollTop = scroll.get(d.dataset.key) || 0;
  });
}
async function poll() {
  try {
    const data = await fetch('/api/memory').then(r => r.json());
    const signature = JSON.stringify(data);
    if (signature !== lastSignature) { render(data); lastSignature = signature; }
    $('status').textContent = data.history_enabled ? '已连接 · 历史与经验检索已开启' : '已连接 · 消融模式，历史不落磁盘且不参与模型上下文';
    $('status').className = '';
  } catch (e) { $('status').textContent = '连接失败：'+e.message; $('status').className='error'; }
}
async function action(path, body) {
  try {
    const result = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).then(r=>r.json());
    if (result.ok === false) throw new Error(result.error);
    await poll();
  } catch(e) { alert(e.message); }
}
$('submit').onclick = () => action('/api/command', {text:$('command').value});
$('reset').onclick = () => action('/api/reset', {});
$('warp').onclick = async () => { await fetch('/api/warp?seconds=30'); await poll(); };
poll(); setInterval(poll, 1000);
// 仿真每次推进最多0.3s；状态轮询须更频繁，否则单独打开观察台会变慢。
setInterval(() => fetch('/api/state').then(r=>r.json()).catch(()=>{}), 150);
