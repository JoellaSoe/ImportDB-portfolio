from amazon_case_monitor_app import AppSettings, load_settings, save_settings


def test_case_monitor_settings_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    expected = AppSettings(
        url="https://sellercentral.amazon.de/example?caseID=123",
        objective="Get a substantive answer",
        poll_minutes=7,
        max_per_day=3,
        cooldown_minutes=45,
    )
    save_settings(expected, path)
    assert load_settings(path) == expected
