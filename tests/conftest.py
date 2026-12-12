import json
import logging
import shutil
import threading

import pytest

from emojirades.bot import EmojiradesBot, configure_parent_logger
from emojirades.gamestate import Gamestate
from emojirades.persistence import get_session_factory
from emojirades.scorekeeper import Scorekeeper
from tests.slack import (
    cleanup_mock_web_api_server,
    setup_mock_web_api_server,
)
from tests.slack_ws import start_mock_ws_server, stop_mock_ws_server


@pytest.fixture(scope="session", autouse=True)
def slack_ws_server():
    server_thread = start_mock_ws_server()
    yield server_thread
    stop_mock_ws_server(server_thread)


class TestBot:
    def __init__(self, **kwargs):
        for k, v in kwargs.items():
            setattr(self, k, v)

        self.slack = self.bot.workspaces[self.config.team]["slack"]

    @property
    def step(self):
        return self.gamestate.step(self.config.channel)

    def get_xyz(self, xyz):
        return self.gamestate.repository.get_xyz(self.config.channel, xyz)

    def send(self, event):
        done = threading.Event()
        ws = self.bot.workspaces.get(self.config.team)
        if ws:
            ws["event_processed_hook"] = lambda e: done.set()
        self.slack.send_event(event)
        done.wait(timeout=3.0)

    def commit(self):
        self.gamestate.repository.session.commit()

    def debug(self):
        print("-" * 20)
        print("DEBUG")
        print("-" * 20)
        print("Gamestates:")
        gamestates = self.gamestate.repository.get_gamestates(current_workspace=False)

        for gamestate in gamestates:
            print(f"- {gamestate}")

        print(f"Previous Winner: {self.gamestate.winners(self.config.channel)[0]}")
        print(f"Current Winner: {self.gamestate.winners(self.config.channel)[1]}")

        print(f"Player 1: {self.scorekeeper.user_score(self.config.channel, self.config.player_1)}")
        print(f"Player 2: {self.scorekeeper.user_score(self.config.channel, self.config.player_2)}")
        print(f"Player 3: {self.scorekeeper.user_score(self.config.channel, self.config.player_3)}")
        print(f"Player 4: {self.scorekeeper.user_score(self.config.channel, self.config.player_4)}")
        print("-" * 20)

    def reset_and_transition_to(self, state, delete=True):
        if delete:
            self.gamestate.repository.delete(iknowwhatimdoing=True)
            self.scorekeeper.repository.delete(iknowwhatimdoing=True)

        if state == "waiting":
            events = [self.events.new_game]
        elif state == "provided":
            events = [self.events.new_game, self.events.posted_emojirade]
        elif state == "guessing":
            events = [
                self.events.new_game,
                self.events.posted_emojirade,
                self.events.posted_emoji,
            ]
        elif state == "guessed":
            events = [
                self.events.new_game,
                self.events.posted_emojirade,
                self.events.posted_emoji,
                self.events.correct_guess,
            ]
        else:
            raise RuntimeError(
                f"Invalid state ({state}) provided to TestEmojiradesBot.transition_to()"
            )

        for event in events:
            print(f"Replaying: {event}")
            self.send(event)

        # Verify after fast forward there's no dodgy channels
        gamestates = self.gamestate.repository.get_gamestates(current_workspace=False)

        for gamestate in gamestates:
            assert gamestate[0].channel_id[0] in ("C", "G")


@pytest.fixture(scope="session")
def mock_web_api_server():
    class Foo:
        def __init__(self, conf=None):
            self.config = conf
            self.responses = []
            self.reactions = []
            self.ephemeral_responses = []

    foo = Foo()
    setup_mock_web_api_server(foo)
    yield foo
    cleanup_mock_web_api_server(foo)


@pytest.fixture
def slack_web_api(mock_web_api_server, test_data):
    config, _ = test_data
    mock_web_api_server.config = config
    mock_web_api_server.responses.clear()
    mock_web_api_server.reactions.clear()
    mock_web_api_server.ephemeral_responses.clear()
    yield mock_web_api_server


@pytest.fixture
def bot(auth_uri, db_uri, test_data, mock_web_api_server):
    config, events = test_data

    logger = configure_parent_logger(logging.DEBUG, "Emojirades")
    logger.debug("Setup bot fixture")

    bot = EmojiradesBot()
    bot.configure_workspace(
        db_uri,
        auth_uri,
        extra_slack_kwargs={
            "base_url": "http://localhost:8888",
            "auto_reconnect_enabled": False,
            "trace_enabled": False,
        },
    )

    bot.listen_for_commands(blocking=False)

    session_factory = get_session_factory(db_uri)
    session = session_factory()

    test_bot = TestBot(
        bot=bot,
        gamestate=Gamestate(session_factory, config.team),
        scorekeeper=Scorekeeper(session_factory, config.team),
        config=config,
        events=events,
        db_uri=db_uri,
        auth_uri=auth_uri,
    )

    yield test_bot

    slack_client = test_bot.slack
    if slack_client:
        # Unblock the SDK's receive loop before closing. Otherwise close() waits for the
        # socket's receive timeout (~3s per test) before the runner thread exits.
        # This intentionally reaches into SDK internals; revisit if the SDK changes.
        session = getattr(slack_client.socket_mode, "current_session", None)
        sock = getattr(session, "sock", None)
        if sock is not None:
            try:
                import socket

                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass

        slack_client.close()

    session.close()


@pytest.fixture(scope="session")
def bot_token():
    return {
        "bot_access_token": "xoxb-000000000000-aaaaaaaaaaaaaaaaaaaaaaaa",
        "app_token": "xapp-000000000000-bbbbbbbbbbbbbbbbbbbbbbbb",
    }


@pytest.fixture
def auth_uri(tmp_path, bot_token):
    uri = tmp_path / "auth.json"

    with open(uri, "wt", encoding="utf-8") as auth_file:
        json.dump(bot_token, auth_file)

    return str(uri)


@pytest.fixture(scope="session")
def template_db(tmp_path_factory):
    db_dir = tmp_path_factory.mktemp("db")
    db_file = db_dir / "template.db"
    db_uri = f"sqlite:///{db_file}"
    EmojiradesBot.init_db(db_uri)
    return db_file


@pytest.fixture
def db_uri(tmp_path, template_db):
    db_file = tmp_path / "emojirades.db"
    shutil.copyfile(template_db, db_file)
    return f"sqlite:///{db_file}"


@pytest.fixture
def test_data():
    team = "T00000001"
    team_url = f"{team}.slack.com"
    channel = "C00000001"
    bot_id = "U00000000"
    bot_name = "emojirades"
    bot_channel = "D00000000"
    player_1 = "U00000001"
    player_1_name = "Player 1"
    player_1_channel = "D00000001"
    player_2 = "U00000002"
    player_2_name = "Player 2"
    player_2_channel = "D00000002"
    player_3 = "U00000003"
    player_3_name = "Player 3"
    player_3_channel = "D00000003"
    player_4 = "U00000004"
    player_4_name = "Player 4"
    player_4_channel = "D00000004"
    emojirade = "testing"

    event_config = {
        "team": team,
        "team_url": team_url,
        "team_name": team,
        "channel": channel,
        "bot_id": bot_id,
        "bot_name": bot_name,
        "bot_channel": bot_channel,
        "player_1": player_1,
        "player_1_name": player_1_name,
        "player_1_channel": player_1_channel,
        "player_2": player_2,
        "player_2_name": player_2_name,
        "player_2_channel": player_2_channel,
        "player_3": player_3,
        "player_3_name": player_3_name,
        "player_3_channel": player_3_channel,
        "player_4": player_4,
        "player_4_name": player_4_name,
        "player_4_channel": player_4_channel,
        "emojirade": emojirade,
    }

    base_event = {
        "team": team,
        "source_team": team,
        "channel": channel,
        "type": "message",
        "ts": "1000000000.000001",
    }

    event_registry = {
        "base": base_event,
        "new_game": {
            **base_event,
            **{
                "user": player_1,
                "text": f"<@{bot_id}> new game <@{player_1}> <@{player_2}>",
                "ts": "1000000000.000002",
            },
        },
        "posted_emojirade": {
            **base_event,
            **{
                "channel": bot_channel,
                "user": player_1,
                "text": f"emojirade {emojirade}",
                "ts": "1000000000.000003",
            },
        },
        "posted_emoji": {
            **base_event,
            **{
                "user": player_2,
                "text": ":waddle:",
                "ts": "1000000000.000004",
            },
        },
        "incorrect_guess": {
            **base_event,
            **{
                "user": player_3,
                "text": "foobar",
                "ts": "1000000000.000005",
            },
        },
        "correct_guess": {
            **base_event,
            **{
                "user": player_3,
                "text": emojirade,
                "ts": "1000000000.000006",
            },
        },
        "manual_award": {
            **base_event,
            **{
                "user": player_2,
                "text": f"<@{player_3}>++",
                "ts": "1000000000.000007",
            },
        },
        "plusplus": {
            **base_event,
            **{
                "user": player_1,
                "text": f"<@{player_2}>++",
                "ts": "1000000000.000008",
            },
        },
        "leaderboard": {
            **base_event,
            **{
                "user": player_1,
                "text": f"<@{bot_id}> leaderboard all time",
                "ts": "1000000000.000009",
            },
        },
        "game_status": {
            **base_event,
            **{
                "user": player_1,
                "text": f"<@{bot_id}> game status",
                "ts": "1000000000.000010",
            },
        },
        "help": {
            **base_event,
            **{
                "user": player_1,
                "text": f"<@{bot_id}> help",
                "ts": "1000000000.000011",
            },
        },
        "fixwinner": {
            **base_event,
            **{
                "user": player_2,
                "text": f"<@{bot_id}> fixwinner <@{player_4}>",
                "ts": "1000000000.000012",
            },
        },
    }

    class Foo:
        pass

    events = Foo()
    config = Foo()

    for k, v in event_registry.items():
        setattr(events, k, v)

    for k, v in event_config.items():
        setattr(config, k, v)

    return config, events
