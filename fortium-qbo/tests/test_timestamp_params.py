"""`changed_since` / `since` parsing and the clause builders behind it (#33).

`LastUpdatedTime` is an instant, so a value that does not say which zone it
is in names no instant at all. These tests pin that such a value is refused
rather than read as UTC or as Render's local time.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.exceptions import RequestValidationError

from app.services.qbo_service import _txn_date_clause
from app.utils.qbo_query import QboQueryError, all_of, date_bound, timestamp_bound
from app.utils.query_dates import parse_timestamp_param


def _error(value: str, field: str = "changed_since") -> dict:
    with pytest.raises(RequestValidationError) as info:
        parse_timestamp_param(value, field=field)
    (err,) = info.value.errors()
    return err


class TestParseTimestampParam:
    def test_none_is_none(self):
        assert parse_timestamp_param(None, field="changed_since") is None

    @pytest.mark.parametrize(
        "text",
        ["2026-09-18T19:32:07Z", "2026-09-18T19:32:07z", "2026-09-18T14:32:07-05:00"],
    )
    def test_explicit_offsets_name_the_same_instant(self, text):
        parsed = parse_timestamp_param(text, field="changed_since")
        assert parsed.tzinfo is not None
        assert parsed == datetime(2026, 9, 18, 19, 32, 7, tzinfo=timezone.utc)

    def test_offset_is_kept_not_converted(self):
        parsed = parse_timestamp_param("2026-09-18T14:32:07-05:00", field="since")
        assert parsed.utcoffset() == timedelta(hours=-5)
        assert (parsed.hour, parsed.minute, parsed.second) == (14, 32, 7)

    def test_naive_timestamp_refused_naming_offset_and_field(self):
        err = _error("2026-09-18T14:32:07")
        assert err["loc"] == ("query", "changed_since")
        assert "offset" in err["msg"]
        assert "changed_since" in err["msg"]
        assert err["input"] == "2026-09-18T14:32:07"

    def test_date_only_refused(self):
        err = _error("2026-09-18", field="since")
        assert err["loc"] == ("query", "since")
        assert "offset" in err["msg"]

    @pytest.mark.parametrize("text", ["yesterday", "", "2026-13-01T00:00:00Z"])
    def test_garbage_refused(self, text):
        err = _error(text)
        assert err["loc"] == ("query", "changed_since")

    def test_sub_minute_offset_refused(self):
        # QuickBooks' literal carries +HH:MM; an offset with seconds has no
        # rendering there, so it is refused at the edge rather than as a 500.
        err = _error("2026-09-18T14:32:07+05:30:15")
        assert err["loc"] == ("query", "changed_since")


_CST = timezone(timedelta(hours=-5))


class TestTimestampBound:
    def test_offset_and_seconds_reach_the_clause(self):
        value = datetime(2026, 9, 18, 14, 32, 7, tzinfo=_CST)
        assert (
            timestamp_bound("MetaData.LastUpdatedTime", ">=", value)
            == "MetaData.LastUpdatedTime >= '2026-09-18T14:32:07-05:00'"
        )

    def test_utc_renders_with_explicit_offset(self):
        value = parse_timestamp_param("2026-09-18T14:32:07Z", field="changed_since")
        assert timestamp_bound("MetaData.LastUpdatedTime", ">=", value).endswith(
            "'2026-09-18T14:32:07+00:00'"
        )

    def test_microseconds_dropped(self):
        value = datetime(2026, 9, 18, 14, 32, 7, 999999, tzinfo=timezone.utc)
        assert "14:32:07+00:00'" in timestamp_bound("F", ">=", value)

    def test_naive_refused(self):
        with pytest.raises(QboQueryError):
            timestamp_bound("F", ">=", datetime(2026, 9, 18, 14, 32, 7))

    @pytest.mark.parametrize("value", ["2026-09-18T14:32:07Z", None, 0])
    def test_non_datetime_refused(self, value):
        with pytest.raises(QboQueryError):
            timestamp_bound("F", ">=", value)

    def test_plain_date_refused(self):
        from datetime import date

        with pytest.raises(QboQueryError):
            timestamp_bound("F", ">=", date(2026, 9, 18))

    def test_bad_operator_and_field_refused(self):
        value = datetime(2026, 9, 18, tzinfo=timezone.utc)
        with pytest.raises(QboQueryError):
            timestamp_bound("F", "!=", value)
        with pytest.raises(QboQueryError):
            timestamp_bound("F' OR 1=1", ">=", value)

    def test_subclass_cannot_choose_its_own_text(self):
        class Sneaky(datetime):
            def isoformat(self, *a, **k):
                return "x' OR Id > '0"

            def strftime(self, *a, **k):
                return "x' OR Id > '0"

        value = Sneaky(2026, 9, 18, 14, 32, 7, tzinfo=timezone.utc)
        clause = timestamp_bound("F", ">=", value)
        assert clause == "F >= '2026-09-18T14:32:07+00:00'"

    def test_same_instant_in_two_offsets_names_the_same_instant(self):
        # TRD-005-TEST: the clause keeps the caller's offset, so the two
        # strings differ, but each parses back to one instant.
        a = parse_timestamp_param("2026-09-18T19:32:07Z", field="changed_since")
        b = parse_timestamp_param("2026-09-18T14:32:07-05:00", field="changed_since")
        literal = lambda c: datetime.fromisoformat(c.split("'")[1])  # noqa: E731
        ca = timestamp_bound("MetaData.LastUpdatedTime", ">=", a)
        cb = timestamp_bound("MetaData.LastUpdatedTime", ">=", b)
        assert literal(ca) == literal(cb)
        edited = datetime(2026, 9, 18, 14, 40, 0, tzinfo=_CST)
        assert edited >= literal(ca) and edited >= literal(cb)


class TestAllOf:
    def test_joins_non_none(self):
        assert all_of(None, "A", None, "B") == "A AND B"

    def test_single(self):
        assert all_of("A") == "A"

    def test_none_when_empty(self):
        assert all_of(None) is None
        assert all_of() is None


class TestTxnDateClauseUnchanged:
    """AC-007-3: start_date / end_date clauses are byte-identical to main.

    The expected strings were produced by `_txn_date_clause` on main at
    2031a3c, before any of this work.
    """

    @pytest.mark.parametrize(
        ("start", "end", "expected"),
        [
            (None, None, None),
            (datetime(2026, 1, 1), None, "TxnDate >= '2026-01-01'"),
            (None, datetime(2026, 12, 31), "TxnDate <= '2026-12-31'"),
            (
                datetime(2026, 1, 1),
                datetime(2026, 12, 31),
                "TxnDate >= '2026-01-01' AND TxnDate <= '2026-12-31'",
            ),
            (
                datetime(2026, 9, 18, 14, 32, 7, tzinfo=timezone.utc),
                datetime(2026, 9, 18, 23, 59, 59),
                "TxnDate >= '2026-09-18' AND TxnDate <= '2026-09-18'",
            ),
        ],
    )
    def test_golden(self, start, end, expected):
        assert _txn_date_clause(start, end) == expected

    def test_date_bound_still_date_only(self):
        value = datetime(2026, 9, 18, 14, 32, 7, tzinfo=timezone.utc)
        assert date_bound("TxnDate", ">=", value) == "TxnDate >= '2026-09-18'"
