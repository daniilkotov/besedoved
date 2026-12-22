"""Generate two-channel synthetic recordings and time each complete utterance."""

import argparse
from array import array
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile
import wave

from replay_session import RATE


VOICE = 'Milena'
RATES = (158, 172, 147)
STEP = RATE // 100


def utterance(text, rate, scratch):
    aiff = scratch / 'speech.aiff'
    wav = scratch / 'speech.wav'
    subprocess.run(['/usr/bin/say', '-v', VOICE, '-r', str(rate), '-o', str(aiff), ' ' + text],
                   check=True, timeout=30)
    subprocess.run(['/usr/bin/afconvert', '-f', 'WAVE', '-d', f'LEI16@{RATE}', '-c', '1', str(aiff), str(wav)],
                   check=True, timeout=10)
    with wave.open(str(wav), 'rb') as source:
        if (source.getnchannels(), source.getsampwidth(), source.getframerate()) != (1, 2, RATE):
            raise ValueError('unexpected speech format')
        pcm = array('h', source.readframes(source.getnframes()))
    audible = [sample for sample in range(0, len(pcm), STEP)
               if max(map(abs, pcm[sample:sample + STEP]), default=0) >= 70]
    if not audible:
        raise ValueError('speech synthesis produced no voice')
    end = min(len(pcm), audible[-1] + STEP)
    return pcm[audible[0]:end]


def recording(case, destination, scratch):
    stereo = array('h', [0]) * (RATE // 2 * 2)
    turns = []
    first = case['utterances'][0]['speaker']
    for index, entry in enumerate(case['utterances']):
        pcm = utterance(entry['text'], RATES[index % len(RATES)], scratch)
        start = len(stereo) // 2
        source = int(entry['speaker'] != first)
        for value in pcm:
            stereo.extend((0, value) if source else (value, 0))
        end = len(stereo) // 2
        turns.append([start, end])
        stereo.extend(array('h', [0]) * (RATE * 2 // 5 * 2))
    file = destination / (case['id'] + '.wav')
    with wave.open(str(file), 'wb') as target:
        target.setparams((2, 2, RATE, 0, 'NONE', 'not compressed'))
        target.writeframes(stereo.tobytes())
    return {'case_id': case['id'], 'file': file.name, 'checkpoint_end_frame': turns[case['checkpoint_index']][1],
            'turns': turns, 'frames': len(stereo) // 2, 'sha256': hashlib.sha256(file.read_bytes()).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path)
    parser.add_argument('destination', type=Path)
    args = parser.parse_args()
    source = args.input.read_bytes()
    dataset = json.loads(source)
    by_id = {case['id']: case for case in dataset['cases']}
    assert len(by_id) == len(dataset['recording_order']) == len(set(dataset['recording_order']))
    destination = args.destination.resolve()
    if destination.exists():
        parser.error('the destination already exists')
    with tempfile.TemporaryDirectory(prefix='synthesis-', dir=destination.parent) as name:
        work = Path(name)
        ready = work / 'recordings'
        ready.mkdir()
        recordings = [recording(by_id[identity], ready, work) for identity in dataset['recording_order']]
        manifest = {'sample_rate': RATE, 'channel_order': ['mic', 'call'], 'voice': VOICE,
                    'rates_wpm': RATES, 'active_window_ms': 10,
                    'source_sha256': hashlib.sha256(source).hexdigest(), 'recordings': recordings}
        (ready / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n')
        ready.rename(destination)


if __name__ == '__main__':
    main()
