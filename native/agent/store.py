"""Small JSON records under <workspace>/agent, replaced as a whole so that a reader never sees half a file."""
import hashlib
import json
import os
from pathlib import Path
import time
import uuid

if os.name == 'nt':
    import msvcrt


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode('utf8')).hexdigest()


def new_id(prefix):
    return f'{prefix}-{uuid.uuid4().hex[:10]}'


def read_json(path):
    for attempt in range(20):
        try:
            return json.loads(Path(path).read_text(encoding='utf8'))
        except FileNotFoundError:
            return None
        except PermissionError:  # Another process replaces the file at this instant.
            if attempt == 19:
                raise
            time.sleep(0.05)


def write_json(path, value):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f'.{path.name}.{uuid.uuid4().hex[:8]}.part')
    partial.write_text(json.dumps(value, ensure_ascii=False, indent=1), encoding='utf8')
    for attempt in range(40):
        try:
            os.replace(partial, path)
            return
        except PermissionError:
            if attempt == 39:
                partial.unlink(missing_ok=True)
                raise
            time.sleep(0.05)


class FileLock:
    """A lock the operating system drops when its process ends."""
    def __init__(self, path):
        self.path, self.stream = Path(path), None

    def acquire(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        stream = self.path.open('a+b')
        try:
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            stream.close()
            return False
        self.stream = stream
        return True

    def release(self):
        if self.stream is not None:
            self.stream.seek(0)
            msvcrt.locking(self.stream.fileno(), msvcrt.LK_UNLCK, 1)
            self.stream.close()
            self.stream = None
