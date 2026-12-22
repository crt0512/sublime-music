"""Helpers for the app's worker processes"""

import multiprocessing
import os
import threading
from time import sleep
from typing import Optional


def exit_when_parent_dies(poll_seconds: float = 1.0, parent: Optional[int] = None):
    """
    Call in a child process: makes it exit soon after its parent is gone.

    The children are told to stop when the app quits, but not when it crashes or is
    killed. A forked child holds copies of the app's connections (among them the one to
    the session bus, which keeps the app's name taken there), so one that lived on made
    every later start of the app look like "already running" and do nothing.

    :param parent: the parent's PID, if the caller knows it from before the fork.
    """
    if parent is None:
        # What multiprocessing recorded when it started this process is right even if
        # the parent is gone already; asking the OS now would then name its new parent.
        process = multiprocessing.parent_process()
        parent = process.pid if process and process.pid else os.getppid()

    def watch():
        while os.getppid() == parent:
            sleep(poll_seconds)
        os._exit(0)

    threading.Thread(target=watch, name="parent-watch", daemon=True).start()
