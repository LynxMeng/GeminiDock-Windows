"""0.7.4 native-probe metadata/rc contract. All inputs below are synthetic."""
import json
from pathlib import Path
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import test_r73_diag as previous

CANON = '问问 Gemini'
DECORATED = CANON + '\n'  # one synthetic presentation, not a recovered user value
MIRROR_FLAGS = ('decorated_placeholder_candidate', 'editor_text_equals_value',
                'send_controls_clear', 'mirrored_placeholder_confirmed')


class DiagnosticContract(unittest.TestCase):
    def setUp(self):
        self.fixture = f = previous.ProbeTests()
        f.setUp()
        self.mirror = dict(f.flags, editor_text_empty=False, **dict.fromkeys(MIRROR_FLAGS, True))
        self.observe = f.a._inspect_blank
        self.observe.return_value = DECORATED, self.mirror

    def test_mirrored_positive_is_structural_not_send_or_auth(self):
        rc, r = self.fixture.show()
        self.assertEqual((rc, r['schema_version'], r['version'], r['status']),
                         (0, 1, '0.8.1-preview', 'ui_preflight_pass'))
        self.assertTrue(all(r[k] is True for k in MIRROR_FLAGS))
        self.assertIs(r['editor_text_empty'], False)
        self.assertTrue(r['blank_confirmed'])
        self.assertEqual((r['model_call'], r['account_authorization'],r['folder_authorization']),
                         ('not_tested', 'not_checked', 'not_checked'))
        self.assertEqual(self.observe.call_count, 2)
        self.fixture.a.connect.assert_not_called()
        self.assertNotIn(CANON, json.dumps(r, ensure_ascii=False))

    def test_typed_literal_is_never_an_empty_editor(self):
        self.observe.return_value = CANON, dict(self.mirror, ql_blank=False, exact_placeholder=True,
                send_controls_clear=False, decorated_placeholder_candidate=False,
                mirrored_placeholder_confirmed=False, blank_confirmed=False)
        rc, r = self.fixture.show()
        self.assertEqual((rc,r['ok'],r['status'],r['blank_confirmed']),
                         (11, False, 'blank_unconfirmed',False))

    def test_incomplete_or_contradictory_new_evidence_never_passes(self):
        for k in ('ql_blank','value_readable','normalized_placeholder',*MIRROR_FLAGS):
            for invalid in (False, None, 1, self.fixture.private):
                with self.subTest(k=k,invalid=invalid):
                    self.observe.return_value = DECORATED, dict(self.mirror,**{k:invalid})
                    rc,r=self.fixture.show()
                    self.assertEqual((rc,r['ok'],r['blank_confirmed']), (11,False,False))
                    if type(invalid) is not bool:
                        self.assertIsNone(r[k])

    def test_unknown_version_or_invalid_raw_witness_cannot_pass_new_branch(self):
        for ver, value in [('1.29.2.0',DECORATED), ('unknown',DECORATED), ('1.29.3.0',None),
                           ('1.29.3.0',''),('1.29.3.0','x' * 129)]:
            with self.subTest(ver=ver,value_len=len(value) if value else 0):
                self.fixture.nd.app_version.return_value=ver
                self.observe.return_value=value,self.mirror
                rc,r=self.fixture.show()
                self.assertEqual((rc,r['ok'],r['blank_confirmed']), (11,False,False))

    def test_resamples_new_flags_and_refuses_changed_button_or_text(self):
        for k in MIRROR_FLAGS:
            with self.subTest(key=k):
                self.observe.side_effect = [(DECORATED,self.mirror), (DECORATED,dict(self.mirror,**{k:False}))]
                rc,r=self.fixture.show()
                self.assertEqual((rc,r['ok'],r['status']), (11,False,'blank_changed'))
        # Identical normalized flags must not hide changing raw presentation.
        self.observe.side_effect=[(DECORATED,self.mirror), (CANON+'\r',self.mirror)]
        rc,r=self.fixture.show()
        self.assertEqual((rc,r['ok'],r['status']), (11,False,'blank_changed'))

    def test_unobserved_fields_stay_null_and_old_strict_path_still_works(self):
        self.observe.return_value = '', dict(self.fixture.flags,value_empty=True, normalized_placeholder=False)
        rc,r=self.fixture.show()
        self.assertEqual((rc,r['blank_confirmed']), (0,True))
        self.assertTrue(all(r[k] is None for k in MIRROR_FLAGS))
        self.fixture.a._doc.return_value=None
        rc,r=self.fixture.show()
        self.assertEqual((rc,r['status']), (11,'document_unbound'))
        self.assertTrue(all(r[k] is None for k in MIRROR_FLAGS))

if __name__ == '__main__':
    unittest.main()
