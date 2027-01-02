"""Worker thread that runs every LMDB operation."""

import queue
import time
from dataclasses import dataclass

from PySide6.QtCore import QThread, Signal


@dataclass
class Job:
    """Job for the LMDB thread."""

    title: str
    function: object
    done: object = None
    failed: object = None
    quiet: bool = False
    generation: int = 0
    cancel: object = None  # Event that interrupts it, if it can be.
    always: bool = False  # Whether it does not depend on the database.
    started: float = 0.0


class Worker(QThread):
    """Run the jobs one at a time, in order."""

    succeeded = Signal(object, object)
    errored = Signal(object, object)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.jobs = queue.Queue()

    def run(self):
        """Thread loop; ``None`` ends it."""
        while (job := self.jobs.get()) is not None:
            job.started = time.monotonic()
            try:
                result = job.function()
            except Exception as exc:  # Shown to the user.
                self.errored.emit(job, exc)
            else:
                self.succeeded.emit(job, result)
