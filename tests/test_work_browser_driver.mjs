import test from 'node:test';
import assert from 'node:assert/strict';
import {Readable, Writable} from 'node:stream';
import fs from 'node:fs';
import vm from 'node:vm';
import {createServer} from 'node:http';
import {OwnedBrowser, CDPWire, serve, urlKind, safeErrorCode, jenkinsRequest, fixedJenkinsFetch, awsDeviceRequest, configureScope} from '../scripts/teams_assistant/work_browser_driver.mjs';

// The neutral example organization's scope, exactly as the parent passes it (org_profile.browser_scope()).
const JENKINS = 'https://ci.example.test';
const SCOPE = {console_hosts: ['console.example.test'], staging_host_template: 'stage{n}.example.test',
    auth_host: 'api.example.test', jenkins_origin: JENKINS};
configureScope(SCOPE);

const marker = 'about:blank#utopia-work-' + 'a'.repeat(32);
const work = 'https://console.example.test/console/tooling';
const member = 'https://stage1.example.test/';

class FakeCDP {
    constructor() {
        this.calls = []; this.targets = [{targetId: 'owner', type: 'page', url: 'https://private.invalid/mail'}];
        this.serial = 0; this.sessions = new Map(); this.closed = false;
        this.ax = [
            {nodeId: '1', backendDOMNodeId: 1, role: {value: 'RootWebArea'}, name: {value: 'Tooling Console'}},
            {nodeId: '2', backendDOMNodeId: 2, role: {value: 'textbox'}, name: {value: 'Search tools'}, value: {value: 'old'}},
            {nodeId: '3', backendDOMNodeId: 3, role: {value: 'button'}, name: {value: 'Next'}},
            {nodeId: '4', backendDOMNodeId: 4, role: {value: 'link'}, name: {value: 'Link'}}];
        this.attributes = new Map();
    }
    async send(method, params, sessionId, timeout) {
        this.calls.push({method, params: {...params}, sessionId, timeout, at: performance.now()});
        if (sessionId) {
            assert.notEqual(this.sessions.get(sessionId), 'owner');
            assert(this.sessions.has(sessionId), 'Every page command must use a manually owned session');
        }
        if (method === 'Browser.getVersion') return {product: 'Chrome/SyntheticFixture', protocolVersion: '1.3'};
        if (method === 'Target.setDiscoverTargets') return {};
        if (method === 'Target.getTargets') {
            if (this.onTargets) await this.onTargets();
            return {targetInfos: this.targets.map(item => ({...item}))};
        }
        if (method === 'Target.createTarget') {
            const targetId = 'created-' + ++this.serial;
            this.targets.push({targetId, type: 'page', url: params.url}); return {targetId};
        }
        if (method === 'Target.attachToTarget') {
            assert.notEqual(params.targetId, 'owner');
            const sessionId = 'session-' + params.targetId; this.sessions.set(sessionId, params.targetId); return {sessionId};
        }
        if (method === 'Target.closeTarget') {
            assert.notEqual(params.targetId, 'owner');
            this.targets = this.targets.filter(item => item.targetId !== params.targetId); return {success: true};
        }
        if (method === 'Page.navigate') {
            if (this.onNavigate) return this.onNavigate(params, sessionId);
            this.targets.find(item => item.targetId === this.sessions.get(sessionId)).url = params.url; return {};
        }
        if (method === 'Accessibility.getFullAXTree') {
            if (this.axError) throw new Error('PRIVATE_CDP_ERROR_CANARY');
            return {nodes: structuredClone(this.ax)};
        }
        if (method === 'Runtime.evaluate' && this.onEvaluate) return this.onEvaluate(params);
        if (method === 'DOM.describeNode') return {node: {attributes: this.attributes.get(params.backendNodeId) ?? ['type', 'text']}};
        if (method === 'DOM.getContentQuads') return {quads: [[0, 0, 20, 0, 20, 20, 0, 20]]};
        if (method === 'Input.dispatchMouseEvent' && params.type === 'mouseReleased' && this.onClick) this.onClick();
        assert(['Page.enable', 'Page.setLifecycleEventsEnabled', 'Page.bringToFront', 'Accessibility.enable',
            'Emulation.setFocusEmulationEnabled', 'DOM.scrollIntoViewIfNeeded', 'DOM.focus',
            'Input.dispatchMouseEvent', 'Input.dispatchKeyEvent', 'Input.insertText'].includes(method), method);
        return {};
    }
    close() { this.closed = true; }
}
function fixture() { const wire = new FakeCDP(); return {wire, browser: new OwnedBrowser(async () => wire)}; }
async function opened(browser, url = work) {
    const result = await browser.call('new_page', {url: marker});
    const id = result.structuredContent.owned_pages.find(page => page.url === marker).pageId;
    await browser.call('navigate_page', {pageId: id, type: 'url', url}); return id;
}
function uid(snapshot, role) { return snapshot.content[0].text.split('\n').find(line => line.includes(' ' + role + ' ')).match(/uid=(\d+_\d+)/)[1]; }

test('both language implementations use the exact approved navigation golden vectors', () => {
    const contract = JSON.parse(fs.readFileSync(new URL('../apps/teams-assistant/work-browser.contract.json', import.meta.url), 'utf8'));
    for (const vector of contract.navigation_vectors) {
        if (vector.allowed) assert.equal(urlKind(vector.url), 'work');
        else assert.throws(() => urlKind(vector.url));
    }
});

test('shared post-navigation vectors settle only exact own metadata and never admit pending, forbidden or owner targets', async () => {
    const contract = JSON.parse(fs.readFileSync(new URL('../apps/teams-assistant/work-browser.contract.json', import.meta.url), 'utf8'));
    for (const vector of contract.post_navigation_vectors) {
        const {wire, browser} = fixture();
        const created = await browser.call('new_page', {url: marker});
        const pageId = created.structuredContent.owned_pages[0].pageId;
        let reads = 0;
        if (vector.owner_url) wire.targets[0].url = vector.owner_url;
        wire.onNavigate = async () => {
            wire.onTargets = async () => {
                const url = vector.urls[Math.min(reads++, vector.urls.length - 1)];
                if (url === null) wire.targets = wire.targets.filter(info => info.targetId !== 'created-1');
                else wire.targets.find(info => info.targetId === 'created-1').url = url === '$own_marker' ? marker : url;
                if (vector.ownership_uncertain) wire.targets[0].openerId = 'created-1';
            };
            return {};
        };
        const start = wire.calls.length;
        const action = browser.call('navigate_page', {pageId, type: 'url', url: work,
            timeout: vector.outcome === 'approved' ? 1000 : 30});
        if (vector.outcome === 'approved') {
            const result = await action;
            assert.equal(result.structuredContent.owned_pages.find(page => page.pageId === pageId).url,
                vector.urls.at(-1));
            assert.equal(reads, 2, vector.id);
        } else {
            await assert.rejects(action, error => error.message === vector.outcome, vector.id);
            if (vector.outcome !== 'navigation_readiness_deadline') assert.equal(reads, 1, vector.id);
        }
        assert(!wire.calls.slice(start).some(call => /^(DOM|Input)\.|Accessibility.getFullAXTree/.test(call.method)), vector.id);
        assert(wire.calls.filter(call => call.method === 'Target.attachToTarget').every(call => call.params.targetId === 'created-1'));
        wire.onTargets = null;
        await browser.close();
        assert(wire.targets.some(info => info.targetId === 'owner'), vector.id);
        assert(!wire.calls.some(call => call.method === 'Target.closeTarget' && call.params.targetId === 'owner'));
    }
});

test('Page.navigate and metadata readiness share a single deadline, including time already spent navigating', async () => {
    const {wire, browser} = fixture();
    const created = await browser.call('new_page', {url: marker});
    wire.onNavigate = async () => {
        await new Promise(resolve => setTimeout(resolve, 35));
        wire.targets.find(info => info.targetId === 'created-1').url = '';
        return {};
    };
    const start = performance.now(), calls = wire.calls.length;
    await assert.rejects(browser.call('navigate_page', {pageId: created.structuredContent.owned_pages[0].pageId,
        type: 'url', url: work, timeout: 60}), /navigation_readiness_deadline/);
    assert(performance.now() - start < 1000);
    const navigation = wire.calls.slice(calls).find(call => call.method === 'Page.navigate');
    assert.equal(navigation.timeout, 60);
    const afterward = wire.calls.slice(wire.calls.indexOf(navigation) + 1);
    assert(afterward.every(call => call.method === 'Target.getTargets' && call.timeout <= 30));
    assert(afterward.every(call => call.at - navigation.at < 61));
    assert(afterward.every(call => call.timeout <= 60 - (call.at - navigation.at) + 2));
    await browser.close();
    const capped = fixture();
    const target = await capped.browser.call('new_page', {url: marker});
    await capped.browser.call('navigate_page', {pageId: target.structuredContent.owned_pages[0].pageId,
        url: work, timeout: 60000});
    assert.equal(capped.wire.calls.find(call => call.method === 'Page.navigate').timeout, 30000);
    await capped.browser.close();
});

test('only whitelisted diagnostics survive driver errors and match executable parent-message vectors', async () => {
    const contract = JSON.parse(fs.readFileSync(new URL('../apps/teams-assistant/work-browser.contract.json', import.meta.url), 'utf8'));
    for (const vector of contract.error_vectors) assert.equal(safeErrorCode(new Error(vector.code)), vector.safe_code);
    for (const message of ['navigation_readiness_deadline', 'PRIVATE_ERROR_DETAIL_CANARY https://private.invalid/?state=private']) {
        const browser = {proof: {}, pages: new Map(), async call() { throw new Error(message); }, async close() { return true; }};
        const chunks = [], output = new Writable({write(chunk, _encoding, callback) { chunks.push(chunk.toString()); callback(); }});
        await serve(browser, Readable.from([JSON.stringify({jsonrpc: '2.0', id: 1, method: 'tools/call',
            params: {name: 'navigate_page', arguments: {pageId: 1, url: 'PRIVATE_ARGUMENT_CANARY'}}}) + '\n']), output);
        const raw = chunks.join(''), result = JSON.parse(raw).result;
        assert.equal(result.structuredContent.error_code, safeErrorCode(new Error(message)));
        assert(!raw.includes('PRIVATE_ERROR_DETAIL_CANARY')); assert(!raw.includes('private.invalid'));
        assert(!raw.includes('PRIVATE_ARGUMENT_CANARY'));
    }
});

test('initial readiness reads metadata only and never bootstraps/selects/emulates owner pages', async () => {
    const {wire, browser} = fixture();
    const result = await browser.call('list_pages', {});
    assert.equal(result.structuredContent.transport_proof.browser_version_responded, true);
    assert.deepEqual(result.structuredContent.owned_pages, []);
    assert(!JSON.stringify(result).includes('private.invalid'));
    assert(wire.calls.every(call => !call.sessionId));
    assert(!wire.calls.some(call => /attachToTarget|Emulation|Runtime|Network|setAutoAttach/.test(call.method)));
    await browser.close();
});
test('only created target is attached; lifecycle/focus/navigation/AX evidence are actual scoped commands', async () => {
    const {wire, browser} = fixture();
    const id = await opened(browser, member);
    const snapshot = await browser.call('take_snapshot', {pageId: id});
    assert.match(snapshot.content[0].text, /Tooling Console/);
    assert.equal(snapshot.structuredContent.transport_proof.last_ax_node_count, 4);
    assert.match(snapshot.structuredContent.transport_proof.last_ax_sha256, /^[a-f0-9]{64}$/);
    assert(wire.calls.filter(call => call.method === 'Target.attachToTarget').every(call => call.params.targetId === 'created-1'));
    assert(wire.calls.filter(call => /^(Page|Emulation|Accessibility)\./.test(call.method)).every(call => call.sessionId === 'session-created-1'));
    assert.equal(await browser.close(), true); assert.deepEqual(wire.targets.map(item => item.targetId), ['owner']);
});
test('unknown owner IDs and arbitrary CDP, evaluation, file and network methods are denied before dispatch', async () => {
    const {wire, browser} = fixture(); await browser.start();
    for (const name of ['Runtime.evaluate', 'Network.getCookies', 'upload_file', 'setAutoAttach']) {
        await assert.rejects(browser.call(name, {}));
    }
    await assert.rejects(browser.call('take_snapshot', {pageId: 0}));
    assert.throws(() => browser.root('Target.attachToTarget', {targetId: 'owner'}));
    assert.throws(() => browser.scoped({id: 1, session: 'owner'}, 'DOM.focus', {}));
    assert(!wire.calls.some(call => call.method.startsWith('Runtime.') || call.method.startsWith('Network.')));
    await browser.close();
});
test('actual element mapping controls input; stale snapshots, passwords, files and named owner windows refuse before input', async () => {
    for (const protection of ['stale', 'password', 'file', 'download', 'named']) {
        const {wire, browser} = fixture(); const id = await opened(browser);
        const snapshot = await browser.call('take_snapshot', {pageId: id}); const element = uid(snapshot, 'textbox');
        if (protection === 'stale') wire.ax[1].name.value = 'Different field';
        if (['password', 'file'].includes(protection)) wire.attributes.set(2, ['type', protection]);
        if (protection === 'download') wire.attributes.set(2, ['download', '']);
        if (protection === 'named') wire.attributes.set(2, ['target', 'owner-window']);
        await assert.rejects(browser.call('fill', {pageId: id, uid: element, value: 'safe fixture'}));
        assert(!wire.calls.some(call => call.method.startsWith('Input.')));
        await browser.close();
    }
});
test('fill and click issue only fixed input methods on the owned renderer', async () => {
    const {wire, browser} = fixture(); const id = await opened(browser);
    let snapshot = await browser.call('take_snapshot', {pageId: id});
    await browser.call('fill', {pageId: id, uid: uid(snapshot, 'textbox'), value: 'fixture search'});
    assert(wire.calls.some(call => call.method === 'Input.insertText' && call.params.text === 'fixture search'));
    snapshot = await browser.call('take_snapshot', {pageId: id});
    await browser.call('click', {pageId: id, uid: uid(snapshot, 'button')});
    assert.equal(wire.calls.filter(call => call.method === 'Input.dispatchMouseEvent').length, 2);
    await assert.rejects(browser.call('press_key', {pageId: id, key: 'Control+L'}));
    await browser.close();
});
test('snapshot never emits password or OTP values even with innocuous accessible labels', async () => {
    for (const attributes of [['type', 'password'], ['type', 'text', 'autocomplete', 'one-time-code'], ['type', 'text', 'name', 'api_key']]) {
        const {wire, browser} = fixture(); const id = await opened(browser);
        wire.ax[1].value.value = 'PRIVATE_FIELD_VALUE_CANARY'; wire.attributes.set(2, attributes);
        const snapshot = await browser.call('take_snapshot', {pageId: id});
        assert(!JSON.stringify(snapshot).includes('PRIVATE_FIELD_VALUE_CANARY'));
        assert.match(snapshot.content[0].text, /Search tools.*withheld/);
        await assert.rejects(browser.call('fill', {pageId: id, uid: uid(snapshot, 'textbox'), value: 'replacement'}));
        assert(!wire.calls.some(call => call.method.startsWith('Input.'))); await browser.close();
    }
});
test('own opener-chain popups are tracked and closed without touching concurrent unrelated owner tab', async () => {
    const {wire, browser} = fixture(); const id = await opened(browser);
    wire.onClick = () => {
        wire.targets.push({targetId: 'concurrent-owner', type: 'page', url: 'https://private.invalid/other'});
        wire.targets.push({targetId: 'popup-child', type: 'page', url: member, openerId: 'popup'});
        wire.targets.push({targetId: 'popup', type: 'page', url: member, openerId: 'created-1'});
    };
    const snapshot = await browser.call('take_snapshot', {pageId: id});
    await browser.call('click', {pageId: id, uid: uid(snapshot, 'button')});
    const pages = (await browser.call('list_pages', {})).structuredContent.owned_pages;
    assert.equal(pages.length, 3); assert.equal(pages.filter(page => page.source === 'popup').length, 2);
    assert(!wire.calls.some(call => call.method === 'Target.attachToTarget' && call.params.targetId.startsWith('popup')));
    assert.equal(await browser.close(), true);
    assert.deepEqual(wire.targets.map(item => item.targetId).sort(), ['concurrent-owner', 'owner']);
});
test('foreign own popup is never attached or inspected, but is closed by exact opener provenance', async () => {
    const {wire, browser} = fixture(); await opened(browser);
    wire.targets.push({targetId: 'foreign-popup', type: 'page', url: 'https://outside.invalid/', openerId: 'created-1'});
    const pages = (await browser.call('list_pages', {})).structuredContent.owned_pages;
    const popup = pages.find(page => page.source === 'popup'); assert(popup);
    await assert.rejects(browser.call('take_snapshot', {pageId: popup.pageId}));
    assert(!wire.calls.some(call => call.method === 'Target.attachToTarget' && call.params.targetId === 'foreign-popup'));
    assert.equal(await browser.close(), true);
    assert.deepEqual(wire.targets.map(item => item.targetId), ['owner']);
});
test('changed opener on preexisting target is uncertain, never adopts/closes owner target or claims clean cleanup', async () => {
    const {wire, browser} = fixture(); const id = await opened(browser);
    wire.targets[0].openerId = 'created-1';
    const result = await browser.call('list_pages', {});
    assert.equal(result.structuredContent.transport_proof.unknown_target_effect, true);
    assert.equal(result.structuredContent.owned_pages.length, 1);
    await assert.rejects(browser.call('take_snapshot', {pageId: id}));
    assert.equal(await browser.close(), false);
    assert(!wire.calls.some(call => call.method === 'Target.closeTarget' && call.params.targetId === 'owner'));
});
test('last successful compact AX proof survives a later renderer error without raw DOM exposure', async () => {
    const {wire, browser} = fixture(); const id = await opened(browser);
    await browser.call('take_snapshot', {pageId: id}); const digest = browser.proof.last_ax_sha256;
    wire.axError = true;
    await assert.rejects(browser.call('take_snapshot', {pageId: id}));
    assert.equal(browser.proof.last_ax_node_count, 4); assert.equal(browser.proof.last_ax_sha256, digest);
    assert(!JSON.stringify(browser.proof).includes('Tooling Console'));
    await browser.close();
});
test('preflight and read failures are distinct from a lost dispatched effect', async () => {
    const {wire, browser} = fixture(); const id = await opened(browser);
    await browser.call('take_snapshot', {pageId: id});
    await assert.rejects(browser.call('click', {pageId: id, uid: '999_999'}));
    assert.equal(browser.effectState, 'none');
    wire.axError = true;
    await assert.rejects(browser.call('take_snapshot', {pageId: id}));
    assert.equal(browser.effectState, 'none');
    wire.axError = false;
    const snapshot = await browser.call('take_snapshot', {pageId: id});
    const uid = snapshot.content[0].text.match(/uid=(\d+_\d+) button/)[1];
    const send = wire.send.bind(wire);
    wire.send = async (method, ...args) => {
        if (method === 'Input.dispatchMouseEvent') throw new Error('PRIVATE_RESPONSE_LOST');
        return send(method, ...args);
    };
    await assert.rejects(browser.call('click', {pageId: id, uid}));
    assert.equal(browser.effectState, 'unknown');
    await browser.close();
});
test('a numbered staging tab binds to the requested host and rejects another environment', async () => {
    const {wire, browser} = fixture();
    const id = await opened(browser, 'https://stage27.example.test/');
    await browser.call('take_snapshot', {pageId: id});
    const before = wire.calls.filter(call => call.method === 'Page.navigate').length;
    await assert.rejects(browser.call('navigate_page', {pageId: id, url: 'https://stage1.example.test/'}), /url_denied/);
    assert.equal(browser.effectState, 'none');
    assert.equal(wire.calls.filter(call => call.method === 'Page.navigate').length, before);
    wire.targets.find(item => item.targetId === 'created-1').url = 'https://stage2.example.test/';
    await assert.rejects(browser.call('take_snapshot', {pageId: id}), /url_denied/);
    await browser.close();
});
test('private Jenkins API accepts exact typed paths while the model browser cannot select that origin', async () => {
    const contract = JSON.parse(fs.readFileSync(new URL('../apps/teams-assistant/work-browser.contract.json', import.meta.url), 'utf8'));
    for (const vector of contract.jenkins_api_vectors) {
        if (vector.allowed) assert(jenkinsRequest(vector.request));
        else assert.throws(() => jenkinsRequest(vector.request));
    }
    assert.throws(() => urlKind('https://ci.example.test/'));
    const {wire, browser} = fixture();
    wire.onEvaluate = params => {
        assert(params.expression.includes('fixedJenkinsFetch'));
        assert(params.awaitPromise && params.returnByValue);
        return {result: {value: {status: 200, effect_state: 'none', body_base64: Buffer.from('{}').toString('base64')}}};
    };
    const result = await browser.jenkinsAPI(contract.jenkins_api_vectors[0].request);
    assert.equal(result.structuredContent.jenkins_response.status, 200);
    assert.equal(browser.proof.runtime_or_network_calls, 1);
    assert(wire.calls.every(call => call.sessionId !== 'owner'));
    await browser.close(); assert.deepEqual(wire.targets.map(item => item.targetId), ['owner']);
});
test('fixed Jenkins fetch keeps crumb in the browser, refuses redirects and preserves an unknown POST', async () => {
    const sent = [], crumb = 'PRIVATE_BROWSER_CRUMB_CANARY'; let losePost = false;
    const context = vm.createContext({location: {origin: 'https://ci.example.test'},
        URL, TextDecoder, Uint8Array, AbortController, setTimeout, clearTimeout, btoa,
        fetch: async (url, options) => {
            assert.equal(options.redirect, 'error'); assert.equal(options.credentials, 'include'); sent.push({url, options});
            if (url.endsWith('/crumbIssuer/api/json')) return new Response(JSON.stringify({crumbRequestField: 'Jenkins-Crumb', crumb}), {headers: {'Content-Type': 'application/json'}});
            assert.equal(options.headers['Jenkins-Crumb'], crumb);
            if (losePost) throw new Error('PRIVATE_NETWORK_ERROR');
            return new Response('', {status: 201, headers: {Location: '/queue/item/42/'}});
        }});
    const run = request => vm.runInContext('(' + fixedJenkinsFetch.toString() + ')(' + JSON.stringify(request) + ',' + JSON.stringify(JENKINS) + ')', context);
    const prepare = await run({method: 'PREPARE', path: '/crumbIssuer/api/json'});
    assert.equal(prepare.status, 204); assert(!JSON.stringify(prepare).includes(crumb));
    const result = await run({method: 'POST', path: '/job/web-api/build', body: ''});
    assert.equal(result.status, 201); assert.equal(result.location, 'https://ci.example.test/queue/item/42/');
    assert(!JSON.stringify(result).includes(crumb)); assert(!Object.hasOwn(context, '__utopia_private_jenkins_crumb'));
    await run({method: 'PREPARE', path: '/crumbIssuer/api/json'}); losePost = true;
    const unknown = await run({method: 'POST', path: '/job/web-api/build', body: ''});
    assert.equal(unknown.effect_state, 'unknown'); assert(!JSON.stringify(unknown).includes('PRIVATE_NETWORK_ERROR'));
});
test('fixed Jenkins annotation handles browser Fetch opaque redirects without following them and requires exact readback', async () => {
    const requests = [], crumb = 'PRIVATE_ANNOTATION_CRUMB'; let description = 'Existing build notes';
    const path = '/job/staging/job/app/7/submitDescription';
    // A browser manual redirect is filtered to status 0, no headers/body. Error
    // mode rejects instead; constructing a raw 302 Response is not equivalent.
    const context = vm.createContext({location: {origin: 'https://ci.example.test'},
        URL, TextDecoder, Uint8Array, AbortController, setTimeout, clearTimeout, btoa,
        fetch: async (url, options) => {
            requests.push({url, method: options.method});
            if (url.endsWith('/crumbIssuer/api/json')) return new Response(JSON.stringify({crumbRequestField: 'Jenkins-Crumb', crumb}), {headers: {'Content-Type': 'application/json'}});
            if (options.method === 'GET') {
                assert.equal(options.redirect, 'error');
                return new Response(JSON.stringify({description}), {headers: {'Content-Type': 'application/json'}});
            }
            assert.equal(url, 'https://ci.example.test' + path);
            assert.equal(options.headers['Jenkins-Crumb'], crumb);
            description = new URLSearchParams(options.body).get('description');
            if (options.redirect === 'error') throw new TypeError('Fetch redirect rejected after server saved the description');
            assert.equal(options.redirect, 'manual');
            return {type: 'opaqueredirect', status: 0, body: null,
                get headers() { throw new Error('Opaque redirect headers are not observable'); }};
        }});
    const run = request => vm.runInContext('(' + fixedJenkinsFetch.toString() + ')(' + JSON.stringify(request) + ',' + JSON.stringify(JENKINS) + ')', context);
    const buildPath = '/job/staging/job/app/7/api/json?tree=number,url,building,result,duration,description,actions[causes[shortDescription,note]]';
    await run(jenkinsRequest({method: 'GET', path: buildPath}));
    assert.equal(requests.length, 1); assert.equal(requests[0].method, 'GET');
    assert(!Object.hasOwn(context, '__utopia_private_jenkins_crumb'));
    await run({method: 'PREPARE', path: '/crumbIssuer/api/json'});
    const result = await run(jenkinsRequest({method: 'POST', path, body: 'description=Requested+by+Test+User'}));
    assert.equal(result.status, 0); assert.equal(result.effect_state, 'unknown');
    assert.equal(result.annotation_readback_required, true);
    assert(!Object.hasOwn(result, 'location')); // No guessed redirect destination or synthetic success.
    const readback = await run(jenkinsRequest({method: 'GET', path: buildPath}));
    assert.equal(JSON.parse(atob(readback.body_base64)).description, 'Requested by Test User');
    assert.equal(requests.filter(item => item.method === 'POST').length, 1);
    assert.equal(requests.at(-1).url, 'https://ci.example.test' + buildPath);
    assert(!JSON.stringify(result).includes(crumb));
    assert(!Object.hasOwn(context, '__utopia_private_jenkins_crumb'));
    assert.throws(() => jenkinsRequest({method: 'POST', path, body: 'description=ok&token=override'}));
});

test('actual Fetch rejects redirect error after the write while manual mode never follows the redirect target', async t => {
    const calls = []; let description = '';
    const build = '/job/staging/job/app/7/';
    const query = 'api/json?tree=number,url,building,result,duration,description,actions[causes[shortDescription,note]]';
    const server = createServer(async (request, response) => {
        calls.push([request.method, request.url]);
        if (request.url === '/redirect-probe') {
            response.writeHead(302, {Location: '/forbidden-target'}); response.end(); return;
        }
        if (request.url === '/crumbIssuer/api/json') {
            response.writeHead(200, {'Content-Type': 'application/json'});
            response.end(JSON.stringify({crumbRequestField: 'Jenkins-Crumb', crumb: 'SYNTHETIC_PRIVATE_CRUMB'})); return;
        }
        if (request.method === 'POST' && request.url === build + 'submitDescription') {
            let body = ''; for await (const chunk of request) body += chunk;
            description = new URLSearchParams(body).get('description');
            response.writeHead(302, {Location: '/forbidden-target'}); response.end(); return;
        }
        response.writeHead(200, {'Content-Type': 'application/json'}); response.end(JSON.stringify({description}));
    });
    await new Promise(resolve => server.listen(0, '127.0.0.1', resolve));
    t.after(async () => { server.closeAllConnections(); await new Promise(resolve => server.close(resolve)); });
    const local = 'http://127.0.0.1:' + server.address().port;
    await assert.rejects(fetch(local + '/redirect-probe', {redirect: 'error'}), TypeError);
    const context = vm.createContext({location: {origin: 'https://ci.example.test'},
        URL, TextDecoder, Uint8Array, AbortController, setTimeout, clearTimeout, btoa,
        fetch: async (url, options) => {
            const target = new URL(url); assert.equal(target.origin, 'https://ci.example.test');
            const response = await fetch(local + target.pathname + target.search, options);
            // Node exposes a raw manual-redirect response. Browser Fetch filters
            // that same response to opaqueredirect per the Fetch Standard.
            if (options.redirect === 'manual' && [301, 302, 303, 307, 308].includes(response.status))
                return {type: 'opaqueredirect', status: 0, body: null};
            return response;
        }});
    const run = request => vm.runInContext('(' + fixedJenkinsFetch.toString() + ')(' + JSON.stringify(request) + ',' + JSON.stringify(JENKINS) + ')', context);
    await run({method: 'PREPARE', path: '/crumbIssuer/api/json'});
    const result = await run(jenkinsRequest({method: 'POST', path: build + 'submitDescription', body: 'description=Requested+by+Original+User'}));
    assert.equal(result.annotation_readback_required, true); assert.equal(result.effect_state, 'unknown');
    const readback = await run(jenkinsRequest({method: 'GET', path: build + query}));
    assert.equal(JSON.parse(atob(readback.body_base64)).description, 'Requested by Original User');
    assert.equal(calls.filter(([method]) => method === 'POST').length, 1);
    assert(calls.every(([, path]) => path !== '/forbidden-target'));
    assert.equal(calls.at(-1)[1], build + query);
});

test('private AWS device approval binds issued code and owner without exposing DOM or touching owner tabs', async () => {
    const request = {verification_url: 'https://device.sso.us-west-2.amazonaws.com/?user_code=ABCD-EFGH',
        user_code: 'ABCD-EFGH', owner_email: 'owner@example.invalid', start_url: 'https://example.awsapps.com/start', region: 'us-west-2', account_id: '123456789012'};
    assert(awsDeviceRequest(request));
    for (const changes of [{user_code: 'ZZZZ-ZZZZ'}, {verification_url: 'https://outside.invalid/'}, {account_id: 'unknown'}])
        assert.throws(() => awsDeviceRequest({...request, ...changes}));
    const {wire, browser} = fixture();
    wire.ax = [{name: {value: 'owner@example.invalid ABCD-EFGH botocore-client-fixture'}},
        {role: {value: 'button'}, name: {value: 'Confirm and continue'}, backendDOMNodeId: 3}];
    wire.onClick = () => { wire.ax = [{name: {value: 'You can close this window'}}]; };
    const result = await browser.awsDeviceApproval(request);
    assert.equal(result.structuredContent.aws_device.status, 'approved');
    assert.equal(result.structuredContent.aws_device.cleanup_confirmed, true);
    assert(!JSON.stringify(result).includes(request.owner_email)); assert(!JSON.stringify(result).includes(request.user_code));
    assert.deepEqual(wire.targets.map(item => item.targetId), ['owner']);
    const denied = fixture(); denied.wire.ax = [{name: {value: 'Password and MFA required'}}];
    const refused = await denied.browser.awsDeviceApproval(request);
    assert.equal(refused.structuredContent.aws_device.status, 'blocked');
    assert(!denied.wire.calls.some(call => call.method.startsWith('Input.')));
    const entry = fixture(); let stage = 0;
    entry.wire.ax = [{name: {value: 'Device authorization'}},
        {role: {value: 'textbox'}, name: {value: 'User code'}, value: {value: ''}, backendDOMNodeId: 2},
        {role: {value: 'button'}, name: {value: 'Next'}, backendDOMNodeId: 3}];
    entry.wire.onClick = () => {
        entry.wire.ax = stage++ === 0 ? [{name: {value: 'owner@example.invalid ABCD-EFGH botocore-client-fixture'}},
            {role: {value: 'button'}, name: {value: 'Confirm and continue'}, backendDOMNodeId: 3}]
            : [{name: {value: 'You can close this window'}}];
    };
    const entered = await entry.browser.awsDeviceApproval({...request, verification_url: 'https://device.sso.us-west-2.amazonaws.com/'});
    assert.equal(entered.structuredContent.aws_device.status, 'approved');
    assert.equal(entry.wire.calls.filter(call => call.method === 'Input.insertText').length, 1);
    assert(!JSON.stringify(entered).includes(request.user_code));
    const prefilled = fixture(); let prefilledStage = 0;
    prefilled.wire.ax = [{name: {value: 'Device authorization'}},
        {role: {value: 'textbox'}, name: {value: 'Device code'}, value: {value: request.user_code}, backendDOMNodeId: 2},
        {role: {value: 'button'}, name: {value: 'Next'}, backendDOMNodeId: 3}];
    prefilled.wire.onClick = () => { prefilled.wire.ax = prefilledStage++ === 0
        ? [{name: {value: 'owner@example.invalid ABCD-EFGH botocore-client-fixture'}},
            {role: {value: 'button'}, name: {value: 'Allow access'}, backendDOMNodeId: 3}]
        : [{name: {value: 'You can close this window'}}]; };
    assert.equal((await prefilled.browser.awsDeviceApproval(request)).structuredContent.aws_device.status, 'approved');
    assert(!prefilled.wire.calls.some(call => call.method === 'Input.insertText'));
    const wrong = fixture();
    wrong.wire.ax = [{name: {value: 'owner@example.invalid.evil ABCD-EFGH botocore-client-fixture'}},
        {role: {value: 'button'}, name: {value: 'Allow access'}, backendDOMNodeId: 3}];
    assert.equal((await wrong.browser.awsDeviceApproval(request)).structuredContent.aws_device.status, 'unsupported');
    assert(!wrong.wire.calls.some(call => call.method.startsWith('Input.')));
    const uncertain = fixture();
    uncertain.wire.ax = [{name: {value: 'owner@example.invalid ABCD-EFGH botocore-client-fixture'}},
        {role: {value: 'button'}, name: {value: 'Allow access'}, backendDOMNodeId: 3}];
    const send = uncertain.wire.send.bind(uncertain.wire);
    uncertain.wire.send = async (method, ...args) => {
        if (method === 'Input.dispatchMouseEvent') throw new Error('PRIVATE_APPROVAL_RESPONSE_LOST');
        return send(method, ...args);
    };
    await assert.rejects(uncertain.browser.awsDeviceApproval(request));
    assert.equal(uncertain.browser.effectState, 'unknown');
    assert.deepEqual(uncertain.wire.targets.map(item => item.targetId), ['owner']);
    await browser.close(); await denied.browser.close();
    await entry.browser.close();
    await wrong.browser.close(); await uncertain.browser.close();
    await prefilled.browser.close();
});
test('stdio exposes fixed tools only, sanitized errors and explicit own-target shutdown', async () => {
    const {wire, browser} = fixture(); const messages = [
        {jsonrpc: '2.0', id: 1, method: 'initialize', params: {}},
        {jsonrpc: '2.0', id: 2, method: 'tools/list', params: {}},
        {jsonrpc: '2.0', id: 3, method: 'tools/call', params: {name: 'Runtime.evaluate', arguments: {code: 'PRIVATE_INPUT_CANARY'}}},
        {jsonrpc: '2.0', id: 4, method: 'shutdown', params: {}}];
    const chunks = [], output = new Writable({write(chunk, _encoding, callback) { chunks.push(chunk.toString()); callback(); }});
    await serve(browser, Readable.from(messages.map(value => JSON.stringify(value) + '\n')), output);
    const raw = chunks.join(''); const replies = raw.trim().split('\n').map(JSON.parse);
    assert.equal(replies[2].result.isError, true); assert.equal(replies[3].result.cleanup_confirmed, true);
    assert(!raw.includes('PRIVATE_INPUT_CANARY')); assert.equal(wire.calls.length, 0);
    assert(!replies[1].result.tools.some(tool => tool.name.includes('evaluate') || tool.name.includes('cookie')));
});
test('wire method whitelist and request deadlines reject unknown commands and late replies cannot complete a newer call', async () => {
    class Socket extends EventTarget { send(value) { this.last = JSON.parse(value); } close() { this.dispatchEvent(new Event('close')); } }
    const socket = new Socket(), wire = new CDPWire(socket);
    assert.throws(() => wire.send('Runtime.evaluate', {}, 'owner-session'));
    await assert.rejects(wire.send('Browser.getVersion', {}, null, 5), /deadline/);
    const pending = wire.send('Browser.getVersion');
    socket.dispatchEvent(new MessageEvent('message', {data: JSON.stringify({id: 1, result: {late: true}})}));
    socket.dispatchEvent(new MessageEvent('message', {data: JSON.stringify({id: 2, result: {current: true}})}));
    assert.deepEqual(await pending, {current: true}); wire.close();
});

test('the organization scope is exact: escaped template, whole hosts, and nothing admitted without one', () => {
    try {
        configureScope({console_hosts: [], staging_host_template: '', auth_host: '', jenkins_origin: ''});
        for (const url of ['https://console.example.test/', 'https://stage1.example.test/'])
            assert.throws(() => urlKind(url), /url_denied/);
        assert.throws(() => urlKind('https://api.example.test/oauth2/authorize', false, true), /url_denied/);
        assert.throws(() => jenkinsRequest({method: 'GET', path: '/crumbIssuer/api/json'}), /jenkins_request_denied/);
        configureScope(SCOPE);
        assert.equal(urlKind('https://stage27.example.test/'), 'work');
        for (const url of ['https://stage1xexample.test/', 'https://stage1.example.test.evil.test/', 'https://xstage1.example.test/',
                           'https://stage0.example.test/', 'https://stage.example.test/', 'https://console.example.test.evil.test/'])
            assert.throws(() => urlKind(url), /url_denied/, url);
        for (const bad of [{...SCOPE, console_hosts: ['*.example.test']}, {...SCOPE, staging_host_template: 'stage.example.test'},
                           {...SCOPE, staging_host_template: 'example.test.{n}'}, {...SCOPE, auth_host: 'API.example.test'},
                           {...SCOPE, jenkins_origin: 'http://ci.example.test'}, {...SCOPE, jenkins_origin: 'https://ci.example.test/jenkins'},
                           {...SCOPE, extra: true}, {console_hosts: []}])
            assert.throws(() => configureScope(bad), /invalid_scope|invalid_argument/, JSON.stringify(bad));
        assert.equal(urlKind('https://console.example.test/'), 'work');   // A rejected scope leaves the last valid one in place.
    } finally { configureScope(SCOPE); }
});
