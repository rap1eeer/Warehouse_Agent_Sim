function createOrderDesk({api,tell,auth,show}) {
  const $=id=>document.getElementById(id);
  const skus=['A','B','C','D','E'],inputs={};
  const presets=[['简单单',[2,1,0,0,0]],['中等单',[4,3,4,2,0]],['复杂单',[5,5,4,3,3]]];
  let page='',role=false,read=false,stock=null,signature='',fetching=false,version=0;
  let mode='pick',sending=false,pending=null;
  const drafts={ship:[0,0,0,0,0],receive:[0,0,0,0,0]};
  let receiving=false,details=false,shipMode='pick',shipAllowed=false,receiveAllowed=false;
  function panel(next){
    if(sending)return;
    details=next==='detail';
    if(!details && receiving!==(next==='receive')){
      drafts[receiving?'receive':'ship']=skus.map(k=>inputs[k].value);
      if(!receiving)shipMode=mode;
      receiving=!receiving;
      skus.forEach((k,i)=>inputs[k].value=drafts[next][i]);
      setMode(receiving?'pick':shipMode);
    }
    $('dispatchInfo').hidden=!details;
    $('composer').hidden=details;
    $('warehouse').classList.toggle('details',details);
    $('formTitle').textContent=receiving?'新建入库单':'新建出库单';
    $('receiveHint').hidden=!receiving;
    $('presets').hidden=receiving;
    $('composer').querySelector('.order-switch').hidden=receiving;
    $('composer').classList.toggle('receiving',receiving);
    $('addLabel').textContent=receiving?'补货':'加单';
    for(const b of $('deskTabs').children)b.setAttribute('aria-pressed',String(b.dataset.desk===next));
    review();
  }
  for(const btn of $('deskTabs').children)btn.onclick=()=>{
    panel(btn.dataset.desk);
    document.querySelector('.panel').scrollTop=0;
  };
  const mark=k=>`<i class="sku-dot sku-${k}"></i>SKU-${k}`;
  $('skuList').innerHTML=skus.map(k=>`<div class="sku-line" id="row${k}">
    <label for="qty${k}">${mark(k)}</label><span class="qty-left" id="left${k}">—</span>
    <div class="counter"><button data-step="-1" aria-label="减少 SKU-${k}">−</button>
    <input type="number" id="qty${k}" min="0" max="30" step="1" inputmode="numeric" value="0">
    <button data-step="1" aria-label="增加 SKU-${k}">+</button></div></div>`).join('');
  $('rackSku').innerHTML=skus.map(k=>`<option value="${k}">SKU-${k}</option>`).join('');
  function info(msg,bad=false){
    $('orderInfo').textContent=msg;
    $('orderInfo').hidden=!msg;
    $('orderInfo').classList.toggle('invalid',bad);
  }
  const quantities=()=>skus.map(k=>Number(inputs[k].value));
  const available=k=>stock?.rows.find(r=>r.sku===k)?.available;
  function review(){
    const action=receiving?'入库':'出库';
    const allowed=receiving?receiveAllowed:shipAllowed;
    $('accessLine').textContent=!role?'普通用户只读 · 请先切换为调度员':allowed?action+'已授权 · 单次最多 30 件':action+'未授权或已停用';
    $('accessLine').parentElement.classList.toggle('ok',allowed);
    $('accessBtn').hidden=role;
    $('seeStock').textContent=(receiving?'在架':'可下单')+(page==='inventory'?'':' ↗');
    const nums=quantities();
    const total=nums.reduce((a,n)=>a+n,0);
    let problem='';
    for(const [i,k] of skus.entries()){
      const row=$('row'+k),n=nums[i],limit=receiving?undefined:available(k);
      const invalid=inputs[k].validity.badInput||!Number.isInteger(n)||n<0;
      const short=limit!=null && n>limit;
      row.classList.toggle('over',invalid||short);
      row.classList.toggle('selected',n>0);
      $('left'+k).textContent=(receiving?stock?.rows.find(r=>r.sku===k)?.on_hand:limit)??'—';
      row.querySelector('[data-step="-1"]').disabled=n<=0||sending;
      row.querySelector('[data-step="1"]').disabled=sending||total>=30||n>=limit;
      inputs[k].disabled=sending;
      if(invalid) problem='请输入非负整数件数。';
      else if(short)problem=`SKU-${k} 最多可下单 ${limit} 件，请调整数量。`;
    }
    if(total>30)problem=`超过单次上限，请减少 ${total-30} 件。`;
    $('capacity').firstElementChild.style.width=Math.min(100,Math.max(0,total/30*100))+'%';
    $('selectedSummary').textContent=mode==='pick'?`${nums.filter(n=>n>0).length} 种商品 · ${total} / 30 件`:'单次最多 30 件';
    $('jumpOrder').textContent=mode==='pick' && total>0 ? `核对${action}清单 · ${total} 件 ↓` : `查看${action}清单 ↓`;
    $('composer').classList.toggle('has-error',mode==='pick'&&!!problem);
    $('send').disabled=sending || (mode==='pick'?(total<=0 || !!problem):!$('cmd').value.trim());
    $('send').textContent=sending?'正在提交…':mode==='pick'&&total>0?`提交${action}单 · ${total} 件`:`提交${action}单`;
    $('cmd').disabled=sending;
    $('clearOrder').disabled=sending;
    if(mode==='pick' && problem)info(problem,true);
    else if($('orderInfo').dataset.stockError==='yes')info('');
    $('orderInfo').dataset.stockError=mode==='pick'&&problem?'yes':'no';
    for(const btn of $('stockRows').querySelectorAll('[data-add]')){
      const sku=btn.dataset.add;
      btn.disabled=sending || total>=30 || (!receiving&&Number(inputs[sku].value)>=available(sku));
    }
  }
  function edit(){info('');pending=null;review();}
  function step(k,delta){
    if(sending)return;
    inputs[k].value=Math.max(0,Math.floor(Number(inputs[k].value)||0)+delta);
    edit();
  }
  for (const k of skus){
    const input=inputs[k]=$('qty'+k);
    input.onfocus=()=>input.select();
    input.onblur=()=>{if(!input.value){input.value=0;edit();}};
    input.oninput=edit;
    $('row'+k).querySelectorAll('button').forEach(btn=>btn.onclick=()=>step(k,Number(btn.dataset.step)));
  }
  const sentence=nums=>skus.map((k,i)=>nums[i]>0?`${nums[i]} 件 SKU-${k}`:'').filter(Boolean).join('、');
  function setMode(next){
    if(sending)return;
    mode=next;
    $('picker').hidden=$('capacity').hidden=mode!=='pick';
    $('textEntry').hidden=mode!=='text';
    for(const b of document.querySelectorAll('[data-mode]'))b.setAttribute('aria-pressed',String(b.dataset.mode===mode));
    edit();
  }
  document.querySelectorAll('[data-mode]').forEach(b=>b.onclick=()=>setMode(b.dataset.mode));
  for (const [name,nums] of presets){
    const btn=document.createElement('button');
    btn.textContent=name+' · '+nums.reduce((a,b)=>a+b,0)+'件';
    btn.title='填入 '+sentence(nums);
    btn.onclick=()=>{
      if(sending)return;
      if(mode==='pick')skus.forEach((k,i)=>inputs[k].value=nums[i]);
      else $('cmd').value='取 '+sentence(nums)+' 送到出库口';
      edit();
    };
    $('presets').append(btn);
  }
  function clearDraft(){
    if(mode==='pick')skus.forEach(k=>inputs[k].value=0);
    else $('cmd').value='';
    edit();
  }
  $('clearOrder').onclick=clearDraft;
  $('cmd').oninput=edit;
  $('cmd').onkeydown=e=>{
    if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();$('send').click();}
  };
  $('send').onclick=async()=>{
    if(sending||$('send').disabled)return;
    const nums=quantities();
    const items=Object.fromEntries(skus.map((k,i)=>[k,nums[i]]).filter(([,n])=>n>0));
    const content=mode==='pick'?items:$('cmd').value.trim().replace(/\s*\n\s*/g,'、');
    const key=JSON.stringify([mode,content,role,receiving]);
    if(!pending||pending.key!==key)pending={key,id:crypto.randomUUID()};
    const request=mode==='pick'?{request_id:pending.id,tool:receiving?'stock.receive':'order.ship',arguments:{items}}:
      {request_id:pending.id,text:content};
    sending=true;review();
    try{
      const r=await api(mode==='pick'?'tools/call':'command',request);
      const msg=r.result.status==='queued'?`已排队，第 ${r.result.position} 位`:
        `${r.result.order_id} ${r.replayed?'已受理，无需重复提交':'已受理'}${stock?.paused?' · 仿真暂停中':''}`;
      clearDraft();info(msg);tell(msg);
    }catch(err){
      if(err.reply)pending=null;
      const message=err.reply?.error?.message || '连接异常。保留原清单重试将使用同一编号。';
      info(err.reply?.error?.code==='FORBIDDEN'&&!role?'请先切换为调度员。清单已保留。':message,true);
      tell(err.message,true);
    }finally{sending=false;review();refreshStock();}
  };

  $('seeLive').onclick=()=>show('live');
  $('jumpOrder').onclick=()=>$('desk').scrollIntoView({block:'start'});
  $('seeStock').onclick=()=>show('inventory');
  $('stockAuth').onclick=auth;
  $('refreshStock').onclick=()=>refreshStock(true);
  function racks(){
    const r=stock?.rows.find(x=>x.sku===$('rackSku').value);
    if(!r)return;
    $('rackList').innerHTML=r.racks.map(loc=>`<div><span>${loc.id}</span><b>${loc.qty}</b> 件</div>`).join('')||'货架上暂无该商品';
    $('rackNote').textContent=`SKU-${r.sku} 分布在 ${r.racks.length} 个货架，共 ${r.on_hand} 件，包含已预留的商品。`;
  }
  $('rackSku').onchange=racks;
  $('stockRows').onclick=e=>{
    const btn=e.target.closest('button');
    if(!btn)return;
    const k=btn.dataset.sku||btn.dataset.add;
    $('rackSku').value=k;racks();
    if(btn.dataset.sku)$('rackList').parentElement.scrollIntoView({block:'nearest'});
    if(btn.dataset.add){
      if(mode==='text')setMode('pick');
      step(k,1);
      tell(`已加入 SKU-${k}，当前 ${inputs[k].value} 件`);
    }
  };
  function paint(){
    const {totals:t,rows}=stock;
    const metrics=[['可下单',t.available,'扣除预留和排队'],['货架库存',t.on_hand,`预留 ${t.reserved} · 排队 ${t.queued}`],
      ['已入库',t.received,`待上架 ${t.inbound} 件`],['已出库',t.delivered,`出库中 ${t.moving} 件`]];
    $('stockTotals').innerHTML=metrics.map(([label,num,note])=>
      `<div><span>${label}</span><strong>${num}<small> 件</small></strong><small>${note}</small></div>`).join('');
    const low=rows.filter(r=>r.available<=5);
    $('stockWarning').textContent=low.length?`${low.map(r=>r.sku).join('、')} 可下单量 ≤ 5 件`:'5 种商品 · 点击商品查看货架';
    $('stockWarning').classList.toggle('low',!!low.length);
    const largest=Math.max(1,...rows.map(r=>r.on_hand));
    $('stockRows').innerHTML=rows.map(r=>`<tr class="${r.available<=5?'low':''}">
      <td><button data-sku="${r.sku}" title="查看货架分布">${mark(r.sku)}</button></td>
      <td><strong>${r.available}</strong><div class="stock-meter"><i class="sku-${r.sku}" style="width:${100*r.available/largest}%"></i></div></td>
      <td>${r.on_hand}</td><td>${r.reserved}</td><td>${r.queued}</td><td>${r.moving}</td><td>${r.delivered}</td><td>${r.inbound}</td><td>${r.received}</td>
      <td><button data-add="${r.sku}" aria-label="加入 SKU-${r.sku}">+</button></td></tr>`).join('');
    racks();
  }
  async function refreshStock(manual=false){
    if(!read||fetching||!['inventory','live'].includes(page))return;
    const current=version;
    fetching=true;
    try{
      const reply=await api('inventory');
      if(current!==version)return;
      stock=reply;
      const hash=JSON.stringify([reply.rows,reply.orders,reply.queue]);
      if(hash!==signature){signature=hash;paint();}
      $('stockTime').textContent=(reply.paused?'仿真已暂停':'实时更新')+' · 仿真 '+reply.time.toFixed(1)+' 秒';
      $('stockDetail').hidden=false;
      $('stockGate').hidden=true;
      if(manual)tell('已刷新库存');
      review();
    }catch(e){
      if(current!==version)return;
      clearStock();
      $('stockTime').textContent='暂未更新';
      $('stockDetail').hidden=true;
      $('stockGate').hidden=false;
      $('gateMessage').textContent=e.message;
      review();
    }finally{fetching=false;}
  }
  function clearStock(){
    stock=null;signature='';
    for(const id of ['stockTotals','stockRows','stockWarning','rackList','rackNote'])$(id).replaceChildren();
  }
  function sync(tab,isAdmin,canRead,canWrite,canReceive=false){
    const nextRead=isAdmin&&canRead;
    const update=page!==tab||role!==isAdmin||read!==nextRead||shipAllowed!==canWrite||receiveAllowed!==canReceive;
    shipAllowed=canWrite;receiveAllowed=canReceive;
    page=tab;role=isAdmin;read=nextRead;
    const slot=page==='inventory'?$('stockSlot'):$('orderSlot');
    if($('desk').parentElement!==slot)slot.append($('desk'));
    if(tab==='inventory'&&details)panel(receiving?'receive':'ship');
    $('seeStock').disabled=tab==='inventory';

    if(!update)return;
    if(!read){
      version++;clearStock();
      $('stockDetail').hidden=true;
      $('stockTime').textContent='调度员专属';
      $('stockGate').hidden=false;
      $('gateMessage').textContent=isAdmin?'库存查询未授权或已停用，请在权限管理中启用单品库存查询。':'解锁调度员后可查看实时可用量和货架分布。';
    }
    $('stockAuth').hidden=role;
    $('refreshStock').hidden=!read;
    if((receiving?canReceive:canWrite) && $('orderInfo').textContent.includes('切换为调度员'))info('');
    review();refreshStock();
  }
  review();
  setInterval(()=>{if(!document.hidden)refreshStock();},1000);
  return {sync};
}
