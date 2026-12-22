"""Prepare blinded question pairs and keep the version mapping separate."""

import argparse
import json
from pathlib import Path
import random


def rows_by_id(rows, key):
    result = {}
    for row in rows:
        identity = row[key]
        if identity in result:
            raise ValueError(f'repeated ID: {identity}')
        result[identity] = row
    return result


def blind(cases, baseline, candidate, randomizer):
    lookup = rows_by_id(cases, 'id')
    outputs = {'baseline': rows_by_id(baseline, 'case_id'), 'candidate': rows_by_id(candidate, 'case_id')}
    if any(set(rows) != set(lookup) for rows in outputs.values()):
        raise ValueError('each version must return one row for each case')
    packet, mapping = [], {}
    for key, case in lookup.items():
        order = list(outputs)
        randomizer.shuffle(order)
        choices = {}
        mapping[key] = {}
        for label, version in zip(('A', 'B'), order):
            questions = []
            for entry in outputs[version][key]['questions']:
                text = entry['text']
                through = entry['through_utterance']
                during_speech = entry['during_speech']
                if (not isinstance(text, str) or type(through) is not int
                        or not -1 <= through < len(case['utterances']) or type(during_speech) is not bool):
                    raise ValueError(f'invalid question or dialogue position: {key}')
                questions.append({'text': text, 'through_utterance': through, 'during_speech': during_speech})
            choices[label] = questions
            mapping[key][label] = version
        packet.append({
            'case_id': key,
            'mode': case['mode'],
            'goal': case['goal'],
            'checkpoint_index': case['checkpoint_index'],
            'utterances': case['utterances'],
            'responses': choices,
        })
    return packet, mapping


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases', type=Path)
    parser.add_argument('baseline', type=Path)
    parser.add_argument('candidate', type=Path)
    parser.add_argument('output', type=Path)
    args = parser.parse_args()
    try:
        cases, baseline, candidate = (
            json.loads(path.read_text(encoding='utf-8')) for path in (args.cases, args.baseline, args.candidate)
        )
        packet, mapping = blind(cases['cases'], baseline, candidate, random.SystemRandom())
        args.output.mkdir(exist_ok=False)
        for name, contents in (('blind.json', packet), ('mapping.json', mapping)):
            (args.output / name).write_text(json.dumps(contents, ensure_ascii=False, indent=2) + '\n',
                                           encoding='utf-8')
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))


if __name__ == '__main__':
    main()
