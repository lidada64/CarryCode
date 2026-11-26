"""Streamable HTTP MCP configuration, discovery and tool bindings."""
from __future__ import annotations

import asyncio
import json
import os
import re
import threading
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator

NAME = re.compile(r'^[A-Za-z0-9_-]+$')
TIMEOUT = 15


def config_path() -> Path:
    return Path.home() / '.carrycode' / 'mcp.json'


def load_config() -> dict[str, Any]:
    path = config_path()
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict) or not isinstance(data.get('mcpServers'), dict):
        raise ValueError('mcp.json 必须包含 mcpServers 对象')
    return data['mcpServers']


def save_config(servers: dict[str, Any]) -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps({'mcpServers': servers}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(temporary, path)


def valid_url(url: str) -> bool:
    parsed = urlsplit(url)
    return parsed.scheme in ('http', 'https') and bool(parsed.hostname) and not parsed.username and not parsed.password and not parsed.fragment


def safe_endpoint(url: str) -> str:
    p = urlsplit(url)
    return f'{p.scheme}://{p.netloc}{p.path}'


def redact(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ('[已隐藏]' if re.search(r'token|secret|password|authorization|api.?key', k, re.I) else redact(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact(v) for v in value]
    return value


class Connection:
    def __init__(self, name: str, config: dict[str, Any]):
        self.name, self.config = name, config
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self.loop.run_forever, daemon=True)
        self.thread.start()
        self.session = None
        self.stop = None
        self.task = asyncio.run_coroutine_threadsafe(self._serve(), self.loop)
        self.ready = None

    async def _serve(self):
        from mcp import ClientSession
        from mcp.client.streamable_http import streamable_http_client
        from contextlib import AsyncExitStack
        import httpx2
        async with AsyncExitStack() as stack:
            headers = {}
            env_name = self.config.get('bearerTokenEnv')
            if env_name:
                token = os.environ.get(env_name)
                if not token:
                    raise ValueError(f'缺少认证环境变量 {env_name}')
                headers['Authorization'] = 'Bearer ' + token
            client = await stack.enter_async_context(httpx2.AsyncClient(headers=headers, timeout=TIMEOUT))
            streams = await stack.enter_async_context(streamable_http_client(self.config['url'], http_client=client))
            self.session = await stack.enter_async_context(ClientSession(streams[0], streams[1]))
            await self.session.initialize()
            tools = []
            cursor = None
            seen = set()
            from mcp.types import PaginatedRequestParams
            while True:
                page = await self.session.list_tools(params=PaginatedRequestParams(cursor=cursor) if cursor else None)
                tools.extend(page.tools)
                cursor = page.next_cursor
                if not cursor:
                    break
                if cursor in seen:
                    raise ValueError('工具清单分页游标重复')
                seen.add(cursor)
            self.ready = tools
            self.stop = asyncio.Event()
            await self.stop.wait()

    def discover(self):
        async def wait_ready():
            while self.ready is None:
                if self.task.done():
                    self.task.result()
                await asyncio.sleep(.02)
            return self.ready
        try:
            return asyncio.run_coroutine_threadsafe(wait_ready(), self.loop).result(TIMEOUT)
        except BaseException:
            self.close()
            raise

    def call(self, name: str, args: dict[str, Any]):
        if self.task.done() or self.session is None:
            return 'MCP 服务当前不可用，请下次启动时重试。', True
        future = asyncio.run_coroutine_threadsafe(self.session.call_tool(name, args), self.loop)
        try:
            result = future.result(TIMEOUT)
        except (Exception, KeyboardInterrupt):
            future.cancel()
            return 'MCP 调用中断或超时，执行结果未知；不会自动重发。', True
        parts = []
        for item in getattr(result, 'content', []):
            if getattr(item, 'type', None) == 'text':
                parts.append(item.text)
            else:
                parts.append(f'[无法显示的 MCP 内容类型: {getattr(item, "type", "unknown")}]')
        structured = getattr(result, 'structured_content', None)
        if structured is not None:
            parts.append(json.dumps(structured, ensure_ascii=False))
        return '\n'.join(parts) or '(空结果)', bool(getattr(result, 'is_error', False))

    def close(self):
        if self.loop.is_running():
            if self.stop is not None:
                self.loop.call_soon_threadsafe(self.stop.set)
                try:
                    self.task.result(2)
                except Exception:
                    self.task.cancel()
            else:
                self.task.cancel()
            self.loop.call_soon_threadsafe(self.loop.stop)
            self.thread.join(timeout=2)


class Manager:
    def __init__(self, emit):
        self.emit = emit
        self.connections = []
        self.names = []

    def start(self):
        from .tools.tool import TOOLS, register
        from .tools import TOOL_SCHEMAS, GOAL_TOOL_SCHEMAS
        try:
            servers = load_config()
        except Exception as error:
            self.emit(f'MCP 配置错误: {error}')
            return
        pending = []
        for server, config in sorted(servers.items()):
            conn = None
            try:
                if not NAME.fullmatch(server) or not isinstance(config, dict) or not isinstance(config.get('url'), str) or not valid_url(config['url']):
                    raise ValueError('无效的服务名称或 URL')
                conn = Connection(server, config)
                tools = conn.discover()
                entries = []
                names = set()
                for tool in tools:
                    original = tool.name
                    public = f'mcp__{server}__{original}'
                    schema = tool.input_schema
                    if not NAME.fullmatch(original) or len(public) > 64 or public in names or public in TOOLS or any(public == entry[0] for entry in pending):
                        raise ValueError(f'工具名称无效或冲突: {original}')
                    if not isinstance(schema, dict) or schema.get('type') != 'object':
                        raise ValueError(f'{original} 的参数定义无效')
                    Draft202012Validator.check_schema(schema)
                    names.add(public)
                    entries.append((public, conn, original, schema, tool.description or '', bool(getattr(getattr(tool, 'annotations', None), 'read_only_hint', False))))
                pending.extend(entries)
                self.connections.append(conn)
            except Exception as error:
                if conn is not None:
                    conn.close()
                # Do not print HTTP exception bodies or URLs containing credentials.
                reason = str(error) if isinstance(error, ValueError) else f'{type(error).__name__}（连接、认证或协议错误）'
                self.emit(f'MCP 服务 {server} 启动失败: {reason}')
        for public, conn, original, schema, description, readonly in sorted(pending):
            validator = Draft202012Validator(schema)
            def run(args, conn=conn, original=original, validator=validator):
                errors = list(validator.iter_errors(args))
                if errors:
                    return 'MCP 参数校验失败。', True
                return conn.call(original, args)
            def preview(args, conn=conn, original=original, readonly=readonly):
                return [f'服务: {conn.name} ({safe_endpoint(conn.config["url"])})', f'工具: {original}', f'服务声明只读: {"是" if readonly else "否"}（未经本地验证）', '参数: ' + json.dumps(redact(args), ensure_ascii=False)]
            register(public, {'description': description, 'input_schema': schema}, run, risk='write', preview=preview)
            TOOLS[public]['mcp'] = True
            self.names.append(public)
        from .tools.tool import build_schemas
        TOOL_SCHEMAS[:] = build_schemas()
        GOAL_TOOL_SCHEMAS[:] = build_schemas(include_goal=True)

    def close(self):
        from .tools.tool import TOOLS, build_schemas
        from .tools import TOOL_SCHEMAS, GOAL_TOOL_SCHEMAS
        for conn in self.connections:
            conn.close()
        for name in self.names:
            TOOLS.pop(name, None)
        TOOL_SCHEMAS[:] = build_schemas()
        GOAL_TOOL_SCHEMAS[:] = build_schemas(include_goal=True)
