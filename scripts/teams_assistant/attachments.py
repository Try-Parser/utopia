"""Files a coworker attached to the current chat message, read as text for one answer (owner switch, off by default).

Only attachments[] items of type 'reference' on the re-fetched exact message are read, in 1:1 and group chats; links
in the body never are. A link is not ownership: a coworker can point contentUrl at any file the owner may open, so a
file is read only when its drive's owner, its creator and its last editor are all the message's sender.

Reading uses its own optional sign-in (FileAccess: a separate vault, the channel access pattern); Files.Read.All is
never in the chat sign-in. A coworker message never starts a sign-in: without approval the reply only asks for the
text (UNREAD_NOTE); 'needs approval' shows only in the owner's app. The text is transient: it rides one answer as
attached_file_text and is never stored, logged or cached; a retry reads the file again. Neither the download URL nor
a file name or error detail reaches status, history or logs. ADR 0053.

The file type and name come from the checked driveItem, never the sender's label, and the download is that exact item.
Residual: once the owner approves, Microsoft Entra may also list Files.Read.All in tokens the chat sign-in receives;
the separate vault is a boundary in this code (only FileAccess reads files), not in the tokens Microsoft issues.
"""
import base64
import re
import time
import urllib.parse
import uuid

from .channels import granted_scopes, sign_in_status, vault_revision
from .file_text import (MAX_FILE_BYTES, MAX_FILES, MAX_TOTAL_CHARS, SCREEN_OVERLAP, FileRefused, clean_name, extract,
                        screened, supported)
from .graph import FILE_SCOPES, GRAPH, ApiError, GraphClient, RequestDeadline, deadline_transport, default_transport
from .media import IMAGE_NAMES

READ_SECONDS = 30
MAX_URL = 2048
UNREAD_NOTE = "I couldn't read the attached file. Could you paste the part you need?"
UNREAD_TURN = {'role': 'user', 'content': '[A file attached to this message could not be opened. Answer the text, and '
               'include this sentence once, word for word: "' + UNREAD_NOTE + '"]'}
_REDIRECTS = (301, 302, 303, 307, 308)
_DRIVE_ID = re.compile(r'[A-Za-z0-9!_\-]{1,256}\Z')   # Drive and item ids.
_URL_RESERVED = ":/?#[]@!$&'()*+,;=%"   # RFC 3986 reserved characters and existing escapes stay as they are.


class FileAccess:
    """The optional files sign-in, bound to the chat sign-in's account (channels.py channel access pattern)."""
    def __init__(self, base_graph, files_graph):
        self.base_graph, self.files_graph = base_graph, files_graph
        self._denied = None

    def status(self):
        """state: ready | permission_required | wrong_account (owner-only; never shown to a coworker)."""
        if self.files_graph is None:
            return {'state': 'permission_required', 'revision': 'unconfigured'}
        base, files = sign_in_status(self.base_graph), sign_in_status(self.files_graph)
        revision = vault_revision(self.files_graph, files)
        if (not base.get('signed_in') or not base.get('identity_id') or not files.get('signed_in')
                or not files.get('identity_id') or not FILE_SCOPES.issubset(granted_scopes(files))):
            return {'state': 'permission_required', 'revision': revision}
        if files['identity_id'] != base['identity_id']:
            return {'state': 'wrong_account', 'revision': revision}
        if self._denied == revision:
            return {'state': 'permission_required', 'revision': revision}   # Until the approval is renewed.
        return {'state': 'ready', 'revision': revision}

    def client(self):
        if self.status()['state'] != 'ready':
            raise ApiError('File reading is not approved', status=403)
        if isinstance(self.files_graph, GraphClient):
            self.files_graph.expected_identity = sign_in_status(self.base_graph).get('identity_id')
        return self.files_graph

    def refused(self):
        """Microsoft refused the files sign-in itself (not one file): stop until the owner approves again."""
        self._denied = self.status()['revision']


def references(message):
    """The message's own attached files (type 'reference'), images excluded (media.py reads those)."""
    attachments = message.get('attachments') if isinstance(message, dict) else None
    if not isinstance(attachments, list):
        return []
    return [item for item in attachments[:20] if isinstance(item, dict) and item.get('contentType') == 'reference'
            and not str(item.get('name', '')).lower().endswith(IMAGE_NAMES)]


def read_attached(graph, destination, message, behavior, context):
    """attached_file_text for one answer ([] when none). When a file was not read, the coworker note joins context."""
    if (behavior.get('attached_files') is not True or not isinstance(destination, dict)
            or destination.get('kind') != 'chat'):
        return []
    found = references(message)
    if not found:
        return []
    try:
        files, complete = _read(getattr(graph, 'file_access', None), message, found)
    except (ApiError, FileRefused, OSError, ValueError, KeyError, TypeError, AttributeError):
        files, complete = [], False   # Never a reply failure; no detail about the file is kept.
    if not complete:
        context.append(dict(UNREAD_TURN))
    return files


def _read(access, message, found):
    if access is None or access.status()['state'] != 'ready':
        return [], False   # Owner approval missing: the coworker is asked to paste; no sign-in ever starts here.
    client = access.client()
    sender = _person(message.get('from'))
    deadline = time.monotonic() + READ_SECONDS   # One deadline for every request of every file.
    try:
        drive_host = _host((_get(client, '/me/drive?$select=webUrl', deadline)).get('webUrl'))
    except ApiError as error:
        if error.status in (400, 401):
            access.refused()
        raise
    files, total, complete = [], 0, len(found) <= MAX_FILES
    for item in found[:MAX_FILES]:
        try:
            name, data = _fetch(client, item, sender, drive_host, deadline)
            text, limit = extract(name, data), MAX_TOTAL_CHARS - total
            if screened(name, text[:limit + SCREEN_OVERLAP]):   # A credential across the cut still drops the file.
                raise FileRefused('possible credential')   # The whole file is dropped, never redacted.
            text = text[:limit]
        except RequestDeadline:
            return files, False
        except (ApiError, FileRefused):
            complete = False
            continue
        files.append({'name': name, 'text': text})
        total += len(text)
    return files, complete


def _fetch(client, item, sender, drive_host, deadline):
    """(name, bytes) of a file the sender owns, created and last edited; FileRefused for anything else.

    The sender's attachment label is never trusted: the name and type are the driveItem's own, and the bytes come from
    that checked item by id.
    """
    link = _encoded(item.get('contentUrl'))
    if sender is None or _host(link) != drive_host:
        raise FileRefused('unknown sender or another site')
    share = 'u!' + base64.urlsafe_b64encode(link.encode('ascii')).decode('ascii').rstrip('=')
    found = _get(client, '/shares/' + share + '/driveItem?$select=id,name,size,file,createdBy,lastModifiedBy,'
                 'parentReference', deadline)
    name = clean_name(found.get('name'))
    if not supported(name):
        raise FileRefused('unsupported file type')
    size, item_id = found.get('size'), found.get('id')
    drive = (found.get('parentReference') or {}).get('driveId') if isinstance(found.get('parentReference'), dict) else None
    if (type(size) is not int or not 0 <= size <= MAX_FILE_BYTES or not isinstance(found.get('file'), dict)
            or not all(isinstance(value, str) and _DRIVE_ID.match(value) for value in (drive, item_id))):
        raise FileRefused('not a readable file')
    drive_path = '/drives/' + urllib.parse.quote(drive, safe='!')
    owner = (_get(client, drive_path + '?$select=owner', deadline)).get('owner')
    if any(person != sender for person in (_person(owner), _person(found.get('createdBy')),
                                           _person(found.get('lastModifiedBy')))):
        raise FileRefused("not the sender's own file")
    content = GRAPH + drive_path + '/items/' + urllib.parse.quote(item_id, safe='!') + '/content'
    return name, _download(client, content, drive_host, deadline)


def _download(client, url, drive_host, deadline):
    """One redirect to the sender's file host, followed without the bearer token; at most MAX_FILE_BYTES."""
    token = client.oauth.access_token(expected_identity=client.expected_identity, deadline=deadline)
    status, headers, _ = _exchange(client, url, {'Authorization': 'Bearer ' + token}, deadline)
    location = headers.get('location')
    if status not in _REDIRECTS or not isinstance(location, str) or _host(location) != drive_host:
        raise FileRefused('unexpected download response')
    status, _, data = _exchange(client, location, {'Accept': '*/*'}, deadline)
    if status != 200 or len(data) > MAX_FILE_BYTES:
        raise FileRefused('download refused, redirected again or oversized')   # A second redirect is never followed.
    return data


def _exchange(client, url, headers, deadline):
    if deadline - time.monotonic() <= 0:
        raise RequestDeadline('File read budget is exhausted')
    try:
        if client.transport is default_transport:
            # An owned child bounds the whole exchange, including a body that never goes idle.
            status, received, raw = deadline_transport('GET', url, headers, None, deadline,
                                                       keep=('location',), limit=MAX_FILE_BYTES + 1)
        else:
            status, received, raw = client.transport('GET', url, headers=headers, body=None,
                                                     timeout=min(30, deadline - time.monotonic()))
    except ApiError:
        raise
    except Exception:
        raise ApiError('File request did not complete') from None   # No URL or upstream text is kept.
    if type(status) is not int or not isinstance(received, dict) or not isinstance(raw, bytes):
        raise ApiError('Invalid file response')
    if status in (401, 403, 404, 410, 429) or status >= 500:
        raise ApiError('File request was refused', status=status)
    return status, {str(key).lower(): value for key, value in received.items()}, raw


def _get(client, path, deadline):
    # GraphClient._request is the one Graph read path: trusted-host check, pinned token identity, deadline.
    value = client._request(path, deadline=deadline)
    if not isinstance(value, dict):
        raise ApiError('Invalid file metadata')
    return value


def _encoded(url):
    """The contentUrl percent-encoded (Teams sends raw spaces and non-ASCII names); control characters and backslashes
    are refused before encoding, so _host still judges the original authority.

    Residual: '%' is kept as an existing escape, so a literal '%' in a file name ('100% done.txt') reaches Graph as an
    invalid escape: the file is refused, or resolves to another file of the same owner (still owner-checked).
    """
    if not isinstance(url, str) or '\\' in url or any(ord(c) < 32 or ord(c) == 127 for c in url):
        raise FileRefused('untrusted file location')
    return urllib.parse.quote(url, safe=_URL_RESERVED)


def _host(url):
    """The lower-case host of a plain https URL (no user info, default port), or FileRefused."""
    try:
        if not isinstance(url, str) or len(url) > MAX_URL or any(ord(c) < 33 or ord(c) > 126 for c in url):
            raise ValueError('invalid url')
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme != 'https' or parsed.username or parsed.password or parsed.port not in (None, 443):
            raise ValueError('untrusted url')
        if not parsed.hostname or '\\' in url:
            raise ValueError('no host')
    except ValueError:
        raise FileRefused('untrusted file location') from None
    return parsed.hostname.lower()


def _person(value):
    """The Microsoft user id of an identity set ({'user': {'id': ...}}), canonical when it is a GUID, or None."""
    identity = ((value or {}).get('user') or {}).get('id') if isinstance(value, dict) else None
    if not isinstance(identity, str) or not identity.strip() or len(identity) > 200:
        return None
    try:
        return str(uuid.UUID(identity))
    except ValueError:
        return identity
