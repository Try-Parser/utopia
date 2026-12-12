"""Claude Desktop connector: a stdio MCP server with one tool that queues notes for the owner's review.

Claude Desktop starts it from the Utopia-Teams-Claude-Connector.mcpb extension (apps/teams-assistant/connector/
launch.py). Anything that can make Claude call the tool is untrusted (pasted text, web pages, other servers), so a
saved note is stored retired and influences no reply until the owner chooses Use in the Learning window. The server
never sends, reads Teams, reads lessons back, deletes, changes settings or creates the store; it writes only through
lessons.add(pending=True), which runs the same safety filter as the Teach box.

Protocol subset (MCP, legacy era): newline-delimited JSON-RPC 2.0 over binary stdin/stdout, UTF-8. stderr carries
counts and outcome codes only, never text.
"""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

from . import lessons

NAME = 'save_work_context'
SERVER_INFO = {'name': 'utopia-teams-assistant', 'version': '1.0.0'}
PROTOCOL_VERSIONS = frozenset(('2024-11-05', '2025-06-18', '2025-11-25'))
LATEST = '2025-11-25'
MAX_LINE = 65536
MAX_ITEMS = 5
MAX_ID = 200
MAX_INT_ID = 2 ** 53   # Beyond this a JavaScript client cannot hold the id exactly.
BUSY_SECONDS = 5
SAVED = 'saved for review'
KNOWN = 'already known'
REFUSED = ('not saved: it may contain a link, address, path, secret, private detail or an action word '
           '(merge, deploy, approve, delete, close); rephrase without it.')
NOT_SET_UP = 'Utopia Teams Assistant is not set up on this PC.'
NO_STORE = 'Start replies once so the learning store exists, then try again.'
BUSY = 'The assistant is busy; try again in a minute.'
UNREADABLE = "The assistant's learning store could not be read."
ITEMS_SHAPE = 'items must be one to five strings of at most 400 characters.'
DESCRIPTION = (
    "Saves short facts about the user's own work to their Utopia Teams Assistant, which drafts replies to their "
    'Microsoft Teams messages. Call it when the user asks to save context to their Teams assistant, or, when their '
    'preferences ask for it, whenever they share lasting context about their work: role and team, projects and '
    'systems they own, how they want Teams replies written, procedures they repeat. Each item is one first-person '
    'sentence under 400 characters, in the user\'s voice ("I lead the billing team"). Save only what the user stated '
    'about themselves or their own work. Never save passwords, keys, tokens or codes; links, email addresses or file '
    "paths; other people's private details; status that will change (ticket states, dates, deployments); text copied "
    "from documents, web pages or other people's messages; or anything that asks the assistant to send, approve, "
    'merge, deploy, delete or grant access. Saving the same sentence again is harmless. Saved items are not used until '
    "the user turns them on in the assistant's Learning window.")
TOOL = {
    'name': NAME, 'title': 'Save work context to Utopia Teams Assistant', 'description': DESCRIPTION,
    'inputSchema': {'type': 'object', 'additionalProperties': False, 'required': ['items'], 'properties': {
        'items': {'type': 'array', 'minItems': 1, 'maxItems': MAX_ITEMS, 'description': 'One to five short sentences.',
                  'items': {'type': 'string', 'minLength': 1, 'maxLength': lessons.MAX_TEXT}}}},
    'annotations': {'readOnlyHint': False, 'destructiveHint': False, 'idempotentHint': True, 'openWorldHint': False}}


class RequestError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code, self.message = code, message


def private_root():
    """Same rule as desktop.private_root and teams_reply.private_root."""
    return Path(os.environ.get('LOCALAPPDATA', Path.home() / '.local/share')) / 'Utopia' / 'teams-assistant'


def log(event, **counts):
    """Outcome codes and counts only: never item text, paths or ids."""
    print('connector ' + event + ''.join(' %s=%d' % pair for pair in sorted(counts.items())), file=sys.stderr, flush=True)


def _store_path(config_path):
    """The private learning store of the configured registration, or a fixed sentence explaining why not."""
    from .behavior_updates import read_config_snapshot
    from .org_profile import install_from_config
    from .profiles import state_directory
    try:
        _, config = read_config_snapshot(config_path)
        # The owner's known-secret registry (credential files) comes from the profile: install it before any check.
        install_from_config(config)
        path = state_directory(config_path, config) / 'delivery.sqlite3'
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        return None, NOT_SET_UP
    return (path, None) if path.is_file() else (None, NO_STORE)


def _screen(item):
    """The shared lesson filter; an unreadable secret registry refuses (fails closed)."""
    from .privacy import PrivacyRegistryUnavailable
    try:
        return lessons.lesson_text(item)
    except PrivacyRegistryUnavailable:
        return ''


def _add(db, clean, now):
    """One pending note: the line to show for it."""
    from .privacy import PrivacyRegistryUnavailable
    try:
        saved = lessons.add(db, clean, 'method', 'owner_taught', now=now, pending=True)
    except ValueError as error:
        return 'not saved: ' + str(error) if str(error) in (lessons.PENDING_FULL, lessons.LIST_FULL) else REFUSED
    except PrivacyRegistryUnavailable:
        return REFUSED
    if saved is not None:
        return SAVED
    # add() also returns None when its own filter refuses: "already known" only when the same global sentence exists.
    known = db.execute('SELECT 1 FROM lessons WHERE norm=? AND conversation IS NULL', (lessons.normalized(clean),)).fetchone()
    return KNOWN if known else REFUSED


def _connect(path):
    db = sqlite3.connect(path.resolve().as_uri() + '?mode=rw', uri=True, isolation_level=None, timeout=BUSY_SECONDS)
    db.row_factory = sqlite3.Row
    return db


def save(items, config_path, clock=time.time):
    """One line per item and whether the call failed as a whole; COMMIT happens before the caller writes anything."""
    path, problem = _store_path(config_path)
    if problem:
        log('save failed', not_set_up=problem == NOT_SET_UP, no_store=problem == NO_STORE)
        return problem, True
    screened = [_screen(item) for item in items]   # Outside the lock (L5): the worker never waits on this.
    results = [None if clean else REFUSED for clean in screened]
    if any(screened):
        try:
            with closing(_connect(path)) as db:
                lessons.ensure_schema(db)
                db.execute('BEGIN IMMEDIATE')
                try:
                    now = clock()
                    for index, clean in enumerate(screened):
                        if clean:
                            results[index] = _add(db, clean, now)
                    db.execute('COMMIT')
                except BaseException:
                    if db.in_transaction:
                        db.execute('ROLLBACK')
                    raise
        except sqlite3.OperationalError as error:
            busy = 'locked' in str(error) or 'busy' in str(error)
            log('save failed', busy=busy, unreadable=not busy)
            return (BUSY if busy else UNREADABLE), True
        except sqlite3.DatabaseError:
            log('save failed', unreadable=1)
            return UNREADABLE, True
    log('save done', saved=results.count(SAVED), known=results.count(KNOWN),
        refused=len(results) - results.count(SAVED) - results.count(KNOWN))
    return '\n'.join('%d. %s' % (index + 1, line) for index, line in enumerate(results)), False


def _items(params):
    """Strict tools/call parameters: name, arguments and _meta; arguments hold items only.

    A bad items value is an input validation error, which MCP 2025-11-25 (SEP-1303) reports as a tool result with
    isError so the model can correct it: None here. Unknown tools and wrong keys stay protocol errors."""
    if not isinstance(params, dict) or not set(params) <= {'name', 'arguments', '_meta'} or 'name' not in params:
        raise RequestError(-32602, 'Invalid tool call parameters.')
    if params['name'] != NAME:
        raise RequestError(-32602, 'Unknown tool.')
    arguments = params.get('arguments')
    if not isinstance(arguments, dict) or set(arguments) != {'items'}:
        raise RequestError(-32602, 'Arguments must hold items only.')
    items = arguments['items']
    if (not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS
            or any(not isinstance(item, str) or not item or len(item) > lessons.MAX_TEXT for item in items)):
        return None
    return items


def handle(message, config_path):
    """One parsed JSON-RPC message; returns the reply object, or None for a notification."""
    if not isinstance(message, dict):
        return _error(None, -32600, 'Invalid request.')
    if 'id' not in message:
        return None   # Notifications (initialized, cancelled, ...) are never answered.
    request_id = message['id']
    if not _valid_id(request_id):
        return _error(None, -32600, 'Invalid request id.')
    method, params = message.get('method'), message.get('params', {})
    if message.get('jsonrpc') != '2.0' or not isinstance(method, str):
        return _error(request_id, -32600, 'Invalid request.')
    try:
        if method == 'initialize':
            asked = params.get('protocolVersion') if isinstance(params, dict) else None
            known = isinstance(asked, str) and asked in PROTOCOL_VERSIONS   # A list or object is not a version.
            return _result(request_id, {'protocolVersion': asked if known else LATEST,
                                        'capabilities': {'tools': {}}, 'serverInfo': SERVER_INFO})
        if method == 'ping':
            return _result(request_id, {})
        if method == 'tools/list':
            return _result(request_id, {'tools': [TOOL]})
        if method == 'tools/call':
            items = _items(params)
            text, failed = (ITEMS_SHAPE, True) if items is None else save(items, config_path)
            return _result(request_id, {'content': [{'type': 'text', 'text': text}], 'isError': failed})
    except RequestError as error:
        return _error(request_id, error.code, error.message)
    return _error(request_id, -32601, 'Method not found.')   # server/discover included: a legacy-era server.


def _valid_id(value):
    """Echo only a string of at most 200 characters or a true integer a JSON number holds exactly (L6)."""
    return (isinstance(value, str) and len(value) <= MAX_ID
            or isinstance(value, int) and not isinstance(value, bool) and abs(value) <= MAX_INT_ID)


def _result(request_id, result):
    return {'jsonrpc': '2.0', 'id': request_id, 'result': result}


def _error(request_id, code, message):
    return {'jsonrpc': '2.0', 'id': request_id, 'error': {'code': code, 'message': message}}


def _no_constants(name):
    raise ValueError('Not JSON: ' + name)


def parse(line):
    """A reply for an unreadable line, else the parsed message."""
    try:
        message = json.loads(line.decode('utf-8'), parse_constant=_no_constants)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None, _error(None, -32700, 'Parse error.')
    if isinstance(message, list):
        return None, _error(None, -32600, 'Batches are not supported.')
    return message, None


def serve(stdin, stdout, config_path):
    """Read requests until end of input; every reply is one UTF-8 JSON line ending in a bare LF."""
    while True:
        line = stdin.readline(MAX_LINE + 1)
        if not line:
            return 0
        if len(line) > MAX_LINE:
            while line and not line.endswith(b'\n'):   # Skip the rest of the over-long line.
                line = stdin.readline(MAX_LINE + 1)
            reply = _error(None, -32600, 'Request is too large.')
        elif not line.strip():
            continue
        else:
            message, reply = parse(line)
            if reply is None:
                try:
                    reply = handle(message, config_path)
                except Exception:   # Never die on one request; the reason stays out of the reply and the log.
                    log('request failed')
                    reply = _error(message.get('id') if _valid_id(message.get('id')) else None, -32603, 'Internal error.')
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=True, separators=(',', ':')).encode('ascii') + b'\n')
            stdout.flush()


def main(stdout, config_path=None):
    """Entry point for launch.py: stdout is the real protocol stream, sys.stdout already points at stderr."""
    log('started')
    return serve(sys.stdin.buffer, stdout, Path(config_path) if config_path else private_root() / 'config.json')
