import pytest

from issue_diagnosis_app import database_target_label, parse_issue_id


def test_parse_issue_id_accepts_a_positive_numeric_id():
    assert parse_issue_id(" 142 ") == 142


@pytest.mark.parametrize("value", ["", "abc", "0", "-4"])
def test_parse_issue_id_rejects_invalid_values(value):
    with pytest.raises(ValueError):
        parse_issue_id(value)


def test_local_database_endpoint_is_described_as_ssh_tunnel():
    assert database_target_label({"host": "127.0.0.1", "port": 3307}) == (
        "local SSH tunnel at 127.0.0.1:3307"
    )
