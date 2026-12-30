"""0.7.2 regressions. All processes, UIA nodes, versions and transcripts are synthetic."""
import os
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gd_native as native

MARK = "任务 ID：demo"
PROMPT = "只返回合成结果\n" + MARK + "\nTEST"
LANG = [("你说", "Gemini 说", "答得好", "答得不好"), ("You said", "Gemini said", "Good response", "Bad response")]


class Node:
    def __init__(self, cls="", text="", parent=None, kind="node"):
        self.CurrentClassName = cls
        self.CurrentName = text
        self.kind = kind
        self.parent = parent
        self.children = []
        if parent is not None:
            parent.children.append(self)

    def FindAll(self, scope, condition):
        def subtree(node):
            for child in node.children:
                yield child
                yield from subtree(child)
        items = [n for n in subtree(self) if condition == "any" or n.kind == "button"]
        return NS(Length=len(items), GetElement=items.__getitem__)

    def GetCurrentPattern(self, ident):
        raise RuntimeError("Synthetic name only")


def walk_next(e):
    children = e.parent.children
    index = children.index(e) + 1
    return children[index] if index < len(children) else None


def actor():
    gem = object.__new__(native.NativeGemini)
    gem.UIA = NS(TreeScope_Descendants=4, UIA_ControlTypePropertyId=30003, IUIAutomationTogglePattern=10015)
    gem.uia = NS(RawViewWalker=NS(GetParentElement=lambda e: e.parent, GetNextSiblingElement=walk_next),
                 CreateTrueCondition=lambda: "any", CreatePropertyCondition=lambda *a: "buttons",
                 CompareElements=lambda a, b: a is b)
    doc = Node(text="SYNTHETIC - Google Gemini")
    gem._bound_doc = doc
    gem._doc = Mock(return_value=doc)
    gem.log = Mock()
    gem._finish_wait = Mock()
    gem._same_context = Mock(return_value=True)
    return gem, doc


def turn(parent, lang=LANG[0], prompt=PROMPT, text="FIRST", projected=True, terminal=True):
    user = Node("user-query", prompt, parent)
    if projected:
        Node("query-text", prompt, user)
    response = Node("model-response", text, parent)
    if projected:
        Node("message-content", text, response)
    if terminal:
        for label in lang[2:]:
            Node("", label, response, "button")
    return response


class NativeTurns(unittest.TestCase):
    def test_original_bilingual_and_two_turn_probe(self):
        for user, heading, _, _ in LANG:
            with self.subTest(heading=heading):
                first = f"{MARK}\n{heading}\nAnswer"
                self.assertEqual(native._reply_after_marker(first, MARK), (True, "Answer"))
                self.assertEqual(native.extract_last_answer(first), "Answer")
                self.assertEqual(native._reply_after_marker(first + f"\n{user}\nNEXT\n{heading}\nSECOND", MARK), (False, ""))
                self.assertEqual(native._reply_after_marker(f"{heading}\n{MARK}\n{heading}\nSECOND", MARK), (False, ""))
                self.assertEqual(native._reply_after_marker(first.replace(MARK, MARK + "-sibling"), MARK), (False, ""))

    def test_scoped_reply_exact_prompt_in_either_locale(self):
        for lang in LANG:
            gem, doc = actor()
            turn(doc, lang, "previous", "previous answer")
            root = turn(doc, lang)
            self.assertEqual(gem._adjacent_answer(doc, MARK, PROMPT), (root, "FIRST"))
            self.assertTrue(gem._has_terminal_controls(root))
            self.assertTrue(gem._has_user_marker(MARK))
            with self.assertRaises(native.ConvNotFound):
                gem._adjacent_answer(doc, MARK, PROMPT + " DIFFERENT")

    def test_extra_user_or_duplicate_marker(self):
        for extra in ("NEXT QUESTION", PROMPT):
            gem, doc = actor()
            turn(doc)
            turn(doc, prompt=extra, text="SECOND")
            self.assertFalse(gem._has_user_marker(MARK))
            with self.assertRaises(native.ConvNotFound):
                gem._adjacent_answer(doc, MARK, PROMPT)

    def test_rejects_extra_reply_unknown_sibling_or_unrelated_parent(self):
        for fault in ("reply", "unknown", "parent", "nested", "mixedroles", "bodyquote"):
            with self.subTest(fault=fault):
                gem, doc = actor()
                parent = Node("user-query", "outer", doc) if fault == "nested" else doc
                reply = turn(parent, projected=False, text="FIRST\nYou said\nNEXT" if fault == "bodyquote" else "FIRST")
                if fault == "reply":
                    Node("model-response", "SECOND", parent)
                elif fault == "unknown":
                    gap = Node("unknown-user-turn", "NEXT", doc)
                    doc.children.remove(gap)
                    doc.children.insert(1, gap)
                elif fault == "parent":
                    wrapper = Node("pane", "", doc)
                    doc.children.remove(reply)
                    reply.parent = wrapper
                    wrapper.children.append(reply)
                elif fault == "mixedroles":
                    reply.CurrentClassName = "model-response user-query"
                with self.assertRaises(native.ConvNotFound):
                    gem._adjacent_answer(doc, MARK, PROMPT)

    def test_plain_chat_entry_point_uses_scoped_answer_not_page_text(self):
        for lang in LANG:
            gem, doc = actor()
            gem._submit = Mock(side_effect=lambda *a, **kw: turn(doc, lang))
            # Do not include earlier/other page text, toolbar or footer in output.
            gem.snapshot = Mock(return_value={"stop": False, "title": "fixture",
                "doc": "SYNTHETIC_SIDEBAR\n" + MARK + "\n" + lang[1] + "\nFIRST\n" + lang[2] + "\nFOOTER"})
            result = gem.ask(PROMPT, marker=MARK, timeout_sec=1, stable_sec=0.1, poll_sec=0.01)
            self.assertEqual(result["text"], "FIRST\n")
            gem._finish_wait.assert_called_once()

    def test_plain_chat_no_output_on_cancelled_ambiguous_or_incomplete(self):
        for case in ("generating", "no_controls", "cancelled", "extra", "changed_target", "replaced_node", "doc_switch", "mismatch", "steer"):
            with self.subTest(case=case), tempfile.TemporaryDirectory() as tmp:
                gem, doc = actor()
                def submit(*a, **kw):
                    turn(doc, LANG[1], terminal=(case != "no_controls"))
                    if case == "extra":
                        turn(doc, LANG[1], prompt="NEXT", text="SECOND")
                gem._submit = Mock(side_effect=submit)
                if case == "changed_target":
                    gem._same_context.return_value = False
                snaps = 0
                def snapshot():
                    nonlocal snaps
                    snaps += 1
                    if case == "doc_switch" and snaps == 1:
                        gem._doc.return_value = Node("unknown")
                    if case == "replaced_node" and snaps == 2:
                        doc.children.clear()
                        turn(doc, LANG[1], text="SECOND")
                    return {"stop": case == "generating", "title": "fixture",
                            "doc": f"{MARK}\nGemini said\n" + ("SECOND" if case == "mismatch" else "FIRST") + ("\nResponse stopped" if case == "cancelled" else "")}
                gem.snapshot = Mock(side_effect=snapshot)
                steer = Path(tmp) / "steer"
                if case == "steer":
                    steer.write_text("new", encoding="utf8")
                with self.assertRaises((native.ConvNotFound, native.ReplyTimeout)) as exc:
                    gem.ask(PROMPT, marker=MARK, timeout_sec=.23, stable_sec=.1, poll_sec=.01, steer_file=str(steer))
                self.assertNotIn("FIRST", str(exc.exception))
                self.assertNotIn("SECOND", str(exc.exception))
                self.assertFalse(getattr(exc.exception, "partial", ""))
                if case == "steer":
                    self.assertTrue(steer.exists())

    def test_no_sending_missing_or_preexisting_marker(self):
        gem, doc = actor()
        turn(doc)
        gem._submit = Mock()
        for prompt, marker in ((PROMPT, MARK), ("no id", MARK), ("", ""), (PROMPT + MARK, MARK)):
            with self.assertRaises((native.PageNotReady, native.ConvNotFound)):
                gem.ask(prompt, marker=marker)
        gem._submit.assert_not_called()


class NativeLocale(unittest.TestCase):
    @staticmethod
    def btn(state):
        e = Mock()
        e.GetCurrentPattern.return_value.QueryInterface.return_value.CurrentToggleState = state
        return e

    def test_chat_task_positive_disagreement_and_duplicate(self):
        for chat, task in [("对话", "任务"), ("Chat", "Task")]:
            gem, _ = actor()
            for a, b, enabled in ((0, 1, True), (1, 0, False)):
                gem._buttons = Mock(return_value=[(chat, self.btn(a)), (task, self.btn(b))])
                self.assertEqual(gem.is_task_mode(), enabled)
            for buttons in ([(chat, self.btn(1))], [(chat, self.btn(1)), (task, self.btn(1))],
                            [(task, self.btn(2)), (chat, self.btn(0))],
                            [(chat, self.btn(1)), (chat, self.btn(1)), (task, self.btn(0))],
                            [("Search", self.btn(1))]):
                gem._buttons = Mock(return_value=buttons)
                with self.assertRaises(native.PageNotReady):
                    gem.enter_chat_mode()

    def test_model_candidates_are_exact_no_guessed_description(self):
        for raw, expected in [("Selected Everyday help Helium", "Helium"), ("已选中 深入 Neon", "Neon"),
                              ("Selected Auto", "自动"), ("Thinking", "Thinking"),
                              ("Something unknown", ""), ("Neon Carbon", "")]:
            self.assertEqual(native._parse_model_from_radio(raw), expected)
        gem, _ = actor()
        for label, result in [('打开模式选择器，当前模式为“Helium”', "Helium"),
                              ('Open mode picker, current mode is Pro', "Pro"),
                              ('Change anything: Open mode picker, current mode is Pro', "")]:
            gem._buttons = Mock(return_value=[(label, object())])
            self.assertEqual(gem.current_model(), result)


class NativeCodegen(unittest.TestCase):
    def test_import_time_gen_package_is_private_and_first_typelib_is_memory_only(self):
        # Simulate exactly the import-time gen_dir choice in comtypes.client 1.5.1.
        from types import ModuleType
        package = ModuleType("comtypes")
        package.__version__ = "1.5.1"
        with tempfile.TemporaryDirectory() as outer:
            install = Path(outer) / "install"
            install.mkdir()
            package.__file__ = str(install / "__init__.py")
            seen = []
            def importer(name):
                if name == "comtypes":
                    return package
                self.assertEqual(name, "comtypes.client")
                self.assertIs(sys.modules["comtypes.gen"], package.gen)
                private = Path(package.gen.__path__[0])
                self.assertTrue(private.is_dir())
                self.assertFalse(list(private.iterdir()))
                self.assertFalse(private.is_relative_to(install))
                seen.append(private)
                return NS(gen_dir=str(private))
            with patch.dict(native._UIA_CACHE, clear=True), patch.dict(sys.modules), \
                 patch.object(sys, "dont_write_bytecode", False), \
                 patch.object(native.importlib, "import_module", side_effect=importer):
                sys.modules.pop("comtypes.gen", None)
                sys.modules.pop("comtypes.client", None)
                client = native._memory_com_client()
                self.assertIsNone(client.gen_dir)
                self.assertTrue(sys.dont_write_bytecode)
                self.assertIs(native._memory_com_client(), client)
                self.assertEqual(len(seen), 1)
                native._UIA_CACHE["generation_temp"].cleanup()
                self.assertFalse(seen[0].exists())
                self.assertEqual(list(install.iterdir()), [])

    def test_unknown_preloaded_gen_rejected(self):
        package = NS(__version__="1.5.1")
        with patch.dict(native._UIA_CACHE, clear=True), patch.dict(sys.modules, {"comtypes.gen": object()}), \
             patch.object(sys, "dont_write_bytecode", True), \
             patch.object(native.importlib, "import_module", return_value=package):
            with self.assertRaises(native.PageNotReady):
                native._memory_com_client()

    @unittest.skipUnless(os.name == "nt", "Run with locked Windows embedded Python + comtypes; no account or GUI")
    def test_windows_uia_type_library_generates_in_memory_without_opening_app(self):
        client = native._memory_com_client()
        self.assertIsNone(client.gen_dir)
        module = client.GetModule(native._uia_typelib())
        self.assertTrue(module.__file__.endswith("<memory>"))
        self.assertEqual(list(Path(native._UIA_CACHE["generation_temp"].name).iterdir()), [])


class NativeVersion(unittest.TestCase):
    def test_connect_rejects_wrong_owner_or_binary_before_composer(self):
        gem, _ = actor()
        gem._edit = Mock()
        uia = Mock()
        uia.ElementFromHandle.return_value.CurrentProcessId = 44
        for owner, path_matches in [(43, True), (44, False)]:
            with patch.object(native, "_load_uia", return_value=(uia, object())), \
                 patch.object(native, "find_main_window", return_value=123), \
                 patch.object(native, "app_exe", return_value=Path("app-1.10/Gemini.exe")), \
                 patch.object(native, "_window_pid", return_value=owner), \
                 patch.object(native, "_verified_process", return_value=path_matches):
                with self.assertRaises(native.PageNotReady):
                    gem.connect(launch=False)
        gem._edit.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Win32 ABI: run on Windows Python; no Gemini required")
    def test_windows_process_path_and_pe_on_current_python_only(self):
        actual = Path(native._process_image(os.getpid())).resolve(strict=True)
        self.assertEqual(actual, Path(sys.executable).resolve(strict=True))
        version = native._file_version(actual)
        self.assertIsNotNone(version)
        self.assertEqual(version[:2], sys.version_info[:2])

    def test_numeric_order_bad_names_ambiguous_tie_and_actual_file_info(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, LOCALAPPDATA=root):
            folder = Path(root) / "Google/Gemini"
            for name in ("1.9", "1.10", "beta", "1.10-preview", "999999.9"):
                f = folder / ("app-" + name) / "Gemini.exe"
                f.parent.mkdir(parents=True)
                f.touch()
            latest = folder / "app-1.10/Gemini.exe"
            self.assertEqual(native.app_exe(), latest)
            with patch.object(native, "_file_version", return_value=None):
                self.assertEqual(native.app_version(), "")
            for image, version, ok in [(latest, (1, 10, 0, 0), True),
                                       (folder/"app-1.9/Gemini.exe", (1, 10, 0, 0), False),
                                       (latest, (1, 9, 0, 0), False), (latest, None, False),
                                       ("", (1, 10, 0, 0), False)]:
                with patch.object(native, "_process_image", return_value=str(image)), patch.object(native, "_file_version", return_value=version):
                    self.assertEqual(native._verified_process(latest, 42), ok)
            alias = folder / "app-1.10.0" / "Gemini.exe"
            alias.parent.mkdir()
            alias.touch()
            self.assertIsNone(native.app_exe())


if __name__ == "__main__":
    unittest.main()
