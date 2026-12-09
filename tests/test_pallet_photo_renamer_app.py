from pallet_photo_renamer_app import AppSettings, load_settings, save_settings


def test_settings_round_trip(tmp_path):
    path = tmp_path / "settings.json"
    expected = AppSettings("C:/photos", "MF34", "C:/manifest.json")
    save_settings(expected, path)
    assert load_settings(path) == expected
