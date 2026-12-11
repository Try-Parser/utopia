"""Import organization profile: validation, the full review of every change, and a fresh-read write."""
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant import desktop_org_import as window
from teams_assistant import org_profile
from teams_assistant import org_profile_import as importer
from teams_assistant.behavior_settings import behavior_revision

PROFILE = example_organization.CONFIG


class ProfileImportTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.folder = Path(scratch.name)
        self.config_path = self.folder / 'settings' / 'config.json'
        self.config_path.parent.mkdir()
        self.saved = {'version': 1, 'client_id': 'kept', 'jenkins': {'url': 'https://old-ci.example.test', 'job': 'kept'},
                      'reply_behavior': {'length': 'short', 'native_trigger_scope': 'owner_only'}}
        self.config_path.write_text(json.dumps(self.saved), encoding='utf-8')

    def profile_file(self, value, name='profile.json'):
        path = self.folder / name
        path.write_text(value if isinstance(value, str) else json.dumps(value), encoding='utf-8')
        return path

    def test_the_example_profile_is_accepted_and_sets_each_group(self):
        plan = importer.prepare_import(self.config_path, self.profile_file(PROFILE))
        self.assertEqual(plan.groups, ('Jira, Confluence and Bitbucket', 'Jenkins', 'Sign-in connections',
                                       'Organization details'))
        self.assertEqual(org_profile.OrganizationProfile.from_config(plan.candidate),
                         org_profile.OrganizationProfile.from_config(PROFILE))

    def test_section_keys_match_what_the_organization_profile_reads(self):
        self.assertEqual(set(importer.PROFILE_KEYS['organization']), org_profile._ORGANIZATION_KEYS)
        self.assertTrue(set(importer.PROFILE_KEYS['atlassian']) >= set(PROFILE['atlassian']))

    def test_every_replaced_value_is_shown_in_full_before_anything_is_written(self):
        long_owner = {'display_names': ['Alex Rivera'], 'aliases': ['Alex'],
                      'credential_files': ['~/Desktop/a-very-long-folder-name/and-another-one/work-access.txt']}
        saved = {**self.saved, 'organization': {'owner': long_owner}}
        self.config_path.write_text(json.dumps(saved), encoding='utf-8')
        before = self.config_path.read_bytes()
        shown = []
        message, result = window.import_profile(None, None, None, self.config_path,
                                                choose=lambda parent: self.profile_file(PROFILE),
                                                review=lambda parent, tk, ttk, text: shown.append(text) or False)
        self.assertEqual((message, result), (window.CANCELLED, None))
        self.assertEqual(self.config_path.read_bytes(), before)
        text = shown[0]
        self.assertIn('It replaces values you already have:', text)
        self.assertIn('https://old-ci.example.test → https://ci.example.test', text)
        self.assertIn(json.dumps(long_owner, ensure_ascii=False), text)
        self.assertIn(json.dumps(PROFILE['organization']['owner'], ensure_ascii=False), text)
        self.assertIn('Credentials are never imported', text)

    def test_import_writes_only_profile_values_and_keeps_everything_else(self):
        message, saved = window.import_profile(None, None, None, self.config_path,
                                               choose=lambda parent: self.profile_file(PROFILE),
                                               review=lambda parent, tk, ttk, text: True)
        self.assertTrue(message.startswith('Imported: '))
        written = json.loads(self.config_path.read_text(encoding='utf-8'))
        self.assertEqual(written, saved)
        self.assertEqual(written['jenkins'], {'url': 'https://ci.example.test', 'job': 'kept'})
        self.assertEqual(written['client_id'], 'kept')
        self.assertEqual(written['reply_behavior'], self.saved['reply_behavior'])
        self.assertEqual(written['organization'], PROFILE['organization'])

    def test_a_matching_profile_changes_nothing_and_asks_nothing(self):
        self.config_path.write_text(json.dumps({**self.saved, **PROFILE}), encoding='utf-8')
        message, saved = window.import_profile(None, None, None, self.config_path,
                                               choose=lambda parent: self.profile_file(PROFILE),
                                               review=lambda *args: self.fail('Nothing to review'))
        self.assertEqual((message, saved), (window.UNCHANGED, None))

    def test_watched_repositories_import_through_reply_behavior_with_a_new_revision(self):
        profile = {'reply_behavior': {'native_watched_repositories': ['web-api', 'web-app']}}
        plan = importer.prepare_import(self.config_path, self.profile_file(profile))
        behavior = plan.candidate['reply_behavior']
        self.assertEqual(behavior['native_watched_repositories'], ['web-api', 'web-app'])
        self.assertEqual(behavior['native_trigger_scope'], 'owner_only')
        self.assertEqual(plan.candidate['reply_behavior_revision'], behavior_revision(plan.candidate))

    def test_a_malformed_value_is_refused_by_the_organization_rules_without_echoing_it(self):
        bad = json.loads(json.dumps(PROFILE))
        bad['organization']['hosts']['console'] = ['NOT A HOST name']
        with self.assertRaises(importer.ProfileImportError) as caught:
            importer.prepare_import(self.config_path, self.profile_file(bad))
        self.assertIn('organization.hosts.console', str(caught.exception))
        self.assertNotIn('NOT A HOST', str(caught.exception))

    def test_keys_outside_the_profile_and_credentials_are_refused(self):
        cases = (({**PROFILE, 'client_id': '00000000-0000-0000-0000-000000000000'}, 'not part of an organization profile: client_id'),
                 ({'atlassian': {'base_url': 'https://example.atlassian.net', 'token': 'x'}}, 'atlassian.token'),
                 ({'reply_behavior': {'native_trigger_scope': 'anyone'}}, 'reply_behavior.native_trigger_scope'),
                 ({'jenkins': {'url': 'https://ci.example.test?token=ghp_' + 'a' * 36}}, 'password or token'),
                 ({'jenkins': ['https://ci.example.test']}, 'set of named values'),
                 ({'jenkins': {}}, 'empty'),
                 ('[1, 2]', 'not an organization profile'),
                 ('{"jenkins": ', 'not an organization profile'))
        for value, expected in cases:
            with self.subTest(expected=expected):
                with self.assertRaises(importer.ProfileImportError) as caught:
                    importer.read_profile(self.profile_file(value))
                self.assertIn(expected, str(caught.exception))
                self.assertNotIn('ghp_', str(caught.exception))
        large = self.profile_file('{"jenkins": {"url": "' + 'a' * importer.MAX_PROFILE_BYTES + '"}}', 'large.json')
        with self.assertRaisesRegex(importer.ProfileImportError, 'under 64 KB'):
            importer.read_profile(large)

    def test_a_settings_change_during_review_stops_the_write(self):
        def review(parent, tk, ttk, text):
            self.config_path.write_text(json.dumps({**self.saved, 'client_id': 'changed'}), encoding='utf-8')
            return True
        message, saved = window.import_profile(None, None, None, self.config_path,
                                               choose=lambda parent: self.profile_file(PROFILE), review=review)
        self.assertIsNone(saved)
        self.assertIn('changed while you were reviewing', message)
        self.assertEqual(json.loads(self.config_path.read_text(encoding='utf-8'))['client_id'], 'changed')

    def test_first_run_import_creates_the_settings_file(self):
        self.config_path.unlink()
        plan = importer.prepare_import(self.config_path, self.profile_file(PROFILE))
        importer.apply_import(self.config_path, plan)
        self.assertEqual(json.loads(self.config_path.read_text(encoding='utf-8')), plan.candidate)

    def test_choosing_no_file_imports_nothing(self):
        self.assertEqual(window.import_profile(None, None, None, self.config_path, choose=lambda parent: ''),
                         (window.CANCELLED, None))


class WizardImportTests(unittest.TestCase):
    def test_the_wizard_takes_the_imported_work_settings_so_finishing_setup_keeps_them(self):
        from types import SimpleNamespace
        from unittest.mock import patch
        from teams_assistant import onboarding

        class Value:
            def __init__(self, value=''):self.value = value
            def get(self):return self.value
            def set(self, value):self.value = value
        wizard = onboarding.SetupWizard.__new__(onboarding.SetupWizard)
        wizard.busy = wizard.login_active = False
        wizard.root = wizard.tk = wizard.ttk = None
        wizard.controller = SimpleNamespace(path=Path('unused.json'))
        wizard.current = {}
        wizard.variables = {key: Value() for key in ('atlassian_site', 'atlassian_env', 'jira_projects')}
        wizard.shown = 0
        wizard._show_step = lambda: setattr(wizard, 'shown', wizard.shown + 1)
        wizard.note = SimpleNamespace(configure=lambda **values: setattr(wizard, 'message', values['text']))
        saved = {**PROFILE, 'atlassian': {**PROFILE['atlassian'], 'env_file': 'C:/work/access.txt'}}
        with patch.object(onboarding, 'import_profile', return_value=('Imported: Jenkins.', saved)):
            wizard._import_profile()
        self.assertIs(wizard.current, saved)
        self.assertEqual(wizard.variables['atlassian_site'].get(), 'https://example.atlassian.net')
        self.assertEqual(wizard.variables['atlassian_env'].get(), 'C:/work/access.txt')
        self.assertEqual(wizard.variables['jira_projects'].get(), 'ENG')
        self.assertEqual((wizard.shown, wizard.message), (1, 'Imported: Jenkins.'))
        with patch.object(onboarding, 'import_profile', return_value=(window.CANCELLED, None)):
            wizard._import_profile()
        self.assertEqual((wizard.shown, wizard.message, wizard.current), (1, window.CANCELLED, saved))


class RealTkProfileImportTests(unittest.TestCase):
    """Real keyboard proof; needs Tk and a display (skipped in the headless tooling container)."""
    def setUp(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            self.root = tk.Tk()
        except Exception:   # ImportError without Tk libraries, TclError without a display.
            raise unittest.SkipTest('Tk with a display is required for the real import dialog proof.') from None
        self.tk, self.ttk = tk, ttk
        self.addCleanup(self.root.destroy)

    def dialog(self):
        return next(child for child in self.root.winfo_children() if isinstance(child, self.tk.Toplevel))

    def buttons(self, widget):
        found = {}
        for child in widget.winfo_children():
            if child.winfo_class() == 'TButton':
                found[str(child.cget('text'))] = child
            found.update(self.buttons(child))
        return found

    def review(self, keys):
        seen = {}

        def act():
            dialog = self.dialog()
            try:
                dialog.update()
                seen['focus'] = str(dialog.focus_lastfor().cget('text'))
                text = next(child for child in dialog.winfo_children()[0].winfo_children()[1].winfo_children()
                            if child.winfo_class() == 'Text')
                seen['text'] = text.get('1.0', 'end-1c')
                seen['editable'] = str(text.cget('state'))
                target, sequence = keys(self.buttons(dialog), dialog)
                target.focus_force()
                dialog.update()
                target.event_generate(sequence)
            except Exception as error:   # Never leave the modal waiting: record the failure and close it.
                seen['error'] = repr(error)
                dialog.destroy()
        self.root.after(200, act)
        result = window.review_changes(self.root, self.tk, self.ttk, 'This profile sets: Jenkins.\n\nIt adds:\n• Jenkins: url: https://ci.example.test')
        self.assertNotIn('error', seen)
        return result, seen

    def test_focus_starts_on_cancel_escape_cancels_and_return_on_import_imports(self):
        result, seen = self.review(lambda buttons, dialog: (dialog, '<Escape>'))
        self.assertFalse(result)
        self.assertEqual(seen['focus'], 'Cancel')
        self.assertIn('https://ci.example.test', seen['text'])
        self.assertEqual(seen['editable'], 'disabled')
        result, _seen = self.review(lambda buttons, dialog: (buttons['Import'], '<Return>'))
        self.assertTrue(result)
        result, _seen = self.review(lambda buttons, dialog: (buttons['Cancel'], '<Return>'))
        self.assertFalse(result)

    def test_settings_section_shows_the_button_with_plain_help(self):
        from types import SimpleNamespace
        frame = self.ttk.Frame(self.root)
        companion = SimpleNamespace(tk=self.tk, ttk=self.ttk)
        window.add_profile_import(companion, frame)
        self.assertEqual(str(companion.profile_import_button.cget('text')), window.BUTTON)
        labels = [str(child.cget('text')) for child in frame.winfo_children() if child.winfo_class() == 'TLabel']
        self.assertEqual(labels, ['Organization profile', window.HELP])


if __name__ == '__main__':
    unittest.main()
