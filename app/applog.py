"""Journal de l'application : tout ce qui est écrit à l'écran va aussi dans data/logs/app.log, daté, sans dépasser 10 Mo."""
import os
import sys
import threading
import time

import config
import redact

FILE = config.LOGS / "app.log"
MAX = 5 * 1024 ** 2
_lock = threading.Lock()


class Tee:
    def __init__(self, stream):
        self.stream, self.rest = stream, ""

    def write(self, text):
        size, text = len(text), redact.secrets(text)
        self.stream.write(text)
        with _lock:
            self.rest += text
            *lines, self.rest = self.rest.split("\n")
            if lines:
                stamp = time.strftime("%Y-%m-%dT%H:%M:%S ")
                try:
                    if FILE.exists() and FILE.stat().st_size > MAX:
                        os.replace(FILE, FILE.with_suffix(".log.1"))
                    with open(FILE, "a", encoding="utf-8") as fh:
                        fh.writelines(stamp + x + "\n" for x in lines)
                except OSError:
                    pass
        return size

    def flush(self):
        self.stream.flush()

    def isatty(self):
        return False


def start():
    config.LOGS.mkdir(parents=True, exist_ok=True)
    sys.stdout, sys.stderr = Tee(sys.stdout), Tee(sys.stderr)


def tail(lines):
    out = []
    for f in (FILE.with_suffix(".log.1"), FILE):
        try:
            out += f.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            pass
    return out[-lines:]
