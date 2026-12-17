"""Validated owner voice and broker-enforced capability preferences."""
import json
from pathlib import PurePosixPath, PureWindowsPath
import re

from .privacy import contains_sensitive_material


def owner_activity_policy():
    """Trusted voice/evidence rules; never infer authorship from project docs."""
    return {
        'speaker': 'account_owner',
        'work_voice': 'first_person_activity',
        'owner_activity_requires': 'cited_visible_or_final_work_report',
        'provider_names': 'only_when_provenance_requested_or_the_task_subject',
        'unsupported_completion_allowed': False,
        'pretend_combined_coverage_allowed': False,
        'automation_identity': 'truthful_when_asked',
        'credential_values': 'never_sent',
    }


DEFAULTS = {
    'display_name': '', 'role': 'Senior software engineer', 'tone': 'natural',
    'length': 'balanced', 'clarification': 'answer_first', 'instructions': '',
    'examples': [], 'direct_messages': True, 'group_mentions': True,
    'channel_mentions': True, 'general_chat': True, 'acknowledgement': True,
    'acknowledgement_text': 'Let me check that for you.',
    'acknowledgement_delay': 8, 'memory_turns': 6, 'daily_activity': True,
    'work_folders': [],
    'acknowledgement_mode': 'natural',
    'image_analysis': True, 'reactions': True, 'selective_replies': True,
    # Text of files a sender attaches in a chat (W3): off until the owner allows it and approves file reading.
    'attached_files': False,
    'conversation_learning': True,
    # Jarvis (owner 2026-12-14): proactive briefings in the owner's private chat (morning, while away, someone waiting).
    'owner_briefings': True,
    # Jarvis voice: the name the owner says to talk to the assistant (never display_name, which is the owner's).
    'assistant_name': 'Jarvis', 'listen_for_name': True,
    'discover_channels': False,
    # Group chats answered without an @-mention (Graph chat ids), and chats never answered by topic prefix.
    'watched_group_chats': [], 'ignored_chat_topic_prefixes': [],
    'web_research': True, 'jira_comments': True,
    'code_edits': False, 'project_checks': False,
    # Owner decision 2026-11-03: owner-scoped Confluence edits and Jira comments are on.
    'confluence_edits': True, 'jira_comment_writes': True,
    # Owner decision 2026-11-03: Jira issue create/update/transition and Bitbucket PR review are on.
    'jira_issue_writes': True, 'pr_reviews': True,
    'native_timeout_seconds': 900, 'native_workspace': '',
    # Guarded native coworker execution (ADR 0042): who may trigger it, extra protected
    # branch patterns on top of master/main, delivery allowlists and run budgets.
    'native_trigger_scope': 'anyone', 'native_protected_branches': [],
    'native_jenkins_jobs': [], 'native_jira_projects': [],
    'native_runs_per_sender_hour': 20, 'native_runs_per_sender_day': 100,
    'native_runs_per_day': 300, 'native_queue_depth': 5, 'native_delivery_caps': {},
    # Owner Bitbucket repositories whose protected heads every native run compares before/after; the organization's
    # list is local configuration. Local checkout origins in the work folders are always added.
    'native_watched_repositories': [],
    # Chat questions get a shorter native run than the general limit; the stricter one applies.
    'native_chat_timeout_seconds': 600,
    # The owner's other Teams accounts (Entra object ids): his own messages come from these, never the signed-in one.
    'native_owner_user_ids': [],
    # Native Claude runs (owner memory always-use-fable-5): first model, then the fallbacks when it is limited or unavailable.
    'native_model_order': ['claude-fable-5-1', 'claude-opus-5-5'],
    # Reasoning effort per turn kind; the classifier decides the kind (needs_execution).
    'native_effort': {'work': 'high', 'conversation': 'medium'},
}
NATIVE_EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')
ASSISTANT_NAME = re.compile(r'[A-Za-z]+( [A-Za-z]+)*')   # Plain letters: spoken and matched by the wake grammar.
# Settings of the retired two-mode design (one path since 2026-11-04): read and ignored, never written again.
RETIRED = frozenset(('native_execution', 'native_access'))
_CHOICES = {'tone': ('natural', 'professional', 'direct'),
            'length': ('short', 'balanced', 'detailed'),
            'clarification': ('answer_first', 'ask_when_needed'),
            'acknowledgement_mode': ('natural', 'fixed'),
            'native_trigger_scope': ('anyone', 'owner_only')}
_BOOLEANS = ('direct_messages', 'group_mentions', 'channel_mentions',
             'general_chat', 'acknowledgement', 'daily_activity',
             'image_analysis', 'attached_files', 'reactions', 'selective_replies', 'conversation_learning', 'owner_briefings', 'listen_for_name', 'discover_channels',
             'web_research', 'jira_comments', 'code_edits', 'project_checks',
             'confluence_edits', 'jira_comment_writes', 'jira_issue_writes', 'pr_reviews')


def _text(value, limit, *, empty=True):
    if (not isinstance(value, str) or len(value) > limit
            or (not empty and not value.strip())
            or any(ord(c) < 32 and c not in '\n\t' for c in value)
            or any(0xD800 <= ord(c) <= 0xDFFF for c in value)
            or contains_sensitive_material(value)):
        raise ValueError('Reply preferences contain invalid or sensitive text.')
    return value.strip()


def reply_behavior(config):
    """Return a fresh complete preference dictionary; invalid input fails closed."""
    value = config.get('reply_behavior', {})
    if isinstance(value, dict):
        value = {key: item for key, item in value.items() if key not in RETIRED}
    if not isinstance(value, dict) or set(value) - set(DEFAULTS):
        raise ValueError('Reply behavior has unsupported settings.')
    result = {**DEFAULTS, **value}
    if 'acknowledgement_delay' not in value and 'progress_delay_seconds' in config:
        result['acknowledgement_delay'] = config['progress_delay_seconds']
    if ('acknowledgement_mode' not in value and 'acknowledgement_text' in value
            and value['acknowledgement_text'] != DEFAULTS['acknowledgement_text']):
        result['acknowledgement_mode'] = 'fixed'
    for key, choices in _CHOICES.items():
        if result[key] not in choices:
            raise ValueError('Choose a listed reply style.')
    for key in _BOOLEANS:
        if type(result[key]) is not bool:
            raise ValueError('Reply switches must be on or off.')
    for key, low, high in (('acknowledgement_delay', 0, 60), ('memory_turns', 1, 10),
                          ('native_timeout_seconds', 60, 1800), ('native_chat_timeout_seconds', 60, 1800)):
        if type(result[key]) is not int or not low <= result[key] <= high:
            raise ValueError('Reply timing, native run limit or memory depth is outside its allowed range.')
    for key, limit in (('display_name', 120), ('role', 160), ('instructions', 4000),
                       ('acknowledgement_text', 240)):
        result[key] = _text(result[key], limit, empty=key in ('display_name', 'instructions'))
    name = ' '.join(_text(result['assistant_name'], 30, empty=False).split())
    if not ASSISTANT_NAME.fullmatch(name):
        raise ValueError('The assistant name must be 1 to 30 letters and spaces.')
    result['assistant_name'] = name
    workspace = _text(result['native_workspace'], 2048)
    if workspace:
        win, posix = PureWindowsPath(workspace), PurePosixPath(workspace)
        if (not (win.is_absolute() or posix.is_absolute()) or workspace.startswith(('\\\\', '//'))
                or '..' in win.parts or '..' in posix.parts or '\n' in workspace or '\t' in workspace):
            raise ValueError('The native workspace must be an absolute local folder path.')
    result['native_workspace'] = workspace
    _chat_scope_preferences(result)
    _native_guard_preferences(result)
    examples = result['examples']
    if not isinstance(examples, list) or len(examples) > 5:
        raise ValueError('Use at most five teaching examples.')
    result['examples'] = []
    for example in examples:
        if not isinstance(example, dict) or set(example) != {'incoming', 'preferred_reply'}:
            raise ValueError('Each teaching example needs an incoming message and preferred reply.')
        result['examples'].append({'incoming': _text(example['incoming'], 1000, empty=False),
                                   'preferred_reply': _text(example['preferred_reply'], 2000, empty=False)})
    folders = result['work_folders']
    if not isinstance(folders, list) or len(folders) > 20:
        raise ValueError('Choose at most twenty local work folders.')
    result['work_folders'] = []
    for folder in folders:
        folder = _text(folder, 2048, empty=False)
        win, posix = PureWindowsPath(folder), PurePosixPath(folder)
        if (not (win.is_absolute() or posix.is_absolute()) or folder.startswith(('\\\\', '//'))
                or '..' in win.parts or '..' in posix.parts
                or '\n' in folder or '\t' in folder):
            raise ValueError('Knowledge folders must use absolute local paths.')
        if folder not in result['work_folders']:
            result['work_folders'].append(folder)
    return result


def _chat_scope_preferences(result):
    """Watched group chat ids and ignored topic prefixes; invalid values fail closed."""
    chats = result['watched_group_chats']
    if (not isinstance(chats, list) or len(chats) > 50
            or not all(isinstance(item, str) and re.fullmatch(r'19:[A-Za-z0-9_.:@-]{1,250}', item) for item in chats)):
        raise ValueError('Watched group chats must be a short list of Teams chat ids.')
    result['watched_group_chats'] = list(dict.fromkeys(chats))
    prefixes = result['ignored_chat_topic_prefixes']
    if not isinstance(prefixes, list) or len(prefixes) > 20:
        raise ValueError('Use at most twenty ignored chat topic prefixes.')
    result['ignored_chat_topic_prefixes'] = list(dict.fromkeys(_text(item, 120, empty=False) for item in prefixes))


def _native_guard_preferences(result):
    """Validate guarded-native allowlists and budgets in place; invalid values fail closed."""
    from .native_audit import BUDGET_MAXIMA, DELIVERY_CAP_MAXIMA
    from .native_guard import GuardRefusal, protected_patterns
    try:
        protected_patterns({'native_protected_branches': result['native_protected_branches']})
    except GuardRefusal:
        raise ValueError('Protected branch patterns must be short branch names or wildcards.') from None
    if len(result['native_protected_branches']) > 20:
        raise ValueError('Use at most twenty protected branch patterns.')
    result['native_protected_branches'] = list(dict.fromkeys(item.strip() for item in result['native_protected_branches']))
    models = result['native_model_order']
    if (not isinstance(models, list) or not 1 <= len(models) <= 4
            or not all(isinstance(model, str) and re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:\[\]-]{0,119}', model) for model in models)):
        raise ValueError('Native models must be one to four model ids, preferred first.')
    result['native_model_order'] = list(dict.fromkeys(models))
    effort = result['native_effort']
    if (not isinstance(effort, dict) or set(effort) != {'work', 'conversation'}
            or not all(value in NATIVE_EFFORTS for value in effort.values())):
        raise ValueError('Native effort needs a work and a conversation level (low, medium, high, xhigh or max).')
    result['native_effort'] = dict(effort)
    for key, pattern, label in (('native_jenkins_jobs', r'[A-Za-z0-9_.-]{1,100}(?:/[A-Za-z0-9_.-]{1,100}){0,5}', 'Jenkins jobs'),
                                ('native_jira_projects', r'[A-Z][A-Z0-9_]{1,9}', 'Jira project keys')):
        values = result[key]
        if (not isinstance(values, list) or len(values) > 50
                or not all(isinstance(value, str) and re.fullmatch(pattern, value) and '..' not in value for value in values)):
            raise ValueError('Native ' + label + ' must be a short list of valid names.')
        result[key] = list(dict.fromkeys(values))
    for key, high in BUDGET_MAXIMA.items():
        if type(result[key]) is not int or not 0 <= result[key] <= high:
            raise ValueError('Native run budgets are outside their allowed range.')
    caps = result['native_delivery_caps']
    if (not isinstance(caps, dict) or set(caps) - set(DELIVERY_CAP_MAXIMA)
            or any(type(value) is not int or not 0 <= value <= DELIVERY_CAP_MAXIMA[kind] for kind, value in caps.items())):
        raise ValueError('Native delivery caps are outside their allowed range.')
    result['native_delivery_caps'] = dict(caps)
    watched = result['native_watched_repositories']
    if (not isinstance(watched, list) or len(watched) > 100
            or not all(isinstance(slug, str) and re.fullmatch(r'[a-z0-9][a-z0-9_.-]{0,62}', slug) for slug in watched)):
        raise ValueError('Watched repositories must be a short list of Bitbucket repository slugs.')
    result['native_watched_repositories'] = list(dict.fromkeys(watched))
    owners = result['native_owner_user_ids']
    if (not isinstance(owners, list) or len(owners) > 10
            or not all(isinstance(item, str) and re.fullmatch(r'[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}', item) for item in owners)):
        raise ValueError('Owner account ids must be a short list of Microsoft Entra object ids.')
    result['native_owner_user_ids'] = list(dict.fromkeys(owners))


def is_daily_status(question, history=()):
    """Recognize work-update requests without treating arbitrary acronyms as tools."""
    if not isinstance(question, str):
        return False
    text = question[:12000]
    return bool(re.search(r'\b(?:DSM|daily\s+(?:stand[ -]?up|status|update)|stand[ -]?up)\b'
                          r'|\b(?:what|which|summari[sz]e|share|give|tell|show|update).{0,65}'
                          r'\b(?:work(?:ed|ing)?|activit(?:y|ies)|tasks?|progress|done|did)\b.{0,40}\b(?:today|this morning|now)\b'
                          r'|\b(?:today[\x27\u2019]?s)\s+(?:work|activit(?:y|ies)|tasks?|progress|update)\b',
                          text, re.I))


def is_work_activity_request(question):
    if is_daily_status(question):
        return True
    if not isinstance(question, str):
        return False
    text = question[:12000]
    if (re.search(r'\b(?:history|records?)\b', text, re.I)
            and re.search(r'\b(?:claude|codex|AI|agents?|sessions?)\b', text, re.I)):
        return True
    from .activity_dates import has_day_reference
    if (has_day_reference(text)
            and re.search(r'\b(?:work(?:ed|ing)?|activit(?:y|ies)|tasks?|updates?|sessions?)\b', text, re.I)):
        return not bool(re.search(r'\b(?:planned|planning|plans?|scheduled|schedule|releas(?:e|ed|es|ing)|sprints?|tickets?|issues?)\b'
                                  r'|\b[A-Z][A-Z0-9_]{1,20}-\d+\b', text, re.I))
    if re.search(r'\b(?:history|records?)\b', text, re.I) and re.search(r'\bwork\b', text, re.I):
        return True
    return bool(re.search(r'\b(?:current(?:ly)?|right now|now|latest)\b', text, re.I)
                and re.search(r'\b(?:sessions?|agents?|work(?:ing)?|activit(?:y|ies))\b', text, re.I))


def behavior_prompt(config):
    """Owner voice preferences are separate from untrusted conversation/source data."""
    preferences = reply_behavior(config)
    voice = {key: preferences[key] for key in ('display_name', 'role', 'tone', 'length',
                                              'clarification', 'instructions', 'examples')}
    from .behavior_settings import reply_length_guidance
    return (
        'LOCAL ACCOUNT OWNER PREFERENCES (voice only; fixed privacy, truthfulness, evidence, '
        'recipient and investigation-tool boundaries take precedence):\n' + json.dumps(voice, ensure_ascii=True)
        + '\nUse the account name and role for ordinary identity questions when supplied. '
        + '\nLOCAL OWNER WORK POLICY: ' + json.dumps(owner_activity_policy(), ensure_ascii=True)
        + '\nDescribe supported owner work in the first person. Provider/session/source names '
        'are provenance, not separate people doing the owner\'s work. Keep provenance internal '
        'unless asked, or when the provider itself is the task subject. '
        'Represent the account in its chosen voice; never invent personal life or deny automation '
        'when directly asked. Use conversation history before asking a question. Do not ask again '
        'for information already given. With answer_first, answer supported parts directly and '
        'ask at most one essential missing detail. A missing work source means say what is '
        'unavailable rather than repeat the same clarification. Teaching examples illustrate '
        'style and are not evidence that their example facts happened today.'
        + '\n' + reply_length_guidance(config)
    )
