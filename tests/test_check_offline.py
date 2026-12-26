"""Exercise the offline runner without launching a worker or opening a socket."""

import io
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import check_offline


class OfflineRunnerTests(unittest.TestCase):
    def simulate(self, report):
        output = io.StringIO()
        with (
            patch.object(sys, "argv", ["check_offline.py"]),
            patch.object(os, "environ", {"NCM_RELEASE_SMOKE": "1", "UNRELATED": "on"}),
            patch.object(check_offline, "site") as site,
            patch.object(tempfile, "TemporaryDirectory") as directory,
            patch.object(subprocess, "run") as launch,
            patch.object(Path, "read_text", side_effect=[report]),
            redirect_stdout(output),
            redirect_stderr(output),
        ):
            site.ENABLE_USER_SITE = True
            site.getuserbase.return_value = "."
            directory.return_value.__enter__.return_value = "."
            status = check_offline.main()
        self.assertEqual(launch.call_count, 1)
        return status, output.getvalue(), launch.call_args.kwargs

    def test_default_run_isolates_worker_and_reports_counts_only(self):
        status, output, options = self.simulate("4 0 2")
        self.assertEqual((status, output), (0, "passed=4 failed=0 skipped=2\n"))
        self.assertTrue(options["check"])
        for stream in ("stdin", "stdout", "stderr"):
            self.assertEqual(options[stream], subprocess.DEVNULL)
        keys = set(options["env"])
        self.assertTrue({"TMP", "TEMP", "TMPDIR"} <= keys)
        self.assertTrue(keys.isdisjoint({"NCM_RELEASE_SMOKE", "UNRELATED"}))
        self.assertEqual("PYTHONUSERBASE" in keys, os.name == "nt")

    def test_failed_and_all_skipped_runs_exit_nonzero(self):
        for report in ("2 1 0", "0 0 2"):
            with self.subTest(report=report):
                status, output, _ = self.simulate(report)
                self.assertNotEqual(status, 0)
                expected = "passed={} failed={} skipped={}\n".format(*report.split())
                self.assertEqual(output, expected)

    def test_missing_or_invalid_report_does_not_echo_errors(self):
        for report in (
            OSError("unavailable"),
            "",
            "0 0 0",
            "4 -1 0",
            "1000000 0 0",
            "2 0 1 extra",
        ):
            with self.subTest(report=report):
                status, output, _ = self.simulate(report)
                self.assertNotEqual(status, 0)
                self.assertEqual(output, "passed=0 failed=1 skipped=0\n")

    def test_offline_policy_limits_network_and_processes(self):
        for event in ("socket.connect", "socket.bind", "socket.sendto"):
            with self.subTest(event=event):
                for host in ("127.0.0.1", "::1"):
                    check_offline.offline_only(event, (None, (host, 0)))
                with self.assertRaises(PermissionError):
                    check_offline.offline_only(event, (None, ("192.0.2.1", 0)))
        for event in ("socket.getaddrinfo", "socket.gethostbyname"):
            with self.assertRaises(PermissionError):
                check_offline.offline_only(event, ("offline.invalid",))
        for event in ("subprocess.Popen", "os.system", "os.posix_spawn"):
            with self.assertRaises(PermissionError):
                check_offline.offline_only(event, ())
