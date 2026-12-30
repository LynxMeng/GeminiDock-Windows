"""Synthetic raw UIA trees; no live Gemini/Windows, no credentials or input."""
import contextlib
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from types import SimpleNamespace as NS
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gd_native as native


class Node:
    def __init__(self, typ=50026, parent=None, *, auto="", cls="", name="", text="", pid=31):
        self.CurrentControlType, self.CurrentAutomationId, self.CurrentClassName = typ, auto, cls
        self.CurrentIsEnabled, self.CurrentIsOffscreen, self.CurrentProcessId = True, False, pid
        self.CurrentName, self.text, self.reads = name, text, 0
        self.parent, self.children = parent, []
        if parent:
            parent.children.append(self)

    def FindAll(self, scope, cond):
        def descendants(el):
            for child in el.children:
                yield child
                yield from descendants(child)
        items = [x for x in descendants(self) if cond == '*' or x.CurrentControlType == cond]
        return NS(Length=len(items), GetElement=items.__getitem__)

    def GetCurrentPattern(self, kind):
        if kind != 10014: raise RuntimeError('not provided by fixture')
        def read(limit):
            self.reads += 1
            return self.text if limit < 0 else self.text[:limit]
        return NS(QueryInterface=lambda *_: NS(DocumentRange=NS(GetText=read)))


class DocumentScope(unittest.TestCase):
    def setUp(self):
        self.pid = patch.object(native, '_window_pid', return_value=31).start()
        self.unique = patch.object(native, 'find_main_window', return_value=81).start()
        self.addCleanup(patch.stopall)
        self.g = g = object.__new__(native.NativeGemini)
        self.win = g.win = Node(50032)
        g.hwnd, g.pid, g._verified_exe = 81, 31, Path('synthetic.exe')
        self.aroot = Node(50030, self.win, auto='RootWebArea', name='Google Gemini', text='A')
        self.broot = Node(50030, self.win, auto='RootWebArea', name='other', text='B')
        self.edit = Node(50004, self.aroot, cls='ql-editor')
        g.UIA = NS(TreeScope_Descendants=4, UIA_ControlTypePropertyId=30003, IUIAutomationTextPattern=10014)
        g.uia = NS(CompareElements=lambda a,b: a is b, CreatePropertyCondition=lambda prop,val: val,
                   ElementFromHandle=lambda _: self.win, CreateTrueCondition=lambda:'*',
                   RawViewWalker=NS(GetParentElement=lambda el: el.parent))
        self.g.log = Mock()

    def test_sibling_roots_resolve_using_editor_not_enumeration_order(self):
        for children in ([self.broot, self.aroot], [self.aroot, self.broot]):
            self.win.children[:] = children
            self.assertIs(self.g._doc(), self.aroot)
            self.assertEqual(self.g._doc_text(), ('Google Gemini', 'A'))
        self.assertEqual(self.broot.reads, 0)

    def test_nested_ancestors_select_nearest_leaf_not_outer(self):
        self.win.children.remove(self.aroot)
        self.aroot.parent = self.broot
        self.broot.children.append(self.aroot)
        self.assertIs(self.g._doc(), self.aroot)

    def test_editor_inside_outer_with_child_doc_unsafe_even_unknown_child_id(self):
        self.win.children.remove(self.broot)
        self.broot.parent = self.aroot
        self.aroot.children.append(self.broot)
        for key in ('RootWebArea','unknown'):
            self.broot.CurrentAutomationId = key
            self.assertIsNone(self.g._doc())
            self.assertEqual(self.g._doc_text(), ('',''))
        self.assertEqual(self.aroot.reads, 0)

    def test_detached_editor_hidden_editor_or_foreign_pid_refused(self):
        self.win.children.remove(self.broot)  # even a single result must be positively bound
        for key, v in [('parent', Node()), ('CurrentIsOffscreen', True), ('CurrentIsEnabled', False),
                       ('CurrentProcessId', 81)]:
            orig = getattr(self.edit, key)
            setattr(self.edit, key, v)
            self.assertIsNone(self.g._doc(), key)
            setattr(self.edit, key, orig)
        self.aroot.CurrentProcessId = 99
        self.assertIsNone(self.g._doc())

    def test_incomplete_root_chain_and_ambiguous_editor(self):
        other = Node(50004, self.broot, cls='ql-editor')
        self.assertIsNone(self.g._doc())
        self.broot.children.remove(other)
        self.aroot.parent = Node()
        self.assertIsNone(self.g._doc())

    def test_handles_are_revalidated(self):
        self.win.children.remove(self.broot)
        self.pid.return_value = 0
        self.assertIsNone(self.g._doc())
        self.pid.return_value = 31
        self.g.uia.ElementFromHandle = lambda _: Node()
        self.assertIsNone(self.g._doc())

    def test_action_controls_are_scoped_and_document_change_revokes_reads(self):
        Node(50000, self.broot, name='Send')
        Node(50005, self.broot, name='New chat')
        correct = Node(50000, self.aroot, name='Send')
        self.assertEqual(self.g._buttons(), [('Send',correct)])
        self.assertEqual(self.g._links(), [])
        self.g._bound_doc = self.aroot
        self.g._bound_marker = ''
        with patch.object(native, '_verified_process',return_value=True):
            self.assertTrue(self.g._same_context(''))
            self.aroot.children.remove(self.edit); self.edit.parent = self.broot; self.broot.children.append(self.edit)
            self.assertIs(self.g._doc(), self.broot)
            self.assertFalse(self.g._same_context(''))
            with self.assertRaises(native.ConvNotFound):
                self.g._adjacent_answer(self.aroot,'marker')

    def test_another_window_now_ambiguous_revokes_context(self):
        self.g._bound_doc = self.aroot
        self.g._bound_marker = ''
        self.unique.side_effect = native.PageNotReady('ambiguous')
        with patch.object(native, '_verified_process',return_value=True):
            self.assertFalse(self.g._same_context(''))
            with self.assertRaises(native.PageNotReady):
                self.g.new_chat()

    def test_reparented_foreign_or_disabled_new_chat_control_not_actionable(self):
        good = Node(50000, self.aroot, name='New chat')
        self.assertTrue(self.g._action_in_doc(good,self.aroot))
        for field, value in [('parent',self.broot),('CurrentIsOffscreen',True),('CurrentIsEnabled',False),('CurrentProcessId',32)]:
            old = getattr(good,field)
            setattr(good,field,value)
            self.assertFalse(self.g._action_in_doc(good,self.aroot))
            setattr(good,field,old)

    def test_new_chat_and_submit_before_any_focus_on_unresolved_scope(self):
        self.win.children.remove(self.broot); self.edit.parent = None
        self.g._temporarily_visible = Mock(return_value=contextlib.nullcontext())
        self.g._invoke, self.g._focus_window = Mock(), Mock()
        with self.assertRaises(native.PageNotReady):
            self.g.new_chat(timeout=.1)
        self.g._temporarily_visible.assert_not_called()
        self.g._invoke.assert_not_called()
        self.g._bound_marker = ''
        self.g._bound_doc = self.aroot
        with self.assertRaises(native.PageNotReady):
            self.g._submit('synthetic',lambda *_:None)
        self.g._focus_window.assert_not_called()

    def test_file_task_never_reads_or_returns_existing_done_if_document_switches(self):
        self.g._submit = Mock()  # stand-in for an already confirmed synthetic dispatch
        self.g._bound_doc = self.broot
        with tempfile.TemporaryDirectory() as tmp:
            result = Path(tmp)/"synthetic.md"
            result.write_text("private fixture\nDONE", encoding="utf8")
            with patch.object(Path, "read_text", side_effect=AssertionError("must not read")):
                with self.assertRaises(native.ConvNotFound):
                    self.g.ask_task("simulated", result, marker="fixture", timeout_sec=.25, poll_sec=.01)

    def test_capability_probe_is_bounded_boolean_and_never_reads_another_root(self):
        self.aroot.text = 'unlogged synthetic document'
        self.assertIs(self.g._doc_text_readable(self.aroot, max_chars=0), True)
        self.assertIs(self.g._doc_text_readable(self.aroot, max_chars=1), True)
        self.assertFalse(self.g._doc_text_readable(self.aroot, max_chars=-1))
        self.assertFalse(self.g._doc_text_readable(self.broot))
        self.assertEqual((self.aroot.reads,self.broot.reads),(2,0))

    def test_same_editor_moved_during_scope_resolution(self):
        original = self.g._edit
        calls = 0
        def changed():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.aroot.children.remove(self.edit)
                self.edit.parent = self.broot
                self.broot.children.append(self.edit)
            return original()
        self.g._edit = changed
        self.assertIsNone(self.g._doc())

    def test_unreadable_bound_root_blocks_before_focus_or_keys(self):
        self.g._bound_marker = ''
        self.g._bound_doc = self.aroot
        self.aroot.GetCurrentPattern = Mock(side_effect=RuntimeError('stale provider'))
        self.g.snapshot = Mock(return_value={'blank':True,'stop':False})
        self.g._focus_window = Mock()
        with patch.object(native, '_verified_process', return_value=True):
            with self.assertRaises(native.PageNotReady):
                self.g._submit('synthetic',lambda *_:None)
        self.g._focus_window.assert_not_called()

    def test_document_swap_during_text_read_returns_no_text(self):
        self.win.children.remove(self.broot)
        original = self.aroot.GetCurrentPattern
        def swap(i):
            self.edit.parent = None
            return original(i)
        self.aroot.GetCurrentPattern = swap
        self.assertEqual(self.g._doc_text(), ('',''))

if __name__ == '__main__': unittest.main()
