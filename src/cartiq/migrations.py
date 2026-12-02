from importlib.resources import files

import psycopg


def migrate(database_url: str) -> None:
    """Apply each bundled SQL migration once, atomically."""
    with psycopg.connect(database_url) as conn:
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migration (name text PRIMARY KEY)"
        )
        for migration in sorted(
            files("cartiq").joinpath("migrations").iterdir(), key=lambda path: path.name
        ):
            if not migration.name.endswith(".sql"):
                continue
            if not conn.execute(
                "SELECT 1 FROM schema_migration WHERE name = %s", (migration.name,)
            ).fetchone():
                conn.execute(migration.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT INTO schema_migration (name) VALUES (%s)", (migration.name,)
                )
