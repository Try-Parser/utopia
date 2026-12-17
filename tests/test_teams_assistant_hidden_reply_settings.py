"""Reply settings the desktop form does not show keep their saved values on every save (Reply behavior and Settings)."""
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.behavior import reply_behavior
from teams_assistant.behavior_updates import save_reply_behavior
from teams_assistant.desktop import BehaviorDraft, Companion
from teams_assistant.desktop_controller import save_settings
from teams_assistant.desktop_local_ai import TRIGGER_SCOPES
from teams_assistant.desktop_settings import FORM_SWITCHES, FORM_TEXT_KEYS

HIDDEN = {'native_watched_repositories': ['api-service', 'web-app'],
          'native_owner_user_ids': ['11111111-2222-4333-8444-555555555555'],
          'native_runs_per_day': 12, 'native_runs_per_sender_hour': 3, 'native_queue_depth': 2,
          'native_protected_branches': ['release-*'], 'native_model_order': ['claude-opus-5-5'],
          'native_effort': {'work': 'medium', 'conversation': 'low'}, 'native_chat_timeout_seconds': 300,
          'native_jenkins_jobs': ['team/build-api'], 'native_jira_projects': ['PROJ'],
          'watched_group_chats': ['19:watched-chat@thread.v2'], 'ignored_chat_topic_prefixes': ['[Other team]']}
CHOICES = {'tone': {'Natural': 'natural', 'Professional': 'professional', 'Direct': 'direct'},
           'length': {'Short': 'short', 'Balanced': 'balanced', 'Detailed': 'detailed'},
           'clarification': {'Answer the supported part first': 'answer_first',
                             'Ask when more information is needed': 'ask_when_needed'},
           'acknowledgement_mode': {'Natural': 'natural', 'Exact text': 'fixed'},
           'native_trigger_scope': TRIGGER_SCOPES}
FORM_KEYS = set(FORM_TEXT_KEYS) | set(FORM_SWITCHES) | {'native_trigger_scope', 'instructions', 'examples', 'work_folders'}


class Value:
    def __init__(self, value):
        self.value = value

    def get(self, *args):
        return self.value

    def set(self, value):
        self.value = value


class HiddenReplySettingsTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'config.json'
        saved = {'provider': 'auto', 'send_mode': 'auto',
                 'client_id': '11111111-1111-4111-8111-111111111111',
                 'tenant_id': '22222222-2222-4222-8222-222222222222',
                 'webhook': {'public_url': '', 'port': 8791, 'mode': 'manual'},
                 'reply_behavior': {**reply_behavior({}), **HIDDEN}}
        self.assertEqual({key: reply_behavior(saved)[key] for key in HIDDEN}, HIDDEN)   # Valid, not defaults.
        self.path.write_text(json.dumps(saved), encoding='utf-8')

    def form(self):
        """The Reply behavior form's own fields, loaded from the saved settings, with one visible edit."""
        saved = reply_behavior(json.loads(self.path.read_text(encoding='utf-8')))
        variables = {}
        for key in (*FORM_TEXT_KEYS, *FORM_SWITCHES, 'native_trigger_scope'):
            value = saved[key]
            variables[key] = Value(next((label for label, code in CHOICES.get(key, {}).items() if code == value), value))
        variables['length'].set('Detailed')
        return SimpleNamespace(behavior_vars=variables, behavior_choices=CHOICES, behavior_examples=[],
                               behavior_instructions=Value(saved['instructions']), behavior_work_folders=[])

    def saved_behavior(self):
        return json.loads(self.path.read_text(encoding='utf-8'))['reply_behavior']

    def test_the_form_hands_over_only_the_settings_it_shows(self):
        collected = Companion._collect_behavior(self.form())
        self.assertEqual(set(collected), FORM_KEYS)
        self.assertEqual(collected['length'], 'detailed')

    def test_saving_reply_behavior_keeps_every_hidden_setting(self):
        save_reply_behavior(self.path, Companion._collect_behavior(self.form()))
        saved = self.saved_behavior()
        self.assertEqual(saved['length'], 'detailed')
        self.assertEqual({key: saved[key] for key in HIDDEN}, HIDDEN)

    def test_save_settings_keeps_every_hidden_setting(self):
        save_settings(self.path, 'auto', 'draft', '', 8791, reply_behavior=Companion._collect_behavior(self.form()))
        config = json.loads(self.path.read_text(encoding='utf-8'))
        self.assertEqual(config['send_mode'], 'draft')
        self.assertEqual(config['reply_behavior']['length'], 'detailed')
        self.assertEqual({key: config['reply_behavior'][key] for key in HIDDEN}, HIDDEN)


class RealTkHiddenReplySettingsTests(HiddenReplySettingsTests):
    """The real Reply behavior tab (needs Tk and a display; skipped in the headless tooling container)."""
    def setUp(self):
        try:
            import tkinter as tk
            from tkinter import ttk
            self.root = tk.Tk()
        except Exception:   # ImportError without Tk libraries, TclError without a display.
            raise unittest.SkipTest('Tk with a display is required for the real Reply behavior proof.') from None
        self.root.withdraw()
        self.addCleanup(self.root.destroy)
        super().setUp()
        companion = Companion.__new__(Companion)
        companion.tk, companion.ttk, companion.root = tk, ttk, self.root
        companion.tabs = ttk.Notebook(self.root)
        companion.view, companion.behavior_loading, companion.behavior_draft = None, False, BehaviorDraft()
        companion._make_behavior_tab()
        companion._load_behavior(reply_behavior(json.loads(self.path.read_text(encoding='utf-8'))), [])
        self.companion = companion

    def form(self):
        self.assertEqual(set(self.companion.behavior_vars),
                         set(FORM_TEXT_KEYS) | set(FORM_SWITCHES) | {'native_trigger_scope'})
        self.companion.behavior_vars['length'].set('Detailed')
        return self.companion


if __name__ == '__main__':
    unittest.main()
