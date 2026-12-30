"""Processes that have the database open, and what they are reading.

LMDB only knows the process, the thread and the transaction of each reader.
The rest comes from ``/proc``, so elsewhere than on Linux it is missing.

The files are never opened here, only looked at: closing the lock file would
release the locks of this process.
"""

import os
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

from .core import data_file, identify

try:
    import pwd
except ImportError:  # Windows
    pwd = None

PROC = Path('/proc')
DELETED = ' (deleted)'
READ_ONLY = 'Read only'
READ_WRITE = 'Read and write'


@dataclass
class Process:
    """Process that uses the database; what is unknown is empty."""

    pid: int
    name: str = ''
    command: str = ''
    user: str = ''
    started: float | None = None
    access: str = ''
    old_file: bool = False  # It has a data file that was replaced.
    slots: int = 0  # In the table of readers.
    # Thread and transaction of the reads in progress.
    reading: list = field(default_factory=list)

    @property
    def own(self):
        """Tell whether it is this program."""
        return self.pid == os.getpid()

    @property
    def oldest(self):
        """Oldest transaction being read, or ``None``."""
        return min((txnid for _, txnid in self.reading), default=None)


@dataclass
class Usage:
    """Who uses the database at a moment."""

    processes: list
    last_txnid: int
    released: int = 0  # Slots of dead processes.
    listing: str = ''  # The table of readers as LMDB gives it.

    def behind(self, process):
        """Transactions committed since the oldest version it reads."""
        return (0 if process.oldest is None
                else max(0, self.last_txnid - process.oldest))

    def holder(self):
        """Process that keeps the oldest version, if it is not the last."""
        late = [process for process in self.processes if self.behind(process)]
        return min(late, key=lambda process: process.oldest, default=None)


def parse_readers(listing):
    """Yield process, thread and transaction of each slot.

    The transaction is ``None`` if the slot is not reading.
    """
    for line in listing.splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[0].isdecimal():
            yield (int(parts[0]), parts[1],
                   int(parts[2]) if parts[2].isdecimal() else None)


def open_files(path):
    """Find the processes with a data file open.

    Those of other users cannot be examined without being an administrator.

    Returns:
        A dictionary with the access and whether the file is an old one, for
        each process.
    """
    result, wanted = {}, identify(path)
    for folder in PROC.glob('[0-9]*/fd'):
        try:
            entries = os.listdir(folder)
        except OSError:
            continue  # Of another user, or it has just ended.
        for entry in entries:
            with suppress(OSError, ValueError):
                # The name goes first: asking about a file in a network that
                # does not answer would wait forever.
                target = os.readlink(folder / entry)
                if os.path.basename(target.removesuffix(
                        DELETED)) != path.name:
                    continue
                current = identify(folder / entry) == wanted
                if not current and target != f'{path}{DELETED}':
                    continue
                flags = next(
                    int(line.split()[1], 8) for line
                    in (folder.parent / 'fdinfo' / entry).read_text(
                        ).splitlines() if line.startswith('flags:'))
                pid = int(folder.parent.name)
                # It may be open several times: writing in any of them counts.
                access, old = result.get(pid, (READ_ONLY, False))
                result[pid] = (READ_WRITE if flags & os.O_ACCMODE else access,
                               old or not current)
    return result


def describe(process):
    """Fill in what the system knows about a process."""
    folder = PROC / str(process.pid)
    with suppress(OSError):
        process.name = (folder / 'comm').read_text(errors='replace').strip()
        process.command = (folder / 'cmdline').read_text(
            errors='replace').replace('\0', ' ').strip()
        owner = folder.stat().st_uid
        process.user = str(owner)
        with suppress(KeyError):
            process.user = pwd.getpwuid(owner).pw_name
    with suppress(OSError, ValueError, IndexError):
        # The name, in parentheses, may have spaces. After it, the 20th field
        # is the start, in ticks since the system booted.
        ticks = int((folder / 'stat').read_text(errors='replace').rpartition(
            ')')[2].split()[19])
        uptime = float((PROC / 'uptime').read_text().split()[0])
        process.started = (time.time() - uptime
                           + ticks / os.sysconf('SC_CLK_TCK'))


def find_usage(manager):
    """List the processes, after releasing the slots of dead ones."""
    released, listing = manager.clean_readers(), manager.readers()
    found = {}
    for pid, thread, txnid in parse_readers(listing):
        process = found.setdefault(pid, Process(pid))
        process.slots += 1
        if txnid is not None:
            process.reading.append((thread, txnid))
    for pid, (access, old) in open_files(
            data_file(manager.path, manager.subdir)).items():
        process = found.setdefault(pid, Process(pid))
        process.access, process.old_file = access, old
    for process in found.values():
        describe(process)
    # Afterwards, so that no reader is ahead of it.
    return Usage(sorted(found.values(), key=lambda process: process.pid),
                 manager.last_txnid(), released, listing)
