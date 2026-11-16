// Fixed parent-only owned-target CDP. No upstream all-page bootstrap or arbitrary CDP dispatch.
import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {fileURLToPath} from 'node:url';

const ROOT = new Set(['Browser.getVersion', 'Target.getTargets', 'Target.setDiscoverTargets', 'Target.createTarget', 'Target.attachToTarget', 'Target.closeTarget']);
const PAGE = new Set(['Page.enable', 'Page.setLifecycleEventsEnabled', 'Page.navigate', 'Page.bringToFront', 'Accessibility.enable', 'Accessibility.getFullAXTree',
    'DOM.describeNode', 'DOM.focus', 'DOM.scrollIntoViewIfNeeded', 'DOM.getContentQuads', 'Input.dispatchMouseEvent',
    'Input.dispatchKeyEvent', 'Input.insertText', 'Emulation.setFocusEmulationEnabled']);
const METHODS = ['list_pages', 'new_page', 'navigate_page', 'take_snapshot', 'click', 'fill', 'press_key', 'wait_for', 'close_page'];
// The admitted scope comes from the trusted parent's organization profile (UTOPIA_WORK_BROWSER_SCOPE) and is
// re-validated here. Without a valid scope nothing is admitted: no host, staging pattern, auth host or Jenkins.
const NEVER = /(?!)/;
let HOSTS = new Set(), STAGING_HOST = NEVER, AUTH_HOST = '', JENKINS_ORIGIN = '';
const MAX_COMMANDS = 4096, MAX_TARGETS = 3;
const SAFE_ERROR_CODES = new Set(['operation_unconfirmed', 'navigation_readiness_deadline', 'url_denied',
    'owned_target_closed', 'unknown_target_effect', 'navigation_failed', 'cdp_deadline',
    'element_changed', 'protected_control', 'element_not_visible', 'text_deadline']);
const EFFECT_METHODS = new Set(['Target.createTarget', 'Target.closeTarget', 'Page.navigate', 'DOM.focus',
    'Input.dispatchMouseEvent', 'Input.dispatchKeyEvent', 'Input.insertText']);

const HOST_LABEL = /^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$/;
function hostName(value) {
    if (typeof value !== 'string' || value.length < 3 || value.length > 253 || value !== value.toLowerCase()) return false;
    const labels = value.split('.');
    return labels.length >= 2 && labels.every(label => HOST_LABEL.test(label)) && !/^[0-9]+$/.test(labels.at(-1));
}
function escapeRegExp(value) { return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'); }
// Exact scope: whole host names, one staging template whose {n} becomes a bounded number (everything else
// escaped), one auth host and one root https Jenkins origin. Anything malformed rejects the whole scope.
export function configureScope(scope) {
    keys(scope, ['console_hosts', 'staging_host_template', 'auth_host', 'jenkins_origin']);
    const {console_hosts: consoleHosts, staging_host_template: template, auth_host: auth, jenkins_origin: jenkins} = scope;
    if (!Array.isArray(consoleHosts) || consoleHosts.length > 8 || !consoleHosts.every(hostName)) refuse('invalid_scope');
    if (typeof template !== 'string' || (template && (template.split('{n}').length !== 2 || !template.split('.')[0].includes('{n}')
            || !hostName(template.replace('{n}', '1'))))) refuse('invalid_scope');
    if (typeof auth !== 'string' || (auth && !hostName(auth))) refuse('invalid_scope');
    if (typeof jenkins !== 'string') refuse('invalid_scope');
    if (jenkins) {
        let origin; try { origin = new URL(jenkins); } catch { refuse('invalid_scope'); }
        if (origin.protocol !== 'https:' || origin.origin !== jenkins || !hostName(origin.hostname)) refuse('invalid_scope');
    }
    const [before, after] = template ? template.split('{n}') : ['', ''];
    HOSTS = new Set(consoleHosts);
    STAGING_HOST = template ? new RegExp('^' + escapeRegExp(before) + '[1-9][0-9]{0,59}' + escapeRegExp(after) + '$') : NEVER;
    AUTH_HOST = auth; JENKINS_ORIGIN = jenkins;
}

export function safeErrorCode(error) {
    return error instanceof Error && SAFE_ERROR_CODES.has(error.message) ? error.message : 'operation_unconfirmed';
}

function refuse(code) { throw new Error(code); }
function boundedText(value, limit) {
    if (typeof value !== 'string' || value.length > limit || /[\x00-\x1f]/.test(value)) refuse('invalid_argument');
    return value;
}
function keys(value, allowed, required = allowed) {
    if (!value || typeof value !== 'object' || Array.isArray(value) || Object.keys(value).some(key => !allowed.includes(key))
            || required.some(key => !Object.hasOwn(value, key))) refuse('invalid_argument');
}
function protectedAttributes(attributes, name) {
    return ['password', 'file', 'hidden'].includes(String(attributes.get('type')).toLowerCase())
        || /password|secret|token|one.time|verification.code|\botp\b|api.?key|private.?key/i.test(
            [name, attributes.get('name'), attributes.get('id'), attributes.get('autocomplete')].filter(Boolean).join(' '));
}
export function jenkinsRequest(value) {
    keys(value, ['method', 'path', 'body'], ['method', 'path']);
    boundedText(value.path, 2000);
    const job = '(?:/job/[A-Za-z0-9_.-]{1,100}){1,6}';
    const jobQuery = '/api/json?tree=fullName,buildable,property[parameterDefinitions[name,type,choices,required,minValue,maxValue,defaultParameterValue[value]]]';
    const queueQuery = '/api/json?tree=id,cancelled,task[fullName],executable[number,url]';
    const buildQuery = '/api/json?tree=number,url,building,result,duration,description,actions[causes[shortDescription,note]]';
    if (!JENKINS_ORIGIN) refuse('jenkins_request_denied');
    const exact = new URL(value.path, JENKINS_ORIGIN);
    if (exact.origin !== JENKINS_ORIGIN || value.path.includes('..') || value.path.includes('%') || exact.hash) refuse('jenkins_request_denied');
    let valid = value.method === 'PREPARE' && value.path === '/crumbIssuer/api/json';
    if (value.method === 'GET') valid = (value.path.endsWith(jobQuery) && new RegExp('^' + job + '$').test(value.path.slice(0, -jobQuery.length)))
        || (value.path.endsWith(queueQuery) && /^\/queue\/item\/[1-9][0-9]{0,14}$/.test(value.path.slice(0, -queueQuery.length)))
        || (value.path.endsWith(buildQuery) && new RegExp('^' + job + '/[1-9][0-9]{0,14}$').test(value.path.slice(0, -buildQuery.length)));
    const annotation = new RegExp('^' + job + '/[1-9][0-9]{0,14}/submitDescription$').test(value.path);
    if (value.method === 'POST') valid = new RegExp('^' + job + '/(?:build|buildWithParameters)$').test(value.path) || annotation;
    if (!valid || value.method !== 'POST' && value.body !== undefined) refuse('jenkins_request_denied');
    if (value.method === 'POST') {
        boundedText(value.body ?? '', 32768);
        const params = [...new URLSearchParams(value.body ?? '')];
        if (params.length > 51 || new Set(params.map(([name]) => name)).size !== params.length) refuse('jenkins_request_denied');
        if (annotation && (params.length !== 1 || params[0][0] !== 'description' || params[0][1].length > 12000)) refuse('jenkins_request_denied');
    }
    return {method: value.method, path: value.path, ...(value.method === 'POST' ? {body: value.body ?? ''} : {})};
}
export function awsDeviceRequest(value) {
    keys(value, ['verification_url', 'user_code', 'owner_email', 'start_url', 'region', 'account_id']);
    if (Object.values(value).some(item => typeof item !== 'string')) refuse('aws_device_denied');
    if (!/^[A-Z0-9]{4}-[A-Z0-9]{4}$/.test(value.user_code)
            || !/^[^\s@]{1,200}@[A-Za-z0-9.-]{1,200}$/.test(value.owner_email)
            || !/^[a-z]{2}(?:-[a-z]+){1,2}-[1-9][0-9]?$/.test(value.region)
            || !/^[0-9]{12}$/.test(value.account_id)) refuse('aws_device_denied');
    const start = new URL(boundedText(value.start_url, 2048));
    const portal = new RegExp('^ssoins-[a-z0-9]+\\.portal\\.' + value.region + '\\.app\\.aws$');
    if (start.protocol !== 'https:' || !(/^[a-z0-9-]{1,63}\.awsapps\.com$/.test(start.hostname) || portal.test(start.hostname))
            || start.username || start.password || start.port || !['/', '/start', '/start/'].includes(start.pathname)
            || start.search || start.hash) refuse('aws_device_denied');
    const bound = {origins: [start.origin, 'https://device.sso.' + value.region + '.amazonaws.com',
        'https://device.sso.' + value.region + '.api.aws'], code: value.user_code};
    const issued = new URL(value.verification_url);
    if (!bound.origins.slice(1).includes(issued.origin) || issued.pathname !== '/' || issued.hash) refuse('aws_device_denied');
    awsDeviceURL(value.verification_url, bound);
    return {...value, bound};
}
function awsDeviceURL(value, binding) {
    const url = new URL(boundedText(value, 2048));
    if (!binding.origins.includes(url.origin) || url.username || url.password || url.port
            || !['/', '/start', '/start/', '/device', '/device/'].includes(url.pathname)) refuse('aws_device_denied');
    const fields = new URLSearchParams(url.search);
    if (url.hash) {
        if (!/^#\/device(?:\?|$)/.test(url.hash)) refuse('aws_device_denied');
        for (const pair of new URLSearchParams(url.hash.split('?')[1] ?? '')) fields.append(...pair);
    }
    if ([...fields].some(([name, code]) => name !== 'user_code' || code !== binding.code)
            || [...fields].length > 1) refuse('aws_device_denied');
    return 'aws_device';
}

// This exact function is the only evaluated program. It is never supplied by a
// model, and no cookies, crumb or page content crosses its result boundary. The
// origin argument is the parent-validated Jenkins origin, never page or model data.
export async function fixedJenkinsFetch(request, origin) {
    const slot = '__utopia_private_jenkins_crumb';
    if (location.origin !== origin) return {status: 401, effect_state: 'none', body_base64: ''};
    let sent = false;
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 15000);
    try {
        const headers = {Accept: 'application/json'};
        if (request.method === 'POST') {
            if (!Object.hasOwn(globalThis, slot)) return {status: 403, effect_state: 'none', body_base64: ''};
            const crumb = globalThis[slot];
            if (crumb) headers[crumb.field] = crumb.value;
            headers['Content-Type'] = 'application/x-www-form-urlencoded';
            sent = true;
        }
        const annotation = request.method === 'POST' && request.path.endsWith('/submitDescription');
        const response = await fetch(origin + request.path, {method: request.method === 'POST' ? 'POST' : 'GET',
            credentials: 'include', redirect: annotation ? 'manual' : 'error', headers, signal: controller.signal,
            ...(request.method === 'POST' ? {body: request.body} : {})});
        const state = sent ? 'confirmed' : 'none';
        if (annotation && response.type === 'opaqueredirect' && response.status === 0)
            return {status: 0, effect_state: 'unknown', body_base64: '', annotation_readback_required: true};
        if (request.method === 'POST') {
            const location = response.headers.get('Location') ?? '';
            const url = new URL(location || '/', origin + request.path);
            const annotationPath = request.path.endsWith('/submitDescription') ? request.path.slice(0, -'submitDescription'.length) : null;
            return {status: response.status, effect_state: state, body_base64: '',
                location: url.origin === origin && !url.username && !url.password
                    && (/^\/queue\/item\/[1-9][0-9]{0,14}\/$/.test(url.pathname) || annotationPath && url.pathname === annotationPath)
                    && !url.search && !url.hash ? url.href : ''};
        }
        if (request.method === 'PREPARE' && response.status === 404) {
            Object.defineProperty(globalThis, slot, {value: null, configurable: true});
            return {status: 204, effect_state: 'none', body_base64: ''};
        }
        if (!response.ok) return {status: response.status, effect_state: 'none', body_base64: ''};
        if (!(response.headers.get('Content-Type') ?? '').toLowerCase().includes('application/json'))
            return {status: 401, effect_state: 'none', body_base64: ''};
        const reader = response.body.getReader(), chunks = []; let length = 0;
        while (true) {
            const {done, value} = await reader.read(); if (done) break;
            length += value.length;
            if (length > 65536) { await reader.cancel(); return {status: 502, effect_state: 'none', body_base64: ''}; }
            chunks.push(value);
        }
        const bytes = new Uint8Array(length); let offset = 0;
        for (const chunk of chunks) { bytes.set(chunk, offset); offset += chunk.length; }
        if (request.method === 'PREPARE') {
            const crumb = JSON.parse(new TextDecoder().decode(bytes));
            if (typeof crumb.crumbRequestField !== 'string' || !/^[A-Za-z][A-Za-z0-9-]{0,99}$/.test(crumb.crumbRequestField)
                    || /^(authorization|cookie|host|origin|content-type)$/i.test(crumb.crumbRequestField)
                    || typeof crumb.crumb !== 'string' || !/^[\x21-\x7e]{1,4096}$/.test(crumb.crumb))
                return {status: 502, effect_state: 'none', body_base64: ''};
            Object.defineProperty(globalThis, slot, {value: {field: crumb.crumbRequestField, value: crumb.crumb}, configurable: true});
            return {status: 204, effect_state: 'none', body_base64: ''};
        }
        let binary = ''; for (const byte of bytes) binary += String.fromCharCode(byte);
        return {status: response.status, effect_state: 'none', body_base64: btoa(binary)};
    } catch { return {status: 0, effect_state: sent ? 'unknown' : 'none', body_base64: ''}; }
    finally { clearTimeout(timer); if (request.method === 'POST') delete globalThis[slot]; }
}
export function urlKind(value, allowBlank = false, auth = false, jenkins = false, aws = null) {
    boundedText(value, auth ? 16000 : 2048);
    if (allowBlank && /^about:blank#utopia-(?:work|consent)-[a-f0-9]{32}$/.test(value)) return 'marker';
    let url; try { url = new URL(value); } catch { refuse('url_denied'); }
    if (aws && !/[^\x21-\x7e]|\\/.test(value)) return awsDeviceURL(value, aws);
    if (url.username || url.password || url.hash || /[^\x21-\x7e]|\\/.test(value)) refuse('url_denied');
    if (/(?:access_token|refresh_token|password|client_secret|authorization)=/i.test(url.pathname + '?' + url.search)) refuse('url_denied');
    if (url.protocol === 'https:' && (url.port === '' || url.port === '443')
            && (HOSTS.has(url.hostname) || STAGING_HOST.test(url.hostname))) return 'work';
    if (jenkins && JENKINS_ORIGIN && url.origin === JENKINS_ORIGIN) return 'jenkins';
    // Parent-only auth uses the same fixed transport. Its binding guard supplies
    // the exact expected callback; no such URL is ever offered by model tools.
    if (auth && AUTH_HOST && url.protocol === 'https:' && url.hostname === AUTH_HOST && !url.port
            && ['/oauth2/authorize', '/oauth/mcp/consent', '/oauth/mcp/login', '/oauth/mcp/error'].includes(url.pathname)) return 'auth';
    if (auth && url.protocol === 'http:' && url.hostname === '127.0.0.1' && url.port && url.pathname === '/callback') return 'callback';
    refuse('url_denied');
}

export class CDPWire {
    constructor(socket) {
        this.socket = socket; this.serial = 0; this.pending = new Map(); this.closed = false;
        socket.addEventListener('message', event => {
            try {
                if (typeof event.data !== 'string' || Buffer.byteLength(event.data) > 2 * 1024 * 1024) refuse('wire_limit');
                const value = JSON.parse(event.data);
                if (!value || typeof value !== 'object') refuse('invalid_wire');
                if (!Object.hasOwn(value, 'id')) {
                    if (['Target.targetCreated', 'Target.targetInfoChanged'].includes(value.method) && this.onTargetInfo) this.onTargetInfo(value.params?.targetInfo);
                    return; // No Runtime/Network events are enabled or exposed.
                }
                if (!Number.isSafeInteger(value.id) || value.id < 1 || value.id > this.serial) refuse('invalid_wire');
                const task = this.pending.get(value.id);
                if (!task) return; // An earlier timed-out response cannot complete a different command.
                this.pending.delete(value.id); clearTimeout(task.timer);
                if (value.error || !value.result || typeof value.result !== 'object') task.reject(new Error('cdp_refused'));
                else task.resolve(value.result);
            } catch { this.fail('invalid_wire'); }
        });
        socket.addEventListener('close', () => this.fail('connection_lost'));
        socket.addEventListener('error', () => this.fail('connection_lost'));
    }
    static async connect(profile) {
        if (typeof WebSocket !== 'function') refuse('builtin_websocket_unavailable');
        const metadata = fs.readFileSync(path.join(profile, 'DevToolsActivePort'), 'utf8');
        if (Buffer.byteLength(metadata) > 4096) refuse('metadata_invalid');
        const lines = metadata.trim().split(/\r?\n/), port = Number(lines[0]);
        if (lines.length !== 2 || !Number.isInteger(port) || port < 1 || port > 65535
                || !/^\/devtools\/browser\/[A-Za-z0-9-]{1,100}$/.test(lines[1])) refuse('metadata_invalid');
        const socket = new WebSocket(`ws://127.0.0.1:${port}${lines[1]}`);
        const wire = new CDPWire(socket);
        await new Promise((resolve, reject) => {
            const timer = setTimeout(() => { socket.close(); reject(new Error('attachment_deadline')); }, 38000);
            socket.addEventListener('open', () => { clearTimeout(timer); resolve(); }, {once: true});
            socket.addEventListener('error', () => { clearTimeout(timer); reject(new Error('attachment_failed')); }, {once: true});
        });
        return wire;
    }
    send(method, params = {}, sessionId = null, timeout = 10000, privateJenkins = false) {
        const fixedJenkins = privateJenkins === true && sessionId && method === 'Runtime.evaluate';
        if (!(sessionId ? PAGE : ROOT).has(method) && !fixedJenkins || this.closed || this.serial >= MAX_COMMANDS) refuse('method_denied');
        const id = ++this.serial;
        return new Promise((resolve, reject) => {
            const timer = setTimeout(() => { this.pending.delete(id); reject(new Error('cdp_deadline')); }, Math.min(timeout, 38000));
            this.pending.set(id, {resolve, reject, timer});
            this.socket.send(JSON.stringify({id, method, params, ...(sessionId ? {sessionId} : {})}));
        });
    }
    fail(code) {
        this.closed = true;
        for (const task of this.pending.values()) { clearTimeout(task.timer); task.reject(new Error(code)); }
        this.pending.clear();
    }
    close() { this.socket.close(); this.fail('connection_closed'); }
}

export class OwnedBrowser {
    constructor(connect) {
        this.connect = connect; this.wire = null; this.pages = new Map(); this.nextPage = 1; this.generation = 0;
        this.effectState = 'none';
        this.seen = new Set(); this.initial = new Set(); this.firstOpener = new Map(); this.ownedIds = new Map(); this.info = new Map(); this.ready = false;
        this.proof = {version: 1, browser_version_responded: false, owner_page_attachments: 0, auto_attach_calls: 0,
            runtime_or_network_calls: 0, created_targets: 0, owned_popup_count: 0, unknown_target_effect: false,
            last_ax_node_count: null, last_ax_sha256: null};
    }
    async start() {
        if (this.wire && !this.ready) refuse('attachment_unconfirmed');
        if (!this.wire) {
            this.wire = await this.connect();
            const version = await this.root('Browser.getVersion');
            if (typeof version.product !== 'string' || !version.product || version.product.length > 200
                    || typeof version.protocolVersion !== 'string' || version.protocolVersion.length > 50) refuse('version_unproven');
            this.proof.browser_version_responded = true;
            const initial = await this.root('Target.getTargets');
            if (!Array.isArray(initial.targetInfos) || initial.targetInfos.length > 2048) refuse('target_metadata_invalid');
            for (const info of initial.targetInfos) { this.seen.add(info.targetId); this.initial.add(info.targetId);
                this.info.set(info.targetId, info); this.firstOpener.set(info.targetId, info.openerId ?? null); }
            this.wire.onTargetInfo = info => this.observe(info);
            await this.root('Target.setDiscoverTargets', {discover: true, filter: [{type: 'page'}, {exclude: true}]});
            this.ready = true;
        }
    }
    root(method, params = {}, timeout = 10000) {
        if (!ROOT.has(method)) refuse('method_denied');
        if (['Target.attachToTarget', 'Target.closeTarget'].includes(method)
                && ![...this.pages.values()].some(page => page.target === params.targetId)) refuse('target_denied');
        return this.dispatch(method, params, null, timeout);
    }
    async dispatch(method, params, sessionId, timeout) {
        const effect = EFFECT_METHODS.has(method);
        if (effect) this.effectState = 'unknown';
        const result = await this.wire.send(method, params, sessionId, timeout);
        if (effect) this.effectState = 'confirmed';
        return result;
    }
    page(id) {
        if (!Number.isSafeInteger(id) || !this.pages.has(id)) refuse('target_denied');
        return this.pages.get(id);
    }
    observe(info) {
        if (!info || typeof info.targetId !== 'string' || info.type !== 'page') return;
        if (this.seen.size >= 4096) { this.proof.unknown_target_effect = true; return; }
        if (!this.firstOpener.has(info.targetId)) this.firstOpener.set(info.targetId, info.openerId ?? null);
        const firstOpener = this.firstOpener.get(info.targetId);
        this.info.set(info.targetId, info);
        if (this.ownedIds.has(info.targetId)) return;
        this.seen.add(info.targetId);
        if (this.initial.has(info.targetId) || firstOpener !== (info.openerId ?? null)) {
            if (info.openerId && this.ownedIds.has(info.openerId)) this.proof.unknown_target_effect = true;
            return;
        } // Never adopt a preexisting/unrelated target after opener changes.
        if (!info.openerId || !this.ownedIds.has(info.openerId)) return;
        if (this.pages.size >= 128) { this.proof.unknown_target_effect = true; return; }
        const parent = this.ownedIds.get(info.openerId);
        const page = {id: this.nextPage++, target: info.targetId, session: null, elements: new Map(), auth: parent.auth,
                      opener: parent.id, source: 'popup', workHost: parent.workHost};
        this.pages.set(page.id, page); this.ownedIds.set(page.target, page); this.seen.add(page.target);
        this.proof.owned_popup_count++;
    }
    async sync(timeout = 10000) {
        const infos = (await this.root('Target.getTargets', {}, timeout)).targetInfos;
        if (!Array.isArray(infos) || infos.length > 2048) refuse('target_metadata_invalid');
        // Resolve trusted opener chains without ever attaching to those targets.
        for (let pass = 0; pass < 12; pass++) for (const info of infos) this.observe(info);
        for (const info of infos) this.seen.add(info.targetId);
        return infos;
    }
    async attach(page) {
        if (page.session) return;
        await this.current(page); // Validate the popup's current host BEFORE attach.
        const attached = await this.root('Target.attachToTarget', {targetId: page.target, flatten: true});
        if (typeof attached.sessionId !== 'string' || !attached.sessionId) refuse('session_unproven');
        page.session = attached.sessionId;
        await this.current(page);
        await this.scoped(page, 'Page.enable');
        await this.scoped(page, 'Page.setLifecycleEventsEnabled', {enabled: true});
        await this.scoped(page, 'Accessibility.enable');
        await this.scoped(page, 'Emulation.setFocusEmulationEnabled', {enabled: true});
        await this.scoped(page, 'Page.bringToFront');
    }
    scoped(page, method, params = {}, timeout = 10000) {
        if (this.pages.get(page.id) !== page || !page.session || !PAGE.has(method)) refuse('session_denied');
        return this.dispatch(method, params, page.session, timeout);
    }
    async current(page) {
        const target = (await this.sync()).find(target => target.targetId === page.target && target.type === 'page');
        if (!target) refuse('owned_target_closed');
        if (this.proof.unknown_target_effect) refuse('unknown_target_effect');
        urlKind(target.url, true, page.auth, page.jenkins, page.awsDevice);
        if (page.workHost && new URL(target.url).hostname !== page.workHost) refuse('url_denied');
        return target.url;
    }
    async listing() {
        await this.start();
        const infos = await this.sync();
        return this.listed(infos);
    }
    listed(infos) {
        const pages = [];
        for (const page of this.pages.values()) {
            const found = infos.find(target => target.targetId === page.target && target.type === 'page');
            if (found) pages.push({pageId: page.id, url: found.url, source: page.source ?? 'created', opener_page_id: page.opener ?? null});
        }
        return {content: [{type: 'text', text: pages.map(page => `${page.pageId}: ${page.url}`).join('\n')}],
                structuredContent: {owned_pages: pages, transport_proof: {...this.proof, owned_targets_remaining: pages.length}}};
    }
    async navigationReady(page, deadline) {
        // A successful Page.navigate may precede committed target metadata.
        // Empty metadata/the exact own bootstrap marker are unresolved, never
        // approved destinations. Only this target's metadata is considered.
        while (true) {
            const remaining = deadline - performance.now();
            if (remaining <= 0) refuse('navigation_readiness_deadline');
            const infos = await this.sync(Math.min(10000, remaining));
            const target = infos.find(info => info.targetId === page.target && info.type === 'page');
            if (!target) refuse('owned_target_closed');
            if (this.proof.unknown_target_effect) refuse('unknown_target_effect');
            const pending = target.url === '' || page.marker && target.url === page.marker;
            if (!pending) {
                urlKind(target.url, false, page.auth, page.jenkins, page.awsDevice);
                if (page.workHost && new URL(target.url).hostname !== page.workHost) refuse('url_denied');
            }
            const left = deadline - performance.now();
            if (left <= 0) refuse('navigation_readiness_deadline');
            if (!pending) return this.listed(infos);
            await new Promise(resolve => setTimeout(resolve, Math.min(100, left)));
        }
    }
    async snapshot(page) {
        await this.attach(page);
        const url = await this.current(page);
        const data = await this.scoped(page, 'Accessibility.getFullAXTree');
        if (!Array.isArray(data.nodes) || data.nodes.length > 12000) refuse('ax_limit');
        if (await this.current(page) !== url) refuse('page_changed');
        page.elements = new Map(); page.snapshotURL = url;
        const generation = ++this.generation, lines = []; let valueProbes = 0;
        for (const node of data.nodes) {
            if (node.ignored) continue;
            const role = String(node.role?.value ?? 'generic'), name = String(node.name?.value ?? '').slice(0, 3000);
            const uid = `${generation}_${lines.length}`;
            const properties = new Map((node.properties ?? []).map(item => [item.name, item.value?.value]));
            let secret = /password|secret|token|one.time|verification.code|\botp\b|api.?key|private.?key/i.test(name);
            if (!secret && (node.value?.value !== undefined || ['textbox', 'searchbox', 'combobox', 'spinbutton'].includes(role))) {
                if (!Number.isSafeInteger(node.backendDOMNodeId) || ++valueProbes > 128) secret = true;
                else {
                    try {
                        const detail = await this.scoped(page, 'DOM.describeNode', {backendNodeId: node.backendDOMNodeId, depth: 0});
                        const attributes = new Map();
                        for (let i = 0; i < (detail.node?.attributes ?? []).length; i += 2) attributes.set(detail.node.attributes[i], detail.node.attributes[i + 1]);
                        secret = secret || protectedAttributes(attributes, name);
                    } catch { secret = true; }
                }
            }
            const value = secret ? '[withheld]' : String(node.value?.value ?? '').slice(0, 5000);
            let line = `uid=${uid} ${role} ${JSON.stringify(name)}`;
            if (properties.get('checked') === true || properties.get('checked') === 'true') line += ' checked';
            if (properties.get('disabled') === true) line += ' disabled';
            if (properties.get('focused') === true) line += ' focused';
            if (typeof properties.get('url') === 'string') line += ` url=${JSON.stringify(properties.get('url'))}`;
            if (value) line += ` value=${JSON.stringify(value)}`;
            lines.push(line);
            if (Number.isSafeInteger(node.backendDOMNodeId) && !secret) {
                page.elements.set(uid, {backend: node.backendDOMNodeId, role, name, checked: properties.get('checked')});
            }
        }
        const text = lines.join('\n');
        if (Buffer.byteLength(text) > 128000) refuse('snapshot_limit');
        this.proof.last_ax_node_count = data.nodes.length;
        this.proof.last_ax_sha256 = crypto.createHash('sha256').update(text).digest('hex');
        return {content: [{type: 'text', text}], structuredContent: {transport_proof: {...this.proof}}};
    }
    async element(page, uid) {
        boundedText(uid, 40);
        const previous = page.elements.get(uid);
        if (!previous || page.snapshotURL !== await this.current(page)) refuse('element_changed');
        const current = await this.scoped(page, 'Accessibility.getFullAXTree');
        const node = current.nodes?.find(node => node.backendDOMNodeId === previous.backend && !node.ignored);
        if (!node || node.role?.value !== previous.role || String(node.name?.value ?? '') !== previous.name) refuse('element_changed');
        const description = await this.scoped(page, 'DOM.describeNode', {backendNodeId: previous.backend, depth: 0});
        const attributes = new Map();
        for (let i = 0; i < (description.node?.attributes ?? []).length; i += 2) attributes.set(description.node.attributes[i], description.node.attributes[i + 1]);
        if (protectedAttributes(attributes, previous.name) || attributes.has('download')
                || /upload|download/i.test(previous.name)) refuse('protected_control');
        if (attributes.has('target') && !['_self', '_blank', '_top', '_parent', ''].includes(attributes.get('target'))) refuse('named_window_denied');
        const href = attributes.get('href');
        if (href) urlKind(new URL(href, page.snapshotURL).href, false, page.auth);
        return previous;
    }
    async click(page, element) {
        await this.scoped(page, 'DOM.scrollIntoViewIfNeeded', {backendNodeId: element.backend});
        const data = await this.scoped(page, 'DOM.getContentQuads', {backendNodeId: element.backend});
        const quad = data.quads?.find(quad => Array.isArray(quad) && quad.length === 8 && quad.every(Number.isFinite));
        if (!quad) refuse('element_not_visible');
        const x = (quad[0] + quad[2] + quad[4] + quad[6]) / 4, y = (quad[1] + quad[3] + quad[5] + quad[7]) / 4;
        if (x < 0 || y < 0 || x > 100000 || y > 100000) refuse('element_not_visible');
        await this.scoped(page, 'Input.dispatchMouseEvent', {type: 'mousePressed', x, y, button: 'left', clickCount: 1});
        await this.scoped(page, 'Input.dispatchMouseEvent', {type: 'mouseReleased', x, y, button: 'left', clickCount: 1});
    }
    async key(page, key) {
        const keys = {Enter: ['Enter', 13], Tab: ['Tab', 9], Escape: ['Escape', 27], ArrowDown: ['ArrowDown', 40], ArrowUp: ['ArrowUp', 38], Space: [' ', 32]};
        if (!Object.hasOwn(keys, key)) refuse('key_denied');
        const [value, code] = keys[key];
        await this.scoped(page, 'Input.dispatchKeyEvent', {type: 'keyDown', key: value, windowsVirtualKeyCode: code});
        await this.scoped(page, 'Input.dispatchKeyEvent', {type: 'keyUp', key: value, windowsVirtualKeyCode: code});
    }
    async call(name, args) {
        this.effectState = 'none';
        if (!METHODS.includes(name)) refuse('method_denied');
        await this.start();
        if (name === 'list_pages') { keys(args, []); return this.listing(); }
        if (name === 'new_page') {
            if (this.proof.unknown_target_effect) refuse('unknown_target_effect');
            keys(args, ['url', 'background', 'timeout'], ['url']);
            urlKind(args.url, true);
            if (this.pages.size >= MAX_TARGETS) refuse('target_limit');
            const before = new Set((await this.sync()).map(info => info.targetId));
            let created;
            try { created = await this.root('Target.createTarget', {url: args.url, background: true}); }
            catch (error) { this.proof.unknown_target_effect = true; throw error; }
            if (typeof created.targetId !== 'string' || !created.targetId || created.targetId.length > 256
                    || [...this.pages.values()].some(page => page.target === created.targetId)
                    || before.has(created.targetId) || this.ownedIds.has(created.targetId)) {
                this.proof.unknown_target_effect = true; refuse('creation_unproven');
            }
            const page = {id: this.nextPage++, target: created.targetId, session: null, elements: new Map(), auth: args.url.startsWith('about:blank#utopia-consent-'), source: 'created',
                          marker: args.url.startsWith('about:blank#utopia-') ? args.url : null};
            this.pages.set(page.id, page); this.ownedIds.set(page.target, page); this.seen.add(page.target); this.proof.created_targets++;
            await this.attach(page);
            return this.listing();
        }
        const page = this.page(args.pageId);
        if (name === 'close_page') {
            keys(args, ['pageId']);
            await this.closePage(page);
            return this.listing();
        }
        if (this.proof.unknown_target_effect) refuse('unknown_target_effect');
        await this.current(page);
        await this.attach(page);
        if (name === 'navigate_page') {
            keys(args, ['pageId', 'type', 'url', 'timeout'], ['pageId', 'url']);
            if (args.type !== undefined && args.type !== 'url') refuse('method_denied');
            urlKind(args.url, false, page.auth, page.jenkins, page.awsDevice); page.elements.clear();
            const host = new URL(args.url).hostname;
            if (page.workHost && host !== page.workHost) refuse('url_denied');
            if (STAGING_HOST.test(host)) page.workHost = host;
            if (args.timeout !== undefined && (!Number.isFinite(args.timeout) || args.timeout < 1)) refuse('invalid_argument');
            const budget = Math.min(args.timeout ?? 30000, 30000), deadline = performance.now() + budget;
            const navigation = await this.scoped(page, 'Page.navigate', {url: args.url}, budget);
            if (navigation.errorText) refuse('navigation_failed');
            return this.navigationReady(page, deadline);
        }
        if (name === 'take_snapshot') { keys(args, ['pageId', 'verbose'], ['pageId']); return this.snapshot(page); }
        if (name === 'wait_for') {
            keys(args, ['pageId', 'text', 'timeout'], ['pageId', 'text']);
            if (!Array.isArray(args.text) || args.text.length !== 1 || !boundedText(args.text[0], 160)) refuse('invalid_argument');
            const deadline = Date.now() + 10000;
            do {
                const snapshot = await this.snapshot(page);
                if (snapshot.content[0].text.includes(args.text[0])) return snapshot;
                await new Promise(resolve => setTimeout(resolve, 250));
            } while (Date.now() < deadline);
            refuse('text_deadline');
        }
        if (name === 'press_key') { keys(args, ['pageId', 'key']); await this.key(page, args.key); }
        else {
            keys(args, name === 'fill' ? ['pageId', 'uid', 'value'] : ['pageId', 'uid']);
            const element = await this.element(page, args.uid);
            if (name === 'click') await this.click(page, element);
            else {
                const value = boundedText(args.value, 2000);
                if (['checkbox', 'radio', 'switch'].includes(element.role)) {
                    if (!['true', 'false'].includes(value)) refuse('invalid_argument');
                    if (String(element.checked) !== value) await this.click(page, element);
                } else {
                    if (!['textbox', 'searchbox', 'combobox'].includes(element.role)) refuse('control_not_editable');
                    await this.scoped(page, 'DOM.focus', {backendNodeId: element.backend});
                    await this.scoped(page, 'Input.dispatchKeyEvent', {type: 'rawKeyDown', key: 'a', code: 'KeyA', windowsVirtualKeyCode: 65, modifiers: 2});
                    await this.scoped(page, 'Input.dispatchKeyEvent', {type: 'keyUp', key: 'a', code: 'KeyA', windowsVirtualKeyCode: 65, modifiers: 2});
                    await this.scoped(page, 'Input.dispatchKeyEvent', {type: 'keyDown', key: 'Backspace', windowsVirtualKeyCode: 8});
                    await this.scoped(page, 'Input.dispatchKeyEvent', {type: 'keyUp', key: 'Backspace', windowsVirtualKeyCode: 8});
                    await this.scoped(page, 'Input.insertText', {text: value});
                }
            }
        }
        page.elements.clear(); await this.current(page);
        return {content: [{type: 'text', text: 'Owned page operation completed; take a fresh snapshot.'}],
                structuredContent: {transport_proof: {...this.proof}}};
    }
    async jenkinsAPI(arguments_) {
        const request = jenkinsRequest(arguments_);   // Refuses when no Jenkins origin is configured.
        if (!this.jenkinsPage) {
            const marker = 'about:blank#utopia-work-' + crypto.randomBytes(16).toString('hex');
            const opened = await this.call('new_page', {url: marker});
            const id = opened.structuredContent.owned_pages.find(row => row.url === marker)?.pageId;
            this.jenkinsPage = this.page(id); this.jenkinsPage.jenkins = true;
            await this.call('navigate_page', {pageId: id, url: JENKINS_ORIGIN + '/'});
        }
        const page = this.jenkinsPage;
        if (new URL(await this.current(page)).origin !== JENKINS_ORIGIN) refuse('url_denied');
        this.effectState = request.method === 'POST' ? 'unknown' : 'none';
        this.proof.runtime_or_network_calls++;
        const result = await this.wire.send('Runtime.evaluate', {expression: '(' + fixedJenkinsFetch.toString() + ')(' + JSON.stringify(request)
            + ',' + JSON.stringify(JENKINS_ORIGIN) + ')',
            awaitPromise: true, returnByValue: true}, page.session, 20000, true);
        const value = result.result?.value;
        if (result.exceptionDetails || !value || !Number.isInteger(value.status)
                || !['none', 'confirmed', 'unknown'].includes(value.effect_state)
                || typeof value.body_base64 !== 'string' || value.body_base64.length > 90000) refuse('operation_unconfirmed');
        this.effectState = value.effect_state;
        return {structuredContent: {jenkins_response: value, transport_proof: {...this.proof}}};
    }
    async awsDeviceApproval(arguments_) {
        const request = awsDeviceRequest(arguments_); let page = null, approved = false, blocked = false, cleanup = false, failedState = null;
        try {
            const marker = 'about:blank#utopia-work-' + crypto.randomBytes(16).toString('hex');
            const opened = await this.call('new_page', {url: marker});
            page = this.page(opened.structuredContent.owned_pages.find(row => row.url === marker)?.pageId);
            page.awsDevice = request.bound;
            await this.call('navigate_page', {pageId: page.id, url: request.verification_url});
            let identityProven = false;
            for (let step = 0; step < 4; step++) {
                await this.current(page);
                const data = await this.scoped(page, 'Accessibility.getFullAXTree');
                if (!Array.isArray(data.nodes) || data.nodes.length > 12000) break;
                const nodes = data.nodes.filter(node => !node.ignored);
                const text = nodes.map(node => String(node.name?.value ?? '') + ' ' + String(node.value?.value ?? '')).join('\n');
                if (text.length > 64000) break;
                if (/password|authenticator|multi.factor|one.time password|\bmfa\b|security key/i.test(text)) { blocked = true; break; }
                if (/permissions requested|requested permissions/i.test(text)) break;
                if (identityProven && /request (?:has been )?approved|you (?:can|may) close this (?:window|tab)|access granted|authorization successful/i.test(text)) {
                    approved = true; break;
                }
                const emails = text.match(/[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+/g) ?? [];
                const owner = emails.some(email => email.replace(/\.$/, '').toLowerCase() === request.owner_email.toLowerCase());
                if (owner && text.includes(request.user_code)) identityProven = true;
                if (!identityProven) {
                    // The code comes from this parent's CLI device flow. It
                    // is never a password/OTP or a model-selected field value.
                    const fields = nodes.filter(node => node.role?.value === 'textbox'
                        && ['User code', 'Device code'].includes(node.name?.value));
                    const next = nodes.filter(node => node.role?.value === 'button' && node.name?.value === 'Next');
                    const current = new URL(await this.current(page));
                    if (step !== 0 || !current.hostname.startsWith('device.sso.')
                            || !/authorize your device|device authorization/i.test(text)
                            || fields.length !== 1 || next.length !== 1
                            || !Number.isSafeInteger(fields[0].backendDOMNodeId) || !Number.isSafeInteger(next[0].backendDOMNodeId)
                            || fields[0].value?.value && fields[0].value.value !== request.user_code) break;
                    const field = await this.scoped(page, 'DOM.describeNode', {backendNodeId: fields[0].backendDOMNodeId, depth: 0});
                    const attrs = new Map();
                    for (let i = 0; i < (field.node?.attributes ?? []).length; i += 2) attrs.set(field.node.attributes[i], field.node.attributes[i + 1]);
                    if (protectedAttributes(attrs, fields[0].name.value)) break;
                    if (!fields[0].value?.value) {
                        await this.scoped(page, 'DOM.focus', {backendNodeId: fields[0].backendDOMNodeId});
                        await this.scoped(page, 'Input.insertText', {text: request.user_code});
                    }
                    await this.click(page, {backend: next[0].backendDOMNodeId});
                    await new Promise(resolve => setTimeout(resolve, 250));
                    continue;
                }
                if (!owner || !/\bbotocore-client-[A-Za-z0-9._-]{1,150}\b/.test(text)) break;
                const buttons = nodes.filter(node => node.role?.value === 'button'
                    && ['Confirm and continue', 'Allow access'].includes(node.name?.value));
                if (buttons.length !== 1 || !Number.isSafeInteger(buttons[0].backendDOMNodeId)) break;
                // Device-code approval has no general browser input gateway.
                // Reconfirm the same exact bound owner/template before input.
                await this.current(page);
                const detail = await this.scoped(page, 'DOM.describeNode', {backendNodeId: buttons[0].backendDOMNodeId, depth: 0});
                const attributes = new Map();
                for (let i = 0; i < (detail.node?.attributes ?? []).length; i += 2) attributes.set(detail.node.attributes[i], detail.node.attributes[i + 1]);
                if (protectedAttributes(attributes, buttons[0].name.value)) break;
                await this.click(page, {backend: buttons[0].backendDOMNodeId});
                await new Promise(resolve => setTimeout(resolve, 250));
            }
        } catch (error) { failedState = this.effectState; throw error; }
        finally {
            if (page) {
                try { await this.closePage(page); cleanup = !this.pages.has(page.id) && !this.proof.unknown_target_effect; }
                catch { cleanup = false; }
            }
            if (failedState !== null) this.effectState = failedState;
        }
        return {structuredContent: {aws_device: {status: approved && cleanup ? 'approved' : blocked && cleanup ? 'blocked' : 'unsupported',
            reason: approved && cleanup ? 'bound_device_approved' : blocked && cleanup ? 'credentials_required' : 'recognized_device_confirmation_unavailable', cleanup_confirmed: cleanup},
            transport_proof: {...this.proof}}};
    }
    async closePage(page) {
        const before = await this.sync();
        // Close the parent first so it cannot schedule additional window.open
        // effects, then close only its positively correlated descendants.
        if (this.pages.has(page.id)) {
            if (before.some(info => info.targetId === page.target)) {
                const closed = await this.root('Target.closeTarget', {targetId: page.target}, 3000);
                if (closed.success !== true) refuse('cleanup_unconfirmed');
            }
            this.pages.delete(page.id);
        }
        await this.sync();
        const below = child => { for (let parent = child.opener, depth = 0; parent && depth < 12; depth++) {
            if (parent === page.id) return true; parent = [...this.ownedIds.values()].find(item => item.id === parent)?.opener;
        } return false; };
        for (const child of [...this.pages.values()].filter(below)) {
            const closed = await this.root('Target.closeTarget', {targetId: child.target}, 3000);
            if (closed.success !== true) refuse('cleanup_unconfirmed'); this.pages.delete(child.id);
        }
    }
    async close() {
        let confirmed = true;
        if (this.wire) {
            for (const page of [...this.pages.values()]) {
                try { if (this.pages.has(page.id)) await this.closePage(page); }
                catch { confirmed = false; }
            }
            this.wire.close();
        }
        return confirmed && !this.proof.unknown_target_effect && this.pages.size === 0;
    }
}

export async function serve(browser, input = process.stdin, output = process.stdout) {
    let buffered = '', requests = 0;
    const respond = value => { const wire = JSON.stringify(value); if (Buffer.byteLength(wire) > 256 * 1024) refuse('response_limit'); output.write(wire + '\n'); };
    try {
        for await (const chunk of input) {
            buffered += chunk.toString('utf8');
            if (Buffer.byteLength(buffered) > 32768) refuse('input_limit');
            let newline;
            while ((newline = buffered.indexOf('\n')) >= 0) {
                const line = buffered.slice(0, newline); buffered = buffered.slice(newline + 1);
                if (Buffer.byteLength(line) > 16384 || ++requests > 1024) refuse('input_limit');
                const request = JSON.parse(line);
                if (request.method === 'notifications/initialized' && request.id === undefined) continue;
                if (request.jsonrpc !== '2.0' || !Number.isSafeInteger(request.id) || request.id < 1 || request.id > 1024) refuse('invalid_request');
                let result;
                try {
                    if (request.method === 'initialize') result = {protocolVersion: '2025-03-26', capabilities: {tools: {}}, serverInfo: {name: 'owned-target-cdp', version: '1'}};
                    else if (request.method === 'tools/list') result = {tools: METHODS.map(name => ({name, inputSchema: {type: 'object', properties: {pageId: {type: 'integer'}}}}))};
                    else if (request.method === 'tools/call') { keys(request.params, ['name', 'arguments']); result = await browser.call(request.params.name, request.params.arguments); }
                    else if (request.method === 'jenkins_api') result = await browser.jenkinsAPI(request.params);
                    else if (request.method === 'aws_device_approval') result = await browser.awsDeviceApproval(request.params);
                    else if (request.method === 'shutdown') {
                        keys(request.params ?? {}, []); const cleanup = await browser.close();
                        respond({jsonrpc: '2.0', id: request.id, result: {cleanup_confirmed: cleanup,
                            structuredContent: {transport_proof: {...browser.proof, owned_targets_remaining: browser.pages.size}}}}); return;
                    }
                    else refuse('method_denied');
                } catch (error) { result = {isError: true, content: [{type: 'text', text: 'The fixed owned-target browser operation did not complete.'}],
                    structuredContent: {error_code: safeErrorCode(error), effect_state: browser.effectState,
                        transport_proof: {...browser.proof}}}; }
                respond({jsonrpc: '2.0', id: request.id, result});
            }
        }
    } finally { await browser.close(); }
}

if (process.argv[1] && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url)) {
    const args = process.argv.slice(2);
    if (args.length !== 2 || args[0] !== '--profile' || !path.isAbsolute(args[1])) process.exit(2);
    try { configureScope(JSON.parse(process.env.UTOPIA_WORK_BROWSER_SCOPE ?? '')); } catch { process.exit(2); }
    const browser = new OwnedBrowser(() => CDPWire.connect(args[1]));
    const lifetime = setTimeout(() => { browser.close().finally(() => process.exit(1)); }, 900000);
    try { await serve(browser); } catch { process.exitCode = 1; } finally { clearTimeout(lifetime); }
}
