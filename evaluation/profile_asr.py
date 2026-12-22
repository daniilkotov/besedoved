"""Replay the window scheduler offline and time its real transcriber calls."""

import argparse
from array import array
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import tempfile
import time
import wave

from replay_session import RATE, STEP, recording_for


def profile_case(live, record, scratch_parent, seconds, first_seconds, window_times):
    windows = live.Windows(seconds, first_seconds=first_seconds)
    checkpoint = record['checkpoint_end_frame']
    target_window = windows.index_at(checkpoint - 1)
    finish_frame = windows.start_sample(target_window + 1) + RATE
    worker_free_at = 0.0
    target = None
    with wave.open(record['path'], 'rb') as source:
        for offset in range(0, finish_frame, STEP):
            count = min(STEP, finish_frame - offset)
            pcm = source.readframes(count)
            values = array('h', pcm + bytes(4 * count - len(pcm)))
            for name, channel in (('mic', values[::2]), ('call', values[1::2])):
                for index, tracks in windows.add(name, offset / RATE, channel.tobytes()):
                    tracks = {source: data for source, data in tracks.items() if len(data) >= RATE and any(data)}
                    release_at = (offset + count) / RATE
                    started_at = max(release_at, worker_free_at)
                    fragments, errors = {}, {}
                    if tracks:
                        with tempfile.TemporaryDirectory(prefix='window-', dir=scratch_parent) as name:
                            scratch = Path(name)
                            clock = time.monotonic()
                            fragments, errors = live.transcribe_tracks(scratch, scratch / 'glossary.yaml',
                                                                      tracks, probe=True)
                            worker_free_at = started_at + time.monotonic() - clock
                        window_times.append(worker_free_at - started_at)
                    else:
                        worker_free_at = started_at
                    if errors:
                        raise RuntimeError(f"{record['case_id']} window {index + 1}: {errors}")
                    if index == target_window:
                        target = {
                            'case_id': record['case_id'],
                            'window_wait_ms': round(1_000 * (release_at - checkpoint / RATE)),
                            'queue_wait_ms': round(1_000 * (started_at - release_at)),
                            'window_decode_ms': round(1_000 * (worker_free_at - started_at)),
                            'modeled_window_available_ms': round(1_000 * (worker_free_at - checkpoint / RATE)),
                            'call_segments': sum(bool(segment['text'].strip()) for segment in fragments.get('call', [])),
                        }
    if target is None:
        raise RuntimeError(f"the scheduler did not emit the checkpoint window for {record['case_id']}")
    return target


def stats(values):
    ordered = sorted(values)
    return {'p50': round(statistics.median(ordered)), 'p90': ordered[math.ceil(len(ordered) * .9) - 1],
            'max': ordered[-1]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--project', type=Path, required=True)
    parser.add_argument('--manifest', type=Path, required=True)
    parser.add_argument('--scratch-parent', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--window', type=int, choices=range(8, 46), default=14)
    parser.add_argument('--first-window', type=int, choices=range(8, 46))
    args = parser.parse_args()
    if args.output.exists():
        parser.error('use a fresh output path')
    project = args.project.resolve(strict=True)
    manifest_path = args.manifest.resolve(strict=True)
    sys.path.insert(0, str(project))
    import live

    if live.HERE != project:
        parser.error('imported the wrong Besedoved version')
    records = json.loads(manifest_path.read_text(encoding='utf-8'))['recordings']
    version = subprocess.check_output([*live.transcriber_command(), '--version'], text=True).strip()
    window_times = []
    rows = [profile_case(live, recording_for(manifest_path, row['case_id']), args.scratch_parent.resolve(strict=True),
                         args.window, args.first_window, window_times) for row in records]
    report = {
        'scope': 'Measured per-window ASR and modeled scheduler; no question, screen or live audio measurement.',
        'transcriber': version,
        'window_seconds': args.window,
        'first_window_seconds': args.first_window or args.window,
        'cases': len(rows),
        'decoded_windows': len(window_times),
        'all_window_decode_ms': stats([round(1_000 * value) for value in window_times]),
        'checkpoint_window_summary_ms': {field: stats([row[field] for row in rows]) for field in (
            'window_wait_ms', 'queue_wait_ms', 'window_decode_ms', 'modeled_window_available_ms')},
        'cases_with_no_call_segments_in_checkpoint_window': sum(row['call_segments'] == 0 for row in rows),
        'rows': rows,
    }
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
        output.write('\n')
    print(json.dumps({key: value for key, value in report.items() if key != 'rows'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
