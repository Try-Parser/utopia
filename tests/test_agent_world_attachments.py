"""File boundary, native transports, privacy, retries and cleanup; offline only."""
import base64
import json
import http.client
import hashlib
from pathlib import Path
import sys
import threading
import time
import unittest
from unittest.mock import patch
import struct
import zlib
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import test_agent_world_live as live_tests
live, world = live_tests.live, live_tests.world

PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l1sAAAAASUVORK5CYII='


class AttachmentTests(unittest.TestCase):
    setUp = live_tests.LiveTests.setUp
    tearDown = live_tests.LiveTests.tearDown
    manager = live_tests.LiveTests.manager
    request = live_tests.LiveTests.request
    wait = live_tests.LiveTests.wait
    def files(self):
        return [{'name': 'screen.png', 'type': 'image/png', 'data': PNG},
                {'name': 'notes.txt', 'type': 'text/plain', 'data': base64.b64encode(b'PRIVATE_ATTACHMENT_MARKER').decode()}]

    def test_contract_and_bounds(self):
        raw = (Path(__file__).resolve().parents[1] / 'apps/agent-world/attachments.contract.json').read_text(encoding='utf-8').replace('\r\n', '\n')
        self.assertEqual(hashlib.sha256(raw.encode()).hexdigest(), 'eef4b4972a12e6d053c06705636ace7d894cc65540c0268c2c252e3385bfea03')
        contract = json.loads(raw)
        self.assertEqual(contract['limits'], dict(files=live.attachments.MAX_FILES, totalBytes=live.attachments.MAX_TOTAL,
                                                 imageBytes=live.attachments.MAX_IMAGE, textBytes=live.attachments.MAX_TEXT, bodyBytes=live.attachments.MAX_BODY))
        for vector in contract['vectors']:
            with self.subTest(vector=vector['name'], accepted=vector['accepted']):
                item = {k: v for k, v in vector.items() if k != 'accepted'}
                if vector['accepted']:
                    self.assertEqual(live.attachments.validate([item])[1][0]['name'], vector['name'])
                else:
                    with self.assertRaises(ValueError): live.attachments.validate([item])
        for value in (None, {}, self.files()*3, [{'name': 'x.txt', 'type': 'text/plain', 'data': base64.b64encode(b'x'*65537).decode()}],
                      [{'name': 'x.png', 'type': 'image/png', 'data': base64.b64encode(b'x'*1048577).decode()}]):
            with self.subTest(kind=type(value).__name__), self.assertRaises(live.LiveError):
                live.validate_request(self.request(attachments=value), False)
        huge = bytearray(base64.b64decode(PNG));huge[16:24] = (8192).to_bytes(4,'big')*2
        with self.assertRaises(ValueError): live.attachments.validate([{'name':'huge.png','type':'image/png','data':base64.b64encode(huge).decode()}])

    def test_native_inputs_private_history_exact_retry_and_cleanup(self):
        fixtures = Path(__file__).parent/'fixtures'
        for provider in ('codex', 'claude'):
            with self.subTest(provider=provider):
                manager = live.LiveQueue(self.workspace, self.root/provider, provider_commands={provider:[sys.executable,str(fixtures/f'fake_{provider}.py')]}, discover_providers=False)
                self.managers.append(manager)
                request=self.request(title='ATTACHMENT_CHECK',provider=provider,attachments=self.files())
                job=manager.submit(request)
                self.assertEqual(self.wait(manager,job['id'])['status'],'completed')
                deadline=time.monotonic()+3
                while manager.attachment_payloads and time.monotonic()<deadline: time.sleep(.01)
                self.assertFalse(manager.attachment_payloads)
                self.assertFalse(list(manager.data_dir.glob('images-*')))
                for output in (json.dumps(manager.view()), manager.history.read_text()):
                    self.assertNotIn('PRIVATE_ATTACHMENT_MARKER',output)
                    self.assertNotIn(PNG,output)
                    self.assertNotIn('"data"',output)
                self.assertTrue(manager.view()['attachmentSupport'])
                self.assertNotIn('attachmentDigest',manager.view()['jobs'][0])
                self.assertEqual(manager.submit(request)['id'],job['id'])
                manager.close()
                restored=live.LiveQueue(self.workspace,self.root/provider,provider_commands={provider:[sys.executable,str(fixtures/f'fake_{provider}.py')]},discover_providers=False)
                self.managers.append(restored)
                self.assertEqual(restored.submit(request)['id'],job['id'])
                for changed in ([], self.files()[::-1], [{**self.files()[1],'name':'renamed.txt'}]):
                    with self.assertRaises(live.LiveError) as error: restored.submit({**request,'attachments':changed})
                    self.assertEqual(error.exception.status,409)

    def test_cancel_and_failure_discard_files(self):
        manager=self.manager(timeout=.4)
        job=manager.submit(self.request('HANG',attachments=self.files()))
        queued=manager.submit(self.request('Queued','b',attachments=self.files()))
        manager.cancel(queued['id'])
        self.assertNotIn(queued['id'],manager.attachment_payloads)
        self.assertEqual(self.wait(manager,job['id'])['status'],'timed-out')
        manager.timeout=3
        failed=manager.submit(self.request('FAIL','c',attachments=self.files()))
        self.assertEqual(self.wait(manager,failed['id'])['status'],'failed')
        manager.close()
        self.assertFalse(manager.attachment_payloads)
        self.assertFalse(list(manager.data_dir.glob('images-*')))

    def test_storage_fallback_only_codex_images_require_temporary_files(self):
        fixtures=Path(__file__).parent/'fixtures'
        for provider in ('codex','claude'):
            manager=live.LiveQueue(self.workspace,self.root/provider,provider_commands={provider:[sys.executable,str(fixtures/f'fake_{provider}.py')]},discover_providers=False)
            self.managers.append(manager)
            with patch.object(live.tempfile,'TemporaryDirectory',side_effect=OSError('No space')), patch.object(live,'atomic_write',side_effect=OSError('No space')):
                for key,files in (('a',[]),('b',[self.files()[1]]),('c',[self.files()[0]])):
                    job=manager.submit(self.request(key=key,provider=provider,attachments=files))
                    expected='failed' if provider=='codex' and key=='c' else 'completed'
                    self.assertEqual(self.wait(manager,job['id'])['status'],expected)
            manager.close()
            self.assertFalse(manager.attachment_payloads)

    def test_jpeg_native_delivery_and_malformed_rejection(self):
        contract=json.loads((Path(__file__).resolve().parents[1]/'apps/agent-world/attachments.contract.json').read_text())
        jpeg=next({k:v for k,v in item.items() if k!='accepted'} for item in contract['vectors'] if item['name']=='sample.jpg')
        fixtures=Path(__file__).parent/'fixtures'
        for provider in ('codex','claude'):
            manager=live.LiveQueue(self.workspace,self.root/provider,provider_commands={provider:[sys.executable,str(fixtures/f'fake_{provider}.py')]},discover_providers=False)
            self.managers.append(manager)
            job=manager.submit(self.request('JPEG_CHECK',provider=provider,attachments=[jpeg]))
            self.assertEqual(self.wait(manager,job['id'])['status'],'completed')
        for raw in (b'not jpeg', b'\xff\xd8\xff\xc0\x00\x08', b'\xff\xd8\xff\xc0\x00\x01\xff\xd9', b'\xff\xd8\xff\xff\xd9'):
            with self.subTest(raw=raw),self.assertRaises(ValueError):
                live.attachments.validate([{**jpeg,'data':base64.b64encode(raw).decode()}])

    def test_aggregate_exact_limit_and_over_limit_with_valid_individual_images(self):
        def chunk(kind,data):
            return struct.pack('>I',len(data))+kind+data+struct.pack('>I',zlib.crc32(kind+data)&0xffffffff)
        def image(size,name):
            header=b'\x89PNG\r\n\x1a\n'+chunk(b'IHDR',struct.pack('>IIBBBBB',1,1,8,2,0,0,0))+chunk(b'IDAT',zlib.compress(b'\x00\x00\x00\x00'))
            end=chunk(b'IEND',b'')
            padding=b'Comment\x00'+b'x'*(size-len(header)-len(end)-12-8)
            raw=header+chunk(b'tEXt',padding)+end
            self.assertEqual(len(raw),size)
            return {'name':name,'type':'image/png','data':base64.b64encode(raw).decode()}
        exact=[image(1048576,'a.png'),image(1048576,'b.png')]
        self.assertEqual(sum(item['size'] for item in live.attachments.validate(exact)[1]),2097152)
        extra=image(128,'c.png')
        self.assertEqual(live.attachments.validate([extra])[1][0]['size'],128)
        with self.assertRaisesRegex(ValueError,'total at most 2 MiB'): live.attachments.validate([*exact,extra])

    def test_http_bounded_payload_and_origin_guards(self):
        manager=self.manager();server=world.make_server(self.root,port=0,live_queue=manager)
        thread=threading.Thread(target=server.serve_forever,daemon=True);thread.start()
        base=f'http://127.0.0.1:{server.server_address[1]}'
        headers={'Origin':base,'Content-Type':'application/json','X-Agent-World-Token':manager.token}
        files=[{'name':'sample.txt','type':'text/plain','data':base64.b64encode(b'x'*64000).decode()}]
        body=json.dumps(self.request(attachments=files)).encode()
        try:
            with urlopen(Request(base+'/api/live/missions',data=body,headers=headers)) as response: self.assertEqual(response.status,200)
            for path,data,changed,code in (('/api/live/missions',body,{'Origin':'https://evil.example'},403),
                                          ('/api/live/missions/'+'a'*32+'/cancel',b'x'*12001,{},413)):
                with self.assertRaises(HTTPError) as error: urlopen(Request(base+path,data=data,headers={**headers,**changed}))
                self.assertEqual(error.exception.code,code)
            connection=http.client.HTTPConnection('127.0.0.1',server.server_address[1])
            connection.putrequest('POST','/api/live/missions')
            for key,value in {**headers,'Content-Length':str(live.attachments.MAX_BODY+1)}.items(): connection.putheader(key,value)
            connection.endheaders()
            self.assertEqual(connection.getresponse().status,413)
            connection.close()
        finally:
            server.shutdown();server.server_close();thread.join()


if __name__ == '__main__': unittest.main()
