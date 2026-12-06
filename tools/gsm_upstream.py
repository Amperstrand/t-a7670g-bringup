#!/usr/bin/env python3
"""gsm_upstream.py — one modem layer, carried as copies

The A7670G modem layer, gsm_upstream.c and gsm_upstream.h, is the same text
in every project that drives this board. It is edited in one place, the copy
in examples/02-ap-lte-relay/main, and carried to the others as it is:

  t-a7670g-bringup   examples/03-sms-loopback/main
  t-a7670g-tollgate  tollgate-poc-sources
  tollgate-s3-rs     apps/bolty-esp32/components/gsm_upstream

Usage, from the repository root:

  gsm_upstream.py               compare every copy with the canonical one
  gsm_upstream.py push          copy the canonical one over the rest, then compare
  gsm_upstream.py --selftest    exercise the comparison on made-up copies

A copy that differs is DRIFT, reported at the first line that differs. A
project that is not checked out is not checked. The other projects are
looked up next to this one, or under --siblings. A difference is fixed in
the canonical copy and pushed, never in a copy; push leaves alone a copy
with uncommitted changes.

Exit codes: 0 the copies are one text, 1 a copy differs, 2 a file could not
be read or written.
"""

import argparse
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

HOME = "t-a7670g-bringup"
FILES = ("gsm_upstream.c", "gsm_upstream.h")
CANONICAL = "examples/02-ap-lte-relay/main"
COPIES = (
    "examples/03-sms-loopback/main",
    ("t-a7670g-tollgate", "tollgate-poc-sources"),
    ("tollgate-s3-rs", "apps/bolty-esp32/components/gsm_upstream"),
)
# The PoC's build tree is assembled from the tollgate mirror and is not
# tracked: it is reported when it is behind, and never written.
ASSEMBLED = ("t-a7670g-tollgate", "tollgate-poc/main")


class FileError(Exception):
    pass


def read(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as e:
        raise FileError("%s: %s" % (path, e.strerror))


def write(path, data):
    try:
        with open(path, "wb") as f:
            f.write(data)
    except OSError as e:
        raise FileError("%s: %s" % (path, e.strerror))


def dirty(repo, path):
    """True when the file has uncommitted changes in that repository."""
    status = subprocess.run(["git", "-C", repo, "status", "--porcelain", "--", path],
                            capture_output=True, text=True)
    return bool(status.stdout.strip())


def how(a, b):
    """What differs between two texts, for a report line."""
    xa, ya = a.splitlines(), b.splitlines()
    for n in range(max(len(xa), len(ya))):
        x = xa[n] if n < len(xa) else None
        y = ya[n] if n < len(ya) else None
        if x != y:
            return "differs at line %d" % (n + 1)
    return "differs in its line endings"


def check(root, siblings, push, out):
    """Compare every copy with the canonical one; with push, overwrite the
    copies that differ first. Returns the number of copies that differ."""
    canonical = {name: read(os.path.join(root, CANONICAL, name)) for name in FILES}
    digest = hashlib.sha256(b"".join(canonical[name] for name in FILES)).hexdigest()[:12]
    out("modem layer: %s, one text (%s). Canonical copy: %s" % (", ".join(FILES), digest, CANONICAL))
    drift = 0
    for copy in COPIES:
        project, place = copy if isinstance(copy, tuple) else (HOME, copy)
        base = root if project == HOME else os.path.normpath(os.path.join(siblings, project))
        if not os.path.isdir(base):
            out("  not checked  %s is not checked out" % project)
            continue
        target = os.path.join(base, place)
        for name in FILES:
            data = read(os.path.join(target, name))
            if data == canonical[name]:
                continue
            where = "%s %s: %s" % (project, place, name)
            if not push:
                out("  drift        %s %s" % (where, how(canonical[name], data)))
                drift += 1
            elif dirty(base, os.path.join(place, name)):
                out("  drift        %s has uncommitted changes here and is left alone" % where)
                drift += 1
            else:
                write(os.path.join(target, name), canonical[name])
                out("  pushed       %s" % where)
        if all(read(os.path.join(target, name)) == canonical[name] for name in FILES) and not push:
            out("  ok           %s %s" % (project, place))
    tree = os.path.normpath(os.path.join(siblings, *ASSEMBLED))
    if os.path.isdir(tree):
        behind = [name for name in FILES if os.path.exists(os.path.join(tree, name))
                  and read(os.path.join(tree, name)) != canonical[name]]
        if behind:
            out("  note         %s is assembled from the mirror and behind: %s. "
                "scripts/assemble-poc.sh brings it up to date" % ("/".join(ASSEMBLED), ", ".join(behind)))
    return drift


def selftest():
    """Made-up copies in a temporary directory: the comparison, the push and
    what is only reported."""
    def put(siblings, copy, text):
        project, place = copy if isinstance(copy, tuple) else (HOME, copy)
        target = os.path.join(siblings, project, place)
        os.makedirs(target, exist_ok=True)
        for name in FILES:
            write(os.path.join(target, name), text)

    def run(siblings, push=False):
        lines = []
        return check(os.path.join(siblings, HOME), siblings, push, lines.append), lines

    cases = []
    with tempfile.TemporaryDirectory() as directory:
        siblings = os.path.join(directory, "src")
        for copy in (CANONICAL,) + COPIES:
            put(siblings, copy, b"one\ntwo\n")
        drift, lines = run(siblings)
        cases.append(("one text everywhere", drift == 0 and [line.split()[0] for line in lines[1:]] == ["ok"] * 3))

        put(siblings, COPIES[1], b"one\nTwo\n")
        drift, lines = run(siblings)
        cases.append(("a line that differs", drift == 2 and
                      "  drift        t-a7670g-tollgate tollgate-poc-sources: gsm_upstream.c differs at line 2" in lines[2]))

        put(siblings, COPIES[1], b"one\r\ntwo\r\n")
        drift, lines = run(siblings)
        cases.append(("other line endings", drift == 2 and "gsm_upstream.c differs in its line endings" in lines[2]))

        repo = os.path.join(siblings, "t-a7670g-tollgate")
        git = ["git", "-C", repo, "-c", "user.name=selftest", "-c", "user.email=selftest@invalid"]
        subprocess.run(["git", "init", "-q", repo], check=True)
        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "copies"], check=True)
        put(siblings, COPIES[1], b"one\ntwo\nedit\n")
        drift, lines = run(siblings, push=True)
        cases.append(("push leaves uncommitted changes alone", drift == 2 and
                      "has uncommitted changes here and is left alone" in lines[2] and
                      read(os.path.join(repo, "tollgate-poc-sources", "gsm_upstream.c")) == b"one\ntwo\nedit\n"))

        subprocess.run(git + ["add", "-A"], check=True)
        subprocess.run(git + ["commit", "-q", "-m", "edit"], check=True)
        drift, lines = run(siblings, push=True)
        cases.append(("push makes them one text", drift == 0 and sum("pushed" in line for line in lines) == 2 and
                      read(os.path.join(repo, "tollgate-poc-sources", "gsm_upstream.c")) == b"one\ntwo\n"))

        shutil.rmtree(os.path.join(siblings, "tollgate-s3-rs"))
        drift, lines = run(siblings)
        cases.append(("a project that is not checked out", drift == 0 and "not checked  tollgate-s3-rs" in lines[-1]))

        put(siblings, ASSEMBLED, b"old\n")
        drift, lines = run(siblings)
        cases.append(("an assembled tree that is behind", drift == 0 and
                      "  note         " in lines[-1] and "behind: gsm_upstream.c, gsm_upstream.h" in lines[-1]))
    bad = [name for name, ok in cases if not ok]
    for name, ok in cases:
        print("%-40s %s" % (name, "ok" if ok else "FAILED"))
    print("selftest: %d of %d cases ok" % (len(cases) - len(bad), len(cases)))
    return 1 if bad else 0


def main(argv):
    default_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    ap = argparse.ArgumentParser(prog="gsm_upstream.py",
                                 description="One modem layer: compare, or push, the copies of gsm_upstream.")
    ap.add_argument("command", nargs="?", choices=("push",), help="push: copy the canonical one over the rest first")
    ap.add_argument("--root", default=default_root, help="this repository (default: the directory above tools/)")
    ap.add_argument("--siblings", help="where the other projects are checked out (default: next to this repository)")
    ap.add_argument("--selftest", action="store_true", help="exercise the comparison on made-up copies and exit")
    args = ap.parse_args(argv)
    if args.selftest:
        return selftest()
    siblings = args.siblings or os.path.dirname(os.path.abspath(args.root))
    try:
        drift = check(args.root, siblings, args.command == "push", print)
    except FileError as e:
        print("error: %s" % e, file=sys.stderr)
        return 2
    if drift:
        print("%d file%s differ from %s" % (drift, "s" if drift != 1 else "", CANONICAL), file=sys.stderr)
        return 1
    print("%s: one text" % ("push" if args.command == "push" else "copies"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
