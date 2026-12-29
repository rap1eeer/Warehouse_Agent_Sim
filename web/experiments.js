const names={rule:'纯规则',llm_no_memory:'模型无记忆',llm_memory:'模型加记忆',simple:'正常单',contention:'运力竞争',stock_loss:'库存损失'};
const el=(tag,text)=>{const n=document.createElement(tag);if(text!==undefined)n.textContent=text;return n;};
async function load(){
 const root=document.getElementById('reports');
 try{
  const reports=await fetch('/api/experiments').then(r=>r.json());root.replaceChildren();
  if(!reports.length){root.textContent='暂无实验。请先在终端运行 python scripts/benchmark.py';return;}
  for(const r of reports){
   const section=el('section'),title=el('h2',r.id);section.append(title);
   if(r.metadata.public_summary)section.append(el('p','分享版脱敏汇总：不包含原始请求、个人配置或训练数据库。'));
   const protocol=r.metadata.protocol==='paced'?'真实异步运行':'受控对照：模型等待时暂停仿真';
   section.append(el('p',`${r.metadata.complete?'已完成':'未完成 / 预实验'} · ${protocol} · 请求 ${r.metadata.requests_used??'—'} 次 · 模型请求名 ${r.metadata.requested_model} / 返回名 ${(r.metadata.returned_models||[]).join(', ')}`));
   if(r.metadata.stopped_reason){const p=el('p',r.metadata.stopped_reason);p.className='warning';section.append(p);}
   const a=el('a','打开完整分析报告 ↗');a.href=r.report_url;a.target='_blank';a.rel='noopener';section.append(a);
   if(r.audit)section.append(el('p',`来源审计：历史引用 ${r.audit.history_references} 次、经验引用 ${r.audit.strategy_references} 次；异常 ${r.audit.violations.length} 项`));
   const table=el('table'),head=el('tr');
   ['场景','组别','次数','完整成功率','交付比例','仿真秒','实际秒','估时误差/秒','token'].forEach(t=>head.append(el('th',t)));table.append(head);
   for(const g of r.groups){const row=el('tr');
    [names[g.case]||g.case,names[g.variant]||g.variant,g.n,(g.full_success_rate*100).toFixed(0)+'%',(g.delivery_ratio*100).toFixed(0)+'%',
     g.sim_seconds.toFixed(2),g.wall_seconds.toFixed(2),g.estimate_mae_s==null?'—':g.estimate_mae_s.toFixed(2),g.tokens].forEach(v=>row.append(el('td',v)));table.append(row);}
   section.append(table);root.append(section);
  }
 }catch(e){root.textContent='读取失败：'+e.message;}
}
document.getElementById('refresh').onclick=load;load();
