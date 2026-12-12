import json
import logging
import time

import boto3
from pythonjsonlogger import json as jsonlogger
from slack_sdk.socket_mode import SocketModeClient
from slack_sdk.socket_mode.request import SocketModeRequest
from slack_sdk.socket_mode.response import SocketModeResponse

from emojirades.commands import BaseCommand
from emojirades.commands.registry import CommandRegistry
from emojirades.gamestate import Gamestate
from emojirades.persistence import (
    get_session_factory,
    get_workspace_repository,
    migrate,
    populate,
    transaction,
)
from emojirades.scorekeeper import Scorekeeper
from emojirades.slack.event import Event
from emojirades.slack.slack_client import SlackClient

command_registry = CommandRegistry.command_patterns()


def configure_parent_logger(level, name="Emojirades"):
    logger = logging.getLogger(name)
    logger.propagate = False

    # configure_parent_logger may be called multiple times (for example in tests).
    # Replace any previous handlers so records are not emitted more than once.
    for handler in list(logger.handlers):
        logger.removeHandler(handler)

    field_keys = [
        "asctime",
        "name",
        "levelname",
        "filename",
        "module",
        "threadName",
        "message",
    ]

    handler = logging.StreamHandler()
    formatter = jsonlogger.JsonFormatter(" ".join(f"%({i})s" for i in field_keys))
    handler.setFormatter(formatter)
    logger.addHandler(handler)
    logger.setLevel(level)

    return logger


class EmojiradesBot:
    def __init__(self):
        self.logger = logging.getLogger("Emojirades.Bot")

        self.workspaces = {}
        self.onboarding_queue = None

    @staticmethod
    def init_db(db_uri):
        migrate(db_uri)

    @staticmethod
    def populate_db(db_uri, table, data_filename):
        populate(db_uri, table, data_filename)

    def configure_workspace(
        self,
        db_uri,
        auth_uri,
        extra_slack_kwargs=None,
    ):
        slack = SlackClient(auth_uri, extra_slack_kwargs=extra_slack_kwargs)

        if slack.workspace_id in self.workspaces:
            self.logger.info("Reconfiguring existing workspace: %s", slack.workspace_id)

            self.workspaces[slack.workspace_id]["slack"].close()
            time.sleep(1)
            del self.workspaces[slack.workspace_id]

        session_factory = get_session_factory(db_uri)
        workspace = {
            "scorekeeper": Scorekeeper(session_factory, slack.workspace_id, caching=True),
            "gamestate": Gamestate(session_factory, slack.workspace_id, caching=True),
            "slack": slack,
            "session_factory": session_factory,
        }

        self.workspaces[slack.workspace_id] = workspace

        logger = self.logger

        def handle_socket_mode_request(client: SocketModeClient, request: SocketModeRequest):
            ack_response = SocketModeResponse(envelope_id=request.envelope_id)
            client.send_socket_mode_response(ack_response)

            if request.type != "events_api":
                client.logger.debug("Skipping non-events request: %s", request.type)
                return

            if not isinstance(request.payload, dict):
                return

            event_data = request.payload.get("event")
            event_type = event_data.get("type") if isinstance(event_data, dict) else None
            if event_type != "message":
                client.logger.debug("Skipping unsupported event type: %s", event_type)
                return

            # Socket Mode connections are app-wide, so events for any installed
            # workspace can arrive on any connection. Route by team_id rather than
            # assuming the event belongs to the workspace that owns this connection.
            team_id = request.payload.get("team_id")
            if not team_id and isinstance(event_data, dict):
                team_id = event_data.get("team") or event_data.get("source_team")

            target_workspace = self.workspaces.get(team_id)
            if target_workspace is None:
                client.logger.warning("Skipping event for unknown workspace: %s", team_id)
                return

            target_slack = target_workspace["slack"]
            event_id = request.payload.get("event_id")
            if target_slack.is_duplicate_event(event_id):
                client.logger.info("Skipping duplicate event: %s", event_id)
                return

            event = Event(event_data, target_slack)

            if not event.valid():
                client.logger.debug("Skipping event due to being invalid")
                hook = target_workspace.get("event_processed_hook")
                if hook:
                    hook(event)
                return

            try:
                with transaction(target_workspace["session_factory"]):
                    event.resolve_overrides(target_workspace["gamestate"])

                    logger.debug("Handling event: %s", event.data)

                    for command in EmojiradesBot.match_event(event, target_workspace):
                        client.logger.debug("Matched %s for event %s", command, event.data)

                        for channel, response in command.execute():
                            client.logger.debug("------------------------")
                            client.logger.debug(
                                "Command %s executed with response: %s",
                                command,
                                (channel, response),
                            )

                            if channel is not None:
                                channel = EmojiradesBot.decode_channel(channel, target_workspace)
                            else:
                                channel = EmojiradesBot.decode_channel(
                                    event.channel, target_workspace
                                )

                            if isinstance(response, str):
                                # Plain strings are assumed as 'chat_postMessage'
                                target_slack.web_client.chat_postMessage(
                                    channel=channel, text=response
                                )
                                continue

                            func = getattr(target_slack.web_client, response["func"], None)

                            if func is None:
                                raise RuntimeError(f"Unmapped function '{response['func']}'")

                            args = response.get("args", [])
                            kwargs = response.get("kwargs", {})

                            if kwargs.get("channel") is None:
                                kwargs["channel"] = channel

                            if response["func"] == "chat_postEphemeral" and "user" not in kwargs:
                                kwargs["user"] = event.player_id

                            func(*args, **kwargs)
            except Exception as e:  # pylint: disable=broad-exception-caught
                logger.exception(
                    "Error handling event: %s",
                    event.data,
                    extra={
                        "event_type": getattr(event, "type", None),
                        "channel": getattr(event, "channel", None),
                        "player_id": getattr(event, "player_id", None),
                        "error_type": e.__class__.__name__,
                    },
                )

                try:
                    target_slack.web_client.chat_postMessage(
                        channel=event.channel,
                        text=(
                            f"I'm sorry <@{event.player_id}>, but I had a "
                            "problem processing that message :sob:"
                        ),
                    )
                except Exception as post_err:  # pylint: disable=broad-exception-caught
                    logger.exception(
                        "Failed to send error message back to Slack",
                        extra={
                            "channel": getattr(event, "channel", None),
                            "player_id": getattr(event, "player_id", None),
                            "error_type": post_err.__class__.__name__,
                        },
                    )
            finally:
                hook = target_workspace.get("event_processed_hook")
                if hook:
                    hook(event)

        workspace["slack"].socket_mode.socket_mode_request_listeners.append(
            handle_socket_mode_request
        )

        return workspace["slack"]

    def configure_workspaces(self, workspaces_uri, workspace_ids, onboarding_queue, db_uri=None):
        repository = get_workspace_repository(workspaces_uri)

        for workspace in repository.workspaces():
            if workspace_ids and workspace["workspace_id"] not in workspace_ids:
                continue

            if db_uri is not None:
                workspace["db_uri"] = db_uri

            if "workspace_id" in workspace:
                workspace.pop("workspace_id")

            self.configure_workspace(**workspace)

        self.onboarding_queue = onboarding_queue

    @staticmethod
    def match_event(event: Event, workspace: dict) -> BaseCommand:
        """
        If the event is valid and matches a command, yield the instantiated command
        :param event: the event object
        :param workspace: Workspace object containing state
        :return Command: The matched command to be executed
        """
        for game_command_cls in workspace["gamestate"].infer_commands(event):
            yield game_command_cls(event, workspace)

        for command_cls in command_registry.values():
            if command_cls.match(event.text, me=workspace["slack"].bot_id):
                if command_cls.__name__ == "HelpCommand":
                    yield command_cls(event, workspace, commands=command_registry)
                else:
                    yield command_cls(event, workspace)

    @staticmethod
    def decode_channel(channel: str, workspace: dict):
        """
        Figures out the channel destination
        """
        if channel.startswith("C"):
            # Plain old channel, just return it
            return channel

        if channel.startswith("D"):
            # Direct message channel, just return it
            return channel

        if channel.startswith("U"):
            # Channel is a User ID, which means the real channel is the DM with that
            # user
            dm_id = workspace["slack"].find_im(channel)

            if dm_id is None:
                raise RuntimeError(f"Unable to find direct message channel for '{channel}'")

            return dm_id

        raise NotImplementedError(f"Returned channel '{channel}' wasn't decoded")

    def listen_for_commands(self, blocking=True):
        self.logger.info("Starting Slack monitor(s)")

        for workspace in self.workspaces.values():
            workspace["slack"].start(blocking=blocking)

    def listen_for_onboarding(
        self, workspaces_uri, db_uri=None, blocking=True, wait_time_seconds=20
    ):
        sqs = boto3.client("sqs")

        response = sqs.get_queue_url(QueueName=self.onboarding_queue)
        queue_url = response["QueueUrl"]

        repository = get_workspace_repository(workspaces_uri)

        oneshot = not blocking

        while True:
            response = sqs.receive_message(
                QueueUrl=queue_url,
                WaitTimeSeconds=wait_time_seconds,
            )

            for message in response.get("Messages", []):
                try:
                    body = json.loads(message["Body"])
                except json.JSONDecodeError:
                    self.logger.debug("Onboarding message not JSON: %s", message["Body"])
                    continue

                if "workspace_id" not in body:
                    self.logger.debug("Unable to parse onboarding payload: %s", body)
                    continue

                self.logger.debug("Bot received onboarding for %s", body["workspace_id"])

                workspace = repository.workspace(body["workspace_id"])

                if db_uri is not None:
                    workspace["db_uri"] = db_uri

                if "workspace_id" in workspace:
                    workspace.pop("workspace_id")

                slack = self.configure_workspace(**workspace)
                slack.start(blocking=False)
                self.logger.info("Bot has onboarded workspace %s", slack.workspace_id)

                # Onboarding was successful, clean up the workspace
                sqs.delete_message(
                    QueueUrl=queue_url,
                    ReceiptHandle=message["ReceiptHandle"],
                )
                self.logger.debug("Deleted onboarding request from SQS Queue")

            if oneshot:
                break
