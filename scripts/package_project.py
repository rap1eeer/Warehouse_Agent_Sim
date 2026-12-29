"""按白名单制作分享ZIP。不会删除或改写本地.env、数据库和原始实验资料。"""
from __future__ import annotations
import argparse
import csv
import hashlib
import html
import io
import json
import os
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
PUBLIC_REPORTS=('real_api_round2','real_api_async','real_api_async_seed11')
ROW_FIELDS=('seed','case','variant','parse_correct','full_success','delivery_ratio','delivered_items',
            'requested_items','sim_seconds','wall_seconds','done','failed','partial','repairs',
            'api_attempts','api_successful','api_failures','input_tokens','output_tokens','total_tokens',
            'cache_hits','returned_model','rank_used','fault_used','stale_suggestions')
GROUP_FIELDS=('case','variant','n','full_success_rate','delivery_ratio','sim_seconds','wall_seconds',
              'api_attempts','tokens','rank_used','fault_used','api_failures','valid_runs','estimate_mae_s')

def write_json(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')

def select(value,fields):
    return {key:value[key] for key in fields if key in value}

def public_model(value):
    return value if value in ('deepseek-chat','deepseek-flash') else 'configured-model'

def render_public(metadata,groups,audit):
    names={'simple':'正常单','contention':'运力竞争','stock_loss':'库存损失',
           'rule':'纯规则','llm_no_memory':'模型无记忆','llm_memory':'模型加记忆'}
    rows='<tr><th>场景</th><th>组别</th><th>样本量</th><th>完整成功率</th><th>交付比例</th><th>仿真秒</th><th>实际秒</th><th>估时误差/秒</th><th>token</th></tr>'
    for g in groups:
        values=[names[g['case']],names[g['variant']],g['n'],f"{g['full_success_rate']:.0%}",
                f"{g['delivery_ratio']:.0%}",f"{g['sim_seconds']:.2f}",f"{g['wall_seconds']:.2f}",
                '—' if g.get('estimate_mae_s') is None else f"{g['estimate_mae_s']:.2f}",g['tokens']]
        rows+='<tr>'+''.join('<td>'+html.escape(str(v))+'</td>' for v in values)+'</tr>'
    return '''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>实验公开汇总（脱敏）</title>
    <style>body{font:15px/1.7 system-ui;margin:30px;color:#19364c}table{border-collapse:collapse}th,td{border:1px solid #cbd9e2;padding:9px}th{background:#edf5f8}pre{white-space:pre-wrap;background:#f4f7f9;padding:14px}</style>
    <h1>实验公开汇总（脱敏）</h1><p>本目录仅含公开数值、样本量与审计计数，不包含原始模型请求、回复、个人配置或本地训练数据库。</p>
    <p>barrier协议等待模型时暂停仿真；paced协议保持异步推进。两种协议分开比较，仿真秒不能等同实际运行耗时。
    估时误差只计算完整完成的订单。小样本、同环境训练不证明跨环境泛化，也不证明记忆稳定改善调度。</p>
    <table>'''+rows+'</table><h2>公开参数</h2><pre>'+html.escape(json.dumps(metadata,ensure_ascii=False,indent=2))+\
        '</pre><h2>来源审计计数</h2><pre>'+html.escape(json.dumps(audit,ensure_ascii=False,indent=2))+\
        '</pre><p>计数来自完整实验的本地审计。公开汇总不能独立重算原始证据；需要时使用自己的API配置重新运行实验。</p></html>'

def export_public_reports(root):
    sources=[root/'data'/'experiments'/name for name in PUBLIC_REPORTS]
    if any(not (p/'analysis.json').is_file() or not (p/'results.json').is_file() for p in sources):
        raise ValueError('缺少本地完整实验。已有公开汇总可以直接打包，不需要--refresh-examples。')
    for source in sources:
        data=json.loads((source/'results.json').read_text(encoding='utf-8'))
        analysis=json.loads((source/'analysis.json').read_text(encoding='utf-8'))
        old=data['metadata']
        if not old.get('complete'):raise ValueError('不发布未完成的正式实验')
        audit=analysis['memory_audit']
        if audit.get('violations'):raise ValueError('来源审计存在异常，停止发布汇总')
        metadata=select(old,('complete','protocol','simulation_speed','seeds','cases','max_api_requests',
                            'requests_used','temperature','retries','baseline_order_estimate_s'))
        metadata.update(public_summary=True,private_data_included=False,
                        requested_model=public_model(old.get('requested_model')),
                        description='真实API实验的脱敏数值汇总；非原始证据包')
        rows=[select(r,ROW_FIELDS) for r in data['runs']]
        for row in rows:
            if row.get('returned_model'):row['returned_model']=public_model(row['returned_model'])
        groups=[select(g,GROUP_FIELDS) for g in analysis['groups']]
        aggregates=[select(g,GROUP_FIELDS) for g in data['aggregate']]
        counts={'history_references':audit['history_references'],
                'strategy_references':audit['strategy_references'],'violations':[]}
        target=root/'examples'/'experiments'/source.name
        target.mkdir(parents=True,exist_ok=True)
        write_json(target/'results.json',{'metadata':metadata,'runs':rows,'aggregate':aggregates})
        write_json(target/'analysis.json',{'metadata':metadata,'groups':groups,'memory_audit':counts})
        text=io.StringIO(newline='')
        writer=csv.DictWriter(text,fieldnames=list(rows[0]));writer.writeheader();writer.writerows(rows)
        (target/'results.csv').write_text(text.getvalue(),encoding='utf-8-sig')
        (target/'analysis.html').write_text(render_public(metadata,groups,counts),encoding='utf-8')

def known_secrets(root):
    values=set()
    for path in root.glob('.env*'):
        if path.name=='.env.example' or not path.is_file():continue
        for line in path.read_text(encoding='utf-8-sig').splitlines():
            key,sep,value=line.partition('=')
            if sep and not key.strip().startswith('#') and re.search(r'KEY|TOKEN|SECRET|PASSWORD',key,re.I):
                value=value.strip().strip('\"\'')
                if len(value)>=8:values.add(value)
    for key,value in os.environ.items():
        if re.search(r'(?:API_KEY|ACCESS_TOKEN|SECRET_KEY|PASSWORD)$',key,re.I) and len(value)>=8:
            values.add(value)
    return values

def payload_files(root):
    root=root.resolve()
    files={}
    def add(path):
        if not path.is_file():return
        if path.is_symlink() or root not in path.resolve().parents:
            raise ValueError('不打包符号链接或项目外文件')
        files[path.relative_to(root).as_posix()]=path.read_bytes()
    for name in ('README.md','NOTICE.md','.gitignore','.env.example','run.py'):
        path=root/name
        if not path.is_file():raise ValueError('缺少分享必需文件：'+name)
        add(path)
    for directory in ('agent','server','sim','scripts','tests','web','docs'):
        for path in (root/directory).rglob('*'):
            if any(p in ('__pycache__','.pytest_cache','.git') for p in path.parts):continue
            extensions={'.py'} if directory in ('agent','server','sim','scripts','tests') else \
                ({'.html','.css','.js'} if directory=='web' else {'.md','.png','.svg'})
            if path.suffix.lower() in extensions:add(path)
    for report in PUBLIC_REPORTS:
        for name in ('results.json','analysis.json','results.csv','analysis.html'):
            path=root/'examples'/'experiments'/report/name
            if not path.is_file():raise ValueError('缺少公开汇总：'+path.relative_to(root).as_posix())
            add(path)
    return files

def audit_payload(files,secrets=()):
    needles=[value.encode(encoding) for value in secrets for encoding in ('utf-8','utf-16le')]
    patterns=[rb'sk-[A-Za-z0-9_-]{20,}',rb'(?:AKIA|ASIA)[A-Z0-9]{16}',
              rb'gh[pousr]_[A-Za-z0-9]{20,}',rb'xox[baprs]-[A-Za-z0-9-]{20,}',
              rb'-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----']
    home=re.compile(rb'(?:[A-Za-z]:[\\/]+Users[\\/]+|/Users/|/home/)[A-Za-z0-9_\x80-\xff][^\\/\s"\x27]+')
    for name,data in files.items():
        parts=Path(name).parts
        if name!='.env.example' and any(part.startswith('.env') for part in parts):
            raise ValueError('发现私有配置文件：'+name)
        if any(part in ('.git','data','output','__pycache__','.vscode','.idea') for part in parts):
            raise ValueError('发现不应分发的目录：'+name)
        if any(needle in data for needle in needles) or any(re.search(pattern,data) for pattern in patterns):
            raise ValueError('隐私扫描未通过，文件：'+name)
        if home.search(data):raise ValueError('发现个人主目录路径，文件：'+name)
    template=files.get('.env.example',b'').decode('utf-8')
    for line in template.splitlines():
        key,sep,value=line.partition('=')
        if sep and key.strip()=='LLM_API_KEY' and value.strip():
            raise ValueError('配置模板中的Key必须留空')

def build_archive(root,output):
    files=payload_files(root)
    audit_payload(files,known_secrets(root))
    manifest={'format_version':1,'root_directory':'Warehouse_Agent_Sim',
              'built_at_utc':datetime.now(timezone.utc).isoformat(timespec='seconds'),
              'privacy':{'real_configuration_included':False,'local_databases_included':False,
                         'raw_requests_included':False,'git_history_included':False,
                         'public_experiment_summary_included':True},
              'files':{name:{'bytes':len(data),'sha256':hashlib.sha256(data).hexdigest()}
                       for name,data in sorted(files.items())}}
    files['PACKAGE_MANIFEST.json']=json.dumps(manifest,ensure_ascii=False,indent=2).encode('utf-8')
    if output.exists():raise ValueError('目标压缩包已存在；请换一个文件名，避免覆盖')
    output.parent.mkdir(parents=True,exist_ok=True)
    try:
        with zipfile.ZipFile(output,'x',compression=zipfile.ZIP_DEFLATED,compresslevel=9) as archive:
            for name,data in sorted(files.items()):
                info=zipfile.ZipInfo('Warehouse_Agent_Sim/'+name,date_time=(2026,12,14,0,0,0))
                info.compress_type=zipfile.ZIP_DEFLATED;info.external_attr=0o100644<<16
                archive.writestr(info,data)
        with zipfile.ZipFile(output) as archive:
            if archive.testzip() is not None:raise ValueError('ZIP完整性检查失败')
            actual={name[len('Warehouse_Agent_Sim/'):]:archive.read(name) for name in archive.namelist()}
            if actual!=files:raise ValueError('ZIP内容与白名单不一致')
            audit_payload(actual,known_secrets(root))
    except Exception:
        # 保留失败文件供本地排查，不自动删除用户指定路径。
        raise
    return manifest

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--output',type=Path)
    ap.add_argument('--refresh-examples',action='store_true',help='从本地完整实验重新生成公开白名单汇总')
    args=ap.parse_args()
    if args.refresh_examples:export_public_reports(ROOT)
    output=args.output or ROOT.parent/('Warehouse_Agent_Sim_share_'+datetime.now().strftime('%Y%m%d_%H%M%S')+'.zip')
    manifest=build_archive(ROOT,output)
    print(json.dumps({'archive':str(output.resolve()),'file_count':len(manifest['files'])+1,
                      'bytes':output.stat().st_size,'sha256':hashlib.sha256(output.read_bytes()).hexdigest(),
                      'privacy_scan':'passed'},ensure_ascii=False,indent=2))

if __name__=='__main__':main()
