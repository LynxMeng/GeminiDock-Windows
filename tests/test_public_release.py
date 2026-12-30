"""Public distribution checks. No login, registry access, or provider calls."""
import ast
import json
from pathlib import Path
import re
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]
VERSION = '0.8.1-preview'


def source(path):
    return (ROOT/path).read_text(encoding='utf-8-sig')


def constant(path, name):
    for node in ast.parse(source(path)).body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], 'id', '') == name:
            return ast.literal_eval(node.value)
    raise AssertionError(name)


class Distribution(unittest.TestCase):
    def test_versions_and_launch(self):
        self.assertEqual(constant('geminidock.py','VERSION'), VERSION)
        self.assertEqual(constant('mcp_server.py','SERVER_INFO'), {'name':'geminidock-win','version':VERSION})
        self.assertEqual(constant('packaging/build.py','VERSION'), VERSION)
        self.assertIn('"DisplayVersion" "'+VERSION+'"',source('packaging/setup.nsi'))
        self.assertIn('desk.py',source('Start.cmd'))
        for f in ('Desktop.html','START-HERE.txt','README.md','README_CN.md','CHANGELOG.md'):
            self.assertIn(VERSION,source(f))

    def test_public_links(self):
        for f in ('README.md','README_CN.md','THIRD_PARTY.md'):
            for link in re.findall(r'\]\(([^)]+)\)',source(f)):
                if not link.startswith('https://'):
                    self.assertTrue((ROOT/link).is_file(),link)

    def test_mcp_examples(self):
        a=tomllib.loads(source('examples/codex-config.toml'))['mcp_servers']['geminidock-win']
        b=json.loads(source('examples/cursor-mcp.json'))['mcpServers']['geminidock-win']
        self.assertEqual((a['command'], a['args']), (b['command'],b['args']))
        self.assertEqual(a['args'][0],'-B')
        self.assertTrue(a['args'][1].endswith('/mcp_server.py'))
