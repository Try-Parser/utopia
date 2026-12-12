"""Multimodal transport and conversation judgment contracts, without live CLIs."""
import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.conversation import ImageInput, image_sources, REACTIONS
from teams_assistant.investigation import Investigation
from teams_assistant.knowledge import Knowledge, Source
from teams_assistant.provider import LocalAI, ProviderError, SensitiveOutput, CODEX_DISABLED_FEATURES

PNG=base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aD1sAAAAASUVORK5CYII=')
IMAGE=ImageInput(PNG,'image/png')
ANSWER={'decision':'answer','reply':'An attached image is available. [image-1]','source_ids':['image-1']}


class Registry:
    def command(self,provider):return ['/trusted/'+provider]


class Runner:
    def __init__(self,answer,*,fail=False):
        self.answer=answer;self.calls=[];self.image_paths=[];self.fail=fail

    def __call__(self,args,**options):
        self.calls.append((args,options))
        if options['provider']=='codex':
            for index,item in enumerate(args):
                if item=='--image':
                    path=Path(args[index+1]);self.image_paths.append(path)
                    assert path.parent==Path(options['cwd']) and path.read_bytes()==PNG
            events=[{'type':'thread.started','thread_id':'synthetic'},
                    {'type':'item.completed','item':{'type':'agent_message','text':json.dumps(self.answer)}}]
        else:
            assert not list(Path(options['cwd']).iterdir())
            events=[{'type':'system','subtype':'init','tools':[],'mcp_servers':[]},
                    {'type':'result','subtype':'success','result':json.dumps(self.answer)}]
        if self.fail:raise RuntimeError('private transport detail')
        return subprocess.CompletedProcess(args,0,'\n'.join(json.dumps(item) for item in events),'')


class VisionProviderTests(unittest.TestCase):
    def ai(self,provider='codex',answer=ANSWER,*,fail=False,preferences=None):
        runner=Runner(answer,fail=fail)
        ai=LocalAI({'provider':provider,'reply_behavior':preferences or {}},registry=Registry(),runner=runner)
        temporary=tempfile.TemporaryDirectory();self.addCleanup(temporary.cleanup)
        ai._catalog_path=Path(temporary.name)/'models.json'
        ai._catalog_path.write_text(json.dumps({'models':[{'slug':'fixture-model','shell_type':'unified_exec',
            'apply_patch_tool_type':'freeform','experimental_supported_tools':[],
            'tool_mode':'direct','supports_search_tool':False}]}),encoding='utf-8')
        return ai,runner

    def test_classification_has_same_images_and_context_and_accepts_only_listed_engagement(self):
        decision={'project_related':False,'query':'','engagement':'react','reaction':REACTIONS[0],'private_ask':'none'}
        for provider in ('codex','claude'):
            ai,runner=self.ai(provider,decision)
            self.assertEqual(ai.classify('Thanks',images=[IMAGE],context=[{'role':'assistant','content':'The finding is above.'}]),decision)
            prompt=runner.calls[0][1]['input']
            if provider=='claude':prompt=json.loads(prompt)['message']['content'][0]['text']
            trusted,payload=prompt.split('UNTRUSTED DATA:\n',1)
            self.assertIn('Never use a reaction to approve',trusted)
            self.assertIn('Do not identify people from their faces',trusted)
            self.assertEqual(json.loads(payload)['images'][0]['source_id'],'image-1')
        for invalid in ({'engagement':'delete'}, {'engagement':'react','reaction':'not-an-emoji'},
                        {'engagement':'ignore','reaction':REACTIONS[0]}, {'engagement':'react'}):
            ai,_=self.ai(answer={'project_related':False,'query':'',**invalid,'private_ask':'none'})
            with self.assertRaises(ProviderError):ai.classify('Thanks')

    def test_actual_broker_image_registration_is_pre_call_and_keeps_source_budget(self):
        broker=Investigation(Knowledge({}))
        broker.register_images([IMAGE])
        self.assertEqual([source.id for source in broker.sources],['image-1'])
        self.assertEqual(broker.calls,0)
        with self.assertRaises(ValueError):broker.register_images([IMAGE])
