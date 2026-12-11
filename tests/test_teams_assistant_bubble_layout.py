"""Speech bubble geometry: anchored above the head, inside the work area, never over the character."""
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
from datetime import datetime, timezone
import example_organization  # noqa: F401  Installs the neutral example organization profile.
from teams_assistant.desktop import inset
from teams_assistant.desktop_controller import worker_report
from teams_assistant.desktop_visuals import BUBBLE_GAP, SCREEN_MARGIN, bubble_layout, layout_scene, rects_overlap

AREA = (0, 0, 1920, 1152)          # 1920x1200 monitor with a 48 px taskbar excluded


class BubbleLayoutTests(unittest.TestCase):
    def assert_audited(self, character, bubble, area):
        """UI overlap audit gate: inside the margin-inset work area and clear of the character."""
        x, y, width, height = bubble
        self.assertGreaterEqual(x, area[0] + SCREEN_MARGIN)
        self.assertGreaterEqual(y, area[1] + SCREEN_MARGIN)
        self.assertLessEqual(x + width, area[2] - SCREEN_MARGIN)
        self.assertLessEqual(y + height, area[3] - SCREEN_MARGIN)
        self.assertFalse(rects_overlap((x, y, x + width, y + height), character))

    def test_centred_above_the_head_with_a_small_fixed_gap(self):
        character = (800, 600, 950, 850)
        bubble, tail, side = bubble_layout(character, (324, 90), AREA)
        self.assertEqual(side, 'bottom')
        self.assertEqual(bubble, (713, 600 - BUBBLE_GAP - 90, 324, 90))
        self.assertEqual(bubble[0] + tail, 875)
        self.assert_audited(character, bubble, AREA)

    def test_right_edge_shifts_inward_and_the_tail_follows_the_head(self):
        # The reported layout: character in the bottom-right corner above the taskbar.
        character = (1808, 973, 1908, 1140)
        bubble, tail, side = bubble_layout(character, (324, 90), AREA)
        self.assertEqual((side, bubble[0] + bubble[2]), ('bottom', 1920 - SCREEN_MARGIN))
        self.assertEqual(bubble[0] + tail, 1858)
        self.assertEqual(bubble[1] + bubble[3], 973 - BUBBLE_GAP)
        self.assert_audited(character, bubble, AREA)

    def test_left_edge_and_a_secondary_monitor_with_negative_coordinates(self):
        for area, character in ((AREA, (5, 500, 120, 700)), ((-1920, -200, 0, 880), (-1900, 400, -1780, 600))):
            with self.subTest(area=area):
                bubble, tail, side = bubble_layout(character, (324, 90), area)
                self.assertEqual(bubble[0], area[0] + SCREEN_MARGIN)
                self.assertEqual(bubble[0] + tail, (character[0] + character[2]) / 2)
                self.assert_audited(character, bubble, area)

    def test_no_room_above_puts_the_bubble_below_with_the_tail_up(self):
        character = (900, 20, 1040, 220)
        bubble, tail, side = bubble_layout(character, (324, 90), AREA)
        self.assertEqual((side, bubble[1]), ('top', 220 + BUBBLE_GAP))
        self.assert_audited(character, bubble, AREA)

    def test_bottom_edge_above_the_taskbar_keeps_both_inside_the_work_area(self):
        work = (0, 0, 1920, 1152)
        character = (1500, 980, 1640, 1140)          # bottom edge 12 px above the taskbar
        self.assertLessEqual(character[3], inset(work, SCREEN_MARGIN)[3])
        bubble, _tail, side = bubble_layout(character, (324, 90), work)
        self.assertEqual(side, 'bottom')
        self.assert_audited(character, bubble, work)

    def test_long_text_is_capped_to_the_room_and_wide_text_to_the_monitor(self):
        character = (800, 300, 950, 500)
        bubble, _tail, side = bubble_layout(character, (324, 5000), AREA)
        self.assertEqual((side, bubble[3]), ('top', 1152 - SCREEN_MARGIN - (500 + BUBBLE_GAP)))
        self.assert_audited(character, bubble, AREA)
        small = (0, 0, 300, 700)
        bubble, _tail, _side = bubble_layout((100, 400, 200, 600), (324, 90), small)
        self.assertEqual(bubble[2], 300 - 2 * SCREEN_MARGIN)
        self.assert_audited((100, 400, 200, 600), bubble, small)

    def test_inset_work_area_never_inverts(self):
        self.assertEqual(inset((0, 0, 1920, 1152), 12), (12, 12, 1908, 1140))
        self.assertEqual(inset((0, 0, 10, 10), 12), (12, 12, 12, 12))


PANEL = (476, 347)                 # connection panel: 460x300 client plus window frame


def edges(rect):
    return rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]


class SceneLayoutTests(unittest.TestCase):
    def assert_scene(self, character, scene, area, *, bubble=True):
        """Overlap audit gate: character, bubble and panel pairwise disjoint, all inside the inset work area."""
        rects = [character, edges(scene['panel'])] + ([edges(scene['bubble'])] if scene['bubble'] else [])
        self.assertEqual(scene['bubble'] is not None, bubble)
        for rect in rects[1:]:
            self.assertGreaterEqual(rect[0], area[0] + SCREEN_MARGIN)
            self.assertGreaterEqual(rect[1], area[1] + SCREEN_MARGIN)
            self.assertLessEqual(rect[2], area[2] - SCREEN_MARGIN)
            self.assertLessEqual(rect[3], area[3] - SCREEN_MARGIN)
        for index, first in enumerate(rects):
            for second in rects[index + 1:]:
                self.assertFalse(rects_overlap(first, second), (first, second))

    def test_bottom_right_corner_puts_the_panel_left_of_the_character_and_bubble(self):
        character = (1808, 973, 1908, 1140)
        scene = layout_scene(character, (324, 90), PANEL, AREA)
        self.assertEqual((scene['panel_side'], scene['bubble_side']), ('left', 'bottom'))
        self.assertEqual(scene['panel'][1] + scene['panel'][3], 1140)        # bottom-aligned with the character
        self.assert_scene(character, scene, AREA)

    def test_left_edge_uses_the_room_above(self):
        character = (12, 700, 130, 900)
        scene = layout_scene(character, (324, 90), PANEL, AREA)
        self.assertEqual(scene['panel_side'], 'above')
        self.assert_scene(character, scene, AREA)

    def test_small_screen_shrinks_the_panel_or_moves_and_then_suppresses_the_bubble(self):
        small = (0, 0, 800, 600)
        scene = layout_scene((300, 300, 400, 500), (324, 90), PANEL, small)
        self.assert_scene((300, 300, 400, 500), scene, small)
        tiny = (0, 0, 520, 420)
        crowded = (190, 120, 330, 300)
        scene = layout_scene(crowded, (324, 90), PANEL, tiny)
        self.assertTrue(scene['bubble_in_panel'])
        self.assert_scene(crowded, scene, tiny, bubble=False)

    def test_large_panel_is_capped_to_the_free_strip(self):
        character = (800, 300, 950, 500)
        scene = layout_scene(character, (324, 90), (1200, 1000), AREA)
        self.assertLessEqual(scene['panel'][2], 1200)
        self.assert_scene(character, scene, AREA)

    def test_multi_monitor_and_no_panel_matches_the_bubble_layout(self):
        area = (-1920, -200, 0, 880)
        character = (-300, 600, -180, 860)
        scene = layout_scene(character, (324, 90), PANEL, area)
        self.assert_scene(character, scene, area)
        alone = layout_scene(character, (324, 90), None, area)
        self.assertEqual((alone['bubble'], alone['panel']), (bubble_layout(character, (324, 90), area)[0], None))


class WorkerReportTests(unittest.TestCase):
    NOW = 1_800_000_000

    def stamp(self, seconds_ago):
        return datetime.fromtimestamp(self.NOW - seconds_ago, timezone.utc).isoformat()

    def test_a_fresh_report_from_a_confirmed_relaunched_worker_is_shown_not_waiting(self):
        status = {'pid': 222, 'phase': 'listening', 'at': self.stamp(5)}
        started = self.NOW - 30
        self.assertEqual(worker_report(status, 222, started, self.NOW, lambda pid: False), status)
        self.assertEqual(worker_report(status, 111, started, self.NOW, lambda pid: pid == 222), status)
        self.assertEqual(worker_report({**status, 'phase': 'subscriptions'}, 111, started, self.NOW, lambda pid: True)['phase'],
                         'subscriptions')
        self.assertEqual(worker_report(status, None, started, self.NOW, lambda pid: False), status)

    def test_stale_foreign_or_unconfirmed_reports_stay_waiting(self):
        started = self.NOW - 30
        for status, confirmed in (({'pid': 222, 'phase': 'listening', 'at': self.stamp(60)}, True),     # before this start
                                  ({'pid': 222, 'phase': 'listening', 'at': self.stamp(5)}, False),     # not our worker
                                  ({'pid': 222, 'phase': 'made-up', 'at': self.stamp(5)}, True),
                                  ({'pid': 222, 'phase': 'listening', 'at': self.stamp(-60)}, True)):
            with self.subTest(status=status):
                self.assertEqual(worker_report(status, 111, started, self.NOW, lambda pid: confirmed), {})


if __name__ == '__main__':
    unittest.main()
