"""Regression checks for live capture setup and window boundaries without device access."""

from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

import live


class LiveSetupTest(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        self.root = Path(project.name).resolve()
        self.task = self.root / 'Work' / 'Tasks.md'
        self.task.parent.mkdir()
        self.task.write_text('## Пилот\n', encoding='utf-8')
        self.sessions = self.task.parent / 'meetings'
        paths = patch.multiple(live, HERE=self.root, SESSIONS=self.root / 'sessions', WORK=self.task.parent)
        paths.start()
        self.addCleanup(paths.stop)
        for name, result in (('capture_binary', self.root / 'capture'), ('preflight_signature', None)):
            mock = patch.object(live, name, return_value=result)
            mock.start()
            self.addCleanup(mock.stop)
        mask = os.umask(0o077)
        self.addCleanup(os.umask, mask)

    def cli(self, *arguments):
        output = io.StringIO()
        stderr = io.StringIO()
        with patch('sys.argv', ['live.py', '--meeting-task-file', str(self.task), *arguments]), \
                redirect_stdout(output), redirect_stderr(stderr):
            try:
                result = live.main()
            except SystemExit as error:
                result = error.code
        return result, output.getvalue(), stderr.getvalue()

    def prepare(self, *flags):
        return self.cli('prepare', 'pilot', '--source', 'us.zoom.xos', '--consent-confirmed',
                        '--task-title', 'Пилот', '--meeting-title', 'Тест', '--meeting-date', '2026-12-16', *flags)

    def start(self, *flags):
        return self.cli('start', 'pilot', '--source', 'us.zoom.xos', '--consent-confirmed', *flags)

    def preparation(self):
        return json.loads((self.sessions / 'pilot' / 'preparation.json').read_text(encoding='utf-8'))

    def test_default_audio_and_legacy_preparation(self):
        self.assertEqual(self.prepare()[0], 0)
        self.assertNotIn('screenshots', self.preparation())
        old = self.preparation()
        old['screenshots'] = {'window_title': 'Zoom'}
        live.save_json(self.sessions / 'pilot' / 'preparation.json', old)
        with patch.object(live, 'preflight', return_value=('mic', 'call')), patch.object(live, 'capture') as capture:
            self.assertEqual(self.start()[0], 0)
        self.assertIsNone(capture.call_args.args[4])
        self.assertNotIn('screenshots', self.preparation())

    def test_screenshots_require_separate_consent_and_can_be_disabled(self):
        self.assertEqual(self.prepare('--screenshots')[0], 2)
        self.assertEqual(self.prepare('--screenshots', '--screenshots-consent-confirmed', '--window-title', 'Zoom')[0], 0)
        with patch.object(live, 'preflight', return_value=('mic', 'call')), patch.object(live, 'capture') as capture:
            self.assertEqual(self.start('--no-screenshots')[0], 0)
        self.assertIsNone(capture.call_args.args[4])

    def test_explicit_screenshots_selection_is_preserved(self):
        self.assertEqual(self.prepare('--screenshots', '--screenshots-consent-confirmed', '--window-title', 'Zoom')[0], 0)
        with patch.object(live, 'preflight', return_value=('mic', 'call')), patch.object(live, 'capture') as capture:
            self.assertEqual(self.start()[0], 0)
        self.assertEqual(capture.call_args.args[4], {'window_title': 'Zoom', 'consent_confirmed': True})

    def test_failed_preflight_prevents_capture_and_can_be_retried(self):
        self.assertEqual(self.prepare()[0], 0)
        with patch.object(live, 'preflight', side_effect=RuntimeError('Проверка transcriber')), \
                patch.object(live, 'capture') as capture:
            result, output, _ = self.start()
            self.assertEqual(result, 1)
            self.assertIn('Проверка transcriber', output)
            capture.assert_not_called()
        self.assertFalse((self.sessions / 'pilot' / 'transcript.jsonl').exists())
        with patch.object(live, 'preflight', return_value=('mic', 'call')), patch.object(live, 'capture') as capture:
            self.assertEqual(self.start()[0], 0)
        capture.assert_called_once()

    def test_work_meeting_can_start_before_call_app_exists_with_one_command(self):
        with patch.object(live, 'preflight', return_value=('mic', 'call')) as preflight, \
                patch.object(live, 'capture') as capture:
            result, output, stderr = self.start('--task-title', 'Пилот', '--meeting-title', 'Тест',
                                                '--meeting-date', '2026-12-16', '--minutes', '3')
        self.assertEqual(result, 0, (output, stderr))
        self.assertEqual(self.preparation()['meeting']['title'], 'Тест')
        self.assertEqual(capture.call_args.args[2], 3)
        self.assertEqual(capture.call_args.kwargs['wait_minutes'], 15)
        preflight.assert_called_once()

    def test_capture_uses_separate_wait_and_recording_limits_and_can_stop_while_waiting(self):
        recorder = self.root / 'capture-stub'
        recorder.write_text(
            '#!/usr/bin/python3\nimport sys, time\n'
            'assert sys.argv[1:] == ["us.zoom.xos", "180", "120"]\n'
            'print(\'{"kind":"waiting_app"}\', flush=True)\n'
            'time.sleep(10)\n',
            encoding='utf-8',
        )
        recorder.chmod(0o700)
        emit = live.event

        def event_then_stop(session, kind, **details):
            emit(session, kind, **details)
            if kind == 'waiting_app':
                (session / 'stop.request').touch()

        with patch.object(live, 'capture_binary', return_value=recorder), \
                patch.object(live, 'preflight', return_value=('mic', 'call')), \
                patch.object(live, 'event', side_effect=event_then_stop):
            code, output, stderr = self.start('--task-title', 'Пилот', '--meeting-title', 'Тест',
                                              '--meeting-date', '2026-12-16', '--minutes', '3',
                                              '--wait-for-call', '2')
        self.assertEqual(code, 0, stderr)
        kinds = [json.loads(row)['kind'] for row in output.splitlines()]
        self.assertIn('waiting_app', kinds)
        self.assertNotIn('audio_input', kinds)
        self.assertEqual(kinds[-1], 'finished')

    def test_probe_requires_text_on_every_track_and_cleans_up(self):
        def transcribe(scratch, glossary, tracks, *, probe):
            self.assertTrue(probe)
            self.assertEqual(scratch.parent, self.root)
            self.assertEqual(glossary.parent, scratch)
            self.assertEqual(set(tracks), {'mic', 'call'})
            return {'mic': [{'text': 'Проверка звука'}], 'call': []}, {}

        with patch.object(live, 'transcribe_tracks', side_effect=transcribe):
            with self.assertRaisesRegex(RuntimeError, 'call — тестовая фраза не распознана'):
                live.preflight(self.root, 'us.zoom.xos')
        self.assertEqual(list(self.root.glob('preflight-*')), [])

    def test_verified_preflight_only_reuses_matching_recent_check(self):
        def check(source, tracks, *, refresh=False):
            with patch.object(live, 'preflight', return_value=tracks) as probe:
                result = live.verified_preflight(self.root, source, parent=self.root, refresh=refresh)
                self.assertEqual(result[0], tracks)
                self.assertEqual(probe.call_count, int(not result[1]))
                return result[1]

        with patch.object(live, 'preflight_signature', return_value='initial') as signature:
            self.assertFalse(check('room', ('mic',)))
            self.assertTrue(check('room', ('mic',)))
            self.assertFalse(check('us.zoom.xos', ('mic', 'call')))
            self.assertFalse(check('room', ('mic',), refresh=True))
            signature.return_value = 'updated'
            self.assertFalse(check('room', ('mic',)))
            with patch.object(time, 'time', return_value=time.time() + live.PREFLIGHT_MAX_AGE + 1):
                self.assertFalse(check('room', ('mic',)))
            signature.return_value = None
            self.assertFalse(check('room', ('mic',)))

    def test_start_builds_while_preflight_runs_and_waits_for_both(self):
        self.assertEqual(self.prepare()[0], 0)
        building = threading.Event()
        checked = threading.Event()
        binary = self.root / 'new-capture'

        def build():
            building.set()
            self.assertTrue(checked.wait(2))
            return binary

        def probe(directory, source):
            self.assertTrue(building.wait(2))
            checked.set()
            return ('mic', 'call')

        with patch.object(live, 'capture_binary', side_effect=build), \
                patch.object(live, 'preflight', side_effect=probe), patch.object(live, 'capture') as capture:
            self.assertEqual(self.start()[0], 0)
        self.assertEqual(capture.call_args.kwargs['binary'], binary)

    def test_question_waits_for_a_pause_and_for_the_last_speech_to_be_recognized(self):
        path = self.root / 'speech-state.json'
        self.assertIsNone(live.speech_status(self.root, []))
        live.save_json(path, {'speaking': True, 'last_voice_ms': 900})
        self.assertFalse(live.speech_status(self.root, [{'kind': 'asr_window', 'audio_through_ms': 1000}])
                         ['can_show_question'])
        live.save_json(path, {'speaking': False, 'last_voice_ms': 1200})
        self.assertFalse(live.speech_status(self.root, [{'kind': 'asr_window', 'audio_through_ms': 1000}])
                         ['can_show_question'])
        self.assertTrue(live.speech_status(self.root, [{'kind': 'asr_window', 'audio_through_ms': 1300}])
                        ['can_show_question'])
        self.assertFalse(live.speech_status(self.root, [{'kind': 'asr_window', 'audio_through_ms': 1300,
                                                        'gaps': ['mic']}])['can_show_question'])

    def test_waiting_reader_wakes_when_a_question_can_be_shown(self):
        (self.root / 'transcript.jsonl').touch()
        live.append_json(self.root / 'events.jsonl', {'kind': 'ready'})
        state = self.root / 'speech-state.json'
        live.save_json(state, {'speaking': True, 'last_voice_ms': 900})

        def pause():
            live.append_json(self.root / 'events.jsonl', {'kind': 'asr_window', 'audio_through_ms': 1300})
            live.save_json(state, {'speaking': False, 'last_voice_ms': 1200})

        update = threading.Timer(.15, pause)
        update.start()
        try:
            started = time.monotonic()
            result = live.wait_for_read(self.root, 0, None, 0, 2)
            self.assertTrue(result['speech']['can_show_question'])
            self.assertLess(time.monotonic() - started, 1)
        finally:
            update.join()

    def test_batch_permissions_are_reported_for_both_tracks(self):
        with tempfile.TemporaryDirectory(dir=self.root) as path:
            scratch = Path(path)
            tracks = {'mic': b'\0\0', 'call': b'\0\0'}
            results = [{'input': str(scratch / (track + '.wav')), 'error': 'Operation not permitted'}
                       for track in tracks]
            job = subprocess.CompletedProcess([], 2, json.dumps({'results': results}), '')
            with patch.object(live, 'transcriber_command', return_value=['transcriber']), \
                    patch.object(live.subprocess, 'run', return_value=job):
                found, errors = live.transcribe_tracks(scratch, scratch / 'glossary', tracks, probe=True)
        self.assertEqual(found, {})
        self.assertEqual(set(errors), set(tracks))
        self.assertTrue(all('нет доступа' in error for error in errors.values()))

    def test_workspace_rejection_has_actionable_error(self):
        with tempfile.TemporaryDirectory(dir=self.root) as path:
            scratch = Path(path)
            job = subprocess.CompletedProcess([], 2, '', 'error: path is not in the subpath of Workspace')
            with patch.object(live, 'transcriber_command', return_value=['transcriber']), \
                    patch.object(live.subprocess, 'run', return_value=job):
                _, errors = live.transcribe_tracks(scratch, scratch / 'glossary', {'mic': b'\0\0'}, probe=True)
        self.assertIn('внутри проекта Workspace', errors['mic'])

    def test_timestamps_use_the_actual_start_of_the_second_window(self):
        found = {'mic': [{'text': 'Проверка звука', 'start': 0.25, 'end': 1.25}]}
        audio = b'\x01\x00' * live.RATE
        with patch.object(live, 'transcribe_tracks', return_value=(found, {})), redirect_stdout(io.StringIO()):
            live.recognize(self.root, 1, 8, 22, {'mic': audio}, time.monotonic() - 10)
        block, = live.finalized_rows(self.root / 'transcript.jsonl')
        self.assertEqual((block['seq'], block['start']), (2, 8))
        self.assertEqual((block['segments'][0]['start'], block['segments'][0]['end']), (8.25, 9.25))

    def test_waiting_reader_returns_new_text_and_hint_can_be_timed(self):
        self.assertEqual(self.prepare()[0], 0)
        session = self.sessions / 'pilot'
        live.append_json(session / 'events.jsonl', {'kind': 'ready', 'at': '2026-12-16T12:00:00+00:00'})
        sent = {'kind': 'block', 'seq': 1, 'start': 0, 'segments': [{'text': 'Проверка'}],
                'text_ready_at': live.datetime.now(live.timezone.utc).isoformat()}
        writer = threading.Timer(0.1, live.append_json, args=(session / 'transcript.jsonl', sent))
        writer.start()
        self.addCleanup(writer.join)
        start = time.monotonic()
        status, output, _ = self.cli('read', 'pilot', '--wait', '2')
        self.assertEqual(status, 0)
        result = json.loads(output)
        self.assertEqual(result['blocks'], [sent])
        self.assertIn('read_at', result)
        self.assertLess(time.monotonic() - start, 1.5)
        code, output, _ = self.cli('hint-sent', 'pilot', '--block', '1')
        self.assertEqual(code, 0)
        self.assertGreaterEqual(json.loads(output)['since_text_ready_ms'], 0)

    def test_waiting_reader_can_return_when_app_audio_is_ready(self):
        self.assertEqual(self.prepare()[0], 0)
        log = self.sessions / 'pilot' / 'events.jsonl'
        live.append_json(log, {'kind': 'waiting_app', 'source': 'us.zoom.xos'})
        writer = threading.Timer(0.1, live.append_json, args=(
            log, {'kind': 'ready', 'at': '2026-12-16T12:00:00+00:00', 'received': ['call', 'mic']},
        ))
        writer.start()
        self.addCleanup(writer.join)
        code, output, stderr = self.cli('read', 'pilot', '--wait', '2')
        self.assertEqual(code, 0, stderr)
        self.assertEqual(json.loads(output)['status']['kind'], 'ready')

    def test_call_reader_waits_past_microphone_and_filters_mixed_blocks(self):
        self.assertEqual(self.prepare()[0], 0)
        session = self.sessions / 'pilot'
        live.append_json(session / 'events.jsonl', {'kind': 'ready', 'at': '2026-12-16T12:00:00+00:00'})
        mic = {'source': 'mic', 'text': 'Контроль микрофона'}
        call = {'source': 'call', 'text': 'Контроль звонка'}
        live.append_json(session / 'transcript.jsonl', {'seq': 1, 'segments': [mic], 'gaps': []})
        writer = threading.Timer(0.1, live.append_json, args=(
            session / 'transcript.jsonl', {'seq': 2, 'segments': [mic, call], 'gaps': ['mic']},
        ))
        writer.start()
        self.addCleanup(writer.join)
        code, output, _ = self.cli('read', 'pilot', '--track', 'call', '--wait', '2')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)['blocks'], [{'seq': 2, 'segments': [call], 'gaps': []}])
        code, output, _ = self.cli('read', 'pilot')
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(output)['blocks'][1]['segments'], [mic, call])


class WindowTest(unittest.TestCase):
    def test_question_context_reuses_a_preview_only_for_identical_final_text(self):
        with tempfile.TemporaryDirectory() as directory:
            session = Path(directory)
            preview = {'seq': 2, 'segments': [{'source': 'call', 'text': 'Есть две\nверсии.'}]}
            live.save_json(session / 'asr-preview.json', preview)
            key, _, verified = live.question_context(session, [])
            self.assertFalse(verified)
            final = {'seq': 2, 'segments': [{'source': 'call', 'text': 'Есть'},
                                           {'source': 'call', 'text': 'две версии.'}]}
            final_key, _, verified = live.question_context(session, [final])
            self.assertTrue(verified)
            self.assertEqual(key, final_key)
            final['segments'][1]['text'] = 'другие версии.'
            self.assertNotEqual(key, live.question_context(session, [final])[0])
            final['segments'][1].update(source='mic', text='две версии.')
            self.assertNotEqual(key, live.question_context(session, [final])[0])

    def test_speech_batch_preserves_track_offsets_and_bounded_duration(self):
        windows = live.SpeechWindows({'mic', 'call'})
        windows.boundaries = [0, 4 * live.RATE, 8 * live.RATE, 15 * live.RATE]
        quiet = bytes(8 * live.RATE)
        queued = [(0, {'mic': b'\x01\x00'}), (1, {'call': b'\x02\x00'}),
                  (2, {'mic': b'\x03\x00'})]
        index, start, end, tracks = live.take_speech_batch(windows, queued)
        self.assertEqual((index, start, end), (0, 0, 8))
        self.assertEqual(tracks, {'mic': b'\x01\x00', 'call': quiet + b'\x02\x00'})
        self.assertEqual(queued, [(2, {'mic': b'\x03\x00'})])

    def test_speech_pause_releases_both_tracks_without_repeating_frames(self):
        windows = live.SpeechWindows({'mic', 'call'})
        block_samples = live.RATE // 10
        voice = b'\x00\x10' * block_samples
        quiet = bytes(len(voice))
        frames = {'mic': bytearray(), 'call': bytearray()}
        emitted = []
        for tick in range(48):
            audio = {'call': voice if tick < 23 else quiet, 'mic': voice if tick >= 29 else quiet}
            for name in ('mic', 'call'):
                frames[name].extend(audio[name])
                emitted.extend(windows.add(name, tick / 10, audio[name]))
        emitted.extend(windows.finish())
        boundary = windows.start_sample(1)
        self.assertGreaterEqual(boundary, 23 * block_samples)
        self.assertLess(boundary, 29 * block_samples)
        self.assertEqual([index for index, _ in emitted], list(range(len(emitted))))
        for name in frames:
            self.assertEqual(b''.join(tracks[name] for _, tracks in emitted), frames[name])

    def test_continuous_speech_and_stalled_secondary_track_keep_bounded_windows(self):
        windows = live.SpeechWindows({'mic', 'call'})
        voice = b'\x00\x10' * live.RATE
        emitted = []
        for second in range(10):
            emitted.extend(windows.add('call', second, voice))
        self.assertEqual(len(emitted), 1)
        self.assertEqual(windows.start_sample(1), 7 * live.RATE)
        index, tracks = list(windows.finish())[0]
        self.assertEqual(index, 1)
        self.assertEqual(len(tracks['call']), 3 * len(voice))

    def test_short_first_window_preserves_packets_and_two_track_lag(self):
        windows = live.Windows(14, first_seconds=8)
        width = live.RATE * live.BYTES_PER_SAMPLE
        mic = b'\x01\x00' * (live.RATE * 9)
        call = b'\x02\x00' * (live.RATE * 8)
        self.assertEqual(list(windows.add('mic', 0, mic[:8 * width])), [])
        self.assertEqual(list(windows.add('call', 0, call)), [])
        first, = windows.add('mic', 8, mic[8 * width:])
        tail, = windows.finish()
        self.assertEqual(first, (0, {'mic': mic[:8 * width], 'call': call}))
        self.assertEqual(tail, (1, {'mic': mic[8 * width:]}))
        self.assertEqual([windows.start_sample(index) / live.RATE for index in range(4)], [0, 8, 22, 36])

    def test_fixed_windows_keep_original_boundaries(self):
        windows = live.Windows(14)
        self.assertEqual([windows.start_sample(index) / live.RATE for index in range(4)], [0, 14, 28, 42])

    def test_incomplete_sample_is_rejected(self):
        with self.assertRaisesRegex(RuntimeError, 'размер пакета звука'):
            list(live.Windows(14).add('mic', 0, b'\x00'))


if __name__ == '__main__':
    unittest.main()
