import ast
import json
from pathlib import Path
import re
import unittest
from unittest.mock import Mock


SOURCE = Path(__file__).parents[1] / 'scripts/verify-clean-simulation.py'
TREE = ast.parse(SOURCE.read_text())


class InstallerWalQualificationTest(unittest.TestCase):
    def setUp(self):
        self.call = Mock()
        context = dict(json=json, re=re, call=self.call)
        nodes = [node for node in TREE.body if isinstance(node, ast.FunctionDef)
                 and node.name in {'common_image_qualification', 'wal_rotation_environment'}]
        exec(compile(ast.Module(body=nodes, type_ignores=[]), str(SOURCE), 'exec'), context)
        self.qualify = context['common_image_qualification']
        self.configure = context['wal_rotation_environment']
        self.digest = 'a' * 64
        self.labels = {'dc.common.jar.sha256': self.digest, 'dc.common.p0.sha256': self.digest}

    def test_legacy_image_remains_off(self):
        self.call.return_value = json.dumps(self.labels)
        self.assertEqual((self.digest, False), self.qualify('original'))

    def test_capability_requires_the_exact_physically_qualified_jar(self):
        self.labels['dc.common.wal.reclaim.p0.sha256'] = self.digest
        self.call.return_value = json.dumps(self.labels)
        self.assertEqual((self.digest, True), self.qualify('qualified'))
        self.labels['dc.common.wal.reclaim.p0.sha256'] = 'b' * 64
        self.call.return_value = json.dumps(self.labels)
        with self.assertRaisesRegex(RuntimeError, 'another Common JAR'):
            self.qualify('mismatched')

    def test_missing_or_invalid_physical_qualification_is_rejected(self):
        for labels in (None, {}, {**self.labels, 'dc.common.p0.sha256': 'b' * 64},
                       {**self.labels, 'dc.common.jar.sha256': 'not-a-digest'}):
            self.call.return_value = json.dumps(labels)
            with self.subTest(labels=labels), self.assertRaises(RuntimeError):
                self.qualify('unqualified')

    def test_existing_ack_and_heap_settings_are_preserved(self):
        settings = ['JAVA_OPTS=-Xmx3g', 'JAVA_TOOL_OPTIONS=-Dcommon.certified.clientAckPolicy=STRICT_QUORUM']
        self.assertEqual(settings, self.configure(settings, False))
        result = self.configure(settings, True)
        self.assertEqual(settings[0] + ' -Dcommon.strict.wal.rotationBytes=268435456', result[0])
        self.assertEqual(settings[1], result[1])
        self.assertEqual('JAVA_OPTS=-Xmx3g', settings[0])

    def test_duplicate_or_conflicting_options_are_rejected(self):
        for settings in ([], ['JAVA_OPTS=', 'JAVA_OPTS='],
                         ['JAVA_OPTS=-Dcommon.strict.wal.rotationBytes=0'],
                         ['JAVA_OPTS=', 'JAVA_TOOL_OPTIONS=-Dcommon.strict.wal.rotationBytes=1']):
            with self.subTest(settings=settings), self.assertRaises(RuntimeError):
                self.configure(settings, True)


if __name__ == '__main__':
    unittest.main()
