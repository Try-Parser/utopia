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
WITHOUT_PERSONAL = json.loads(json.dumps(PROFILE))
del WITHOUT_PERSONAL['organization']['owner'], WITHOUT_PERSONAL['atlassian']['owner_account_ids']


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
                         org_profile.OrganizationProfile.from_config(WITHOUT_PERSONAL))
        self.assertEqual(plan.skipped, ("The team owner's Atlassian accounts", "The team owner's names and credential files"))

    def test_section_keys_match_what_the_organization_profile_reads_except_personal_settings(self):
        self.assertEqual(set(importer.PROFILE_KEYS['organization']), org_profile._ORGANIZATION_KEYS - {'owner'})
        self.assertEqual(set(importer.PROFILE_KEYS['atlassian']), set(PROFILE['atlassian']) - {'owner_account_ids'})
        for section, keys in importer.PERSONAL.items():
            self.assertFalse(set(keys) & set(importer.PROFILE_KEYS[section]))

    def test_every_key_has_an_explicit_plain_label(self):
        for section, labels in importer.LABELS.items():
            for key, label in labels.items():
                with self.subTest(key=key):
                    self.assertNotIn('_', label)
                    self.assertTrue(label[0].isupper())

    def test_the_owner_personal_settings_are_never_written_and_the_coworkers_own_stay(self):
        own = {'display_names': ['Casey Moss'], 'credential_files': ['~/Desktop/my-access.txt']}
        saved = {**self.saved, 'organization': {'owner': own}, 'atlassian': {'owner_account_ids': ['557058:own-account']}}
        self.config_path.write_text(json.dumps(saved), encoding='utf-8')
        shown = []
        message, written = window.import_profile(None, None, None, self.config_path,
                                                 choose=lambda parent: self.profile_file(PROFILE),
                                                 review=lambda parent, tk, ttk, text: shown.append(text) or True)
        self.assertTrue(message.startswith('Imported: '))
        self.assertEqual(written['organization']['owner'], own)
        self.assertEqual(written['atlassian']['owner_account_ids'], ['557058:own-account'])
        self.assertNotIn('Alex Rivera', shown[0])
        self.assertNotIn('000000000001', shown[0])
        self.assertIn("Not imported (the team owner's personal settings):", shown[0])
        self.assertIn("• The team owner's names and credential files", shown[0])

    def test_the_owner_credential_file_is_never_imported_and_the_coworkers_own_stays(self):
        saved = {**self.saved, 'atlassian': {'env_file': 'C:/coworker/access.txt'}}
        self.config_path.write_text(json.dumps(saved), encoding='utf-8')
        profile = {'atlassian': {'base_url': 'https://example.atlassian.net', 'env_file': 'C:/owner/access.txt'}}
        shown = []
        message, written = window.import_profile(None, None, None, self.config_path,
                                                 choose=lambda parent: self.profile_file(profile),
                                                 review=lambda parent, tk, ttk, text: shown.append(text) or True)
        self.assertTrue(message.startswith('Imported: '))
        self.assertEqual(written['atlassian'], {'env_file': 'C:/coworker/access.txt',
                                                'base_url': 'https://example.atlassian.net'})
        self.assertNotIn('C:/owner/access.txt', shown[0])
        self.assertIn("Not imported (the team owner's personal settings):\n"
                      "• The team owner's Atlassian credential file", shown[0])

    def test_values_nested_deeper_than_eight_levels_are_refused_before_the_review(self):
        def nested(lists):
            value = ['ENG']
            for _ in range(lists - 1):
                value = [value]
            return {'atlassian': {'projects': value}}
        four_levels = {'organization': {'accounts': {'web': {'description': 'WEB API account work'}}}}
        for profile in (four_levels, nested(6)):   # nested(6): the profile, its section and six lists = 8 levels.
            with self.subTest(levels=str(profile)[:30]):
                self.assertEqual(importer.read_profile(self.profile_file(profile)), profile)
        for lists in (7, 600):
            with self.subTest(lists=lists):
                with self.assertRaises(importer.ProfileImportError) as caught:
                    importer.read_profile(self.profile_file(nested(lists)))
                self.assertEqual(str(caught.exception), f'{importer.NOT_A_PROFILE} Nothing was imported.')
        message, saved = window.import_profile(None, None, None, self.config_path,
                                               choose=lambda parent: self.profile_file(nested(600)),
                                               review=lambda *args: self.fail('A refused profile is never reviewed'))
        self.assertEqual((message, saved), (f'{importer.NOT_A_PROFILE} Nothing was imported.', None))

    def test_values_show_lists_with_commas_and_objects_by_name_never_raw_json(self):
        plan = importer.prepare_import(self.config_path, self.profile_file(PROFILE))
        text = importer.describe(plan)
        self.assertIn('• Jira projects: ENG', text)
        self.assertIn('• People tagged on new tickets: Jordan Lee, Sam Patel\n', text)
        self.assertIn('• Default Jira team\n', text)
        for identifier in ('557058:', PROFILE['atlassian']['default_team_id']):
            self.assertNotIn(identifier, text)   # People and the team by name only, never their ids.
        self.assertIn('• Sign-in servers: example-mcp', text)
        self.assertIn('• Console and sign-in hosts: Console: console.example.test; Sign-in: api.example.test', text)
        self.assertIn('• Account kinds: web (Description: WEB API/MCP account work; Connection: example-mcp)', text)
        self.assertIn('Manage tools and knowledge (mcp:tooling, Live Audited, Off by default)', text)
        self.assertIn('Sprint: customfield_10038', text)
        for raw in ('{"', '["', '":', '_prefix', 'testing_instructions', 'True'):
            self.assertNotIn(raw, text)

    def test_every_replaced_value_is_shown_in_full_before_anything_is_written(self):
        long_folder = '~/Desktop/a-very-long-folder-name/and-another-one/and-one-more/projects'
        saved = {**self.saved, 'organization': {'work_collection': long_folder}}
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
        self.assertIn(f'• Work collection folder: {long_folder} → ~/Desktop/projects', text)
        self.assertNotIn('Credentials are never imported', text)   # A fixed label above the buttons says it.
        self.assertIn('Credentials are never imported', window.SAFE_NOTE)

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
        self.assertEqual(written['organization'], WITHOUT_PERSONAL['organization'])
        self.assertNotIn('owner_account_ids', written['atlassian'])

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
        self.assertEqual(str(caught.exception), 'The value for Console and sign-in hosts cannot be used. Ask the team '
                                                'owner for a corrected profile file. Nothing was imported.')

    def test_the_worker_connection_rules_also_run(self):
        token_server = {'connections': {'oauth_servers': {'example-mcp': {'url': 'https://mcp.example.test',
                                                                          'token': 'later-value'}}}}
        nine_servers = {'connections': {'oauth_servers': {f'server-{number}': {} for number in range(9)}}}
        for profile in (token_server, nine_servers):
            with self.subTest(profile=profile):
                importer.read_profile(self.profile_file(profile))   # Passes the file checks; the worker rules refuse it.
                with self.assertRaises(importer.ProfileImportError) as caught:
                    importer.prepare_import(self.config_path, self.profile_file(profile))
                self.assertEqual(str(caught.exception), 'The sign-in connections in the profile cannot be used. Ask '
                                                        'the team owner for a corrected profile file. Nothing was imported.')

    def test_keys_outside_the_profile_and_credentials_are_refused(self):
        cases = (({**PROFILE, 'client_id': '00000000-0000-0000-0000-000000000000'}, 'not part of an organization profile'),
                 ({'atlassian': {'base_url': 'https://example.atlassian.net', 'token': 'x'}}, 'not part of an organization profile'),
                 ({'reply_behavior': {'native_trigger_scope': 'anyone'}}, 'not part of an organization profile'),
                 ({'jenkins': {'url': 'https://ci.example.test?token=ghp_' + 'a' * 36}}, 'password or token'),
                 ({'jenkins': ['https://ci.example.test']}, 'The Jenkins part of the profile must be a set of named values'),
                 ({'jenkins': {}}, 'empty'),
                 ({'organization': {'owner': PROFILE['organization']['owner']}}, "only the team owner's personal settings"),
                 ('[1, 2]', 'not an organization profile'),
                 ('{"jenkins": ', 'not an organization profile'),
                 ('[' * 65000, 'not an organization profile'),
                 ('{"jenkins": {"url": ' + '[' * 30000 + ']' * 30000 + '}}', 'not an organization profile'))
        for value, expected in cases:
            with self.subTest(expected=expected, value=str(value)[:40]):
                with self.assertRaises(importer.ProfileImportError) as caught:
                    importer.read_profile(self.profile_file(value))
                message = str(caught.exception)
                self.assertIn(expected, message)
                self.assertTrue(message.endswith(' Nothing was imported.'), message)
                for internal in ('ghp_', '_', 'client', 'atlassian', 'jenkins.', 'reply', 'private', 'configuration'):
                    self.assertNotIn(internal, message)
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
        self.assertEqual(message, 'Settings changed while you were reviewing. Import the profile again. Nothing was imported.')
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
                body = dialog.winfo_children()[0]
                seen['labels'] = [str(child.cget('text')) for child in body.winfo_children()
                                  if child.winfo_class() == 'TLabel']
                seen['note_above_buttons'] = (body.winfo_children()[2].winfo_class() == 'TLabel'
                                              and body.winfo_children()[3].winfo_class() == 'TFrame')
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
        self.assertEqual(seen['labels'], ['Review before importing', window.SAFE_NOTE])
        self.assertTrue(seen['note_above_buttons'])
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
