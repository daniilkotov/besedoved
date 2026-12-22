#!/usr/bin/env python3
"""Capture an interview or work meeting and expose finalized transcript blocks as JSONL."""

import argparse
from array import array
import base64
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave


HERE = Path(__file__).resolve().parent
SESSIONS = HERE / 'sessions'
WORK = HERE / 'Work'
LIVE_QUESTION_POLICY = 'verified_preview'
RATE = 16000
BYTES_PER_SAMPLE = 2
PREFLIGHT_AUDIO = HERE / 'preflight-ru.wav'
PREFLIGHT_MAX_AGE = 24 * 60 * 60


def append_json(path, value):
    with path.open('a', encoding='utf-8') as output:
        output.write(json.dumps(value, ensure_ascii=False, separators=(',', ':')) + '\n')


def event(session, kind, **details):
    row = {'kind': kind, 'at': datetime.now(timezone.utc).isoformat(), **details}
    append_json(session / 'events.jsonl', row)
    print(json.dumps(row, ensure_ascii=False), flush=True)


class Windows:
    def __init__(self, seconds, lag_samples=RATE, first_seconds=None):
        self.size = RATE * seconds
        self.first_size = RATE * (first_seconds or seconds)
        self.lag_samples = lag_samples
        self.pending = {}
        self.next_index = 0

    def start_sample(self, index):
        return 0 if index == 0 else self.first_size + (index - 1) * self.size

    def index_at(self, sample):
        return 0 if sample < self.first_size else 1 + (sample - self.first_size) // self.size

    def add(self, source, seconds, data):
        if len(data) % BYTES_PER_SAMPLE:
            raise RuntimeError('размер пакета звука не кратен размеру отсчёта')
        sample = round(seconds * RATE)
        boundary = self.start_sample(self.next_index)
        if sample < boundary:
            skip = boundary - sample
            data = data[skip * BYTES_PER_SAMPLE:]
            sample += skip
        while data:
            index = self.index_at(sample)
            local = sample - self.start_sample(index)
            count = min(len(data) // BYTES_PER_SAMPLE, self.start_sample(index + 1) - sample)
            width = count * BYTES_PER_SAMPLE
            tracks = self.pending.setdefault(index, {})
            track = tracks.setdefault(source, bytearray())
            left = local * BYTES_PER_SAMPLE
            right = left + width
            if right > len(track):
                track.extend(bytes(right - len(track)))
            track[left:right] = data[:width]
            data = data[width:]
            sample += count
        yield from self.flush_until(self.index_at(max(0, sample - self.lag_samples)))

    def flush_until(self, limit):
        while self.next_index < limit:
            index = self.next_index
            self.next_index += 1
            tracks = self.pending.pop(index, {})
            if tracks:
                yield index, tracks

    def finish(self):
        yield from self.flush_until(max(self.pending, default=-1) + 1)


class SpeechWindows:
    """Release PCM at a speech pause, with a bounded window for continuous audio."""

    step = RATE // 50
    quiet = 17 * step
    minimum = 2 * RATE
    maximum = 7 * RATE
    speech_level = 110

    def __init__(self, sources):
        self.sources = sources
        self.ends = {}
        self.tracks = {}
        self.boundaries = [0]
        self.scanned = 0
        self.last_voice = None
        self.latest_voice = None

    def start_sample(self, index):
        return self.boundaries[index]

    def add(self, source, seconds, data):
        if len(data) % BYTES_PER_SAMPLE:
            raise RuntimeError('размер пакета звука не кратен размеру отсчёта')
        start = self.boundaries[-1]
        sample = round(seconds * RATE)
        skip = max(0, start - sample)
        data = data[skip * BYTES_PER_SAMPLE:]
        sample += skip
        if not data:
            return
        left = (sample - start) * BYTES_PER_SAMPLE
        right = left + len(data)
        track = self.tracks.setdefault(source, bytearray())
        if right > len(track):
            track.extend(bytes(right - len(track)))
        track[left:right] = data
        self.ends[source] = max(self.ends.get(source, 0), sample + len(data) // BYTES_PER_SAMPLE)

        latest = max(self.ends.values())
        synchronized = min(self.ends.get(name, 0) for name in self.sources)
        # Use both tracks' sample clocks. A stalled track cannot hold the other forever.
        stable = max(synchronized, latest - RATE)
        while self.scanned + self.step <= stable:
            self.scanned += self.step
            offset = (self.scanned - self.boundaries[-1]) * BYTES_PER_SAMPLE
            frame_bytes = self.step * BYTES_PER_SAMPLE
            if any(sum(map(abs, array('h', track[offset - frame_bytes:offset]))) >= self.speech_level * self.step
                   for track in self.tracks.values()):
                self.last_voice = self.scanned
                self.latest_voice = self.scanned
            elapsed = self.scanned - self.boundaries[-1]
            pause = self.last_voice is not None and self.scanned - self.last_voice >= self.quiet
            if elapsed >= self.maximum or (elapsed >= self.minimum and pause):
                yield self.cut(self.scanned)

    def cut(self, end):
        offset = (end - self.boundaries[-1]) * BYTES_PER_SAMPLE
        tracks = {name: track[:offset] for name, track in self.tracks.items() if track[:offset]}
        for track in self.tracks.values():
            del track[:offset]
        index = len(self.boundaries) - 1
        self.boundaries.append(end)
        self.last_voice = None
        return index, tracks

    def finish(self):
        end = max(self.ends.values(), default=0)
        if end > self.boundaries[-1]:
            yield self.cut(end)

    def speech_state(self):
        return {'speaking': self.latest_voice is not None and self.scanned - self.latest_voice < self.quiet,
                'last_voice_ms': round(1000 * self.latest_voice / RATE) if self.latest_voice is not None else None}


def compile_capture(directory):
    plist = directory / 'Info.plist'
    plist.write_text('''<?xml version="1.0" encoding="UTF-8"?>
<plist version="1.0"><dict>
<key>CFBundleIdentifier</key><string>local.besedoved.audio</string>
<key>CFBundleName</key><string>Беседовед</string>
<key>NSMicrophoneUsageDescription</key><string>Расшифровка интервью по команде интервьюера.</string>
<key>NSAudioCaptureUsageDescription</key><string>Захват звука выбранного приложения звонка для расшифровки.</string>
</dict></plist>''', encoding='utf-8')
    binary = directory / 'capture'
    subprocess.run(['/usr/bin/swiftc', '-module-cache-path', str(directory / 'modules'),
                    '-Xlinker', '-sectcreate', '-Xlinker', '__TEXT', '-Xlinker', '__info_plist',
                    '-Xlinker', str(plist), str(HERE / 'capture.swift'), '-o', str(binary)],
                   check=True, timeout=55)
    return binary


def transcriber_command():
    custom = os.getenv('BESEDOVED_TRANSCRIBER_DIR')
    launcher = Path.home() / '.local/share/transcriber/run.py'
    if not custom and launcher.is_file():
        return ['/usr/bin/python3', str(launcher), 'transcribe']
    if custom:
        directory = Path(custom).expanduser().resolve()
    else:
        managed = Path.home() / '.local/share/besedoved/transcriber'
        selected = managed / 'current'
        if selected.is_file():
            tag = selected.read_text(encoding='utf-8').strip()
            if not re.fullmatch(r'v\d+\.\d+\.\d+', tag):
                raise RuntimeError('не удалось прочитать выбранную версию transcriber, повтори install.py')
            directory = managed / tag / 'skills' / 'transcriber'
        else:
            directory = Path.home() / '.local/share/transcriber-skill/skills/transcriber'
    python = directory / '.venv/bin/python'
    script = directory / 'scripts/transcribe.py'
    if not python.is_file() or not script.is_file():
        raise RuntimeError('запусти install.py по README.md или укажи BESEDOVED_TRANSCRIBER_DIR')
    return [str(python), str(script)]


def transcribe_tracks(scratch, glossary, tracks, *, probe=False, early_text=None):
    inputs = []
    for source, data in tracks.items():
        wav = scratch / f'{source}.wav'
        with wave.open(str(wav), 'wb') as audio:
            audio.setparams((1, BYTES_PER_SAMPLE, RATE, 0, 'NONE', 'not compressed'))
            audio.writeframes(data)
        inputs.append(str(wav))
    output = scratch / 'transcribed'
    command = [*transcriber_command(), *inputs, '--language', 'ru', '--mode', 'fast',
               '--offline', '--no-cache', '--output', str(output), '--glossary-store', str(glossary), '--quiet']
    if probe:
        command.append('--no-learn')
    if early_text is not None:
        command.extend(('--early-text', str(early_text)))
    job = subprocess.run(command, capture_output=True, text=True, timeout=60)
    fragments, errors = {}, {}
    batch_errors = {}
    if job.returncode and len(tracks) > 1:
        try:
            results = json.loads(job.stdout)['results']
            batch_errors = {str(item['input']): item['error'] for item in results
                            if isinstance(item.get('error'), str)}
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
    if len(tracks) == 1:
        locations = list(output.glob('*/segments.json'))
        if (output / 'segments.json').is_file():
            locations.append(output / 'segments.json')
    for source in tracks:
        result = output / source / 'segments.json'
        if len(tracks) == 1 and len(locations) == 1:
            result = locations[0]
        try:
            segments = json.loads(result.read_text(encoding='utf-8'))['readable']
            if not isinstance(segments, list) or any(not isinstance(item, dict) or
                    not isinstance(item.get('text'), str) or
                    not all(isinstance(item.get(key), (int, float)) and math.isfinite(item[key])
                            for key in ('start', 'end'))
                    for item in segments):
                raise ValueError('invalid segments')
            fragments[source] = segments
        except (OSError, ValueError, KeyError, TypeError):
            pass
        if source in fragments and not (probe and job.returncode):
            continue
        message = batch_errors.get(str(scratch / f'{source}.wav'), job.stderr)
        if any(phrase in message for phrase in ('Operation not permitted', 'Permission denied')):
            errors[source] = 'нет доступа к служебным данным локального transcriber; проверь разрешение запуска'
        elif any(phrase in message for phrase in ('is not in the subpath', 'must be inside a project/task',
                                                  'requires an existing top-level Workspace')):
            errors[source] = 'локальный launcher transcriber требует папку внутри проекта Workspace'
        elif job.returncode:
            errors[source] = f'transcriber завершился с кодом {job.returncode} для дорожки {source}'
            if probe and message.strip():
                errors[source] += f': {message.strip().splitlines()[-1][:400]}'
        else:
            errors[source] = f'в результате дорожки {source} отсутствует корректный segments.json'
    return fragments, errors


def preflight(directory, source):
    """Exercise the actual offline recognizer with no microphone or screen access."""
    sources = ('mic',) if source == 'room' else ('mic', 'call')
    if not directory.resolve().is_relative_to(HERE):
        raise RuntimeError('папка проверки распознавателя должна находиться внутри проекта Беседоведа')
    directory.mkdir(parents=True, exist_ok=True)
    with wave.open(str(PREFLIGHT_AUDIO)) as fixture:
        if (fixture.getframerate(), fixture.getnchannels(), fixture.getsampwidth()) != (RATE, 1, BYTES_PER_SAMPLE):
            raise RuntimeError('неподдерживаемый формат тестовой фразы Беседоведа')
        audio = fixture.readframes(fixture.getnframes())
    with tempfile.TemporaryDirectory(prefix='preflight-', dir=directory) as name:
        scratch = Path(name)
        try:
            found, errors = transcribe_tracks(scratch, scratch / 'glossary.yaml',
                                              dict.fromkeys(sources, audio), probe=True)
        except subprocess.TimeoutExpired as error:
            raise RuntimeError('transcriber не ответил за 60 с; проверь, не занят ли он другой расшифровкой') from error
    for channel in sources:
        if channel not in errors and not any(item['text'].strip() for item in found.get(channel, [])):
            errors[channel] = 'тестовая фраза не распознана'
    if errors:
        raise RuntimeError('Проверка transcriber. ' + '. '.join(f'{key} — {value}' for key, value in errors.items()))
    return sources


def preflight_signature(parent):
    """Identify a reusable check of the installed local launcher and models."""
    try:
        command = transcriber_command()
        if len(command) != 3 or command[-1] != 'transcribe':
            return None
        job = subprocess.run([*command, '--print-paths'], capture_output=True, text=True, check=True, timeout=2)
        paths = json.loads(job.stdout)
        service = paths['environment']
        hub = Path(service['HF_HUB_CACHE'])
        skill = Path(paths['skill'])
        ffmpeg = shutil.which('ffmpeg', path=str(skill / '.venv/bin') + os.pathsep + os.environ.get('PATH', ''))
        if ffmpeg is None or not os.access(paths['cwd'], os.X_OK):
            return None
        with Path(service['TRANSCRIBER_LOCK']).open('r+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with tempfile.TemporaryFile(dir=service['TMPDIR']):
            pass
        models = sorted(path for path in hub.glob('models--*/**/*') if not path.is_dir())
        if not models:
            return None
        files = [Path(command[0]), Path(command[1]), Path(paths['python']), Path(ffmpeg),
                 skill / '.venv/pyvenv.cfg', PREFLIGHT_AUDIO, Path(__file__)]
        files += sorted((skill / 'scripts').rglob('*.py'))
        stamps = []
        for path in files + models:
            with path.open('rb') as handle:
                info = os.fstat(handle.fileno())
            stamps.append((str(path), info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
        environment = sorted((key, value) for key, value in os.environ.items()
                             if key.startswith(('TRANSCRIBER_', 'PYTHON', 'DYLD_')))
        identity = parent.stat()
        state = [str(HERE), str(parent), identity.st_dev, identity.st_ino, paths, stamps, environment]
        return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, subprocess.SubprocessError):
        return None


def verified_preflight(directory, source, *, parent, refresh=False):
    if not directory.resolve().is_relative_to(HERE):
        raise RuntimeError('папка проверки распознавателя должна находиться внутри проекта Беседоведа')
    tracks = ('mic',) if source == 'room' else ('mic', 'call')
    stamp = parent / ('.preflight-mic.json' if source == 'room' else '.preflight-call.json')
    if not refresh:
        try:
            saved = json.loads(stamp.read_text(encoding='utf-8'))
            if 0 <= time.time() - saved['checked_at'] < PREFLIGHT_MAX_AGE:
                signature = preflight_signature(parent)
                if signature is not None and signature == saved['signature']:
                    return tracks, True
        except (OSError, ValueError, TypeError, KeyError):
            pass
    try:
        stamp.unlink(missing_ok=True)
    except OSError:
        pass
    tracks = preflight(directory, source)
    signature = preflight_signature(parent)
    if signature is not None:
        try:
            save_json(stamp, {'checked_at': time.time(), 'signature': signature})
        except OSError:
            pass
    return tracks, False


def watch_asr_preview(path, session, index, start, stop, source, finished):
    while not finished.wait(.04):
        if not path.is_file():
            continue
        text = path.read_text(encoding='utf-8').strip()
        if text:
            save_json(session / 'asr-preview.json', {'seq': index + 1, 'segments': [
                {'source': source, 'start': start, 'end': stop, 'text': text},
            ]})
            return


def recognize(session, index, start, stop, tracks, audio_epoch, *, preview=False):
    tracks = {source: data for source, data in tracks.items() if len(data) >= RATE and any(data)}
    if not tracks:
        return
    fragments = []
    started = time.monotonic()
    published = None
    try:
        with tempfile.TemporaryDirectory(prefix='audio-', dir=session) as name:
            scratch = Path(name)
            if preview and len(tracks) == 1:
                early_text = scratch / 'primary.txt'
                finished = threading.Event()
                watcher = threading.Thread(target=watch_asr_preview,
                                           args=(early_text, session, index, start, stop, next(iter(tracks)), finished))
                watcher.start()
                try:
                    found, errors = transcribe_tracks(scratch, session / 'glossary.yaml', tracks, early_text=early_text)
                finally:
                    finished.set()
                    watcher.join()
                    path = session / 'asr-preview.json'
                    if path.is_file():
                        published = json.loads(path.read_text(encoding='utf-8'))
            else:
                found, errors = transcribe_tracks(scratch, session / 'glossary.yaml', tracks)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        found, errors = {}, dict.fromkeys(tracks, type(error).__name__)
    for source, segments in found.items():
        for segment in segments:
            if segment['text'].strip():
                fragments.append({'source': source,
                                  'start': round(start + segment['start'], 2),
                                  'end': round(start + segment['end'], 2),
                                  'text': segment['text'].strip()})
    gaps = list(errors)
    if gaps:
        for filename in ('.preflight-mic.json', '.preflight-call.json'):
            try:
                (session.parent / filename).unlink(missing_ok=True)
            except OSError:
                pass
    decode_ms = round((time.monotonic() - started) * 1000)
    if fragments or gaps or (published is not None and published['seq'] == index + 1):
        end = max((segment['end'] for segment in fragments), default=stop)
        elapsed = time.monotonic() - audio_epoch
        recognition_delay = max(0, round((elapsed - end) * 1000))
        append_json(session / 'transcript.jsonl', {
            'kind': 'block', 'seq': index + 1, 'start': start,
            'text_ready_at': datetime.now(timezone.utc).isoformat(),
            'segments': sorted(fragments, key=lambda item: item['start']), 'gaps': gaps,
        })
        event(session, 'block', seq=index + 1, segments=len(fragments), gaps=gaps,
              errors=errors, recognition_delay_ms=recognition_delay, since_audio_start_ms=round(elapsed * 1000))
    levels = {}
    for source, data in tracks.items():
        peak = max(map(abs, array('h', data)))
        levels[source] = {'buffer_ms': round(len(data) * 1000 / (BYTES_PER_SAMPLE * RATE)),
                          'peak_dbfs': round(20 * math.log10(max(peak, 1) / 32768), 1),
                          'segments': sum(fragment['source'] == source for fragment in fragments)}
    event(session, 'asr_window', seq=index + 1, tracks=levels, transcriber_ms=decode_ms,
          audio_through_ms=round(1000 * stop), gaps=gaps)


def read_capture(process, packets):
    try:
        for line in process.stdout:
            packets.put(json.loads(line))
    except (OSError, ValueError):
        packets.put({'kind': 'error'})
    finally:
        packets.put({'kind': 'eof'})


def finalized_rows(path):
    if path.is_file():
        with path.open(encoding='utf-8') as handle:
            for line in handle:
                if line.endswith('\n'):
                    yield json.loads(line)


def save_json(path, data):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as temp:
        try:
            json.dump(data, temp, ensure_ascii=False)
            temp.close()
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def asr_preview(session, latest, track=None):
    path = session / 'asr-preview.json'
    if not path.is_file():
        return None
    preview = json.loads(path.read_text(encoding='utf-8'))
    if preview['seq'] <= latest or (track is not None and preview['segments'][0]['source'] != track):
        return None
    return preview


def question_context(session, blocks):
    preview = asr_preview(session, blocks[-1]['seq'] if blocks else 0)
    current = [*blocks, preview] if preview is not None else blocks
    sources = []
    for block in current:
        turns = []
        for segment in block['segments']:
            source = segment['source']
            text = ' '.join(segment['text'].split())
            if turns and turns[-1][0] == source:
                turns[-1] = (source, turns[-1][1] + ' ' + text)
            else:
                turns.append((source, text))
        sources.append((block['seq'], tuple(turns)))
    return tuple(sources), [segment for block in current for segment in block['segments']], preview is None


def speech_status(session, events):
    path = session / 'speech-state.json'
    if not path.is_file():
        return None
    state = json.loads(path.read_text(encoding='utf-8'))
    recognized = next((row for row in reversed(events) if row['kind'] == 'asr_window'), {})
    heard_through = recognized.get('audio_through_ms') if not recognized.get('gaps') else None
    last_voice = state['last_voice_ms']
    return {**state, 'can_show_question': not state['speaking'] and
            (last_voice is None or (heard_through is not None and heard_through >= last_voice))}


def read_session(session, after, meeting_context=None, after_visual=0, track=None):
    events = list(finalized_rows(session / 'events.jsonl'))
    started = (session / 'transcript.jsonl').exists()
    status = next((row for row in reversed(events)
                   if row['kind'] in {'preflight', 'permission_check', 'waiting_app', 'waiting_audio',
                                      'ready', 'failed', 'finished'}),
                  {'kind': 'starting' if started else 'prepared'})
    if (session / 'stop.request').exists() and status['kind'] not in {'failed', 'finished'}:
        status = {'kind': 'stopping' if started else 'finished'}
    rows = list(finalized_rows(session / 'transcript.jsonl'))
    blocks = [row for row in rows if row['seq'] > after]
    errors = [{'seq': row['seq'], 'errors': row['errors']} for row in events
              if row['kind'] == 'block' and row['seq'] > after and row.get('errors')]
    if track is not None:
        blocks = [{**row,
                   'segments': [segment for segment in row['segments'] if segment['source'] == track],
                   'gaps': [source for source in row.get('gaps', []) if source == track]}
                  for row in blocks]
        blocks = [row for row in blocks if row['segments'] or row['gaps']]
        errors = [{'seq': row['seq'], 'errors': {track: row['errors'][track]}}
                  for row in errors if track in row['errors']]
    result = {'status': status, 'latest': rows[-1]['seq'] if rows else 0,
              'blocks': blocks[:5], 'more': len(blocks) > 5, 'errors': errors[:5]}
    preview = asr_preview(session, result['latest'], track)
    if preview is not None:
        result['asr_preview'] = preview
    speech = speech_status(session, events)
    if speech is not None:
        result['speech'] = speech
    if meeting_context:
        result['meeting'] = meeting_context
    preparation = session / 'preparation.json'
    details = json.loads(preparation.read_text()) if preparation.is_file() else {}
    if track is None and details.get('screenshots') is not None:
        frames = list(finalized_rows(session / 'visual.jsonl'))
        new_frames = [frame for frame in frames if frame['seq'] > after_visual]
        result.update(visual=new_frames[:5], visual_more=len(new_frames) > 5,
                      visual_latest=frames[-1]['seq'] if frames else 0,
                      visual_status=next((row['status'] for row in reversed(events)
                                          if row['kind'] == 'visual_status'), 'starting'))
    if status['kind'] == 'ready':
        blocks_plan = details.get('agenda')
        if blocks_plan:
            import agenda

            relay_file = session / 'relay-state.json'
            covered = json.loads(relay_file.read_text()).get('covered', []) if relay_file.exists() else []
            ready_at = next((row.get('at') for row in events if row['kind'] == 'ready'), None)
            result['guide'] = agenda.progress(blocks_plan, covered, ready_at)
    return result


def wait_for_read(session, after, meeting_context, after_visual, wait_seconds, track=None, after_preview=0):
    paths = [session / name for name in ('events.jsonl', 'transcript.jsonl', 'visual.jsonl', 'speech-state.json', 'asr-preview.json',
                                        'stop.request')]

    def revisions():
        stamps = []
        for path in paths:
            try:
                stat = path.stat()
                stamps.append((stat.st_mtime_ns, stat.st_size))
            except FileNotFoundError:
                stamps.append(None)
        return stamps

    deadline = time.monotonic() + wait_seconds
    revision = None
    initial_status = None
    initial_can_show = None
    while True:
        current = revisions()
        if current != revision:
            revision = current
            result = read_session(session, after, meeting_context, after_visual, track)
            status = result['status']['kind']
            can_show = result.get('speech', {}).get('can_show_question')
            if (result['blocks'] or result.get('visual') or status in {'prepared', 'stopping', 'failed', 'finished'}
                    or result.get('asr_preview', {}).get('seq', 0) > after_preview
                    or (initial_status is not None and status != initial_status)
                    or (initial_can_show is not None and can_show != initial_can_show)):
                return result
            initial_status = status
            initial_can_show = can_show
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return result
        time.sleep(min(0.05, remaining))


def mark_hint_sent(session, sequence):
    after_sending = datetime.now(timezone.utc)
    block = next((row for row in finalized_rows(session / 'transcript.jsonl') if row['seq'] == sequence), None)
    if not block or not block.get('segments'):
        raise ValueError('укажи существующий блок с текстом, по которому дана подсказка')
    ready_at = block.get('text_ready_at')
    elapsed = round((after_sending - datetime.fromisoformat(ready_at)).total_seconds() * 1000) if ready_at else None
    event(session, 'hint_sent', seq=sequence, marked_at=after_sending.isoformat(), since_text_ready_ms=elapsed)


def relay_state(session, update):
    state_path = session / 'relay-state.json'
    with (session / 'relay-state.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = json.loads(state_path.read_text()) if state_path.exists() else {
            'revision': 0, 'sharing': False, 'main': 0, 'targets': [],
        }
        if update is None:
            print(json.dumps(state, ensure_ascii=False))
            return
        if not isinstance(update, dict) or update.get('revision') != state['revision']:
            raise RuntimeError('состояние доставки уже изменилось; перечитай его перед следующим проходом')
        if update.get('sharing') is not state['sharing'] or update.get('targets') != state['targets']:
            raise RuntimeError('поля дополнительных чатов сохранены только для истории')
        if type(update.get('main')) is not int or update['main'] < state['main']:
            raise RuntimeError('позиция основного чата не может отступать')
        visual = update.get('visual', 0)
        if type(visual) is not int or visual < state.get('visual', 0):
            raise RuntimeError('позиция скриншотов не может отступать')
        if visual != state.get('visual', 0):
            latest_visual = max((row['seq'] for row in finalized_rows(session / 'visual.jsonl')), default=0)
            if visual > latest_visual:
                raise RuntimeError('нельзя отметить ещё не сохранённый кадр')
        covered = update.get('covered', [])
        if not isinstance(covered, list) or any(not isinstance(item, str) for item in covered):
            raise RuntimeError('укажи идентификаторы уже пройденных вопросов')
        if covered != state.get('covered', []):
            preparation = json.loads((session / 'preparation.json').read_text())
            valid = {question['id'] for block in preparation.get('agenda', []) for question in block['questions']}
            if set(state.get('covered', [])) - set(covered) or set(covered) - valid:
                raise RuntimeError('нельзя удалить пройденный вопрос или отметить вопрос вне плана')
        update['revision'] += 1
        save_json(state_path, update)
        print(json.dumps(update, ensure_ascii=False))


def save_screenshot_event(session, packet):
    name = packet['file']
    if not re.fullmatch(r'frame-[0-9]{4}\.jpg', name):
        raise ValueError('недопустимое имя кадра')
    path = session / 'screenshots' / name
    if not path.is_file() or path.is_symlink():
        raise ValueError('файл кадра не сохранился')
    start = packet['start']
    lines = packet.get('text', [])
    if (not isinstance(start, (int, float)) or not math.isfinite(start) or start < 0 or
            not isinstance(lines, list) or any(not isinstance(line, str) for line in lines)):
        raise ValueError('неверные данные кадра')
    seq = int(name.removeprefix('frame-').removesuffix('.jpg'))
    ocr_failed = 'text' not in packet
    append_json(session / 'visual.jsonl', {'seq': seq, 'start': round(start, 2),
                                          'file': f'screenshots/{name}', 'text': lines, 'ocr_failed': ocr_failed})
    event(session, 'screenshot', seq=seq, ocr_failed=ocr_failed)


def submit_window(worker, session, windows, index, tracks, audio_epoch):
    start = windows.start_sample(index) / RATE
    stop = windows.start_sample(index + 1) / RATE
    return worker.submit(recognize, session, index, start, stop, tracks, audio_epoch)


def take_speech_batch(windows, queued):
    """Join adjacent waiting windows without shifting either track's timestamps."""
    first = queued[0][0]
    start = windows.start_sample(first)
    end = start
    count = 0
    combined = {}
    for index, tracks in queued:
        boundary = windows.start_sample(index + 1)
        if count and boundary - start > 14 * RATE:
            break
        offset = (windows.start_sample(index) - start) * BYTES_PER_SAMPLE
        for source, data in tracks.items():
            target = combined.setdefault(source, bytearray())
            target.extend(bytes(offset - len(target)))
            target.extend(data)
        end = boundary
        count += 1
    del queued[:count]
    return first, start / RATE, end / RATE, combined


def capture_binary():
    digest = hashlib.sha256((HERE / 'capture.swift').read_bytes()).hexdigest()[:12]
    cache = Path('/private/tmp') / f'besedoved-release-{os.getuid()}-{digest}'
    cache.mkdir(mode=0o700, exist_ok=True)
    if cache.is_symlink() or cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o077:
        raise RuntimeError('локальный каталог сборки не принадлежит текущему пользователю или доступен другим')
    binary = cache / 'capture'
    if not binary.is_file():
        with (cache / 'build.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if not binary.is_file():
                with tempfile.TemporaryDirectory(prefix='besedoved-build-') as name:
                    os.replace(compile_capture(Path(name)), binary)
    return binary


def capture(session, source, minutes, seconds, screenshots=None, *, first_seconds=None, wait_minutes=0, binary=None,
            speech_windows=False):
    stop = session / 'stop.request'
    if stop.is_file():
        return
    required = {'mic'} if source == 'room' else {'mic', 'call'}
    windows = SpeechWindows(required) if speech_windows else Windows(
        seconds, lag_samples=0 if source == 'room' else RATE, first_seconds=first_seconds)
    if binary is None:
        binary = capture_binary()
    if stop.is_file():
        return
    command = [str(binary), source, str(minutes * 60), str(wait_minutes * 60)]
    if screenshots is not None:
        directory = session / 'screenshots'
        directory.mkdir(mode=0o700)
        command.extend([str(directory), screenshots.get('window_title', '')])
    event(session, 'permission_check', source=source)
    with (session / 'capture.log').open('w', encoding='utf-8') as log:
        with subprocess.Popen(command, stdout=subprocess.PIPE,
                              stderr=log, text=True) as process:
            packets = queue.Queue(maxsize=800)
            reader = threading.Thread(target=read_capture, args=(process, packets), daemon=True)
            reader.start()
            pending = []
            waiting = []
            stopping = False
            audio_epoch = None
            received_sources = set()
            speaking = None
            with ThreadPoolExecutor(max_workers=1) as worker:
                def dispatch_speech():
                    if pending and pending[0].done():
                        pending.pop(0).result()
                    if waiting and not pending:
                        index, start, end, tracks = take_speech_batch(windows, waiting)
                        pending.append(worker.submit(recognize, session, index, start, end, tracks, audio_epoch,
                                                     preview=True))

                try:
                    while True:
                        if stop.is_file() and not stopping:
                            stopping = True
                            if process.poll() is None:
                                process.terminate()
                        try:
                            packet = packets.get(timeout=.5)
                        except queue.Empty:
                            if speech_windows:
                                dispatch_speech()
                            continue
                        if packet['kind'] == 'eof':
                            break
                        if packet['kind'] == 'error':
                            raise RuntimeError('повреждён поток аудиовхода')
                        if packet['kind'] == 'waiting_app':
                            event(session, 'waiting_app', source=source, timeout_minutes=wait_minutes)
                            continue
                        if packet['kind'] == 'visual_status':
                            event(session, 'visual_status', status=packet['status'])
                            continue
                        if packet['kind'] == 'screenshot':
                            if screenshots is None:
                                continue
                            try:
                                save_screenshot_event(session, packet)
                            except (OSError, ValueError, KeyError, TypeError) as error:
                                event(session, 'visual_status', status='frame_not_saved', error=type(error).__name__)
                            continue
                        if packet['kind'] == 'ready':
                            if not required <= received_sources:
                                event(session, 'waiting_audio', source=source,
                                      received=sorted(received_sources))
                            continue
                        channel = packet['source']
                        audio = base64.b64decode(packet['pcm'])
                        if audio_epoch is None:
                            duration = len(audio) / (RATE * BYTES_PER_SAMPLE)
                            audio_epoch = time.monotonic() - packet['start'] - duration
                        if channel not in received_sources:
                            received_sources.add(channel)
                            event(session, 'audio_input', source=channel)
                            status = 'ready' if required <= received_sources else 'waiting_audio'
                            event(session, status, source=source, received=sorted(received_sources))
                        for index, tracks in windows.add(channel, packet['start'], audio):
                            if speech_windows:
                                waiting.append((index, tracks))
                                if len(waiting) > 12:
                                    raise RuntimeError('расшифровка отстала: более двенадцати окон в очереди')
                                continue
                            for task in pending:
                                if task.done():
                                    task.result()
                            pending = [task for task in pending if not task.done()]
                            if len(pending) >= 8:
                                raise RuntimeError('расшифровка отстала: восемь окон в очереди')
                            pending.append(submit_window(worker, session, windows, index, tracks, audio_epoch))
                        if speech_windows:
                            status = windows.speech_state()
                            if speaking != status['speaking']:
                                speaking = status['speaking']
                                save_json(session / 'speech-state.json', status)
                            dispatch_speech()
                finally:
                    if process.poll() is None:
                        process.terminate()
                    if speech_windows:
                        waiting.extend(windows.finish())
                        while waiting or pending:
                            dispatch_speech()
                            if pending:
                                pending[0].result()
                    else:
                        for index, tracks in windows.finish():
                            pending.append(submit_window(worker, session, windows, index, tracks, audio_epoch))
                        for task in pending:
                            task.result()
            if process.wait(timeout=5) != 0 and not stopping:
                messages = (session / 'capture.log').read_text(encoding='utf-8', errors='replace').splitlines()
                raise RuntimeError(messages[-1] if messages else 'звук недоступен или захват прерван')
            if required - received_sources and not stopping:
                raise RuntimeError('не получены аудиоданные: ' + ', '.join(sorted(required - received_sources)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--meeting-task-file', help='абсолютный путь к Markdown-файлу задачи внутри Work/')
    commands = parser.add_subparsers(dest='command', required=True)
    check = commands.add_parser('check', help='проверить transcriber на искусственной фразе без записи')
    check.add_argument('--source', required=True, help='room либо bundle ID приложения звонка')
    prepare = commands.add_parser('prepare')
    prepare.add_argument('id')
    prepare.add_argument('--source', required=True, help='room либо bundle ID приложения звонка')
    start = commands.add_parser('start')
    start.add_argument('id')
    start.add_argument('--source', required=True, help='room либо bundle ID приложения звонка')
    start.add_argument('--minutes', type=int, choices=range(1, 121), metavar='1–120')
    start.add_argument('--window', type=int, choices=range(8, 46), metavar='8–45')
    start.add_argument('--first-window', type=int, choices=range(8, 46), metavar='8–45',
                       help='длина первого окна для замера задержки')
    start.add_argument('--wait-for-call', type=int, choices=range(0, 61), metavar='0–60',
                       help='сколько минут ждать открытия приложения, для звонков по умолчанию 15')
    for command in (prepare, start):
        command.add_argument('--task-title')
        command.add_argument('--meeting-title')
        command.add_argument('--meeting-date')
        command.add_argument('--consent-confirmed', required=True, action='store_true',
                             help='подтверждено согласие на запись звука, расшифровку и анализ')
        command.add_argument('--agenda-minutes', type=int, choices=range(1, 121), metavar='1–120')
        command.add_argument('--agenda-json', help='исходные вопросы, сгруппированные в порядке встречи')
        visuals = command.add_mutually_exclusive_group()
        visuals.add_argument('--screenshots', dest='screenshots', action='store_true', default=None,
                             help='включить снимки окна ВКС для рабочей встречи')
        visuals.add_argument('--no-screenshots', dest='screenshots', action='store_false', default=None,
                             help='записать рабочий видеозвонок только со звуком')
        command.add_argument('--screenshots-consent-confirmed', action='store_true',
                             help='подтверждено отдельное согласие на захват и анализ снимков окна')
        command.add_argument('--window-title', help='точный заголовок окна ВКС для скриншотов')
    commands.add_parser('stop').add_argument('id')
    read = commands.add_parser('read')
    read.add_argument('id')
    read.add_argument('--after', type=int, default=0)
    read.add_argument('--after-visual', type=int, default=0)
    read.add_argument('--after-preview', type=int, default=0, help='не повторять черновую расшифровку до этого блока')
    read.add_argument('--wait', type=int, choices=range(0, 11), default=0, metavar='0–10',
                      help='ждать следующего блока до указанного числа секунд')
    read.add_argument('--track', choices=('call', 'mic'),
                      help='показать только звук звонка или микрофона')
    hint = commands.add_parser('hint-sent', help='отметить отправку подсказки по сохранённому блоку')
    hint.add_argument('id')
    hint.add_argument('--block', type=int, required=True)
    commands.add_parser('timeline', help='собрать расшифровку с кадрами после остановки').add_argument('id')
    state = commands.add_parser('relay-state')
    state.add_argument('id')
    state.add_argument('--update', help='новое состояние с текущей revision в JSON')
    finalize = commands.add_parser('finalize')
    finalize.add_argument('id')
    finalize.add_argument('--minutes-json', required=True, help='решения, задачи и открытые вопросы с номерами фрагментов')
    arguments = parser.parse_args()
    os.umask(0o077)
    if arguments.command in {'check', 'prepare', 'start'}:
        if arguments.source != 'room' and not re.fullmatch(r'([\w-]+\.)+[\w-]+', arguments.source):
            parser.error('укажи room или bundle ID приложения звонка')
    if arguments.command == 'check':
        directory = SESSIONS
        try:
            if arguments.meeting_task_file:
                import meeting

                directory = meeting.sessions_path(meeting.task_path(WORK, arguments.meeting_task_file))
            sources, _ = verified_preflight(directory, arguments.source, parent=directory, refresh=True)
        except (OSError, RuntimeError, ValueError, EOFError, wave.Error) as error:
            print(json.dumps({'kind': 'failed', 'error': str(error)}, ensure_ascii=False))
            return 1
        print(json.dumps({'kind': 'preflight_passed', 'tracks': sources}, ensure_ascii=False))
        return 0
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', arguments.id):
        parser.error('идентификатор должен состоять из латиницы, цифр, дефиса и подчёркивания')
    session = SESSIONS / arguments.id
    meeting_context = None
    task = None
    if arguments.meeting_task_file:
        import meeting

        try:
            task = meeting.task_path(WORK, arguments.meeting_task_file)
            session = meeting.sessions_path(task) / arguments.id
            if session.is_symlink():
                raise ValueError('символическая ссылка не может быть сеансом')
            prep_path = session / 'preparation.json'
            if arguments.command == 'prepare' or (arguments.command == 'start' and not prep_path.is_file()):
                title, topic, recorded_on = arguments.task_title, arguments.meeting_title, arguments.meeting_date
                if not all((title, topic, recorded_on)):
                    raise ValueError('укажи --task-title, --meeting-title и --meeting-date')
                meeting_context = meeting.prepare(task, title, topic, recorded_on)
            else:
                details = json.loads(prep_path.read_text())
                meeting_context = details.get('meeting')
                if not meeting_context or meeting_context['task_file'] != str(task):
                    raise ValueError('сеанс привязан к другой задаче')
                if arguments.command == 'start':
                    supplied = {'task_title': arguments.task_title, 'title': arguments.meeting_title,
                                'date': arguments.meeting_date}
                    if any(value is not None and value != meeting_context[key] for key, value in supplied.items()):
                        raise ValueError('данные рабочей встречи отличаются от подготовленного сеанса')
        except (OSError, ValueError) as error:
            parser.error(str(error))
    elif arguments.command in {'prepare', 'start'} and any(
            (arguments.task_title, arguments.meeting_title, arguments.meeting_date)):
        parser.error('для рабочей встречи добавь --meeting-task-file перед подкомандой')

    if arguments.command in {'finalize', 'timeline'}:
        import meeting

        if task is None and arguments.command == 'finalize':
            parser.error('finalize используется только для подготовленной рабочей встречи')
        if not session.is_dir() or session.is_symlink():
            parser.error('сеанс не найден')
        events = list(finalized_rows(session / 'events.jsonl'))
        status = next((row['kind'] for row in reversed(events) if row['kind'] in {'finished', 'failed'}),
                      events[-1]['kind'] if events else 'prepared')
        rows = list(finalized_rows(session / 'transcript.jsonl'))
        frames = list(finalized_rows(session / 'visual.jsonl'))
        try:
            if arguments.command == 'timeline':
                result = meeting.save_timeline(session, meeting_context, rows, status, frames)
            else:
                result = meeting.finalize(session, task, meeting_context, rows, status,
                                          json.loads(arguments.minutes_json), frames)
        except (OSError, ValueError) as error:
            parser.error(str(error))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    if arguments.command in {'stop', 'read', 'relay-state', 'hint-sent'}:
        if not session.is_dir() or session.is_symlink():
            parser.error('сеанс не найден')
        if arguments.command == 'read':
            result = wait_for_read(session, arguments.after, meeting_context, arguments.after_visual,
                                   arguments.wait, arguments.track, arguments.after_preview)
            result['read_at'] = datetime.now(timezone.utc).isoformat()
            print(json.dumps(result, ensure_ascii=False))
        elif arguments.command == 'hint-sent':
            try:
                mark_hint_sent(session, arguments.block)
            except (OSError, ValueError) as error:
                parser.error(str(error))
        elif arguments.command == 'relay-state':
            try:
                relay_state(session, json.loads(arguments.update) if arguments.update else None)
            except (OSError, RuntimeError, ValueError) as error:
                parser.error(str(error))
        else:
            (session / 'stop.request').touch()
        return 0
    preparation = session / 'preparation.json'
    transcript = session / 'transcript.jsonl'
    if session.is_symlink():
        parser.error('символическая ссылка не может быть сеансом')
    already_prepared = arguments.command == 'start' and preparation.is_file()
    details = json.loads(preparation.read_text()) if already_prepared else {'source': arguments.source}
    if meeting_context:
        details['meeting'] = meeting_context
    elif arguments.screenshots or arguments.screenshots_consent_confirmed or arguments.window_title:
        parser.error('скриншоты доступны только для рабочих встреч')
    if bool(arguments.screenshots) != arguments.screenshots_consent_confirmed:
        parser.error('для включения кадров нужны вместе --screenshots и --screenshots-consent-confirmed')
    prepared_screenshots = details.get('screenshots')
    default_screenshots = (isinstance(prepared_screenshots, dict) and
                           prepared_screenshots.get('consent_confirmed') is True)
    screenshots_enabled = meeting_context is not None and (
        default_screenshots if arguments.screenshots is None else arguments.screenshots
    )
    if arguments.source == 'room' and screenshots_enabled:
        parser.error('автоматические скриншоты доступны только для окна ВКС')
    if arguments.window_title and not screenshots_enabled:
        parser.error('--window-title применим, когда включены скриншоты')
    if screenshots_enabled:
        previous_title = prepared_screenshots.get('window_title', '') if default_screenshots else ''
        details['screenshots'] = {'window_title': (arguments.window_title or previous_title).strip(),
                                  'consent_confirmed': True}
    else:
        details.pop('screenshots', None)
    explicit_plan = arguments.agenda_json is not None or arguments.agenda_minutes is not None
    if explicit_plan or (not meeting_context and 'agenda' not in details):
        import agenda

        if meeting_context and not arguments.agenda_json:
            parser.error('для рабочей встречи передай собственный список вопросов через --agenda-json')
        try:
            details['agenda'] = agenda.prepare(arguments.agenda_json, arguments.agenda_minutes)
        except (OSError, ValueError) as error:
            parser.error(str(error))
    if already_prepared:
        if details['source'] != arguments.source:
            parser.error('источник отличается от подготовленного для этого сеанса')
        if meeting_context:
            try:
                meeting.find_task(task.read_text(encoding='utf-8').splitlines(), meeting_context['task_title'])
            except (OSError, ValueError) as error:
                parser.error(str(error))
    else:
        try:
            session.mkdir(parents=True)
        except FileExistsError:
            parser.error('идентификатор уже занят, выбери следующий для нового запуска')
        save_json(session / 'relay-state.json', {
            'revision': 0, 'sharing': False, 'main': 0, 'targets': [],
        })
        save_json(preparation, details)
    if arguments.command == 'prepare':
        return 0
    if (session / 'stop.request').exists():
        parser.error('сеанс уже остановлен, выбери следующий для нового запуска')
    try:
        transcript.touch(exist_ok=False)
    except FileExistsError:
        parser.error('захват для этого сеанса уже запускался')
    if already_prepared:
        save_json(preparation, details)
    window = arguments.window or (18 if meeting_context else 10 if arguments.source == 'room' else 14)
    planned_minutes = details['agenda'][-1]['end'] // 60 if details.get('agenda') else 0
    minutes = arguments.minutes or min(120, max(60, planned_minutes + 5))
    wait_minutes = arguments.wait_for_call
    if wait_minutes is None:
        wait_minutes = 0 if arguments.source == 'room' else 15
    screenshots = details.get('screenshots')
    binary = None
    if not (session / 'stop.request').is_file():
        with ThreadPoolExecutor(max_workers=1) as builder:
            build = builder.submit(capture_binary)
            started_at = time.monotonic()
            try:
                event(session, 'preflight', source=arguments.source)
                sources, cached = verified_preflight(session, arguments.source, parent=session.parent)
                event(session, 'preflight_passed', tracks=sources, cached=cached,
                      elapsed_ms=round((time.monotonic() - started_at) * 1000))
            except (OSError, RuntimeError, EOFError, wave.Error) as error:
                build.cancel()
                transcript.unlink()
                event(session, 'failed', stage='preflight', error=str(error))
                return 1
            if not (session / 'stop.request').is_file():
                try:
                    binary = build.result()
                except (OSError, RuntimeError, subprocess.SubprocessError) as error:
                    transcript.unlink()
                    event(session, 'failed', stage='capture_build', error=str(error))
                    return 1
    try:
        capture(session, arguments.source, minutes, window, screenshots, first_seconds=arguments.first_window,
                wait_minutes=wait_minutes, binary=binary,
                speech_windows=arguments.window is None and arguments.first_window is None)
    except (OSError, RuntimeError, subprocess.SubprocessError) as error:
        event(session, 'failed', error=str(error))
        return 1
    if screenshots is not None:
        import meeting

        try:
            meeting.save_timeline(session, meeting_context, list(finalized_rows(transcript)), 'finished',
                                  list(finalized_rows(session / 'visual.jsonl')))
        except (OSError, ValueError) as error:
            event(session, 'timeline_error', error=str(error))
    try:
        stop_elapsed_ms = max(0, round((time.time() - (session / 'stop.request').stat().st_mtime) * 1000))
    except FileNotFoundError:
        event(session, 'finished')
    else:
        event(session, 'finished', since_stop_request_ms=stop_elapsed_ms)
    return 0


if __name__ == '__main__':
    sys.exit(main())
