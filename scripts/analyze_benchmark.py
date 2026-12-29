"""离线分析已完成的实验，不调用API。生成中文报告、估时误差和记忆来源审计。"""
from __future__ import annotations
import argparse
import html
import json
import sqlite3
from pathlib import Path

def memory_blocks(messages):
    for message in messages:
        if message.get('role')!='user':continue
        try: payload=json.loads(message['content'])
        except (ValueError,TypeError):continue
        if not isinstance(payload,dict):continue
        ctx=payload.get('memory_context',payload.get('记忆上下文',{}))
        for item in ctx if isinstance(ctx,list) else [ctx]:
            if isinstance(item,dict):yield item

def analyze(root):
    data=json.loads((root/'results.json').read_text(encoding='utf-8'))
    if data['metadata'].get('public_summary'):
        raise ValueError('这是脱敏汇总，没有原始请求和训练库；请先运行benchmark.py，再分析新生成的完整目录。')
    audit={'history_references':0,'strategy_references':0,'violations':[]}
    rows=[]
    for row in data['runs']:
        path=root/f"{row['seed']}_{row['case']}_{row['variant']}.json"
        detail=json.loads(path.read_text(encoding='utf-8'))
        train=root/f"train_seed{row['seed']}.sqlite3"
        db=sqlite3.connect(train.resolve().as_uri()+'?mode=ro',uri=True)
        ids={r[0] for r in db.execute('SELECT episode_id FROM episodes')}
        references={}
        def remember(ctx):
            short=ctx.get('short_term',[])
            for o in short if isinstance(short,list) else [short]:
                if isinstance(o,dict) and 'duration_reference' in o:
                    references.setdefault(o['id'],o['duration_reference'])
        for req in detail.get('requests',[]):
            for ctx in memory_blocks(req['messages']):
                remember(ctx)
                histories=ctx.get('long_term',{}).get('related_episodes',[])
                strategies=ctx.get('ultra_long_term',[])
                audit['history_references']+=len(histories)
                audit['strategy_references']+=len(strategies)
                if row['variant']=='llm_no_memory' and (histories or strategies):
                    audit['violations'].append('无记忆组包含持久记忆：'+path.name)
                for e in histories:
                    if e['episode_id'] not in ids:
                        audit['violations'].append('引用非训练记录：'+e['episode_id'])
                for s in strategies:
                    found=db.execute('SELECT evidence_ids_json,status FROM strategies WHERE strategy_id=? AND version=?',
                                     (s['strategy_id'],s['version'])).fetchone()
                    if not found or found[1]!='validated' or not set(json.loads(found[0])) <= ids:
                        audit['violations'].append('经验未验证或证据非训练记录：'+s['strategy_id'])
        db.close()
        # 纯规则组没有模型请求；使用已有本地预览作为估时记录。
        for c in detail.get('contexts',[]): remember(c['payload'])
        errors=[]
        for o in detail['orders']:
            if o['status']=='done' and o['id'] in references:
                errors.append(abs(references[o['id']]['expected_order_s']-o['elapsed']))
        rows.append({**row,'estimate_mae_s':sum(errors)/len(errors) if errors else None,
                     'estimate_samples':len(errors)})
    groups=[]
    for name in data['metadata']['cases']:
        for variant in ('rule','llm_no_memory','llm_memory'):
            selected=[r for r in rows if r['case']==name and r['variant']==variant]
            if not selected:continue
            avg=lambda k:sum(r[k] for r in selected)/len(selected)
            n=sum(r['estimate_samples'] for r in selected)
            groups.append({'case':name,'variant':variant,'n':len(selected),
                           'full_success_rate':avg('full_success'),'delivery_ratio':avg('delivery_ratio'),
                           'sim_seconds':avg('sim_seconds'),'wall_seconds':avg('wall_seconds'),
                           'tokens':sum(r['total_tokens'] for r in selected),
                           'api_requests':sum(r['api_attempts'] for r in selected),
                           'estimate_mae_s':sum((r['estimate_mae_s'] or 0)*r['estimate_samples'] for r in selected)/n if n else None})
    result={'metadata':data['metadata'],'memory_audit':audit,'groups':groups,'runs':rows,
            'interpretation':{'estimate_error':'只统计完整完成订单，引用最早可取到的上下文估时；不是任务成功率',
                              'small_sample':'同种子训练与测试属于同环境复现，不代表未知仓库泛化'}}
    (root/'analysis.json').write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    names={'simple':'正常单','contention':'运力竞争','stock_loss':'库存损失',
           'rule':'纯规则','llm_no_memory':'模型无记忆','llm_memory':'模型加记忆'}
    table='<tr><th>场景</th><th>组别</th><th>次数</th><th>完整成功率</th><th>交付比例</th><th>仿真秒</th><th>实际秒</th><th>估时误差/秒</th><th>请求数</th><th>token</th></tr>'
    for g in groups:
        vals=[names.get(g['case'],g['case']),names[g['variant']],g['n'],f"{g['full_success_rate']:.0%}",
              f"{g['delivery_ratio']:.0%}",f"{g['sim_seconds']:.2f}",f"{g['wall_seconds']:.2f}",
              f"{g['estimate_mae_s']:.2f}" if g['estimate_mae_s'] is not None else '不统计未完整交付单',
              g['api_requests'],g['tokens']]
        table+='<tr>'+''.join('<td>'+html.escape(str(v))+'</td>' for v in vals)+'</tr>'
    bullets=[]
    for name in data['metadata']['cases']:
        pair={g['variant']:g for g in groups if g['case']==name}
        if not all(v in pair for v in ('llm_no_memory','llm_memory')):continue
        a,b=pair['llm_no_memory'],pair['llm_memory']
        delta=b['sim_seconds']-a['sim_seconds']
        bullets.append(f"{names.get(name,name)}：加记忆相对无记忆模型，平均仿真时间差 {delta:+.2f}秒；完整成功率差 {(b['full_success_rate']-a['full_success_rate'])*100:+.0f}个百分点。")
    metadata=data['metadata']
    protocol=('真实异步执行，'+str(metadata.get('simulation_speed'))+'倍仿真速度' if metadata.get('protocol')=='paced'
              else '固定步长决策屏障：等待模型期间暂停仿真，等待计入实际秒')
    page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>模型与记忆实验分析</title>
    <style>body{font:15px/1.7 system-ui;margin:30px;color:#163147}table{border-collapse:collapse}th,td{padding:9px;border:1px solid #cad8e2}th{background:#eaf4f7}pre{white-space:pre-wrap;background:#f2f6f8;padding:16px}</style>
    <h1>模型与记忆：实际对照结果</h1><p>'''+html.escape(protocol)+'</p><p>完整执行：'+str(metadata['complete'])+'</p><table>'+table+'</table><ul>'+''.join('<li>'+html.escape(x)+'</li>' for x in bullets)+'''</ul>
    <p>仿真时间、实际等待、估时准确度是三个不同指标。部分交付不会计为完整成功。小样本观察不能推出记忆在所有任务中有效或无效；异步运行还会受API时延影响。</p>
    <h2>记忆来源审计</h2><pre>'''+html.escape(json.dumps(audit,ensure_ascii=False,indent=2))+'''</pre>
    <p>历史编号必须来自评估之前的训练库；经验必须是训练库中的已验证版本；无记忆组不得携带这些信息。</p>
    <p>服务返回模型、逐次请求和回复见原始JSON。请求不含鉴权头；token用量未折算货币。训练时间和实验参数见results.json。</p></html>'''
    (root/'analysis.html').write_text(page,encoding='utf-8')
    return result

if __name__=='__main__':
    ap=argparse.ArgumentParser();ap.add_argument('directory',type=Path);args=ap.parse_args()
    result=analyze(args.directory)
    print(json.dumps({'groups':result['groups'],'audit':result['memory_audit']},ensure_ascii=False,indent=2))
