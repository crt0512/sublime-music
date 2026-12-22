import os
import select
import subprocess
import sys
from time import monotonic

# A parent that forks a child and then dies without stopping it. The child would live
# for a minute, holding on to the parent's standard output all the while.
PARENT = """
import os, time
from sublime_music.child_process import exit_when_parent_dies

parent = os.getpid()
if os.fork() == 0:
    exit_when_parent_dies(poll_seconds=0.05, parent=parent)
    time.sleep(60)
    os._exit(0)
os._exit(1)
"""


def test_child_exits_when_its_parent_dies():
    # The pipe reaches its end when the last process holding it is gone, which is the
    # child. (Watching the child's PID instead is a race: it may be a zombie, or reused.)
    process = subprocess.Popen([sys.executable, "-c", PARENT], stdout=subprocess.PIPE)
    try:
        assert process.wait(30) == 1
        assert process.stdout
        deadline = monotonic() + 10
        at_end = False
        while not at_end and (remaining := deadline - monotonic()) > 0:
            if select.select([process.stdout], [], [], remaining)[0]:
                at_end = os.read(process.stdout.fileno(), 1024) == b""
        assert at_end, "the child outlived its parent"
    finally:
        if process.stdout:
            process.stdout.close()
