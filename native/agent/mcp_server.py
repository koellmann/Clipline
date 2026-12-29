"""MCP over stdio: the commands as tools. One JSON message per line, nothing else on standard output."""
from concurrent.futures import ThreadPoolExecutor
import json
import sys
import threading

from native.agent.commands import COMMANDS, execute
from native.agent.errors import AgentError, describe
from native.agent.studio import Studio

PROTOCOLS = ('2025-06-18', '2025-03-26', '2024-11-05')
WAIT_SECONDS = 25
INSTRUCTIONS = (
    'Clipline turns recordings and Twitch VOD ranges into finished clips on this computer. It never publishes. '
    'Start with status. For ideas, clips lists the Twitch clips of the creator, and import gets one with the footage around it: '
    'use preview first for a long range. make-clips does the whole chain. For your own choices use find-moments, create-moment, edit-moment, '
    'captions, export and check-export. Long work returns a job id after a short wait: call job with that id and wait_seconds '
    'until its state is completed or failed. An error has a code, a message and the next step. When the creator says how clips '
    'must always be, save it with preferences or create-kit. Show a finished clip before anybody posts it.')


def tools():
    return [{'name': command.name.replace('-', '_'), 'description': command.description, 'inputSchema': command.schema(),
             'annotations': {'readOnlyHint': not command.writes, 'openWorldHint': command.name in ('clips', 'vods', 'import', 'setup')}}
            for command in COMMANDS.values()]


class Server:
    def __init__(self, workspace, output):
        self.workspace, self.output, self.lock = workspace, output, threading.Lock()

    def send(self, message):
        with self.lock:
            self.output.write(json.dumps(message, ensure_ascii=False) + '\n')
            self.output.flush()

    def call(self, params):
        name, arguments = params.get('name'), params.get('arguments') or {}
        try:
            command = COMMANDS.get(str(name).replace('_', '-'))
            if command is None or not isinstance(arguments, dict):
                raise AgentError('UNKNOWN_COMMAND', f'There is no tool "{name}".', 'List the tools again.')
            wait = arguments.pop('wait_seconds', WAIT_SECONDS) if command.job else None
            if command.job and type(wait) not in (int, float):
                raise AgentError('BAD_PARAMETER', '"wait_seconds" must be a number.')
            value = execute(Studio(self.workspace), command.name, arguments, wait=wait)
            failed = isinstance(value, dict) and 'error' in value
        except Exception as error:
            value, failed = {'error': describe(error).as_dict()}, True
        return {'content': [{'type': 'text', 'text': json.dumps(value, ensure_ascii=False)}],
                'structuredContent': value, 'isError': failed}

    def answer(self, request):
        method, params = request.get('method'), request.get('params') or {}
        if method == 'initialize':
            asked = params.get('protocolVersion')
            return {'protocolVersion': asked if asked in PROTOCOLS else PROTOCOLS[0], 'capabilities': {'tools': {}},
                    'serverInfo': {'name': 'clipline', 'version': '1.0'}, 'instructions': INSTRUCTIONS}
        if method == 'ping':
            return {}
        if method == 'tools/list':
            return {'tools': tools()}
        if method == 'tools/call':
            return self.call(params)
        raise LookupError(method)

    def handle(self, request):
        try:
            reply = {'result': self.answer(request)}
        except LookupError:
            reply = {'error': {'code': -32601, 'message': f'Unknown method: {request.get("method")}'}}
        except Exception as error:
            reply = {'error': {'code': -32603, 'message': str(error) or type(error).__name__}}
        self.send({'jsonrpc': '2.0', 'id': request['id'], **reply})


def serve(workspace, source=None, output=None):
    source, output = source or sys.stdin, output or sys.stdout
    server = Server(workspace, output)
    with ThreadPoolExecutor(8) as pool:
        for line in source:
            if not line.strip():
                continue
            try:
                request = json.loads(line)
            except ValueError:
                server.send({'jsonrpc': '2.0', 'id': None, 'error': {'code': -32700, 'message': 'This line is not JSON.'}})
                continue
            if isinstance(request, dict) and 'id' in request and 'method' in request:
                pool.submit(server.handle, request)
