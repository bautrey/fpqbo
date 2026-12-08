"""`changed_since` / `since` parsing and the clause builders behind it (#33).

`LastUpdatedTime` is an instant, so a value that does not say which zone it
is in names no instant at all. These tests pin that such a value is refused
rather than read as UTC or as Render's local time.
"""

from datetime import datetime, timedelta, timezone

import pytest
from fastapi.exceptions import RequestValidationError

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
