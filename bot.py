import logging
import os

from rosterbot import commands  # noqa: F401 -- importing it registers the slash commands
from rosterbot.client import bot


def resolve_log_level(name: str | None) -> int:
    return logging.getLevelNamesMapping().get((name or "INFO").upper(), logging.INFO)


def main() -> None:
    logging.basicConfig(
        level=resolve_log_level(os.getenv("LOG_LEVEL")),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if os.getenv("LOG_LEVEL", "INFO").upper() not in logging.getLevelNamesMapping():
        logging.getLogger("rosterbot").warning("Unknown LOG_LEVEL %r; using INFO", os.getenv("LOG_LEVEL"))

    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set.")
    bot.run(token)


if __name__ == "__main__":
    main()
