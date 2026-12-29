"""Export articles into SQLite, in parallel and resumable (read-only in weclapp).

iter_id_ranges() yields blocks that were counted before and after reading. Rows
and checkpoint are committed together, so a run that ends early continues after
the last stored block: start the script again.
"""

import json
import os
import sqlite3
import time

from weclappy import (
    RangeCheckpoint,
    RequestBudget,
    Weclapp,
    WeclappAPIError,
    WeclappBudgetExceededError,
)


def main() -> None:
    try:
        tenant, api_key = os.environ["WECLAPP_TENANT"], os.environ["WECLAPP_API_KEY"]
    except KeyError as exc:
        raise SystemExit(f"Missing environment variable: {exc.args[0]}") from exc

    database = sqlite3.connect(os.environ.get("WECLAPP_EXPORT_FILE", "articles.sqlite"))
    database.execute("CREATE TABLE IF NOT EXISTS article (id INTEGER PRIMARY KEY, data TEXT)")
    database.execute(
        "CREATE TABLE IF NOT EXISTS progress "
        "(entity TEXT PRIMARY KEY, window_end INTEGER, checkpoint TEXT)"
    )
    saved = database.execute(
        "SELECT window_end, checkpoint FROM progress WHERE entity = 'article'"
    ).fetchone()
    # A checkpoint belongs to one window, so the window is stored next to it. A later
    # window for changes should begin a few minutes before this end; rows are stored by id.
    end = saved[0] if saved else int(time.time() * 1000) - 60_000
    resume = RangeCheckpoint.from_json(saved[1]) if saved else None

    try:
        with Weclapp.for_tenant(tenant, api_key) as client:
            for block in client.iter_id_ranges(
                "article",
                properties=["articleNumber", "name"],
                window=(None, end),
                resume=resume,
                budget=RequestBudget(max_requests=500, max_seconds=300),
            ):
                with database:  # rows and checkpoint in one transaction
                    database.executemany(
                        "INSERT OR REPLACE INTO article VALUES (?, ?)",
                        [(int(row["id"]), json.dumps(row)) for row in block.rows],
                    )
                    database.execute(
                        "INSERT OR REPLACE INTO progress VALUES ('article', ?, ?)",
                        (end, block.checkpoint.to_json()),
                    )
                print(f"{len(block.rows)} rows up to id {block.checkpoint.after}")
    except WeclappBudgetExceededError as exc:
        raise SystemExit(f"Budget used up ({exc.limit}); run again to continue") from exc
    except WeclappAPIError as exc:
        raise SystemExit(f"{exc}; run again to continue") from exc
    finally:
        database.close()
    print("Complete")


if __name__ == "__main__":
    main()
