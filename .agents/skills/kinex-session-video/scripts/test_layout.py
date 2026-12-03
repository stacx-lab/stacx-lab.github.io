"""Frame grid invariants of session_layout; no recordings, robot or encoder required."""
import unittest

import numpy as np
from PIL import Image, ImageColor

import session_layout as L
from render_video import LEFT, fit_footage, footage_filter, session_card


def card(ref, start, **fields):
    base = dict(kind='tool', title='exec', ref=ref, start=start, duration=2.0, error=False,
                typing_fraction=.2, result_fraction=.5)
    base.update(fields)
    return base


def rgb(color):
    return np.array(ImageColor.getrgb(color))


class GridTests(unittest.TestCase):
    def test_rows_share_edges(self):
        self.assertEqual((L.W, L.H), (1920, 808))
        x0, y0, x1, y1 = L.FOOTAGE_BOX
        self.assertEqual((y0, y1 - y0), (L.SESSION_Y, L.SESSION_H))       # footage and panel level
        self.assertEqual(L.MAP_Y, L.MARGIN)
        self.assertEqual(L.H - y1, L.MARGIN)                               # bottom margin = top margin
        self.assertEqual((x1 - x0) * 9, (y1 - y0) * 16)                    # 16:9 footage
        self.assertEqual(L.RIGHT_X + L.RIGHT_W, L.W - x0)                  # side margins match
        self.assertEqual(L.DIVIDER[1::2], (L.MARGIN, y1))
        self.assertEqual(LEFT, (x0, y0, x1 - x0, y1 - y0))

    def test_title_cap_height_starts_at_the_margin(self):
        top = L.font('Lato-Regular', 42).getbbox('H')[1]
        self.assertEqual(L.TITLE_XY[1] + top, L.MARGIN)
        # The status baseline closes the header row, a few px above the map's bottom.
        self.assertLessEqual(L.MAP_Y + L.MAP_H - L.STATUS_BASELINE, 4)

    def test_cover_cuts_equally_and_never_enlarges(self):
        size = LEFT[2:]
        self.assertEqual(L.cover((0, 0, 1920, 1080), size), (0, 0, 1920, 1080))
        self.assertEqual(L.cover((0, 0, 1440, 1080), size), (0, 135, 1440, 945))   # 4:3 loses 12.5% each
        self.assertEqual(L.cover((0, 0, 1728, 1080), size), (0, 54, 1728, 1026))   # 16:10 loses 5% each
        with self.assertRaises(ValueError):
            L.cover((0, 0, 640, 360), size)
        self.assertIn('force_original_aspect_ratio=increase', footage_filter())

    def test_letterboxed_frames_are_cut_to_the_box(self):
        old = Image.new('RGB', (1088, 816), L.BG)
        old.paste(Image.new('RGB', (1088, 612), 'red'), (0, 102))
        fitted = fit_footage(old)
        self.assertEqual(fitted.size, LEFT[2:])
        self.assertTrue((np.asarray(fitted) == (255, 0, 0)).all())


class SessionPanelTests(unittest.TestCase):
    def test_newest_card_ends_on_the_bottom_edge(self):
        code = '\n'.join(f'x{i} = {i}' for i in range(14))
        cards = [card('a', 0, code=code, subject='first', result={'ok': True}),
                 card('b', 2, code=code, subject='second', images=[dict(filename='p', label='camera')])]
        panel = L.SessionPanel(cards, {'p': Image.new('RGB', (464, 348), 'blue')})
        image, active = panel.panel(3.9)
        self.assertEqual(active['ref'], 'b')
        self.assertEqual(image.size, (L.RIGHT_W, L.SESSION_H))
        pixels = np.asarray(image)
        self.assertTrue((pixels[-1, 0] == rgb(L.DONE)).all())             # the last row is the card, not a gap
        # The card fills the panel or leaves at least SLIVER px of the card above in view.
        h = 50 + L.CODE_LINE * 11 + sum(p.height + 29 for p in cards[1]['_images'])
        self.assertTrue(h == L.SESSION_H or h <= L.SESSION_H - 12 - L.SLIVER, h)
        self.assertGreaterEqual(cards[1]['_images'][0].height, L.MIN_IMAGE_HEIGHT)

    def test_exec_rows_follow_kinex(self):
        code = '\n'.join(f'line_{i}()' for i in range(13))
        c = card('c', 0, code=code, result={'value': 1.23456789})
        L.SessionPanel([c], {})
        self.assertEqual(c['_lines'][-1], ('… (3 more lines)', 'hint'))
        self.assertEqual(len(c['_lines']), L.PREVIEW_LINES + 1)
        self.assertIn('  "value": 1.23457', [text for text, _ in c['_result']])
        saved = card('d', 0, file='.kinex/programs/run.py', args={'n': 2})
        L.SessionPanel([saved], {})
        self.assertEqual(saved['_lines'], [('.kinex/programs/run.py n=2', 'command')])

    def test_long_lines_fail_strict_and_are_cut_otherwise(self):
        long = card('e', 0, code='x = "' + 'a' * 80 + '"')
        with self.assertRaisesRegex(ValueError, 'longer than'):
            L.SessionPanel([dict(long)], {})
        relaxed = dict(long)
        L.SessionPanel([relaxed], {}, strict=False)
        self.assertEqual(len(relaxed['_lines'][0][0]), L.MAX_COLUMNS)
        self.assertTrue(relaxed['_lines'][0][0].endswith('…'))

    def test_recorded_events_become_cards(self):
        common = dict(kind='tool', entry=3, start=0, duration=1, images=[], result='ok')
        program = session_card(dict(common, title='exec', body='', arguments=dict(
            description='look around', python='print(1)')), 0)
        self.assertEqual((program['subject'], program['code']), ('look around', 'print(1)'))
        saved = session_card(dict(common, title='exec', body='', arguments=dict(file='a.py', args=dict(k=1))), 1)
        self.assertEqual((saved['file'], saved['args']), ('a.py', {'k': 1}))
        excerpt = session_card(dict(common, title='closed_loop', body='return move()', code_field='control.python'), 2)
        self.assertEqual((excerpt['subject'], excerpt['code']), ('code excerpt', 'return move()'))
        other = session_card(dict(common, title='device', body='{"deviceID": "arm"}'), 3)
        self.assertEqual(other['json'], {'deviceID': 'arm'})


class DeviceMapTests(unittest.TestCase):
    def drawing(self, active, height):
        return Image.new('RGB', (120, height), L.BG), dict(a=(10, 10), b=(110, 60, 60), c=None)

    def test_rails_meet_the_panel_edges(self):
        rails = dict(left=['a', None, 'c'], right=['b'])
        layer = np.asarray(L.DeviceMap(self.drawing, rails, devices=['a', 'b', 'c']).render(frozenset({'a'})))
        self.assertEqual(layer.shape[:2], (L.MAP_H, L.RIGHT_W))
        ink = np.any(layer != rgb(L.BG), axis=-1)
        rows, cols = np.nonzero(ink)
        self.assertEqual((cols.min(), cols.max()), (0, L.RIGHT_W - 1))    # left and right pills at the edges
        self.assertEqual((rows.min(), rows.max()), (0, L.MAP_H - 1))      # rows span the header
        self.assertTrue(ink[L.MAP_H - L.PILL_H // 2, 5])                   # 'c' takes the last row

    def test_every_device_is_named_once(self):
        with self.assertRaisesRegex(ValueError, 'rails must name every device'):
            L.DeviceMap(self.drawing, dict(left=['a'], right=['b']), devices=['a', 'b', 'c'])

    def test_names_must_not_cover_the_drawing(self):
        wide = lambda active, height: (Image.new('RGB', (600, height), L.BG), {})
        with self.assertRaisesRegex(ValueError, 'overlap'):
            L.DeviceMap(wide, dict(left=['a_long_device_name'], right=[])).render(frozenset())


if __name__ == '__main__':
    unittest.main()
