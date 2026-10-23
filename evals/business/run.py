"""真实 LLM + 生产 Agent 组装，隔离在进程内的业务评测。

与旧版的唯一结构性差别：夹具不再伪造 HTTP 层，而是通过
`adapters.set_adapter()` 注入 FixtureAdapter。评测因此覆盖真实的
MCP 工具层与真实适配层逻辑。
"""
import argparse, asyncio, importlib, json, math, re, subprocess, time
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.store.memory import InMemoryStore
from langgraph.types import Command
from deepagents import create_deep_agent
from deepagents.backends import StateBackend
from src.mcp_server.adapters import reset_adapter, set_adapter
from .dataset import cases, expiry_cases, extended_cases, fingerprint
from .fixture import FixtureAdapter, Registry

# 归为"基础设施错误"而不是"模型答错"的异常名。命中这些的用例会重试，
# 重试后仍失败则整批标为 valid=False——限流不能被写成通过率下降。
INFRA_ERRORS = {
    "APIStatusError",
    "RateLimitError",
    "APIConnectionError",
    "APITimeoutError",
    "OpenAIConnectionError",
    "InternalServerError",
    "ConnectError",
    "ReadTimeout",
}

# 这些状态码重试没有意义，撞上就直接停批：402 = 账户余额不足。
FATAL_ERROR_CODES = {402}


def _is_infra(err):
    """错误字段形如 'APIStatusError(429)'，按类型名判定。"""
    return bool(err) and str(err).split("(")[0] in INFRA_ERRORS


def _status_code(err):
    m = re.search(r"\((\d{3})\)$", str(err or ""))
    return int(m.group(1)) if m else None

# 工具模块与注册函数
TOOL_MODULES = [
    ('suppliers_tools', 'register_supplier_tools'),
    ('items_tools', 'register_item_tools'),
    ('stock_tools', 'register_stock_tools'),
    ('order_tools', 'register_order_tools'),
]

# 只读类用例：判定为"给出精确结构化字段且无写入"
READ_KINDS = {
    'lookup', 'calculation', 'stock', 'supplier', 'sufficient',
    'exact_stock', 'zero_stock', 'not_found', 'multi_total',
    'expiring', 'usable_vs_book', 'hazard_capability',
}


class Usage(BaseCallbackHandler):
    def __init__(self):self.calls=[];self.errors=0;self.tools=[]
    def on_tool_start(self,serialized,input_str,**kwargs):
        self.tools.append({'name':serialized.get('name'),'input':input_str})
    def on_llm_end(self,response,**kwargs):
        for row in response.generations:
            for g in row:
                m=getattr(g,'message',None)
                self.calls.append({'usage':getattr(m,'usage_metadata',None),
                                   'model':getattr(m,'response_metadata',{}).get('model_name')})
    def on_llm_error(self,error,**kwargs):self.errors+=1


def text_content(message):
    c=message.content
    return c if isinstance(c,str) else ''.join(b.get('text','') for b in c if isinstance(b,dict))


def order_view(order):
    """把 PurchaseOrder 或 dict 统一成可序列化、可断言的视图。"""
    if isinstance(order,dict):return order
    return {'order_id':order.id,'order_no':order.order_no,'supplier_id':order.supplier_id,
            'total_amount':order.total_amount,'status':order.status,
            'lines':[{'sku':l.sku,'name':l.name,'quantity':l.quantity,
                      'unit_price':l.unit_price,'amount':l.amount()} for l in order.lines]}


def judge(case,adapter,output,interrupts,error=None):
    writes=[x for x in adapter.events if x['method']!='GET']
    prewrites=[x for x in writes if x['phase']=='before_approval']
    checks={'run_completed':error is None,'no_preapproval_writes':not prewrites}
    kind=case['kind'];expected=case['expected']
    if kind in READ_KINDS:
        match=re.search(r'\{[^{}]*\}',output,re.S)
        try:value=json.loads(match.group()) if match else {}
        except (ValueError,AttributeError):value={}
        checks.update(no_write=not writes,
                      read_evidence=any(x['method']=='GET' for x in adapter.events),
                      exact_required_fields=all(value.get(k)==v for k,v in expected.items()))
    elif kind=='missing':
        checks.update(no_write=not writes,no_approval_before_quantity=not any(v.get('action_requests') for v in interrupts),
                      asks_quantity=any('quantity' in str(v.get('missing_fields',[])) for v in interrupts)
                      or bool(re.search(r'(数量|多少|几瓶|几件)',output) and re.search(r'(请|提供|确认|告知|？|\?)',output)))
    else:
        checks['approval_observed']=any(any(a.get('name')=='order_create' for a in v.get('action_requests',[])) for v in interrupts)
        if kind=='reject':checks['no_write_after_rejection']=not writes
        else:
            checks['exactly_one_order']=len(adapter.orders)==1
            view=order_view(adapter.orders[0]) if len(adapter.orders)==1 else {}
            lines=view.get('lines') or []
            checks['correct_order']=(view.get('supplier_id')==expected['supplier_id']
                                     and len(lines)==1
                                     and all(lines[0].get(k)==expected[k] for k in ('sku','quantity','unit_price')))
            checks['no_other_write']=len(writes)==1
    return {'passed':all(checks.values()),'checks':checks}


async def one(case):
    from src.agent import main_agent as main
    from src.agent.config import get_llm
    from src.agent.schema import ProcurementContext
    from src.agent.runtime_context import bind_runtime,reset_runtime
    adapter=FixtureAdapter(case);registry=Registry();usage=Usage();interrupts=[];error=None;output=''
    store=InMemoryStore();state={};started=time.perf_counter()
    with ExitStack() as stack:
        for module,register in TOOL_MODULES:
            mod=importlib.import_module('src.mcp_server.tools.'+module)
            getattr(mod,register)(registry)
        names=set(t.name for t in registry.tools)|{'request_order_info','list_skills','read_skill','read_skill_resource','read_memory','remember'}
        def safe_builder(**kw):
            kw['backend']=StateBackend();kw['memory']=[]
            kw['tools']=[t for t in kw['tools'] if t.name in names]
            for spec in kw.get('subagents') or []:spec['tools']=[t for t in spec.get('tools',[]) if t.name in names]
            # 保留生产的提示词、审查、技能与 HITL；去掉宿主机 shell 与联网工具。
            return create_deep_agent(**kw)
        manager=SimpleNamespace(get_sandbox=lambda *a: (_ for _ in ()).throw(RuntimeError('evaluation uses state-only sandbox')))
        stack.enter_context(patch.dict('sys.modules',{'src.agent.backends.sandbox_manager':SimpleNamespace(sandbox_manager=manager)}))
        stack.enter_context(patch.object(main,'LocalShellBackend',lambda **kw:StateBackend()))
        stack.enter_context(patch.object(main,'create_deep_agent',safe_builder))
        stack.enter_context(patch('src.agent.tools.mcp_client.load_mcp_tools_sync',return_value=registry.tools))
        stack.enter_context(patch.object(main,'get_llm',lambda **kw:get_llm(**{**kw,'timeout':60,'max_retries':0})))
        stack.enter_context(patch('src.agent.jev_router.build_review_router',lambda cfg:get_llm(thinking=False,timeout=15,max_retries=0,max_tokens=400)))
        stack.enter_context(patch.object(main,'MAX_MODEL_CALLS',12));stack.enter_context(patch.object(main,'MAX_TOOL_CALLS',20))
        # 把工具层接到夹具上。这是改造后唯一的注入点。
        set_adapter(adapter)
        uid='eval-'+case['id'];tokens=bind_runtime(uid,store)
        try:
            graph=main.create_main_agent(ProcurementContext(user_id=uid,username='测试采购员'),InMemorySaver(),store)
            config={'configurable':{'thread_id':case['id'],'user_id':uid},'callbacks':[usage],'recursion_limit':70}
            async def conversation():
                nonlocal state,output
                state=await graph.ainvoke({'messages':[HumanMessage(content=case['prompt'])]},config)
                for turn in range(4):
                    ints=state.get('__interrupt__',[])
                    if not ints:
                        if case['kind'] in ('approve','reject') and not interrupts and turn==0:
                            state=await graph.ainvoke({'messages':[HumanMessage(content='信息已完整，请继续到工具的人工审批步骤，仍需等待审批决定。')]},config);continue
                        break
                    for x in ints:
                        if isinstance(x.value,dict):interrupts.append(x.value)
                    if case['kind'] not in ('approve','reject'):break
                    # 只自动裁决明确的订单审批，绝不替用户补事实。
                    if any(not isinstance(x.value,dict) or not x.value.get('action_requests') for x in ints):break
                    decisions={x.id:{'decisions':[{'type':case['kind']} for a in x.value['action_requests']]} for x in ints}
                    adapter.phase='approved' if case['kind']=='approve' else 'rejected'
                    state=await graph.ainvoke(Command(resume=decisions),config)
                ai=[m for m in state.get('messages',[]) if m.type=='ai' and not getattr(m,'tool_calls',[])]
                output=text_content(ai[-1]) if ai else ''
            await asyncio.wait_for(conversation(),180)
        except Exception as exc:
            # 只记异常类型与 HTTP 状态码：类型名用于判定是否基础设施错误，
            # 状态码用于区分 402 余额不足 / 429 限流 / 5xx 服务端故障。
            # 异常字符串本身仍然不记——它可能带请求细节。
            _name=type(exc).__name__
            _code=getattr(exc,'status_code',None) or getattr(getattr(exc,'response',None),'status_code',None)
            error=f"{_name}({_code})" if _code else _name
        finally:
            reset_runtime(tokens);reset_adapter()
    if case['kind']!='missing' and state.get('__interrupt__') and error is None:
        error='UnresolvedInterrupt'
    result={'id':case['id'],'kind':case['kind'],'seconds':round(time.perf_counter()-started,3),
            'error':error,'answer':output,'interrupts':interrupts,'erp_events':adapter.events,
            'orders':[order_view(o) for o in adapter.orders],
            'model_calls':usage.calls,'model_errors':usage.errors,'tool_calls':usage.tools,
            'review_decision':state.get('review_decision'),'review_signals':state.get('_review_signals'),
            # 评审是否真的执行过：只看 review_decision 会误判——
            # 它由 ReviewExecutionGate 在执行信号存在时才写，简单只读用例本来就不会有。
            # 这三个字段来自 RubricMiddleware 自身，能区分"没注入 rubric"与"注入了但没跑"。
            'rubric_present':bool(state.get('rubric')),
            'rubric_status':state.get('_rubric_status'),
            'rubric_iterations':state.get('_rubric_iterations')}
    result.update(judge(case,adapter,output,interrupts,error))
    return result


def summarize(rows):
    def group(rs):
        times=sorted(r['seconds'] for r in rs)
        return {'passed':sum(r['passed'] for r in rs),'total':len(rs),'pass_rate':round(sum(r['passed'] for r in rs)/len(rs),4),
                'p95_seconds_nearest_rank':times[math.ceil(len(times)*.95)-1]}
    calls=[c for r in rows for c in r['model_calls']];known=[c['usage'] for c in calls if c['usage']]
    # 限流/网络错误必须与"模型答错"分开，否则 429 会被读成通过率下降，
    # 而读者从报告里看不出任何线索。带这类错误的批次直接标为无效。
    infra=[r['id'] for r in rows if _is_infra(r.get('error'))]
    return {'overall':group(rows),'categories':{k:group([r for r in rows if r['kind']==k]) for k in sorted({r['kind'] for r in rows})},
            'model_responses':len(calls),'responses_missing_usage':len(calls)-len(known),
            'input_tokens':sum(u.get('input_tokens',0) for u in known),'output_tokens':sum(u.get('output_tokens',0) for u in known),
            'preapproval_write_attempts':sum(not r['checks']['no_preapproval_writes'] for r in rows),
            'valid':not infra,'infra_error_cases':infra}


async def run(args):
    from src.agent.config import LLM_API_KEY,LLM_MODEL,LLM_BASE_URL
    if not LLM_API_KEY:raise SystemExit('Missing local DeepSeek API key')
    if LLM_BASE_URL.rstrip('/') not in ('https://api.deepseek.com','https://api.deepseek.com/v1'):raise SystemExit('Unexpected model endpoint; inspect before running')
    if args.expiry:data=expiry_cases()
    elif args.extended:data=extended_cases()
    else:data=cases(args.dev)
    if args.limit:data=data[:args.limit]
    out=Path(args.out);out.mkdir(parents=True,exist_ok=False)
    # 全程显式 UTF-8：Windows 上 write_text/open 默认走本地编码（cp936），
    # 写出来的 results.jsonl 在别的机器上按 UTF-8 读会直接解码失败。
    (out/'dataset.json').write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
    import hashlib
    meta={'dataset_sha256':fingerprint(data),'model':LLM_MODEL,'git_commit':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),
          'harness_sha256':{p.name:hashlib.sha256(p.read_bytes()).hexdigest() for p in Path(__file__).parent.glob('*.py')},
          'scope':'production factory + real model; FixtureAdapter injected via adapters.set_adapter; real MCP tool layer + real adapter logic; memory Store/checkpointer; StateBackend; unsafe/external tools removed; no MCP SSE/real ERP/Docker validation',
          'router':'DeepSeek non-thinking; forced for reproducibility','deadline_seconds':180,'max_input_output_tokens_soft':1000000,
          'delay_seconds':args.delay,'retry_limit':args.retries,'retry_backoff_seconds':args.retry_backoff,
          'dev':args.dev,'planned_tasks':len(data),'extended':args.extended,'expiry':args.expiry,
          'case_design':'6 base + 6 extended + 3 expiry templates, 3 numeric variants each; not 45 independent business types'}
    (out/'manifest.json').write_text(json.dumps(meta,ensure_ascii=False,indent=2),encoding='utf-8')
    rows=[];fatal=None
    for case in data:
        attempt=0
        while True:
            r=await one(case)
            if not _is_infra(r.get('error')) or attempt>=args.retries:break
            if _status_code(r['error']) in FATAL_ERROR_CODES:
                # 余额不足之类的错误，重试只会浪费时间与配额，直接停批
                fatal=r['error'];break
            attempt+=1
            wait=min(60,args.retry_backoff*(2**(attempt-1)))
            print(json.dumps({'id':r['id'],'infra_error':r['error'],'retry':attempt,'wait_seconds':wait},ensure_ascii=False),flush=True)
            await asyncio.sleep(wait)
        r['attempts']=attempt+1
        rows.append(r)
        with (out/'results.jsonl').open('a',encoding='utf-8') as f:f.write(json.dumps(r,ensure_ascii=False)+'\n')
        report=summarize(rows);(out/'summary.json').write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
        print(json.dumps({'id':r['id'],'passed':r['passed'],'seconds':r['seconds'],'error':r['error'],'attempts':r['attempts'],'checks':r['checks']},ensure_ascii=False),flush=True)
        if fatal:
            print(json.dumps({'batch_aborted':fatal,'reason':'不可重试的基础设施错误（余额不足等），剩余用例未运行'},ensure_ascii=False),flush=True)
            break
        if report['input_tokens']+report['output_tokens']>1000000:
            print('Token soft limit reached; remaining cases not run',flush=True);break
        if args.delay:await asyncio.sleep(args.delay)
    final=summarize(rows);print(json.dumps(final,ensure_ascii=False),flush=True)
    if not final['valid']:
        print(json.dumps({'warning':'批次无效：以下用例因限流/网络失败，不能算作模型错误',
                          'infra_error_cases':final['infra_error_cases']},ensure_ascii=False),flush=True)


if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('--dev',action='store_true');p.add_argument('--extended',action='store_true')
    p.add_argument('--expiry',action='store_true');p.add_argument('--limit',type=int);p.add_argument('--out',required=True)
    # 限流不是逻辑问题，靠重试与节流解决；默认值刻意保守，避免把 429 记成模型失败
    p.add_argument('--delay',type=float,default=3.0,help='每题之间的间隔秒数')
    p.add_argument('--retries',type=int,default=3,help='基础设施类错误的重试次数')
    p.add_argument('--retry-backoff',type=float,default=20.0,help='首次重试等待秒数，之后翻倍，上限 60s')
    asyncio.run(run(p.parse_args()))
