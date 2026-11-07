import json
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from helper.json import to_json
from helper.time import resolve_timezone, utc_offset_label
from model.prompt import Prompt


@pytest.mark.parametrize("name, expected", [
    ("Asia/Tokyo", "Asia/Tokyo"),
    (None, "UTC"),
    ("", "UTC"),
    ("Not/AZone", "UTC"),
])
def test_resolve_timezone(name, expected):
    assert resolve_timezone(name) == ZoneInfo(expected)


def test_utc_offset_label():
    assert utc_offset_label(ZoneInfo("UTC")) == "UTC+00:00"
    assert utc_offset_label(ZoneInfo("Asia/Kolkata")) == "UTC+05:30"


def test_to_json_handles_models_and_datetimes():
    assert json.loads(to_json(Prompt(input="hi"))) == {"input": "hi", "allow_clarification": False, "follow_up": None, "channel": "text"}
    assert json.loads(to_json({"at": datetime(2027, 1, 1)})) == {"at": "2027-01-01 00:00:00"}
