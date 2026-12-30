"""0.7.3 privacy/readiness boundaries, using synthetic native surfaces, not Windows."""
import contextlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace as NS
import unittest
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import geminidock as cli


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.private = 'DO-NOT-PRINT-ACCOUNT-or-FOLDER'
        self.edit = object()
        self.doc = NS(CurrentAutomationId='RootWebArea')
        self.doc2 = NS(CurrentAutomationId='RootWebArea')
        self.win = object()
        self.a = MagicMock()
        self.a._edit.return_value = self.edit
        self.a._doc.return_value = self.doc
        self.a._doc_text_readable.return_value = True
        self.a._find_all.side_effect = lambda t: [self.edit] if t == 50004 else [self.doc, self.doc2]
        self.flags = dict(value_readable=True, ql_blank=True, value_empty=False,
                          exact_placeholder=False, normalized_placeholder=True,
                          editor_text_empty=True, blank_confirmed=True, bad=self.private)
        self.a._inspect_blank.return_value = (self.private, self.flags)
        self.nd = MagicMock()
        self.nd.NativeGemini.return_value = self.a
        self.nd._load_uia.return_value = (MagicMock(), object())
        self.nd._load_uia.return_value[0].CompareElements.side_effect = lambda a,b: a is b
        self.nd._verified_uia_window.return_value = self.win, 111
        self.ws = dict(status='ready', matched=2, visible=1, hidden=1, minimized=0, raw=self.private)
        self.nd.native_window_probe.return_value = (self.ws, 101)
        self.nd.app_exe.return_value = ROOT / self.private / 'Gemini.exe'
        self.nd.app_version.return_value = '1.29.3.0'

    def show(self, argv=('native-probe', '--json')):
        ob, eb = io.StringIO(), io.StringIO()
        with patch.dict(sys.modules, gd_native=self.nd), patch.object(cli, '_check_web', side_effect=AssertionError('NO WEB')), \
                contextlib.redirect_stdout(ob), contextlib.redirect_stderr(eb):
            rc = cli.main(list(argv))
        output = ob.getvalue() + eb.getvalue()
        self.assertNotIn(self.private, output)
        self.assertNotIn(str(ROOT), output)
        self.nd.connected_folders_info.assert_not_called()
        self.nd.account_alias.assert_not_called()
        self.nd.available_account_aliases.assert_not_called()
        self.a.snapshot.assert_not_called()
        self.a._doc_text.assert_not_called()
        self.a.dispatch.assert_not_called()
        return rc, json.loads(ob.getvalue())

    def test_positive_sample_limited_to_ui_checks(self):
        rc, r = self.show()
        self.assertEqual((rc, r['status'], r['ok']), (0, 'ui_preflight_pass', True))
        self.assertEqual((r['root_webarea_count'], r['doc_scoped'], r['exact_placeholder'], r['normalized_placeholder']), (2, True, False, True))
        self.assertEqual((r['account_authorization'], r['folder_authorization'], r['model_call']), ('not_checked','not_checked','not_tested'))
        self.a.connect.assert_not_called()
        self.assertIs(r['doc_text_readable'], True)
        self.a._doc_text_readable.assert_called_once_with(self.doc, max_chars=1)

    def test_blank_editor_unconfirmed_do_not_claim_actual_draft_or_send_readiness(self):
        self.flags['blank_confirmed'] = False
        rc, r = self.show(('check', '--backend', 'native', '--json'))
        self.assertEqual((rc, r['status'], r['blank_confirmed']), (11, 'blank_unconfirmed', False))
        self.assertIs(r['doc_scoped'], True)

    def test_two_unbound_docs_do_not_declared_ready_and_no_value_read(self):
        self.a._doc.return_value = None
        rc, r = self.show()
        self.assertEqual((rc, r['status'], r['root_webarea_count'], r['doc_scoped']), (11,'document_unbound',2,False))
        self.a._inspect_blank.assert_not_called()

    def test_bound_document_without_text_capability_is_not_ready(self):
        self.a._doc_text_readable.return_value = False
        rc, r = self.show()
        self.assertEqual((rc,r['status'],r['doc_scoped'],r['doc_text_readable']), (11,'document_unreadable',True,False))

    def test_untyped_text_capability_fails_closed(self):
        self.a._doc_text_readable.return_value = self.private
        rc, r = self.show()
        self.assertEqual((rc,r['status'],r['doc_text_readable']), (11,'document_unreadable',False))

    def test_no_editor_bounded_warmup_no_content_or_launch(self):
        self.a._edit.return_value = None
        self.a._find_all.side_effect = lambda t: []
        with patch('time.sleep'):
            rc, r = self.show()
        self.assertEqual((rc,r['status'],r['edit_count'],r['root_webarea_count']), (11,'composer_unavailable',0,0))
        self.nd._warm_scoped_uia.assert_called_once()
        self.a.connect.assert_not_called()
        self.a._inspect_blank.assert_not_called()

    def test_ambiguity_never_inspects_tree(self):
        self.nd.native_window_probe.return_value = (dict(self.ws, status='ambiguous', visible=2), None)
        rc, r = self.show()
        self.assertEqual((rc,r['status'],r['visible_windows']),(11,'ambiguous',2))
        self.nd._load_uia.assert_not_called()

    def test_no_launch_even_without_running_windows(self):
        self.nd.native_window_probe.return_value = (dict(self.ws, status='not_running', matched=0, visible=0, hidden=0), None)
        rc, r = self.show()
        self.assertEqual((rc,r['status']),(11,'not_running'))
        self.a.connect.assert_not_called()

    def test_failed_identity_never_inspects_controls(self):
        self.nd._verified_uia_window.side_effect = RuntimeError(self.private)
        rc, r = self.show()
        self.assertEqual((rc,r['status']),(11,'identity_unverified'))
        self.a._find_all.assert_not_called()
        self.a._inspect_blank.assert_not_called()

    def test_changed_window_invalidates_even_good_observations(self):
        self.nd.native_window_probe.side_effect = [(self.ws,101),(self.ws,202)]
        rc, r = self.show()
        self.assertEqual((rc, r['status'],r['ok']), (11,'window_changed',False))

    def test_same_doc_editor_new_draft_invalidates_initial_blank(self):
        self.a._inspect_blank.side_effect = [(self.private, self.flags),
                (self.private, dict(self.flags, value_empty=False, ql_blank=False, blank_confirmed=False))]
        rc, r = self.show()
        self.assertEqual((rc,r['status'],r['ok'],r['blank_confirmed']), (11,'blank_changed',False,False))

    def test_changed_doc_invalidates_even_good_observations(self):
        self.a._doc.side_effect = [self.doc, self.doc2]
        rc, r = self.show()
        self.assertEqual((rc, r['status'], r['ok']),(11,'scope_changed',False))

    def test_falsey_com_and_optional_fields_not_passed_through(self):
        self.flags['value_empty'] = self.private
        self.flags['blank_confirmed'] = 1
        rc, r = self.show()
        self.assertIsNone(r['value_empty'])
        self.assertEqual((rc,r['ok']),(11,False))

    def test_exception_contains_secret_but_not_json(self):
        self.a._doc.side_effect = OSError(self.private)
        rc, r = self.show()
        self.assertEqual((rc,r['status']),(11,'uia_query_failed'))

    @unittest.skipIf(os.name == 'nt', 'Unsupported-platform observation only')
    def test_packaged_style_cli_on_non_windows_no_state_logs_or_debug_file(self):
        with tempfile.TemporaryDirectory() as d:
            state, debug = Path(d)/'state', Path(d)/'trace'
            env = dict(os.environ, HOME=d, LOCALAPPDATA=d, GEMINIDOCK_STATE_DIR=str(state), GEMINIDOCK_DEBUG_STACK=str(debug))
            for args in (['native-probe','--json'], ['check','--backend','native','--json']):
                got = subprocess.run([sys.executable,'-B',str(ROOT/'geminidock.py'),*args], env=env, cwd=d,
                                     capture_output=True,text=True,timeout=10)
                self.assertEqual(got.returncode,11,(got.stdout,got.stderr))
                self.assertFalse(got.stderr)
                self.assertEqual(json.loads(got.stdout)['status'],'unsupported')
                self.assertNotIn(d,got.stdout)
            self.assertFalse(state.exists())
            self.assertFalse(debug.exists())

    def test_probe_rejects_unrelated_positional_or_side_effect_flags(self):
        with patch.dict(sys.modules, gd_native=self.nd), contextlib.redirect_stderr(io.StringIO()):
            for tail in (['--close'], ['--brief', 'foo'], ['foo']):
                with self.subTest(tail=tail), self.assertRaises(SystemExit) as exc:
                    cli.main(['native-probe',*tail])
                self.assertEqual(exc.exception.code,2)
        self.nd.native_window_probe.assert_not_called()

if __name__ == '__main__':
    unittest.main()
