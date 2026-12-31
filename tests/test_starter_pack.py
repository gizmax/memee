"""The non-technical ``starter`` seed pack (v2.4.19).

The starter pack is what the ``Just me and the Claude app`` wizard path
and ``memee doctor``'s Next-steps block install. It has to (a) resolve by
name, (b) pass the same quality gate every recorded memory faces, and (c)
actually land in the DB with enough positive-framed patterns to be worth
installing.
"""

from __future__ import annotations

from memee.engine.packs import install_pack, resolve_seed_pack, list_seed_packs
from memee.engine.quality_gate import _validate_basic
from memee.packs_format import read_pack, read_memories_jsonl, validate_memory_row
from memee.storage.models import MaturityLevel, Memory, MemoryType


def test_starter_pack_is_discoverable():
    assert "starter" in list_seed_packs()
    p = resolve_seed_pack("starter")
    assert p is not None and p.is_file()
    assert p.name == "starter.memee"


def test_every_row_passes_the_quality_gate():
    """Each memory must clear both the pack-format checker and the same
    ``_validate_basic`` the live quality gate runs — otherwise the pack
    would ship rows that a normal ``memee record`` would reject."""
    bundle = read_pack(resolve_seed_pack("starter"))
    rows = list(read_memories_jsonl(bundle.memories_bytes))
    assert len(rows) >= 8
    for row in rows:
        assert validate_memory_row(row) == [], row.get("title")
        issues = _validate_basic(
            row["title"], row["content"], row["tags"], row["type"]
        )
        assert issues == [], (row.get("title"), issues)


def test_starter_installs_and_seeds_patterns(session):
    pack = resolve_seed_pack("starter")
    result = install_pack(session, pack, allow_unsigned=True)
    assert result.no_op is False
    assert result.imported >= 8
    assert result.rejected == 0

    # Enough positive-framed patterns for the wizard receipt spotlight.
    receipt_eligible = (
        session.query(Memory)
        .filter(
            Memory.type == MemoryType.PATTERN.value,
            Memory.maturity.in_(
                [MaturityLevel.CANON.value, MaturityLevel.VALIDATED.value]
            ),
        )
        .count()
    )
    assert receipt_eligible >= 3


def test_starter_is_non_technical():
    """The value proposition of this pack is that it's useful to a
    non-coder. Pin that it's tagged for everyday/prompting use, not a
    framework."""
    bundle = read_pack(resolve_seed_pack("starter"))
    rows = list(read_memories_jsonl(bundle.memories_bytes))
    all_tags = {t for row in rows for t in row.get("tags", [])}
    assert {"prompting", "basics"} & all_tags
    # No framework tags leaked in.
    assert not ({"react", "fastapi", "sqlalchemy", "vite"} & all_tags)
