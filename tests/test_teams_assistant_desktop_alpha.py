"""Deterministic alpha and native-resource lifecycle tests; no Windows required."""
import ctypes
from pathlib import Path
import sys
import unittest
from unittest import mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import clean_character_photo
from teams_assistant.desktop_alpha import (
    BitmapHeader, Blend, LayeredCharacter, Point, Rect, Size, _Native,
    create_layered_character, prepare_sprite_pixels,
)


class Root:
    def __init__(self): self.attributes=[]
    def wm_attributes(self,*values): self.attributes.append(values)


class Native:
    def __init__(self):
        self.calls=[]
        self.window=100
        self.outcomes=[True]
        self.load_failure=False

    def sprite(self,path,width,height,clean):
        if self.load_failure and self.calls: raise OSError('decode failed')
        result={'path':path,'size':(width,height)}
        self.calls.append(('sprite',path.name))
        return result
    def dispose_sprite(self,sprite): self.calls.append(('free_sprite',sprite['path'].name))
    def hwnd(self,root): return self.window
    def style(self,window): self.calls.append(('style',window)); return 0x10
    def set_layered(self,window,style): self.calls.append(('layered',window,style))
    def restore(self,window,style): self.calls.append(('restore',window,style))
    def frame(self,width,height): self.calls.append(('frame',width,height)); return {'size':(width,height)}
    def dispose_frame(self,surface): self.calls.append(('free_frame',surface['size']))
    def draw(self,*args): self.calls.append(('draw',args[1]['path'].name,args[2:]))
    def update(self,window,surface):
        self.calls.append(('update',window))
        return self.outcomes.pop(0) if len(self.outcomes)>1 else self.outcomes[0]
    def shutdown(self): self.calls.append(('shutdown',))


def assets(): return {'idle':(Path('idle.png'),20,30),'poke':(Path('poke.png'),20,30)}


class AlphaTests(unittest.TestCase):
    def test_soft_premultiplied_edges_remain_soft_without_black_matte(self):
        # BGRA components are already premultiplied: the alpha is retained.
        pixels=bytearray([0,0,0,0, 8,16,24,32, 20,40,60,128, 40,80,120,255])
        before=bytes(pixels)
        prepare_sprite_pixels(pixels,4,1,clean_character_photo)
        self.assertEqual(bytes(pixels),before)
        self.assertEqual(list(pixels[3::4]),[0,32,128,255])

    def test_faint_detached_residue_is_cleared_in_every_channel(self):
        pixels=bytearray(10*4)
        pixels[:4]=bytes((1,2,3,7))
        for x in range(4,10): pixels[x*4:x*4+4]=bytes((8,16,24,64))
        prepare_sprite_pixels(pixels,10,1,clean_character_photo)
        self.assertEqual(pixels[:4],bytes(4))
        self.assertEqual(list(pixels[4*4+3::4]),[64]*6)

    def test_disconnected_tiny_alpha_islands_are_removed_without_eroding_body(self):
        pixels=bytearray(12*4)
        for x in (0,4,5,6,7,8,9): pixels[x*4:x*4+4]=bytes((30,30,30,128))
        prepare_sprite_pixels(pixels,12,1,clean_character_photo)
        self.assertEqual(pixels[:4],bytes(4))
        self.assertTrue(all(pixels[x*4+3]==128 for x in range(4,10)))

    def test_invalid_size_readonly_and_short_buffers_fail_before_cleanup(self):
        cleanup=mock.Mock()
        for pixels,width,height in ((bytearray(4),0,1),(bytearray(4),4096,1),
                                    (bytes(4),1,1),(bytearray(3),1,1),(bytearray(4),True,1)):
            with self.assertRaises(ValueError): prepare_sprite_pixels(pixels,width,height,cleanup)
        cleanup.assert_not_called()

    def test_windows_abi_structures_have_platform_independent_sizes(self):
        self.assertEqual([ctypes.sizeof(kind) for kind in (Point,Size,Rect,Blend,BitmapHeader)],[8,8,16,4,40])

    def test_non_windows_factory_does_not_load_native_libraries(self):
        with mock.patch('teams_assistant.desktop_alpha.os.name','posix'), mock.patch('teams_assistant.desktop_alpha._Native') as native:
            self.assertIsNone(create_layered_character(Root(),assets(),clean_character_photo))
        native.assert_not_called()

    def test_stale_or_foreign_wrapper_is_never_restored(self):
        class User:
            valid=True
            process=123
            def IsWindow(self,window): return self.valid
            def GetWindowThreadProcessId(self,window,process):
                process._obj.value=self.process
                return 99
        native=_Native.__new__(_Native)
        native.user=User()
        native.set_style=mock.Mock()
        with mock.patch('teams_assistant.desktop_alpha.os.getpid',return_value=123), mock.patch.object(ctypes,'set_last_error',create=True):
            native.user.valid=False
            native.restore(100,0x10)
            native.user.valid=True; native.user.process=456
            native.restore(100,0x10)
            native.set_style.assert_not_called()
            native.user.process=123
            native.restore(100,0x10)
            native.set_style.assert_called_once_with(100,-20,0x10)

    def test_factory_failed_initialization_returns_to_tk(self):
        root=Root()
        with mock.patch('teams_assistant.desktop_alpha.os.name','nt'), mock.patch('teams_assistant.desktop_alpha._Native',side_effect=OSError('unavailable')):
            self.assertIsNone(create_layered_character(root,assets(),clean_character_photo))
        self.assertEqual(root.attributes,[('-transparentcolor','#010101')])

    def test_cache_reused_and_all_resources_closed_once(self):
        root,native=Root(),Native()
        renderer=LayeredCharacter(root,assets(),clean_character_photo,backend=native)
        for pose in ('idle','poke','idle'):
            self.assertTrue(renderer.present(pose,(380,280),(120,150),badge=(100,10,28,28),busy=3,focused=True,busy_anchor=(120,260)))
        self.assertEqual(sum(row[0]=='sprite' for row in native.calls),2)
        self.assertEqual(sum(row[0]=='frame' for row in native.calls),1)
        renderer.close(); renderer.close()
        self.assertEqual(sum(row[0]=='free_sprite' for row in native.calls),2)
        self.assertEqual(sum(row[0]=='free_frame' for row in native.calls),1)
        self.assertEqual(sum(row[0]=='shutdown' for row in native.calls),1)
        self.assertFalse(renderer.present('idle',(380,280),(120,150)))

    def test_resize_frees_prior_surface_and_replaced_wrapper_restores_old_style(self):
        root,native=Root(),Native()
        renderer=LayeredCharacter(root,assets(),clean_character_photo,backend=native)
        self.assertTrue(renderer.present('idle',(380,280),(120,150)))
        native.window=101
        self.assertTrue(renderer.present('idle',(760,560),(240,300),scale=2))
        self.assertIn(('restore',100,0x10),native.calls)
        self.assertIn(('free_frame',(380,280)),native.calls)
        self.assertIn(('layered',101,0x10),native.calls)
        renderer.close()

    def test_color_key_reassertion_gets_one_retry_and_failure_restores_fallback(self):
        for outcomes,expected in (([False,True],True),([False,False],False)):
            root,native=Root(),Native(); native.outcomes=outcomes.copy()
            renderer=LayeredCharacter(root,assets(),clean_character_photo,backend=native)
            self.assertEqual(renderer.present('idle',(380,280),(120,150)),expected)
            self.assertEqual(sum(row[0]=='update' for row in native.calls),2)
            if not expected:
                self.assertTrue(renderer.closed)
                self.assertEqual(root.attributes,[('-transparentcolor','#010101')])
                self.assertIn(('shutdown',),native.calls)
            renderer.close()

    def test_partial_sprite_initialization_is_disposed(self):
        root,native=Root(),Native();native.load_failure=True
        with self.assertRaises(OSError): LayeredCharacter(root,assets(),clean_character_photo,backend=native)
        self.assertEqual(sum(row[0]=='free_sprite' for row in native.calls),1)
        self.assertEqual(sum(row[0]=='shutdown' for row in native.calls),1)

    def test_sheet_source_regions_are_forwarded_without_changing_legacy_assets(self):
        class CroppedNative(Native):
            def sprite(self,path,width,height,clean,region=None):
                result=super().sprite(path,width,height,clean)
                self.calls.append(('region',region))
                return result
        native=CroppedNative()
        poses={'idle':(Path('sheet.png'),103,205,(0,0,512,1024)),
               'relax':(Path('sheet.png'),103,205,(512,0,512,1024)),
               'poke':(Path('sheet.png'),103,205,(1024,0,512,1024))}
        renderer=LayeredCharacter(Root(),poses,clean_character_photo,backend=native)
        self.assertEqual([call[1] for call in native.calls if call[0]=='region'],
                         [(0,0,512,1024),(512,0,512,1024),(1024,0,512,1024)])
        self.assertTrue(renderer.present('relax',(380,280),(120,150)))
        renderer.close()
        self.assertEqual(sum(call[0]=='free_sprite' for call in native.calls),3)

    def test_bad_frame_parameters_cannot_allocate_unbounded_surface(self):
        for canvas,anchor,arguments in (((5000,280),(120,150),{}),((380,280),(float('nan'),150),{}),
                                        ((380,280),(120,150),{'busy':4}),((380,280),(120,150),{'scale':float('inf')})):
            native=Native();renderer=LayeredCharacter(Root(),assets(),clean_character_photo,backend=native)
            self.assertFalse(renderer.present('idle',canvas,anchor,**arguments))
            self.assertFalse(any(row[0]=='frame' for row in native.calls))
            self.assertTrue(renderer.closed)


if __name__=='__main__': unittest.main()
