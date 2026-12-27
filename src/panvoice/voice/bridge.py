"""The call's router between a Pipecat pipeline and a Line. PanVoice is ears and mouth here and runs no model.

A finished user turn is a clear yes or no to a voice-approvable approval this call read out in full, an option of an open
question, or words for the agent: talk where the manifest lists it, streamed clause by clause into TTS,
else say, a short ack ("On it.", "Let me check.") and the answer when it comes back. Line events speak cards, run outcomes and the
answers this call is owed. A card this call can answer has the floor: until it is answered, whatever else the line
reports waits its turn, further cards included. The phone's call screen gets the call state, that card and what to say
over the data channel, and its Approve, Deny and option taps come back through tap(). A caller who turns to something
else gives the floor back; the card stays open and is read out again before a yes counts.
"""

import asyncio
import difflib
import re
import time
from collections.abc import Callable, Coroutine, Sequence
from dataclasses import dataclass
from typing import Any

from loguru import logger
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    DataFrame,
    EndWorkerFrame,
    ErrorFrame,
    Frame,
    InterruptionFrame,
    LLMContextFrame,
    LLMContextUserTurnFrame,
    OutputTransportMessageUrgentFrame,
    TTSSpeakFrame,
    UserStartedSpeakingFrame,
    UserStoppedSpeakingFrame,
    VADUserStartedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor

from panvoice.agents import AGENTS
from panvoice.line import (
    Answer,
    Approval,
    ApprovalClosed,
    ApprovalOpened,
    Closed,
    Line,
    LineError,
    ManifestChanged,
    Page,
    Phase,
    Question,
    QuestionClosed,
    QuestionOpened,
    RunEvent,
    Said,
    Talk,
    spoken_agent,
    voice_approvable,
)

# A verdict is a head word followed only by a few filler words: "yeah do it please", "no leave it".
# Any other word, such as a second verb or a question, sends the utterance to the agent instead.
_HEADS = {
    True: frozenset("yes yeah yep yup sure ok okay approve approved allow go do confirm confirmed sounds".split()),
    False: frozenset("no nope nah not deny denied reject decline don't".split()),
}
_FILLER = {
    True: frozenset("go ahead and do it please sure thanks thank you now then that just yes yeah ok okay approve allow sounds good right sir correct".split()),
    False: frozenset("no nope not don't do it that leave alone thanks thank you please just deny for now".split()),
}
_STOP = frozenset({"stop", "cancel", "hold on", "wait stop", "never mind", "stop that", "stop it", "stop please", "please stop"})
_ORDINALS = ("first|one|1", "second|two|2", "third|three|3", "fourth|four|4")
_FILLER_RE = re.compile(r"^(?:(?:let's|let us|i'll|i will|i|we)\s+)?(?:go with|pick|choose|select|take|use|the|option|number)\s+|\s+(?:please|one|option)$")
_FENCE_RE = re.compile(r"```.*?(?:```|\Z)", re.DOTALL)
_MARKUP_RE = re.compile(r"[`*]+|^\s*(?:#+|>|[-+*]|\d+\.)\s+")
_FILE_RE = re.compile(r"[A-Za-z]+ [\w-]+\.\w+\.?")
_CODEISH_RE = re.compile(r"\S*[/\\]\S*|\S+\.(?:py|ts|tsx|js|jsx|json|md|toml|ya?ml|sh|rs|go|txt|html|css|ipynb)\b|(?<!\S)--?\w[\w-]*")
_SHELL_RE = re.compile(r"[|;&<>$=`{}\[\]]")
_SENTENCE_RE = re.compile(r".+?[.!?](?=\s|$)")
_HELP_RE = re.compile(
    r"^(?:(?:hey|ok|okay|so|um|uh|panos)\s+)*(?:help(?: me| please)?|what can (?:i|you) (?:say|do)|what do i say"
    r"|how does (?:this|it|this call) work|how do i use (?:this|it))$"
)
# What a call can do, by the commands that allow it: the spoken help answer and the call screen's hint line.
_GUIDE = (
    ({"talk", "say"}, "Ask me anything or tell me what to do.", "Ask or tell me anything"),
    ({"decide"}, "Say yes or no to an approval.", "Yes or no to approve"),
    ({"interrupt"}, "Say stop to stop a run.", "Stop"),
)
# How each agent names itself on a call.
AGENT_NAMES = {spec.id: spec.call_name for spec in AGENTS}
_OPENING_WAIT = 0.05  # seconds for the cards and pages PanCode replays at attach to arrive before a greeting
# Short acks, rotated so the call never sounds canned: a question gets a look-up, an instruction a go-ahead.
QUESTION_ACKS = ("Let me check.", "One sec.", "Let me see.")
TASK_ACKS = ("On it.", "Sure thing.", "Got it.")
_BARE_ACK_RE = re.compile(r"(on it|sure( thing)?|got it|ok(ay)?|one sec(ond)?|let me (check|see|look))[.!]?", re.I)
_QUESTION_RE = re.compile(r"(what|what's|how|why|where|when|who|which|is|are|was|were|can|could|do|does|did|have|has)\b", re.I)
_ACK_AFTER = 0.02  # seconds for an immediate or local-IPC reply to beat the cached ack without stalling slow models
_TURN_FOLLOWS = 0.1  # seconds within which a finished turn's words follow the end of its speech
_TAP = "That one needs a tap on your screen. Please tap Approve or Deny."
_ELSEWHERE = "This call can't answer it, so it waits for an answer in the terminal."
_TERMINAL = "That one can only be answered in the session's own terminal."
_DEAF = "I can't hear you right now. Use the text thread, or call me again."
_DONE = ("idle", "ended")
_STILL_AFTER = 8.0  # seconds without an answer before the call says it is still there


RESUMED = "I'm back."


def greeting(name: str) -> str:
    return f"{name} here. What do you need?"


def _norm(text: str) -> str:
    return " ".join(re.sub(r"[^\w\s']+", " ", text.casefold()).split())


def yes_or_no(text: str) -> bool | None:
    """True for a clear yes, False for a clear no, None for anything else."""
    words = re.sub(r"\bdo not\b", "don't", _norm(text)).split()
    if not words or len(words) > 6 or text.rstrip().endswith("?"):
        return None
    for verdict in (True, False):
        if words[0] in _HEADS[verdict] and all(w in _FILLER[verdict] for w in words[1:]):
            return verdict
    return None


def match_option(text: str, question: Question) -> str | None:
    """The one option label an utterance names, by exact label, ordinal or a close STT slip, else None."""
    norm = _norm(text)
    while (core := _FILLER_RE.sub("", norm)) != norm:
        norm = core
    labels = {_norm(o.label): o.label for o in question.options}
    if norm in labels:
        return labels[norm]
    for idx, words in enumerate(_ORDINALS[: len(question.options)]):
        if norm in words.split("|"):
            return question.options[idx].label
    named = [label for key, label in labels.items() if re.search(rf"\b{re.escape(key)}\b", norm)]
    if len(named) == 1:
        return named[0]
    candidates = [norm, *(w for w in norm.split() if len(w) >= 3)]
    scored = sorted(((max(difflib.SequenceMatcher(None, c, key).ratio() for c in candidates), label) for key, label in labels.items()), reverse=True)
    if scored and scored[0][0] >= 0.78 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.08):
        return scored[0][1]
    return None


def spoken_gist(text: str) -> str:
    """The first prose sentence of screen-register text, with code, paths and markdown taken out."""
    for line in _FENCE_RE.sub("\n", text).splitlines():
        if line.startswith(("diff ", "index ", "@@", "+++", "---")):
            continue
        prose = " ".join(_CODEISH_RE.sub(" ", _MARKUP_RE.sub("", line)).split()).strip(" ,;:")
        if len(re.findall(r"[A-Za-z]{2,}", prose)) >= 2:
            return m.group(0) if (m := _SENTENCE_RE.match(prose)) else f"{prose}."
    return "Done. The details are on your screen."


def _speakable(text: str) -> bool:
    # "Edit calc.py" is said, so that two edits do not sound alike; any other code or path stays on the screen.
    return len(text) > 1 and (_FILE_RE.fullmatch(text) is not None or not (_SHELL_RE.search(text) or _CODEISH_RE.search(text)))


def _repeats(consequence: str, reason: str) -> bool:
    """Whether a consequence names nothing beyond its verb that the reason did not."""
    return {w for w in _norm(consequence).split()[1:] if len(w) > 2} <= set(_norm(reason).split())


def format_verdict_speech(approval: Approval, allow: bool) -> str:
    """Say what was decided, so a yes that reached the wrong card is heard at once."""
    about = next((s for s in (*approval.consequence, approval.reason) if s != approval.tool and _speakable(s)), "").strip().rstrip(".")
    return f"{'Approved' if allow else 'Denied'}: {f'{about[:1].lower()}{about[1:]}' if about else f'the {approval.tool} request'}."


def format_approval_speech(approval: Approval, can_decide: bool = True) -> str:
    """The card for the ear; one this call cannot decide says who can."""
    # A command line, a path or the bare tool name stays on the screen; the tool and its class say enough aloud.
    reason = approval.reason.strip().rstrip(".")
    lines = (f"{reason[:1].upper()}{reason[1:]}.", *(c for c in approval.consequence if not _repeats(c, reason)))
    spoken = [s if s[-1] in ".?!" else f"{s}." for s in lines if s[:-1] != approval.tool and _speakable(s)]
    ask = "Say yes to approve or no to deny." if voice_approvable(approval) else "Please tap Approve or Deny on your screen."
    if not can_decide:
        ask = _ELSEWHERE
    need = f"{spoken_agent(approval.asked_by)} needs approval for" if approval.asked_by else "Approval needed for"
    return " ".join([f"{need} {approval.tool}, {approval.action_class.replace('_', ' ')}.", *spoken, ask])


def format_question_speech(question: Question, number: int = 1, count: int = 1, can_reply: bool = True) -> str:
    asked = question.question.strip() or "I have a question for you."
    parts = [f"Question {number} of {count}."] if count > 1 else []
    parts.append(asked if asked[-1] in ".?!" else f"{asked}.")
    if question.options:
        parts.append(f"Options: {', '.join(opt.label for opt in question.options)}.")
    return " ".join([*parts, *(() if can_reply else (_ELSEWHERE,))])


@dataclass
class _Waiting:
    """Something to say once the caller is quiet and no card has the floor."""

    text: str = ""
    card_id: str = ""  # a card, whose words are chosen when it is read out
    page_id: str = ""
    answer: bool = False  # it answers what this call asked for


@dataclass
class CardPlayedFrame(DataFrame):
    """Follows a card's speech through the pipeline, behind its audio.

    An interruption drops it with the audio still queued, so it reaches CardPlayed only when the card played to its end.
    """

    card_id: str
    on_played: Callable[[str], None]


class CardPlayed(FrameProcessor):
    """The end of the pipeline, after the transport's output: tells the bridge a card was read out in full."""

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, CardPlayedFrame):
            frame.on_played(frame.card_id)
        await self.push_frame(frame, direction)


class LineBridge(FrameProcessor):
    """Takes finished user turns from the user aggregator and speaks through the TTS after it."""

    def __init__(
        self,
        line: Line,
        pages: Sequence[tuple[str, str]] = (),
        on_heard: Callable[[str], None] = lambda _page_id: None,
        resumed: Sequence[str] | None = None,
    ) -> None:
        super().__init__()
        self._resumed = resumed is not None  # the phone called again after its connection dropped
        self._told: list[tuple[float, str]] = []  # when this call said what
        self._opening = pages  # (pageId, text) the hub delivered and this call speaks before anything else
        self._pages = {page_id for page_id, _ in pages}
        self._on_heard = on_heard  # told each page id once its speech has played to the end
        self._playing: list[str] = []  # pages spoken but not yet played out
        self._line = line
        self._agent_name = AGENT_NAMES.get(line.target.agent, "Your agent")
        self._manifest = line.manifest
        self._cards: dict[str, ApprovalOpened | QuestionOpened] = {}  # open, oldest first
        self._phase = ""
        self._talk: Talk | None = None
        self._acks = 0
        self._owed = False  # a say or steered talk whose answer this call speaks when it arrives
        self._answered = False  # that answer was spoken
        self._requests = 0  # counts what this call asked for
        self._screen = ""  # the owed turn's latest screen text, spoken as a gist when no response was
        self._user_speaking = False
        self._floor = ""  # the card this call has asked about and waits on
        self._given: dict[str, tuple[Answer, ...]] = {}  # answers so far to a card that asks several questions
        # A call that comes back first says what the dropped one said to nobody.
        self._held: list[_Waiting] = [_Waiting(text) for text in (RESUMED, *resumed)] if resumed is not None else []
        self._deciding = ""  # the card this call is deciding now
        self._asking = ""  # the card that is the last thing this call said, or empty once anything else is said
        self._asked_at: float | None = None  # when that card finished playing
        self._utterance = 0  # counts what this call says
        self._begun: set[str] = set()  # cards whose speech at least started, whatever was said since
        self._talking_since: float | None = None  # when the caller began the words now being recognised
        self._spoken = self._greeted = False
        self._routing = self._bot_speaking = False
        self._screen_sent: dict[str, Any] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def start(self) -> None:
        """Start speaking line events, opening with a page, an open card or a greeting; call once the phone is connected."""
        self._manifest = self._line.manifest  # control may have reached the line since the bridge was made
        self._spawn(self._consume_events())
        self._spawn(self._greet())

    async def _greet(self) -> None:
        await asyncio.sleep(_OPENING_WAIT)
        if not self._spoken and not self._resumed:
            holder = self._manifest.holder
            limited = f"{self._agent_name} here. {holder} has control, so I can answer you but not take work yet. What to do is on your screen."
            await self._speak(limited if holder else greeting(self._agent_name))
        self._greeted = True
        await self._release()
        await self._publish()

    async def cleanup(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await super().cleanup()

    def _spawn(self, coro: Coroutine[None, None, None]) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _speak(self, text: str, card_id: str = "") -> None:
        if text.strip():
            self._spoken = True
            self._utterance += 1
            self._asking, self._asked_at = card_id, None
            if card_id:
                self._begun.add(card_id)
                self._floor = card_id if self._answerable(card_id) else ""
            await self.push_frame(TTSSpeakFrame(text=text))
            if card_id:
                reading = self._utterance  # an earlier reading of the same card, still queued, must not count for this one
                await self.push_frame(CardPlayedFrame(card_id, lambda played: self._card_played(played, reading)))

    async def _tell(self, text: str) -> None:
        self._told.append((time.time(), text))
        await self._speak(text)

    def unheard(self, since: float) -> list[str]:
        """What this call said, at some 15 characters a second, after the phone was last there."""
        return [text for at, text in self._told if text != RESUMED and at + len(text) / 15 > since]

    def _card_played(self, card_id: str, reading: int) -> None:
        if reading == self._utterance and card_id in self._begun:
            self._asked_at = time.monotonic()

    def _asked(self, since: float) -> str | None:
        """The card a yes or no answers: the last thing said, heard to its end when the caller began to speak."""
        return self._asking if self._asking and self._asked_at is not None and self._asked_at <= since else None

    def _answerable(self, card_id: str) -> bool:
        card = self._cards[card_id]
        kind, command = (card.approval, "decide") if isinstance(card, ApprovalOpened) else (card, "reply")
        return command in self._manifest.commands and not kind.terminal_only

    def _by_voice(self, card_id: str) -> bool:
        card = self._cards[card_id]
        return isinstance(card, QuestionOpened) or voice_approvable(card.approval)

    def _question(self, card_id: str) -> Question:
        """The question of a card that the next answer is for."""
        return self._cards[card_id].questions[len(self._given.get(card_id, ()))]

    def _card_speech(self, card_id: str) -> str:
        card, can = self._cards[card_id], self._answerable(card_id)
        if isinstance(card, ApprovalOpened):
            return format_approval_speech(card.approval, can)
        return format_question_speech(self._question(card_id), len(self._given.get(card_id, ())) + 1, len(card.questions), can)

    async def _read_again(self, card_id: str) -> None:
        await self._speak(f"Let me read that one out first. {self._card_speech(card_id)}", card_id)

    async def cannot_hear(self) -> None:
        """Say that speech recognition failed, so the caller is not left talking into silence."""
        await self._speak(_DEAF)

    async def _announce(self, waiting: _Waiting) -> None:
        self._spoken = True
        self._held.append(waiting)
        await self._release()

    async def _release(self) -> None:
        """Say what waited, up to the next card that takes the floor. The caller's own answer comes first."""
        while not (self._user_speaking or self._routing or self._deciding or self._floor):
            # An agent PanVoice starts can speak and ask in one step: "I added it", before anyone allowed it.
            early = bool(self._cards) and self._line.target.agent != "pancode"
            if (item := next((w for w in self._held if not (w.answer and early)), None)) is None:
                return
            self._held.remove(item)
            if item.page_id:
                self._playing.append(item.page_id)
            if item.answer:
                self._answered = True
                self._owed = self._phase not in _DONE
            if item.card_id:
                await self._speak(self._card_speech(item.card_id), item.card_id)
            else:
                await self._tell(item.text)

    async def _release_unless_answered(self) -> None:
        # The finished turn follows this frame at once; its answer is spoken before anything that arrived meanwhile.
        await asyncio.sleep(_TURN_FOLLOWS)
        await self._release()

    def _close_card(self, card_id: str, allowed: bool = True) -> None:
        """Forget a card that is settled, and after a no what the agent said as if it had been allowed."""
        self._cards.pop(card_id, None)
        self._floor = "" if self._floor == card_id else self._floor
        self._given.pop(card_id, None)
        if untrue := not allowed and self._line.target.agent != "pancode":
            self._screen = ""
        self._held = [w for w in self._held if w.card_id != card_id and not (untrue and w.answer)]

    async def process_frame(self, frame: Frame, direction: FrameDirection) -> None:
        await super().process_frame(frame, direction)
        if isinstance(frame, (LLMContextUserTurnFrame, LLMContextFrame)):
            if isinstance(frame, LLMContextUserTurnFrame) and not frame.speculation and frame.text.strip():
                since, self._talking_since = self._talking_since, None
                self._routing = True
                self._spawn(self._route(frame.text.strip(), time.monotonic() if since is None else since))
            return
        if isinstance(frame, InterruptionFrame) and self._talk is not None:
            await self._talk.cancel()
        elif isinstance(frame, (BotStartedSpeakingFrame, BotStoppedSpeakingFrame)):
            self._bot_speaking = isinstance(frame, BotStartedSpeakingFrame)
            if not self._bot_speaking:
                # A page counts as heard once the speech it was part of played out; a hangup during it leaves it unheard.
                for page_id in self._playing:
                    self._on_heard(page_id)
                self._playing.clear()
            await self._publish()
        elif isinstance(frame, VADUserStartedSpeakingFrame):
            # A late transcript can open a second turn for words spoken in the first, so the voice sets the time.
            if not self._user_speaking:
                self._talking_since = time.monotonic() - frame.start_secs
        elif isinstance(frame, ErrorFrame):
            if self._asked_at is None:
                self._begun.discard(self._asking)  # speech may have failed, so this card is not known to be heard
        elif isinstance(frame, UserStartedSpeakingFrame):
            self._user_speaking = True
        elif isinstance(frame, UserStoppedSpeakingFrame):
            self._user_speaking = False
            self._spawn(self._release_unless_answered())
        await self.push_frame(frame, direction)

    def _owe_answer(self) -> None:
        self._owed, self._answered, self._screen = True, False, ""
        self._requests += 1
        self._spawn(self._break_silence(self._requests))

    async def _break_silence(self, request: int) -> None:
        """Say once that a slow answer is still coming. Never after an open card: a yes answers the last thing said."""
        await asyncio.sleep(_STILL_AFTER)
        quiet = not (self._user_speaking or self._bot_speaking or self._routing or self._cards)
        if request == self._requests and self._owed and not self._answered and quiet:
            await self._speak("Still working on it.")

    async def _publish(self) -> None:
        """Send the call screen its state, open card and hints, when any of them changed."""
        cmds = self._manifest.commands
        card: dict[str, Any] | None = None
        if card_id := self._current() or next(iter(self._cards), ""):
            opened, can = self._cards[card_id], self._answerable(card_id)
            card = {"id": card_id, "voice": can and self._by_voice(card_id), "tap": can}
            if isinstance(opened, ApprovalOpened):
                a = opened.approval
                card |= {"kind": "approval", "title": f"{a.tool} · {a.action_class.replace('_', ' ')}", "text": a.reason, "target": a.target, "by": a.asked_by}
            else:
                q, count = self._question(card_id), len(opened.questions)
                card |= {"kind": "question", "title": f"Question {len(self._given.get(card_id, ())) + 1} of {count}" if count > 1 else "Question",
                         "text": q.question, "options": [o.label for o in q.options] if can else []}
        screen = {
            "type": "panos",
            "name": self._agent_name,
            "state": "speaking" if self._bot_speaking else "thinking" if self._routing or self._owed else "listening",
            "card": card,
            "notice": self._manifest.notice,
            "hints": " · ".join([hint for need, _, hint in _GUIDE if need & cmds] + ["Help"]),
        }
        if screen != self._screen_sent:
            self._screen_sent = screen
            await self.push_frame(OutputTransportMessageUrgentFrame(message=screen))

    async def tap(self, message: dict[str, Any]) -> None:
        """An Approve, Deny or option tap on the call screen. A tap decides any card, voice-approvable or not."""
        card_id = str(message.get("id"))
        try:
            if card_id not in self._cards or card_id == self._deciding or not self._answerable(card_id):
                pass
            elif isinstance(self._cards[card_id], ApprovalOpened):
                await self._decide(card_id, message.get("allow") is True)
            elif isinstance(option := message.get("option"), str):
                await self._reply(card_id, Answer(options=(option,)))
        except LineError as exc:
            await self._speak(str(exc))
        await self._release()
        await self._publish()

    async def _decide(self, card_id: str, allow: bool) -> None:
        card, self._deciding = self._cards[card_id].approval, card_id
        try:
            await self._line.decide(card_id, allow)
            self._close_card(card_id, allow)
            await self._speak(format_verdict_speech(card, allow))
        finally:
            self._deciding = ""

    async def _reply(self, card_id: str, answer: Answer) -> None:
        given = (*self._given.get(card_id, ()), answer)
        if len(given) < len(self._cards[card_id].questions):
            self._given[card_id] = given
            return await self._speak(self._card_speech(card_id), card_id)
        self._deciding = card_id
        try:
            await self._line.reply(card_id, given)
            self._close_card(card_id)
            await self._speak("Sent.")
        finally:
            self._deciding = ""

    def _current(self) -> str:
        """The card an answer is about: the one with the floor, else the first this call can answer."""
        return self._floor or next(filter(self._answerable, self._cards), "")

    async def _no_control(self) -> None:
        await self._speak(f"{self._manifest.holder} has control of this session, so I can't do that from here. How to hand it over is on your screen.")

    async def _route(self, text: str, since: float) -> None:
        cmds = self._manifest.commands
        logger.debug("Routing user turn: {!r}", text)
        self._routing = True
        await self._publish()
        try:
            if _HELP_RE.match(_norm(text)):
                return await self._speak(" ".join(say for need, say, _ in _GUIDE if need & cmds) or "This call can only listen.")
            # Stop words interrupt a run; while the session is idle there is nothing to stop, so they are just words.
            if ("interrupt" in cmds or self._manifest.holder) and self._phase not in ("", *_DONE) and _norm(text) in _STOP:
                if self._manifest.holder:
                    return await self._no_control()
                await self._line.interrupt()
                self._owed = False
                return await self._speak("Stopped.")
            asked, verdict, current = self._asked(since), yes_or_no(text), self._current()
            card = self._cards.get(current)
            if verdict is not None and self._cards and card is None:
                return await (self._no_control() if self._manifest.holder else self._speak(_TERMINAL))
            if isinstance(card, ApprovalOpened):
                if verdict is not None:
                    if not self._by_voice(current):
                        return await self._speak(_TAP)
                    # Unless the card was the last thing the caller heard in full, the answer may be to something else.
                    return await (self._decide(current, verdict) if asked == current else self._read_again(current))
                # Without talk nothing could discuss the card, and a say would only queue behind it.
                if "talk" not in cmds and self._by_voice(current):
                    return await self._read_again(current)
            elif card is not None:
                q = self._question(current)
                label = match_option(text, q)
                # Free text answers a question unless talk is there to discuss a question that has options.
                if label or (q.allow_free_text and not (q.options and "talk" in cmds)):
                    # An option may be named before the question ends; anything else needs the question heard.
                    named = label and verdict is None and current in self._begun
                    if asked != current and not named:
                        return await self._read_again(current)
                    return await self._reply(current, Answer(options=(label,)) if label else Answer(text=text))
                if "talk" not in cmds:
                    return await self._speak("Please answer the open question on your screen.")
            self._floor = ""
            if "talk" in cmds:
                self._talk = talk = await self._line.talk(text, "voice")
                self._spawn(self._settle(talk))
                clauses = aiter(talk)
                first = asyncio.ensure_future(anext(clauses, None))
                try:
                    # A slow model leaves the caller in silence; the cached ack plays in a few milliseconds.
                    acked = not (await asyncio.wait({first}, timeout=_ACK_AFTER))[0]
                    if acked:
                        await self._speak(self._ack(text))
                    clause = await first
                    if acked and clause is not None and _BARE_ACK_RE.fullmatch(clause.strip()):
                        clause = await anext(clauses, None)  # the agent's own "On it." after ours would be a stutter
                finally:
                    first.cancel()
                while clause is not None:
                    await self._tell(clause)
                    clause = await anext(clauses, None)
            elif "say" in cmds:
                # The ack is spoken while PanCode takes the say, which costs 100 to 500 ms on its own.
                owed = self._owed, self._answered, self._screen
                self._owe_answer()
                await self._speak(self._ack(text))
                try:
                    # Once the last answer was spoken the agent is only writing it down, so the wait is short.
                    if await self._line.say(text) == "queued" and not owed[1]:
                        await self._speak("I'll do that next. Say stop to drop everything.")
                except LineError:
                    # A refused say owes nothing new; the answer of a turn still running stays owed.
                    self._owed, self._answered, self._screen = owed
                    raise
            else:
                await self._speak("This call can only listen.")
        except LineError as exc:
            await self._speak(str(exc))
        except Exception:
            logger.exception("Routing a user turn failed")
        finally:
            self._routing = False
            await self._release()
            await self._publish()

    def _ack(self, text: str) -> str:
        pool = QUESTION_ACKS if text.rstrip().endswith("?") or _QUESTION_RE.match(text.strip()) else TASK_ACKS
        self._acks += 1
        return pool[(self._acks - 1) % len(pool)]

    async def _settle(self, talk: Talk) -> None:
        """Owe the answer of a steered talk, even one the user cut off."""
        try:
            if (await talk.done).action == "steered":
                self._owe_answer()
        except LineError:
            pass  # _route speaks it
        finally:
            if self._talk is talk:
                self._talk = None

    async def _consume_events(self) -> None:
        for page_id, text in self._opening:
            await self._announce(_Waiting(text, page_id=page_id))
        try:
            async for event in self._line.events():
                match event:
                    case Phase(phase=phase):
                        if self._resumed and not self._phase and phase not in _DONE:
                            self._owe_answer()  # the call that dropped can no longer speak it
                        self._phase = phase
                        if phase in _DONE and self._owed and (self._answered or self._screen):
                            self._owed = False
                            if not self._answered:
                                await self._announce(_Waiting(spoken_gist(self._screen)))
                        elif phase == "idle" and self._line.target.agent != "pancode":
                            self._owed = False  # an ACP turn that ended with nothing to say, such as a denied Codex command
                    case Said(text=text, kind="response") if self._owed:
                        await self._announce(_Waiting(text, answer=True))
                    case Said(text=text, kind="screen") if self._owed:
                        self._screen = text
                    case ApprovalOpened() | QuestionOpened():
                        card_id = event.approval.request_id if isinstance(event, ApprovalOpened) else event.request_id
                        if card_id not in self._cards:
                            self._cards[card_id] = event
                            await self._announce(_Waiting(card_id=card_id))
                    case ApprovalClosed(request_id=card_id) | QuestionClosed(request_id=card_id):
                        self._close_card(card_id, not isinstance(event, ApprovalClosed) or event.status == "granted")
                        await self._release()
                    # A completion is news unless the answer this call is owed will cover it; a failure always is.
                    case RunEvent(kind="run.completed" | "run.failed" as kind) if kind == "run.failed" or not self._owed:
                        await self._announce(_Waiting(event.summary()))
                    case Page(page_id=page_id, text=text) if page_id not in self._pages and event.expires_at > time.time():
                        self._pages.add(page_id)
                        await self._announce(_Waiting(text, page_id=page_id))
                    case ManifestChanged(manifest=manifest):
                        gained, self._manifest = bool(self._manifest.holder) and not manifest.holder, manifest
                        if self._floor and not self._answerable(self._floor):
                            self._floor = ""
                        if gained and self._greeted:
                            await self._announce(_Waiting("I can take work now."))
                            if card_id := self._current():
                                await self._announce(_Waiting(card_id=card_id))
                        await self._release()
                    case Closed():
                        # Nobody is left to talk to: say so, let it play out and end the call.
                        await self._speak("The session has closed.")
                        await self.push_frame(OutputTransportMessageUrgentFrame(message={"type": "ended", "notice": "The session has closed."}))
                        await self.push_frame(EndWorkerFrame(reason="session closed"))
                await self._publish()
        except Exception:
            logger.exception("Line event consumer failed")
