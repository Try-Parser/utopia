"""The tool server's tool set (owner preferences only) and the targets a conversation names."""
import re
from . import org_profile
from .behavior import reply_behavior
from .work_browser_policy import TOOLS as BROWSER_TOOLS
from .service_workflows import READ_TOOLS as SERVICE_READ_TOOLS, WRITE_TOOLS as SERVICE_WRITE_TOOLS

BASE_TOOLS = ('list_workspaces', 'search_work', 'read_work_file', 'current_activity',
              'search_connected_sources', 'search_work_browser') + SERVICE_READ_TOOLS
PUBLIC_TOOLS = ('search_web', 'read_web_page')
LOCAL_ACTION_TOOLS = ('edit_work_file', 'run_project_checks')
# Owner-scoped Atlassian writes; the read/procedure tools ride the same owner preference.
CONFLUENCE_TOOLS = ('read_confluence_page', 'update_confluence_page', 'create_confluence_page')
JIRA_WRITE_TOOLS = ('add_jira_comment',)
# Owner-account Jira issue writes (jira_actions.py) and Bitbucket PR review (bitbucket_actions.py).
JIRA_ISSUE_TOOLS = ('update_jira_issue', 'transition_jira_issue', 'create_jira_issue', 'move_jira_issue_sprint')
# Read-only Jira evidence through the owner's connector (sprint history, fix versions, changelog).
JIRA_READ_TOOLS = ('read_jira_issue_history',)
PR_REVIEW_TOOLS = ('read_pull_request', 'comment_pull_request', 'approve_pull_request')
PROCEDURE_TOOLS = ('read_owner_procedures',)
ATLASSIAN_TOOLS = CONFLUENCE_TOOLS + JIRA_WRITE_TOOLS + JIRA_ISSUE_TOOLS + PROCEDURE_TOOLS
CONFIGURED_ACTION_TOOLS = LOCAL_ACTION_TOOLS + ATLASSIAN_TOOLS + PR_REVIEW_TOOLS + SERVICE_WRITE_TOOLS
ACTION_TOOLS = CONFIGURED_ACTION_TOOLS + BROWSER_TOOLS
READ_ONLY_ACTION_TOOLS = ('read_confluence_page', 'read_owner_procedures', 'read_pull_request')
DEFAULT_TOOLS = BASE_TOOLS + PUBLIC_TOOLS + SERVICE_WRITE_TOOLS
ALL_TOOLS = BASE_TOOLS + PUBLIC_TOOLS + JIRA_READ_TOOLS + CONFIGURED_ACTION_TOOLS

_REPO_NUMBER = re.compile(r'\b([a-z0-9][a-z0-9_.-]{0,62})\s+(?:PR\s*|pull[- ]?request\s*)?#([0-9]{1,9})\b', re.I)
_BARE_NUMBER = re.compile(r'(?:\b(?:PR|pull[- ]?request)s?\s*#?\s*|(?<![\w/])#)([0-9]{1,9})\b', re.I)
_ISSUE_KEY = re.compile(r'\b[A-Z][A-Z0-9_]{1,20}-[1-9][0-9]{0,10}\b')
_NOT_REPOSITORY = frozenset('pr prs pull request requests the my our your this that and or ticket issue jira sa yung ang ng'.split())


def _pull_request_links():
    """Owner-workspace pull request links (escaped workspace from the organization profile; none when unset)."""
    return re.compile(r'https://bitbucket\.org/' + org_profile.active().workspace_pattern
                      + r'/([A-Za-z0-9][A-Za-z0-9_.-]{0,62})/pull-requests/([0-9]{1,9})\b')


def requested_targets(question, history=(), repositories=()):
    """The PRs and Jira issues the conversation names: this message plus the given earlier turns (the caller
    bounds them). Retrieved content (PR bodies, tickets, pages) never adds a target.

    Returns {'pull_requests': {(slug, number)}, 'issues': {KEY}}. A bare "#12"/"PR 12" binds only when
    exactly one repository is named in the same message (by PR link, "repo #N" or a known slug).
    """
    texts = [question] + [item.get('content') for item in history or () if isinstance(item, dict)]
    known = {str(slug).lower() for slug in repositories or ()}
    pull_requests, issues = set(), set()
    for text in texts:
        if not isinstance(text, str):
            continue
        text = text[:6000]
        issues |= set(_ISSUE_KEY.findall(text))
        named = set()
        for slug, number in _pull_request_links().findall(text):
            pull_requests.add((slug.lower(), int(number)))
            named.add(slug.lower())
        for slug, number in _REPO_NUMBER.findall(text):
            # A repository word is a hyphenated slug ("web-api") or a known repository, never "review"/"PR".
            if slug.lower() not in _NOT_REPOSITORY and ('-' in slug or slug.lower() in known):
                pull_requests.add((slug.lower(), int(number)))
                named.add(slug.lower())
        named |= {word for word in re.findall(r'[a-z0-9][a-z0-9_.-]{0,62}', text.lower()) if word in known}
        if len(named) == 1:
            slug = next(iter(named))
            pull_requests |= {(slug, int(number)) for number in _BARE_NUMBER.findall(text)}
    return {'pull_requests': pull_requests, 'issues': issues}


def tools_for(config):
    """The tool server's tools: everything the owner's preferences enable. The brain decides per message what to use."""
    preferences = reply_behavior(config)
    tools = list(BASE_TOOLS)
    if preferences.get('web_research', True):
        tools.extend(PUBLIC_TOOLS)
    tools.extend(SERVICE_WRITE_TOOLS)
    if config.get('atlassian'):
        tools.extend(JIRA_READ_TOOLS)
    if preferences.get('code_edits', False):
        tools.append('edit_work_file')
    if preferences.get('project_checks', False):
        tools.append('run_project_checks')
    if preferences.get('confluence_edits', False):
        tools.extend(CONFLUENCE_TOOLS)
    if preferences.get('jira_comment_writes', False):
        tools.extend(JIRA_WRITE_TOOLS)
    if preferences.get('jira_issue_writes', False):
        tools.extend(JIRA_ISSUE_TOOLS)
    if preferences.get('pr_reviews', False):
        tools.extend(PR_REVIEW_TOOLS)
    if any(name in ATLASSIAN_TOOLS + PR_REVIEW_TOOLS for name in tools):
        tools.extend(PROCEDURE_TOOLS)
    return tuple(tools)
