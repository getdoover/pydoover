from datetime import UTC, datetime

from pydoover.utils.snowflake import (
    LEGACY_BEFORE_MS,
    generate_snowflake_id_at,
    get_datetime_from_snowflake,
)


def at(ms: int) -> datetime:
    return datetime.fromtimestamp(ms / 1000, tz=UTC)


def test_pre_2025_ids_round_trip_and_sort_before_current_ones():
    times = [0, 1_000_000_000_123, LEGACY_BEFORE_MS - 1, LEGACY_BEFORE_MS]
    ids = [generate_snowflake_id_at(at(ms)) for ms in times]
    assert [get_datetime_from_snowflake(i) for i in ids] == [at(ms) for ms in times]
    assert ids == sorted(ids)
    assert all(len(str(i)) == 14 for i in ids[:3])
    assert len(str(ids[3])) > 14
