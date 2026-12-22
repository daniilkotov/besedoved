"""Bind a work meeting to an existing Markdown task and publish its local results."""

from datetime import date
import fcntl
import os
from pathlib import Path
import re
import stat
import tempfile
from urllib.parse import quote


def task_path(work, value):
    path = Path(value)
    if not path.is_absolute():
        raise ValueError('для рабочей задачи нужен абсолютный путь')
    path = path.resolve(strict=True)
    if not path.is_relative_to(work.resolve()) or path.suffix.lower() != '.md' or not path.is_file():
        raise ValueError('выбери существующий Markdown-файл задачи внутри Work/')
    return path


def sessions_path(task):
    path = task.parent / 'meetings'
    if path.is_symlink():
        raise ValueError('папка материалов встречи не может быть ссылкой на другое место')
    return path


def find_task(lines, title):
    matches = []
    fence = None
    for index, line in enumerate(lines):
        delimiter = re.match(r'^[ \t]*(`{3,}|~{3,})(.*)$', line)
        if delimiter:
            marker, suffix = delimiter.groups()
            if not fence:
                fence = marker
            elif marker.startswith(fence) and not suffix.strip():
                fence = None
            continue
        if fence:
            continue
        item = re.match(r'^([ \t]*)([-+*]|\d+[.)])[ \t]+\[[ xX]\][ \t]+(.*?)\s*$', line)
        heading = re.match(r'^ {0,3}#{1,6}[ \t]+(.*?)(?:[ \t]+#+)?\s*$', line)
        if item and item[3].strip() == title:
            matches.append((index, item[1] + ' ' * (len(item[2]) + 1)))
        elif heading and heading[1].strip() == title:
            matches.append((index, None))
    if len(matches) != 1:
        raise ValueError('текст задачи должен точно совпадать с одним заголовком или пунктом списка')
    return matches[0]


def prepare(task, title, topic, recorded_on):
    title = title.strip()
    topic = topic.strip()
    if not title or not topic or len(topic.splitlines()) != 1:
        raise ValueError('укажи точный заголовок задачи и тему встречи одной строкой')
    find_task(task.read_text(encoding='utf-8').splitlines(), title)
    return {'task_file': str(task), 'task_title': title, 'title': topic,
            'date': date.fromisoformat(recorded_on).isoformat()}


def md(value):
    return re.sub(r'([\\`*_\[\]<>#|&])', r'\\\1', value)


def timestamp(seconds):
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f'{hours:02}:{minutes:02}:{seconds:02}'


def render_transcript(title, recorded_on, rows, status, frames=()):
    lines = [f'# Расшифровка встречи «{md(title)}»', '']
    if recorded_on:
        lines.extend([f'Дата встречи — {recorded_on}.', ''])
    lines.append('Предварительное распознавание. Метки указывают дорожку, а имена говорящих требуют подтверждения.')
    if status == 'failed':
        lines.extend(['', 'Запись завершилась с ошибкой. Ниже все сохранившиеся фрагменты.'])
    if not rows:
        lines.extend(['', 'Речь не распознана.'])
    pending = iter(sorted(frames, key=lambda frame: frame['start']))
    next_frame = next(pending, None)

    def emit_frames(through):
        nonlocal next_frame
        while next_frame is not None and next_frame['start'] <= through:
            seq = next_frame['seq']
            lines.extend(['', f'<a id="screenshot-{seq}"></a>', '',
                          f'**{timestamp(next_frame["start"])} · Кадр {seq} из окна ВКС**', '',
                          f'[Открыть скриншот](screenshots/frame-{seq:04d}.jpg)', ''])
            if next_frame['text']:
                lines.extend(['Предварительно распознанный текст кадра.', ''])
                lines.extend(f'> {md(text)}' for text in next_frame['text'])
                lines.append('')
            elif next_frame.get('ocr_failed'):
                lines.extend(['Распознавание текста кадра завершилось с ошибкой.', ''])
            next_frame = next(pending, None)

    labels = {'mic': 'Микрофон', 'call': 'Звук звонка'}
    for row in rows:
        emit_frames(row['start'])
        lines.extend(['', f'<a id="fragment-{row["seq"]}"></a>', '',
                      f'## {timestamp(row["start"])} · Фрагмент {row["seq"]}', ''])
        for part in row['segments']:
            emit_frames(part['start'])
            source = labels.get(part['source'], md(part['source']))
            lines.append(f'**{timestamp(part["start"])}–{timestamp(part["end"])} · {source}**')
            lines.extend(f'> {md(line)}' for line in part['text'].splitlines())
            lines.append('')
        for source in row['gaps']:
            label = labels.get(source, md(source))
            lines.append(f'Пробел распознавания на дорожке «{label}».')
    emit_frames(float('inf'))
    return '\n'.join(lines).rstrip() + '\n'


def render_minutes(title, recorded_on, rows, status, notes, frames=()):
    if not isinstance(notes, dict):
        raise ValueError('итоги встречи должны быть объектом JSON')
    source = {row['seq']: row['start'] for row in rows if row['segments']}
    visual = {frame['seq']: frame['start'] for frame in frames}
    lines = [f'# Протокол встречи «{md(title)}»', '', f'Дата встречи — {recorded_on}.', '',
             '[Полная расшифровка](transcript.md)']
    if status == 'failed' or any(row['gaps'] for row in rows):
        lines.extend(['', 'Протокол опирается на доступные фрагменты. Пробелы отмечены в расшифровке.'])
    for key, heading, empty in (
        ('decisions', 'Решения', 'Согласованные решения не зафиксированы.'),
        ('tasks', 'Задачи', 'Поручения не зафиксированы.'),
        ('open_questions', 'Открытые вопросы', 'Открытые вопросы не зафиксированы.'),
    ):
        items = notes.get(key)
        if not isinstance(items, list):
            raise ValueError(f'поле {key} должно быть массивом')
        lines.extend(['', f'## {heading}', ''])
        if not items:
            lines.append(empty)
        if key == 'tasks' and items:
            lines.extend(['| Действие | Ответственный | Срок | Источник |', '|---|---|---|---|'])
        for item in items:
            text = field(item, 'text')
            blocks = item.get('blocks')
            if (not isinstance(blocks, list) or not blocks or
                    any(type(number) is not int or number not in source for number in blocks)):
                raise ValueError(f'для каждого пункта {key} укажи номера фрагментов с распознанным текстом')
            citations = ', '.join(f'[{timestamp(source[number])}](transcript.md#fragment-{number})'
                                  for number in sorted(set(blocks)))
            screenshots = item.get('screenshots', [])
            if not isinstance(screenshots, list) or any(type(number) is not int or number not in visual
                                                        for number in screenshots):
                raise ValueError('укажи существующие номера скриншотов')
            citations += ''.join(f', [Кадр {number}, {timestamp(visual[number])}](transcript.md#screenshot-{number})'
                                 for number in sorted(set(screenshots)))
            if key == 'tasks':
                owner = field(item, 'owner', 'Не назначен')
                due = field(item, 'due', 'Не согласован')
                lines.append(f'| {text} | {owner} | {due} | {citations} |')
            else:
                lines.append(f'- {text} {citations}')
    return '\n'.join(lines) + '\n'


def field(item, key, missing=None):
    if not isinstance(item, dict) or key not in item:
        raise ValueError(f'укажи поле {key} в записи протокола')
    value = item[key]
    if value is None and missing is not None:
        return missing
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f'поле {key} должно содержать непустой текст')
    return md(' '.join(value.split()))


def write_atomic(path, content, current=None):
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=path.parent, delete=False) as temp:
        try:
            temp.write(content)
            temp.close()
            if current is not None:
                if path.read_bytes() != current:
                    raise ValueError('файл задачи изменился во время прикрепления, перечитай его и повтори')
                os.chmod(temp.name, stat.S_IMODE(path.stat().st_mode))
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def attach(task, session, context, minutes, transcript):
    original = task.read_bytes()
    lines = original.decode('utf-8').splitlines(keepends=True)
    index, indent = find_task(lines, context['task_title'])
    marker = f'<!-- besedoved:{session.name} -->'
    end = index + 1
    if indent is None and end < len(lines) and not lines[end].strip():
        end += 1
    list_prefix = f'{indent or ""}- Встреча '
    while end < len(lines) and lines[end].startswith(list_prefix) and '<!-- besedoved:' in lines[end]:
        end += 1
    if marker in ''.join(lines[index + 1:end]):
        return
    if marker in ''.join(lines):
        raise ValueError('эта встреча уже прикреплена в другом месте файла задачи')
    links = [f'[{name}]({quote(os.path.relpath(path, task.parent))})'
             for name, path in [('протокол', minutes), ('полная расшифровка', transcript)]]
    newline = '\r\n' if b'\r\n' in original else '\n'
    if not lines[end - 1].endswith('\n'):
        lines[end - 1] += newline
    entry = f'{list_prefix}{context["date"]} — {" · ".join(links)} {marker}{newline}'
    if indent is None:
        if end == index + 1:
            entry = newline + entry
        if end == len(lines) or lines[end].strip():
            entry += newline
    lines.insert(end, entry)
    write_atomic(task, ''.join(lines), current=original)


def save_timeline(session, context, rows, status, frames):
    if status not in {'finished', 'failed'}:
        raise ValueError('сначала останови запись и дождись окончания расшифровки')
    title = context['title'] if context else session.name
    recorded_on = context['date'] if context else None
    path = session / 'transcript.md'
    body = render_transcript(title, recorded_on, rows, status, frames)
    if path.is_symlink() or (path.exists() and path.read_text(encoding='utf-8') != body):
        raise ValueError('transcript.md уже содержит другую версию; проверь её перед изменением')
    if not path.exists():
        write_atomic(path, body)
    return {'transcript': str(path), 'screenshots': len(frames), 'status': status}


def finalize(session, task, context, rows, status, notes, frames=()):
    if status not in {'finished', 'failed'}:
        raise ValueError('сначала останови запись и дождись окончания расшифровки')
    minutes = session / 'minutes.md'
    transcript = session / 'transcript.md'
    arguments = context['title'], context['date'], rows, status
    outputs = {
        minutes: render_minutes(*arguments, notes, frames),
        transcript: render_transcript(*arguments, frames),
    }
    with (session.parent / '.task-links.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for path, body in outputs.items():
            if path.is_symlink() or (path.exists() and path.read_text(encoding='utf-8') != body):
                raise ValueError(f'{path.name} уже содержит другую версию; проверь её перед изменением')
        for path, body in outputs.items():
            if not path.exists():
                write_atomic(path, body)
        result = {'task': str(task), 'minutes': str(minutes), 'transcript': str(transcript), 'status': status}
        try:
            attach(task, session, context, minutes, transcript)
        except (OSError, ValueError) as error:
            return dict(result, attached=False, attachment_error=str(error))
        return dict(result, attached=True)
