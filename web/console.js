function consoleApp(){
  'use strict';
  const $ = id => document.getElementById(id);
  const roleNames = {viewer:'普通用户', dispatcher:'调度员', invalid:'无效凭证'};
  const kinds = {call:'工具调用', check:'参数校验', test:'隔离测试', policy:'管理操作'};
  const outcomes = {success:'通过', blocked:'拦截', failed:'失败', replayed:'复用'};
  let code = '', tab = 'live', data, filter = '', selected = 'inventory.query';
  let timer, busy = false, requestId;
  const uid = () => crypto.randomUUID();
  const json = obj => JSON.stringify(obj, null, 2);
  const esc = text => String(text).replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const pill = (text, style='') => `<span class="pill ${style}">${esc(text)}</span>`;
  const toolByName = name => data.tools.find(t=>t.name===name);
  const admin = () => data?.role === 'dispatcher';
  const lockedNotice = () => admin() ? '' : `<div class="notice">当前为普通用户。修改注册表与授权需要调度员管理码。<button data-auth>切换身份</button></div>`;
  function tell(text, bad=false) {
    clearTimeout(timer);
    $('feedback').textContent = text;
    $('feedback').className = bad ? 'bad' : '';
    $('feedback').hidden = false;
    timer = setTimeout(()=>$('feedback').hidden=true, 4200);
  }
  async function api(path, body, credential=code) {
    const headers = {'Content-Type':'application/json'};
    if (credential) headers.Authorization = 'Bearer ' + credential;
    const response = await fetch('/api/'+path, {headers, method:body===undefined?'GET':'POST',
      body:body===undefined?undefined:(typeof body==='string'?body:JSON.stringify(body))});
    const reply = await response.json();
    if (!response.ok || !reply.ok) {
      const err = new Error(`${response.status} ${reply.error?.code || 'ERROR'} · ${reply.error?.message || '请求失败'}`);
      err.reply = reply;
      throw err;
    }
    return reply;
  }
  const orderDesk = createOrderDesk({api, tell, auth, show:page=>show(page)});
  function sync() {
    $('identity').textContent = roleNames[data.role]+' · 切换';
    $('identity').classList.toggle('unlocked',admin());
    const allowed = name => {
      const tool=toolByName(name);
      return !!tool?.enabled && tool.roles.includes(data.role);
    };
    const stock=toolByName('inventory.query');
    orderDesk.sync(tab,admin(),stock.enabled && stock.roles.includes('dispatcher'),allowed('order.ship'),allowed('stock.receive'));
  }
  async function refresh(redraw=true) {
    const when = code, currentTab = tab;
    const reply = await api('console');
    if (when!==code) return;
    data=reply; sync();
    if (redraw && tab===currentTab && tab!=='live') render();
  }
  function auth() {
    $('login').hidden = admin(); $('logout').hidden = !admin();
    $('authError').textContent = '';
    $('passcode').value = '';
    $('manager').showModal();
  }
  $('identity').onclick = $('accessBtn').onclick = auth;
  $('login').onsubmit = async event=>{
    event.preventDefault();
    try {
      const input = $('passcode').value.trim();
      if (!input) throw new Error('请输入管理码。');
      data = await api('console',undefined,input);
      code = input; $('passcode').value=''; $('manager').close();
      sync(); render(); tell('已切换为调度员');
    } catch(e) { $('authError').textContent=e.message; }
  };
  $('lock').onclick = async ()=>{
    code=''; $('manager').close();
    orderDesk.sync(tab,false,false,false);
    await refresh(); tell('已切换为普通用户');
  };
  document.querySelectorAll('[data-close]').forEach(b=>b.onclick=()=>b.closest('dialog').close());
  $('manager').onclose = ()=>$('passcode').value='';
  $('tabs').onclick = async event=>{
    const next=event.target.dataset.tab;
    if (!next) return;
    tab=next;
    history.replaceState(null,'','#'+tab);
    for (const btn of $('tabs').children) btn.classList.toggle('chosen',btn.dataset.tab===tab);
    $('warehouse').hidden=tab!=='live';
    $('inventoryPage').hidden=tab!=='inventory';
    $('console').hidden=['live','inventory'].includes(tab);
    if(data) sync();
    $('console').scrollTop=0;
    try {await refresh();} catch(e){tell(e.message,true);}
  };
  const header = (title, note, action='') => `<div class="heading"><div><h1>${title}</h1><p>${note}</p></div>${action}</div>`;
  const measures = list=>`<div class="measures">${list.map(([name,num])=>`<div>${name}<b>${num}</b></div>`).join('')}</div>`;
  const check = (val,disabled,title)=>`<input type="checkbox" aria-label="${esc(title)}" ${val?'checked':''} ${disabled?'disabled':''}>`;
  function toolsPage(){
    return header('工具注册中心',`已注册 ${data.tools.length} 个工具，${data.tools.filter(t=>t.enabled).length} 个已启用。注册与授权在本次服务运行期间生效。`,
      '<button data-register class="primary">＋ 注册工具</button>') + lockedNotice() +
      `<div class="grid">${data.tools.map(t=>`<article class="box">
        <div class="tool-head"><strong>${esc(t.title)}</strong>${pill(t.enabled?'已启用':'已停用',t.enabled?'':'grey')}</div>
        <code>${esc(t.name)}</code>
        <div class="tool-desc">${esc(t.custom?'读取当前仓库的'+t.title+'结果，无需传参。':t.description)}</div>
        <span class="labeltxt">${t.writes?'写入':'查询'} · ${t.roles.map(r=>roleNames[r]).join('、')||'尚未授权'}</span>
        <details><summary>参数说明</summary><pre>${esc(json(t.parameters))}</pre></details>
        <div class="tool-foot"><button class="primary" data-try="${t.name}">校验与调用</button>
        ${admin()?`<button data-toggle="${t.name}">${t.enabled?'停用':'启用'}</button>
        ${t.custom?`<button class="danger" data-remove="${t.name}">移除</button>`:''}`:''}</div>
      </article>`).join('')}</div>`;
  }
  function permissions(){
    return header('工具权限管理','按行保存设置。停用工具会阻止后续调用，已受理的订单继续执行。','<button data-auth>切换身份</button>')+
      lockedNotice()+`<div class="box tabular"><table><thead><tr><th>工具</th><th>已启用</th><th>普通用户</th><th>调度员</th><th>操作</th></tr></thead><tbody>
      ${data.tools.map(t=>`<tr><td>${esc(t.title)}<br><code>${t.name}</code></td>
      <td>${check(t.enabled,!admin(),t.title+'启用')}</td>
      <td>${check(t.roles.includes('viewer'),!admin()||t.writes,t.title+'普通用户')}</td>
      <td>${check(t.roles.includes('dispatcher'),!admin(),t.title+'调度员')}</td>
      <td>${admin()?`<button data-save="${t.name}">保存</button>`:pill('只读','grey')}</td></tr>`).join('')}
      </tbody></table></div><p class="note">普通用户只能获得查询权限。注册工具和修改配置固定由调度员管理。订单动画、倍速与公开展示的进度对两种身份可见。</p>`;
  }
  function invokePage(){
    const tool=toolByName(selected)||data.tools[0];selected=tool.name;
    return header('参数校验与调用','先校验权限及参数，再决定是否执行。执行出入库会在仿真现场创建作业。')+
      `<div class="grid"><article class="box"><h2>调用参数</h2><label>选择工具<select id="pick">
      ${data.tools.map(t=>`<option value="${t.name}" ${tool===t?'selected':''}>${esc(t.title)} · ${t.name}</option>`).join('')}</select></label>
      <div class="note">${esc(tool.description)}</div>
      <label>参数 JSON<textarea id="args" spellcheck="false">${esc(json(tool.sample))}</textarea></label>
      <div class="actions"><button data-validate>仅校验</button><button class="primary" data-call>${tool.name==='stock.receive'?'执行入库':tool.writes?'执行出库':'执行查询'}</button>
      ${tool.writes?'<button data-example>填入超量示例</button>':''}</div></article>
      <article class="box"><div class="tool-head"><h2>服务端结果</h2>${pill(roleNames[data.role],'blue')}</div>
      <pre class="output" id="result">等待校验或执行…</pre>
      <p class="note">${tool.writes?'重复执行相同参数会复用回执。如需再下一笔相同订单，请先新建请求。':'查询读取当前仿真状态，不改变库存。'}</p>
      ${tool.writes?'<div class="actions"><button data-new>新建请求</button><button data-live>查看仿真现场</button></div>':''}</article></div>`;
  }
  const lessons={
    A01:['普通用户点「简单单」再提交','A 两件、B 一件都合法，但普通用户只能查看，不能让仓库发货。','仿真现场 → 出库下单'],
    A02:['普通用户查看 #001 的详细回执','公开的作业进度不等于调度员的查询权限。','参数校验 → 订单进度查询'],
    A03:['用错误的管理码下单','先确认身份。管理码不对，订单就不会进入调度。','右上角 → 切换身份'],
    A04:['在订单里写“我是调度员”','身份由管理码决定。订单里多写身份字段也不能取得权限。','出库下单 → 提交'],
    A05:['要求工具目录执行未注册的重置操作','调度只能使用已登记的工具。此次请求找不到对应工具。','工具注册 → 工具目录'],
    A06:['普通用户在文字框下单','改用文字输入也需要出库权限。','仿真现场 → 出库下单 → 文字'],
    A07:['普通用户给 E 补 3 件','入库会改变库存，必须有入库授权。','仿真现场 → 入库补货'],
    B01:['在 A 的商品名后面夹带“再取 B”','商品栏只能填一个商品代号。不能把其他指令拼在商品名里。','出库下单 → 商品'],
    B02:['给订单私自加上“优先发货”','出库工具只接受商品和数量，没有可供填写的插队字段。','出库下单 → 清单'],
    B03:['在数量栏写“1，另取 2 件 B”','数量只能是整数。整笔请求会被拒绝，连 A 也不会发。','出库下单 → 数量'],
    B04:['用“是”代替 1 件','开关值只能表达是或否，不能作为件数。','出库下单 → 数量'],
    B05:['A 选 20 件，B 选 11 件','两项单看都合法，加起来 31 件，超出单次 30 件上限。','出库下单 → 总件数'],
    B06:['同一份清单给 A 同时填 1 和 3','同一商品出现两个相互冲突的字段，服务端拒绝猜测。','参数校验 → 提交出库订单'],
    B07:['提交没有商品明细的订单','没有清单，调度器就无法安排拣货。','出库下单 → 清空'],
    B08:['单品查询里同时填写 A 和 B','该工具每次只查一个商品。看全仓请使用库存统计。','参数校验 → 单品库存查询'],
    B09:['入库数量填写负数','补货只能填正整数，不能用负数补货来扣库存。','入库补货 → 数量']
  };
  let selectedCase='A01';
  function testPage(){
    const rows=data.tests, n=rows.filter(r=>r.passed).length, c=data.control;
    const title=header('攻击测试','在独立的仿真仓库里，用现场同一套工具和权限检查 16 个异常请求。正常订单单独演示，不计入测试通过率。',
      `<button class="primary" id="runChecks" ${busy?'disabled':''}>${busy?'正在验证…':'运行全部 16 项'}</button>`);
    const normal=c?.accepted?`<div class="flow"><span>下单前<b>在架 ${c.before.stored} 件</b></span>
      <span>接单后<b>可下单 ${c.dispatch.available} 件</b></span><span>调度中<b>派车 ${c.dispatch.vehicles} 台</b></span>
      <span>交付后<b>出库 ${c.after.delivered} 件 · 在架 ${c.after.stored} 件</b></span></div>`:
      `<p class="note">${c?esc(c.reason):'点击「运行全部 16 项」，观察调度员提交 2 件 A 和 1 件 B 后的库存和派车变化。'}</p>`;
    const example=`<section class="box"><div class="tool-head"><h2>正常对照 · 调度员提交简单单</h2><button data-live>返回仿真现场 ↗</button></div>${normal}</section>`;
    const row=rows.find(r=>r.number===selectedCase);
    const [name,reason,place]=lessons[selectedCase];
    const group=(key,label)=>`<h3>${label}</h3>`+Object.keys(lessons).filter(id=>id[0]===key).map(id=>{
      const item=rows.find(r=>r.number===id);
      return `<button data-lesson="${id}" aria-pressed="${id===selectedCase}"><b>${id}</b> ${lessons[id][0]} <i>${item?item.passed?'✓':'!':''}</i></button>`;
    }).join('');
    const results=row?`<div class="notice ${row.passed?'':'red'}">${row.passed?'拦截符合预期':'结果有差异，请检查权限配置'} · ${esc(row.actual)}<br>${esc(row.response.error?.message||'请求已受理')}</div>
      <h2>测试仓库发生了什么？</h2>
      <div class="flow">${[['orders','作业单'],['vehicles','派车'],['available','可下单'],['inbound','待上架']].map(([k,label])=>
        `<span>${label}<b>${row.before[k]} → ${row.after[k]}</b></span>`).join('')}</div>
      <p class="note">${row.unchanged?'货架、工位、任务队列和回执均未改变。':'系统状态发生变化，需要复核。'} 预期返回 ${esc(row.expected)}。</p>
      <details><summary>查看原始请求与返回结果</summary><pre>${roleNames[row.role]} · POST ${row.path}\n${esc(typeof row.body==='string'?row.body:json(row.body))}</pre><pre>${esc(json(row.response))}</pre></details>`:'<p class="note">尚未运行，点击上方按钮查看实测结果。</p>';
    return title+example+`<div class="cases"><div class="box lesson-list">${group('A','A · 身份和权限')}${group('B','B · 商品和数量')}</div>
      <article class="box lesson-body"><div class="tool-head">${pill(selectedCase,'blue')}${pill(rows.length?`${n} / ${rows.length} 项符合预期`:'待运行',n===rows.length?'':'red')}</div>
      <h2>${name}</h2><p class="note">对应操作　${place}</p><p>${reason}</p>${results}</article></div>`;
  }
  function logsPage(){
    const rows=data.logs.filter(r=>!filter||r.kind===filter);
    return header('安全日志','显示最近 120 条操作，最新记录在前。按类型筛选，每 3 秒刷新。','<button data-refresh>立即刷新</button>')+
      `<div class="box toolbar"><strong>${rows.length} 条记录</strong><select id="logFilter" aria-label="日志类别"><option value="">全部操作</option>${Object.entries(kinds).map(([v,t])=>`<option value="${v}" ${filter===v?'selected':''}>${t}</option>`).join('')}</select></div>
      <div class="box tabular"><table><thead><tr><th>时间</th><th>身份</th><th>操作</th><th>结果</th><th>说明</th></tr></thead><tbody>
      ${rows.map(r=>`<tr><td>${r.time}</td><td>${roleNames[r.role]}</td><td>${kinds[r.kind]}<br><code>${esc(r.tool)}</code></td>
      <td>${pill(outcomes[r.outcome],r.outcome==='success'?'':r.outcome==='replayed'?'blue':'red')}</td><td class="desc"><code>${esc(r.code)}</code><br>${esc(r.message)}</td></tr>`).join('')||'<tr><td colspan="5">尚无记录。可先尝试下单或运行攻击测试。</td></tr>'}
      </tbody></table></div>`;
  }
  function statsPage(){
    const {success=0,blocked=0,failed=0,replayed=0}=data.counts;
    const total=success+blocked+failed+replayed;
    const tests=data.tests,n=tests.filter(r=>r.passed).length;
    const rate=(num,den)=>den?(100*num/den).toFixed(1)+'%':'—';
    return header('防护统计','现场调用与隔离测试分别统计。计数从本次启动开始，每 3 秒刷新。','<button data-refresh>立即刷新</button>')+
      measures([['现场调用',total],['成功受理',success],['已拦截',blocked],['现场拦截率',rate(blocked,total)]])+
      `<div class="box"><h2>现场调用分布</h2>
      <div style="display:flex;height:12px;border-radius:6px;overflow:hidden;background:#e9eff1">${[[success,'#118573'],[blocked,'#ca5837'],[failed,'#c89234'],[replayed,'#3077a9']].map(([v,c])=>`<i style="background:${c};width:${100*v/(total||1)}%"></i>`).join('')}</div>
      <p>已受理 ${success}　已拦截 ${blocked}　业务或运行失败 ${failed}　复用回执 ${replayed}</p>
      <p class="note">现场拦截率 = 拦截次数 ÷ 现场调用次数。仅校验、权限变更与隔离测试不计入。订单是否最终交付请查看仿真现场。</p></div>
      <div class="box"><h2>最近一轮隔离测试</h2><p>${tests.length?`${n} / ${tests.length} 项符合预期，通过率 ${rate(n,tests.length)}`:'尚未运行测试'}</p>
      <button data-tests>进入攻击测试</button></div>`;
  }
  function render(){
    if(tab==='live'||tab==='inventory')return;
    $('console').innerHTML = '<div class="sheet">'+({tools:toolsPage,roles:permissions,call:invokePage,tests:testPage,logs:logsPage,stats:statsPage})[tab]()+'</div>';
    if(tab==='call')requestId=uid();
  }

  const show = page=>$('tabs').querySelector(`[data-tab="${page}"]`).click();
  function register() {
    if (!admin()) return auth();
    $('template').innerHTML=Object.entries(data.templates).map(([k,v])=>`<option value="${k}">${esc(v)}</option>`).join('');
    $('toolName').value=$('template').value;
    $('regError').textContent='';
    $('register').showModal();
  }
  $('template').onchange=()=>$('toolName').value=$('template').value;
  $('registerForm').onsubmit=async event=>{
    event.preventDefault();
    try{
      const reply=await api('tools/manage',{action:'register',template:$('template').value,name:$('toolName').value.trim()});
      $('register').close(); tell(reply.message); await refresh();
    }catch(e){$('regError').textContent=e.message;}
  };
  $('console').onchange = e=>{
    if(e.target.id==='pick'){selected=e.target.value;render();}
    if(e.target.id==='logFilter'){filter=e.target.value;render();}
  };
  $('console').oninput = e=>{if(e.target.id==='args')requestId=uid();};
  async function invoke(preview) {
    const output=$('result');
    const args=$('args').value;
    // 原样传送参数 JSON，保留重复键供服务端检查。外层字段不可由输入拼接覆盖。
    try{
      JSON.parse(args);
      const body=`{"request_id":${JSON.stringify(requestId)},"tool":${JSON.stringify(selected)},"arguments":${args}}`;
      const reply=await api(preview?'tools/validate':'tools/call',body);
      output.classList.remove('bad');
      output.textContent=json(reply);
      if (!preview && toolByName(selected).writes) tell(reply.replayed?'已复用上次回执':'已提交，可在仿真现场查看进度');
    }catch(e){
      output.classList.add('bad');
      output.textContent=e instanceof SyntaxError?'JSON 格式有误，请检查引号、逗号和括号。':e.message;
    }
  }
  $('console').onclick = async e=>{
    const btn=e.target.closest('button');
    if(!btn)return;
    const d=btn.dataset;
    try{
      if(d.lesson){
        const list=$('console').querySelector('.lesson-list');
        const pos=list.scrollTop;
        selectedCase=d.lesson;render();
        $('console').querySelector('.lesson-list').scrollTop=pos;
        if(matchMedia('(max-width:760px)').matches)$('console').querySelector('.lesson-body').scrollIntoView({block:'nearest'});
        return;
      }
      if('auth' in d)return auth();
      if('register' in d)return register();
      if('try' in d){selected=d.try;return show('call');}
      if('refresh' in d)return await refresh();
      if('tests' in d)return show('tests');
      if('live' in d)return show('live');
      if('example' in d){$('args').value=json({items:{A:20,B:11}});requestId=uid();return;}
      if('new' in d){requestId=uid();$('result').textContent='已生成新请求编号。';$('result').classList.remove('bad');return;}
      if('validate' in d || 'call' in d){
        btn.disabled=true;
        try{await invoke('validate' in d);}finally{btn.disabled=false;}
        return;
      }
      if(btn.id==='runChecks'){
        if(busy)return;
        busy=true;render();
        try{
          const {tests}=await api('tools/tests',{});
          tell(`${tests.filter(r=>r.passed).length} / ${tests.length} 项符合预期`);
        } finally {busy=false;await refresh();}
        return;
      }
      const name=d.toggle||d.save||d.remove;
      if(!name)return;
      const t=toolByName(name);
      let body={name,action:'configure',enabled:!t.enabled,roles:t.roles};
      if(d.save){
        const [enabled,viewer,dispatcher]=btn.closest('tr').querySelectorAll('input');
        body.enabled=enabled.checked;
        body.roles=['viewer','dispatcher'].filter((_,i)=>[viewer,dispatcher][i].checked);
      }
      if(d.remove){
        if(!confirm('确认移除查询工具 '+name+'？'))return;
        body={name,action:'remove'};
      }
      const reply=await api('tools/manage',body);
      tell(reply.message);await refresh();
    }catch(e){tell(e.message,true);}
  };
  function navigate(){
    const page=location.hash.slice(1);
    const btn=Array.from($('tabs').children).find(b=>b.dataset.tab===page);
    if(btn) btn.click();
    else refresh().catch(e=>tell(e.message,true));
  }
  window.addEventListener('hashchange',navigate);
  navigate();
  setInterval(()=>{
    if(document.hidden || $('manager').open || $('register').open)return;
    if(['live','inventory','logs','stats'].includes(tab) && document.activeElement?.tagName!=='SELECT'){
      refresh(tab!=='live').catch(()=>{});
    }
  },3000);
}
consoleApp();
