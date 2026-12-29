"""Clipline for AI agents: one command per step, JSON on standard output, and the same commands as an MCP server."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import sys


def parser():
    from native.agent.commands import COMMANDS
    root = argparse.ArgumentParser(prog='clipline-agent', description=__doc__)
    root.add_argument('--workspace', help='Library folder. The default is the library of the Clipline app.')
    commands = root.add_subparsers(dest='command', required=True, metavar='command')
    for command in COMMANDS.values():
        sub = commands.add_parser(command.name, help=command.description, description=command.description)
        positional = POSITIONAL.get(command.name, ())
        for name, spec in command.params.items():
            many = spec['type'] == 'array'
            options = {'help': spec['description'].replace('%', '%%')}
            if spec['type'] == 'boolean':
                sub.add_argument('--' + name.replace('_', '-'), action='store_true', default=None, dest=name, **options)
                continue
            options['type'] = {'integer': int, 'number': float}.get(spec['type'], str)
            choices = spec.get('enum') or spec.get('items', {}).get('enum')
            if choices:
                options['choices'] = choices
            if name in positional:
                needed = name in command.required or name == 'action'
                sub.add_argument(name, nargs=('+' if needed else '*') if many else None if needed else '?', **options)
            else:
                sub.add_argument('--' + name.replace('_', '-'), dest=name, required=name in command.required,
                                 **({'action': 'extend', 'nargs': '+'} if many else {}), **options)
        if command.job:
            sub.add_argument('--no-wait', action='store_true', help='Return the job id at once.')
            sub.add_argument('--wait', type=float, help='Wait at most this many seconds. The default is until the job ends.')
    commands.add_parser('mcp', help='Serve the commands as MCP tools over standard input and output.')
    run = commands.add_parser('run-job')
    run.add_argument('job')
    commands._choices_actions = [action for action in commands._choices_actions if action.dest != 'run-job']
    return root


POSITIONAL = {
    'import': ('source',), 'transcript': ('source',), 'find-moments': ('source',), 'create-moment': ('source',), 'create-kit': ('source',),
    'show-moment': ('moment',), 'edit-moment': ('moment',), 'captions': ('moment',), 'export': ('moments',),
    'check-export': ('files',), 'make-clips': ('source',), 'show-run': ('run',), 'change-clip': ('run', 'clip'),
    'job': ('action', 'job'), 'setup': ('part',), 'vods': ('vod',)}


def show(value):
    print(json.dumps(value, ensure_ascii=False, indent=2 if sys.stdout.isatty() else None), flush=True)


def main(argv=None):
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None:
            stream.reconfigure(encoding='utf-8', errors='replace')
    from native.agent.errors import describe
    args = vars(parser().parse_args(argv))
    name, workspace = args.pop('command'), args.pop('workspace')
    if name == 'mcp':
        from native.agent.mcp_server import serve
        serve(workspace)
        return 0
    from native.agent.commands import COMMANDS, execute
    from native.agent.studio import Studio

    def work():
        studio = Studio(workspace)
        if name == 'run-job':
            from native.agent.jobs import Jobs
            Jobs(studio.directory).run(args['job'], lambda command, params, context: COMMANDS[command].run(studio, params, context))
            return None
        no_wait, wait = args.pop('no_wait', False), args.pop('wait', None)
        params = {key: value for key, value in args.items() if value not in (None, [])}
        return execute(studio, name, params, wait=0 if no_wait else wait,
                       on_progress=lambda view: print(json.dumps({'job': view['job'], **view['progress']}, ensure_ascii=False),
                                                      file=sys.stderr, flush=True))
    try:
        with ThreadPoolExecutor(1) as pool:  # The services refuse the main thread.
            value = pool.submit(work).result()
    except Exception as error:
        show({'error': describe(error).as_dict()})
        return 1
    if value is not None:
        show(value)
    return 1 if isinstance(value, dict) and value.get('state') in ('failed', 'cancelled', 'interrupted') else 0


if __name__ == '__main__':
    raise SystemExit(main())
