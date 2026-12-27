"""An agent can speak in the same step it asks for approval. What it says then waits for the answer."""

import asyncio
import time

import pytest

from panvoice import acp
from panvoice.line import Approval, ApprovalClosed, LineError, Manifest, Phase, Said
from panvoice.voice.bridge import LineBridge
from test_approvals import _Call, _card, call  # noqa: F401

DONE = Said("I added the function.", "response")


async def _asked(call: _Call) -> None:
    call.line.say = lambda _text: asyncio.sleep(0, "sent")
    call.bridge._manifest = Manifest(frozenset({"say", "decide"}))
    await call.opens(Phase("working"))
    await call.says("add a function")


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["voice", "tap", "inbox"])
async def test_it_is_spoken_once_the_card_is_approved(call, by):  # noqa: F811
    await _asked(call)
    await call.opens(_card("a", "Edit the file."), DONE)
    assert DONE.text not in call.said
    await call.plays_out()
    if by == "voice":
        await call.says("yes")  # the first yes counts, because the card was still the last thing said
        assert call.line.decided == [("a", True)]
    elif by == "tap":
        await call.bridge.tap({"id": "a", "allow": True})
    await call.opens(ApprovalClosed("a", "granted"))
    assert call.said[-2:] == ["Approved: edit the file.", DONE.text] if by != "inbox" else call.said[-1] == DONE.text
    assert call.said.count(DONE.text) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("by", ["voice", "tap", "inbox"])
async def test_it_is_dropped_when_the_card_is_denied(call, by):  # noqa: F811
    await _asked(call)
    await call.opens(_card("a", "Edit the file."), DONE)
    await call.plays_out()
    if by == "voice":
        await call.says("no")
    elif by == "tap":
        await call.bridge.tap({"id": "a", "allow": False})
    await call.opens(ApprovalClosed("a", "denied"))
    assert DONE.text not in call.said
    # The turn still owes an answer, so what the agent says about the denial is heard.
    await call.opens(Said("You said no, so nothing changed.", "screen"), Phase("idle"))
    assert call.said[-1] == "You said no, so nothing changed."


@pytest.mark.asyncio
async def test_a_plan_written_before_the_card_is_not_read_out_after_a_no(call):  # noqa: F811
    await _asked(call)
    await call.opens(Said("I will download it now.", "screen"), _card("a", "Fetch the page."))
    await call.bridge.tap({"id": "a", "allow": False})
    await call.opens(ApprovalClosed("a", "denied"), Phase("idle"))
    assert call.said[-1] == "Denied: fetch the page."


@pytest.mark.asyncio
async def test_it_waits_for_every_open_card(call):  # noqa: F811
    await _asked(call)
    await call.opens(_card("a", "Edit the file."), _card("b", "Run the tests."), DONE)
    await call.bridge.tap({"id": "a", "allow": True})
    assert DONE.text not in call.said
    await call.bridge.tap({"id": "b", "allow": True})
    assert call.said[-1] == DONE.text


@pytest.mark.asyncio
async def test_the_verdict_comes_first_when_the_line_reports_the_closed_card_at_once(call):  # noqa: F811
    await _asked(call)

    async def decide(_request_id: str, _allow: bool) -> str:
        await call.opens(ApprovalClosed("a", "granted"))
        return "granted"

    call.line.decide = decide
    await call.opens(_card("a", "Edit the file."), DONE)
    await call.bridge.tap({"id": "a", "allow": True})
    assert call.said[-2:] == ["Approved: edit the file.", DONE.text]


@pytest.mark.asyncio
async def test_a_decision_that_fails_leaves_the_card_open(call):  # noqa: F811
    await _asked(call)

    async def decide(_request_id: str, _allow: bool) -> str:
        raise LineError("no allow option")

    call.line.decide = decide
    await call.opens(_card("a", "Edit the file."), DONE)
    await call.bridge.tap({"id": "a", "allow": True})
    assert call.said[-1] == "no allow option" and "a" in call.bridge._cards


def _edit(title: str, path: str) -> Approval:
    params = {"toolCall": {"toolCallId": "t", "kind": "edit", "title": title, "rawInput": {"fileName": path}}}
    return acp._build_approval(1, params, set(), "/p")


@pytest.mark.parametrize(
    ("title", "path", "shown"),
    [("Edit file", "/p/src/calc.py", "Edit file: src/calc.py"), ("Edit calc.py", "/p/calc.py", "Edit calc.py"), ("Edit file", "/etc/hosts", "Edit file: /etc/hosts")],
)
def test_the_card_on_screen_names_the_file(title, path, shown):
    assert _edit(title, path).reason == shown


@pytest.mark.asyncio
async def test_a_call_that_comes_back_speaks_the_answer_the_dropped_one_was_waiting_for(call):  # noqa: F811
    call.bridge._resumed = True
    await call.opens(Phase("working"), DONE)
    assert call.said[-1] == DONE.text


@pytest.mark.asyncio
async def test_a_call_that_comes_back_repeats_what_the_dropped_one_said_to_nobody(call):  # noqa: F811
    await _asked(call)
    await call.opens(DONE)
    assert call.bridge.unheard(time.time() + 60) == [] and call.bridge.unheard(time.time() - 5) == [DONE.text]
    again = _Call()
    again.bridge = LineBridge(again.line, resumed=[DONE.text])
    again.bridge.push_frame = again._push
    again.bridge.start()
    await asyncio.sleep(0.6)
    assert again.said == ["I'm back.", DONE.text]
    await again.bridge.cleanup()
