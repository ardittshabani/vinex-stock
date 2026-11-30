"""Numbered database migrations.

The database remembers which version it is at (PRAGMA user_version, stored in the file itself). At start-up
every migration with a higher number runs, in order, each in its own transaction: it applies completely or not
at all, and the version moves on only when it succeeded. Before an existing database is upgraded, a backup is
taken. If a migration fails, the app does not start (it never runs on a half-upgraded database) and the log
names the migration and the backup.

Adding a change to the database: append a function to MIGRATIONS in app.py with the next number. Never edit or
renumber one that has been released - databases out there have already run it.

Databases from before this mechanism are at version 0; every migration is written so it is safe on a database
that already has its change (IF NOT EXISTS, column checks, flags), so they upgrade cleanly too.
"""
import sqlite3


class MigrationFailed(RuntimeError):
    pass


def statements(sql):
    """Split a script into single statements, keeping trigger bodies (BEGIN ... END;) whole.
    (executescript would commit any open transaction first, so migrations run statement by statement.)"""
    out, buf = [], ""
    for part in sql.split(";"):
        buf += part + ";"
        if sqlite3.complete_statement(buf):
            if buf.strip(" \n\t;"):
                out.append(buf.strip())
            buf = ""
    if buf.strip(" \n\t;"):
        out.append(buf.strip())
    return out


def has_column(db, table, column):
    return column in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}


def version(db):
    return db.execute("PRAGMA user_version").fetchone()[0]


def apply(db, migrations, backup=None, log=print):
    """Run the pending migrations. `migrations`: [(number, name, fn, in_transaction)], numbers 1, 2, 3 ...
    fn(db) makes the change; with in_transaction False it manages its own transaction (e.g. table rebuilds that
    need foreign keys switched off) and must set the version itself with set_version().
    `backup()` is called once before the first migration on a database that already holds data."""
    numbers = [m[0] for m in migrations]
    if numbers != list(range(1, len(migrations) + 1)):
        raise ValueError("migrations must be numbered 1, 2, 3 ... without gaps")
    current = version(db)
    pending = [m for m in migrations if m[0] > current]
    if not pending:
        return []
    has_data = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' LIMIT 1").fetchone()
    if has_data and backup:
        where = backup()
        log(f"[migrate] backup before upgrading from version {current}: {where}")
    done = []
    for number, name, fn, in_transaction in pending:
        try:
            if in_transaction:
                db.execute("BEGIN IMMEDIATE")
                fn(db)
                set_version(db, number)
                db.execute("COMMIT")
            else:
                fn(db)
                if version(db) != number:
                    raise MigrationFailed(f"migration {number} did not set the version")
        except Exception as e:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise MigrationFailed(f"migration {number} ({name}) failed and was rolled back: {e}. "
                                  f"The database stays at version {version(db)}.") from e
        log(f"[migrate] {number}: {name}")
        done.append(number)
    return done


def set_version(db, number):
    db.execute(f"PRAGMA user_version = {int(number)}")
