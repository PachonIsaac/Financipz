"""Give the assistant's database role a password and write its connection string to backend/.env.

Run once, after `alembic upgrade head`, with `python -m app.jobs.setup_llm_role`. Running it again rotates the
password. The password is generated here and goes straight into `.env` (permissions 600): it is never printed.
"""

import secrets
import sys

import psycopg
from psycopg import sql
from sqlalchemy.engine import make_url

from app.core.config import ENV_FILE, get_settings

ROLE = "financipz_llm"
KEY = "LLM_DATABASE_URL"


def build_url(database_url: str, password: str) -> str:
    """The same server and database as `database_url`, with the assistant's role."""
    url = make_url(database_url)
    username = ROLE
    # A shared pooler tells projects apart by the part of the user name after the dot.
    if url.username and "." in url.username and "pooler" in (url.host or ""):
        username = f"{ROLE}.{url.username.split('.', 1)[1]}"
    return url.set(username=username, password=password).render_as_string(hide_password=False)


def write_env(path, key: str, value: str) -> None:
    lines = path.read_text().splitlines() if path.exists() else []
    out, done = [], False
    for line in lines:
        if line.startswith(f"{key}="):
            out.append(f"{key}={value}")
            done = True
        else:
            out.append(line)
    if not done:
        out.append(f"{key}={value}")
    path.write_text("\n".join(out) + "\n")
    path.chmod(0o600)


def main() -> int:
    database_url = get_settings().database_url
    if not database_url:
        print("DATABASE_URL is not configured", file=sys.stderr)
        return 2
    password = secrets.token_urlsafe(32)
    owner = make_url(database_url).set(drivername="postgresql").render_as_string(hide_password=False)
    with psycopg.connect(owner, autocommit=True, prepare_threshold=None) as connection:
        found = connection.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", (ROLE,)).fetchone()
        if not found:
            print(f"The role {ROLE} does not exist: run `alembic upgrade head` first", file=sys.stderr)
            return 1
        statement = sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(sql.Identifier(ROLE), sql.Literal(password))
        connection.execute(statement)
    write_env(ENV_FILE, KEY, build_url(database_url, password))
    print(f"{KEY} written to {ENV_FILE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
