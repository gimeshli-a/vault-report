#!/usr/bin/env python3
"""python3 tests/test_report.py - runs report.py on a small made-up vault and checks what counts as opened."""
import json, re, subprocess, sys, tempfile, unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / 'scripts' / 'report.py'


class Reads(unittest.TestCase):
    def report(self, *commands):
        """(files opened in the session, files never opened, page) after these shell commands."""
        with tempfile.TemporaryDirectory() as home:
            vault, log = Path(home).resolve() / 'my vault', Path(home) / 'logs' / 'aaaaaaaa-1.jsonl'
            (vault / 'notes').mkdir(parents=True)
            log.parent.mkdir()
            for name in ['CLAUDE', 'a', 'b'] + [f'notes/n{i}' for i in range(12)]:
                (vault / f'{name}.md').write_text('text\n')
            # The vault is a repository itself; the two inside it are not part of it. A submodule has a file .git.
            (vault / '.git').mkdir()
            for repo in ('tools/clone', 'tools/submodule'):
                (vault / repo / 'docs').mkdir(parents=True)
                (vault / repo / 'docs' / 'guide.md').write_text('text\n')
            (vault / 'tools/clone/.git').mkdir()
            (vault / 'tools/submodule/.git').write_text('gitdir: x\n')
            lines = [{'type': 'user', 'timestamp': '2026-12-30T10:00:00Z', 'message': {'content': 'hello'}}]
            for i, command in enumerate(commands):
                use = {'type': 'tool_use', 'id': f't{i}', 'name': 'Bash', 'input': {'command': command}}
                lines.append({'type': 'assistant', 'timestamp': '2026-12-30T10:00:01Z', 'cwd': str(vault), 'message': {'id': f'm{i}', 'content': [use]}})
            log.write_text('\n'.join(json.dumps(line, separators=(',', ':')) for line in lines))
            run = subprocess.run([sys.executable, '-I', SCRIPT, log, vault], capture_output=True, text=True, env={'HOME': str(Path(home).resolve())})
            self.assertEqual(run.returncode, 0, run.stderr)
            answer = json.loads(run.stdout)
            page = Path(answer['path']).read_text()
            return answer['files'], int(re.search(r'<b>(\d+)</b><span class="mu">из 15 не открывались', page)[1]), page

    def check(self, command, opened):
        self.assertEqual(self.report(command)[:2], (opened, 15 - opened), command)

    def test_named_files(self):
        self.check('cat a.md', 1)
        self.check('cat a.md b.md | head', 2)
        self.check('cat notes/n1?.md', 2)

    def test_repositories_inside_the_vault_are_skipped(self):
        opened, never, page = self.report('cat tools/clone/docs/guide.md', 'cat a.md')
        self.assertEqual((opened, never), (1, 14))
        self.assertNotIn('tools/submodule', page)
        self.assertIn('<code>~/my vault/tools/clone/docs/guide.md</code>', page)
        self.assertIn('Внешние источники (вне волта): 1<', page)

    def test_wide_mask_is_not_reading(self):
        self.check('cat notes/*.md', 0)
        self.check('grep -l text notes/*.md', 0)

    def test_redirect_is_writing(self):
        self.check("cat > a.md <<'EOF'\ntext\nEOF", 0)
        self.check('cat a.md >> b.md', 1)
        self.check('cat a.md 2>/dev/null >b.md', 1)
        self.check("awk '$1 > 2' a.md", 1)

    def test_variables(self):
        self.check('cat "$HOME/my vault/a.md"', 1)
        self.check('for f in a b; do cat "$f.md"; done', 2)
        self.check('for f in a b; do p="$PWD/${f}.md"; cat "$p"; done', 2)
        self.check('cat "$UNKNOWN/a.md"', 0)

    def test_grep_on_a_named_file_is_only_a_search(self):
        opened, never, page = self.report('grep -n text a.md')
        self.assertEqual((opened, never), (0, 15))
        self.assertIn('Только поиск: 1<', page)
        self.assertEqual(self.report('grep -n text a.md', 'cat a.md')[:2], (1, 14))

    def test_other_sessions_do_not_count(self):
        with tempfile.TemporaryDirectory() as home:
            vault, logs = Path(home).resolve() / 'vault', Path(home) / 'logs'
            vault.mkdir()
            logs.mkdir()
            for name in ('CLAUDE', 'a', 'b'):
                (vault / f'{name}.md').write_text('text\n')
            for sid, name in (('aaaaaaaa', 'a'), ('bbbbbbbb', 'b')):
                use = {'type': 'tool_use', 'id': sid, 'name': 'Read', 'input': {'file_path': str(vault / f'{name}.md')}}
                line = {'type': 'assistant', 'timestamp': '2026-12-30T10:00:01Z', 'cwd': str(vault), 'message': {'id': sid, 'content': [use]}}
                (logs / f'{sid}-1.jsonl').write_text(json.dumps(line, separators=(',', ':')))
            for sid in ('aaaaaaaa', 'bbbbbbbb'):
                run = subprocess.run([sys.executable, '-I', SCRIPT, logs / f'{sid}-1.jsonl', vault], capture_output=True, text=True, env={'HOME': home})
                self.assertEqual(run.returncode, 0, run.stderr)
                page = Path(json.loads(run.stdout)['path']).read_text()
                self.assertIn('<b>2</b><span class="mu">из 3 не открывались в этой сессии', page, sid)
            # The report of the other session stays while its log exists.
            self.assertEqual(len(list((vault / 'materials' / 'reports').glob('session-*.html'))), 2)


if __name__ == '__main__':
    unittest.main()
