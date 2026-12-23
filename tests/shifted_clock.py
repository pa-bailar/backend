"""The clock moved to CLOCK_AT (an ISO time with its zone), for the whole suite: `CLOCK_AT=2027-01-09T23:30:00-05:00
pytest`. A test with fixed dates while the code reads the real clock passes until the calendar reaches them, and then
blocks every pull request, the bot's that add accounts included: two tests would have from 2 January 2027 (the audit of
23 Dec 2026). ci runs the suite a week, a month and months ahead, as the site's does.

conftest.py calls it before anything imports `datetime`'s class."""

import datetime as module
import os


def shift() -> None:
    target = os.environ.get("CLOCK_AT")
    if not target:
        return
    real = module.datetime
    ahead = real.fromisoformat(target) - real.now(module.UTC)

    class AnyDatetime(type):
        """Real ones (pydantic's, a file's) are instances of the shifted class too."""

        def __instancecheck__(cls, item: object) -> bool:
            return isinstance(item, real)

        def __subclasscheck__(cls, other: type) -> bool:
            return issubclass(other, real)

    class Shifted(real, metaclass=AnyDatetime):
        @classmethod
        def now(cls, tz: module.tzinfo | None = None) -> module.datetime:
            moment = real.now(module.UTC) + ahead
            return moment.astimezone(tz) if tz else moment.astimezone().replace(tzinfo=None)

    module.datetime = Shifted  # type: ignore[misc]
