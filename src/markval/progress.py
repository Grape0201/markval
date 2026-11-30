"""Terminal progress bars, spinners, and stderr step logging using Rich."""

from __future__ import annotations

import logging
import threading
from collections.abc import Generator
from contextlib import contextmanager

from rich.console import Console
from rich.logging import RichHandler
from rich.progress import (
    BarColumn,
    MofNCompleteColumn,
    Progress,
    SpinnerColumn,
    TaskID,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)

err_console = Console(stderr=True)

_lock = threading.RLock()
_active_progress: Progress | None = None


class TaskHandle:
    """Thin wrapper around a Rich Progress task."""

    def __init__(self, progress: Progress, task_id: TaskID) -> None:
        self._progress = progress
        self._task_id = task_id

    def advance(self, n: float = 1) -> None:
        self._progress.advance(self._task_id, advance=n)

    def update(self, *, description: str | None = None, completed: float | None = None) -> None:
        self._progress.update(
            self._task_id,
            description=description,
            completed=completed,
        )


def configure_logging(level: int = logging.WARNING) -> None:
    """Attach a RichHandler to the `markval` logger if none is configured."""
    logger = logging.getLogger("markval")
    if logger.handlers:
        return
    handler = RichHandler(
        console=err_console,
        show_path=False,
        show_time=False,
        markup=False,
    )
    handler.setLevel(level)
    logger.addHandler(handler)
    logger.setLevel(level)
    logger.propagate = False


def log_step(message: str) -> None:
    """Print a concise status message to stderr without corrupting stdout."""
    err_console.print(f"[cyan]•[/cyan] {message}", highlight=False)


def _make_progress() -> Progress:
    return Progress(
        SpinnerColumn(),
        TextColumn("[progress.description]{task.description}"),
        BarColumn(),
        MofNCompleteColumn(),
        TaskProgressColumn(),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
        console=err_console,
        transient=True,
        disable=not err_console.is_terminal,
    )


@contextmanager
def progress_task(description: str, total: int | None = None) -> Generator[TaskHandle]:
    """Run a progress-tracked task on stderr, safely nesting if a Progress is already active."""
    global _active_progress
    with _lock:
        existing = _active_progress
        if existing is not None:
            task_id = existing.add_task(description, total=total)
            owns_progress = False
            prog = existing
        else:
            prog = _make_progress()
            prog.start()
            _active_progress = prog
            task_id = prog.add_task(description, total=total)
            owns_progress = True

    try:
        yield TaskHandle(prog, task_id)
    finally:
        with _lock:
            if owns_progress:
                _active_progress = None
                prog.stop()
            else:
                prog.remove_task(task_id)


@contextmanager
def status_step(message: str) -> Generator[None]:
    """Show an indeterminate spinner (or log line when non-interactive) for a blocking step."""
    with _lock:
        existing = _active_progress
    if existing is not None:
        with progress_task(message, total=None):
            yield
        return

    if err_console.is_terminal:
        with err_console.status(message):
            yield
    else:
        log_step(message)
        yield
