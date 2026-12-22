"""Compare paired, judged question latencies without discarding misses."""

import argparse
import json
import math
from pathlib import Path
from statistics import median


def latency(attempt, horizon_ms):
    end = attempt['phrase_end_ms']
    appeared = attempt['first_useful_visible_ms']
    if not isinstance(end, (int, float)) or not math.isfinite(end):
        raise ValueError('phrase_end_ms must be a finite timestamp')
    if appeared is None:
        return math.inf
    if not isinstance(appeared, (int, float)) or not math.isfinite(appeared):
        raise ValueError('first_useful_visible_ms must be a finite timestamp or null')
    duration = appeared - end
    if duration < 0:
        raise ValueError('the question appeared before the annotated phrase ended')
    return duration if duration <= horizon_ms else math.inf


def score(cases, horizon_ms):
    versions = ('baseline', 'candidate')
    observed = {version: [] for version in versions}
    extra = dict.fromkeys(versions, 0)
    correct_silence = dict.fromkeys(versions, 0)
    jointly_successful = []
    needed = 0
    ids = set()
    for case in cases:
        key, expected = case['case_id'], case['question_needed']
        if key in ids or type(expected) is not bool:
            raise ValueError(f'invalid or repeated case: {key}')
        ids.add(key)
        needed += expected
        measured = {}
        for version in versions:
            attempt = case[version]
            extras = attempt['unnecessary_questions']
            if type(extras) is not int or extras < 0:
                raise ValueError(f'invalid unnecessary_questions: {key} {version}')
            extra[version] += extras
            if expected:
                measured[version] = latency(attempt, horizon_ms)
                observed[version].append((measured[version], key))
            elif attempt['first_useful_visible_ms'] is None and extras == 0:
                correct_silence[version] += 1
        if expected and all(math.isfinite(value) for value in measured.values()):
            jointly_successful.append(measured)

    if not needed:
        raise ValueError('at least one case must require a question')

    def censored(value):
        return round(value, 2) if math.isfinite(value) else None

    result = {'horizon_ms': horizon_ms, 'question_needed': needed, 'silence_expected': len(cases) - needed}
    medians = {}
    for version, items in observed.items():
        times = sorted(value for value, _ in items)
        medians[version] = median(times)
        result[version] = {
            'missed': [key for value, key in items if not math.isfinite(value)],
            'p50_ms': censored(medians[version]),
            'p90_ms': censored(times[math.ceil(.90 * len(times)) - 1]),
            'slowest': [{'case_id': key, 'latency_ms': censored(value)}
                        for value, key in sorted(items, reverse=True)[:3]],
            'unnecessary_questions': extra[version],
            'correct_silence': correct_silence[version],
        }
    before, after = medians['baseline'], medians['candidate']
    comparable = before > 0 and math.isfinite(before) and math.isfinite(after)
    result['p50_reduction_percent'] = round((1 - after / before) * 100, 2) if comparable else None
    result['p50_forty_percent_faster'] = after <= .60 * before if comparable else None
    shared = {'pairs': len(jointly_successful), 'baseline_p50_ms': None,
              'candidate_p50_ms': None, 'median_paired_reduction_percent': None}
    if jointly_successful:
        for version in versions:
            shared[f'{version}_p50_ms'] = median(item[version] for item in jointly_successful)
        reductions = [(1 - item['candidate'] / item['baseline']) * 100
                      for item in jointly_successful if item['baseline'] > 0]
        if reductions:
            shared['median_paired_reduction_percent'] = round(median(reductions), 2)
    result['jointly_successful_diagnostic'] = shared
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('paired_results', type=Path, help='JSON array with one record per dialogue')
    args = parser.parse_args()
    try:
        result = score(json.loads(args.paired_results.read_text(encoding='utf-8')), horizon_ms=45_000)
    except (OSError, ValueError, KeyError, TypeError) as error:
        parser.error(str(error))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
