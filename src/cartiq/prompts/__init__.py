"""Bot prompts, kept as text files in the ``prompts/`` package data directory."""

from importlib.resources import files

_DIR = files(__package__)


def _read(name: str) -> str:
    return (_DIR / name).read_text(encoding="utf-8")


PROMPT_VERSION = int(_read("VERSION"))
SYSTEM_PROMPT = _read("system.txt")  # has a {today} placeholder
WRITE_PROMPT = _read("write.txt")
REVIEW_PROMPT = _read("review.txt")
OFFERS_PROMPT = _read("offers.txt")
LIST_PROMPT = _read("list.txt")
