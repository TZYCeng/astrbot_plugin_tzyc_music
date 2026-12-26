"""Discover tests in an isolated process; publish aggregate counts only."""

import ipaddress
import os
import site
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class Counts(unittest.TestResult):
    def __init__(self):
        super().__init__()
        self.passed = 0

    def addSuccess(self, test):
        self.passed += 1


def offline_only(event, args):
    """Reject external resolution, non-loopback sockets and real child processes."""
    if event in {"subprocess.Popen", "os.system", "os.posix_spawn"}:
        raise PermissionError("offline tests cannot start programs")
    if event in {"socket.connect", "socket.bind", "socket.sendto"}:
        address = args[1]
        if not isinstance(address, tuple):
            return
        host = address[0]
    elif event in {"socket.getaddrinfo", "socket.gethostbyname"}:
        host = args[0]
    else:
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise PermissionError("offline tests require loopback")


def run(destination):
    if os.environ.get("NCM_RELEASE_SMOKE") != "1":
        sys.addaudithook(offline_only)
    suite = unittest.defaultTestLoader.discover(
        str(ROOT / "tests"), top_level_dir=str(ROOT)
    )
    result = Counts()
    suite.run(result)
    failed = len(result.failures) + len(result.errors) + len(result.unexpectedSuccesses)
    skipped = len(result.skipped) + len(result.expectedFailures)
    Path(destination).write_text(
        f"{result.passed} {failed} {skipped}", encoding="ascii"
    )


def main():
    passed, failed, skipped = 0, 1, 0
    try:
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "counts"
            allowed = {"SYSTEMROOT", "WINDIR", "LANG", "LC_ALL", "TZ"}
            if sys.argv[1:] == ["--ci-release"]:
                allowed.update({"NCM_RELEASE_SMOKE", "NCM_SMOKE_DIR", "PATH"})
            env = {key: os.environ[key] for key in allowed if key in os.environ}
            env.update(TEMP=directory, TMP=directory, TMPDIR=directory)
            if os.name == "nt" and site.ENABLE_USER_SITE:
                userbase = site.getuserbase()
                if userbase:
                    env["PYTHONUSERBASE"] = userbase
            subprocess.run(
                [
                    sys.executable,
                    "-B",
                    str(Path(__file__).resolve()),
                    "--worker",
                    str(target),
                ],
                env=env,
                cwd=ROOT,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=True,
            )
            counts = tuple(map(int, target.read_text(encoding="ascii").split()))
            if (
                len(counts) == 3
                and all(0 <= n < 1_000_000 for n in counts)
                and sum(counts)
            ):
                passed, failed, skipped = counts
    except Exception:
        pass
    print(f"passed={passed} failed={failed} skipped={skipped}")
    return int(failed != 0 or passed == 0)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--worker":
        run(sys.argv[2])
    else:
        sys.exit(main())
