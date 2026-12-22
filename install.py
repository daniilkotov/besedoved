#!/usr/bin/env python3
"""Install the latest stable transcriber for Besedoved on macOS."""

import argparse
import fcntl
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile


UPSTREAM = 'https://github.com/tonyprots/transcriber-skill.git'
TAG = re.compile(r'v(\d+)\.(\d+)\.(\d+)')
MINIMUM_TAG = (0, 26, 2)
HERE = Path(__file__).resolve().parent


def version(tag):
    return tuple(map(int, TAG.fullmatch(tag).groups()))


def upstream_release(requested=None):
    refs = subprocess.check_output(
        ['git', 'ls-remote', '--tags', '--refs', UPSTREAM, 'refs/tags/v*'],
        text=True, timeout=45)
    candidates = {}
    for line in refs.splitlines():
        digest, ref = line.split()
        tag = ref.removeprefix('refs/tags/')
        if TAG.fullmatch(tag) and version(tag) >= MINIMUM_TAG:
            candidates[tag] = digest
    if not candidates:
        raise RuntimeError('В официальном репозитории не найден совместимый стабильный тег.')
    tag = requested or max(candidates, key=version)
    if tag not in candidates:
        raise RuntimeError(f'Стабильный тег {tag} недоступен. Минимальная версия — v0.26.2.')
    return tag, candidates[tag]


def check_platform():
    if sys.platform != 'darwin' or platform.machine() != 'arm64':
        raise RuntimeError('Для этого выпуска нужны macOS и Apple Silicon.')
    if int(platform.mac_ver()[0].split('.')[0]) < 15:
        raise RuntimeError('Для этого выпуска нужна macOS 15 или новее.')
    if sys.version_info < (3, 12):
        raise RuntimeError('Запусти установщик через Python 3.12 или новее.')
    if shutil.which('ffmpeg') is None:
        raise RuntimeError('FFmpeg не найден. Установи его и повтори команду.')


def install(root, tag, expected_ref):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / '.install.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        target = root / tag
        if not target.exists():
            with tempfile.TemporaryDirectory(prefix='.checkout-', dir=root) as scratch:
                stage = Path(scratch) / 'checkout'
                subprocess.run(['git', 'clone', '--quiet', '--depth', '1', '--branch', tag,
                                UPSTREAM, str(stage)], check=True, timeout=120)
                stage.rename(target)
        if target.is_symlink():
            raise RuntimeError('Каталог версии указывает на другой путь.')
        git = ['git', '-C', str(target)]
        local_ref = subprocess.check_output([*git, 'rev-parse', f'refs/tags/{tag}'], text=True).strip()
        head = subprocess.check_output([*git, 'rev-parse', 'HEAD'], text=True).strip()
        tagged_commit = subprocess.check_output([*git, 'rev-parse', f'refs/tags/{tag}^{{commit}}'], text=True).strip()
        if local_ref != expected_ref or head != tagged_commit:
            raise RuntimeError(f'Локальная копия {tag} не совпадает с официальным тегом.')
        if subprocess.run([*git, 'diff', '--quiet', 'HEAD', '--']).returncode != 0:
            raise RuntimeError(f'В локальных файлах {tag} есть изменения. Установщик их не перезаписывает.')

        skill = target / 'skills' / 'transcriber'
        subprocess.run(['/bin/bash', str(skill / 'scripts' / 'setup.sh'), '--python', sys.executable,
                        '--models', 'ru'], check=True)
        env = {**os.environ, 'BESEDOVED_TRANSCRIBER_DIR': str(skill)}
        subprocess.run([sys.executable, str(HERE / 'live.py'), 'check', '--source', 'us.zoom.xos'],
                       env=env, check=True, timeout=140)
        with tempfile.TemporaryDirectory(prefix='.selection-', dir=root) as scratch:
            selection = Path(scratch) / 'current'
            selection.write_text(tag + '\n', encoding='utf-8')
            selection.replace(root / 'current')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--transcriber-tag', help='конкретный стабильный тег для повторной установки или отката')
    parser.add_argument('--resolve-only', action='store_true', help='показать выбранный тег без установки')
    args = parser.parse_args()
    try:
        if not args.resolve_only:
            check_platform()
        tag, ref = upstream_release(args.transcriber_tag)
        print(f'transcriber {tag} ({ref})', flush=True)
        if not args.resolve_only:
            install(Path.home() / '.local' / 'share' / 'besedoved' / 'transcriber', tag, ref)
            print('Распознавание проверено на двух искусственных дорожках.')
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f'Установка прервана. {error}\n')


if __name__ == '__main__':
    main()
