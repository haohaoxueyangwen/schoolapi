"""Shared lifecycle for a local SchoolAPI instance. Never attach to unrelated listeners."""
import argparse
import json
import os
import subprocess
import socket
import sys
import time
import tomllib
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from auth.local_store import HOME, exclusive

ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT.parent if ROOT.name == "server" else ROOT.parents[1] / "packaging/github"
VERSION = tomllib.loads((PACKAGE / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
PROTOCOL = 1


def probe(port):
    # Windows may delay ECONNREFUSED beyond a short HTTP timeout.
    with socket.socket() as check:
        try:
            check.bind(("127.0.0.1", port))
        except OSError:
            pass
        else:
            return "down"
    conn = HTTPConnection("127.0.0.1", port, timeout=1)
    try:
        conn.request("GET", "/health")
        reply = conn.getresponse()
        body = json.loads(reply.read(8192))
        return ("live" if reply.status == 200 and isinstance(body, dict)
                and body.get("service") == "SchoolAPI" and body.get("version") == VERSION
                and body.get("status") == "ok" else "occupied")
    except ConnectionRefusedError:
        return "down"
    except (ValueError, HTTPException, OSError):
        return "occupied"
    finally:
        conn.close()


def supervise(port):
    try:
        with exclusive(f"owner-{port}", 0):
            stop = HOME / f"stop-{port}"
            stop.unlink(missing_ok=True)
            failures = 0
            while not stop.exists() and failures < 4:
                if probe(port) != "down":
                    return
                start = time.monotonic()
                child = subprocess.Popen([sys.executable, str(ROOT / "main.py"), "--host", "127.0.0.1",
                                          "--api-format", "openai", "--port", str(port)], cwd=ROOT)
                print(time.strftime("%Y-%m-%d %H:%M:%S"), f"started version={VERSION} pid={child.pid} port={port}", flush=True)
                while child.poll() is None:
                    if stop.exists():
                        child.terminate()
                        child.wait(timeout=10)
                        return
                    time.sleep(.5)
                print(time.strftime("%Y-%m-%d %H:%M:%S"), f"exit code={child.returncode} uptime_s={time.monotonic()-start:.1f}", flush=True)
                if child.returncode == 0:
                    return
                failures = 1 if time.monotonic() - start > 120 else failures + 1
                retry_at = time.monotonic() + 2 ** (failures - 1)
                while time.monotonic() < retry_at and not stop.exists():
                    time.sleep(.25)
    except TimeoutError:
        return


def ensure(port):
    with exclusive(f"startup-{port}", 35):
        state = probe(port)
        if state == "live":
            return
        if state == "occupied":
            raise RuntimeError("Port occupied or incompatible SchoolAPI version. Existing process left untouched.")
        if not (os.environ.get("GENAI_TOKEN") or Path(os.environ.get(
                "GENAI_TOKEN_FILE", "~/.claude/genai-token.txt")).expanduser().is_file()):
            raise RuntimeError("Login required. Run update-login.bat.")
        flags = (subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
        log = HOME / f"service-{port}.log"
        if log.is_file() and log.stat().st_size > 2_000_000:
            try:
                log.replace(log.with_suffix(".old"))
            except OSError:
                pass
        with log.open("ab") as out:
            watcher = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "watch", "--port", str(port)],
                             stdin=subprocess.DEVNULL, stdout=out, stderr=out, cwd=ROOT,
                             creationflags=flags, start_new_session=os.name != "nt")
        until = time.monotonic() + 25
        while time.monotonic() < until:
            state = probe(port)
            if state == "live":
                return
            if state == "occupied":
                raise RuntimeError("Another service bound this port during startup")
            if watcher.poll() not in (None, 0):
                raise RuntimeError("SchoolAPI supervisor exited during startup. Check its local service log.")
            time.sleep(.25)
        raise RuntimeError("SchoolAPI failed to start. Check the local service log.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=["watch", "ensure", "stop"], nargs="?", default="ensure")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("Expected port 1 through 65535")
    if args.operation == "watch":
        supervise(args.port)
    elif args.operation == "stop":
        try:
            with exclusive(f"startup-{args.port}", 35):
                state = probe(args.port)
                if state == "occupied":
                    parser.exit(1, "Different service or version on this port. Use its original launcher.\n")
                if state == "live":
                    conn = HTTPConnection("127.0.0.1", args.port, timeout=2)
                    try:
                        conn.request("GET", "/health")
                        queues = json.loads(conn.getresponse().read(8192))["request_queue"]
                        if queues["busy"] or queues["queued"]:
                            parser.exit(1, "Tasks are still running. Wait until both queues are idle.\n")
                    finally:
                        conn.close()
                (HOME / f"stop-{args.port}").touch()
                with exclusive(f"owner-{args.port}", 12):
                    pass
        except (OSError, HTTPException, ValueError, KeyError) as error:
            parser.exit(1, f"Unable to stop managed gateway: {error}\n")
    else:
        try:
            ensure(args.port)
            print(f"SchoolAPI {VERSION} listening on 127.0.0.1:{args.port}")
        except (OSError, RuntimeError) as error:
            parser.exit(1, f"{error}\n")
