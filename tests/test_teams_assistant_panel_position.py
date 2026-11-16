"""Panel placement at the Tk boundary; no account, worker, or display required."""
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'scripts'))
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import Companion
from teams_assistant.desktop_visuals import rects_overlap


class Window:
    def __init__(self,rect=(0,0,1,1),mapped=False,frame=(8,31,8,8)):
        self.rect=rect
        self.mapped=mapped
        self.frame=frame
        self.geometries=[]
        self.minimum=None
    def winfo_x(self):return self.rect[0]
    def winfo_y(self):return self.rect[1]
    def winfo_rootx(self):return self.rect[0]+self.frame[0]
    def winfo_rooty(self):return self.rect[1]+self.frame[1]
    def winfo_width(self):return self.rect[2]
    def winfo_height(self):return self.rect[3]
    def winfo_ismapped(self):return self.mapped
    def minsize(self,*size):self.minimum=size
    def withdraw(self):self.mapped=False
    def geometry(self,value):
        self.geometries.append(value)
        width,height,x,y=map(int,re.fullmatch(r'(\d+)x(\d+)\+(-?\d+)\+(-?\d+)',value).groups())
        self.rect=(x,y,width,height)


class PanelPositionTests(unittest.TestCase):
    def test_panel_anchor_does_not_follow_rounded_animation_bounds(self):
        companion=Companion.__new__(Companion)
        companion.scale=1
        companion.character_anchor=(121,157)
        companion.image=SimpleNamespace(width=lambda:200,height=lambda:240)
        companion.image_bounds={'idle':(40,20,160,220)}
        companion.current_pose='idle'
        companion.character_item=1
        companion.character=Mock()
        companion.character.bbox.return_value=(21,37,221,277)
        companion.character.coords.return_value=(121,157)
        resting=companion._visual_bounds()
        companion.character.bbox.return_value=(22,40,222,280)
        companion.character.coords.return_value=(121.8,160.4)
        self.assertEqual(companion._visual_bounds(),resting)
        self.assertEqual(resting,(59,44,183,270))

    def companion(self,area,character,*,scale=1):
        companion=Companion.__new__(Companion)
        companion.scale=scale
        companion.hidden=companion.quitting=False
        companion.tk=SimpleNamespace(TclError=RuntimeError)
        companion._scene_bounds=Mock(return_value=(character,area))
        companion.panel=Window()
        companion.notification_window=Window(frame=(0,0,0,0))
        companion.activation_window=None
        companion.bubble=SimpleNamespace(configure=Mock(),required_height=lambda:90,text='Ready')
        return companion

    def assert_inside(self,window,area,scale=1):
        x,y,width,height=window.rect
        outer=(x,y,x+width+window.frame[0]+window.frame[2],y+height+window.frame[1]+window.frame[3])
        margin=int(12*scale)
        self.assertGreaterEqual(x,area[0]+margin)
        self.assertGreaterEqual(y,area[1]+margin)
        self.assertLessEqual(outer[2],area[2]-margin)
        self.assertLessEqual(outer[3],area[3]-margin)
        return outer

    def test_history_opens_beside_character_on_its_monitor_with_frame_inside_work_area(self):
        for scale,area,character in ((1,(0,0,1920,1152),(1808,973,1908,1140)),
                                     (1,(-1920,-200,0,880),(-160,600,-12,860)),
                                     (1.5,(1920,40,3200,1000),(3000,750,3180,982))):
            with self.subTest(area=area):
                companion=self.companion(area,character,scale=scale)
                companion._position_history_panel()
                outer=self.assert_inside(companion.panel,area,scale)
                self.assertFalse(rects_overlap(outer,character))
                self.assertLessEqual(companion.panel.minimum[0],companion.panel.winfo_width())
                self.assertLessEqual(companion.panel.minimum[1],companion.panel.winfo_height())

    def test_history_respects_an_existing_bubble_without_repositioning_it(self):
        companion=self.companion((0,0,1920,1152),(1808,973,1908,1140))
        companion.notification_window=Window((1584,875,324,90),mapped=True,frame=(0,0,0,0))
        companion._position_history_panel()
        outer=self.assert_inside(companion.panel,(0,0,1920,1152))
        self.assertFalse(rects_overlap(outer,(1584,875,1908,965)))
        self.assertEqual(companion.notification_window.geometries,[])

    def test_reopening_keeps_a_user_position_but_recovers_on_a_new_monitor(self):
        area=(0,0,1920,1152)
        companion=self.companion(area,(1808,973,1908,1140))
        companion._position_history_panel()
        companion.panel.rect=(100,100,700,600)
        companion._position_history_panel()
        self.assertEqual(companion.panel.rect,(100,100,700,600))
        self.assertEqual(len(companion.panel.geometries),1)
        other=(-1280,0,0,984)
        companion._scene_bounds.return_value=((-160,700,-12,972),other)
        companion._position_history_panel()
        self.assert_inside(companion.panel,other)

    def test_history_fits_a_small_monitor_instead_of_using_primary_screen_minimums(self):
        area=(0,40,600,560)
        companion=self.companion(area,(460,350,580,548))
        companion._position_history_panel()
        self.assert_inside(companion.panel,area)

    def test_default_history_follows_companion_on_reopen_on_the_same_monitor(self):
        area=(0,0,1920,1152)
        companion=self.companion(area,(1808,973,1908,1140))
        companion._position_history_panel()
        first=companion.panel.rect
        companion._scene_bounds.return_value=((1000,973,1100,1140),area)
        companion._position_history_panel()
        self.assertNotEqual(companion.panel.rect,first)
        outer=self.assert_inside(companion.panel,area)
        self.assertEqual(outer[2],1000-8)

    def test_connection_reserves_only_a_visible_bubble(self):
        character=(1808,973,1908,1140)
        companion=self.companion((0,0,1920,1152),character)
        companion.activation_window=Window()
        companion.activation_note=Mock()
        companion.activation_applied=companion.activation_geometry=None
        companion.activation_desired=(460,300)
        companion.presence=SimpleNamespace(state=lambda:{'bubble_visible':False})
        companion._anchor_notification()
        hidden=self.assert_inside(companion.activation_window,(0,0,1920,1152))
        self.assertEqual(hidden[2],character[0]-8)
        companion.presence.state=lambda:{'bubble_visible':True}
        self.assertTrue(companion._anchor_notification())
        shown=self.assert_inside(companion.activation_window,(0,0,1920,1152))
        self.assertLess(shown[2],hidden[2])
        bubble=companion.notification_window.rect
        self.assertFalse(rects_overlap(shown,(bubble[0],bubble[1],bubble[0]+bubble[2],bubble[1]+bubble[3])))

    def test_connection_ignores_automatic_initial_size_then_honors_user_resize(self):
        companion=self.companion((0,0,1920,1152),(1808,973,1908,1140))
        companion.activation_window=Window((0,0,900,650),mapped=True)
        companion.activation_note=Mock()
        companion.activation_applied=companion.activation_geometry=None
        companion.activation_desired=(460,300)
        companion._anchor_notification()
        self.assertEqual(companion.activation_desired,(460,300))
        self.assertEqual(companion.activation_applied,(460,300))
        for _ in range(3):companion._anchor_notification()
        self.assertEqual(len(companion.activation_window.geometries),1)
        x,y,_,_=companion.activation_window.rect
        companion.activation_window.rect=(x,y,600,400)
        companion._anchor_notification()
        self.assertEqual(companion.activation_desired,(600,400))
        self.assertEqual(companion.activation_applied,(600,400))
        self.assert_inside(companion.activation_window,(0,0,1920,1152))

    def test_frame_measurement_does_not_dispatch_reentrant_layout_callbacks(self):
        companion=self.companion((0,0,1920,1152),(1808,973,1908,1140))
        companion.panel.update_idletasks=Mock(side_effect=AssertionError('Reentrant layout'))
        self.assertEqual(companion._panel_frame(companion.panel),(8,31,8,8))
        companion.panel.update_idletasks.assert_not_called()


if __name__=='__main__':unittest.main()
