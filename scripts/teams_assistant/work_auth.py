"""Parent-only deterministic product OAuth consent using an existing work session.

The consent host is the organization profile's organization.hosts.auth; without it consent is refused.

Not an AI tool. Trusted OAuthConnection supplies every binding. No model,
password/OTP, cookie, JavaScript or owner-tab access is involved. Authorization
addresses/callback codes and DOM stay transient and out of diagnostics.
"""
from dataclasses import dataclass
import configparser
import json
import os
from pathlib import Path
import re
import secrets
import stat
import time
from urllib.parse import parse_qs, urlsplit

from . import org_profile
from .work_browser import _pages, _text
from .work_browser_policy import WorkBrowserError
from .work_browser_transport import ChromeMCP


def scope_labels():
    """{scope: exact consent-page label} from organization.consent.scopes; empty (consent refused) when unconfigured."""
    return {item.scope: item.label for item in org_profile.active().consent_scopes}


class AwsSessionConsent:
    """Approve only this CLI-issued device flow for an existing saved AWS profile.

    The browser keeps its cookies and rendered content. AwsSsoConnection must
    verify STS afterward; a browser verdict alone never proves account access.
    """
    def __init__(self, profile, owner_email, *, admission, transport=None, config_file=None):
        self.profile,self.owner_email,self.admission=profile,owner_email,admission
        self.transport=transport or ChromeMCP
        self.config_file=Path(config_file or os.environ.get('AWS_CONFIG_FILE') or Path.home()/'.aws'/'config')

    def _bindings(self, verification_url, user_code):
        from .connections import ConnectionDoctorError
        from .knowledge import _has_symlink
        try:
            if (not isinstance(self.profile,str) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,64}',self.profile)
                    or not isinstance(self.owner_email,str) or not re.fullmatch(r'[^@\s]{1,200}@[A-Za-z0-9.-]{1,200}',self.owner_email)
                    or not isinstance(user_code,str) or not re.fullmatch(r'[A-Z0-9]{4}-[A-Z0-9]{4}',user_code)
                    or not isinstance(verification_url,str) or len(verification_url)>4096):raise ValueError
            info=self.config_file.stat(follow_symlinks=False)
            if (not stat.S_ISREG(info.st_mode) or info.st_size>131072 or info.st_nlink!=1
                    or _has_symlink(self.config_file)):raise ValueError
            saved=configparser.ConfigParser(interpolation=None)
            saved.read_string(self.config_file.read_text(encoding='utf-8-sig'))
            profile=saved['default' if self.profile=='default' else 'profile '+self.profile]
            session=saved['sso-session '+profile['sso_session']] if profile.get('sso_session') else profile
            region,start,account=session['sso_region'],session['sso_start_url'],profile['sso_account_id']
            if not re.fullmatch(r'[a-z]{2}(?:-[a-z]+)+-[1-9]',region) or not re.fullmatch(r'[0-9]{12}',account):raise ValueError
            start_url,url=urlsplit(start),urlsplit(verification_url)
            valid_start=(re.fullmatch(r'[a-z0-9-]{1,63}\.awsapps\.com',start_url.hostname or '')
                or re.fullmatch(r'ssoins-[a-z0-9]+\.portal\.'+re.escape(region)+r'\.app\.aws',start_url.hostname or ''))
            if (not valid_start or start_url.scheme!='https' or start_url.username or start_url.password
                    or start_url.port not in (None,443) or start_url.query or start_url.fragment
                    or start_url.path not in ('','/','/start','/start/')):raise ValueError
            hosts={f'device.sso.{region}.amazonaws.com',f'device.sso.{region}.api.aws'}
            if (url.scheme!='https' or url.hostname not in hosts or url.port not in (None,443)
                    or url.username or url.password or url.path!='/' or url.fragment
                    or '\\' in verification_url or any(ord(c)<33 or ord(c)>126 for c in verification_url)):raise ValueError
            query=parse_qs(url.query,strict_parsing=True,max_num_fields=1)
            if query not in ({},{'user_code':[user_code]}):raise ValueError
            return {'verification_url':verification_url,'user_code':user_code,'owner_email':self.owner_email,
                    'start_url':start,'region':region,'account_id':account}
        except (OSError,UnicodeError,ValueError,KeyError,TypeError,configparser.Error):
            raise ConnectionDoctorError('sso_binding','The AWS device request does not match the saved account profile.') from None

    def authorize(self, verification_url, user_code):
        from .connections import ConnectionDoctorError
        bindings=self._bindings(verification_url,user_code)
        if not callable(self.admission):
            raise ConnectionDoctorError('native_admission','Current task admission is required for AWS session renewal.')
        self.admission()
        client=None
        try:
            client=self.transport().__enter__()
            self.admission()
            result=client.aws_device_approval(bindings,timeout=40)
            if (not isinstance(result,dict) or result.get('cleanup_confirmed') is not True
                    or result.get('status') not in ('approved','unsupported','blocked')):
                raise ConnectionDoctorError('sso_approval','The owned AWS approval could not be verified.')
            return 'approved' if result['status']=='approved' else 'credentials_requested' if result['status']=='blocked' else 'no_verdict'
        except WorkBrowserError:
            raise ConnectionDoctorError('sso_approval','The existing AWS browser session could not complete device approval.') from None
        finally:
            if client is not None:
                client.__exit__(None,None,None)
                proof=client.evidence()
                if (proof.get('driver_cleanup_confirmed') is not True or proof.get('owned_targets_remaining')!=0
                        or proof.get('unknown_target_effect') is True):
                    raise ConnectionDoctorError('consent_cleanup','Owned AWS consent-tab cleanup could not be confirmed.')


def _scope_for_label(label):
    """Exact configured titles plus their configured badge, previously-allowed and off-by-default markers."""
    normalized = ' '.join(label.split())
    for item in org_profile.active().consent_scopes:
        title = item.label
        variants = {title, title + ' Allowed before'}
        if item.tag:
            variants |= {title + ' ' + item.tag, title + ' ' + item.tag + ' Allowed before'}
        if item.off_by_default:
            variants |= {title + ' Off by default'} | ({title + ' ' + item.tag + ' Off by default'} if item.tag else set())
        if normalized in variants:
            return item.scope
    return None


@dataclass(frozen=True)
class ConsentRequest:
    authorization_endpoint: str
    issuer: str
    client_id: str
    callback_uri: str
    state: str
    resource: str
    scopes: tuple
    code_challenge: str

    def validate(self, authorize_url):
        from .connections import ConnectionDoctorError
        try:
            profile = org_profile.active()
            auth_host, resource_path, labels = profile.auth_host, profile.consent_resource_path, scope_labels()
            if not auth_host or not resource_path or not labels:
                raise ValueError
            authorize, endpoint, issuer, resource, callback = map(urlsplit, (
                authorize_url, self.authorization_endpoint, self.issuer, self.resource, self.callback_uri))
            if (len(authorize_url) > 16000 or endpoint.scheme != 'https' or endpoint.hostname != auth_host
                    or endpoint.path != '/oauth2/authorize' or endpoint.query or endpoint.fragment
                    or any(x.username or x.password or x.port not in (None, 443) for x in (endpoint, issuer, resource))
                    or issuer.scheme != 'https' or issuer.hostname != auth_host or issuer.query or issuer.fragment
                    or resource.scheme != 'https' or resource.hostname != auth_host
                    or resource.path.rstrip('/') != resource_path or resource.query or resource.fragment
                    or callback.scheme != 'http' or callback.hostname != '127.0.0.1'
                    or not callback.port or callback.path != '/callback' or callback.query or callback.fragment
                    or callback.username or callback.password or authorize.fragment
                    or (authorize.scheme, authorize.netloc, authorize.path) != (endpoint.scheme, endpoint.netloc, endpoint.path)
                    or not isinstance(self.client_id, str) or not 1 <= len(self.client_id) <= 200
                    or not re.fullmatch(r'[A-Za-z0-9_-]{32,128}', self.state)
                    or not isinstance(self.scopes, tuple) or not self.scopes or len(self.scopes) > 20
                    or len(self.scopes) != len(set(self.scopes)) or set(self.scopes) - labels.keys()):
                raise ValueError
            values = parse_qs(authorize.query, max_num_fields=16, strict_parsing=True)
            expected = {'response_type': ['code'], 'client_id': [self.client_id], 'redirect_uri': [self.callback_uri],
                        'state': [self.state], 'resource': [self.resource], 'scope': [' '.join(self.scopes)],
                        'code_challenge_method': ['S256'], 'code_challenge': [self.code_challenge]}
            if (set(values) != set(expected) or any(values.get(k) != v for k, v in expected.items())
                    or len(values['code_challenge']) != 1 or not re.fullmatch('[A-Za-z0-9_-]{43}', values['code_challenge'][0])):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ConnectionDoctorError('consent_binding', 'The parent-owned consent request did not match its OAuth bindings.') from None

    def page_kind(self, url):
        from .connections import ConnectionDoctorError
        try:
            current, callback, endpoint = urlsplit(url), urlsplit(self.callback_uri), urlsplit(self.authorization_endpoint)
            if current.fragment or current.username or current.password:
                raise ValueError
            if (current.scheme, current.netloc, current.path) == (callback.scheme, callback.netloc, callback.path):
                values = parse_qs(current.query, max_num_fields=16)
                if (values.get('state') != [self.state] or len(values.get('code', [])) != 1
                        or not 0 < len(values['code'][0]) <= 8192
                        or values.get('iss', [self.issuer]) != [self.issuer]):
                    raise ValueError
                return 'callback'
            if (current.scheme, current.netloc) != (endpoint.scheme, endpoint.netloc):
                raise ValueError
            if current.path == '/oauth/mcp/consent':
                values = parse_qs(current.query, max_num_fields=16)
                if (values.get('client_id') != [self.client_id] or len(values.get('scope', [])) != 1
                        or set(values['scope'][0].split()) != set(self.scopes)):
                    raise ValueError
                return 'consent'
            if current.path in ('/oauth/mcp/login', '/oauth/mcp/error', '/oauth2/authorize'):
                return 'login' if current.path.endswith('/login') else 'pending'
            raise ValueError
        except (ValueError, TypeError):
            raise ConnectionDoctorError('consent_origin', 'The owned consent tab left the exact approved OAuth flow.') from None


def _elements(raw):
    result = []
    for line in raw.splitlines():
        match = re.match(r'^\s*uid=([0-9]+_[0-9]+)\s+(checkbox|button)\s+(".*)', line)
        if match:
            try:
                label, length = json.JSONDecoder().raw_decode(match[3])
            except ValueError:
                continue
            result.append((match[1], match[2], label, match[3][length:]))
    return result


class WorkSessionConsent:
    def __init__(self, owner_email, *, admission, transport=None, clock=time.monotonic):
        self.owner_email = owner_email
        self.admission = admission
        self.transport = transport or ChromeMCP
        self.clock = clock

    def authorize(self, authorize_url, request):
        from .connections import CLIENT_NAME, ConnectionDoctorError
        request.validate(authorize_url)
        if not isinstance(self.owner_email, str) or not self.owner_email or not callable(self.admission):
            raise ConnectionDoctorError('consent_account', 'The expected work account and native admission are required.')
        tab, marker, client = None, 'about:blank#utopia-consent-' + secrets.token_hex(16), None
        cleanup = True
        deadline = self.clock() + 180
        def admit():
            if self.clock() >= deadline:
                raise ConnectionDoctorError('consent_budget', 'The deterministic consent time budget was reached.')
            try:
                self.admission()
            except Exception:
                raise ConnectionDoctorError('native_admission', 'Current native execution does not permit account-consent effects.') from None
        try:
            admit()
            client = self.transport().__enter__()
            before = _pages(client.tool('list_pages', {}))
            admit()
            pages = _pages(client.tool('new_page', {'url': marker, 'background': True, 'timeout': 15000}, timeout=20))
            candidates = [key for key, value in pages.items() if value == marker and key not in before]
            if len(candidates) != 1:
                raise ConnectionDoctorError('consent_tab', 'The new consent-tab identity could not be proven.')
            tab = candidates[0]
            admit()
            client.tool('navigate_page', {'pageId': tab, 'type': 'url', 'url': authorize_url, 'timeout': 30000}, timeout=35)
            for _ in range(24):
                admit()
                pages = _pages(client.tool('list_pages', {}))
                if tab not in pages:
                    raise ConnectionDoctorError('consent_tab', 'The owned consent tab is no longer available.')
                kind = request.page_kind(pages[tab])
                raw = _text(client.tool('take_snapshot', {'pageId': tab, 'verbose': False}))
                if len(raw) > 64000:
                    raise ConnectionDoctorError('consent_page', 'The consent page exceeded its bounded shape.')
                if kind == 'callback':
                    return 'approved' if 'Connection received' in raw else 'page_error'
                if kind == 'login' or re.search(r'(?i)\b(sign in|log in)\b', raw):
                    return 'credentials_requested'
                if re.search(r'(?i)multi.factor|verification code|authenticator', raw):
                    return 'mfa_required'
                if kind != 'consent':
                    raise ConnectionDoctorError('consent_page', 'The existing-session consent page did not appear.')
                if (not re.search(r'(?i)(?<![\w.+-])' + re.escape(self.owner_email) + r'(?![\w.-])', raw)
                        or CLIENT_NAME not in raw):
                    raise ConnectionDoctorError('consent_account', 'The consent page did not show the expected work account and registered app.')
                elements = _elements(raw)
                boxes = {_scope_for_label(label): (uid, attributes) for uid, role, label, attributes in elements if role == 'checkbox'}
                expected = set(request.scopes)
                if set(boxes) != expected or len(boxes) != sum(role == 'checkbox' for _, role, _, _ in elements):
                    raise ConnectionDoctorError('consent_scopes', 'The offered consent switches did not exactly match the requested scopes.')
                unchecked = [(uid, attributes) for uid, attributes in boxes.values() if not re.search(r'\bchecked\b', attributes)]
                if unchecked:
                    uid, attributes = unchecked[0]
                    if 'disabled' in attributes:
                        raise ConnectionDoctorError('consent_scopes', 'A requested scope could not be selected.')
                else:
                    approve = [uid for uid, role, label, attributes in elements if role == 'button'
                               and label == 'Allow ' + str(len(boxes)) + ' of ' + str(len(boxes))
                               and 'disabled' not in attributes]
                    if len(approve) != 1:
                        raise ConnectionDoctorError('consent_control', 'The exact bounded consent approval control was unavailable.')
                    uid = approve[0]
                # Recheck the current owned origin and native execution immediately
                # before each narrowly selected checkbox/Allow effect.
                request.page_kind(_pages(client.tool('list_pages', {}))[tab])
                admit()
                client.tool('click', {'pageId': tab, 'uid': uid}, timeout=15)
            raise ConnectionDoctorError('consent_budget', 'The deterministic consent operation budget was reached.')
        except WorkBrowserError:
            raise ConnectionDoctorError('consent_browser', 'The owned browser could not complete the existing-session consent flow.') from None
        except (KeyError, TypeError):
            raise ConnectionDoctorError('consent_page', 'The owned consent page changed unexpectedly.') from None
        finally:
            if client is not None:
                try:
                    pages = _pages(client.tool('list_pages', {}))
                    own = {key for key, value in pages.items() if value == marker}
                    if tab is not None and tab in pages:
                        own.add(tab)
                    for identity in own:
                        client.tool('close_page', {'pageId': identity}, timeout=10)
                    remaining = _pages(client.tool('list_pages', {}))
                    cleanup = not (own & remaining.keys())
                except (ValueError, OSError):
                    cleanup = False
                finally:
                    try:
                        client.__exit__(None, None, None)
                        if callable(getattr(client, 'evidence', None)):
                            proof = client.evidence()
                            cleanup = (cleanup and proof.get('driver_cleanup_confirmed') is True
                                and proof.get('owned_targets_remaining') == 0
                                and proof.get('unknown_target_effect') is not True)
                    except (ValueError, OSError):
                        cleanup = False
                if not cleanup:
                    raise ConnectionDoctorError('consent_cleanup', 'Owned consent-tab cleanup could not be confirmed.')
