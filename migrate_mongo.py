"""One-off copy of MongoDB data into Postgres. Reads MONGO_URL, writes DATABASE_URL.

    uv run --with pymongo migrate_mongo.py            # dry run: copies, verifies, rolls back
    uv run --with pymongo migrate_mongo.py --commit

Never writes to MongoDB, and refuses to run if Postgres already holds data.
"""

import os
import sys
from collections import Counter

import psycopg
from pymongo import MongoClient

from bot import DATABASE_URL, SCHEMA

TABLES = {
    "users": ("user_id", "status"),
    "links": ("user_id", "link"),
    "logs": ("level", "message", "timestamp"),
}


def main():
    commit = "--commit" in sys.argv
    mongo = MongoClient(os.environ["MONGO_URL"], tz_aware=True, serverSelectionTimeoutMS=60000)["data"]
    extra = set(mongo.list_collection_names()) - set(TABLES)
    if extra:
        sys.exit(f"Unexpected collections, not copying: {extra}")

    data = {}
    for table, columns in TABLES.items():
        docs = list(mongo[table].find().sort("_id", 1))
        bad = [d["_id"] for d in docs if set(d) != {"_id", *columns} or None in d.values()]
        if bad:
            sys.exit(f"{table}: {len(bad)} documents with unexpected fields or nulls, e.g. {bad[:5]}")
        data[table] = [tuple(d[c] for c in columns) for d in docs]

    # Mongo didn't enforce one document per user; if there are several, "verified" wins.
    users = {}
    for user_id, status in data["users"]:
        if users.get(user_id) != "verified":
            users[user_id] = status
    print(f"users: merged {len(data['users']) - len(users)} duplicates")
    data["users"] = list(users.items())

    with psycopg.connect(DATABASE_URL) as pg:
        pg.execute(SCHEMA)
        for table, columns in TABLES.items():
            cols = ", ".join(columns)
            if pg.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone():
                sys.exit(f"{table} is not empty in Postgres, aborting")
            with pg.cursor().copy(f"COPY {table} ({cols}) FROM STDIN") as copy:
                for row in data[table]:
                    copy.write_row(row)
            copied = pg.execute(f"SELECT {cols} FROM {table}").fetchall()
            if Counter(copied) != Counter(data[table]):
                sys.exit(f"{table}: Postgres contents differ from MongoDB, aborting")
            print(f"{table}: {len(copied)} rows copied and verified")
        if not commit:
            pg.rollback()
    print("COMMITTED" if commit else "DRY RUN, rolled back")


if __name__ == "__main__":
    main()
