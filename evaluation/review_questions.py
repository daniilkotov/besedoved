"""Package blind observations, then combine the independent verdict with timing."""

import argparse
import json
from pathlib import Path
import random

from blind_packet import blind, rows_by_id
from score_latency import score


def read(path):
    return json.loads(path.read_text(encoding='utf-8'))


def observations(root, cases, variant):
    return [read(root / variant / case['id'] / 'observation.json') for case in cases]


def write(path, value):
    with path.open('x', encoding='utf-8') as file:
        json.dump(value, file, ensure_ascii=False, indent=2)
        file.write('\n')


def evaluate(cases, versions, verdict, mapping):
    reviewed = rows_by_id(verdict['cases'], 'case_id')
    if set(reviewed) != {case['id'] for case in cases}:
        raise ValueError('the independent verdict must cover the full blind packet')
    pairs = []
    errors = {'baseline': [], 'candidate': []}
    passes = {'baseline': 0, 'candidate': 0}
    for case in cases:
        identity = case['id']
        case_verdict = reviewed[identity]
        needed = case_verdict['group'] == 'question_required'
        row = {'case_id': identity, 'question_needed': needed}
        if case_verdict['group'] not in {'question_required', 'silence_expected'}:
            raise ValueError(f'invalid evaluation group for {identity}')
        for label, variant in mapping[identity].items():
            entry = case_verdict['variants'][label]
            questions = versions[variant][identity]['questions']
            chosen = entry['first_appropriate_question_index']
            extras = entry['extraneous_question_indices']
            if (chosen is not None and (type(chosen) is not int or not 0 <= chosen < len(questions)) or
                    any(type(index) is not int or not 0 <= index < len(questions) for index in extras)):
                raise ValueError(f'invalid question index for {identity}')
            if chosen is not None and chosen in extras:
                raise ValueError(f'the same question is marked both appropriate and extraneous for {identity}')
            delay = questions[chosen]['visible_since_checkpoint_ms'] if chosen is not None else None
            if delay is not None and delay < 0:
                raise ValueError(f'the independent verdict selected a question before the checkpoint for {identity}')
            row[variant] = {'phrase_end_ms': 0, 'first_useful_visible_ms': delay, 'unnecessary_questions': len(set(extras))}
            if entry['verdict'] == 'pass':
                passes[variant] += 1
            for error in entry['major_errors']:
                errors[variant].append({'case_id': identity, **error})
        pairs.append(row)
    results = score(pairs, 45_000)
    results.update(critic_passes=passes, critic_major_errors=errors)
    return results, pairs


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('cases', type=Path)
    parser.add_argument('results', type=Path)
    parser.add_argument('packet', type=Path)
    parser.add_argument('--verdict', type=Path)
    args = parser.parse_args()
    cases = read(args.cases)['cases']
    baseline = observations(args.results, cases, 'baseline')
    candidate = observations(args.results, cases, 'candidate')
    for before, after in zip(baseline, candidate):
        for key in ('audio_sha256', 'model', 'effort'):
            if before[key] != after[key]:
                parser.error(f"different {key} for {before['case_id']}")
    if args.verdict is None:
        packet, mapping = blind(cases, baseline, candidate, random.SystemRandom())
        args.packet.mkdir(exist_ok=False)
        write(args.packet / 'blind.json', packet)
        write(args.packet / 'mapping.json', mapping)
        return
    versions = {'baseline': rows_by_id(baseline, 'case_id'), 'candidate': rows_by_id(candidate, 'case_id')}
    results, pairs = evaluate(cases, versions, read(args.verdict), read(args.packet / 'mapping.json'))
    write(args.packet / 'paired-results.json', pairs)
    write(args.packet / 'summary.json', results)
    print(json.dumps({key: value for key, value in results.items() if key != 'critic_major_errors'}, ensure_ascii=False))


if __name__ == '__main__':
    main()
