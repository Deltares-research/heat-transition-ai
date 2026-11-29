"""Round-trip check for the log store::

    python -m src.logs

Writes one record, reads it back, and prints what it touched. Nothing here
depends on the API being up.
"""

from __future__ import annotations

import argparse
import logging
import time

from src.console import safe_console
from src.logs.blob_logger import INSTANCE_ID, setup_logging
from src.logs.config import LogsConfig
from src.logs.reader import LogQuery, LogReader, parse_since


def _check(source: str) -> int:
    config = LogsConfig.load()
    print(f"account    {config.account}")
    print(f"container  {config.container}")
    print(f"prefix     {config.prefix or '(container root)'}")
    print(f"instance   {INSTANCE_ID}")

    handler = setup_logging(source=source, console=False)
    if handler is None:
        print("\nNo handler: the log store is not configured.")
        return 1

    print(f"blob       {handler.sink.blob_name()}")

    marker = f"smoke test {time.time():.0f}"
    logging.getLogger("src.logs.check").info(
        marker, extra={"event": "logs.smoke_test", "instance": INSTANCE_ID}
    )
    handler.close()

    stats = handler.stats()
    if stats["failed"]:
        print(f"\nUpload failed; {stats['failed']} record(s) went to the fallback file.")
        return 1

    with LogReader(config) as reader:
        records, report = reader.read(
            LogQuery(source=source, since=parse_since("1h"), contains=marker)
        )

    print(f"\nwrote      {stats['written']} record(s)")
    print(f"read back  {len(records)} of {report.lines} line(s) "
          f"in {len(report.blobs)} blob(s)")

    if not records:
        print("\nThe record was written but did not come back. Check the prefix.")
        return 1

    print(f"\n  {records[-1]}")
    return 0


def main() -> int:
    safe_console()
    parser = argparse.ArgumentParser(description="Check the log store connection.")
    parser.add_argument("--source", default="check", help="log source to write under")
    args = parser.parse_args()
    try:
        return _check(args.source)
    except (RuntimeError, ConnectionError, PermissionError) as exc:
        print(f"\n{exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
