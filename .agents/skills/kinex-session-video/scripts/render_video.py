#!/usr/bin/env python3
"""Deterministic split-screen replay from an evidence-linked editorial timeline.

Frames follow session_layout: a 1920×808 grid with the title, subtitle and status line beside a
compact device map, and the recording beside the session panel, whose cards are drawn as Kinex
1.1.4 shows its tools. Source-specific adapters subclass Renderer and override state, status,
card or device_map."""
import argparse
import bisect
import json
import math
from pathlib import Path
import subprocess

from PIL import Image, ImageDraw
from session_source import load_source, clocks, run_metadata, source_frame, sha256, result_text
from session_layout import (W, H, BG, INK, MUTED, RULE, FONTS, RIGHT_X, FOOTAGE_BOX, SESSION_Y, DIVIDER,
                            TITLE_XY, SUBTITLE_XY, STATUS_X, STATUS_BASELINE, TEAL, SessionPanel, DeviceMap,
                            cover, edit_drawing, edit_rails, font, stack, wrap)

# Where the recording goes, as (x, y, width, height): every recording frame is decoded to this
# size, filling it (see footage_filter).
LEFT = (FOOTAGE_BOX[0], FOOTAGE_BOX[1], FOOTAGE_BOX[2] - FOOTAGE_BOX[0], FOOTAGE_BOX[3] - FOOTAGE_BOX[1])
SANS, BOLD, MONO, MONO_BOLD = (FONTS[name] for name in ('Lato-Regular', 'Lato-Bold', 'CommitMono-Regular', 'CommitMono-Bold'))
IMAGE_SIZE = (610, 348)   # camera observations are scaled to fit this, then as the panel needs


def footage_filter(width=LEFT[2], height=LEFT[3]):
    """The FFmpeg filter that fills the footage box from a recording: scaled to cover it and cut
    equally from both sides of the longer dimension. Check that the cut keeps the action; to
    choose the region instead, crop the recording first (an adapter's recording_crop)."""
    return f'scale={width}:{height}:force_original_aspect_ratio=increase:flags=lanczos,crop={width}:{height}'


def fit_footage(recording):
    """A recording frame at the footage size. Frames decoded with footage_filter pass unchanged;
    any other frame (a letterboxed one from an older cache) is cut to the box's aspect."""
    size = LEFT[2:]
    if recording.size == size:
        return recording
    crop = recording.crop(cover((0, 0, *recording.size), size))
    return crop if crop.size == size else crop.resize(size, Image.Resampling.LANCZOS)



def elapsed_label(elapsed, total):
    """Format retained source time, never the accelerated export duration."""
    def clock(seconds):
        seconds = max(0, math.floor(seconds + 1e-7))
        return f'{seconds//3600:02}:{seconds//60%60:02}:{seconds%60:02}'
    return f'{clock(elapsed)} / {clock(total)}'


def compile_retime(event):
    """Create one monotonic clock map shared by video, tool state and elapsed-time display."""
    duration = event['duration']
    plan = event.get('retime')
    if plan:
        typing = plan['typing_s']
        hold = plan['result_hold_s']
        if typing <= 0 or hold <= 0 or typing + hold >= duration:
            raise ValueError('Retime needs positive typing/execution/result durations')
        cursor, source_t = typing, event['sim_start']
        knots = [{'at_s': typing, 'source_s': source_t}]
        segments = []
        for segment in plan['segments']:
            target = event['sim_end'] if segment['end_source_s'] == 'end' else segment['end_source_s']
            speed = segment['speed']
            if not math.isfinite(speed) or speed <= 0 or target <= source_t or target > event['sim_end'] + 1e-6:
                raise ValueError('Retime must advance source time with a positive finite speed')
            ramp = {}
            if 'start_speed' in segment or 'end_speed' in segment:
                v0, v1 = segment.get('start_speed'), segment.get('end_speed')
                if (v0 is None or v1 is None or not all(math.isfinite(v) and v >= 0 for v in (v0, v1))
                        or not math.isclose(speed, (v0 + v1) / 2, rel_tol=1e-9, abs_tol=1e-9)):
                    raise ValueError('Speed ramps require nonnegative endpoints and their positive mean speed')
                ramp = dict(start_speed=v0, end_speed=v1, interpolation='linear_speed')
            end = cursor + (target - source_t) / speed
            segments.append(dict(start_s=cursor, end_s=end, source_start_s=source_t,
                                 source_end_s=target, speed=speed, reason=segment['reason'], **ramp))
            knots.append(dict(at_s=end, source_s=target))
            cursor, source_t = end, target
        if abs(source_t - event['sim_end']) > 1e-6 or abs(cursor + hold - duration) > 1e-5:
            raise ValueError(f"Entry {event['entry']}: retime must cover the motion and fit its event duration")
        event['typing_fraction'], event['result_fraction'] = typing / duration, cursor / duration
    else:
        a, b = event.get('typing_fraction', .25), event.get('result_fraction', .76)
        if not 0 < a < b < 1:
            raise ValueError('Require 0 < typing_fraction < result_fraction < 1')
        knots = [dict(at_s=a * duration, source_s=event['sim_start']),
                 dict(at_s=b * duration, source_s=event['sim_end'])]
        segments = [dict(start_s=a * duration, end_s=b * duration,
                         source_start_s=event['sim_start'], source_end_s=event['sim_end'],
                         speed=(event['sim_end'] - event['sim_start']) / ((b-a) * duration),
                         reason='Recorded tool execution')]
    event['motion_keyframes'], event['speed_segments'] = knots, segments


def scene_clock(event, local_s):
    knots = event['motion_keyframes']
    if local_s < knots[0]['at_s']:
        return event['sim_start'], 0.0
    for segment in event['speed_segments']:
        if local_s < segment['end_s']:
            if segment.get('interpolation') == 'linear_speed':
                dt = local_s - segment['start_s']
                acceleration = (segment['end_speed'] - segment['start_speed']) / (segment['end_s'] - segment['start_s'])
                return (segment['source_start_s'] + segment['start_speed'] * dt + .5 * acceleration * dt * dt,
                        segment['start_speed'] + acceleration * dt)
            return segment['source_start_s'] + (local_s - segment['start_s']) * segment['speed'], segment['speed']
    return event['sim_end'], 0.0


def field(value, path):
    for key in path.split('.'):
        value = value[int(key)] if isinstance(value, list) else value[key]
    return value


def compile_events(source, edit):
    events, elapsed, previous = [], 0.0, -1.0
    previous_entry = -1
    times = clocks(source)
    metadata = run_metadata(source)
    for spec in edit['events']:
        if spec['duration'] <= 0 or spec['entry'] < previous_entry:
            raise ValueError('Events must have positive durations and preserve session order')
        previous_entry = spec['entry']
        entry = source['entries'][spec['entry']]
        message = entry['message']
        event = dict(spec, start=elapsed, entry_id=entry['id'], source_timestamp=entry['timestamp'],
                     run_metadata=metadata[spec['entry']], images=[])
        elapsed += spec['duration']
        event['end'] = elapsed
        if spec.get('kind', 'tool') in ('user', 'assistant'):
            candidates = [c['text'] for c in message['content'] if c['type'] == 'text']
            assert message['role'] == spec['kind']
            body = '\n'.join(candidates).strip()
            if 'text' in spec:
                if spec['text'] not in body:
                    raise ValueError(f"Entry {spec['entry']}: text must be a verbatim excerpt")
                body = spec['text']
            event.update(kind=spec['kind'], title='you' if spec['kind'] == 'user' else 'Kinex', body=body, result='', error=False)
            sim_start = sim_end = times[spec['entry']][0]
        else:
            calls = [c for c in message['content'] if c['type'] == 'toolCall']
            call = calls[spec.get('call', 0)]
            result_index, result = source['results'][call['id']]
            args = call['arguments']
            body = json.dumps({k: v for k, v in args.items() if v is not None}, ensure_ascii=False)
            if 'code_field' in spec:
                code = field(args, spec['code_field'])
                lines = code.splitlines()
                body = '\n'.join(lines[n - 1] for n in spec['code_lines']) if 'code_lines' in spec else code
                if 'code_excerpt' in spec:
                    if spec['code_excerpt'] not in code:
                        raise ValueError('Code excerpt must occur verbatim in the source')
                    body = spec['code_excerpt']
            if 'arg_fields' in spec:
                body = json.dumps({k: field(args, k) for k in spec['arg_fields']}, ensure_ascii=False)
            # Long local paths are display-only shortened; full arguments stay in provenance.
            if call['name'] == 'read':
                body = Path(args['path']).name if args['path'].startswith('/tmp/') else args['path']
            raw = result_text(result)
            try:
                parsed = json.loads(raw)
            except ValueError:
                parsed = None
            error = bool(result['message'].get('isError')) or raw.startswith('PyToolError:') or (isinstance(parsed, dict) and bool(parsed.get('error')))
            result_display = ''
            if 'result_fields' in spec:
                result_display = json.dumps({p: field(parsed, p) for p in spec['result_fields']}, ensure_ascii=False)
            elif 'result_text' in spec:
                if spec['result_text'] not in raw:
                    raise ValueError(f"Entry {spec['entry']}: result text is not in original output")
                result_display = spec['result_text']
            elif error:
                result_display = parsed.get('error', '') if isinstance(parsed, dict) else raw.splitlines()[-1][:120]
            records = source['images'].get(result_index, [])
            for record in records:
                path = source['root'] / 'view-images' / record['filename']
                if sha256(path) != record['sha256']:
                    raise ValueError(f'Image checksum mismatch: {path}')
            event.update(kind='tool', title=call['name'], body=body, result=result_display, error=bool(error),
                         tool_call_id=call['id'], arguments=args, result_entry=result_index,
                         result_entry_id=result['id'], images=records)
            sim_start, sim_end = times[spec['entry']][0], times[result_index][1]
            # Some consecutive calls have only a shared later clock observation.
            # Display them as a sequence instead of inventing a per-call boundary.
            if spec.get('following_calls'):
                if 'end_clock_entry' not in spec:
                    raise ValueError('A grouped sequence needs a measured end_clock_entry')
                event['grouped_calls'] = []
                for selected in spec['following_calls']:
                    index = selected['entry']
                    if index <= previous_entry or index >= spec['end_clock_entry']:
                        raise ValueError('Grouped calls must be ordered before their measured endpoint')
                    extra_entry = source['entries'][index]
                    extra = [c for c in extra_entry['message']['content'] if c['type'] == 'toolCall'][selected.get('call', 0)]
                    extra_index, extra_result = source['results'][extra['id']]
                    extra_raw = result_text(extra_result)
                    excerpt = selected.get('result_text', '')
                    if excerpt not in extra_raw:
                        raise ValueError('Grouped result must be a verbatim excerpt')
                    extra_body = json.dumps(extra['arguments'], ensure_ascii=False)
                    if 'code_field' in selected:
                        extra_code = field(extra['arguments'], selected['code_field'])
                        extra_body = selected.get('code_excerpt', extra_code)
                        if extra_body not in extra_code:
                            raise ValueError('Grouped code excerpt must occur verbatim in the source')
                    event['body'] += '\n' + extra['name'] + ' ' + extra_body
                    if excerpt:
                        event['result'] += '\n' + excerpt
                    event['error'] |= bool(extra_result['message'].get('isError')) or '"error"' in extra_raw or extra_raw.startswith('PyToolError:')
                    event['title'] += ' → ' + extra['name']
                    event['grouped_calls'].append(dict(entry=index, entry_id=extra_entry['id'], tool_call=extra,
                                                      result_entry=extra_index, result_entry_id=extra_result['id']))
                    previous_entry = index
                event['group_clock_note'] = 'Ordered call sequence with a shared measured endpoint; individual execution boundaries are unavailable.'
            # An error can lack a clock. A reviewed next observation is an explicit endpoint.
            if 'end_clock_entry' in spec:
                sim_end = times[spec['end_clock_entry']][1]
                event['clock_note'] = 'Endpoint from subsequent measured observation; in-call motion timing interpolated.'
        if 'start_clock_entry' in spec:
            sim_start = times[spec['start_clock_entry']][1]
            event['clock_note'] = 'Held at the explicitly selected measured scene-clock anchor.'
        event['sim_start'], event['sim_end'] = sim_start, sim_end
        compile_retime(event)
        if sim_start < previous - 1e-6 or sim_end < sim_start - 1e-6:
            raise ValueError(f"Nonmonotonic source time at entry {spec['entry']}")
        if sim_end > source['frames'][-1]['source_time_s'] + 0.11:
            raise ValueError('Event exceeds recording coverage')
        event['cut'] = sim_start - previous > 0.15 and previous >= 0
        previous = sim_end
        events.append(event)
    if abs(elapsed - edit['duration']) > 1e-6:
        raise ValueError(f'Event durations total {elapsed}, expected {edit["duration"]}')
    if edit.get('from_start'):
        first_user = next(i for i, e in enumerate(source['entries'])
                          if e.get('message', {}).get('role') == 'user')
        if (not events or events[0]['entry'] != first_user or events[0]['kind'] != 'user'
                or abs(events[0]['sim_start'] - source['frames'][0]['source_time_s']) > 1e-6):
            raise ValueError('From-start videos must open with the first user task at the first recorded frame')
    if edit.get('continuous_source') and any(abs(b['sim_start'] - a['sim_end']) > 1e-6
                                             for a, b in zip(events, events[1:])):
        raise ValueError('Continuous videos cannot omit source time between events')
    return events


def session_card(event, index):
    """A compiled event as a session_layout card. A Kinex 1.1.4 exec call shows its description,
    then its program (python) or saved file and arguments; a selected excerpt shows as a code
    excerpt; other arguments as compact JSON."""
    card = dict(kind=event['kind'], title=event['title'], ref=f"event {index} (entry {event['entry']})",
                start=event['start'], duration=event['duration'], error=bool(event.get('error')),
                typing_fraction=event.get('typing_fraction', .25), result_fraction=event.get('result_fraction', .76))
    if event['kind'] != 'tool':
        card['body'] = event['body']
        return card
    args = event.get('arguments') or {}
    excerpt = {'code_field', 'code_lines', 'code_excerpt', 'arg_fields', 'following_calls'} & set(event)
    if event['title'] == 'exec' and not excerpt and (args.get('python') or args.get('file')):
        card['subject'] = args.get('description') or ''
        if args.get('python'):
            card['code'] = args['python']
        else:
            card['file'], card['args'] = args['file'], args.get('args') or {}
    elif 'code_field' in event:
        card['subject'], card['code'] = 'code excerpt', event['body']
    else:
        try:
            card['json'] = json.loads(event['body'])
        except ValueError:
            card['text'] = event['body']
    card['result'] = event.get('result', '')
    card['files'] = event.get('files') or []
    card['images'] = []
    for record in event['images']:
        label = record.get('device_id') or 'image'
        if record.get('capture_timestamp_s') is not None:
            label += f" · {record['capture_timestamp_s']:.2f} s"
        card['images'].append(dict(filename=record['filename'], label=label))
    return card


class Renderer:
    """Frames on the session_layout grid. Override state, status, card or device_map in an adapter;
    set `rails` to place the device map's names (else the edit's device_map.rails, else the side
    and height of each label)."""
    rails = None

    def __init__(self, source, edit, events):
        self.source, self.edit, self.events = source, edit, events
        self.small = font('Lato-Regular', 17)
        self.title = font('Lato-Regular', 42)
        self.body_font = font('Lato-Regular', 22)
        self.status_bold = font('Lato-Bold', 20)
        self.status_mono = font('CommitMono-Regular', 18)
        self.status_text = font('Lato-Regular', 20)
        self.images = {}
        for event in events:
            for record in event['images']:
                path = source['root'] / 'view-images' / record['filename']
                im = Image.open(path).convert('RGB')
                im.thumbnail(IMAGE_SIZE, Image.Resampling.LANCZOS)
                self.images[record['filename']] = im
        self.cards = [session_card(e, i) for i, e in enumerate(events)]
        self.card_of = {id(e): c for e, c in zip(events, self.cards)}
        # Recorded lines longer than a row are cut with an ellipsis; observations are scaled so
        # that the newest card meets the panel's bottom edge cleanly.
        self.session = SessionPanel(self.cards, self.images, strict=False)
        self.map = None
        self.background = Image.new('RGB', (W, H), BG)
        d = ImageDraw.Draw(self.background)
        d.text(TITLE_XY, edit['title'], font=self.title, fill=INK)
        d.text(SUBTITLE_XY, edit['subtitle'], font=self.body_font, fill=MUTED)
        d.line(DIVIDER, fill=RULE, width=1)

    def card(self, event, progress=1.0, t=0):
        """The event's card at a progress through it, with its trailing gap."""
        return self.session.card(self.card_of[id(event)], progress, t)

    def device_map(self, out, event):
        """The header's device map drawn from the edit's device_map shapes, lit for the event's
        active_devices. An adapter with its own drawing overrides this."""
        config = self.edit.get('device_map')
        if not config:
            return
        if self.map is None:
            self.map = DeviceMap(lambda active, height: edit_drawing(config, active, height),
                                 self.rails or edit_rails(config), TEAL,
                                 devices=[d['id'] for d in config['devices']], name=self.edit.get('title', 'device map'))
        self.map.draw(out, event.get('active_devices', []))

    def state(self, t):
        index = min(len(self.events) - 1, bisect.bisect_right([e['start'] for e in self.events], t) - 1)
        event = self.events[index]
        progress = min(1, max(0, (t - event['start']) / event['duration']))
        sim, _ = scene_clock(event, progress * event['duration'])
        return index, event, progress, sim

    def status(self, t):
        _, event, _, source_time = self.state(t)
        origin, end = self.events[0]['sim_start'], self.events[-1]['sim_end']
        spec = self.edit.get('status_overlay', {})
        action = event.get('status_caption') or event.get('chapter')
        if spec.get('activity'):
            action = next((item['text'] for item in spec['activity']
                           if item['start_source_s'] <= source_time <= item['end_source_s']), None)
        if not action:
            raise ValueError('Each visible source interval needs a short status_caption, chapter, or activity label')
        return (event.get('autonomy', spec.get('autonomy', 'Autonomous')),
                elapsed_label(source_time-origin, end-origin), action)

    def draw_status(self, frame, t):
        """The status line, closing the header row: autonomy | elapsed / total | action."""
        draw = ImageDraw.Draw(frame)
        autonomy, elapsed, action = self.status(t)
        x, baseline = STATUS_X, STATUS_BASELINE
        parts = [(autonomy, self.status_bold, '#444d43'),
                 (elapsed, self.status_mono, '#737b70'),
                 (action, self.status_text, '#737b70')]
        for i, (text, font_, color) in enumerate(parts):
            if i:
                x += 16
                draw.text((x, baseline), '|', font=self.status_text, fill='#b5baaf', anchor='ls')
                x += draw.textlength('|', font=self.status_text) + 16
            draw.text((x, baseline), text, font=font_, fill=color, anchor='ls')
            x += draw.textlength(text, font=font_)
        if x > FOOTAGE_BOX[2]:
            raise ValueError('Status line exceeds the recording column; shorten the action description')

    def frame(self, t, recording):
        index, event, progress, sim = self.state(t)
        out = self.background.copy()
        out.paste(fit_footage(recording), LEFT[:2])
        self.device_map(out, event)
        d = ImageDraw.Draw(out)
        metadata = event['run_metadata']
        model = metadata['model'] or 'not recorded'
        effort = metadata['effort'] or 'not recorded'
        if self.edit.get('robot_label'):
            environment = 'Simulator' if self.source['recording']['clock'] == 'simulation' else self.edit.get('environment', 'not recorded')
            display_model = {'gpt-6-astra': 'GPT-6-Astra'}.get(model, model)
            subtitle = f"{self.edit['robot_label']} × {display_model} · {effort} · {environment}"
            d.rectangle((40, SUBTITLE_XY[1] - 6, FOOTAGE_BOX[2], SUBTITLE_XY[1] + 34), fill=BG)
            d.text(SUBTITLE_XY, subtitle, font=self.body_font, fill=MUTED)
        cards = [self.card(e) for e in self.events[max(0, index - 5):index]]
        cards.append(self.card(event, progress, t))
        # The newest card stays in view and ends on the recording's bottom edge.
        out.paste(stack(cards), (RIGHT_X, SESSION_Y))
        self.draw_status(out, t)
        return out


class VideoReader:
    def __init__(self, path):
        self.proc = subprocess.Popen(['ffmpeg', '-v', 'error', '-i', str(path), '-vf', footage_filter(),
                                      '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-threads', '2', '-'], stdout=subprocess.PIPE)
        self.index = -1
        self.image = None

    def frame(self, index):
        if index < self.index:
            raise ValueError('Recording would seek backwards')
        count = LEFT[2] * LEFT[3] * 3
        while self.index < index:
            data = self.proc.stdout.read(count)
            if len(data) != count:
                raise ValueError(f'Recording ended before frame {index}')
            self.image = Image.frombytes('RGB', LEFT[2:], data)
            self.index += 1
        return self.image

    def close(self):
        if self.proc.poll() is None:
            self.proc.terminate()
        # Drain any buffered frames while FFmpeg finishes its trailer, avoiding
        # an expected early stop being reported as a broken output pipe.
        self.proc.communicate()


def contact_sheet(samples, label_font, caption=lambda t: f'{t:.1f}s'):
    """Frames at half size, two to a row, each captioned beneath."""
    tile = (W // 2, H // 2)
    sheet = Image.new('RGB', (W, (tile[1] + 25) * math.ceil(len(samples) / 2)), BG)
    for i, (t, frame) in enumerate(samples):
        x, y = (i % 2) * tile[0], (i // 2) * (tile[1] + 25)
        sheet.paste(frame.resize(tile, Image.Resampling.LANCZOS), (x, y))
        ImageDraw.Draw(sheet).text((x + 12, y + tile[1] + 3), caption(t), font=label_font, fill=INK)
    return sheet


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('source', type=Path)
    parser.add_argument('edit', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--fps', type=int, default=30)
    parser.add_argument('--preview', action='store_true', help='Render a contact sheet only')
    args = parser.parse_args()
    source = load_source(args.source)
    edit = json.loads(args.edit.read_text())
    events = compile_events(source, edit)
    renderer = Renderer(source, edit, events)
    for event in events:
        renderer.card(event)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    video = source['root'] / edit.get('recording', 'third_person.mp4')
    reader = VideoReader(video)
    poster_time = edit.get('poster_time', 0)
    if not 0 <= poster_time < edit['duration']:
        raise ValueError('Poster time must be inside the video')
    sample_times = sorted(set(edit.get('review_times', [i * edit['duration'] / 10 for i in range(10)]) + [poster_time]))
    samples = []
    encoder = None
    try:
        if args.preview:
            for t in sample_times:
                sim = renderer.state(t)[3]
                frame = renderer.frame(t, reader.frame(source_frame(source, sim)))
                samples.append((t, frame))
        else:
            encoder = subprocess.Popen(['ffmpeg', '-y', '-v', 'error', '-f', 'rawvideo', '-pix_fmt', 'rgb24',
                                        '-s', f'{W}x{H}', '-r', str(args.fps), '-i', '-', '-an', '-c:v', 'libx264',
                                        '-preset', 'fast', '-crf', '19', '-pix_fmt', 'yuv420p', '-threads', '4',
                                        '-movflags', '+faststart', str(args.output)], stdin=subprocess.PIPE)
            sample_indices = {round(t * args.fps): t for t in sample_times}
            for index in range(round(edit['duration'] * args.fps)):
                t = index / args.fps
                sim = renderer.state(t)[3]
                frame = renderer.frame(t, reader.frame(source_frame(source, sim)))
                encoder.stdin.write(frame.tobytes())
                if index in sample_indices:
                    samples.append((t, frame.copy()))
                if index % (args.fps * 5) == 0:
                    print(f'Rendered {t:.0f}/{edit["duration"]:.0f}s', flush=True)
            encoder.stdin.close()
            if encoder.wait() != 0:
                raise RuntimeError('Video encoder failed')
    finally:
        reader.close()
        if encoder and encoder.poll() is None:
            encoder.terminate(); encoder.wait()
    contact_sheet(samples, renderer.small).save(args.output.with_suffix('.contact.jpg'), quality=92)
    if samples:
        min(samples, key=lambda sample: abs(sample[0] - poster_time))[1].save(args.output.with_suffix('.poster.jpg'), quality=95)
    provenance = dict(schema='kinex/session-video/1', source_session=source['export'].name,
                      source_session_sha256=sha256(source['export']), recording=video.name, recording_sha256=sha256(video),
                      frames_sha256=sha256(source['root'] / 'frames.jsonl'), edit_sha256=sha256(args.edit),
                      duration_s=edit['duration'], fps=args.fps, dimensions=[W, H], source_clock=source['recording']['clock'],
                      layout=dict(module='session_layout', footage_box=list(FOOTAGE_BOX), footage_filter=footage_filter()),
                      fonts={p.name: sha256(p) for p in [SANS, BOLD, MONO, MONO_BOLD]},
                      notes=['Edited replay, not a live connection. Original public text and tool code excerpts; omitted calls are not replayed.',
                             'Character streaming is reconstructed: the export does not contain token arrival times.',
                             'Video frames mapped through frames.jsonl; explicit piecewise speed maps interpolate measured scene-clock endpoints.',
                             'Provenance speeds are source-clock seconds per output second, not agent wall-clock acceleration; zero denotes a held frame.',
                             'Scene clock holds while code streams. At explicit cuts, both panels jump to the same recorded stage.',
                             'The recording fills a 16:9 box; a recording of another aspect is cut equally from both sides of its longer dimension.',
                             'Embedded camera images are checksum-verified source bytes, scaled only for layout.',
                             'No source code was executed and no robot or simulator was controlled.'], events=events)
    provenance['device_map'] = edit.get('device_map')
    provenance['source_review'] = edit.get('source_review')
    provenance['presentation'] = dict(metadata='Once in the title subtitle', status='Autonomy | retained source elapsed / total | short action', export_clock=False, speed_multiplier=False, robot_label=edit.get('robot_label'), status_overlay=edit.get('status_overlay'))
    provenance['environment'] = 'Simulator' if source['recording']['clock'] == 'simulation' else edit.get('environment', 'not recorded')
    args.output.with_suffix('.provenance.json').write_text(json.dumps(provenance, ensure_ascii=False, indent=2))
    print(f'Validated {len(events)} events; duration {edit["duration"]}s', flush=True)


if __name__ == '__main__':
    main()
