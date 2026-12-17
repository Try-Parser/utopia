"""Private durable Microsoft Graph notifications and an optional owned relay.

The loopback receiver only validates challenges and queues authenticated resource
identifiers. It never reads message bodies, calls Graph, or accesses worker state.
The main worker owns subscription management and message intake.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import ipaddress
import json
import os
from pathlib import Path
import platform
import re
import secrets
import socket
import sqlite3
from socketserver import ThreadingMixIn
import threading
import time
import urllib.parse
import uuid

from .graph import ApiError, GraphClient
from .chat_policy import chat_policy
from .channels import channel_resource
from .relay import QuickTunnel, RelayError
from .recovery import DELAYS
from .resource_limits import RETENTION_MAINTENANCE_SECONDS
from .subscription_recovery import channel_in_scope, judged_row, may_create_fresh, MIN_UNKNOWN_SECONDS
from . import upkeep_budget

MAX_BODY = 256 * 1024
MAX_INBOX = 10000
MAX_SUBSCRIPTIONS = 1000
RETIRED_CLEANUP_BATCH = 32
MAX_ACTIVE_REQUESTS = 8
REQUEST_DEADLINE_SECONDS = 5
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:@+\-]{1,512}\Z")


def delivery_mode(config):
    value = config.get("webhook", {})
    if not isinstance(value, dict):
        raise ValueError("Webhook settings must be an object")
    mode = value.get("mode", "manual" if value.get("public_url") else "automatic")
    if mode not in ("automatic", "manual"):
        raise ValueError("Delivery mode must be automatic or manual")
    return mode


def validate_webhook(config):
    """Normalize local setup without starting services or contacting Microsoft."""
    value = config.get("webhook", {})
    delivery_mode(config)
    if not isinstance(value, dict):
        raise ValueError("Webhook settings must be an object")
    port = value.get("port", 8791)
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("Webhook port must be between 1024 and 65535")
    url = value.get("public_url", "")
    if not isinstance(url, str) or len(url) > 2048:
        raise ValueError("A public HTTPS notification URL is required")
    if not url:
        return {"public_url": "", "port": port}
    try:
        parsed = urllib.parse.urlsplit(url)
        host = parsed.hostname or ""
        if (parsed.scheme != "https" or not host or parsed.username or parsed.password
                or parsed.query or parsed.fragment or parsed.port not in (None, 443)
                or host.lower() == "localhost" or "." not in host
                or any(ord(c) < 33 or ord(c) > 126 for c in url)
                or "\\" in url or "%" in parsed.path
                or not re.fullmatch(r"[A-Za-z0-9.-]+", host)
                or any(not label or label.startswith("-") or label.endswith("-") for label in host.split("."))
                or len(parsed.path) > 512 or any(p in (".", "..") for p in parsed.path.split("/"))):
            raise ValueError("Invalid callback")
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError("DNS hostname required")
        path = parsed.path or "/"
        if not re.fullmatch(r"/[A-Za-z0-9_./~\-]*", path):
            raise ValueError("Invalid callback path")
        return {"public_url": "https://" + host.lower() + path, "port": port}
    except (ValueError, TypeError):
        raise ValueError("Use a public HTTPS URL with a DNS hostname and no credentials, query or fragment") from None


def _id(value):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value) or value in (".", ".."):
        raise ValueError("Invalid resource identifier")
    return value


def _parts(resource):
    if (not isinstance(resource, str) or len(resource) > 3072 or "\\" in resource
            or "?" in resource or "#" in resource or resource.startswith("//")):
        raise ValueError("Invalid notification resource")
    # Graph uses both OData key notation and slash notation. No URL is accepted.
    raw = resource[1:] if resource.startswith("/") else resource
    if "://" in raw or re.search(r"%(?![0-9a-fA-F]{2})", raw):
        raise ValueError("Invalid notification resource")
    decoded = []
    for component in raw.split("/"):
        item = urllib.parse.unquote(component, errors="strict")
        match = re.fullmatch(r"(chats|messages|teams|channels|replies|users)\('([^']+)'\)", item)
        if match:
            decoded.extend((match.group(1), _id(match.group(2))))
        else:
            decoded.append(_id(item))
    return decoded


def subscription_resource(resource):
    parts = _parts(resource)
    if not ((len(parts) == 3 and parts[0] == "chats" and parts[2] == "messages")
            or (len(parts) == 3 and parts[0] == "users" and parts[2] == "chats")
            or (len(parts) == 5 and parts[0] == "teams" and parts[2] == "channels" and parts[4] == "messages")):
        raise ValueError("Unsupported subscription resource")
    return "/" + "/".join(urllib.parse.quote(p, safe="") for p in parts)


def channel_watch(channel):   # The one watch resource of an approved channel entry (discovery and release scope).
    return subscription_resource("/teams/" + urllib.parse.quote(_id(channel["team_id"]), safe="") + "/channels/" + urllib.parse.quote(_id(channel["channel_id"]), safe="") + "/messages")


def notification_target(resource, subscribed):
    """Return only a fixed destination or a targeted chat-discovery identifier."""
    p = _parts(resource)
    s = _parts(subscribed)
    if len(s) == 3 and s[0] == "users":
        if len(p) == 2 and p[0] == "chats":
            return {"kind": "discovery", "chat_id": p[1]}, ""
        if len(p) == 4 and p[:3] == s:
            return {"kind": "discovery", "chat_id": p[3]}, ""
    if len(s) == 3 and s[0] == "chats" and len(p) == 4 and p[:3] == s:
        return {"kind": "chat", "chat_id": p[1]}, p[3]
    if len(s) == 5 and s[0] == "teams" and p[:5] == s:
        if len(p) == 6:
            return {"kind": "channel", "team_id": p[1], "channel_id": p[3], "parent_id": p[5]}, p[5]
        if len(p) == 8 and p[6] == "replies":
            return {"kind": "channel", "team_id": p[1], "channel_id": p[3], "parent_id": p[5]}, p[7]
    raise ValueError("Notification does not match subscription")


def _stamp(value):
    try:
        stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if stamp.tzinfo is None:
            raise ValueError("Timezone required")
        return stamp.timestamp()
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Invalid subscription expiry") from None


def _utc(value):
    return datetime.fromtimestamp(value, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


class WebhookRuntime:
    def __init__(self, config, graph, assistant, private_dir, *, clock=time.time, relay_factory=QuickTunnel,
                 progress_callback=None):
        self.config = config
        self.settings = validate_webhook(config)
        self.mode = delivery_mode(config)
        self.relay_factory = relay_factory
        self.relay = None
        self.relay_failed = False
        self.graph = graph
        self.assistant = assistant
        self.private_dir = Path(private_dir)
        self.path = self.private_dir / "notifications.sqlite3"
        self.clock = clock
        self.wakeup = threading.Event()
        self.server = None
        self.thread = None
        self.error = None
        self.next_step = 0
        self._initial_resync = True
        self.progress_callback = progress_callback or (lambda phase: None)
        self.phase = "starting"
        self._relay_generation = 0
        self._relay_disconnected = False
        self.authentication_required = False
        self._recovery_pending = {}
        self._channel_stamp = None
        self._next_retired_cleanup = 0
        try:
            self.tenant = str(uuid.UUID(config["tenant_id"]))
        except (ValueError, TypeError, KeyError):
            raise ValueError("A valid home tenant is required") from None

    def _progress(self, phase):
        if self.phase != phase:
            self.phase = phase
            self.progress_callback(phase)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=1)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA busy_timeout=1000")
            with db:
                yield db
        finally:
            db.close()

    def _setup(self):
        if self.private_dir.is_symlink() or self.path.is_symlink():
            raise ValueError("Invalid private notification store")
        self.private_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Existing workstation ACL protects this directory on Windows.
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subscriptions (
                    resource TEXT PRIMARY KEY, id TEXT UNIQUE, secret TEXT NOT NULL,
                    expires REAL NOT NULL DEFAULT 0, state TEXT NOT NULL, attempted REAL NOT NULL);
                CREATE TABLE IF NOT EXISTS inbox (
                    key TEXT PRIMARY KEY, subscription TEXT NOT NULL, destination TEXT NOT NULL,
                    message_id TEXT NOT NULL, lifecycle TEXT NOT NULL, created REAL NOT NULL,
                    next_attempt REAL NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0);
                CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY,value TEXT NOT NULL);
            """)
            # sqlite3 does not start an implicit transaction for ALTER TABLE.
            # Commit the new columns, legacy target backfill and binding check together.
            db.execute("BEGIN IMMEDIATE")
            columns = {row["name"] for row in db.execute("PRAGMA table_info(subscriptions)")}
            for name, declaration in (("next_attempt", "REAL NOT NULL DEFAULT 0"),
                                      ("failures", "INTEGER NOT NULL DEFAULT 0"),
                                      ("last_error", "TEXT"),
                                      ("retired_at", "REAL NOT NULL DEFAULT 0")):
                if name not in columns:
                    db.execute("ALTER TABLE subscriptions ADD COLUMN " + name + " " + declaration)
            inbox_columns = {row["name"] for row in db.execute("PRAGMA table_info(inbox)")}
            if "revision" not in inbox_columns:
                db.execute("ALTER TABLE inbox ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
            if "recovery_resource" not in inbox_columns:
                db.execute("ALTER TABLE inbox ADD COLUMN recovery_resource TEXT")
                db.execute("""UPDATE inbox SET recovery_resource=(
                    SELECT resource FROM subscriptions WHERE id=inbox.subscription) WHERE lifecycle!=''""")
            row = db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
            if row:
                try:
                    binding = json.loads(row[0])
                except (ValueError, TypeError):
                    raise ValueError("Invalid notification account binding") from None
                if not isinstance(binding, list) or len(binding) != 4 or binding[:3] != self._identity():
                    raise ValueError("Notification store belongs to another account; reconnect explicitly")

    def _identity(self):
        return [self.tenant, self.assistant.user, self.config.get("client_id")]

    def _resource_graph(self, resource):
        selector=getattr(self.graph,'for_resource',None)
        return selector(resource) if callable(selector) else self.graph

    def _pending_callbacks(self):
        with self._db() as db:
            row=db.execute("SELECT value FROM metadata WHERE key='pending_callbacks'").fetchone()
        value=json.loads(row[0]) if row else {}
        if not isinstance(value,dict) or len(value)>MAX_SUBSCRIPTIONS:
            raise ValueError('Invalid callback rotation metadata')
        for resource,previous in value.items():
            if (subscription_resource(resource)!=resource or not isinstance(previous,dict)
                    or set(previous)!={'url','state'} or previous['state'] not in
                    ('new','active','retired','creating','uncertain','renewing','rotating')
                    or validate_webhook({'webhook':{'public_url':previous['url']}})['public_url']!=previous['url']):
                raise ValueError('Invalid callback rotation metadata')
        return value

    def _save_pending_callbacks(self, value):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO metadata VALUES('pending_callbacks',?)",(json.dumps(value,separators=(',',':')),))

    def _rotate_subscription(self, row, old_url, remote_rows=None):
        if row['id'] is None and row['state'] in ('new','retired') and row['attempted']==0:
            with self._db() as db:
                db.execute("UPDATE subscriptions SET state=?,next_attempt=0,failures=0,last_error=NULL WHERE resource=?",
                           ('retired' if row['state']=='retired' else 'new',row['resource']))
            return
        graph=self._resource_graph(row['resource'])
        matches=[]
        for remote in (graph.subscriptions() if remote_rows is None else remote_rows):
            try:resource=subscription_resource(remote.get('resource'))
            except (ValueError,TypeError,KeyError,AttributeError):
                if isinstance(remote,dict) and row['id'] and remote.get('id')==row['id']:
                    raise ValueError('Previous subscription ownership could not be verified') from None
                continue
            owned=(resource==row['resource'] and remote.get('notificationUrl')==old_url
                   and remote.get('applicationId')==self.config.get('client_id')
                   and remote.get('creatorId')==self.assistant.user)
            if row['id'] and remote.get('id')==row['id'] and not owned:
                raise ValueError('Previous subscription ownership could not be verified')
            if owned and (not row['id'] or remote.get('id')==row['id']):matches.append(remote)
        if len(matches)>1:raise ValueError('Previous subscription outcome is ambiguous; reconnect needs attention')
        if not matches and not row['id'] and row['state'] in ('creating','uncertain','renewing'):
            if self._release_unknown(row,old_url):return
            raise ApiError('Previous subscription outcome is unknown; automatic creation withheld',uncertain=True)
        if matches:
            identity=_id(matches[0].get('id'))
            with self._db() as db:
                db.execute("UPDATE subscriptions SET id=?,state=? WHERE resource=?",(identity,'retired' if row['state']=='retired' else 'rotating',row['resource']))
            try:graph.delete_subscription(identity)
            except ApiError as error:
                if error.status!=404:
                    raise ApiError('Previous callback could not be disconnected; automatic creation withheld',
                                   status=error.status,retry_after=error.retry_after,uncertain=error.uncertain) from None
        with self._db() as db:
            db.execute("UPDATE subscriptions SET id=NULL,secret=?,expires=0,state=?,attempted=0,next_attempt=0,failures=0,last_error=NULL,retired_at=? WHERE resource=?",
                       (secrets.token_urlsafe(48),'retired' if row['state']=='retired' else 'new',
                        self.clock() if row['state']=='retired' else 0,row['resource']))

    def _bind_callback(self):
        new_url=self.settings['public_url']
        pending=self._pending_callbacks()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute("SELECT value FROM metadata WHERE key='binding'").fetchone()
            rows=[dict(r) for r in db.execute('SELECT * FROM subscriptions')]
            binding=json.loads(old[0]) if old else self._identity()+[new_url]
            if (not isinstance(binding,list) or len(binding)!=4 or binding[:3]!=self._identity()
                    or validate_webhook({'webhook':{'public_url':binding[3]}})['public_url']!=binding[3]):
                raise ValueError('Notification store belongs to another account or callback')
            if binding[3]!=new_url:
                # Save every original callback before effects or advancing the
                # global receiver binding. A crash cannot forget an old watch.
                for row in rows:
                    pending.setdefault(row['resource'],{'url':binding[3],'state':row['state']})
                    if row['state']=='active':
                        db.execute("UPDATE subscriptions SET state='rotating' WHERE resource=?",(row['resource'],))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('pending_callbacks',?)",(json.dumps(pending,separators=(',',':')),))
            db.execute("INSERT OR REPLACE INTO metadata VALUES('binding',?)",(json.dumps(self._identity()+[new_url],separators=(',',':')),))
        if pending:
            remote_cache={}
            for row in rows:
                saved=pending.get(row['resource'])
                if not saved:continue
                actual={**row,'state':saved['state']}
                try:
                    graph=self._resource_graph(row['resource'])
                    cache_key=id(graph)
                    if cache_key not in remote_cache:remote_cache[cache_key]=graph.subscriptions()
                    self._rotate_subscription(actual,saved['url'],remote_cache[cache_key])
                except (ApiError,ValueError,TypeError,KeyError) as error:
                    if getattr(error,'status',None)==429 or (getattr(error,'status',None)==401 and not channel_resource(row['resource'])):
                        raise
                    if channel_resource(row['resource']):
                        with self._db() as db:
                            db.execute("UPDATE subscriptions SET state='retired',next_attempt=0,last_error=NULL WHERE resource=?",(row['resource'],))
                    else:self._defer_resource(row['resource'],error)
                    continue
                pending.pop(row['resource'],None)
                self._save_pending_callbacks(pending)

    def _release_unknown(self,row,old_url):
        """Record a separate fresh attempt; the previous creation stays unknown."""
        if (not (row['resource'].startswith('/chats/') or channel_resource(row['resource'])) or row['state'] not in ('creating','uncertain')
                or row['id'] is not None or row['expires']!=0 or row['attempted']<=0 or self.clock()-row['attempted']<MIN_UNKNOWN_SECONDS):return False
        with self._db() as db:
            stored=db.execute('SELECT * FROM subscriptions WHERE resource=?',(row['resource'],)).fetchone()
            metadata={r['key']:r['value'] for r in db.execute("SELECT key,value FROM metadata WHERE key IN ('binding','pending_callbacks')")}
        if not stored:return False
        stored=dict(stored)
        previous=json.loads(metadata.get('pending_callbacks','{}')).get(row['resource'])
        judged=judged_row(stored,row,previous)   # A parked channel is 'rotating' in the store; its unknown state is saved.
        if judged is None:return False
        identity=self._identity()
        binding=identity+[self.settings['public_url']]
        if json.loads(metadata.get('binding','null'))!=binding:return False
        if old_url!=(previous['url'] if previous else binding[3]):return False
        profile=[str(self.private_dir.resolve()),self.path.stat().st_dev,self.path.stat().st_ino]
        config_identity=json.dumps(self.config,sort_keys=True,separators=(',',':'))
        witness={'previous_outcome':'unknown','row':stored,'old_callback':old_url,
                 'binding':binding,'pending_callback':previous,
                 'profile':profile}
        attempt=[row['resource'],identity,profile,row['attempted'],old_url,hashlib.sha256(row['secret'].encode()).hexdigest()]
        key='subscription-recovery:'+hashlib.sha256(json.dumps(attempt,separators=(',',':')).encode()).hexdigest()
        with self._db() as db:
            if db.execute('SELECT 1 FROM metadata WHERE key=?',(key,)).fetchone():return False
        graph=self._resource_graph(row['resource'])
        if not callable(getattr(graph,'me',None)):return False
        if isinstance(graph,GraphClient):
            if graph.expected_identity not in (None,identity[1]):return False
            graph.expected_identity=identity[1]
        observations=[]
        for _ in range(2):
            me=graph.me()
            if (not isinstance(me,dict) or me.get('id')!=identity[1] or me.get('userType')=='Guest'):
                raise ApiError('Notification account changed; sign-in needs attention',status=401)
            remotes=graph.subscriptions()
            if not isinstance(remotes,list) or len(remotes)>5000:return False
            matches=0;remote_ids=set()
            for remote in remotes:
                if (not isinstance(remote,dict) or not isinstance(remote.get('id'),str)
                        or not remote['id'] or not isinstance(remote.get('applicationId'),str) or not remote['applicationId']
                        or not isinstance(remote.get('creatorId'),str) or not remote['creatorId']
                        or not isinstance(remote.get('notificationUrl'),str)):
                    return False
                try:
                    resource=subscription_resource(remote.get('resource'))
                    _id(remote['id'])
                    validate_webhook({'webhook':{'public_url':remote['notificationUrl']}})
                except (ValueError,TypeError,KeyError):return False
                if remote['id'] in remote_ids:return False
                remote_ids.add(remote['id'])
                if resource==row['resource']:matches+=1
            observations.append({'complete':True,'owner_verified':True,'target_matches':matches,'at':self.clock()})
        if channel_resource(row['resource']):eligible=channel_in_scope(row['resource'],self.assistant.approved_channels(),channel_watch)
        else:
            parts=_parts(row['resource']);chat=graph.get_chat(parts[1])
            eligible=(isinstance(chat,dict) and chat.get('id')==parts[1] and chat_policy(chat.get('chatType'),chat,getattr(self.assistant,'behavior',{})) is not None)
        if not may_create_fresh(judged,observations,self.clock(),binding_verified=True,scope_stable=eligible):return False
        with self._db() as db:
            db.execute('PRAGMA synchronous=FULL')
            db.execute('BEGIN IMMEDIATE')
            current=db.execute('SELECT * FROM subscriptions WHERE resource=?',(row['resource'],)).fetchone()
            current_metadata={r['key']:r['value'] for r in db.execute("SELECT key,value FROM metadata WHERE key IN ('binding','pending_callbacks')")}
            current_profile=[str(self.private_dir.resolve()),self.path.stat().st_dev,self.path.stat().st_ino]
            if (not current or dict(current)!=stored or current_metadata!=metadata or self._identity()!=identity
                    or current_profile!=profile or self.path.is_symlink() or self.private_dir.is_symlink()
                    or json.dumps(self.config,sort_keys=True,separators=(',',':'))!=config_identity
                    or not may_create_fresh(judged,observations,self.clock(),binding_verified=True,scope_stable=eligible)
                    or db.execute('SELECT 1 FROM metadata WHERE key=?',(key,)).fetchone()):return False
            witness.update(observations=observations,released_at=self.clock(),fresh_attempt_budget=1)
            db.execute('INSERT INTO metadata VALUES(?,?)',(key,json.dumps(witness,separators=(',',':'))))
            changed=db.execute("""UPDATE subscriptions SET state='new',id=NULL,secret=?,expires=0,attempted=0,
                next_attempt=0,failures=0,last_error=NULL WHERE resource=? AND state=? AND id IS NULL
                AND secret=? AND attempted=? AND expires=0""",(secrets.token_urlsafe(48),row['resource'],stored['state'],stored['secret'],stored['attempted']))
            if changed.rowcount!=1:raise ValueError('Notification recovery row changed')
            pending=json.loads(metadata.get('pending_callbacks','{}'))
            pending.pop(row['resource'],None)
            db.execute("INSERT OR REPLACE INTO metadata VALUES('pending_callbacks',?)",(json.dumps(pending,separators=(',',':')),))
        self._recovery_pending.setdefault(row['resource'],{'attempts':0,'next_attempt':self.clock()})
        return True

    def __enter__(self):
        self._progress("receiver")
        if self.mode == "manual" and not self.settings["public_url"]:
            raise ValueError("Connection required: configure a public HTTPS callback")
        if not self.assistant.user:
            raise ValueError("Microsoft sign-in required")
        self._setup()
        runtime = self
        callback_path = ("/teams/notifications" if self.mode == "automatic"
                         else urllib.parse.urlsplit(self.settings["public_url"]).path)

        class Server(ThreadingMixIn, HTTPServer):
            request_queue_size = 16
            daemon_threads = True
            block_on_close = False

            def server_bind(self):
                if platform.system() == "Windows":
                    # HTTPServer otherwise enables SO_REUSEADDR, which lets a
                    # second Windows process share our callback port. Claim it
                    # exclusively before the relay can forward any traffic.
                    self.allow_reuse_address = False
                    self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                super().server_bind()

            def __init__(self, *args):
                self.slots = threading.BoundedSemaphore(MAX_ACTIVE_REQUESTS)
                self.guard = threading.Lock()
                self.requests = {}
                self.quiet = threading.Event()
                self.quiet.set()
                self.closing = False
                super().__init__(*args)

            def get_request(self):
                connection, address = super().get_request()
                connection.settimeout(2)
                return connection, address

            @staticmethod
            def expire(request):
                try:
                    request.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                request.close()

            def process_request(self, request, client_address):
                if not self.slots.acquire(blocking=False):
                    self.shutdown_request(request)
                    return
                with self.guard:
                    if self.closing:
                        self.slots.release()
                        self.shutdown_request(request)
                        return
                    timer = threading.Timer(REQUEST_DEADLINE_SECONDS, self.expire, (request,))
                    timer.daemon = True
                    self.requests[request] = timer
                    self.quiet.clear()
                    timer.start()
                try:
                    super().process_request(request, client_address)
                except Exception:
                    self.finished(request)
                    self.shutdown_request(request)

            def finished(self, request):
                with self.guard:
                    timer = self.requests.pop(request, None)
                    if timer:
                        timer.cancel()
                        self.slots.release()
                    if not self.requests:
                        self.quiet.set()

            def process_request_thread(self, request, client_address):
                try:
                    super().process_request_thread(request, client_address)
                finally:
                    self.finished(request)

            def stop_requests(self):
                with self.guard:
                    self.closing = True
                    active = list(self.requests)
                for request in active:
                    self.expire(request)

            def handle_error(self, request, client_address):
                pass  # Request details and callback credentials never reach logs.

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _respond(self, status, body=b""):
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                try:
                    if len(self.path) > 4096:
                        self._respond(414); return
                    parsed = urllib.parse.urlsplit(self.path)
                    if parsed.path != callback_path:
                        self._respond(404); return
                    query = urllib.parse.parse_qs(parsed.query, max_num_fields=2, strict_parsing=True)
                    if query:
                        if set(query) != {"validationToken"} or len(query["validationToken"]) != 1:
                            self._respond(400); return
                        token = query["validationToken"][0]
                        if not 0 < len(token) <= 1024 or any(ord(c) < 32 for c in token):
                            self._respond(400); return
                        self._respond(200, token.encode("utf-8")); return
                    if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) != 1:
                        self._respond(400); return
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= MAX_BODY:
                        self._respond(413); return
                    if self.headers.get("Content-Type", "").split(";", 1)[0].lower() != "application/json":
                        self._respond(415); return
                    raw = self.rfile.read(length)
                    if len(raw) != length:
                        self._respond(400); return
                    payload = json.loads(raw)
                    runtime.enqueue(payload)
                    self._respond(202)
                except (ValueError, TypeError, UnicodeError, RecursionError):
                    self._respond(400)
                except (sqlite3.Error, OSError):
                    self._respond(503)

        try:
            self.server = Server(("127.0.0.1", self.settings["port"]), Handler)
            self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
            self.thread.start()
        except OSError:
            raise ValueError("The local notification port is already in use or unavailable") from None
        try:
            if self.mode == "automatic":
                self._progress("relay")
                self.relay = self.relay_factory(self.private_dir)
                self.settings["public_url"] = validate_webhook({"webhook": {"public_url": self.relay.start(self.settings["port"])}})["public_url"]
            self._progress("subscriptions")
            self._bind_callback()
        except Exception:
            self.__exit__()
            raise
        return self

    def __exit__(self, *args):
        if self.relay:
            self.relay.close()
        if self.server:
            self.server.stop_requests()
            self.server.shutdown()
            self.server.server_close()
            self.server.quiet.wait(timeout=3)
        if self.thread:
            self.thread.join(timeout=3)
        self.server = None
        self.wakeup.set()

    def enqueue(self, payload):
        if not isinstance(payload, dict) or not isinstance(payload.get("value"), list) or not 1 <= len(payload["value"]) <= 100:
            raise ValueError("Invalid notification envelope")
        now = self.clock()
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            rows = []
            for event in payload["value"]:
                if not isinstance(event, dict):
                    raise ValueError("Invalid notification")
                row = db.execute("SELECT * FROM subscriptions WHERE id=?", (str(event.get("subscriptionId", ""))[:512],)).fetchone()
                supplied = event.get("clientState")
                if (not row or row["state"] not in ("active", "renewing") or row["expires"] + 300 < now
                        or not isinstance(supplied, str) or len(supplied) > 128
                        or not secrets.compare_digest(supplied.encode("utf-8"), row["secret"].encode("ascii"))
                        or event.get("tenantId") != self.tenant):
                    raise ValueError("Notification authentication failed")
                lifecycle = event.get("lifecycleEvent", "")
                if lifecycle:
                    if lifecycle not in ("reauthorizationRequired", "subscriptionRemoved", "missed"):
                        raise ValueError("Unsupported lifecycle event")
                    if event.get("resource"):
                        if _parts(event["resource"]) != _parts(row["resource"]):
                            notification_target(event["resource"], row["resource"])
                    destination, message_id = {}, ""
                else:
                    if event.get("changeType") not in ("created", "updated"):
                        raise ValueError("Unsupported notification change")
                    destination, message_id = notification_target(event.get("resource"), row["resource"])
                metadata = json.dumps(destination, sort_keys=True, separators=(",", ":"))
                key = hashlib.sha256(json.dumps([row["id"], metadata, message_id, lifecycle]).encode()).hexdigest()
                rows.append((key, row["id"], metadata, message_id, lifecycle, now, row["resource"] if lifecycle else None))
            db.executemany("""INSERT INTO inbox(key,subscription,destination,message_id,lifecycle,created,recovery_resource)
                VALUES(?,?,?,?,?,?,?) ON CONFLICT(key) DO UPDATE SET revision=inbox.revision+1,
                lifecycle=excluded.lifecycle""", rows)
            # Overflow rolls back the whole authenticated batch, including any revision changes.
            if db.execute("SELECT count(*) FROM inbox").fetchone()[0] > MAX_INBOX:
                raise sqlite3.OperationalError("Notification queue full")
        self.wakeup.set()

    def _channel_state(self):
        enabled=getattr(self.assistant,'behavior',{}).get('discover_channels',False) is True
        getter=getattr(self.graph,'channel_access_status',None)
        access=getter() if callable(getter) else {}
        return (enabled,access.get('state'),access.get('revision'))

    def _channel_coverage(self):
        getter=getattr(self.assistant,'channel_status',None)
        coverage=getter() if callable(getter) else {'state':'not_configured'}
        return {**coverage,**getattr(self,'_channel_capacity',{})}

    def _desired(self):
        user = _id(self.assistant.user)
        resources = [subscription_resource("/users/" + user + "/chats")]
        for chat in self.graph.chats():
            if chat_policy(chat.get("chatType"), chat, getattr(self.assistant, "behavior", {})) is not None:
                resources.append(subscription_resource("/chats/" + urllib.parse.quote(_id(chat.get("id")), safe="") + "/messages"))
        resources=list(dict.fromkeys(resources))
        if len(resources)>MAX_SUBSCRIPTIONS:
            raise ValueError("Too many Teams conversations for bounded subscription management")
        channels=(self.assistant.approved_channels() if callable(getattr(self.assistant,"approved_channels",None)) else self.config.get("channels", []))
        capacity=MAX_SUBSCRIPTIONS-len(resources)
        self._channel_capacity={'candidate_channels':len(channels),'selected_channels':min(len(channels),capacity),
                                'limit_reached':len(channels)>capacity}
        for channel in channels[:capacity]:resources.append(channel_watch(channel))
        if len(resources) > MAX_SUBSCRIPTIONS:
            raise ValueError("Too many Teams conversations for bounded subscription management")
        self._channel_stamp=self._channel_state()
        return list(dict.fromkeys(resources))

    def _prune_retired(self, db, *, preserve=()):
        """Reclaim only expired/disconnected metadata; never issue Graph writes.

        Unknown remote outcomes, callback rotation and queued notifications are
        deliberately retained. A grace interval also protects a newly retired
        source from rapid remove/re-add churn.
        """
        now=self.clock()
        saved=db.execute("SELECT value FROM metadata WHERE key='pending_callbacks'").fetchone()
        pending=json.loads(saved[0]) if saved else {}
        if not isinstance(pending,dict):raise ValueError('Invalid callback rotation metadata')
        protected=set(preserve)|set(pending)
        inbox_ids=set()
        for item in db.execute('SELECT subscription,destination,lifecycle FROM inbox'):
            # An old lifecycle record may predate a callback rotation and no
            # longer expose its source ID. Wait for normal consumption instead
            # of guessing which retired source it still references.
            if item['lifecycle']:return 0
            inbox_ids.add(item['subscription'])
            try:
                destination=json.loads(item['destination'])
                kind=destination.get('kind')
                if kind=='chat':
                    protected.add(subscription_resource('/chats/'+urllib.parse.quote(_id(destination['chat_id']),safe='')+'/messages'))
                elif kind=='channel':
                    protected.add(subscription_resource('/teams/'+urllib.parse.quote(_id(destination['team_id']),safe='')+
                        '/channels/'+urllib.parse.quote(_id(destination['channel_id']),safe='')+'/messages'))
                elif kind=='discovery':
                    protected.add(subscription_resource('/users/'+_id(self.assistant.user)+'/chats'))
                else:return 0
            except (ValueError,TypeError,KeyError,AttributeError):return 0
        rows=db.execute("""SELECT resource,id,retired_at FROM subscriptions WHERE state='retired'
            AND ((id IS NOT NULL AND expires>0 AND expires<=?)
                 OR (id IS NULL AND attempted=0 AND expires=0))
            ORDER BY CASE WHEN retired_at>0 AND retired_at<=? THEN 0 ELSE 1 END,
                     retired_at,resource""",(now,now-RETENTION_MAINTENANCE_SECONDS)).fetchall()
        # Free proven-safe capacity before spending the bounded change budget
        # on legacy grace timestamps. Otherwise many zero-timestamp rows can
        # starve an eligible deletion and make registration roll back at its cap.
        removed=set();changed=0
        for row in rows:
            if row['resource'] in protected or row['id'] in inbox_ids:continue
            if row['retired_at']<=0:
                # Legacy rows have no retirement timestamp. Establish a grace
                # boundary now; absence of historical timing is not proof.
                db.execute('UPDATE subscriptions SET retired_at=? WHERE resource=?',(now,row['resource']))
                changed+=1
            elif row['retired_at']<=now-RETENTION_MAINTENANCE_SECONDS:
                db.execute("DELETE FROM subscriptions WHERE resource=? AND state='retired'",(row['resource'],))
                removed.add(row['resource']);changed+=1
            if changed>=RETIRED_CLEANUP_BATCH:break
        if removed:
            saved=db.execute("SELECT value FROM metadata WHERE key='recovery_resources'").fetchone()
            if saved:
                resources=json.loads(saved[0])
                if not isinstance(resources,list):raise ValueError('Invalid recovery resources')
                db.execute("UPDATE metadata SET value=? WHERE key='recovery_resources'",
                    (json.dumps([value for value in resources if value not in removed],separators=(',',':')),))
            for resource in removed:self._recovery_pending.pop(resource,None)
        return len(removed)

    def _cleanup_retired(self):
        now=self.clock()
        if now<self._next_retired_cleanup:return 0
        with self._db() as db:removed=self._prune_retired(db)
        self._next_retired_cleanup=now+RETENTION_MAINTENANCE_SECONDS
        return removed

    def _register(self, resource, *, revive=False):
        with self._db() as db:
            row = db.execute("SELECT * FROM subscriptions WHERE resource=?", (resource,)).fetchone()
            if not row:
                if db.execute("SELECT count(*) FROM subscriptions").fetchone()[0] >= MAX_SUBSCRIPTIONS:
                    self._prune_retired(db,preserve=(resource,))
                    if db.execute("SELECT count(*) FROM subscriptions").fetchone()[0] >= MAX_SUBSCRIPTIONS:
                        raise ValueError("Subscription limit reached")
                db.execute("INSERT INTO subscriptions(resource,secret,state,attempted) VALUES(?,?,'new',0)",
                           (resource, secrets.token_urlsafe(48)))
                row = db.execute("SELECT * FROM subscriptions WHERE resource=?", (resource,)).fetchone()
                cached = db.execute("SELECT value FROM metadata WHERE key='recovery_resources'").fetchone()
                resources = json.loads(cached[0]) if cached else []
                if resource not in resources:
                    resources.append(resource)
                    db.execute("INSERT OR REPLACE INTO metadata VALUES('recovery_resources',?)",
                               (json.dumps(resources, separators=(",", ":")),))
            elif row["state"] == "retired" and revive:
                # Reappearance in authenticated discovery is an explicit retry
                # trigger, preserving any known remote ID rather than posting
                # another subscription blindly.
                db.execute("UPDATE subscriptions SET state=?,next_attempt=0,failures=0,last_error=NULL,retired_at=0 WHERE resource=?",
                           ("active" if row["id"] else "new", resource))
                row = db.execute("SELECT * FROM subscriptions WHERE resource=?", (resource,)).fetchone()
            return dict(row)

    def _defer_resource(self, resource, error):
        now = self.clock()
        with self._db() as db:
            row = db.execute("SELECT failures,expires FROM subscriptions WHERE resource=?", (resource,)).fetchone()
            failures = row[0] if row else 0
            delay = (86400 if getattr(error, "status", None) in (403, 404)
                     else max(60, getattr(error, "retry_after", None) or upkeep_budget.backoff(failures, row[1] if row else 0, now)))
            message = ("Subscription outcome unknown; automatic creation withheld" if getattr(error, "uncertain", False)
                       else "Subscription access unavailable" if getattr(error, "status", None) in (403, 404)
                       else "Subscription connection unavailable; retry scheduled")
            db.execute("UPDATE subscriptions SET next_attempt=?,failures=failures+1,last_error=? WHERE resource=?",
                       (now + delay, message, resource))

    def _maintain(self, resource):
        row = self._register(resource)
        if row["state"] == "retired" or row["next_attempt"] > self.clock():
            return False
        try:
            self._ensure(resource)
            with self._db() as db:
                db.execute("UPDATE subscriptions SET next_attempt=0,failures=0,last_error=NULL WHERE resource=?", (resource,))
            return True
        except (ApiError, ValueError, TypeError, KeyError) as error:
            self._defer_resource(resource, error)
            if getattr(error, "status", None) == 429 or getattr(error,"status",None)==401 and not channel_resource(resource):
                raise  # Chat auth/throttling is global; optional channel auth is not.
            return False

    def _require_maintained(self, resource):
        self._maintain(resource)
        with self._db() as db:
            row = db.execute("SELECT state,expires,next_attempt FROM subscriptions WHERE resource=?", (resource,)).fetchone()
        if not self._recovery_ready(row):
            raise ApiError("Subscription management deferred", retry_after=max(60, int(row["next_attempt"] - self.clock())))

    def _record_discovery(self, discovered):
        pending,coverage=self._pending_callbacks(),self._channel_coverage()   # A pending, failed or partial pass, or any unchecked channel, retires none.
        complete=coverage.get('state') in ('disabled','not_configured') or coverage.get('pending') is not True and coverage.get('state') in ('ready','limited') and not coverage.get('unavailable_channels')
        with self._db() as db:
            previous={row[0] for row in db.execute("SELECT resource FROM subscriptions WHERE state!='retired'")}
        held=[] if complete else sorted(resource for resource in previous if channel_resource(resource) and resource not in discovered)
        for resource in discovered:
            self._register(resource, revive=True)
            if resource in pending:
                with self._db() as db:
                    db.execute("""UPDATE subscriptions SET next_attempt=CASE WHEN state IN ('creating','uncertain','renewing','rotating') THEN next_attempt ELSE 0 END,
                        state=CASE WHEN state IN ('creating','uncertain','renewing') THEN state ELSE 'rotating' END WHERE resource=?""",(resource,))
        with self._db() as db:
            db.executemany("INSERT OR REPLACE INTO metadata VALUES(?,?)", (("discovered", str(self.clock())), ("chat_routing_version", "1"),
                           ("recovery_resources", json.dumps(discovered + held, separators=(",", ":")))))   # Held channels keep their catch-up.
            desired = set(discovered) | set(held)
            for row in db.execute("SELECT resource,state FROM subscriptions").fetchall():
                if row["resource"] not in desired and row["state"] not in ("creating", "uncertain", "renewing", "rotating"):
                    # A removed chat/channel is no longer an intake source. Keep
                    # metadata (and any remote ID) until explicit rediscovery;
                    # unknown creations remain reconcilable and never reposted.
                    db.execute("UPDATE subscriptions SET retired_at=CASE WHEN state='retired' THEN retired_at ELSE ? END,state='retired',next_attempt=0,failures=0,last_error=NULL WHERE resource=?",
                               (self.clock(),row["resource"]))
        # Incremental channel discovery only catches up newly approved targets.
        # It must not turn healthy chats into a recurring content-polling loop.
        for resource in set(discovered)-previous:
            if _parts(resource)[0]!='users':
                self._recovery_pending.setdefault(resource,{'attempts':0,'next_attempt':self.clock()})

    def _ensure(self, resource):
        now = self.clock()
        row = self._register(resource)
        pending=self._pending_callbacks()
        previous=pending.get(resource)
        if previous:
            self._rotate_subscription({**row,'state':previous['state']},previous['url'])
            pending.pop(resource,None)
            self._save_pending_callbacks(pending)
            with self._db() as db:db.execute("UPDATE subscriptions SET state='new' WHERE resource=? AND state='retired'",(resource,))
            row=self._register(resource)
        if row["state"] in ("creating", "uncertain", "renewing", "rotating"):
            self._reconcile(row)
            row=self._register(resource)
            if row['state']!='new':return
        if row["state"] == "active" and row["expires"] > now + 3600:
            return
        expiration = _utc(now + 2 * 86400)
        if row["id"] and row["state"] == "active":
            with self._db() as db:
                db.execute("UPDATE subscriptions SET state='renewing',attempted=? WHERE resource=?", (now, resource))
            try:
                result = self._resource_graph(resource).renew_subscription(row["id"], expiration)
            except ApiError as error:
                with self._db() as db:
                    if error.status == 404:
                        db.execute("UPDATE subscriptions SET id=NULL,state='new',expires=0 WHERE resource=?", (resource,))
                        return
                    if not error.uncertain:
                        db.execute("UPDATE subscriptions SET state='active' WHERE resource=?", (resource,))
                raise
            self._active(resource, row["id"], result.get("expirationDateTime"))
            return
        with self._db() as db:
            db.execute("UPDATE subscriptions SET state='creating',attempted=? WHERE resource=?", (now, resource))
        try:
            result = self._resource_graph(resource).create_subscription(resource, self.settings["public_url"], row["secret"], expiration,
                                                     self.settings["public_url"])
            self._active(resource, _id(result.get("id")), result["expirationDateTime"])
        except (ApiError, ValueError, KeyError) as error:
            uncertain = not isinstance(error, ApiError) or error.uncertain or error.status == 409
            with self._db() as db:
                db.execute("UPDATE subscriptions SET state=? WHERE resource=?", ("uncertain" if uncertain else "new", resource))
            raise ApiError("Subscription creation outcome unknown" if uncertain else "Subscription authorization or connection unavailable",
                           status=getattr(error, "status", None), retry_after=getattr(error, "retry_after", None), uncertain=uncertain) from None

    def _active(self, resource, identity, expires):
        expiry = _stamp(expires)
        if expiry <= self.clock() or expiry > self.clock() + 4 * 86400:
            raise ValueError("Invalid subscription lifetime")
        with self._db() as db:
            db.execute("UPDATE subscriptions SET id=?,expires=?,state='active',next_attempt=0,failures=0,last_error=NULL WHERE resource=?",
                       (_id(identity), expiry, resource))

    def _reconcile(self, row):
        matches = []
        for remote in self._resource_graph(row["resource"]).subscriptions():
            try:
                if (subscription_resource(remote.get("resource")) == row["resource"]
                        and remote.get("notificationUrl") == self.settings["public_url"]
                        and remote.get("applicationId") == self.config.get("client_id")
                        and remote.get("creatorId") == self.assistant.user):
                    matches.append(remote)
            except ValueError:
                continue
        if len(matches) != 1:
            if not matches and self._release_unknown(row,self.settings['public_url']):return
            raise ApiError("Subscription outcome remains unknown; automatic creation withheld", uncertain=True)
        remote = matches[0]
        self._active(row["resource"], remote.get("id"), remote.get("expirationDateTime"))

    def _resync(self):
        # Daily discovery already fetched the chat collection. Reuse its durable
        # identifiers, including event-discovered chats, rather than asking the
        # assistant's collection scanner to discover everything a second time.
        # Every conversation is queued for catch-up now; _retry_recovery scans them
        # within each pass's budget, so a reconnect never holds answering.
        with self._db() as db:
            cached = db.execute("SELECT value FROM metadata WHERE key='recovery_resources'").fetchone()
            resources = json.loads(cached[0]) if cached else [r[0] for r in db.execute("SELECT resource FROM subscriptions")]
        for resource in resources:
            if _parts(resource)[0] != "users":
                attempts = self._recovery_pending.get(resource, {}).get("attempts", 0)
                self._recovery_pending[resource] = {"attempts": attempts, "next_attempt": self.clock()}

    def _recovery_ready(self, row):
        return (row["state"] == "active" and row["next_attempt"] <= self.clock()
                and row["expires"] > self.clock())

    def _hold_recovery(self, resource, row):
        # Subscription backoff does not discard the reconnect's missed-message
        # check. Keep only this target, and respect its maintenance retry time.
        attempt = self._recovery_pending.get(resource, {"attempts": 0, "next_attempt": 0})
        self._recovery_pending[resource] = {
            "attempts": attempt["attempts"], "held": True,
            "next_attempt": max(attempt["next_attempt"], row["next_attempt"], self.clock() + DELAYS[0])}

    def _queue_recovery(self, resource, error):
        attempts = self._recovery_pending.get(resource, {}).get("attempts", 0)
        delay = max(DELAYS[min(attempts, len(DELAYS) - 1)], getattr(error, "retry_after", None) or 0)
        self._recovery_pending[resource] = {"attempts": attempts + 1, "next_attempt": self.clock() + delay}

    def _retry_recovery(self, budget):
        # Only targets of a startup/lifecycle/reconnect catch-up are scanned.
        # Healthy conversations never acquire a recurring message-scan timer.
        for resource, attempt in upkeep_budget.within(budget, list(self._recovery_pending.items())[:MAX_SUBSCRIPTIONS]):
            if attempt["next_attempt"] > self.clock():
                continue
            with self._db() as db:
                row = db.execute("SELECT state,next_attempt,expires FROM subscriptions WHERE resource=?", (resource,)).fetchone()
            if not row or row["state"] == "retired":
                self._recovery_pending.pop(resource, None)
                continue
            if not self._recovery_ready(row):
                self._hold_recovery(resource, row)
                continue
            self._progress("recovering")
            try:
                self._resync_resource(resource)
                self._recovery_pending.pop(resource, None)
            except ApiError as error:
                self._queue_recovery(resource, error)
                if error.status==429 or error.status==401 and not channel_resource(resource):
                    raise

    def _resync_resource(self, resource):
        parts = _parts(resource)
        if parts[0] == "chats":
            self.assistant.resync_chat(parts[1])
            conversation = "chat:" + parts[1]
        elif parts[0] == "teams":
            try:self.assistant.resync_channel(parts[1], parts[3])
            except ValueError:raise ApiError('Channel is no longer approved for automatic replies',status=403) from None
            conversation = "channel:" + parts[1] + ":" + parts[3]
        else:
            # User-level lifecycle notifications require discovery, not message
            # collection scans. Normal message subscriptions carry recovery.
            discovered = self._desired()
            self._record_discovery(discovered)
            for desired in discovered:
                self._maintain(desired)
            return
        # The engine deliberately redacts per-conversation errors. A retained
        # scan boundary is not successful catch-up; retain this target for retry.
        if conversation in getattr(self.assistant, "errors", {}):
            raise ApiError("Conversation recovery unavailable; scan boundary retained")

    def _consume_lifecycle(self, row):
        resource = row["recovery_resource"]
        if resource is None:
            # A legacy record whose original subscription was already lost cannot identify a watch.
            return
        with self._db() as db:
            sub = db.execute("SELECT id,state FROM subscriptions WHERE resource=?", (resource,)).fetchone()
            if not sub or sub["state"] == "retired":
                return
            # Persist the catch-up before replacing the old ID. Retrying this phase must
            # never invalidate a replacement watch or repeat a successful renewal.
            if row["lifecycle"] != "catchup":
                changed = db.execute("UPDATE inbox SET lifecycle='catchup' WHERE key=? AND revision=?",
                                     (row["key"], row["revision"]))
                if not changed.rowcount:
                    return
                if sub["id"] == row["subscription"]:
                    if row["lifecycle"] == "subscriptionRemoved":
                        db.execute("UPDATE subscriptions SET id=NULL,state='new',expires=0 WHERE resource=?", (resource,))
                    elif row["lifecycle"] == "reauthorizationRequired":
                        db.execute("UPDATE subscriptions SET expires=0 WHERE resource=?", (resource,))
        self._require_maintained(resource)
        self._resync_resource(resource)

    def _consume_discovery(self, row, chat_id):
        chat = self.graph.get_chat(chat_id)
        if chat.get("id") != chat_id:
            raise ValueError("Chat discovery identity mismatch")
        if chat_policy(chat.get("chatType"), chat, getattr(self.assistant, "behavior", {})) is None:
            return
        resource = subscription_resource("/chats/" + urllib.parse.quote(_id(chat_id), safe="") + "/messages")
        with self._db() as db:
            previous = db.execute("SELECT state FROM subscriptions WHERE resource=?", (resource,)).fetchone()
            catchup = row["recovery_resource"] == resource or not previous or previous["state"] != "active"
            if catchup:
                # Once active, ordinary discovery skips scanning. Record this first scan
                # before registration so a failure or restart cannot erase the obligation.
                db.execute("UPDATE inbox SET recovery_resource=? WHERE key=?", (resource, row["key"]))
        self._register(resource, revive=True)
        self._require_maintained(resource)
        if catchup:
            self._resync_resource(resource)

    def _consume(self, budget=None):
        now = self.clock()
        with self._db() as db:   # Message rows have their own window; upkeep rows join only while budget is left.
            rows = upkeep_budget.intake_rows(db, now, budget)
        for row in rows:
            observed = (row["key"], row["revision"])
            destination = {}
            try:
                with self._db() as db:
                    subscription = db.execute("SELECT state,resource FROM subscriptions WHERE id=?", (row["subscription"],)).fetchone()
                if subscription and subscription["state"] == "retired":
                    with self._db() as db:
                        db.execute("DELETE FROM inbox WHERE key=? AND revision=?", observed)
                    continue
                destination = json.loads(row["destination"])
                if (row["lifecycle"] or destination["kind"] == "discovery") and budget and not budget.left():
                    continue   # Spent pass: the row stays queued for the next pass; message events still flow.
                if row["lifecycle"]:
                    self._consume_lifecycle(row)
                elif destination["kind"] == "discovery":
                    self._consume_discovery(row, destination["chat_id"])
                else:   # This chat's due deferred catch-up goes first, so its older missed messages keep their order.
                    resource = subscription["resource"] if subscription else None
                    if self._recovery_pending.get(resource, {}).get("next_attempt", float("inf")) <= self.clock():
                        try:self._resync_resource(resource);self._recovery_pending.pop(resource, None)
                        except ApiError as error:self._queue_recovery(resource, error)   # Never holds the live message.
                    self.assistant.accept_event(destination, row["message_id"])
                with self._db() as db:
                    db.execute("DELETE FROM inbox WHERE key=? AND revision=?", observed)
            except (ApiError, ValueError, TypeError, KeyError) as error:
                if getattr(error, "status", None) == 404 and not row["lifecycle"]:
                    # The identified message/chat no longer exists. Retrying it
                    # cannot recover content; continue other queued resources.
                    with self._db() as db:
                        db.execute("DELETE FROM inbox WHERE key=? AND revision=?", observed)
                    continue
                delay = max(60, getattr(error, "retry_after", None) or min(3600, 60 * 2 ** min(row["attempts"], 6)))
                with self._db() as db:
                    # Backoff is not revision-guarded: an edit arriving during a failing lookup
                    # keeps the retry delay instead of resetting it (SPEC: duplicates retain delay).
                    db.execute("UPDATE inbox SET next_attempt=?,attempts=attempts+1 WHERE key=?",
                               (now + delay, row["key"]))
                if getattr(error,"status",None)==429 or getattr(error,"status",None)==401 and destination.get("kind")=="chat":
                    raise

    def step(self):
        if not self.server:
            raise ValueError("Notification receiver is not running")
        if self.relay and not self.relay.alive():
            self.relay_failed = True
            self.error = "Automatic HTTPS relay stopped; reconnect scheduled"
            self._progress("disconnected")
            self.relay.close()
            return
        if self.relay and hasattr(self.relay, "connection_status"):
            health = self.relay.connection_status()
            if health["state"] in ("connecting", "disconnected"):
                self._relay_disconnected = True
                self._progress("disconnected")
                self.error = "HTTPS relay disconnected; reconnecting"
                if health["disconnected_seconds"] >= 120:
                    self.relay_failed = True
                return
            if self._relay_disconnected or health["generation"] != self._relay_generation:
                self._initial_resync = True
                self._relay_disconnected = False
                self._relay_generation = health["generation"]
                self.next_step = 0
        now = self.clock()
        if now < self.next_step:
            return
        budget = upkeep_budget.Budget()   # Upkeep stops between Graph calls once spent; answering follows this pass.
        try:
            self.authentication_required = False
            self._cleanup_retired()
            with self._db() as db:
                row = db.execute("SELECT value FROM metadata WHERE key='discovered'").fetchone()
                routing = db.execute("SELECT value FROM metadata WHERE key='chat_routing_version'").fetchone()
            channel_stamp=self._channel_state()
            interval=300 if channel_stamp[0] else 86400
            changed=(self._channel_stamp is None and channel_stamp[0]
                     or self._channel_stamp is not None and channel_stamp!=self._channel_stamp)
            coverage=self._channel_coverage()
            channel_due=coverage.get('pending') is True and now>=coverage.get('next_check',now+5)
            if not (not row or not routing or routing[0]!='1' or now - float(row[0]) >= interval or changed or channel_due):
                self._channel_stamp=channel_stamp
            elif budget.left():   # One discovery call; skipped (still due) when the pass has no budget left.
                if channel_stamp[1]=='ready' and (self._channel_stamp is None or self._channel_stamp[:2]!=channel_stamp[:2]):
                    # Entering 'ready' (new consent, or re-login after a denial) retries failed channels; a token refresh
                    # (revision only) keeps their backoff. IDs/states stay so unknown creations still reconcile.
                    with self._db() as db:
                        db.execute("UPDATE subscriptions SET next_attempt=0,failures=0,last_error=NULL WHERE resource LIKE '/teams/%'")
                discovered = self._desired()
                self._record_discovery(discovered)
                if not channel_stamp[0]:self._initial_resync = True
            with self._db() as db:
                due = db.execute("SELECT resource,state,expires,failures FROM subscriptions WHERE state!='retired' AND next_attempt<=? AND (state!='active' OR expires<=?) ORDER BY expires,resource",
                                 (now, now + 3600)).fetchall()
            renewed = []   # A success in this pass ends an outage: failing live watches near expiry are urgent again.
            urgent = upkeep_budget.urgent_renewal(now, renewed)
            for sub in upkeep_budget.within(budget, due, urgent):   # Soonest expiry first; urgent renewals ignore the budget.
                self._progress("subscriptions")
                renewed += [True] if self._maintain(sub["resource"]) else []
            if self._initial_resync:
                self._progress("recovering")
                self._resync()
                self._initial_resync = False
            self._retry_recovery(budget)
            self._consume(budget)
            with self._db() as db:
                failures=db.execute("SELECT resource,last_error FROM subscriptions WHERE state!='retired' AND last_error IS NOT NULL ORDER BY attempted").fetchall()
                pending=db.execute("SELECT destination FROM inbox WHERE attempts>0").fetchall()
            failed=next((item['last_error'] for item in failures if not channel_resource(item['resource'])),None)
            pending_failure=any(json.loads(item['destination']).get('kind')!='channel' for item in pending)
            chat_recovery=any(not channel_resource(resource) and (attempt['attempts'] or attempt.get('held'))
                              for resource,attempt in self._recovery_pending.items())   # Failed or held, not merely queued.
            self.error = failed if failed else ("Some notifications are deferred; unrelated conversations remain available" if pending_failure
                                                 else "Missed-message recovery pending; retry scheduled" if chat_recovery else None)
            self._progress("listening")
        except (ApiError, ValueError, TypeError, KeyError, sqlite3.Error) as error:
            self.authentication_required = getattr(error, "status", None) == 401
            # A known intake outage is an explicit recovery trigger. Schedule
            # one catch-up after the global retry delay, never a polling loop.
            self._initial_resync = True
            self._progress("authentication_required" if self.authentication_required else "disconnected")
            self.error = ("Subscription outcome unknown; automatic creation withheld" if getattr(error, "uncertain", False)
                          else "Notification connection unavailable; queued events retained")
            self.next_step = now + max(60, getattr(error, "retry_after", None) or 60)

    def wait(self, seconds):
        self.wakeup.wait(max(0, min(float(seconds), 60)))
        self.wakeup.clear()

    def status(self):
        if self.relay_failed or (self.relay and not self.relay.alive() and self.server):
            return {"state": "relay_failed", "phase": "disconnected", "error": "Automatic HTTPS relay stopped; reconnect scheduled", "mode": self.mode}
        if self.authentication_required:
            return {"state": "authentication_required", "phase": "authentication_required",
                    "error": "Microsoft sign-in needs attention", "mode": self.mode}
        if self._relay_disconnected:
            return {"state": "disconnected", "phase": "disconnected", "error": "HTTPS relay disconnected; reconnecting", "mode": self.mode}
        if self.mode == "manual" and not self.settings["public_url"]:
            return {"state": "connection_required", "error": "A public HTTPS callback is required"}
        if not self.path.exists():
            return {"state": "stopped", "error": None}
        with self._db() as db:
            pending = db.execute("SELECT count(*) FROM inbox").fetchone()[0]
            active = db.execute("SELECT count(*) FROM subscriptions WHERE state='active'").fetchone()[0]
            failed = db.execute("SELECT count(*) FROM subscriptions WHERE state!='retired' AND last_error IS NOT NULL").fetchone()[0]
            failure_rows=db.execute("SELECT resource,last_error FROM subscriptions WHERE state!='retired' AND last_error IS NOT NULL ORDER BY attempted").fetchall()
        rotations=self._pending_callbacks()
        persisted_error=next((row['last_error'] for row in failure_rows if not channel_resource(row['resource'])),None)
        error = self.error or persisted_error
        return {"state": "failed" if error else ("running" if self.server else "stopped"),
                "phase": self.phase, "error": error, "pending_events": pending,
                "known_subscriptions": active, "degraded_subscriptions": failed,
                "pending_recovery": len(self._recovery_pending), "retry_at": self.next_step,
                "receiver_ready": bool(self.server), "pending_callback_rotations": len(rotations),
                "pending_channel_recovery":sum(channel_resource(resource) for resource in self._recovery_pending),
                "channel_access":(self.graph.channel_access_status() if callable(getattr(self.graph,'channel_access_status',None)) else {'state':'not_configured'}),
                "channel_coverage":self._channel_coverage()}
