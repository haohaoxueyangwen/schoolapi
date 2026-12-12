"""Private files stay in the current user profile, never the package directory."""
import base64
import ctypes
import os
from pathlib import Path
import secrets
import tempfile
from contextlib import contextmanager
import time

HOME = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "state") / "SchoolAPI"
PREFIX = "dpapi-v1:"


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _crypt(raw, protect):
    buf = ctypes.create_string_buffer(raw)
    src, dst = Blob(len(raw), ctypes.addressof(buf)), Blob()
    dll = ctypes.WinDLL("crypt32", use_last_error=True)
    fn = dll.CryptProtectData if protect else dll.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 1, ctypes.byref(dst)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return ctypes.string_at(dst.data, dst.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(dst.data))


def encode(text):
    if os.name != "nt":
        return text
    return PREFIX + base64.b64encode(_crypt(text.encode(), True)).decode("ascii")


def decode(text):
    if not text.startswith(PREFIX):
        return text
    if os.name != "nt":
        raise OSError("Windows user profile required to open protected file")
    return _crypt(base64.b64decode(text[len(PREFIX):]), False).decode()


def write_secret(path, text):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    data = encode(text)
    if decode(data) != text:
        raise OSError("Protection check failed")
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(data)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def read_secret(path):
    return decode(Path(path).read_text(encoding="utf-8-sig"))


@contextmanager
def exclusive(name, timeout=5):
    HOME.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (HOME / (name + ".lock")).open("a+b") as lock:
        until = time.monotonic() + timeout
        while True:
            try:
                lock.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= until:
                    raise TimeoutError("Another SchoolAPI operation is still running")
                time.sleep(.1)
        yield


def local_key():
    path = HOME / "local.key"
    with exclusive("key"):
        if not path.exists():
            write_secret(path, secrets.token_urlsafe(32))
        key = read_secret(path).strip()
        if len(key) < 32:
            raise ValueError("Invalid local key file")
        return key


def migrate(files):
    if os.name == "nt":
        with exclusive("migrate"):
            for path in files:
                if path.is_file():
                    raw = path.read_text(encoding="utf-8-sig")
                    if not raw.startswith(PREFIX):
                        write_secret(path, raw)
