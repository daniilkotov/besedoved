"""Prepare the ordered interview agenda and report its progress from the audio clock."""

from datetime import datetime, timezone
import json


DEFAULT_MINUTES = 30
STANDARD = (
    ('Контекст', 5, 'Как это обычно у тебя происходит?'),
    ('Конкретный случай', 10, 'Расскажи про последний раз, когда это случилось. Что ты сделал первым?'),
    ('Выбор', 7, 'Какие варианты ты тогда рассматривал?'),
    ('Результат', 5, 'Что получилось в итоге и что осталось нерешённым?'),
    ('Завершение', 3, 'Коротко перескажи услышанное и попроси поправить.'),
)


def prepare(raw=None, minutes=None):
    if raw is not None:
        custom = json.loads(raw)
        if not isinstance(custom, list) or not custom:
            raise ValueError('план должен содержать хотя бы один блок')
        entries = []
        for block in custom:
            if not isinstance(block, dict) or not isinstance(block.get('title'), str) or not block['title'].strip():
                raise ValueError('каждому блоку плана нужно название')
            duration, questions = block.get('minutes'), block.get('questions')
            if type(duration) is not int or duration <= 0:
                raise ValueError('укажи положительное число минут для каждого блока')
            if not isinstance(questions, list) or not questions or any(
                    not isinstance(question, str) or not question.strip() for question in questions):
                raise ValueError('укажи исходные вопросы каждого блока в нужном порядке')
            entries.append((block['title'].strip(), duration * 60, questions))
        total = sum(entry[1] for entry in entries)
        if total > 120 * 60 or (minutes is not None and total != minutes * 60):
            raise ValueError('сумма минут по блокам должна совпадать с общим временем встречи (до 120 минут)')
    else:
        total = (minutes if minutes is not None else DEFAULT_MINUTES) * 60
        entries = []
        before = 0
        for title, weight, question in STANDARD:
            end = before + weight
            duration = total * end // DEFAULT_MINUTES - total * before // DEFAULT_MINUTES
            entries.append((title, duration, [question]))
            before = end

    offset = 0
    blocks = []
    for index, (title, duration, questions) in enumerate(entries, 1):
        end = offset + duration
        blocks.append({'title': title, 'end': end, 'questions': [
            {'id': f'{index}.{number}', 'text': question} for number, question in enumerate(questions, 1)
        ]})
        offset = end
    return blocks


def progress(blocks, covered, started_at, now=None):
    if not blocks or not started_at:
        return None
    started = datetime.fromisoformat(started_at)
    elapsed = max(0, int(((now or datetime.now(timezone.utc)) - started).total_seconds()))
    remaining = max(0, blocks[-1]['end'] - elapsed)
    uncovered = [[q for q in block['questions'] if q['id'] not in covered] for block in blocks]
    timed = next((index for index, block in enumerate(blocks) if block['end'] > elapsed), len(blocks))
    active = next((index for index in range(timed, len(blocks)) if uncovered[index]), None)
    missed = [q['id'] for questions in uncovered[:timed] for q in questions]
    result = {'elapsed_seconds': elapsed, 'remaining_seconds': remaining, 'past_due_questions': missed}
    if active is None:
        return dict(result, cue='time-up' if not remaining else 'all-addressed')
    block = blocks[active]
    end = block['end'] - elapsed
    next_block = next((blocks[index]['title'] for index in range(active + 1, len(blocks)) if uncovered[index]), None)
    return dict(result, block=active + 1, title=block['title'], seconds_left_in_block=end,
                cue=f'{active + 1}:closing' if end <= 60 else f'{active + 1}:active',
                next_question=uncovered[active][0], pending_in_block=len(uncovered[active]),
                next_block=next_block)
