"""The model is only told to do what its tools can do, and long replies or tool calls are never silently lost."""
import json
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


class EditHelp(unittest.IsolatedAsyncioTestCase):
    def test_a_near_miss_shows_the_closest_lines(self):
        from backend.tools import edit_position
        text = 'def a():\n    return 1\n\ndef b():\n    return 2\n'
        with self.assertRaises(ValueError) as e:
            edit_position(text, 'def b():\n  return 2')
        self.assertIn('4: def b():', str(e.exception))
        self.assertIn('5:     return 2', str(e.exception))

    def test_repeated_text_names_the_lines_and_occurrence_picks_one(self):
        from backend.tools import edit_position
        text = 'x = 1\ny = 2\nx = 1\n'
        with self.assertRaises(ValueError) as e:
            edit_position(text, 'x = 1')
        self.assertIn('2 times (lines 1, 3)', str(e.exception))
        self.assertEqual(edit_position(text, 'x = 1', 2), text.rindex('x = 1'))

    async def test_read_file_by_lines(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(CONFIG, {'workspace': folder}):
            (Path(folder) / 'a.py').write_bytes(''.join(f'line {n}\n' for n in range(1, 21)).encode())
            result = await Toolbox(None, {}).dispatch('read_file', {'path': 'a.py', 'start_line': 5, 'end_line': 6}, {'id': 'r'})
            self.assertEqual(result['text'], 'line 5\nline 6\n')
            self.assertEqual((result['start_line'], result['end_line'], result['total_lines']), (5, 6, 20))

    def test_history_read_is_always_offered(self):
        from backend.tools import EXTRA_TOOLS
        self.assertNotIn('history_read', EXTRA_TOOLS)


class TextCalls(unittest.TestCase):
    def test_qwen_coder_xml_call(self):
        from backend.engine import text_tool_calls
        text = 'Writing it now.\n<tool_call>\n<function=write_file>\n<parameter=path>\na.json\n</parameter>\n<parameter=content>\n{"x": 1}\n</parameter>\n</function>\n</tool_call>'
        calls, rest = text_tool_calls(text, {'write_file'})
        self.assertEqual(rest, 'Writing it now.')
        self.assertEqual(json.loads(calls[0]['function']['arguments']), {'path': 'a.json', 'content': '{"x": 1}'})

    def test_mistral_call(self):
        from backend.engine import text_tool_calls
        calls, rest = text_tool_calls('[TOOL_CALLS]read_file[ARGS]{"path": "a.py", "start_line": 3}', {'read_file'})
        self.assertEqual(rest, '')
        self.assertEqual(json.loads(calls[0]['function']['arguments']), {'path': 'a.py', 'start_line': 3})

    def test_unoffered_tools_are_ignored(self):
        from backend.engine import text_tool_calls
        self.assertEqual(text_tool_calls('<function=run_command><parameter=command>ls</parameter></function>', {'read_file'})[0], [])


class Narration(unittest.TestCase):
    def test_a_promise_at_the_start_is_caught(self):
        self.assertTrue(Engine.announces("I'll start by reading the config files.\n\nHere's my approach: first the loader, then the tests. That should cover it."))
        self.assertTrue(Engine.announces("Here's my plan:\n1. Read main.py\n2. Add the flag\n3. Run the tests"))
        self.assertFalse(Engine.announces('Done. The flag is added and the tests pass.'))
        self.assertFalse(Engine.announces("Here's my plan:\n1. Read main.py\n\nWould you like me to go ahead?"))

    def test_deploy_and_publish_run_as_tasks(self):
        from backend.triage import classify
        self.assertEqual(classify('Deploy the site to Cloudflare'), 'do')
        self.assertEqual(classify('publish the package to npm'), 'do')
        self.assertEqual(classify('wipe the drive'), 'plan')


class Limits(unittest.TestCase):
    def test_enough_rounds_for_a_real_codebase(self):
        from backend.checkpoint import ROUND_LIMIT
        self.assertGreaterEqual(ROUND_LIMIT, 64)

    def test_no_repetition_penalty_on_tool_turns(self):
        import asyncio, httpx
        from tests.work_events import Harness, stream
        h = Harness([stream([{'choices': [{'delta': {'content': 'ok'}, 'finish_reason': 'stop'}]}])])
        sent = []
        async def handler(request):
            sent.append(json.loads(request.content)); return h.responses.pop(0)
        async def go():
            h.engine.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
            tools = [{'type': 'function', 'function': {'name': 'read_file', 'description': '', 'parameters': {'type': 'object', 'properties': {}}}}]
            await h.engine.completion([{'role': 'user', 'content': 'hi'}], tools)
        try:
            asyncio.run(go())
            self.assertNotIn('repeat_penalty', sent[0]); self.assertNotIn('dry_multiplier', sent[0])
        finally:
            h.close()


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


async def run_chat(replies, prompt, **start):
    """Run one task against scripted model replies; return (harness, chat, request bodies sent)."""
    import httpx
    from tests.work_events import Harness, stream
    h = Harness([stream(r) for r in replies])
    sent = []
    async def handler(request):
        sent.append(json.loads(request.content)); return h.responses.pop(0)
    h.engine.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    chat = h.store.create_chat(); h.store.add(chat, {'role': 'user', 'content': prompt})
    h.engine.start(chat, **start); await h.engine.tasks[chat]
    return h, chat, sent


def final(text):
    return [{'choices': [{'delta': {'content': text}, 'finish_reason': 'stop'}]}]


class Reaudit(unittest.IsolatedAsyncioTestCase):
    async def test_a_malformed_tool_call_is_retried_not_fatal(self):
        bad = [{'choices': [{'delta': {'tool_calls': [{'index': 0, 'id': 'c1', 'function': {
            'name': 'list_files', 'arguments': '{"path": "."'}}]}, 'finish_reason': 'tool_calls'}]}]
        h, chat, sent = await run_chat([bad, final('Here is what the folder holds.')], 'Tell me about this project')
        try:
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]['messages'][-1]['content'], NUDGES['bad_call'])
            self.assertEqual(h.store.messages(chat)[-1]['content'], 'Here is what the folder holds.')
            self.assertNotEqual(h.engine.runs[chat]['phase'], 'Error')
            self.assertFalse(h.engine.runs[chat].get('checkpoint'))
        finally:
            h.close()

    async def test_model_led_mode_is_nudged_when_it_only_narrates(self):
        h, chat, sent = await run_chat([final("I'll now read the project files."), final('Summary of the project.')],
                                       'Tell me about this project', execution_mode='agent')
        try:
            self.assertEqual(len(sent), 2)
            self.assertEqual(sent[1]['messages'][-1]['content'], NUDGES['announced'])
        finally:
            h.close()

    def test_model_led_prompt_says_how_commands_run(self):
        with patch.dict(CONFIG, {'access_mode': 'review', 'external_tools': True, 'direct_commands': True}):
            self.assertIn('set cwd to the project folder', Engine.agent_prompt())
        with patch.dict(CONFIG, {'access_mode': 'review', 'external_tools': False}):
            self.assertIn('turned off', Engine.agent_prompt())

    def test_direct_checks_use_a_folder_not_sandbox_inputs(self):
        from backend.plan_runner import check_command_matches, clean_check
        with tempfile.TemporaryDirectory() as folder, patch.dict(CONFIG, {'workspace': folder, 'external_tools': True, 'direct_commands': True, 'access_mode': 'review'}):
            tool = next(t for t in Toolbox(None, {}).catalog() if t['name'] == 'set_work_check')
            props = tool['parameters']['properties']['check']['properties']
            self.assertIn('cwd', props); self.assertNotIn('inputs', props)
            check = clean_check({'type': 'command', 'command': 'pytest', 'cwd': folder})
            self.assertTrue(check_command_matches(check, {'command': 'pytest', 'cwd': folder}))
            self.assertTrue(check_command_matches(check, {'command': 'pytest'}))   # no cwd means the default folder, which is this one
            self.assertFalse(check_command_matches(check, {'command': 'pytest', 'cwd': str(Path(folder) / 'other')}))

    def test_unchecked_work_is_unverified_not_stopped(self):
        from backend.run_state import lifecycle
        self.assertEqual(lifecycle({'phase': 'Unverified'}), {'state': 'unverified', 'active': False, 'actions': []})

    def test_graph_limit_leaves_room_for_every_round(self):
        from backend.engine import GRAPH_LIMIT, AGENT_ROUND_LIMIT
        from backend.checkpoint import ROUND_LIMIT
        self.assertGreaterEqual(GRAPH_LIMIT, 2 * max(ROUND_LIMIT, AGENT_ROUND_LIMIT) + 10)

    def test_agent_flag_only_when_the_build_knows_it(self):
        from backend import runtime
        class Done: stdout = '  --jinja   use the template\n  --agent-mode x\n'; stderr = ''
        with patch.dict(runtime._help_text, clear=True), patch('subprocess.run', return_value=Done()):
            self.assertFalse(runtime.supports_flag('llama-server.exe', '--agent'))
            self.assertTrue(runtime.supports_flag('llama-server.exe', '--jinja'))


if __name__ == '__main__':
    unittest.main()
