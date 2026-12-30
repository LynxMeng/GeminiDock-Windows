"""No real paths. UI and local records are synthetic and independent."""
import json
import unittest
from dataclasses import replace
from unittest.mock import patch
from scripts import identity_ownership as o

A, B, C = "C:/Synthetic/A", "D:/Synthetic/B", "C:/Synthetic/C"
ROWS = {"one": {"userAlias":"user1", "mounted":[A,C]},
        "two": {"userAlias":"user2", "mounted":[B,C]}}


def frame(rows=ROWS, visible=(A,C)):
    return o.sample((1,2,3), "a@example.invalid", "user1", "one", rows, visible)


class Ownership(unittest.TestCase):
    def verify(self, item, code):
        result = o.report([item]*3)
        self.assertEqual(result, dict(status="BLOCKED", reason=code, authorized=False))
        self.assertNotIn("Synthetic", json.dumps(result))
        self.assertNotIn("user1", repr(item))

    def test_unique_still_blocked(self):
        self.verify(frame(visible=(C,A)), "UNIQUE_SET_CORRELATION")

    def test_inverted_grants(self):
        self.verify(frame(visible=(B,C)), "OTHER_OWNER")

    def test_same_grants_both(self):
        self.verify(frame(dict(ROWS, two=dict(userAlias="user2", mounted=[C,A]))), "MULTIPLE_OWNERS")

    def test_unique_combination_but_no_unique_path(self):
        rows = dict(ROWS, three=dict(userAlias="user3", mounted=[A]))
        self.verify(frame(rows), "NO_DISTINCT_GRANT")

    def test_empty_and_incomplete(self):
        self.verify(frame(visible=[]), "NO_VISIBLE_GRANTS")
        self.verify(frame(visible=[C]), "NO_EXACT_SET")
        self.verify(frame(visible=[A,C,B]), "NO_EXACT_SET")

    def test_changed_state(self):
        s = frame()
        for updates, code in ((dict(window=(1,2,4)), "WINDOW_CHANGED"),
                              (dict(address="b@example.invalid"), "WINDOW_ACCOUNT_CHANGED"),
                              (dict(key="two"), "OBSERVATION_CHANGED"),
                              (dict(visible=o.paths([A])), "OBSERVATION_CHANGED")):
            self.assertEqual(o.report([s,replace(s,**updates),s])["reason"], code)

    def test_alias_collision(self):
        with self.assertRaisesRegex(o.Inconclusive, "RECORD_NOT_UNIQUE"):
            frame(dict(ROWS, two=dict(userAlias="user1", mounted=[B])))

    def test_unsafe_paths(self):
        for value in ("A", "C:/", "//srv/share", "C:/../x", "D:/test.", "C:/a:b",
                      "C:/AUX", "C:/FOO~1", "D:/a//b", "file:///x", "C:/a "):
            with self.assertRaisesRegex(o.Inconclusive, "INVALID_PATH"):
                frame(visible=[value])

    def test_path_aliases(self):
        with self.assertRaisesRegex(o.Inconclusive, "DUPLICATE_PATH"):
            frame(visible=[A,A.lower()])
        self.verify(frame(visible=[A.lower(),C]), "NO_EXACT_SET")

    def test_no_io(self):
        with patch("builtins.open", side_effect=AssertionError), patch("os.stat", side_effect=AssertionError):
            self.verify(frame(), "UNIQUE_SET_CORRELATION")

    def test_unchanged_grants_cannot_detect_relabelled_address(self):
        # If the menu is itself stale, its equality cannot authenticate the account.
        self.verify(replace(frame(), address="b@example.invalid"), "UNIQUE_SET_CORRELATION")

    def test_challenge_selftest(self):
        self.assertEqual(o.synthetic_check(), dict(status="PASS", synthetic=True, checks=7,
                                                   passed=7, authorized=False))

    def test_simultaneous_other_change(self):
        rows = {"one":dict(userAlias="user1", mounted=[A,C,"D:/marker"]),
                "two":dict(userAlias="user2", mounted=[C])}
        with self.assertRaisesRegex(o.Inconclusive, "UNEXPECTED_RECORD_DELTA"):
            o.transition([frame()]*3, [frame(rows, [A,C,"D:/marker"])]*3, [frame()]*3, "D:/marker")

    def test_stale_menu_before_transition(self):
        old = [frame(visible=[B,C])]*3
        with self.assertRaisesRegex(o.Inconclusive, "BASELINE_MISMATCH"):
            o.transition(old, [frame()]*3, old, "D:/marker")

    def test_transition_window_restarted(self):
        old = [frame()]*3
        with self.assertRaisesRegex(o.Inconclusive, "WINDOW_CHANGED"):
            o.transition(old, [replace(frame(), window=(1,2,9))]*3, old, "D:/marker")
