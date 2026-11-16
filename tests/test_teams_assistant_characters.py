"""Bundled multi-character selection, source rectangles and cosmetic-only saves."""
import hashlib
import json
import math
from pathlib import Path
import struct
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT/'scripts'))
sys.path.insert(0,str(ROOT/'tests'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.characters import CHARACTERS, POSES, character_code, load_pose, pose_source, validate_region
from teams_assistant.desktop import Companion, DesktopController, companion_style, load_character_images
from teams_assistant.onboarding import validated_setup
from teams_assistant.state import InstanceLock
from test_teams_assistant_desktop import config


class FakePhoto:
    def __init__(self, owner, file=None):
        self.owner=owner;self.tk=owner;self.size=(0,0)
        self.identity='image-'+str(len(owner.images));owner.images[self.identity]=self
        if file is not None:
            owner.loads.append(file)
            self.size=struct.unpack('>II',Path(file).read_bytes()[16:24])
    def __str__(self):return self.identity
    def width(self):return self.size[0]
    def height(self):return self.size[1]
    def subsample(self, factor):
        result=FakePhoto(self.owner)
        result.size=tuple(math.ceil(value/factor) for value in self.size)
        return result


class FakeTk:
    TclError=RuntimeError
    def __init__(self):self.images={};self.loads=[];self.copies=[]
    def PhotoImage(self, **values):return FakePhoto(self,**values)
    def call(self,target,operation,source,*args):
        assert operation=='copy'
        self.copies.append(args)
        x,y,right,bottom=args[1:5];step=args[-1]
        self.images[target].size=(math.ceil((right-x)/step),math.ceil((bottom-y)/step))


class CharacterTests(unittest.TestCase):
    def test_versioned_catalog_vectors_and_both_legacy_codes(self):
        path=ROOT/'apps/teams-assistant/characters.contract.json'
        raw=path.read_bytes()
        self.assertEqual(hashlib.sha256(raw).hexdigest(),'fd275bde18f0a12047f53cc9f974461b77905a2477194e5fcd9446067fdc7e93')
        contract=json.loads(raw)
        self.assertEqual(set(CHARACTERS),{item['id'] for item in contract['characters']})
        self.assertEqual(list(POSES),contract['poses'])
        for vector in contract['vectors']:
            self.assertEqual(companion_style(vector['config']),vector['selected'])
            if vector.get('save_allowed') is False:
                with self.assertRaises(ValueError):character_code(vector['config']['companion_style'],strict=True)

    def test_bundled_new_characters_have_three_distinct_bounded_pose_regions(self):
        contract=json.loads((ROOT/'apps/teams-assistant/characters.contract.json').read_text(encoding='utf-8'))
        for code in ('nova','mochi'):
            regions=[]
            for pose in POSES:
                path,region,size=pose_source(code,pose)
                self.assertEqual(size,(1536,1024))
                self.assertTrue(path.is_file());regions.append(region)
            expected=next(item for item in contract['characters'] if item['id']==code).get('source_regions',
                [[0,0,512,1024],[512,0,512,1024],[1024,0,512,1024]])
            self.assertEqual(regions,[tuple(region) for region in expected])
        for code in ('3d','classic'):
            self.assertIsNone(pose_source(code,'idle')[1])

    def test_sheet_is_decoded_once_and_each_pose_is_cropped_before_scaling(self):
        tk=FakeTk();originals={}
        assets=[]
        for pose,width in zip(POSES,(103,105,101)):
            image,asset=load_pose(tk,'nova',pose,238,originals=originals)
            self.assertEqual((image.width(),image.height()),(width,205))
            assets.append(asset)
        self.assertEqual(len(tk.loads),1)
        self.assertEqual([asset[3] for asset in assets],[(0,0,512,1024),(512,0,523,1024),(1035,0,501,1024)])
        self.assertEqual(len(tk.copies),3)

    def test_bad_crop_dimensions_and_unknown_paths_are_rejected(self):
        for region in ((-1,0,10,10),(0,0,11,10),(0,0,10,11),(0,0,0,10),
                       (False,0,10,10),(0,0,10),'outside'):
            with self.subTest(region=region),self.assertRaises(ValueError):validate_region(region,10,10)
        for code in ('../outside.png','https://example.com/avatar.png',None,[]):
            with self.subTest(code=code),self.assertRaises(ValueError):character_code(code,strict=True)

    def test_missing_new_sheet_retains_a_visible_classic_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory)
            # Only the PNG header is needed by the synthetic image decoder.
            (root/'chibi.png').write_bytes(b'\x89PNG\r\n\x1a\n'+b'\0\0\0\rIHDR'+struct.pack('>II',120,180))
            with patch('teams_assistant.characters.ASSETS',root), \
                    patch('teams_assistant.desktop.clean_character_photo',side_effect=lambda image:image), \
                    patch('teams_assistant.desktop.photo_visible_bounds',return_value=(0,0,120,180)):
                images,assets,bounds=load_character_images(FakeTk(),'nova',1)
            self.assertIn('idle',images)
            self.assertEqual(assets['idle'][0].name,'chibi.png')

    def test_live_cosmetic_save_preserves_settings_and_never_touches_worker_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/'config.json';before=config()
            before['reply_behavior']={'length':'detailed','instructions':'Keep all current instructions.'}
            path.write_text(json.dumps(before),encoding='utf-8')
            controller=DesktopController(path,popen=Mock(side_effect=AssertionError('no new process')))
            with InstanceLock(path.parent/'worker.lock'):
                saved=controller.save_character('nova')
            self.assertEqual(saved,{**before,'companion_style':'nova'})
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')),saved)
            controller.popen.assert_not_called()
            contents=path.read_bytes()
            with self.assertRaises(ValueError):controller.save_character('../outside.png')
            self.assertEqual(path.read_bytes(),contents)

    def test_setup_accepts_each_new_character_and_preserves_connector_settings(self):
        with tempfile.TemporaryDirectory() as directory:
            values={**config(),'display_name':'Example Engineer','folders':[directory]}
            for code in ('nova','mochi','3d','classic'):
                saved=validated_setup({'datadog':{'preserve':True}}, {**values,'companion_style':code})
                self.assertEqual(saved['companion_style'],code)
                self.assertEqual(saved['datadog'],{'preserve':True})

    def test_live_switch_closes_previous_native_renderer_and_replaces_only_active_poses(self):
        companion=Companion.__new__(Companion)
        companion.companion_style='3d';companion.tk=FakeTk();companion.scale=1;companion.current_pose='relax'
        companion.character_item='sprite';companion.character=SimpleNamespace(itemconfigure=Mock())
        companion.root=SimpleNamespace(after_idle=Mock())
        companion._close_alpha=Mock();companion._keep_character_visible=Mock();companion._initialize_alpha=Mock()
        image=object();assets={'idle':('new.png',10,20)};bounds={'idle':(0,0,10,20)}
        with patch('teams_assistant.desktop.load_character_images',return_value=({'idle':image},assets,bounds)):
            companion._apply_companion_style('nova')
            companion._apply_companion_style('nova')
        companion._close_alpha.assert_called_once()
        self.assertEqual(companion.companion_style,'nova')
        self.assertIs(companion.image,image)
        self.assertEqual(companion.alpha_assets,assets)
        companion.root.after_idle.assert_called_once_with(companion._initialize_alpha)


if __name__=='__main__':unittest.main()
