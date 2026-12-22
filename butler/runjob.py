#!/usr/bin/env python3
"""Tiny supervisor for one butler job.

Usage: runjob.py <job_dir> -- <command...>

Runs the command with stdout and stderr appended to <job_dir>/output.log,
passes SIGTERM and SIGINT on to it (so the job can save a checkpoint), and
writes the exit code to <job_dir>/exitcode when it ends. Because the exit code
is on disk, the butler daemon can restart and still learn how a job ended.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path


def main() -> int:
    job_dir = Path(sys.argv[1])
    cmd = sys.argv[sys.argv.index("--") + 1:]
    with open(job_dir / "output.log", "ab", buffering=0) as out:
        child = subprocess.Popen(cmd, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)

        def forward(signum, _frame):
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

        signal.signal(signal.SIGTERM, forward)
        signal.signal(signal.SIGINT, forward)
        rc = child.wait()
        if rc < 0:  # killed by a signal: report it the way a shell would
            out.write(f"\n[butler] job process ended by signal {-rc}\n".encode())
            rc = 128 - rc
    tmp = job_dir / "exitcode.tmp"
    tmp.write_text(str(rc))
    os.replace(tmp, job_dir / "exitcode")
    return rc


if __name__ == "__main__":
    sys.exit(main())
