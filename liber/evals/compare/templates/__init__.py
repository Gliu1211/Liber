"""The templates of the quality test, one file per kind of task (ADR 0032).

How to write one is in `chats`. To read one as the chat it makes:

    uv run python -m liber.evals.compare --show release_walkthrough
"""

from liber.evals.compare.templates.changes_of_mind import RELEASE_WALKTHROUGH
from liber.evals.compare.templates.dead_ends import SLOW_SERVICE

TEMPLATES = (RELEASE_WALKTHROUGH, SLOW_SERVICE)
