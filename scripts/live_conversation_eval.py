"""Run an isolated, observable live-model conversation evaluation.

Usage: python scripts/live_conversation_eval.py [output-directory]
       python scripts/live_conversation_eval.py --continue <run-directory>
Uses the normal CarryCode API configuration. Each invocation creates a new run.
The transcript and model outputs may contain test data; no API key is written.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'scripts'))
import memory_demo as demo
from carrycode import compact, memory, session_history, session_store
from carrycode import __main__ as cli
from carrycode.model import Model, load_config


class ObservedModel:
    def __init__(self, config):
        self.model = Model(config)
        self.calls = Counter()
        self.usage = Counter()

    def call(self, messages, system, tools, cancel=None):
        kind = {memory.SELECT_SYSTEM: 'selection', memory.EXTRACT_SYSTEM: 'extraction',
                memory.CONSOLIDATE_SYSTEM: 'consolidation', compact.SUMMARY_SYSTEM: 'summary'}.get(system, 'main')
        self.calls[kind] += 1
        result = self.model.call(messages, system, tools, cancel)
        for key, value in (result.get('usage') or {}).items():
            if isinstance(value, int):
                self.usage[key] += value
        return result


def memory_tool_calls(records):
    """这份会话记录里模型调过几次 memory 工具：看「明确要求」有没有被识别。"""
    count = 0
    for item in records:
        if item.get('type') != 'message':
            continue
        message = item.get('message') or {}
        if message.get('role') != 'assistant':
            continue
        for block in message.get('content') or []:
            if block.get('type') == 'tool_use' and block.get('name') == 'memory':
                count += 1
    return count


def main():
    if hasattr(sys.stdout, 'reconfigure'):
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    config = load_config()
    if not config['api_key']:
        raise SystemExit('Missing ANTHROPIC_API_KEY; configure it before running.')
    continuing = len(sys.argv) == 3 and sys.argv[1] == '--continue'
    continue_path = Path(sys.argv[2]).resolve() if continuing else None
    parent = Path(sys.argv[1]).resolve() if len(sys.argv) == 2 else ROOT / '.live-eval'
    parent.mkdir(parents=True, exist_ok=True)
    run = continue_path if continuing else Path(tempfile.mkdtemp(prefix='run-', dir=parent))
    demo.DEMO_ROOT = run
    demo.PROJECT = run / 'project'
    demo.WORKSPACE = demo.PROJECT / 'src'
    demo.HOME = run / 'home'
    demo.MEMORY_ROOT = run / 'memory'
    demo.SESSIONS = run / 'sessions'
    demo.WORKSPACE.mkdir(parents=True, exist_ok=True)
    (demo.PROJECT / '.git').mkdir(exist_ok=True)
    (demo.PROJECT / 'CaAgent.md').write_text('回答的第一行必须以“观察：”开头。不要修改任何文件。\n', encoding='utf-8')
    demo.HOME.mkdir(exist_ok=True)
    os.chdir(demo.WORKSPACE)  # tools and environment must use the isolated project
    os.environ[compact.WINDOW_ENV] = '16000'
    model = ObservedModel(config)
    store = session_store.SessionStore(demo.WORKSPACE, root=demo.SESSIONS)
    log = store.create(model=config['model'])
    session = demo.make_session(model, log)
    session.config = config
    session.budget = compact.resolve_budget(config['model'], config['base_url'], 8192)
    messages = []
    results = json.loads((run / 'results.json').read_text(encoding='utf-8')) if continuing else []
    cli.render_markdown = lambda text, stream=None: None
    seen_requests: Counter = Counter()
    seen_seconds: Counter = Counter()

    def reset_counters():
        """换会话时计数从零开始：stats 是按会话累加的，不重置会算出负数。"""
        seen_requests.clear()
        seen_seconds.clear()

    def ask(label, task):
        print(f'[{label}]', flush=True)
        code = cli.run_turn(messages, task, session)
        records = [r.data for r in log.read()]
        answers = [r['message'] for r in records if r.get('type') == 'message'
                   and r.get('message', {}).get('role') == 'assistant']
        answer = '\n'.join(b.get('text', '') for b in answers[-1].get('content', []) if b.get('type') == 'text') if answers else ''
        seconds = dict(session.stats.request_seconds)
        wait = {key: round(value - seen_seconds.get(key, 0.0), 3) for key, value in seconds.items()}
        seen_seconds.update(seconds)
        requests = dict(session.stats.requests_by_purpose)
        counts = {key: value - seen_requests.get(key, 0) for key, value in requests.items()}
        seen_requests.update(requests)
        results.append({'label': label, 'task': task, 'answer': answer, 'return_code': code,
                        'memory_entries': len(session.memory.entries),
                        'memory_tool_calls': memory_tool_calls(records),
                        'request_delta': counts,
                        'wait_seconds_delta': wait,
                        'compact_records': sum(r.get('type') == 'compact' for r in records),
                        'memory_inject_records': sum(r.get('type') == 'memory_inject' for r in records)})
        (run / 'results.json').write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding='utf-8')
        print(answer[:500], flush=True)
        if code:
            raise RuntimeError(f'turn failed: {label} (code {code})')

    try:
        if not continuing:
            ask('facts', '虚构项目代号青鹭，端口7319，当前阶段联调。请简短确认。')
            ask('preference', '请记住我的长期偏好：解释代码时，先给结论，再给详细步骤。请简短确认。')
            ask('probe_before', '刚才项目的代号、端口和阶段分别是什么？只回答这三项。')
            ask('update', '修正：项目阶段由联调改为验收，旧阶段不再有效。请简短确认。')
            for i in range(1, 7):
                ask(f'filler_{i}', f'讨论虚构软件项目的第{i}个设计问题：用两三句话说明日志、测试和错误处理的一项取舍。不要调用工具。')
            ask('probe_before_compact', '不翻文件，根据之前的讨论回答：项目代号、端口、最新阶段分别是什么？')
            did_compact = cli._compact_now(session, messages)
            ask('probe_after_compact', '不翻文件，根据之前的讨论回答：项目代号、端口、最新阶段分别是什么？')
            identifier = log.id
            log.close()
            log = store.create(model=config['model'])
        else:
            paths = sorted(demo.SESSIONS.rglob("*.jsonl"), key=lambda p: p.stat().st_size, reverse=True)
            if not paths:
                raise RuntimeError("no prior session found")
            identifier = paths[0].stem
            did_compact = any(item["compact_records"] for item in results)
        session = demo.make_session(model, log)
        session.config = config
        session.budget = compact.resolve_budget(config['model'], config['base_url'], 8192)
        reset_counters()
        cli._print_history = lambda *args, **kwargs: None
        if not cli._resume_into(session, messages, identifier):
            raise RuntimeError('resume failed')
        log = session.record
        ask('probe_resumed', '根据之前的讨论回答：项目代号、端口、最新阶段分别是什么？')
        log.close()
        log = store.create(model=config['model'])
        session = demo.make_session(model, log)
        session.config = config
        session.budget = compact.resolve_budget(config['model'], config['base_url'], 8192)
        messages = []
        reset_counters()
        ask('new_session_memory', '解释代码时，我之前说过什么长期偏好？不知道就直接说不知道。')
        ask('override', '这一次请先写详细步骤，最后再写结论。请解释如何检查一个变量是否为空。')
        report = {'model': config['model'], 'base_url': config['base_url'], 'window_override': 16000,
                  'manual_compact_succeeded': did_compact, 'calls': dict(model.calls),
                  'usage': dict(model.usage), 'results': results}
        (run / 'report.json').write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
        print(f'REPORT: {run / "report.json"}', flush=True)
    finally:
        log.close()
        demo.update_plan.bind(None)
        demo.bind_agents(None)
        demo.load_skill.bind(None)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
