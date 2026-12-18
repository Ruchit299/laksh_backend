from datetime import time, timedelta
from decimal import Decimal

import pytest

from app.core.errors import AppError
from app.engine.parse import parse_time, parse_value


@pytest.mark.parametrize("raw,expected", [
    ("7.37", "7.37"), ("0:07:37", "7.37"), ("0:07.37", "7.37"), ("1:02.5", "62.5"), ("13.10", "13.10"),
    (" 7.75\xa0", "7.75"), (time(0, 7, 37), "7.37"), (timedelta(minutes=7, seconds=37), "7.37"), (7.5, "7.5"),
    (Decimal("34.29"), "34.29"), ("1:13:44", "73.44"), ("0:13:4", "13.4"),
])
def test_parse_time_forms(raw, expected):
    assert parse_time(raw) == Decimal(expected)


@pytest.mark.parametrize("raw", ["abc", "", "7.3712", "-1", "0:61:00", "0:07:137", "1:75"])
def test_parse_time_rejects(raw):
    with pytest.raises(AppError):
        parse_time(raw)


def test_parse_value_statuses_and_measures():
    assert parse_value("TIME", "SECONDS", "Foul").status == "FOUL"
    assert parse_value("TIME", "SECONDS", "dns").status == "DNS"
    assert parse_value("COUNT", "REPS", "42").value_num == Decimal(42)
    assert parse_value("DISTANCE", "METRES", "2.15").value_num == Decimal("2.15")
    assert parse_value("GRADE", "GRADE", " s ", {"S", "G", "E"}).value_grade == "S"
    for measure, unit, raw, scale in [("COUNT", "REPS", "4.5", None), ("COUNT", "REPS", "1000", None),
                                      ("DISTANCE", "METRES", "100", None), ("GRADE", "GRADE", "X", {"S"}),
                                      ("TIME", "SECONDS", "OK", None), ("TIME", "SECONDS", None, None)]:
        with pytest.raises(AppError):
            parse_value(measure, unit, raw, scale)
