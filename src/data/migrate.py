"""Apply the SQL migrations in ``backend/migrations`` in filename order.

Each file runs once, in its own transaction, and is recorded in
``schema_migrations``. A transaction-level advisory lock keeps two app
processes starting together from applying the same file twice.

The app runs this at startup through ``data.init_db``. To migrate the
database at DATABASE_URL by hand, from backend/:

    PYTHONPATH=src .backend/bin/python -m data.migrate
"""

from pathlib import Path

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"

# Arbitrary, but fixed: every process must take the same lock.
LOCK_ID = 7_265_431


def pending(conn, migrations_dir: Path = MIGRATIONS_DIR) -> list[Path]:
    applied = {
        row[0] for row in conn.execute("SELECT name FROM schema_migrations")
    }
    return [
        path for path in sorted(migrations_dir.glob("*.sql"))
        if path.name not in applied
    ]


def migrate(conn, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply every pending migration; returns the names applied."""
    with conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS schema_migrations (
                name text PRIMARY KEY,
                applied_at timestamptz NOT NULL DEFAULT now()
            )
        """)
        conn.execute("ALTER TABLE schema_migrations ENABLE ROW LEVEL SECURITY")

    applied = []

    with conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))

        # Read under the lock, so a file another process just applied is skipped.
        for path in pending(conn, migrations_dir):
            conn.execute(path.read_text())
            conn.execute(
                "INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,)
            )
            applied.append(path.name)

    return applied


if __name__ == "__main__":
    from dotenv import load_dotenv

    load_dotenv(Path(__file__).resolve().parents[2] / ".env")

    from data import get_db

    conn = get_db()
    try:
        names = migrate(conn)
    finally:
        conn.close()

    print("\n".join(f"applied {name}" for name in names) or "up to date")
