"""Add a run's posted stories to the newest saved list, for the workflow's save job:

    python -m newsbot.merge_state STARTED_FROM THIS_RUN SAVED

STARTED_FROM is data/posted.json as the run found it, THIS_RUN is the file the run wrote, and SAVED is
the newest data/posted.json on GitHub, which is updated in place. Stories another run saved in the
meantime are kept, and stories this run dropped for being old stay dropped. Before this, two runs close
together failed on a git conflict, and the next run posted the lost run's stories again.

It imports only the standard library and newsbot.state: the save job holds a token that can push to
the repository, and it runs on a fresh machine where no package from PyPI was installed.
"""

import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from newsbot.state import (
    BotState,
    StateCorruptError,
    load_state,
    merge_states,
    save_state,
    without_removed,
)

log = logging.getLogger("newsbot.merge_state")

EXIT_OK, EXIT_BAD_INPUT = 0, 2


def main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 3:
        log.error("Usage: python -m newsbot.merge_state STARTED_FROM THIS_RUN SAVED")
        return EXIT_BAD_INPUT
    started_path, ours_path, saved_path = (Path(arg) for arg in args)
    if not ours_path.exists():
        log.error("This run's list %s was not found; the saved list is left as it is.", ours_path)
        return EXIT_BAD_INPUT
    try:
        ours = load_state(ours_path)
    except StateCorruptError as exc:
        log.error("This run's list could not be read (%s); the saved list is left as it is.", exc)
        return EXIT_BAD_INPUT
    started = _read_or_empty(started_path, "The list this run started from")
    saved = _read_or_empty(saved_path, "The saved list")
    save_state(saved_path, merge_states(without_removed(saved, before=started, after=ours), ours))
    return EXIT_OK


def _read_or_empty(path: Path, what: str) -> BotState:
    """A missing file is an empty list. So is a broken one, with a warning: this run's list replaces it."""
    try:
        return load_state(path)
    except StateCorruptError as exc:
        log.warning("%s could not be read (%s); it counts as empty.", what, exc)
        return BotState.empty()


if __name__ == "__main__":  # pragma: no cover
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    sys.exit(main())
