"""The model is only told to do what its tools can do, and long replies or tool calls are never silently lost."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.config import CONFIG, output_budget
from backend.engine import Engine, NUDGES, NUDGES_NO_RUN, _json_object, with_nudge
from backend.tools import Toolbox


class Prompt(unittest.TestCase):
    def system(self, **config):
        with patch.dict(CONFIG, config), patch('backend.memory_file.prompt', lambda store: ''):
            engine = Engine.__new__(Engine); engine.store = None
            engine.inference = type('Inference', (), {'get': staticmethod(lambda: {})})()
            return engine.system()

    def test_without_command_tools_it_is_never_told_to_run_or_install(self):
        text = self.system(access_mode='review', external_tools=False)
        self.assertNotIn('install what is needed', text)
        self.assertNotIn('write Python with run_code', text)
        self.assertIn('Running commands and code is turned off', text)

    def test_with_command_tools_it_is_told_to_do_the_work(self):
        text = self.system(access_mode='review', external_tools=True)
        self.assertIn('install what is needed', text)
        self.assertIn('write Python with run_code', text)

    def test_nudges_follow_the_offered_tools(self):
        base = [{'role': 'system', 'content': 'x'}]
        can = with_nudge(base, {'nudge_pending': True, 'nudge_kind': 'code', 'can_run': True})
        cannot = with_nudge(base, {'nudge_pending': True, 'nudge_kind': 'code', 'can_run': False})
        self.assertEqual(can[-1]['content'], NUDGES['code'])
        self.assertEqual(cannot[-1]['content'], NUDGES_NO_RUN['code'])
        self.assertNotIn('run_command', cannot[-1]['content'])


class CommandTools(unittest.TestCase):
    def tool(self, name, **config):
        with patch.dict(CONFIG, {'external_tools': True, **config}):
            return next(t for t in Toolbox(None, {}).catalog() if t['name'] == name)

    @unittest.skipUnless(os.name == 'nt', 'Windows sandbox only')
    def test_descriptions_match_the_command_mode(self):
        isolated = self.tool('run_command', direct_commands=False)
        direct = self.tool('run_command', direct_commands=True)
        self.assertIn('offline', isolated['description'])
        self.assertNotIn('cwd', isolated['parameters']['properties'])
        self.assertIn('network access', direct['description'])
        self.assertNotIn('offline', direct['description'])
        self.assertIn('cwd', direct['parameters']['properties'])
        self.assertNotIn('inputs', direct['parameters']['properties'])

    def test_new_sandbox_files_are_saved_but_existing_files_are_never_overwritten(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(CONFIG, {'workspace': folder}), \
                patch('backend.changes.before'), patch('backend.changes.after'):
            (Path(folder) / 'kept.txt').write_text('original', encoding='utf-8')
            saved, skipped = Toolbox(None, {}).save_outputs(
                [(Path('out/report.docx'), b'new'), (Path('kept.txt'), b'changed'), (Path('../escape.txt'), b'no')],
                {'id': 'run1'})
            self.assertEqual(saved, [str((Path(folder) / 'out/report.docx').resolve())])
            self.assertEqual((Path(folder) / 'out/report.docx').read_bytes(), b'new')
            self.assertEqual((Path(folder) / 'kept.txt').read_text(encoding='utf-8'), 'original')
            self.assertEqual(len(skipped), 1)
            self.assertFalse((Path(folder).parent / 'escape.txt').exists())


@unittest.skipUnless(os.name == 'nt', 'Windows AppContainer required')
class SandboxOutputs(unittest.IsolatedAsyncioTestCase):
    async def test_files_made_in_the_sandbox_are_returned(self):
        from backend.windows_isolation import execute, powershell_command
        result = await execute(powershell_command("Set-Content made.txt 'hello'; Set-Content same.txt 'in'"), 15,
                               inputs=[(Path('same.txt'), b'in\r\n'), (Path('kept.txt'), b'untouched')])
        self.assertEqual(result['exit_code'], 0, result)
        names = {p.as_posix() for p, _ in result['outputs']}
        self.assertIn('made.txt', names)
        self.assertNotIn('kept.txt', names)


class WriteInParts(unittest.IsolatedAsyncioTestCase):
    async def test_append_adds_to_the_end(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(CONFIG, {'workspace': folder}), \
                patch('backend.changes.before'), patch('backend.changes.after'):
            tools = Toolbox(None, {})
            await tools.dispatch('write_file', {'path': 'big.py', 'content': 'part1\n'}, {'id': 'r'})
            await tools.dispatch('write_file', {'path': 'big.py', 'content': 'part2\n', 'append': True}, {'id': 'r'})
            self.assertEqual((Path(folder) / 'big.py').read_text(encoding='utf-8'), 'part1\npart2\n')


class OutputLimit(unittest.TestCase):
    def test_bigger_windows_get_bigger_replies(self):
        with patch.dict(CONFIG, {'output_tokens': 4096}):
            self.assertEqual(output_budget(32768), 8192)
            self.assertEqual(output_budget(131072), 16384)
            self.assertEqual(output_budget(8192), 4096)

    def test_runtime_thinking_leaves_room_to_answer(self):
        from backend.runtime import reasoning_budget
        with patch.dict(CONFIG, {'output_tokens': 4096}):
            self.assertEqual(reasoning_budget(32768), 4096)

    def test_cut_off_call_is_detected(self):
        self.assertTrue(_json_object('{"path":"a.py","content":"x"}'))
        self.assertFalse(_json_object('{"path":"a.py","content":"def f():\\n  ret'))
        self.assertFalse(_json_object('[1]'))


class CutOffCall(unittest.IsolatedAsyncioTestCase):
    async def test_a_cut_off_call_is_not_run_and_the_model_is_told_to_write_in_parts(self):
        import json
        import httpx
        from tests.work_events import Harness, stream
        cut = {'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'c1', 'function': {
            'name': 'write_file', 'arguments': '{"path":"big.py","content":"def main():\n    pri'}}]},
            'finish_reason': 'length'}]}
        h = Harness([stream([cut]), stream([{'choices': [{'delta': {'content': 'Summary of the project.'}}]}])])
        sent = []
        async def handler(request):
            sent.append(json.loads(request.content)); return h.responses.pop(0)
        h.engine.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            chat = h.store.create_chat(); h.store.add(chat, {'role': 'user', 'content': 'Tell me about this project'})
            h.engine.start(chat); await h.engine.tasks[chat]
            self.assertEqual(h.store.actions(chat), [])
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]['messages'][-1]['content'], NUDGES['cut_call'])
            self.assertEqual(h.store.messages(chat)[-1]['content'], 'Summary of the project.')
        finally:
            h.close()


if __name__ == '__main__':
    unittest.main()
