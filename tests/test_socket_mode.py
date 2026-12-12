import json
import threading
from unittest.mock import MagicMock

import pytest

import emojirades.slack.slack_client as slack_client_module
from emojirades.slack.slack_client import SlackClient


def write_auth(tmp_path, **overrides):
    config = {
        "bot_access_token": "xoxb-000000000000-aaaaaaaaaaaaaaaaaaaaaaaa",
        "app_token": "xapp-000000000000-bbbbbbbbbbbbbbbbbbbbbbbb",
    }
    config.update(overrides)

    auth_uri = tmp_path / "auth.json"
    auth_uri.write_text(json.dumps(config), encoding="utf-8")
    return str(auth_uri)


def test_ack_is_sent_for_events_api_request(slack_web_api, bot, monkeypatch):
    sent = []
    monkeypatch.setattr(bot.slack.socket_mode, "send_message", sent.append)

    envelope = {
        "type": "events_api",
        "envelope_id": "env-ack",
        "payload": {
            "type": "event_callback",
            "event": {"not": "a valid event"},
        },
    }
    bot.slack.socket_mode.run_message_listeners(envelope, json.dumps(envelope))

    assert sent == ['{"envelope_id": "env-ack"}']


def test_non_events_request_is_acked_but_not_processed(slack_web_api, bot, monkeypatch):
    sent = []
    processed = []
    monkeypatch.setattr(bot.slack.socket_mode, "send_message", sent.append)

    workspace = bot.bot.workspaces[bot.config.team]
    workspace["event_processed_hook"] = processed.append

    envelope = {
        "type": "slash_commands",
        "envelope_id": "env-slash",
        "payload": {"command": "/emojirades", "text": "help"},
    }
    bot.slack.socket_mode.run_message_listeners(envelope, json.dumps(envelope))

    assert sent == ['{"envelope_id": "env-slash"}']
    assert processed == []


def test_non_message_event_is_acked_but_not_processed(slack_web_api, bot, monkeypatch):
    sent = []
    processed = []
    monkeypatch.setattr(bot.slack.socket_mode, "send_message", sent.append)

    workspace = bot.bot.workspaces[bot.config.team]
    workspace["event_processed_hook"] = processed.append

    envelope = {
        "type": "events_api",
        "envelope_id": "env-mention",
        "payload": {
            "type": "event_callback",
            "event_id": "EvMention",
            "event": {
                "type": "app_mention",
                "user": bot.config.player_1,
                "text": f"<@{bot.config.bot_id}> help",
                "channel": bot.config.channel,
                "ts": "1000000010.000001",
            },
        },
    }
    bot.slack.socket_mode.run_message_listeners(envelope, json.dumps(envelope))

    assert sent == ['{"envelope_id": "env-mention"}']
    assert processed == []


def test_duplicate_event_id_is_ignored(slack_web_api, bot, monkeypatch):
    sent = []
    processed = []
    monkeypatch.setattr(bot.slack.socket_mode, "send_message", sent.append)

    workspace = bot.bot.workspaces[bot.config.team]
    workspace["event_processed_hook"] = processed.append

    for envelope_id in ("env-dup-1", "env-dup-2"):
        envelope = {
            "type": "events_api",
            "envelope_id": envelope_id,
            "payload": {
                "type": "event_callback",
                "team_id": bot.config.team,
                "event_id": "EvDuplicate",
                "event": {"type": "message"},
            },
        }
        bot.slack.socket_mode.run_message_listeners(envelope, json.dumps(envelope))

    assert sent == ['{"envelope_id": "env-dup-1"}', '{"envelope_id": "env-dup-2"}']
    assert len(processed) == 1


def test_event_is_routed_by_team_id(slack_web_api, bot, monkeypatch):
    sent = []
    monkeypatch.setattr(bot.slack.socket_mode, "send_message", sent.append)

    first_workspace = bot.bot.workspaces[bot.config.team]
    first_processed = []
    first_workspace["event_processed_hook"] = first_processed.append

    second_team = "T00000002"
    second_slack = MagicMock()
    second_slack.is_duplicate_event.return_value = False
    second_processed = []
    second_workspace = {
        "slack": second_slack,
        "gamestate": MagicMock(),
        "session_factory": MagicMock(),
        "event_processed_hook": second_processed.append,
    }
    bot.bot.workspaces[second_team] = second_workspace

    envelope = {
        "type": "events_api",
        "envelope_id": "env-route",
        "payload": {
            "type": "event_callback",
            "team_id": second_team,
            "event_id": "EvRoute",
            "event": {"type": "message"},
        },
    }
    bot.slack.socket_mode.run_message_listeners(envelope, json.dumps(envelope))

    assert sent == ['{"envelope_id": "env-route"}']
    assert first_processed == []
    assert len(second_processed) == 1
    second_slack.is_duplicate_event.assert_called_once_with("EvRoute")

    del bot.bot.workspaces[second_team]


def test_valid_event_uses_target_workspace_client(slack_web_api, bot, monkeypatch):
    sent = []
    monkeypatch.setattr(bot.slack.socket_mode, "send_message", sent.append)

    second_team = "T00000002"
    second_slack = MagicMock()
    second_slack.is_duplicate_event.return_value = False
    second_slack.bot_id = bot.config.bot_id
    second_processed = MagicMock()
    second_workspace = {
        "scorekeeper": MagicMock(),
        "slack": second_slack,
        "gamestate": MagicMock(),
        "session_factory": MagicMock(),
        "event_processed_hook": second_processed,
    }
    bot.bot.workspaces[second_team] = second_workspace

    envelope = {
        "type": "events_api",
        "envelope_id": "env-route-valid",
        "payload": {
            "type": "event_callback",
            "team_id": second_team,
            "event_id": "EvRouteValid",
            "event": {
                "type": "message",
                "channel": bot.config.channel,
                "user": bot.config.player_1,
                "text": f"<@{bot.config.bot_id}> help",
                "ts": "1000000010.000001",
            },
        },
    }
    bot.slack.socket_mode.run_message_listeners(envelope, json.dumps(envelope))

    assert sent == ['{"envelope_id": "env-route-valid"}']
    second_slack.web_client.chat_postEphemeral.assert_called()
    second_processed.assert_called_once()
    assert slack_web_api.ephemeral_responses == []

    del bot.bot.workspaces[second_team]


def test_missing_app_token_raises_clear_error(tmp_path):
    auth_uri = write_auth(tmp_path, app_token=None)

    with pytest.raises(ValueError, match="app_token"):
        SlackClient(auth_uri)


def test_missing_bot_token_raises_clear_error(tmp_path):
    auth_uri = write_auth(tmp_path, bot_access_token=None)

    with pytest.raises(ValueError, match="bot_access_token"):
        SlackClient(auth_uri)


def test_extra_slack_kwargs_are_forwarded(tmp_path, monkeypatch):
    auth_uri = write_auth(tmp_path)

    web_client = MagicMock()
    web_client.auth_test.return_value = {"user_id": "U00000000", "team_id": "T00000001"}
    web_client.users_info.return_value = {"user": {"real_name": "emojirades"}}

    web_kwargs = {}
    socket_mode_kwargs = {}

    def fake_web_client(**kwargs):
        web_kwargs.update(kwargs)
        return web_client

    def fake_socket_mode_client(**kwargs):
        socket_mode_kwargs.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(slack_client_module, "WebClient", fake_web_client)
    monkeypatch.setattr(slack_client_module, "SocketModeClient", fake_socket_mode_client)

    ssl_context = object()
    SlackClient(
        auth_uri,
        extra_slack_kwargs={
            "base_url": "http://localhost:8888",
            "timeout": 5,
            "ssl": ssl_context,
            "proxy": "http://localhost:8080",
            "headers": {"X-Test": "1"},
            "ping_interval": 7,
            "concurrency": 2,
            "receive_buffer_size": 2048,
            "proxy_headers": {"Proxy-Authorization": "test"},
        },
    )

    assert web_kwargs["base_url"] == "http://localhost:8888"
    assert web_kwargs["timeout"] == 5
    assert web_kwargs["ssl"] is ssl_context
    assert web_kwargs["proxy"] == "http://localhost:8080"
    assert web_kwargs["headers"] == {"X-Test": "1"}

    assert socket_mode_kwargs["ping_interval"] == 7
    assert socket_mode_kwargs["concurrency"] == 2
    assert socket_mode_kwargs["receive_buffer_size"] == 2048
    assert socket_mode_kwargs["proxy"] == "http://localhost:8080"
    assert socket_mode_kwargs["proxy_headers"] == {"Proxy-Authorization": "test"}


def test_unsupported_extra_slack_kwargs_raise(tmp_path):
    auth_uri = write_auth(tmp_path)

    with pytest.raises(ValueError, match="not_a_real_option"):
        SlackClient(auth_uri, extra_slack_kwargs={"not_a_real_option": True})


def test_start_blocking_waits_until_stopped(slack_web_api, bot, monkeypatch):
    connected = threading.Event()
    monkeypatch.setattr(bot.slack.socket_mode, "connect", lambda: connected.set())

    thread = threading.Thread(target=bot.slack.start, daemon=True)
    thread.start()

    assert connected.wait(timeout=1.0)
    assert thread.is_alive()

    bot.slack.stop_event.set()
    thread.join(timeout=1.0)
    assert not thread.is_alive()


def test_close_sets_stop_event(slack_web_api, bot, monkeypatch):
    monkeypatch.setattr(bot.slack.socket_mode, "close", lambda: None)
    bot.slack.stop_event.clear()

    bot.slack.close()

    assert bot.slack.stop_event.is_set()
