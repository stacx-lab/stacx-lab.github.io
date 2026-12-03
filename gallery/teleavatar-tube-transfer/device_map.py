"""Rounded device abstraction adapted from the homepage robot illustration: wheeled base, lift,
two arms with wrist stereo cameras and grippers, and a head stereo camera. It is drawn for the
session video's device map (session_layout.DeviceMap): exact recorded device IDs stand in the
rails beside it and light up with the drawing's parts."""
from PIL import Image, ImageDraw
from session_layout import BG, SUPERSAMPLE, VIOLET, DeviceMap

# The names in the map's left and right rails, top to bottom.
RAILS = dict(left=['lift_velocity', 'right_arm', 'right_wrist_stereo', 'right_gripper'],
             right=['head_stereo', 'left_arm', 'left_wrist_stereo', 'left_gripper', 'base'])


def drawing(active, height):
    """The outline scaled to the given height: the image, and each device's anchor in it. The
    lift's leader turns outside the right arm."""
    x0, y0, x1, y1 = 137, 127, 423, 474
    s = height / (y1 - y0)
    k, f = s * SUPERSAMPLE, s / .68      # f: stroke widths relative to the first, 0.68-scale map
    size = (round((x1 - x0) * s), height)
    image = Image.new('RGB', (size[0] * SUPERSAMPLE, size[1] * SUPERSAMPLE), BG)
    draw = ImageDraw.Draw(image)
    background, edge, accent = '#f8f7f2', '#96968f', '#7967c5'
    def at(p):
        return ((p[0] - x0) * k, (p[1] - y0) * k)
    def color(device):
        return accent if device in active else edge
    def fill(device):
        return '#ece8f8' if device in active else background
    def box(bounds, device, radius=7, solid=None):
        draw.rounded_rectangle((*at(bounds[:2]), *at(bounds[2:])), radius=radius * k, fill=solid or fill(device),
                               outline=color(device), width=max(1, round(2 * SUPERSAMPLE * f)))
    def line(points, device, width=3, ink=None):
        points = [at(p) for p in points]
        stroke, size_ = ink or color(device), max(1, round(width * k))
        draw.line(points, fill=stroke, width=size_, joint='curve')
        for x, y in points:
            draw.ellipse((x - size_ / 2, y - size_ / 2, x + size_ / 2, y + size_ / 2), fill=stroke)
    def circle(x, y, r, device, solid=False):
        (x, y), r = at((x, y)), r * k
        draw.ellipse((x - r, y - r, x + r, y + r), fill=color(device) if solid else fill(device),
                     outline=color(device), width=max(1, round(1.5 * SUPERSAMPLE * f)))
    draw.ellipse((*at((137, 444)), *at((423, 474))), fill='#eae8e1')
    box((176, 379, 200, 443), 'base', 9, solid='#b6b4ad')
    box((360, 379, 384, 443), 'base', 9, solid='#b6b4ad')
    box((254, 330, 306, 376), 'lift_velocity', 0)
    box((190, 375, 370, 442), 'base', 18)
    for points in [[(210, 388), (350, 388)], [(213, 431), (347, 431)]]:
        line(points, 'base', 2, ink='#d7d4cb')
    circle(221, 407, 4, 'base', True)
    circle(339, 407, 4, 'base', True)
    box((242, 177, 318, 336), 'lift_velocity', 15)
    for points in [[(258, 193), (258, 239)], [(302, 193), (302, 239)],
                   [(257, 281), (303, 281)], [(257, 291), (303, 291)], [(257, 301), (303, 301)]]:
        line(points, 'lift_velocity', 2, ink='#d7d4cb')
    line([(280, 177), (280, 154)], 'lift_velocity', 7)
    anchors = {}
    for side in ('right', 'left'):
        def mirror(x):
            return x if side == 'right' else 560 - x
        elbow = (177, 257) if side == 'right' else (183, 266)
        wrist = (187, 309) if side == 'right' else (205, 313)
        points = [(mirror(x), y) for x, y in [(242, 211), (211, 211), elbow, wrist]]
        arm = side + '_arm'
        line(points, arm, 29)
        line(points, arm, 25, ink=fill(arm))
        for (x, y), r in [((211, 211), 15), (elbow, 13), (wrist, 10)]:
            circle(mirror(x), y, r, arm)
        for (x, y), r in [((211, 211), 5), (elbow, 4)]:
            circle(mirror(x), y, r, arm, True)
        wx, wy = mirror(wrist[0]), wrist[1]
        gripper, camera = side + '_gripper', side + '_wrist_stereo'
        box((wx - 14, wy + 10, wx + 14, wy + 29), gripper, 4)
        for direction in (-1, 1):
            line([(wx + direction * 11, wy + 29), (wx + direction * 16, wy + 37),
                  (wx + direction * 16, wy + 45), (wx + direction * 11, wy + 48)], gripper, 7)
        box((wx - 24, wy - 26, wx + 24, wy), camera, 7)
        circle(wx, wy - 13, 8, camera)
        circle(wx, wy - 13, 3, camera, True)
        anchors.update({arm: (mirror(211), 211), camera: (wx, wy - 13), gripper: (wx, wy + 35)})
    box((256, 127, 304, 153), 'head_stereo', 7)
    circle(280, 140, 8, 'head_stereo')
    circle(280, 140, 3, 'head_stereo', True)
    anchors.update(head_stereo=(304, 140), lift_velocity=(254, 350), base=(370, 413))
    anchors = {device: ((x - x0) * s, (y - y0) * s) for device, (x, y) in anchors.items()}
    anchors['lift_velocity'] += ((225 - x0) * s,)
    return image.resize(size, Image.Resampling.LANCZOS), anchors


def paste_device_map(renderer, out, event):
    if not hasattr(renderer, 'teleavatar_map'):
        renderer.teleavatar_map = DeviceMap(drawing, RAILS, VIOLET, name='TeleAvatar')
    renderer.teleavatar_map.draw(out, event.get('active_devices', []))
