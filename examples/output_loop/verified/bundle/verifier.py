import hashlib
import json
import os
import re
import signal
import stat
import sys

MANIFEST = 'manifest.json'
NAME = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9._-]{0,63}')
DIGEST = re.compile(r'[0-9a-f]{64}')


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('duplicate JSON key')
        result[key] = value
    return result


def read_regular(directory, name, limit):
    entry = os.stat(name, dir_fd=directory, follow_symlinks=False)
    if not stat.S_ISREG(entry.st_mode) or entry.st_size > limit:
        raise ValueError('invalid file')

    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_NOCTTY
    fd = os.open(name, flags, dir_fd=directory)
    with os.fdopen(fd, 'rb') as file:
        opened = os.fstat(file.fileno())
        if (not stat.S_ISREG(opened.st_mode) or opened.st_size > limit
                or not os.path.samestat(entry, opened)):
            raise ValueError('invalid file')
        data = file.read(limit + 1)
        if len(data) > limit:
            raise ValueError('file too large')
        return data


def verify(path):
    directory = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        raw = read_regular(directory, MANIFEST, 16 * 1024)
        manifest = json.loads(raw.decode('utf-8'), object_pairs_hook=unique_object)
        if not isinstance(manifest, dict) or manifest.keys() != {'files'}:
            return False
        files = manifest['files']
        if not isinstance(files, dict) or not 1 <= len(files) <= 32:
            return False

        for name, digest in files.items():
            if name == MANIFEST or not NAME.fullmatch(name):
                return False
            if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
                return False
            data = read_regular(directory, name, 1024 * 1024)
            if hashlib.sha256(data).hexdigest() != digest:
                return False
        return True
    finally:
        os.close(directory)


def main():
    if len(sys.argv) != 2:
        return 1
    signal.alarm(9)
    try:
        return 0 if verify(sys.argv[1]) else 1
    except (OSError, ValueError, RecursionError):
        return 1
    finally:
        signal.alarm(0)


if __name__ == '__main__':
    sys.exit(main())
