"""Selected title visibility and self-contained troubleshooting for frozen runtimes."""
from pathlib import Path
import subprocess
import tempfile
from unittest import mock, skipUnless

from test_board_observability import BoardFixture, server
from test_task_kickoff import te
import test_companion_ui as ui
from harmony import task_branches


class CompanionPolish(BoardFixture):
    @skipUnless(ui.JSDOM, 'jsdom required')
    def test_one_visible_title_and_compact_explained_recheck(self):
        title = 'Automatically prepare repositories when Managed is selected'
        responses = ui.payloads([], [ui.card(154, 'In Progress', 'BACKLOG', title=title)])
        responses['/api/setup'] = {'body': ui.setup_body(dismissed=True)}
        shots = ui.CompanionPage.page(self, '#observability', responses, [
            {'eval': "if(!document.getElementById('task-name').hidden) throw Error('duplicate title visible'); if(!document.querySelector('#overview h2').textContent.includes('Automatically prepare repositories')) throw Error('main title missing')"},
            {'click': '#setup-open'}, {'open': '#setup-troubleshooting'},
            {'eval': "const b=document.getElementById('setup-recheck'); if(!b.classList.contains('small') || !b.closest('#setup-troubleshooting') || b.textContent!=='Recheck') throw Error('Recheck size/location changed'); if(!document.getElementById('setup-recheck-help').textContent.includes('Harmony integration'))throw Error('Recheck explanation missing')"},
            {'click': '#setup-recheck'}, {'snapshot': 'settings'}])
        self.assertFalse(shots['settings']['picker']['nameVisible'])
        self.assertEqual(shots['settings']['requests'], [])

    def test_frozen_package_bundles_and_serves_help_without_checkout_fallback(self):
        frozen = te._freeze_package(self.tmp / 'runtime')
        guide = frozen / 'docs/troubleshooting.md'
        canonical = Path(te.PACKAGE).parent / 'docs/troubleshooting.md'
        self.assertEqual(guide.read_bytes(), canonical.read_bytes())
        with mock.patch.object(server, 'HELP_SOURCES', (guide,)):
            status, body = self.request('GET', '/help/troubleshooting')
        self.assertEqual(status, 200)
        self.assertIn(b'id="guided-setup-and-local-diagnostics"', body)

    def test_accepted_package_uses_its_committed_guide(self):
        root = self.tmp / 'committed'
        (root / 'harmony').mkdir(parents=True)
        (root / 'docs').mkdir()
        (root / 'harmony/__init__.py').write_text('')
        (root / 'docs/troubleshooting.md').write_text('Accepted guide')
        def git(*args):
            return subprocess.run(['git', '-C', str(root), *args],check=True,capture_output=True,text=True).stdout.strip()
        git('init', '-q'); git('add', '.')
        git('-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', 'commit', '-qm', 'fixture')
        commit = git('rev-parse', 'HEAD')
        (root / 'docs/troubleshooting.md').write_text('Unaccepted edits')
        files = task_branches._package_files(root, commit)
        self.assertEqual(task_branches._blobs(root, [files['docs/troubleshooting.md'][0]]), [b'Accepted guide'])
