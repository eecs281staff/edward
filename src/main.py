import json
import random
import threading
import time

from slack_bolt.adapter.socket_mode import SocketModeHandler

import canary
import store
from common import LOG
from edstem.client import request_token
from edstem.models import Error, ParseError, Result
from edstem.stream import Stream
from env import settings
from question_assigner import QuestionAssigner
from slack_app import (
    ASK_FOR_HELP_CONFIRM_CALLBACK_ID,
    ESCALATE_TO_FACULTY_ACTION_ID,
    ESCALATE_TO_FACULTY_CONFIRM_CALLBACK_ID,
    app,
    build_faculty_confirm_modal,
    build_help_confirm_modal,
    check_faculty_user_ids,
    get_user_id_by_uniqname,
    load_user_ids,
)

NEW_THREAD_TYPE = "thread.new"

THREAD_UPDATE_TYPE = "thread.update"

NEW_COMMENT_TYPE = "comment.new"

THREAD_DELETE_TYPE = "thread.delete"


ASK_FOR_HELP_ACTION_ID = "ask_for_help"

# how long to wait before the first reconnect attempt, exponential backoff
INITIAL_RECONNECT_DELAY_SECONDS = 1.0

MAX_RECONNECT_DELAY_SECONDS = 60.0

# prevent rate limiting
MIN_TOKEN_REFRESH_INTERVAL_SECONDS = 60.0

STATUS_COMMAND = "/edward-status"

# when the last login to edstem was attempted
_last_token_refresh_at: float | None = None

@app.action(ASK_FOR_HELP_ACTION_ID)
def handle_ask_for_help(ack, body) -> None:
    ack()

    raw_thread_id, _, dri = body["actions"][0]["value"].partition(":")

    thread_id = int(raw_thread_id)

    # LOG.info(f"DRI: {dri}")

    user_id = body["user"]["id"]

    if user_id != get_user_id_by_uniqname(dri):
        app.client.views_open(
            trigger_id=body["trigger_id"],
            view=build_help_confirm_modal(
                dri,
                json.dumps(
                    {
                        "thread_id": thread_id,
                        "dri": dri,
                        "channel_id": body["channel"]["id"],
                        "button_ts": body["message"]["ts"],
                        "button_blocks": body["message"]["blocks"],
                        "button_text": body["message"].get("text", ""),
                    }
                ),
            ),
        )
        return

    question = store.get_question(thread_id)

    if question is None:
        LOG.warning(f"no stored question for thread id {thread_id}")
        return

    QuestionAssigner.request_extra_help(
        thread_id=thread_id,
        dri=dri,
        channel_id=body["channel"]["id"],
        parent_ts=question["message_ts"],
        button_ts=body["message"]["ts"],
        button_blocks=body["message"]["blocks"],
        button_text=body["message"].get("text", ""),
        context_text=f"Help requested by <@{user_id}>",
    )


@app.view(ASK_FOR_HELP_CONFIRM_CALLBACK_ID)
def handle_ask_for_help_confirm(ack, body, view) -> None:
    ack()

    request = json.loads(view["private_metadata"])

    thread_id = request["thread_id"]

    user_id = body["user"]["id"]

    question = store.get_question(thread_id)

    if question is None:
        LOG.warning(f"no stored question for thread id {thread_id}")
        return

    if question["status"] == store.HELP_REQUESTED:
        LOG.info(f"help was already requested for thread id {thread_id}")
        return

    QuestionAssigner.request_extra_help(
        thread_id=thread_id,
        dri=request["dri"],
        channel_id=request["channel_id"],
        parent_ts=question["message_ts"],
        button_ts=request["button_ts"],
        button_blocks=request["button_blocks"],
        button_text=request["button_text"],
        context_text=f"Help requested by <@{user_id}>",
    )


@app.action(ESCALATE_TO_FACULTY_ACTION_ID)
def handle_escalate_to_faculty(ack, body) -> None:
    ack()

    raw_thread_id, _, dri = body["actions"][0]["value"].partition(":")

    thread_id = int(raw_thread_id)

    user_id = body["user"]["id"]

    if user_id != get_user_id_by_uniqname(dri):
        app.client.views_open(
            trigger_id=body["trigger_id"],
            view=build_faculty_confirm_modal(
                dri,
                json.dumps(
                    {
                        "thread_id": thread_id,
                        "channel_id": body["channel"]["id"],
                        "button_ts": body["message"]["ts"],
                        "button_blocks": body["message"]["blocks"],
                        "button_text": body["message"].get("text", ""),
                    }
                ),
            ),
        )
        return

    question = store.get_question(thread_id)

    if question is None:
        LOG.warning(f"no stored question for thread id {thread_id}")
        return

    if question["escalated_at"] is not None:
        LOG.info(f"thread id {thread_id} was already escalated to faculty")
        return

    QuestionAssigner.escalate_to_faculty(
        thread_id=thread_id,
        channel_id=body["channel"]["id"],
        parent_ts=question["message_ts"],
        button_ts=body["message"]["ts"],
        button_blocks=body["message"]["blocks"],
        button_text=body["message"].get("text", ""),
        user_id=user_id,
    )


@app.view(ESCALATE_TO_FACULTY_CONFIRM_CALLBACK_ID)
def handle_escalate_to_faculty_confirm(ack, body, view) -> None:
    ack()

    request = json.loads(view["private_metadata"])

    thread_id = request["thread_id"]

    question = store.get_question(thread_id)

    if question is None:
        LOG.warning(f"no stored question for thread id {thread_id}")
        return

    if question["escalated_at"] is not None:
        LOG.info(f"thread id {thread_id} was already escalated to faculty")
        return

    QuestionAssigner.escalate_to_faculty(
        thread_id=thread_id,
        channel_id=request["channel_id"],
        parent_ts=question["message_ts"],
        button_ts=request["button_ts"],
        button_blocks=request["button_blocks"],
        button_text=request["button_text"],
        user_id=body["user"]["id"],
    )



@app.command(STATUS_COMMAND)
def handle_status(ack, respond) -> None:
    ack()

    respond(canary.status_line())


def log_in() -> Result[str, Error]:
    """
    Get a fresh edstem session token.
    """
    global _last_token_refresh_at

    _last_token_refresh_at = time.monotonic()

    return request_token(settings.EDSTEM_EMAIL, settings.EDSTEM_PASSWORD)


def refresh_auth_token(stream: Stream) -> None:
    """
    Log in to edstem again and hand the stream the new token.
    """
    if (
        _last_token_refresh_at is not None
        and time.monotonic() - _last_token_refresh_at < MIN_TOKEN_REFRESH_INTERVAL_SECONDS
    ):
        return

    result = log_in()

    if result.is_err():
        LOG.warning(f"failed to log in to edstem: {result.unwrap_err()}")
        return

    stream.token = result.unwrap()

    LOG.info("refreshed edstem auth token")


def assign_staff_to_new_questions() -> None:
    store.init_db()
    QuestionAssigner.initialize()

    QuestionAssigner.backfill_answers()

    QuestionAssigner.backfill_converted_posts()

    threading.Thread(target=QuestionAssigner.run_auto_help, daemon=True).start()

    token = log_in()
    if token.is_err():
        raise ValueError(f"Failed to log in to edstem: {token.unwrap_err()}")

    stream: Stream = Stream(token.unwrap())

    res = stream.connect()
    if res.is_err():
        raise ValueError(f"Failed to connect to stream: {res.error}")

    stream.subscribe_course(settings.COURSE_ID)


    # done after subscribing so a question arriving right now is caught either
    # by the catch up or by the stream, rather than falling between the two
    QuestionAssigner.backfill_missed_questions()

    backoff = INITIAL_RECONNECT_DELAY_SECONDS

    while True:
        recv = stream.receive()

        if recv.is_err():
            error = recv.unwrap_err()

            # one unreadable frame does not mean the socket is broken, so keep reading
            if isinstance(error, ParseError):
                LOG.warning(f"skipping unparseable frame: {error}")
                continue

            canary.note_stream_down()

            LOG.warning(f"stream dropped ({error}), reconnecting in {backoff:.1f}s")

            time.sleep(backoff + random.uniform(0, 1))

            backoff = min(backoff * 2, MAX_RECONNECT_DELAY_SECONDS)

            stream.close()

            refresh_auth_token(stream)

            if stream.connect().is_err():
                LOG.warning("reconnect failed")

                continue

            canary.note_reconnect()

            canary.note_stream_up()

            stream.subscribe_course(settings.COURSE_ID)

            # the stream does not replay what it sent while we were away, so pick
            # up anything that came in during the drop
            try:
                QuestionAssigner.backfill_missed_questions()
            except Exception:
                LOG.exception("could not catch up on missed questions")

            continue

        backoff = INITIAL_RECONNECT_DELAY_SECONDS

        canary.note_frame()

        response = recv.unwrap()

        try:
            if response.type == NEW_THREAD_TYPE:
                QuestionAssigner.handle_new_thread(response)
            elif response.type == THREAD_UPDATE_TYPE:
                QuestionAssigner.handle_thread_update(response)
            elif response.type == NEW_COMMENT_TYPE:
                QuestionAssigner.handle_new_comment(response)
            elif response.type == THREAD_DELETE_TYPE:
                QuestionAssigner.handle_thread_delete(response)
            else:
                LOG.info(f"skipping received response of type {response.type}")
                continue
        except Exception:
            LOG.exception(f"could not handle {response.type} frame")



if __name__ == "__main__":
    load_user_ids()

    check_faculty_user_ids()

    question_assigner = threading.Thread(target=assign_staff_to_new_questions)
    question_assigner.start()

    slack_handler = SocketModeHandler(app, settings.SLACK_APP_TOKEN, trace_enabled=True)

    canary.start(question_assigner, slack_handler.client)

    slack_handler.start()
