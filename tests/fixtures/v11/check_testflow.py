"""V11 两路线导出回归。Python 3.9+，无第三方依赖。仅读取指定目录中的两份 JSON。"""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path

def check(root):
    out, cases, run_ids, routes = [], {}, set(), {}
    def verify(code, condition, target, hint, severity='ERROR'):
        if not condition:
            out.append(dict(code=code, severity=severity, target=target, detail=hint))
    for f,key,prefix in [('amarisoft_cases.json','cases','AMS'),('protocol_test_requirements.json','items','PRT')]:
        d=json.loads((root/f).read_text(encoding='utf-8'))
        group=d[key]
        digest=hashlib.sha256(json.dumps(group,ensure_ascii=False,sort_keys=True).encode()).hexdigest()
        verify('FORMAT',digest==d.get('content_sha256'),f,'按 V11 序列化规则复算内容摘要不符')
        dist=Counter()
        for r in group:
            tc=r['source_tc_id']
            verify('TRACE',tc not in cases and r['case_id'].startswith(prefix+'-') and r['trace']['tc_id']==tc,tc,'来源重复、路由或 TC 追溯异常')
            cases[tc]=r
            plan=r['script_plan']
            runs=plan['runs']
            verify('PLAN',bool(runs)==plan['enabled'],tc,'调度开关与轮次不一致')
            if tc=='TC-219':
                verify('LOCK',not plan['enabled'] and not runs and not r['procedure'],tc,'N1 未澄清阶段应为零调度')
            if r['verdict_mode']!='formal':
                verify('VERDICT',not any(s.get('verdict') for s in r['procedure']) and not r.get('checkpoints'),tc,'非正式用例存在硬判定点')
            cs=r['cell_config'].get('cells',[r['cell_config']])
            if plan['enabled']:
                for c in cs:
                    verify('RF',any(t.startswith(c['cell_id']+' ') for t in r['preflight']),tc+'/'+c['cell_id'],'缺少小区回读条目')
            messages={m['msg_id'] for m in r['message_configs']}
            steps={s['step'] for s in r['procedure']}
            modes={c['id']:c['mode'] for c in r['criterion_policy']}
            verify('CRITERIA',sorted(modes)==list(range(1,len(r['pass_criteria'])+1)),tc,'判据索引与模板不一致')
            for axis in r.get('key_parameters',r.get('parameter_variations',[])):
                if axis.get('variants'):
                    choices={v['id'] for v in axis['variants']}
                    used={y['select'][axis['name']] for y in runs if axis['name'] in y['select']}
                    verify('AXIS',choices==used,tc,'扫描取值未闭合 '+axis['name'])
            for y in runs:
                rid=y['run_id']
                dist[y['mode']]+=1
                verify('RID',rid not in run_ids and rid.startswith(r['case_id']+'-'),rid,'重复编号或路由错误')
                run_ids.add(rid)
                seq=y['resolved_sequence']
                verify('SEQ',bool(seq) and [s['seq'] for s in seq]==list(range(1,len(seq)+1)) and [s['step'] for s in seq if type(s['step']) is int]==y['steps'] and set(y['steps'])<=steps,rid,'展开序列断裂或步骤缺失')
                verify('REF',all(not s.get('msg_ref') or s['msg_ref'] in messages for s in seq),rid,'消息引用越界')
                verify('UL',all(s.get('operation')=='observe' for s in seq if s['actor']=='UE' and s['action']=='SEND'),rid,'UE 上行必须监听')
                verify('POLICY',set(y['criterion_ids'])<=set(modes) and (y['mode']!='formal' or any(modes[i]=='formal' for i in y['criterion_ids'])),rid,'判据越界或正式轮无正式依据')
                def actions(step):
                    return [s for s in seq if s['step']==step]
                if tc=='TC-111':
                    val=y['values'].get('搜网策略')
                    verify('B01',val!='NTN 优先' or '仅 NTN' not in str(actions(2)),rid,'选择 NTN 优先，动作仍为仅 NTN。核对适配后的实际参数')
                if tc=='TC-121':
                    val=y['values'].get('驻留类型')
                    if val=='无卡受限服务':
                        verify('B02',not any(s['params'].get('message')=='RRCSetupRequest' and s.get('operation')=='observe' and not s.get('when') and not s.get('optional') for s in seq),rid,'无卡轮仍含无条件正向接入观察，应移除或改为不阻塞的负向观察')
                    ix={'正常驻留':1,'无卡受限服务':2,'被拒后受限服务':3}.get(val)
                    verify('B03',ix is not None and y['criterion_ids']==[ix],rid,'按 V11 判据编号，仅选对应驻留类型的一项')
                if tc=='TC-126':
                    if y['criterion_ids']==[2,3]:
                        positions=[s['step'] for s in seq]
                        if 3 in positions and 5 in positions:
                            verify('B04',positions.index(5)<positions.index(3),rid,'非法注入后先恢复再寻呼，无法用寻呼证明原位置仍有效。先留存状态和寻呼证据，再清理')
                    if '±' in str(y['values']):
                        verify('W01',bool(y.get('samples')) or len(actions(1))>=2,rid,'正负边界仍需两个可独立追溯的样本','REVIEW')
                if tc=='TC-087':
                    verify('B05',not any('fill' in s['params'] and 'hold' in s['params'] for s in actions(5)),rid,'互斥补发与不补发参数同时保留，步骤 5 应只留选定动作')
                if tc=='TC-173' and '按需' in y['values'].values():
                    verify('W02',bool(y.get('event_handlers')) or any(s.get('on_event') for s in seq),rid,'请求触发仍依赖文字，确认监听早于请求且响应不等待注册完成','REVIEW')
                if tc=='TC-033' and y['values'].get('ap_decision')=='30s 不应答':
                    verify('NEG',y['mode']=='statistics_only' and len(actions(3))==1 and actions(3)[0]['action']=='WAIT' and 'cmd' not in actions(3)[0]['params'],rid,'不应答轮不得下发 AT 确认或判分')
                if tc=='TC-167' and '未受保护的拒绝' in y['values'].values():
                    verify('NAS',8 in y['steps'] and not set(range(3,8)).intersection(y['steps']),rid,'未保护分支混入鉴权、安全激活或受保护拒绝')
                if tc=='TC-155':
                    verify('LOOP',len(actions(6))==20 and not any(s['action']=='REPEAT' for s in seq),rid,'20 次切换的完成消息丢失或被重复展开')
                if tc=='TC-216':
                    d1='D1' in str(y['values'])
                    verify('CHO',y['bindings'].get('M1.condExecutionCond-r16')==[1,3 if d1 else 2] and bool(actions(3))==d1,rid,'T1/D1 的 measId 或位置注入不匹配')
        routes[prefix]={'cases':len(group),'runs':sum(dist.values()),'modes':dict(dist)}
    verify('SCOPE',set(cases)=={f'TC-{i:03d}' for i in range(1,221)},'V11','固定样本范围已改变，复核后更新样本映射','REVIEW')
    return dict(routes=routes,counts=dict(Counter(t['severity'] for t in out)),findings=out)

if __name__=='__main__':
    ap=argparse.ArgumentParser(description=__doc__)
    ap.add_argument('directory',type=Path)
    args=ap.parse_args()
    result=check(args.directory)
    print(json.dumps(result,ensure_ascii=False,indent=2))
    raise SystemExit(1 if result['counts'].get('ERROR',0) else 0)
