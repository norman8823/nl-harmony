"""Managed subprocess interruption using the existing queue's durable stop barrier.

Only callers creating their own new process session may use monitor(). No PID
discovery, agent-session scanning, dispatch or provider calls occur here.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import signal
import subprocess
import threading
import time

ENV = "HARMONY_ORCHESTRATION_QUEUE"


def requested(path) -> bool:
    if not path:
        return False
    try:
        scope_raw = os.environ.get("HARMONY_SCOPED_EXECUTION")
        if scope_raw and str(path) == os.environ.get(ENV):
            scope = json.loads(scope_raw)
            queue = json.loads(Path(path).read_text())
            projects_path = Path(path).parent.parent / "projects.json"
            projects = json.loads(projects_path.read_text()) if projects_path.exists() else {}
            row = projects.get("projects", {}).get(scope.get("repository"), {})
            if (scope.get("operation_id") and queue.get("orchestration_stop") == scope.get("queue_stop")
                    and queue.get("stop_generation", 0) == scope.get("stop_generation")
                    and row.get("stop_generation", 0) == scope.get("repository_stop_generation")
                    and (projects.get("controls") != "repository" or row.get("mode") == "managed")):
                return False
            return True
        settings = Path(path).parent.parent / "projects.json"
        if settings.exists() and json.loads(settings.read_text()).get("controls") == "repository":
            return False  # phase admission is governed by the repository's mode and pause state
        doc = json.loads(Path(path).read_text())
        return doc.get("orchestration_stop") is not None if doc.get("kind") == "execution-queue/v1" else True
    except FileNotFoundError:
        return False
    except (OSError, ValueError, TypeError, AttributeError):
        return True  # uncertain control state never permits another managed launch


def group_alive(pid: int) -> bool:
    try:
        os.killpg(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    try:
        rows = subprocess.run(["ps", "-ax", "-o", "pgid=", "-o", "stat="],
                              capture_output=True, text=True, timeout=2)
        if rows.returncode:
            return True
        return any(len(w := row.split()) >= 2 and w[0] == str(pid) and not w[1].startswith("Z")
                   for row in rows.stdout.splitlines())
    except (OSError, subprocess.SubprocessError):
        return True


def monitor(child: subprocess.Popen, queue_path, done: threading.Event, interrupted: threading.Event, stop_check=None):
    """Request graceful shutdown of this caller's new session; never force kill.

    Keep the caller/worker lock alive until the owned group actually exits.
    A non-exiting worker consequently stays Stopping, including across polls.
    """
    while not done.wait(.1):
        try:
            additional_stop = bool(stop_check and stop_check())
        except Exception:
            additional_stop = True  # uncertain repository control state fails closed
        if not requested(queue_path) and not additional_stop:
            continue
        interrupted.set()
        if child.poll() is None:
            try:
                if os.getpgid(child.pid) == child.pid:
                    os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        return


def wait_group(child, interrupted):
    if interrupted.is_set():
        while group_alive(child.pid):
            time.sleep(.1)


def communicate(child, queue_path, *, input=None, timeout=None):
    """Communicate with a newly session-owned managed child, keeping shutdown proof until exit."""
    done, interrupted = threading.Event(), threading.Event()
    watcher = threading.Thread(target=monitor, args=(child, queue_path, done, interrupted), daemon=True)
    watcher.start()
    try:
        output = child.communicate(input=input, timeout=timeout)
        wait_group(child, interrupted)
        return output, interrupted.is_set()
    finally:
        done.set()
        watcher.join(timeout=3)
