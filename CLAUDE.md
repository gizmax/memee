# Working on Memee

Memee is a memory shared by a person's AI tools: Python 3.11+, SQLAlchemy, SQLite
with FTS5, Click, FastMCP. Read [docs/how-it-works.md](docs/how-it-works.md) first.

```bash
pip install -e ".[dev]"
pytest tests/ -q          # wall-clock benchmarks are opt-in: -m perf
ruff check .
```

Rules that are easy to break:

- **Set `MEMEE_DB_PATH` to a scratch file** when you try things. The default is the
  user's real memory.
- A hook must never fail loudly or slow a prompt down: no model load, no network, exit 0.
- "Shown" is not "used". Only citations and other evidence move confidence.
- Reads go through `storage.staging.active_memories`, `storage.realms` and
  `storage.brains`. A raw query leaks waiting or private notes.
- No model call without a timeout and a way on when the server is down.
- No machine names, addresses or real people in code, docs or tests
  (`tests/test_no_machine_strings.py`).
- It has to work for any profession and language, not only for developers.
- Text sent to an agent is declarative: see [docs/CONTENT_POLICY.md](docs/CONTENT_POLICY.md).
- A schema change needs an Alembic migration and a bootstrap in `storage/database.py`.
- Every new behaviour comes with a test.
