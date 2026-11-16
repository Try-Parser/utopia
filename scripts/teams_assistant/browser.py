"""Read-only recent work-page navigation metadata from fixed Chromium stores.

This is not live page content or authenticated account evidence. No cookies,
passwords, preferences, arbitrary paths or browser commands are supported.
"""
from contextlib import closing
import configparser
from datetime import datetime, timezone
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import stat
import time
import urllib.parse

from .knowledge import Source, _has_symlink, _tokens, _read_file, _bitbucket_origin, EMAIL
from .privacy import contains_sensitive_material
from .work_activity import _safe_text, PRIVATE_TEXT

MAX_PROFILES = 8
MAX_ROWS = 200
MAX_SOURCES = 4
DAYS = 30
MAX_SECONDS = 2.0
MAX_DATABASE = 64 * 1024 * 1024
CHROMIUM_EPOCH = 11644473600
_PROFILE = re.compile(r'(?:Default|Profile [0-9]{1,3})\Z')
_PRIVATE_ROUTE = re.compile(r'(?:^|[/;=._-])(?:auth(?:entication|orization)?|oauth|sso|login|logout|callback|invite|reset|password|secret|token|profile|account|personal|people|users)(?:$|[/;=._-])', re.I)
_NOTICE = 'Recent visited work-page metadata only; not live page contents, authenticated account identity, session state or proof of current service state.'


def safe_work_url(value, hosts):
    """Return a query-free approved page URL, or withhold the whole record."""
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) < 32 for c in value):
        return ''
    try:
        parsed = urllib.parse.urlsplit(value)
        if (parsed.scheme != 'https' or parsed.hostname not in hosts or parsed.username or parsed.password
                or parsed.port not in (None, 443) or '\\' in value):
            return ''
        path = parsed.path or '/'
        decoded = urllib.parse.unquote(urllib.parse.unquote(path, errors='strict'), errors='strict')
        # A bounded decode cannot certify any remaining percent escape. Reject
        # nested/invalid encodings and alternate separators before registration.
        if (len(path) > 1000 or _PRIVATE_ROUTE.search(decoded) or EMAIL.search(decoded) or '@' in decoded
                or re.search(r'[\x00-\x20\x7f\\%?&#=]|[A-Za-z0-9_-]{64,}', decoded)
                or any(part in ('.', '..') for part in decoded.split('/'))
                or contains_sensitive_material(decoded) or PRIVATE_TEXT.search(decoded)):
            return ''
        return 'https://' + parsed.hostname + path
    except (ValueError, UnicodeError):
        return ''


def approved_hosts(config):
    hosts = {'teams.microsoft.com', 'teams.cloud.microsoft', 'bitbucket.org'}
    atlassian = config.get('atlassian')
    if isinstance(atlassian, dict):
        try:
            value = urllib.parse.urlsplit(str(atlassian.get('base_url', '')))
            if (value.scheme == 'https' and value.hostname
                    and re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}\.atlassian\.net', value.hostname)
                    and not value.username and not value.password and value.port in (None, 443)
                    and value.path in ('', '/') and not value.query and not value.fragment):
                hosts.add(value.hostname)
        except ValueError:
            pass
    if config.get('datadog'):
        hosts.add('app.datadoghq.com')
    return frozenset(hosts)


class WorkBrowser:
    def __init__(self, config, *, local_appdata=None, clock=time.time):
        self.hosts = approved_hosts(config)
        self._repositories = tuple(config.get('repositories', ()))[:100]
        local = local_appdata if local_appdata is not None else os.environ.get('LOCALAPPDATA')
        self._local = Path(local).absolute() if local else None
        self.clock = clock
        self._status = {'state': 'not_checked', 'kind': 'visited_work_pages', 'live_contents': False}

    def status(self):
        return dict(self._status)

    def _bitbucket_workspaces(self, deadline):
        """Only configured local repository origins define work namespaces."""
        workspaces = set()
        for repository in self._repositories:
            if time.monotonic() >= deadline:
                break
            if not isinstance(repository, dict) or not isinstance(repository.get('root'), str):
                continue
            try:
                root = Path(repository['root']).absolute()
                path = root / '.git' / 'config'
                # Includes and linked-worktree indirections are not followed.
                raw = _read_file(path, root, 16384).decode('utf-8', errors='strict')
                parser = configparser.ConfigParser(interpolation=None, strict=False)
                parser.read_string(raw)
                origin = _bitbucket_origin(parser.get('remote "origin"', 'url', fallback=''))
                if origin:
                    workspaces.add(urllib.parse.urlsplit(origin).path.strip('/').split('/')[0])
            except (OSError, ValueError, UnicodeError, configparser.Error):
                continue
        return workspaces

    def _profiles(self):
        if self._local is None:
            return [], False
        profiles = []
        partial = False
        for relative in ('Google/Chrome/User Data', 'Microsoft/Edge/User Data'):
            root = self._local.joinpath(*relative.split('/'))
            try:
                if _has_symlink(root) or not root.is_dir():
                    continue
                # Directory enumeration only; never open Local State/Preferences.
                with os.scandir(root) as entries:
                    for index, entry in enumerate(entries):
                        if index >= 256:
                            partial = True
                            break
                        if _PROFILE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                            history = Path(entry.path) / 'History'
                            try:
                                info = history.stat(follow_symlinks=False)
                                if stat.S_ISREG(info.st_mode) and not _has_symlink(history):
                                    profiles.append(history)
                            except OSError:
                                continue
            except OSError:
                partial = True
        return sorted(profiles, key=lambda p: (p.parent.name != 'Default', str(p)))[:MAX_PROFILES], partial or len(profiles) > MAX_PROFILES

    def search(self, query):
        if (not isinstance(query, str) or not query.strip() or len(query) > 2000
                or contains_sensitive_material(query)):
            raise ValueError('Invalid browser work query')
        terms = _tokens(query)
        started = time.monotonic()
        deadline = started + MAX_SECONDS
        workspaces = self._bitbucket_workspaces(deadline)
        profiles, partial = self._profiles()
        visited = checked = failed = 0
        matches = {}
        cutoff = (self.clock() - DAYS * 86400 + CHROMIUM_EPOCH) * 1000000
        for history in profiles:
            if time.monotonic() >= deadline or visited >= MAX_ROWS:
                partial = True
                break
            try:
                before = history.stat(follow_symlinks=False)
                if (_has_symlink(history) or not stat.S_ISREG(before.st_mode)
                        or before.st_size > MAX_DATABASE):
                    raise ValueError('History store unavailable')
                profile_matches = {}
                # Immutable read avoids creating journals or touching live WAL.
                # Coverage is consequently always partial and is never live state.
                uri = history.as_uri() + '?mode=ro&immutable=1'
                with closing(sqlite3.connect(uri, uri=True, timeout=0.1)) as db:
                    db.execute('PRAGMA query_only=ON')
                    db.execute('PRAGMA trusted_schema=OFF')
                    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 500)
                    prefixes = [('https://' + host, 'https://' + host + '/%') for host in sorted(self.hosts) if host != 'bitbucket.org']
                    prefixes.extend(('https://bitbucket.org/' + workspace, 'https://bitbucket.org/' + workspace + '/%') for workspace in sorted(workspaces))
                    clauses = ' OR '.join('(url=? OR url LIKE ? ESCAPE "\\")' for _ in prefixes)
                    params = []
                    for origin, prefix in prefixes:
                        escaped = prefix[:-1].replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'
                        params.extend((origin, escaped))
                    rows = db.execute('SELECT url,title,last_visit_time FROM urls WHERE last_visit_time>=? AND (' + clauses + ') ORDER BY last_visit_time DESC LIMIT ?', (cutoff, *params, MAX_ROWS - visited))
                    for raw_url, raw_title, stamp in rows:
                        visited += 1
                        if time.monotonic() >= deadline:
                            partial = True
                            break
                        url = safe_work_url(raw_url, self.hosts)
                        if not url:
                            continue
                        if (urllib.parse.urlsplit(url).hostname == 'bitbucket.org'
                                and urllib.parse.urlsplit(url).path.strip('/').split('/')[0] not in workspaces):
                            continue
                        title = raw_title if isinstance(raw_title, str) else ''
                        if (EMAIL.search(title) or contains_sensitive_material(title) or PRIVATE_TEXT.search(title)
                                or any(ord(c) < 32 for c in title)):
                            title = ''
                        title = _safe_text(title, 240)
                        # Only work-matching records leave the local query process.
                        searchable = (url + ' ' + title).lower()
                        score = sum(term in searchable for term in terms)
                        if not score:
                            continue
                        try:
                            visited_at = datetime.fromtimestamp(stamp / 1000000 - CHROMIUM_EPOCH, timezone.utc).date().isoformat()
                        except (TypeError, ValueError, OverflowError, OSError):
                            continue
                        host = urllib.parse.urlsplit(url).hostname
                        identity = 'browser-' + hashlib.sha256(url.encode()).hexdigest()[:24]
                        text = _NOTICE + '\nPage: ' + url + '\nLast recorded visit (UTC day): ' + visited_at
                        if title:
                            text += '\nRecorded title (untrusted): ' + title
                        candidate = Source(identity, 'Work browser: ' + host, text, url, 'browser')
                        previous = profile_matches.get(url)
                        if previous is None or stamp > previous[1]:
                            profile_matches[url] = (score, stamp, candidate)
                    after = history.stat(follow_symlinks=False)
                    identity = lambda item: (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns)
                    if _has_symlink(history) or identity(before) != identity(after):
                        raise ValueError('History changed during read')
                    checked += 1
                    for url, candidate in profile_matches.items():
                        previous = matches.get(url)
                        if previous is None or candidate[1] > previous[1]:
                            matches[url] = candidate
            except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError):
                failed += 1
                partial = True
        selected = sorted(matches.values(), key=lambda item: (-item[0], -item[1]))[:MAX_SOURCES]
        state = 'checked' if checked else 'unavailable'
        self._status = {'state': state, 'kind': 'visited_work_pages', 'live_contents': False,
                        'partial': True, 'profiles_checked': checked, 'profiles_unavailable': failed,
                        'bounded': partial or visited >= MAX_ROWS, 'snapshot': 'immutable_main_database_checkpoint',
                        'sources': len(selected), 'reason': 'navigation_metadata_only' if checked else 'history_missing_locked_or_unavailable'}
        return [item[2] for item in selected]
