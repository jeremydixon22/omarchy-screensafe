#!/usr/bin/env python3
"""Scan and convert the fixed personal Videos folder using the SSV importer."""
import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import time
import unicodedata

import ssv2
from screensafe_runtime import ParentLifetime

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'cache'))
from manager import ac_power

SCAN_LIMIT = 4096
CLIP_LIMIT = 32
AUTOMATIC_BYTES = 2 << 30
DISK_RESERVE = 128 << 20
COPY_SETTLE_NS = 15 * 10**9
FINGERPRINT = re.compile(r'[0-9a-f]{32}')


@contextmanager
def open_library(home):
    """Pin the existing directory without following either library component."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    with ExitStack() as opened:
        parent = os.open(home, flags)
        opened.callback(os.close, parent)
        for name in ('Videos', 'Screensaver'):
            parent = os.open(name, flags, dir_fd=parent)
            opened.callback(os.close, parent)
        yield parent


def media_name(name):
    extension = Path(name).suffix.lower()
    if name.startswith('.') or (extension != '.ssv' and extension not in ssv2.media.SOURCE_DEMUXERS):
        return False
    try:
        return (len(name.encode('utf-8')) <= 255
                and all(not unicodedata.category(char).startswith('C') for char in name))
    except UnicodeEncodeError:
        return False


def scan(fd, ignored):
    clips = []
    destinations = set()
    count, stored = 0, 0
    with os.scandir(fd) as entries:
        for index, entry in enumerate(entries):
            if index >= SCAN_LIMIT:
                raise ValueError('video folder exceeds the scan limit')
            if not media_name(entry.name):
                continue
            try:
                meta = entry.stat(follow_symlinks=False)
            except FileNotFoundError:
                continue
            if entry.name.lower().endswith('.ssv'):
                destinations.add(entry.name.casefold())
                if stat.S_ISREG(meta.st_mode):
                    count += 1
                    stored += meta.st_size
            elif stat.S_ISREG(meta.st_mode):
                clips.append((entry.name, meta))
    pending, ready = [], []
    cutoff = time.time_ns() - COPY_SETTLE_NS
    for name, meta in sorted(clips):
        destination = str(Path(name).with_suffix('.ssv'))
        if destination.casefold() in destinations:
            continue
        destinations.add(destination.casefold())
        stamp = ssv2.source_stamp(meta)
        key = hashlib.blake2s(os.fsencode(name) + repr(stamp).encode('ascii'), digest_size=16).hexdigest()
        clip = (name, destination, stamp, key)
        pending.append(clip)
        if key not in ignored and max(meta.st_mtime_ns, meta.st_ctime_ns) <= cutoff and meta.st_size > 0:
            ready.append(clip)
    return pending, ready, count, stored


def emit(event, **fields):
    print(json.dumps({'event': event, **fields}, separators=(',', ':')), flush=True)


def status(fd, ignored):
    pending, ready, count, stored = scan(fd, ignored)
    emit('scan', pending=len(pending), ready=len(ready), full=count >= CLIP_LIMIT,
         automatic=bool(ready) and count < CLIP_LIMIT and stored < AUTOMATIC_BYTES and ac_power())


class ConversionStopped(InterruptedError):
    pass


def convert(fd, automatic, ignored):
    if automatic and not ac_power():
        emit('finished', state='power', converted=0, failures=[])
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        emit('finished', state='busy', converted=0, failures=[])
        return
    pending, ready, count, stored = scan(fd, ignored)
    clips = (ready if automatic else pending)[:max(0, CLIP_LIMIT - count)]
    converted = 0
    failures = []
    state = 'done' if clips else 'full' if pending and count >= CLIP_LIMIT else 'empty'
    directory = Path('/proc/self/fd') / str(fd)
    deadline = time.monotonic() + ssv2.IMPORT_DEADLINE
    power_check_at = 0

    def check():
        nonlocal power_check_at
        now = time.monotonic()
        if now >= deadline:
            raise ConversionStopped('deadline')
        if automatic and now >= power_check_at:
            power_check_at = now + .5
            if not ac_power():
                raise ConversionStopped('power')

    try:
        for index, (name, destination, stamp, key) in enumerate(clips, 1):
            check()
            space = os.fstatvfs(fd)
            free = space.f_bavail * space.f_frsize
            limit = min(ssv2.MAX_ARCHIVE, (free - DISK_RESERVE) // 2)
            if automatic:
                limit = min(limit, AUTOMATIC_BYTES - stored)
            if limit <= ssv2.HEADER.size:
                state = 'space'
                break
            last_step = -1

            def progress(done, total):
                nonlocal last_step
                # Keep both the progress stream and the shell's parser bounded.
                step = min(9, done * 10 // total)
                if step > last_step:
                    last_step = step
                    emit('progress', index=index, total=len(clips), percent=step * 10)

            try:
                result = ssv2.import_video(directory / name, directory / destination,
                                          expected=stamp, max_archive=limit,
                                          check=check, progress=progress)
            except (FileExistsError, FileNotFoundError):
                continue
            except InterruptedError:
                raise
            except (ValueError, OSError, KeyError, IndexError, subprocess.SubprocessError):
                # Keep filenames and raw codec diagnostics out of shell IPC.
                failures.append(key)
            else:
                converted += 1
                stored += result['bytes']
    except ConversionStopped as error:
        state = str(error)
    except InterruptedError:
        state = 'cancelled'
    emit('finished', state=state, converted=converted, failures=failures)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('scan', 'manual', 'automatic'))
    parser.add_argument('ignored', nargs='*')
    args = parser.parse_args()
    if len(args.ignored) > CLIP_LIMIT or any(not FINGERPRINT.fullmatch(key) for key in args.ignored):
        parser.error('invalid retry records')

    def interrupt(*unused):
        raise InterruptedError('video conversion cancelled')

    signal.signal(signal.SIGTERM, interrupt)
    try:
        with ParentLifetime(), open_library(Path.home()) as fd:
            if args.action == 'scan':
                status(fd, set(args.ignored))
            else:
                convert(fd, args.action == 'automatic', set(args.ignored))
    except FileNotFoundError:
        emit('scan', pending=0, ready=0, full=False, automatic=False)
    except InterruptedError:
        emit('finished', state='cancelled', converted=0, failures=[])
    except (ValueError, OSError, RuntimeError):
        emit('unavailable')


if __name__ == '__main__':
    main()
