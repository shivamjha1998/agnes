from pathlib import Path

import pytest

from agnes.config import LENGTHS, load_config

TOML = """
[server]
port = 9999
allow = ["127.0.0.0/8"]

[models.chat]
base_url = "http://box:11434/v1/"
model = "big-model"
api_key_env = "CHAT_KEY"

[models.chat.params]
temperature = 0.7
max_tokens = 1024

[models.chat.thinking]
reasoning_effort = "medium"

[models.memory.params]
temperature = 0

[power]
enabled = true
idle_seconds = 30
"""


def write(tmp_path, text=TOML):
    (tmp_path / "persona.md").write_text("You are Agnes.\n")
    path = tmp_path / "agnes.toml"
    path.write_text(text)
    return path


def test_reads_models_server_and_power(tmp_path):
    cfg = load_config(write(tmp_path), env={})
    assert cfg.model("chat").model == "big-model"
    assert cfg.model("chat").base_url == "http://box:11434/v1"  # trailing slash trimmed
    assert cfg.server.port == 9999
    assert [str(n) for n in cfg.server.networks()] == ["127.0.0.0/8"]
    assert cfg.power.enabled is True
    assert cfg.power.idle_seconds == 30
    assert cfg.power.poll_seconds == 3  # untouched settings keep their defaults
    assert cfg.persona == "You are Agnes."


def test_other_roles_inherit_from_chat_and_overlay_their_params(tmp_path):
    memory = load_config(write(tmp_path), env={}).model("memory")
    assert memory.model == "big-model"
    assert memory.base_url == "http://box:11434/v1"
    assert memory.params == {"temperature": 0, "max_tokens": 1024}


def test_a_role_that_is_not_configured_is_the_chat_model(tmp_path):
    cfg = load_config(write(tmp_path), env={})
    assert cfg.model("anything") is cfg.model("chat")


def test_secrets_and_paths_come_from_the_environment(tmp_path):
    env = {"CHAT_KEY": "model-secret", "AGNES_API_KEY": "client-secret", "AGNES_DATA": "/data"}
    cfg = load_config(write(tmp_path), env=env)
    assert cfg.model("chat").api_key == "model-secret"
    assert cfg.model("memory").api_key == "model-secret"
    assert cfg.api_key == "client-secret"
    assert str(cfg.data_dir) == "/data"


def test_no_keys_when_the_environment_has_none(tmp_path):
    cfg = load_config(write(tmp_path), env={})
    assert cfg.model("chat").api_key is None
    assert cfg.api_key is None


def test_a_misspelt_setting_is_an_error_not_a_silent_default(tmp_path):
    with pytest.raises(ValueError, match="idle_secs"):
        load_config(write(tmp_path, TOML.replace("idle_seconds", "idle_secs")), env={})


def test_chat_model_is_required(tmp_path):
    with pytest.raises(ValueError, match="models.chat"):
        load_config(write(tmp_path, "[server]\nport = 1\n"), env={})


def test_the_shipped_config_loads():
    cfg = load_config("agnes.toml", env={})
    assert cfg.server.port != 8000  # 8000 belongs to the other model server
    assert cfg.model("chat").params["reasoning_effort"] == "none"
    assert cfg.persona.startswith("You are Agnes")


def test_agnes_is_a_companion_and_the_word_butler_appears_nowhere_in_her_persona():
    persona = load_config("agnes.toml", env={}).persona.lower()
    assert "companion" in persona
    # Even "never call yourself a butler" would plant the word, so it is simply absent.
    assert "butler" not in persona


def test_web_access_is_off_unless_asked_for_and_on_in_the_shipped_config(tmp_path):
    assert load_config(write(tmp_path), env={}).web.enabled is False
    shipped = load_config("agnes.toml", env={}).web
    assert shipped.enabled is True
    assert shipped.searxng_url.startswith("http://127.0.0.1")  # her own search engine, on this machine


def test_finishing_cut_replies_is_a_per_model_choice(tmp_path):
    assert load_config(write(tmp_path), env={}).model("chat").continue_cut_replies is False
    on = load_config(write(tmp_path, TOML.replace('model = "big-model"', 'model = "big-model"\ncontinue_cut_replies = true')), env={})
    assert on.model("chat").continue_cut_replies is True
    assert on.model("memory").continue_cut_replies is True  # inherited, like everything else
    assert load_config("agnes.toml", env={}).model("chat").continue_cut_replies is True


def test_how_history_is_shown_is_a_per_model_choice_and_typos_are_caught(tmp_path):
    assert load_config(write(tmp_path), env={}).model("chat").history == "turns"
    as_text = TOML.replace('model = "big-model"', 'model = "big-model"\nhistory = "transcript"')
    assert load_config(write(tmp_path, as_text), env={}).model("chat").history == "transcript"
    with pytest.raises(ValueError, match="history"):
        load_config(write(tmp_path, as_text.replace("transcript", "transcrpt")), env={})
    assert load_config("agnes.toml", env={}).model("chat").history == "transcript"


def test_backups_are_off_unless_asked_for_and_on_in_the_shipped_config(tmp_path):
    plain = load_config(write(tmp_path), env={})
    assert plain.backup.enabled is False
    assert (plain.backup.keep_daily, plain.backup.keep_monthly) == (14, 12)

    chosen = load_config(write(tmp_path, TOML + "\n[backup]\nenabled = true\nkeep_daily = 3\n"), env={})
    assert (chosen.backup.enabled, chosen.backup.keep_daily, chosen.backup.keep_monthly) == (True, 3, 12)

    shipped = load_config("agnes.toml", env={}).backup
    assert shipped.enabled is True
    assert shipped.keep_daily >= 7 and shipped.keep_monthly >= 6


def test_snapshots_go_to_a_directory_of_their_own_named_by_the_environment(tmp_path):
    cfg = load_config(write(tmp_path), env={"AGNES_DATA": "/data", "AGNES_BACKUPS": "/backups"})
    assert str(cfg.database) == "/data/agnes.db"
    assert str(cfg.backup_dir) == "/backups"
    assert str(load_config(write(tmp_path), env={}).backup_dir) == "backups"


def test_the_settings_for_thinking_a_reply_through_are_read_per_model(tmp_path):
    assert load_config(write(tmp_path), env={}).model("chat").thinking == {"reasoning_effort": "medium"}
    without = TOML.replace('[models.chat.thinking]\nreasoning_effort = "medium"\n', "")
    assert load_config(write(tmp_path, without), env={}).model("chat").thinking == {}


def test_reply_length_is_medium_unless_the_file_says_otherwise(tmp_path):
    assert load_config(write(tmp_path), env={}).replies.length == "medium"
    assert load_config(write(tmp_path, TOML + '\n[replies]\nlength = "short"\n'), env={}).replies.length == "short"


def test_a_reply_length_that_does_not_exist_is_refused(tmp_path):
    with pytest.raises(ValueError, match="replies.length"):
        load_config(write(tmp_path, TOML + '\n[replies]\nlength = "tiny"\n'), env={})


def test_the_shipped_settings_file_can_be_read_and_lets_her_think(tmp_path):
    shipped = Path(__file__).parent.parent / "agnes.toml"
    cfg = load_config(shipped, env={"AGNES_PERSONA": str(shipped.with_name("persona.md"))})
    chat = cfg.model("chat")
    assert chat.thinking and set(chat.thinking) <= set(chat.params)  # it only changes settings she already has
    assert chat.thinking != {key: chat.params[key] for key in chat.thinking}
    assert cfg.model("memory").params["reasoning_effort"] == chat.params["reasoning_effort"]
    assert cfg.replies.length in LENGTHS
