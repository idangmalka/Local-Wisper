"""Settings from the window: checked, written with comments kept, keys never returned."""

from local_wisper import config, settings

EXAMPLE = config.PROJECT_DIR / "config.toml.example"


def test_the_shipped_config_is_valid_and_english():
    values = settings.read_values(EXAMPLE)
    assert settings.validate(values)[1] == {}
    assert values["language"] == "en" and values["claude_backup"] is False


def test_changes_keep_comments_and_everything_else(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text(EXAMPLE.read_text(encoding="utf-8"), encoding="utf-8")
    values = settings.read_values(path)
    values.update(mac_model="other/model", microphone="AirPods")
    assert settings.write_values(values, path) and not settings.write_values(values, path)
    assert settings.read_values(path) == values
    assert "# Part of a microphone's name" in path.read_text(encoding="utf-8")


def test_a_config_from_before_the_mac_still_loads(tmp_path):
    path = tmp_path / "config.toml"
    path.write_text('[claude]\nenabled = true\nnvidia_model = "a/b"\n', encoding="utf-8")
    assert settings.validate(settings.read_values(path))[1] == {}


def test_bad_values_are_refused():
    values = settings.read_values(EXAMPLE) | {"mac_server": "not an address", "microphone": "x" * 200}
    assert set(settings.validate(values)[1]) == {"mac_server", "microphone"}
    values = settings.read_values(EXAMPLE) | {"mac_model": ""}
    assert "mac_model" in settings.validate(values)[1]


def test_each_key_has_its_own_line(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nANTHROPIC_API_KEY=old\n", encoding="utf-8")
    for var in ("ANTHROPIC_API_KEY", settings.KEY_VAR):
        monkeypatch.delenv(var, raising=False)
    assert not settings.api_key_status("mac", env)["configured"]
    settings.write_api_key("fake-mac-key", "mac", env)
    assert env.read_text(encoding="utf-8") == "OTHER=1\nANTHROPIC_API_KEY=old\nLM_STUDIO_API_KEY=fake-mac-key\n"
    assert settings.api_key_status("mac", env) == {"configured": True, "source": ".env"}
    assert settings.validate_api_key("fake-mac-key") and not settings.validate_api_key("fake-mac-key", "mac")
