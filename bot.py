import logging
import os

from rosterbot import commands  # noqa: F401 -- importing it registers the slash commands
from rosterbot.client import bot


def parse_log_level(name: str | None) -> tuple[int, bool]:
    """Return the level for LOG_LEVEL and whether it was recognized; blank means unset."""
    level = logging.getLevelNamesMapping().get((name or "").strip().upper() or "INFO")
    return (logging.INFO, False) if level is None else (level, True)


def resolve_log_level(name: str | None) -> int:
    return parse_log_level(name)[0]


def main() -> None:
    name = os.getenv("LOG_LEVEL")
    level, recognized = parse_log_level(name)
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not recognized:
        logging.getLogger("rosterbot").warning("Unknown LOG_LEVEL %r; using INFO", name)

    token = os.getenv("DISCORD_TOKEN")
    if not token:
        raise RuntimeError("DISCORD_TOKEN is not set.")
    # basicConfig owns logging; discord.py would otherwise add a second handler.
    bot.run(token, log_handler=None)


if __name__ == "__main__":
    main()
