import contextlib
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time
import unittest
from unittest.mock import patch

import library
import ssv2


class VideoLibraryTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.home = Path(work.name)
        self.folder = self.home / 'Videos' / 'Screensaver'
        self.folder.mkdir(parents=True)

    def events(self, function, *args):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            function(*args)
        return [json.loads(line) for line in output.getvalue().splitlines()]

    def test_scan_uses_names_and_metadata_and_skips_occupied_outputs(self):
        for name in ('good.MP4', '.hidden.mp4', 'bad\nname.mp4', 'occupied.mp4', 'linkout.mp4'):
            (self.folder / name).write_bytes(b'could be anything')
        (self.folder / 'occupied.SSV').write_bytes(b'keep this')
        (self.folder / 'linkout.ssv').symlink_to('missing')
        (self.folder / 'symlink.mp4').symlink_to('good.MP4')
        os.mkfifo(self.folder / 'pipe.mp4')
        with library.open_library(self.home) as fd, patch.object(ssv2, 'import_video') as importer:
            pending, ready, count, stored = library.scan(fd, set())
        importer.assert_not_called()
        self.assertEqual([clip[0] for clip in pending], ['good.MP4'])
        self.assertEqual(ready, [])
        self.assertEqual((count, stored), (1, len(b'keep this')))

    def test_automatic_waits_for_copy_and_ignores_a_failed_file_until_it_changes(self):
        source = self.folder / 'clip.mp4'
        source.write_bytes(b'first')

        def scan(ignored):
            with library.open_library(self.home) as fd:
                return library.scan(fd, ignored)[:2]

        now = time.time_ns() + library.COPY_SETTLE_NS + 10**9
        with patch.object(library.time, 'time_ns', return_value=now):
            pending, ready = scan(set())
            self.assertEqual(pending, ready)
            key = ready[0][3]
            self.assertFalse(scan({key})[1])
            source.write_bytes(b'different size')
            pending, ready = scan({key})
        self.assertEqual(pending, ready)
        self.assertNotEqual(ready[0][3], key)

    def test_common_containers_convert_to_normalized_h264(self):
        inputs = (
            ('avi', 'mpeg4', 31, []),
            ('MOV', 'libx264', 1, ['-f', 'mov']),
            ('m4v', 'libx264', 1, ['-f', 'mp4']),
            ('mkv', 'libx264', 1, ['-f', 'matroska']),
            ('webm', 'libvpx-vp9', 31, ['-f', 'webm']),
        )
        for extension, codec, duration, options in inputs:
            source = self.folder / f'clip-{extension}.{extension}'
            audio = ['-f', 'lavfi', '-i', 'anullsrc=r=48000:d=2', '-c:a', 'aac'] if extension == 'mkv' else []
            subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                            f'testsrc2=s=48x32:r=24:d={duration}', *audio,
                            '-c:v', codec, '-threads', '1', *options, str(source)],
                           check=True, timeout=10)
        (self.folder / 'playlist.m3u8').write_text('#EXTM3U\n')
        (self.folder / 'playlist.mkv').write_text('#EXTM3U\n')
        originals = {p: p.read_bytes() for p in self.folder.iterdir()}
        with library.open_library(self.home) as fd:
            result = self.events(library.convert, fd, False, set())[-1]
        self.assertEqual(result['converted'], len(inputs))
        self.assertEqual(len(result['failures']), 1)
        self.assertFalse((self.folder / 'playlist.ssv').exists())
        for extension, _, duration, _ in inputs:
            with self.subTest(extension=extension), (self.folder / f'clip-{extension}.ssv').open('rb') as completed:
                info = ssv2.read_index(completed.fileno())
                self.assertEqual((info['width'], info['height'], info['frames'], info['codec']),
                                 (48, 32, duration * 24, ssv2.H264))
        for source, original in originals.items():
            self.assertEqual(source.read_bytes(), original)

    def test_different_extensions_share_a_single_output_name(self):
        for name in ['clip.AVI', 'CLIP.mkv', 'clip.mp4']:
            (self.folder / name).write_bytes(b'clip')
        with library.open_library(self.home) as fd:
            pending, _, _, _ = library.scan(fd, set())
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0][1].casefold(), 'clip.ssv')
            (self.folder / 'clip.SSV').write_bytes(b'keep')
            self.assertEqual(library.scan(fd, set())[0], [])

    def test_scan_over_limit_and_symlinked_folders_are_refused(self):
        (self.folder / 'first.txt').touch()
        (self.folder / 'second.txt').touch()
        with library.open_library(self.home) as fd, patch.object(library, 'SCAN_LIMIT', 1):
            with self.assertRaisesRegex(ValueError, 'scan limit'):
                library.scan(fd, set())
        original = self.folder.with_name('old')
        self.folder.rename(original)
        self.folder.symlink_to(original, target_is_directory=True)
        with self.assertRaises(OSError), library.open_library(self.home):
            self.fail('followed a symlinked library')

    def test_automatic_on_battery_refuses_before_scanning_or_opening_media(self):
        with library.open_library(self.home) as fd, patch.object(library, 'ac_power', return_value=False), \
                patch.object(library, 'scan') as scan:
            result = self.events(library.convert, fd, True, set())[-1]
        scan.assert_not_called()
        self.assertEqual(result['state'], 'power')
        self.assertEqual(result['converted'], 0)

    def test_power_loss_cancels_before_publication_and_does_not_mark_input_bad(self):
        (self.folder / 'clip.mp4').write_bytes(b'input')
        clock = 0.0
        power = True

        def importing(source, destination, **kwargs):
            nonlocal clock, power
            kwargs['progress'](1, 24)
            clock += 1
            power = False
            kwargs['check']()
            self.fail('conversion carried on with disconnected power')

        now = time.time_ns() + library.COPY_SETTLE_NS + 10**9
        with library.open_library(self.home) as fd, patch.object(library, 'ac_power', side_effect=lambda: power), \
                patch.object(library.time, 'time_ns', return_value=now), \
                patch.object(library.time, 'monotonic', side_effect=lambda: clock), \
                patch.object(ssv2, 'import_video', side_effect=importing):
            progress, result = self.events(library.convert, fd, True, set())
        self.assertEqual(progress['event'], 'progress')
        self.assertEqual(result, {'event': 'finished', 'state': 'power', 'converted': 0, 'failures': []})
        self.assertEqual(sorted(p.name for p in self.folder.iterdir()), ['clip.mp4'])

    def test_conversion_uses_the_pinned_folder_and_keeps_the_original(self):
        source = self.folder / 'clip.mp4'
        subprocess.run(['/usr/bin/ffmpeg', '-v', 'error', '-f', 'lavfi', '-i',
                        'testsrc2=s=32x32:r=24:d=1', '-c:v', 'libx264', '-threads', '1', str(source)],
                       check=True, timeout=10)
        original = source.read_bytes()
        pinned = self.folder.with_name('moved')
        unrelated = self.home / 'unrelated'
        unrelated.mkdir()
        with library.open_library(self.home) as fd:
            self.folder.rename(pinned)
            self.folder.symlink_to(unrelated, target_is_directory=True)
            events = self.events(library.convert, fd, False, set())
        self.assertEqual(events[-1], {'event': 'finished', 'state': 'done', 'converted': 1, 'failures': []})
        self.assertIn('progress', [record['event'] for record in events])
        self.assertFalse(list(unrelated.iterdir()))
        self.assertEqual((pinned / 'clip.mp4').read_bytes(), original)
        with (pinned / 'clip.ssv').open('rb') as completed:
            self.assertEqual(ssv2.read_index(completed.fileno())['frames'], 24)
        self.assertEqual(sorted(p.name for p in pinned.iterdir()), ['clip.mp4', 'clip.ssv'])

    def test_simultaneous_batch_cannot_start_a_second_worker(self):
        with library.open_library(self.home) as first, library.open_library(self.home) as second:
            fcntl.flock(first, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.object(ssv2, 'import_video') as importer:
                result = self.events(library.convert, second, False, set())[-1]
        importer.assert_not_called()
        self.assertEqual(result['state'], 'busy')
