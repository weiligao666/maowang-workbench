"""Check the complete Git index before publishing. Run from the repository root."""

import argparse
import re
import subprocess
from pathlib import PurePosixPath


# Match each assignment separately, including quoted cookie values and Netscape rows.
# Restrict the exemption to the complete example values used in the UI and CLI.
SESSION_COOKIE = re.compile(
    rb"""(?<![\w-])SESSDATA(?:[ \t]*=[ \t]*|\t)(?P<quote>["']?)"""
    rb"""(?P<value>[^\s;"'<>\\]+)(?P=quote)""",
    re.IGNORECASE,
)
EXAMPLE_VALUES = {b"xxx", b"..."}
SECRET_FORMATS = {
    "private key": re.compile(rb"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----"),
    "access token": re.compile(
        rb"(?<![\w-])(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{60,}"
        rb"|sk-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{35})(?![\w-])"
    ),
}
LOCAL_DIRS = {"dist", "plugins", "private", "private-data", "user-data", "studio-data"}
LOCAL_FILES = {
    "cookie_v.txt", "cookies.txt", "collector_cookies.txt", "imagegen.channels.json",
    "studio_settings.json", "collector_settings.json", "live_rooms.json",
}


def scan_index(forbidden):
    index = subprocess.check_output(["git", "ls-files", "--stage", "-z"])
    entries = [entry for entry in index.split(b"\0") if entry]
    if not entries:
        raise SystemExit("Empty Git index. Run from the repository root.")
    findings = 0
    for entry in entries:
        metadata, raw_path = entry.split(b"\t", 1)
        mode, oid, stage = metadata.split()
        path = PurePosixPath(raw_path.decode("utf-8", errors="backslashreplace"))
        if stage != b"0" or mode == b"160000":
            raise SystemExit(f"Cannot scan unresolved entry or submodule: {path}")
        name = path.name.lower()
        if (any(part.lower() in LOCAL_DIRS for part in path.parts[:-1])
                or name in LOCAL_FILES
                or ((name == ".env" or name.startswith(".env.")) and name != ".env.example")):
            print(f"{path}: local runtime or configuration file")
            findings += 1
        if any(term in raw_path.lower() for term in forbidden):
            print(f"{path}: restricted release path")
            findings += 1
        blob = subprocess.check_output(["git", "cat-file", "blob", oid.decode("ascii")])
        for number, line in enumerate(blob.split(b"\n"), 1):
            kinds = [kind for kind, pattern in SECRET_FORMATS.items() if pattern.search(line)]
            if any(match["value"] not in EXAMPLE_VALUES for match in SESSION_COOKIE.finditer(line)):
                kinds.append("session cookie")
            if any(term in line.lower() for term in forbidden):
                kinds.append("restricted release text")
            if kinds:
                print(f"{path}:{number}: {', '.join(kinds)}")
                findings += 1
    print(f"Scanned {len(entries)} staged files, {findings} findings.")
    return int(findings != 0)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forbid-text", action="append", default=[],
                        help="Additional literal excluded from the public release (repeatable).")
    args = parser.parse_args()
    if subprocess.check_output(["git", "rev-parse", "--show-prefix"]).strip():
        parser.error("Run from the repository root to scan every file.")
    raise SystemExit(scan_index([value.encode().lower() for value in args.forbid_text if value]))
