"""Check tracked source and verify that the release ZIP contains only bridge source."""
import argparse
import hashlib
import re
import stat
import subprocess
import tomllib
import zipfile
from pathlib import Path, PurePosixPath

PRIVATE_FILES = {
    ".credentials.yaml", "genai-token.txt", "genai-session.json", "genai-dialogs.json",
    "genai-sso.json", "settings.local.json", "runtime-config.json", "prefs.js",
}
PRIVATE_DIRS = {".claude", ".dsh", ".local", ".venv", "genai-browser", "logs", "schoolapi-backups"}
PRIVATE_SUFFIXES = {".bak", ".log", ".key", ".p12", ".pfx", ".pem", ".sqlite", ".sqlite3"}
ARCHIVE_SUFFIXES = {".7z", ".gz", ".rar", ".tar", ".xz", ".zip"}
SECRET_PATTERNS = {
    "private key": rb"-----BEGIN (?:[A-Z0-9 ]+ )?PRIVATE KEY-----",
    "JWT": rb"\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{16,}",
    "provider key": rb"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{40,}|sk-(?:proj-|ant-)?[A-Za-z0-9_-]{24,}|AKIA[A-Z2-7]{16})\b",
    "school account/password": rb"(?<!\d)20[1-3]\d{7}@[!-~]{6,}",
    "non-example home path": rb"(?i)(?:/home/|[a-z]:[/\\]{1,2}Users[/\\]{1,2})(?!(?:example|user|public)[/\\])[\w.-]{2,30}[/\\]",
}


def looks_private(path):
    parts = path.lower().split("/")
    filename = parts[-1]
    return (
        filename in PRIVATE_FILES
        or any(part in PRIVATE_DIRS for part in parts[:-1])
        or (filename.startswith(".env") and filename != ".env.example")
        or PurePosixPath(filename).suffix in PRIVATE_SUFFIXES
    )


def check_source(root, tracked, release_name):
    problems = []
    for name in tracked:
        path = root / name
        if looks_private(name):
            problems.append(f"private file path: '{name}'")
        if path.is_symlink():
            problems.append(f"symbolic link: '{name}'")
            continue
        if path.suffix.lower() in ARCHIVE_SUFFIXES:
            if name != f"releases/{release_name}.zip":
                problems.append(f"unexpected archive: '{name}'")
            continue
        if not path.is_file():
            continue
        data = path.read_bytes()
        if data.startswith((b"\xff\xfe", b"\xfe\xff")):
            data = data.decode("utf-16").encode("utf-8")
        for category, pattern in SECRET_PATTERNS.items():
            if re.search(pattern, data):
                problems.append(f"{category} pattern: '{name}'")
    return problems


def verify_archive(root, tracked, package):
    archive = root / "releases" / (package + ".zip")
    with archive.open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    if archive.with_suffix(".zip.sha256").read_text(encoding="ascii").split() != [digest, archive.name]:
        raise ValueError("release ZIP checksum differs")
    bridge = {name.removeprefix("bridge/"): name for name in tracked if name.startswith("bridge/")}
    with zipfile.ZipFile(archive) as zipped:
        expected = {f"{package}/{name}" for name in bridge}
        entries = zipped.infolist()
        names = [entry.filename for entry in entries]
        if len(names) != len({name.casefold() for name in names}) or set(names) != expected:
            raise ValueError("release ZIP paths differ from tracked bridge source")
        for entry in entries:
            relative = entry.filename.removeprefix(package + "/")
            if entry.is_dir() or stat.S_ISLNK(entry.external_attr >> 16) or looks_private(relative):
                raise ValueError(f"unexpected archive entry: '{relative}'")
            content = (root / bridge[relative]).read_bytes()
            # Windows checkouts may use CRLF while the archive contains Git's LF form.
            if entry.file_size > max(len(content) * 2, 1) or zipped.read(entry).replace(b"\r\n", b"\n") != content.replace(b"\r\n", b"\n"):
                raise ValueError(f"release ZIP content differs from source: '{relative}'")
    return len(bridge)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-only", action="store_true", help="check tracked paths and credential patterns without requiring a ZIP")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    tracked = subprocess.check_output(["git", "ls-files", "-z"], cwd=root).decode("utf-8").split("\0")
    tracked = [path for path in tracked if path]
    version = tomllib.loads((root / "bridge/pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        parser.exit(1, "invalid bridge version\n")
    package = "schoolapi-bridge-" + version
    problems = check_source(root, tracked, package)
    if problems:
        parser.exit(1, "\n".join(problems) + "\n")
    if not args.source_only:
        try:
            package_size = verify_archive(root, tracked, package)
        except (OSError, ValueError, zipfile.BadZipFile) as error:
            parser.exit(1, f"{error}\n")
        print(f"Verified {package_size} release members against tracked bridge source.")
    print("Tracked source passed the public release check.")


if __name__ == "__main__":
    main()
