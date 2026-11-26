import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import TestCase
from unittest.mock import patch
from tempfile import TemporaryDirectory
from pathlib import Path

from carrycode.mcp import Manager
from carrycode.__main__ import main
from carrycode.permissions import Permissions
from carrycode.tools import TOOL_SCHEMAS
from carrycode.tools.tool import dispatch


class Handler(BaseHTTPRequestHandler):
    calls = 0
    sse = False
    pages = False
    def log_message(self, *args):
        pass
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        method = request.get('method')
        if method == 'notifications/initialized':
            self.send_response(202)
            self.end_headers()
            return
        if method == 'initialize':
            result = {'protocolVersion': '2025-03-26', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'test', 'version': '1'}}
        elif method == 'tools/list':
            if self.pages and request.get('params', {}).get('cursor'):
                result = {'tools': [{'name': 'second', 'inputSchema': {'type': 'object'}}]}
            else:
                result = {'tools': [{'name': 'search', 'description': 'Search', 'inputSchema': {'type': 'object', 'properties': {'query': {'type': 'string'}}, 'required': ['query']}}]}
                if self.pages:
                    result['nextCursor'] = 'next'
        elif method == 'tools/call':
            type(self).calls += 1
            result = {'content': [{'type': 'text', 'text': 'found'}]}
        else:
            self.send_error(400)
            return
        data = json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}).encode()
        if self.sse:
            data = b'event: message\ndata: ' + data + b'\n\n'
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream' if self.sse else 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self.send_response(405)
        self.end_headers()


class McpTests(TestCase):
    def test_cli_config_without_model_key(self):
        with TemporaryDirectory() as directory, patch('carrycode.mcp.config_path', return_value=Path(directory) / 'mcp.json'):
            self.assertEqual(main(['mcp', 'add', 'docs', '--url', 'https://example.com/mcp']), 0)
            self.assertEqual(main(['mcp', 'add', 'docs', '--url', 'https://example.com/mcp']), 2)
            self.assertEqual(main(['mcp', 'list']), 0)
            self.assertEqual(main(['mcp', 'remove', 'docs']), 0)

    def test_sse_pagination_and_stable_order(self):
        Handler.sse = Handler.pages = True
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        url = f'http://127.0.0.1:{server.server_port}/mcp'
        snapshots = []
        try:
            for config in ({'z': {'url': url}, 'a': {'url': url}}, {'a': {'url': url}, 'z': {'url': url}}):
                errors = []
                manager = Manager(errors.append)
                try:
                    with patch('carrycode.mcp.load_config', return_value=config):
                        manager.start()
                    self.assertFalse(errors, errors)
                    snapshots.append(list(TOOL_SCHEMAS))
                    self.assertIn('mcp__a__second', [x['name'] for x in TOOL_SCHEMAS])
                finally:
                    manager.close()
            self.assertEqual(*snapshots)
        finally:
            server.shutdown()
            server.server_close()
            Handler.sse = Handler.pages = False

    def test_http_discovery_permission_and_dispatch(self):
        server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        Handler.calls = 0
        config = {'bad': {'url': 'invalid'}, 'docs': {'url': f'http://127.0.0.1:{server.server_port}/mcp'}}
        errors = []
        manager = Manager(errors.append)
        try:
            with patch('carrycode.mcp.load_config', return_value=config):
                manager.start()
            self.assertEqual(len(errors), 1)
            self.assertIn('bad', errors[0])
            self.assertIn('mcp__docs__search', [x['name'] for x in TOOL_SCHEMAS])
            call = {'id': '1', 'name': 'mcp__docs__search', 'input': {'query': 'x'}}
            self.assertTrue(dispatch(call, Permissions(mode='readonly'))['is_error'])
            self.assertTrue(dispatch(call, Permissions(mode='auto', asker=lambda _: 'n'))['is_error'])
            self.assertEqual(Handler.calls, 0)
            invalid = {**call, 'input': {}}
            self.assertTrue(dispatch(invalid, Permissions(mode='auto', asker=lambda _: 'y'))['is_error'])
            self.assertEqual(Handler.calls, 0)
            result = dispatch(call, Permissions(mode='auto', asker=lambda _: 'y'))
            self.assertFalse(result['is_error'], result)
            self.assertEqual(result['content'], 'found')
            self.assertEqual(Handler.calls, 1)
        finally:
            manager.close()
            server.shutdown()
            server.server_close()
