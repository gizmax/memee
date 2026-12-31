"""A memory that left circulation always carries the date it left."""

from sqlalchemy import text

from memee.engine import currency
from memee.storage.database import _bootstrap_retired_dates
from memee.storage.models import Memory


def _note(session, title, **kw):
    m = Memory(type="lesson", title=title, content=f"{title} because it matters", **kw)
    session.add(m)
    session.commit()
    return m


def test_setting_only_the_maturity_dates_the_memory(session, org):
    m, born = _note(session, "Merged away later on"), _note(
        session, "Imported already retired", maturity="deprecated")
    assert m.deprecated_at is None and born.deprecated_at is not None
    m.maturity = "deprecated"
    session.commit()
    first = m.deprecated_at
    assert first is not None
    m.title = "Merged away later on, retitled"
    session.commit()
    assert m.deprecated_at == first


def test_old_undated_rows_are_dated_and_their_corrections_dropped(session, org):
    kept, gone = _note(session, "Trial is seven days long"), _note(session, "Trial is ten days")
    kept.context = {"outdated": {"by": gone.id, "since": "2026-12-20", "said": "7", "now": "10"}}
    session.commit()
    session.execute(text("UPDATE memories SET maturity='deprecated' WHERE id=:i"), {"i": gone.id})
    session.commit()
    session.expire_all()
    assert currency.drop_dead_marks(session) == 0  # the undated row still passes for current

    engine = session.get_bind()
    _bootstrap_retired_dates(engine)
    session.expire_all()
    assert gone.deprecated_at == gone.created_at and kept.deprecated_at is None
    assert currency.drop_dead_marks(session) == 1
    assert currency.outdated(kept) is None
