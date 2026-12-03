"""The frame of a Kinex session video: one grid, Kinex 1.1.4 session cards, a compact device map.

    +------------------------------------------+---------------------------------+
    | Title                                    | name ----.             .--- name |
    | Robot × Model · effort · Environment     | name ---- [ drawing ] ---- name |
    | Autonomous | 00:12:41 / 00:35:55 | Doing  | name ----'             '--- name |
    +------------------------------------------+---------------------------------+
    | recording, cut to 16:9                   | session panel: the newest card  |
    |                                          | ends on the bottom edge         |
    +------------------------------------------+---------------------------------+

Header row: the title's cap height starts at MARGIN and the status baseline closes the row;
beside them, the device map's name rails run from the top of the row to its bottom and start
at the session panel's left and right edges. Body row: the recording and the session panel
share their top and bottom. Nothing else is drawn: no Kinex heading, prompt line or rules.

render_video.Renderer draws recorded sessions with this module. gallery/sessions/build.py on
the Kinex site redraws older recordings with it, so both produce the same frame.

A card is a dict:
  kind              'user', 'assistant' or 'tool'
  title             the tool name, or 'you' / 'Kinex'
  ref               how errors name the card
  start, duration   output seconds; typing_fraction and result_fraction place the typing
                    end and the result within it; user_done shows a user card at once
  body              a message's text
  subject           a tool row's subject: an exec program's description, a device, a path
  code              an exec program (its first PREVIEW_LINES lines are shown), or a code excerpt
  file, args        a saved program and its arguments, shown as one heading line
  json              other arguments, as compact JSON
  text              other text, wrapped
  result            the outcome: text as it came, a record one entry per line, else compact JSON
  files             paths the call attached, listed as `file <path>`
  images            [{'filename', 'label'}], camera observations shown inside the card
  error             the call failed
"""
import bisect
import json
import re
import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT_DIR = Path(__file__).resolve().parent.parent / 'assets' / 'fonts'
FONTS = {name: FONT_DIR / f'{name}.ttf' for name in ('Lato-Regular', 'Lato-Bold', 'CommitMono-Regular', 'CommitMono-Bold')}

W, H = 1920, 808
MARGIN = 24
BG, INK, MUTED = '#f3f0e9', '#30362e', '#7a7e76'
PANEL_BG, RULE = '#faf8f3', '#d6d6ce'
PENDING, DONE, ERROR = '#e1e6eb', '#deebe1', '#f3ded8'
CODE_COLORS = dict(keyword='#675797', string='#9a5b2e', number='#2f6f8f', comment='#9a9d93',
                   path='#416e78', arg=MUTED, hint=MUTED, file=MUTED)
RESULT_OK, RESULT_ERROR = '#53664f', '#984c42'

# Header row: title (Lato 42) and subtitle (Lato 22) drawn at these points put the title's
# cap height at MARGIN; the status line (render_video.draw_status) sits on STATUS_BASELINE.
TITLE_XY, SUBTITLE_XY, STATUS_X, STATUS_BASELINE = (40, 13), (42, 71), 40, 150
RIGHT_X, RIGHT_W = 1170, 710
MAP_Y, MAP_H = MARGIN, 128
# Body row: the recording and the session panel, with the same top and bottom.
FOOTAGE_BOX = (40, 172, 1128, 784)
SESSION_Y, SESSION_H = 172, 612
DIVIDER = (1148, MARGIN, 1148, FOOTAGE_BOX[3])

MAX_COLUMNS = 68          # a tool row's width in characters
PREVIEW_LINES = 10        # a collapsed exec row shows this many lines of its program, as Kinex does
CODE_LINE, TEXT_LINE = 20, 24
MIN_IMAGE_HEIGHT = 225
SLIVER = 24               # the least of the card above that the newest card leaves in view, if it does not fill the panel


def font(name, size):
    """A bundled font, laid out by Pillow's basic engine so that frames match across machines."""
    return ImageFont.truetype(str(FONTS[name]), size, layout_engine=ImageFont.Layout.BASIC)


def cover(box, size):
    """The part of `box` (x0, y0, x1, y1) that fills `size` at the same aspect, centred: a
    recording taller than the footage box loses the excess equally at top and bottom. Never
    enlarges."""
    x0, y0, x1, y1 = box
    scale = max(size[0] / (x1 - x0), size[1] / (y1 - y0))
    if scale > 1 + 1e-9:
        raise ValueError(f'the recording ({x1 - x0}×{y1 - y0}) is smaller than its box {size}')
    cw, ch = round(size[0] / scale), round(size[1] / scale)
    cx, cy = x0 + (x1 - x0 - cw) // 2, y0 + (y1 - y0 - ch) // 2
    return cx, cy, cx + cw, cy + ch


def active_index(cards, t):
    return max(0, min(len(cards) - 1, bisect.bisect_right([c['start'] for c in cards], t) - 1))


# ---------------------------------------------------------------------------------------------
# Session cards


def wrap(text, width=61):
    return '\n'.join(part for line in text.split('\n') for part in
                     (textwrap.wrap(line, width, replace_whitespace=False, drop_whitespace=False) or ['']))


TOKEN = re.compile(r'''(?P<comment>\#.*$)|(?P<string>[rbfRBF]{0,2}("[^"\\]*(?:\\.[^"\\]*)*"?|'[^'\\]*(?:\\.[^'\\]*)*'?))|(?P<number>\b\d+(?:\.\d*)?(?:e-?\d+)?\b|(?<![\w.])\.\d+)|(?P<word>[A-Za-z_]\w*)|(?P<other>.)''')
KEYWORDS = set('import from as async def await for in if elif else return with try except finally raise while break '
               'continue not and or is None True False lambda yield pass class global'.split())


def highlight(line):
    """(text, color) runs of one line of Python."""
    runs = []
    for match in TOKEN.finditer(line):
        kind, text = match.lastgroup, match.group(0)
        color = INK
        if kind in ('comment', 'string', 'number'):
            color = CODE_COLORS[kind]
        elif kind == 'word' and text in KEYWORDS:
            color = CODE_COLORS['keyword']
        if runs and runs[-1][1] == color:
            runs[-1] = (runs[-1][0] + text, color)
        else:
            runs.append((text, color))
    return runs


def arg_text(value):
    """A value as Kinex writes it in a heading: JSON.stringify's compact form."""
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


def body_lines(card):
    """The card's body as (text, style) lines. An exec program shows its first PREVIEW_LINES
    lines and how many more it has, as a collapsed Kinex row does (a single further line is
    shown instead of the hint)."""
    if card['kind'] in ('user', 'assistant'):
        return [(line, 'text') for line in wrap(card['body']).split('\n')]
    lines = []
    if card.get('file'):
        # A saved program is named on one heading line with its arguments, as they would be
        # typed after /exec, cut at the row's width.
        given = ' '.join(f'{key}={arg_text(value)}' for key, value in (card.get('args') or {}).items())
        command = f"{card['file']} {given}".rstrip()
        if len(command) > MAX_COLUMNS:
            command = command[:MAX_COLUMNS - 1] + '…'
        lines.append((command, 'command'))
    if card.get('code'):
        code = card['code'].rstrip('\n').split('\n')
        if len(code) > PREVIEW_LINES + 1:
            hidden = len(code) - PREVIEW_LINES
            lines.extend((line, 'code') for line in code[:PREVIEW_LINES])
            lines.append((f'… ({hidden} more lines)', 'hint'))
        else:
            lines.extend((line, 'code') for line in code)
    if card.get('json') is not None:
        lines.extend((line, 'text') for line in wrap(arg_text(card['json'])).split('\n'))
    if card.get('text'):
        lines.extend((line, 'text') for line in wrap(card['text']).split('\n'))
    return lines


def brief(value):
    """Numbers as a collapsed Kinex row shows them: six significant digits, and never less
    than a large number's integer part."""
    if isinstance(value, float) and not value.is_integer():
        return float(f'{value:.6g}') if abs(value) < 1e6 else round(value, 3)
    if isinstance(value, dict):
        return {k: brief(v) for k, v in value.items()}
    if isinstance(value, list):
        return [brief(v) for v in value]
    return value


def result_lines(value):
    """A call's result as Kinex shows it: a record one entry per line, anything else as compact
    JSON, text as it came."""
    if value is None or value == '':
        return []
    value = brief(value)
    if isinstance(value, str):
        text = value
    elif isinstance(value, dict) and value:
        entries = [f'  {json.dumps(k)}: {json.dumps(v, ensure_ascii=False, separators=(",", ":"))}' for k, v in value.items()]
        text = '{\n' + ',\n'.join(entries) + '\n}'
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    return wrap(text, MAX_COLUMNS).split('\n')


def scroll(heights, panel_h):
    """Stack cards from the top and keep the newest in view: each card's y in the panel."""
    offset = max(0, sum(heights) - panel_h)
    ys, y = [], -offset
    for h in heights:
        ys.append(y)
        y += h
    return ys


def stack(images):
    """The session panel from the visible cards, oldest first. The newest card's trailing gap
    falls below the panel, so a full panel ends on a card edge, level with the recording."""
    out = Image.new('RGB', (RIGHT_W, SESSION_H + 12), PANEL_BG)
    for image, y in zip(images, scroll([im.height for im in images], SESSION_H + 12)):
        out.paste(image, (0, y))
    return out.crop((0, 0, RIGHT_W, SESSION_H))


class SessionPanel:
    """Cards in the Kinex 1.1.4 contract: a tool's name and subject, a highlighted program, its
    result and files, and the camera observations it returned.

    `images` maps an observation's filename to its picture. With `strict`, a tool line longer
    than MAX_COLUMNS is an error (written programs are made to fit); otherwise it is cut with
    an ellipsis, as a recorded program's would be."""

    def __init__(self, cards, images, strict=True):
        self.cards, self.images, self.strict = cards, images, strict
        self.font = font('CommitMono-Regular', 17)
        self.tool_font = font('CommitMono-Bold', 17)
        self.small = font('Lato-Regular', 17)
        self.complete = {}
        for card in cards:
            self.layout(card)

    def layout(self, card):
        """Fix the card's lines and the size of its observations so that it fits the panel."""
        lines = body_lines(card)
        if card['kind'] == 'tool':
            for n, (text, style) in enumerate(lines):
                if len(text) > MAX_COLUMNS:
                    if self.strict:
                        raise ValueError(f"{card['ref']}: line longer than {MAX_COLUMNS} columns: {text!r}")
                    lines[n] = (text[:MAX_COLUMNS - 1] + '…', style)
        # The outcome: the result, then the files the call attached, as Kinex lists them.
        files = card.get('files') or []
        result = [(line, 'result') for line in result_lines(card.get('result'))]
        listed = [(f'file {path}', 'file') for path in files]
        outcome = result + ([('', 'gap')] if result and listed else []) + listed
        # A collapsed row bounds its outcome: an exec keeps its last 6 lines, another tool its
        # first 4; one hidden line is shown rather than the hint.
        keep, end = (6, True) if card.get('title') == 'exec' else (4, False)
        if card['kind'] == 'tool' and len(outcome) > keep + 1:
            hint = (f'… ({len(outcome) - keep} more lines)', 'file')
            outcome = [hint] + outcome[-keep:] if end else outcome[:keep] + [hint]
        if len(lines) > 20:
            raise ValueError(f"{card['ref']}: {len(lines)} body lines; keep it to 20")
        step = CODE_LINE if card['kind'] == 'tool' else TEXT_LINE
        text_h = 50 + step * len(lines) + (step * len(outcome) + 14 if outcome else 0)
        label_h = 6 if files else 29
        card['_lines'], card['_result'], card['_step'], card['_label_h'] = lines, outcome, step, label_h
        pictures = [self.images[record['filename']] for record in card.get('images') or []]
        card['_images'] = []
        if pictures:
            # The newest card ends on the panel's bottom edge. It fills the panel, or leaves at
            # least SLIVER px of the card above in view: leaving only that card's trailing gap
            # would start it below the top of the recording beside it.
            natural = sum(p.height for p in pictures)
            fill = SESSION_H - text_h - label_h * len(pictures)
            total = min(natural, fill)
            if total < fill and fill - total < 12 + SLIVER:
                total = fill - 12 - SLIVER
            heights = [p.height for p in pictures] if total == natural else \
                [round(p.height * total / natural) for p in pictures]
            if min(heights) < MIN_IMAGE_HEIGHT and len(pictures) == 1 or total < MIN_IMAGE_HEIGHT:
                raise ValueError(f"{card['ref']}: only {fill}px left for the observation; shorten the program")
            for picture, height in zip(pictures, heights):
                if height < picture.height:
                    picture = picture.resize((round(picture.width * height / picture.height), height),
                                             Image.Resampling.LANCZOS)
                card['_images'].append(picture)
        h = text_h + sum(p.height + label_h for p in card['_images'])
        if h > SESSION_H or (self.strict or pictures) and SESSION_H - 12 - SLIVER < h < SESSION_H:
            raise ValueError(f"{card['ref']}: card is {h}px; it must fill the session panel or leave {12 + SLIVER}px")

    def draw_line(self, d, x, y, text, style):
        if style == 'command':
            path, _, rest = text.partition(' ')
            d.text((x, y), path, font=self.font, fill=CODE_COLORS['path'])
            if rest:
                d.text((x + d.textlength(path + ' ', font=self.font), y), rest, font=self.font, fill=MUTED)
            return
        if style == 'code':
            for run, color in highlight(text):
                d.text((x, y), run, font=self.font, fill=color)
                x += d.textlength(run, font=self.font)
        else:
            d.text((x, y), text, font=self.font, fill=CODE_COLORS.get(style, INK))

    def card(self, card, progress=1.0, t=0.0):
        """The card's picture at a progress through its duration, with its trailing gap."""
        finished = progress >= 1
        if finished and card['ref'] in self.complete:
            return self.complete[card['ref']]
        tool = card['kind'] == 'tool'
        done = finished or progress >= card['result_fraction']
        lines = card['_lines']
        if not finished:
            # Characters stream in during the typing interval, as recorded calls did.
            total = sum(len(text) + 1 for text, _ in lines)
            budget = min(total, int(total * progress / card['typing_fraction']))
            shown = []
            for text, style in lines:
                if budget <= 0:
                    break
                shown.append((text[:budget], style))
                budget -= len(text) + 1
            lines = shown or [('', 'code')]
        result = card['_result'] if done else []
        if result and not finished:
            chars = sum(len(r) + 1 for r, _ in result)
            # The outcome streams in over at most 0.4 s once the call has returned.
            span = max(.001, min((1 - card['result_fraction']) * .8, .4 / card['duration']))
            budget = int(chars * min(1, (progress - card['result_fraction']) / span))
            cut = []
            for r, style in result:
                if budget <= 0:
                    break
                cut.append((r[:budget], style))
                budget -= len(r) + 1
            result = cut
        pictures = card['_images'] if done else []
        step, label_h = card['_step'], card['_label_h']
        h = 50 + step * len(lines) + (step * len(result) + 14 if result else 0) + sum(p.height + label_h for p in pictures)
        bg = (ERROR if card['error'] else DONE) if done else PENDING
        if not tool:
            bg = '#eae7df' if card['kind'] == 'user' else PANEL_BG
        im = Image.new('RGB', (RIGHT_W, h + 12), PANEL_BG)
        d = ImageDraw.Draw(im)
        d.rectangle((0, 0, RIGHT_W, h), fill=bg)
        d.text((17, 12), card['title'], font=self.tool_font, fill=INK)
        if tool:
            subject = card.get('subject', '')
            x = 32 + d.textlength(card['title'], font=self.tool_font)
            room = RIGHT_W - 124 - x
            while subject and d.textlength(subject, font=self.small) > room:
                subject = subject[:-2] + '…'
            d.text((x, 14), subject, font=self.small, fill=MUTED)
            status = 'error' if card['error'] and done else ('done' if done else 'running')
            d.text((RIGHT_W - 108, 14), status, font=self.small, fill=MUTED)
            if not done:
                angle = int(t * 360) % 360
                d.arc((RIGHT_W - 31, 17, RIGHT_W - 17, 31), angle, angle + 270, fill='#6b7f94', width=2)
            else:
                d.ellipse((RIGHT_W - 27, 20, RIGHT_W - 19, 28), fill='#a45d51' if card['error'] else '#5e8262')
        y = 42
        for text, style in lines:
            self.draw_line(d, 17, y, text, style)
            y += step
        if result:
            y += 10
            for line, style in result:
                color = MUTED if style == 'file' else RESULT_ERROR if card['error'] else RESULT_OK
                d.text((17, y), line, font=self.font, fill=color)
                y += step
        for record, picture in zip(card.get('images') or [], pictures):
            if not card.get('files'):
                d.text((17, y + 2), record.get('label', ''), font=self.small, fill=MUTED)
            y += label_h - 2
            im.paste(picture, (17, y))
            y += picture.height + 2
        if finished:
            self.complete[card['ref']] = im
        return im

    def panel(self, t):
        """The session panel at output time t, and the active card."""
        i = active_index(self.cards, t)
        c = self.cards[i]
        progress = min(1, max(0, (t - c['start']) / c['duration']))
        if c['kind'] == 'user' and c.get('user_done'):
            progress = 1.0
        images = [self.card(x) for x in self.cards[max(0, i - 5):i]] + [self.card(c, progress, t)]
        return stack(images), c


# ---------------------------------------------------------------------------------------------
# Device map

# Pill and leader colours, (active, idle). DEVICE_COLORS styles give each device its own colour
# and draw a leader only while the device is in use.
TEAL = dict(fill=('#dce9e7', '#eeede6'), ink=('#416e78', '#92978d'), leader=('#416e78', '#92978d'), leader_width=2)
VIOLET = dict(fill=('#e9e3f6', '#eeece5'), ink=('#7967c5', '#85857e'), leader=('#b6a9dc', '#ccc9c1'), leader_width=1)


def device_colors(colors, idle='#CFC8BA'):
    return dict(colors=colors, idle=idle, leader_width=1)


PILL_H, PILL_PAD, PILL_FONT = 24, 10, 16
SUPERSAMPLE = 3


def edit_drawing(config, active, height):
    """A setup drawn from an edit's device_map shapes, scaled to the given height: the image,
    and each device's anchor in it (None where it lies outside the drawing or has no leader)."""
    points = [p for shape in config['shapes'] for p in shape['points']]
    pad = 10
    x0, y0 = min(p[0] for p in points) - pad, min(p[1] for p in points) - pad
    x1, y1 = max(p[0] for p in points) + pad, max(p[1] for p in points) + pad
    s = height / (y1 - y0)
    k = s * SUPERSAMPLE
    size = (round((x1 - x0) * s), height)
    image = Image.new('RGB', (size[0] * SUPERSAMPLE, size[1] * SUPERSAMPLE), BG)
    d = ImageDraw.Draw(image)
    def at(p):
        return ((p[0] - x0) * k, (p[1] - y0) * k)
    for shape in config['shapes']:
        color = '#557f88' if shape.get('device') in active else '#b4b7af'
        p = [at(q) for q in shape['points']]
        if shape['kind'] == 'line':
            d.line(p, fill=color, width=max(1, round(shape.get('width', 3) * k)), joint='curve')
        elif shape['kind'] == 'polygon':
            d.polygon(p, fill='#e8e8df', outline=color, width=max(1, round(2 * k)))
        elif shape['kind'] == 'joint':
            (x, y), r = p[0], shape.get('radius', 7) * k
            d.ellipse((x - r, y - r, x + r, y + r), fill=BG, outline=color, width=max(1, round(3 * k)))
    anchors = {}
    for device in config['devices']:
        ax, ay = device['anchor']
        inside = x0 <= ax <= x1 and y0 <= ay <= y1 and device.get('leader', True)
        anchors[device['id']] = ((ax - x0) * s, (ay - y0) * s) if inside else None
    return image.resize(size, Image.Resampling.LANCZOS), anchors


def edit_rails(config):
    """Rails from an edit's device_map: its `rails` if given, else each label's side of the old
    full-height map (x < 200 is left) in the order of its height."""
    if config.get('rails'):
        return config['rails']
    sides = dict(left=[], right=[])
    for device in sorted(config['devices'], key=lambda d: d['label'][1]):
        sides['left' if device['label'][0] < 200 else 'right'].append(device['id'])
    return sides


class DeviceMap:
    """The map beside the title: a drawing of the robot whose parts light up for the devices in
    use, and every device's name joined to its part. The names stand in two rails that start
    at the session panel's left and right edges; rows run from the top of the map to its
    bottom, level with the title and the status line.

    drawing(active, height) returns the drawing and each device's anchor in it, as (x, y), or
    (x, y, bend_x) for a leader that turns at bend_x, or None for no leader. `rails` lists the
    left and right names top to bottom: ids, or (id, shown name), with None for an empty row."""

    def __init__(self, drawing, rails, style=TEAL, devices=None, name='device map'):
        self.drawing, self.style, self.name = drawing, style, name
        self.rails = {side: [(e if isinstance(e, (tuple, list)) else (e, e)) if e else None for e in rails.get(side, [])]
                      for side in ('left', 'right')}
        placed = {e[0] for entries in self.rails.values() for e in entries if e}
        if devices is not None and placed != set(devices):
            raise ValueError(f'{name}: the rails must name every device once ({sorted(set(devices) ^ placed)})')
        self.font = font('Lato-Regular', PILL_FONT)
        self.cache = {}

    def draw(self, out, devices):
        key = frozenset(devices)
        if key not in self.cache:
            self.cache[key] = self.render(key)
        out.paste(self.cache[key], (RIGHT_X, MAP_Y))

    def render(self, active):
        style, font_ = self.style, self.font
        per_device = 'colors' in style
        layer = Image.new('RGB', (RIGHT_W, MAP_H), BG)
        d = ImageDraw.Draw(layer)
        robot, anchors = self.drawing(active, MAP_H - 8)
        rx, ry = (RIGHT_W - robot.width) // 2, (MAP_H - robot.height) // 2
        layer.paste(robot, (rx, ry), robot if robot.mode == 'RGBA' else None)
        def width(name):
            return round(d.textlength(name, font=font_)) + 2 * PILL_PAD
        inner = {side: max((width(e[1]) for e in entries if e), default=0) for side, entries in self.rails.items()}
        if inner['left'] + 12 > rx or RIGHT_W - inner['right'] - 12 < rx + robot.width:
            raise ValueError(f'{self.name}: device names overlap the drawing')
        _, top, _, bottom = font_.getbbox('Hg')
        text_y = (PILL_H - (bottom - top)) // 2 - top
        pitch = (MAP_H - PILL_H) / max(1, max(len(entries) for entries in self.rails.values()) - 1)
        pills = []
        for side, entries in self.rails.items():
            for row, entry in enumerate(entries):
                if not entry:
                    continue
                device, name = entry
                on = device in active
                y = round(row * pitch)
                w = inner[side] if per_device else width(name)
                x = 0 if side == 'left' else RIGHT_W - w
                end = (x + w if side == 'left' else x, y + PILL_H // 2)
                anchor = anchors.get(device)
                if anchor and (on or not per_device):
                    a = (rx + anchor[0], ry + anchor[1])
                    if per_device:
                        bend = a[0] + (-8 if side == 'left' else 8)
                        route, ink = [end, (bend, end[1]), a], style['colors'][device]
                    else:
                        route, ink = [a, end], style['leader'][0 if on else 1]
                        if len(anchor) > 2:
                            bend = rx + anchor[2]
                            route = [a, (bend, a[1]), (bend, end[1]), end]
                    d.line(route, fill=ink, width=style['leader_width'])
                pills.append((x, y, w, device, name, on))
        for x, y, w, device, name, on in pills:
            box = (x, y, x + w - 1, y + PILL_H - 1)
            if per_device:
                color = style['colors'][device] if on else style['idle']
                d.rounded_rectangle(box, radius=7, fill=color if on else BG, outline=color)
                ink = 'white' if on else '#7a7e76'
            else:
                d.rounded_rectangle(box, radius=6, fill=style['fill'][0 if on else 1])
                ink = style['ink'][0 if on else 1]
            d.text((x + PILL_PAD, y + text_y), name, font=font_, fill=ink)
        return layer
