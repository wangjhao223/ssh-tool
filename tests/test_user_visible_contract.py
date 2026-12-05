import ast
from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[1]
REMOVED_NAMES = (
    'run_background', 'stop_job', 'list_files', 'read_file', 'search_text',
    'read_project', 'edit_file', 'init_project', 'download_file', 'tail_log',
    'conda_envs', 'list_downloads', 'download_status',
)
REMOVED_HINT = re.compile(
    r'(?<![A-Za-z0-9_])(?:' + '|'.join(REMOVED_NAMES) + r')(?![A-Za-z0-9_])'
    r'|(?<![\w.])(?:connect|diagnose|status|jobs|gpus)\s*\('
    r'|(?:调用|请用|先用|长任务用|查询|可)\s*(?:connect|diagnose|status|jobs|gpus)(?![A-Za-z0-9_])'
)


class UserVisibleTextAuditTests(unittest.TestCase):
    def test_python_messages_never_recommend_removed_public_tools(self):
        for path in sorted((ROOT / 'mcp').rglob('*.py')):
            tree = ast.parse(path.read_text(encoding='utf-8'), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    with self.subTest(path=str(path.relative_to(ROOT)), line=node.lineno):
                        self.assertIsNone(REMOVED_HINT.search(node.value),
                                          f'{path.relative_to(ROOT)}:{node.lineno}: {node.value[:400]}')

    def test_guides_only_name_removed_tools_as_explicit_removal_history(self):
        paths = [ROOT / 'AGENTS.md', ROOT / 'mcp' / 'guide.md',
                 *sorted((ROOT / 'docs' / 'topics').glob('*.md'))]
        for path in paths:
            for number, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
                with self.subTest(path=str(path.relative_to(ROOT)), line=number):
                    if path.name == 'maintenance.md' and line.startswith('旧公开名 '):
                        self.assertIn('不注册、不分发、不作为隐藏别名', line)
                        self.assertIn('内部兼容函数不是 MCP 工具', line)
                    else:
                        self.assertIsNone(REMOVED_HINT.search(line), line)

    def test_audit_distinguishes_removed_hints_from_internal_names_and_actions(self):
        for text in (
                '请调用 connect 打开登录窗口', '可 diagnose 后手动续传',
                '请先查询 jobs 确认', '长任务用 run_background',
                '请用 read_file 分段或下载查看', 'diagnose(server="alpha")',
                '用read_file分段查看', 'status()', '请用 gpus 检查空闲卡'):
            with self.subTest(text=text):
                self.assertIsNotNone(REMOVED_HINT.search(text))
        for text in (
                'connection_query(action="diagnose")', 'download_query(action="status")',
                'resource_query(resource="gpus")', 'job_query(action="list")',
                'get_guide(topic="jobs")', 'scripts/connect.sh alpha',
                't_run_background', 't_stop_job', '.jobs'):
            with self.subTest(text=text):
                self.assertIsNone(REMOVED_HINT.search(text))


if __name__ == '__main__':
    unittest.main()
