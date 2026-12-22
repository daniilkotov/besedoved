"""Attach verified recording positions to independently observed screen events."""

import argparse
from array import array
from bisect import bisect_right
import hashlib
import json
from pathlib import Path
import wave

from replay_session import RATE, recording_for


def turns_for(record, case):
    if 'turns' in record:
        turns = record['turns']
        cursor = 0
        if len(turns) != len(case['utterances']):
            raise ValueError('unexpected number of synthesized turns')
        for start, end in turns:
            if not cursor <= start < end <= record['frames']:
                raise ValueError('invalid synthesized turn positions')
            cursor = end
        if turns[case['checkpoint_index']][1] != record['checkpoint_end_frame']:
            raise ValueError('synthesized turn disagrees with the checkpoint')
        return turns
    # The synthetic fixtures use a fixed silence gap between turns. An internal
    # pause in a TTS turn is shorter than this activity detection threshold.
    step = RATE // 100
    gap = 34 * step
    with wave.open(record['path'], 'rb') as source:
        samples = array('h', source.readframes(source.getnframes()))
    turns = []
    for frame in range(0, record['frames'], step):
        end = min(frame + step, record['frames'])
        if max(map(abs, samples[2 * frame:2 * end]), default=0) < 70:
            continue
        if not turns or frame - turns[-1][1] >= gap:
            turns.append([frame, end])
        else:
            turns[-1][1] = end
    if len(turns) != len(case['utterances']) or turns[case['checkpoint_index']][1] != record['checkpoint_end_frame']:
        raise ValueError(f"{case['id']}: the recorded turns do not match the annotated checkpoint")
    return turns


def annotate(case, record, clock, clock_kind, observations):
    checkpoint = record['checkpoint_end_frame']
    if clock['recording_sha256'] != record['sha256'] or clock['checkpoint_end_frame'] != checkpoint:
        raise ValueError(f"{case['id']}: the clock belongs to a different recording")
    if clock['host_clock'] != clock_kind:
        raise ValueError(f"{case['id']}: the replay and screen observation use different clocks")
    origin = clock['checkpoint_end_host_ns']
    turns = turns_for(record, case)
    ends = [end for start, end in turns]
    questions = []
    previous = None
    for observation in observations:
        instant = observation['first_visible_host_ns']
        phrase = observation['text']
        if type(instant) is not int or (previous is not None and instant < previous):
            raise ValueError(f"{case['id']}: screen observations must be in monotonic clock order")
        if not isinstance(phrase, str) or not phrase.strip():
            raise ValueError(f"{case['id']}: visible question text is required")
        elapsed = instant - origin
        position = checkpoint + elapsed * RATE // 10**9
        if position < 0:
            raise ValueError(f"{case['id']}: a screen event precedes the start of the replay")
        questions.append({'text': phrase, 'visible_since_checkpoint_ms': elapsed // 10**6,
                          'through_utterance': bisect_right(ends, position) - 1,
                          'during_speech': any(start <= position < end for start, end in turns)})
        previous = instant
    return {'case_id': case['id'], 'questions': questions}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('manifest', type=Path)
    parser.add_argument('cases', type=Path)
    parser.add_argument('observations', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding='utf-8'))
    if hashlib.sha256(args.cases.read_bytes()).hexdigest() != manifest.get('source_sha256'):
        parser.error('case definitions differ from the source of the recording manifest')
    cases = json.loads(args.cases.read_text(encoding='utf-8'))['cases']
    observations = json.loads(args.observations.read_text(encoding='utf-8'))
    by_case = {entry['case_id']: entry for entry in observations}
    if len(by_case) != len(observations) or set(by_case) != {case['id'] for case in cases}:
        parser.error('screen observation file must contain one entry per case, including explicit empty observations')
    results = []
    for case in cases:
        observation = by_case[case['id']]
        clock = json.loads(Path(observation['replay_clock']).read_text(encoding='utf-8'))
        record = recording_for(args.manifest, case['id'])
        results.append(annotate(case, record, clock, observation['host_clock'], observation['observed']))
    with args.output.open('x', encoding='utf-8') as output:
        json.dump(results, output, ensure_ascii=False, indent=2)
        output.write('\n')


if __name__ == '__main__':
    main()
