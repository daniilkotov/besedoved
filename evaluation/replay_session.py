"""Replay a fixed evaluation recording through either version of Besedoved."""

import argparse
from array import array
import base64
import hashlib
import json
import math
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
from unittest.mock import patch
import wave


RATE = 16_000
STEP = RATE // 10
DEADLINE_SECONDS = 45


def recording_for(manifest_path, case_id):
    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
    if manifest['sample_rate'] != RATE or manifest['channel_order'] != ['mic', 'call']:
        raise ValueError('expected stereo 16 kHz mic/call fixtures')
    record = next((row for row in manifest['recordings'] if row['case_id'] == case_id), None)
    if record is None:
        raise ValueError('case is missing from manifest')
    name = record['file']
    if Path(name).name != name:
        raise ValueError('expected a recording name relative to its manifest')
    audio = manifest_path.parent / name
    if hashlib.sha256(audio.read_bytes()).hexdigest() != record['sha256']:
        raise ValueError('recording SHA-256 differs from its manifest')
    with wave.open(str(audio), 'rb') as source:
        actual = (source.getframerate(), source.getnchannels(), source.getsampwidth(), source.getnframes())
        if actual != (RATE, 2, 2, record['frames']):
            raise ValueError('recording format or duration differs from its manifest')
    if not 0 < record['checkpoint_end_frame'] <= record['frames']:
        raise ValueError('checkpoint is outside the recording')
    return {**record, 'path': str(audio.resolve())}


def host_clock():
    if sys.platform != 'darwin':
        return f'{sys.platform}-monotonic-ns', time.monotonic_ns
    import ctypes

    class Timebase(ctypes.Structure):
        _fields_ = [('numerator', ctypes.c_uint32), ('denominator', ctypes.c_uint32)]

    system = ctypes.CDLL(None)
    system.mach_timebase_info.argtypes = [ctypes.POINTER(Timebase)]
    system.mach_timebase_info.restype = ctypes.c_int
    ticks = system.mach_absolute_time
    ticks.argtypes = []
    ticks.restype = ctypes.c_uint64
    scale = Timebase()
    if system.mach_timebase_info(ctypes.byref(scale)) != 0 or not scale.numerator or not scale.denominator:
        raise RuntimeError('cannot read the Mach host clock timebase')

    def read():
        return ticks() * scale.numerator // scale.denominator

    return 'darwin-mach-absolute-ns', read


def emit(recording, clock_path):
    checkpoint = recording['checkpoint_end_frame']
    limit = max(recording['frames'], checkpoint + RATE * DEADLINE_SECONDS)
    clock_kind, read_host_clock = host_clock()
    print(json.dumps({'kind': 'ready'}), flush=True)
    started = time.monotonic_ns()
    offset = 0
    with wave.open(recording['path'], 'rb') as source:
        while offset < limit:
            boundary = min(offset + STEP, limit)
            if offset < checkpoint:
                boundary = min(boundary, checkpoint)
            count = boundary - offset
            pcm = source.readframes(count)
            pcm += bytes(count * 4 - len(pcm))
            values = array('h', pcm)
            remaining = (started + boundary * 10**9 // RATE - time.monotonic_ns()) / 10**9
            if remaining > 0:
                time.sleep(remaining)
            if boundary == checkpoint:
                watermark = {
                    'recording_sha256': recording['sha256'],
                    'checkpoint_end_frame': checkpoint,
                    'checkpoint_end_wall_ns': time.time_ns(),
                    'checkpoint_end_host_ns': read_host_clock(),
                    'host_clock': clock_kind,
                }
                pending_clock = clock_path.with_suffix('.tmp')
                pending_clock.write_text(json.dumps(watermark) + '\n', encoding='utf-8')
                pending_clock.replace(clock_path)
            for track, samples in (('mic', values[::2]), ('call', values[1::2])):
                data = base64.b64encode(samples.tobytes()).decode('ascii')
                print(json.dumps({'kind': 'audio', 'source': track, 'start': offset / RATE, 'pcm': data}),
                      flush=True)
            offset = boundary


def meeting_for(live, cases_path, case_id, session_id):
    if cases_path is None:
        return None, live.SESSIONS / session_id
    import meeting

    data = json.loads(cases_path.read_text(encoding='utf-8'))
    cases = [case for case in data['cases'] if case['id'] == case_id]
    if len(cases) != 1 or cases[0]['mode'] not in {'work_meeting', 'interview'}:
        raise ValueError('expected exactly one case with a supported mode')
    if cases[0]['mode'] == 'interview':
        return None, live.SESSIONS / session_id
    directory = live.WORK / f'synthetic-replay-{session_id}'
    if directory.exists() or directory.is_symlink():
        raise ValueError('use a fresh session identifier')
    directory.mkdir(parents=True)
    task = directory / 'task.md'
    task.write_text('# Evaluation recording\n', encoding='utf-8')
    return task, meeting.sessions_path(task) / session_id


def start(args):
    if not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}', args.session):
        raise ValueError('invalid session identifier')
    project = args.project.resolve(strict=True)
    manifest_path = args.manifest.resolve(strict=True)
    recording = recording_for(manifest_path, args.case)
    if args.cases is not None:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        if hashlib.sha256(args.cases.read_bytes()).hexdigest() != manifest.get('source_sha256'):
            raise ValueError('case definitions differ from the source of the recording manifest')
    sys.path.insert(0, str(project))
    import live

    if live.HERE != project:
        raise ValueError('imported the wrong Besedoved version')
    task, run_dir = meeting_for(live, args.cases, args.case, args.session)
    if run_dir.exists() or run_dir.is_symlink():
        raise ValueError('use a fresh session identifier')
    with tempfile.TemporaryDirectory(prefix='besedoved-replay-') as folder:
        support = Path(folder)
        config = support / 'replay.json'
        config.write_text(json.dumps({
            'recording': recording,
            'clock_path': str(run_dir / 'replay-clock.json'),
        }), encoding='utf-8')
        executable = support / 'capture'
        command = [sys.executable, '-B', str(Path(__file__).resolve()), '--emit', str(config)]
        executable.write_text(f'#!/bin/sh\nexec {shlex.join(command)}\n', encoding='utf-8')
        executable.chmod(0o700)
        minutes = math.ceil((recording['frames'] / RATE + DEADLINE_SECONDS) / 60)
        cli = [str(project / 'live.py')]
        if task:
            cli.extend(('--meeting-task-file', str(task)))
        cli.extend(('start', args.session, '--source', 'us.zoom.xos', '--consent-confirmed',
                    '--no-screenshots', '--minutes', str(minutes), '--wait-for-call', '0'))
        if task:
            agenda = [{'title': 'Обсуждение', 'minutes': minutes, 'questions': ['Что нужно решить на встрече?']}]
            cli.extend(('--task-title', 'Evaluation recording', '--meeting-title', 'Evaluation recording',
                        '--meeting-date', '2026-01-01', '--agenda-json', json.dumps(agenda, ensure_ascii=False)))
        if args.window is not None:
            cli.extend(('--window', str(args.window)))
        print(json.dumps({'evaluation_session': str(run_dir), 'meeting_task_file': str(task) if task else None}),
              file=sys.stderr)
        recognize = live.recognize

        def observe_completed_audio(session, index, start, stop, tracks, audio_epoch, **options):
            recognize(session, index, start, stop, tracks, audio_epoch, **options)
            live.append_json(session / 'replay-decoded-through.jsonl', {'frame': round(stop * RATE)})

        with patch.object(sys, 'argv', cli), patch.object(live, 'capture_binary', return_value=executable), \
                patch.object(live, 'recognize', observe_completed_audio):
            return live.main()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--emit', type=Path, help=argparse.SUPPRESS)
    parser.add_argument('--project', type=Path)
    parser.add_argument('--manifest', type=Path)
    parser.add_argument('--cases', type=Path, help='apply the normal interview or work meeting settings per case')
    parser.add_argument('--case')
    parser.add_argument('--session')
    parser.add_argument('--window', type=int, choices=range(8, 46), help='override the version default window')
    args = parser.parse_args()
    try:
        if args.emit:
            config = json.loads(args.emit.read_text(encoding='utf-8'))
            emit(config['recording'], Path(config['clock_path']))
            return 0
        if not all((args.project, args.manifest, args.case, args.session)):
            parser.error('required: --project, --manifest, --case and --session')
        return start(args)
    except (OSError, ValueError, KeyError, TypeError, wave.Error) as error:
        parser.error(str(error))


if __name__ == '__main__':
    sys.exit(main())
