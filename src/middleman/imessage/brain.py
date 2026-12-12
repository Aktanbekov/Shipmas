"""The iMessage list brain: turns one text into list changes and a short reply. Pure: no I/O, no network.

One list per chat. Things people text:
  "Add milk and eggs" / "Add idea: Korea without Korean, and dorm costs in Turkey"   -> add
  "Got milk" / "Posted the Korea one" / "Remove eggs" / "Milk is done"               -> cross off
  "What's left?" / "List"                                                             -> what is still on it
  START / HELP / STOP                                                                 -> commands
Anything else is offered back: 'Add "…" to your list? Reply YES.'

Every reply is rendered twice: once for the chat and once with every item replaced by ‹item›, so turns can be
shown (and logged) without message contents.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field

MAX_ITEMS = 100  # per chat
MAX_ITEM_CHARS = 200
MAX_ITEMS_PER_TEXT = 20
REDACTED = "‹item›"

START_REPLY = (
    "Hi, I'm Shipmas: your content idea list, one text away.\n"
    'Add: "Add idea: dorm costs in Turkey"\n'
    'Done: "Posted Turkey"\n'
    'Check: "What\'s left?"\n'
    "Text STOP anytime."
)
HELP_REPLY = (
    'Add: "Add milk and eggs" or "Add idea: dorm costs in Turkey"\n'
    'Done: "Got milk" or "Posted Turkey"\n'
    'Check: "What\'s left?"\n'
    "STOP to stop, START to come back."
)
STOP_REPLY = "Stopped. You won't get more texts from me. Text START to come back."
EMPTY_TEXT_REPLY = "I can only read text for now. Try \"What's left?\""

_COMMANDS = {
    "start": "start", "unstop": "start", "hi": "hello", "hello": "hello", "hey": "hello",
    "help": "help", "?": "help", "info": "help", "commands": "help",
    "stop": "stop", "stopall": "stop", "unsubscribe": "stop", "end": "stop", "quit": "stop",
}
_YES = {"yes", "y", "yeah", "yep", "yup", "sure", "ok", "okay", "add it", "add", "please", "yes please", "👍"}
_NO = {"no", "n", "nope", "nah", "don't", "dont", "never mind", "nevermind", "cancel"}
_SOCIAL = {"thanks", "thank you", "thx", "ty", "cool", "great", "nice", "ok", "okay", "k", "lol", "perfect",
           "awesome", "got it", "👍", "🙏", "❤️"}

_SUBJECT = r"(?:(?:please|pls|can you|could you|and|also|oh|ok|okay|so)\s+)*(?:(?:i|we)\s+(?:also\s+|just\s+|already\s+)*)?"
_ADD = re.compile(
    _SUBJECT + r"(?P<verb>add|put|save|remember|need|needs|buy|get|grab|pick up|new ideas?|another idea|ideas?)"
    r"\b\s*:?\s*(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
_DONE = re.compile(
    _SUBJECT + r"(?P<verb>got|bought|grabbed|picked up|done with|done|finished|posted|made|filmed|recorded|shot|"
    r"published|uploaded|remove|delete|drop|cross off|crossed off|check off|checked off|scratch|skip|used|"
    r"take off|took off)\b\s*:?\s*(?P<rest>.*)$", re.IGNORECASE | re.DOTALL)
_DONE_SUFFIX = re.compile(r"^(?P<rest>.+?)\s+(?:is |are |was |were )?(?:done|posted|bought|gone|finished)$", re.IGNORECASE | re.DOTALL)
_QUERY = re.compile(
    r"\bwhat(?:'s| is|s)?\s+(?:still\s+)?(?:left|remaining|on (?:the|my|our) list|next)\b|\banything (?:else )?left\b|"
    r"\bwhat do (?:i|we) (?:still )?(?:have|need)\b|\bwhat else\b|\bshow (?:me )?(?:the |my |our )?list\b|"
    r"^(?:list|the list|my list|our list|remaining|left|status)$", re.IGNORECASE)
_LIST_TAIL = re.compile(r"\s+(?:to|on|onto|from|off)\s+(?:the|my|our)\s+list$", re.IGNORECASE)
_LEAD = re.compile(r"^(?:(?:and|&|also|plus|then|the|a|an|some|my|our|more)\s+)+", re.IGNORECASE)
_IDEA_PREFIX = re.compile(r"^\s*(?:(?:a|an|the|new|another)\s+)?ideas?\b\s*:?\s*", re.IGNORECASE)
_ALL = {"all", "everything", "it all", "all of it", "the lot", "all items", "every item"}
_STOP_TOKENS = {"the", "a", "an", "some", "my", "our", "one", "ones", "idea", "ideas", "video", "reel", "about",
                "of", "for", "to", "in", "on", "and", "with"}


@dataclass
class Item:
    id: int
    text: str


@dataclass
class Outcome:
    """What one text changes and what to answer. `reply` is None when nothing should be sent (muted chat)."""

    reply: str | None
    reply_redacted: str | None
    inbound_redacted: str
    add: list[str] = field(default_factory=list)
    done: list[int] = field(default_factory=list)  # item ids
    pending: str | None = None  # text offered with 'Reply YES'
    muted: bool = False


# ---------------------------------------------------------------- words


def _clean(text: str) -> str:
    return (text or "").replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"').strip()


def _sentences(text: str) -> list[str]:
    return [s.strip() for s in re.findall(r"[^.!?\n;]+[.!?]*", text) if s.strip(" .!?")]


def _strip_item(raw: str) -> str:
    s = _LIST_TAIL.sub("", raw.strip(" \t.,!?\"'"))
    s = _LEAD.sub("", s).strip(" \t.,!?\"'")
    return s[:MAX_ITEM_CHARS]


def split_items(rest: str, *, ideas: bool) -> list[str]:
    """'milk and eggs' -> ['milk', 'eggs']. Ideas are split only by commas, lines and semicolons, because an idea
    may contain 'and' ("pros and cons of Turkey")."""
    rest = _LIST_TAIL.sub("", _clean(rest).strip(" .!?"))
    parts = re.split(r"\s*(?:,|;|\n|\s\+\s)\s*", rest)
    if not ideas:
        parts = [p for part in parts for p in re.split(r"\s+(?:and|&|plus)\s+", part, flags=re.IGNORECASE)]
    out: list[str] = []
    for p in parts:
        item = _strip_item(p)
        if item and item.lower() not in {x.lower() for x in out}:
            out.append(item)
    return out[:MAX_ITEMS_PER_TEXT]


def _singular(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 4 and w.endswith("es") and w[:-2].endswith(("s", "x", "ch", "sh")):
        return w[:-2]
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def tokens(text: str) -> frozenset[str]:
    words = re.sub(r"[^\w\s]", " ", _clean(text).lower()).split()
    return frozenset(_singular(w) for w in words if w not in _STOP_TOKENS)


def same_item(a: str, b: str) -> bool:
    ta, tb = tokens(a), tokens(b)
    return bool(ta) and ta == tb


def find(query: str, items: list[Item]) -> list[Item]:
    """Items a cross-off refers to: the exact item, else every item that contains all the query's words, else
    every item whose words start with them ("kor" -> "Korea without Korean")."""
    q = tokens(query)
    if not q:
        return []
    exact = [it for it in items if tokens(it.text) == q]
    if exact:
        return exact[:1]
    subset = [it for it in items if q <= tokens(it.text)]
    if subset:
        return subset
    return [it for it in items
            if all(len(x) >= 3 and any(t.startswith(x) for t in tokens(it.text)) for x in q)]


def join_names(names: list[str]) -> str:
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]


def _cap(s: str) -> str:
    return s[:1].upper() + s[1:] if s else s


def remaining(names: list[str]) -> str:
    if not names:
        return "Your list is empty."
    if len(names) == 1:
        return f"Just {names[0]}."
    return f"{len(names)} left: {join_names(names)}."


# ---------------------------------------------------------------- one text


@dataclass
class _Parsed:
    adds: list[tuple[str, bool]] = field(default_factory=list)  # (item, is_idea)
    dones: list[str] = field(default_factory=list)
    done_all: bool = False
    query: bool = False
    unknown: list[str] = field(default_factory=list)
    social: bool = False
    ops: list[str] = field(default_factory=list)  # redacted description of the inbound text


def _parse(text: str) -> _Parsed:
    p = _Parsed()
    last_add_ideas: bool | None = None
    for sent in _sentences(text):
        bare = sent.strip(" .!?").lower()
        m_add, m_done = _ADD.match(sent.strip(" .!")), _DONE.match(sent.strip(" .!"))
        if m_add and m_add.group("rest").strip(" .!?"):
            verb, rest = m_add.group("verb").lower(), m_add.group("rest")
            prefix = _IDEA_PREFIX.match(rest)
            ideas = verb.startswith(("idea", "new idea", "another idea")) or bool(prefix)
            if prefix:
                rest = rest[prefix.end():]
            items = split_items(rest, ideas=ideas)
            p.adds += [(i, ideas) for i in items]
            p.ops.append(f"add {len(items)}")
            last_add_ideas = ideas
            continue
        m_suffix = None if (m_done or m_add) else _DONE_SUFFIX.match(sent.strip(" .!"))
        if (m_done and m_done.group("rest").strip(" .!?")) or m_suffix:
            rest = (m_done or m_suffix).group("rest")  # type: ignore[union-attr]
            if _clean(rest).strip(" .!?").lower() in _ALL:
                p.done_all = True
                p.ops.append("cross off all")
            else:
                items = split_items(rest, ideas=False) if not re.search(r",|;", rest) else split_items(rest, ideas=True)
                p.dones += items
                p.ops.append(f"cross off {len(items)}")
            last_add_ideas = None
            continue
        if _QUERY.search(sent.strip()):
            p.query = True
            p.ops.append("what's left")
            continue
        if bare in _SOCIAL:
            p.social = True
            continue
        if last_add_ideas is not None and re.match(r"^\s*(?:and|also|plus)\b", sent, re.IGNORECASE):  # "…? And dorm costs"
            items = split_items(sent, ideas=last_add_ideas)
            p.adds += [(i, last_add_ideas) for i in items]
            p.ops.append(f"add {len(items)}")
            continue
        p.unknown.append(sent.strip(" \t.!?\"'")[:MAX_ITEM_CHARS])
        p.ops.append("other")
    return p


def command(text: str) -> str | None:
    """The command a whole text is (start, stop, hello, help), or None."""
    return _COMMANDS.get(_clean(text).strip(" .!").lower())


def respond(text: str, items: list[Item], *, pending: str | None = None, muted: bool = False) -> Outcome:
    """Apply one text to a chat's open items. Returns the changes and the reply (also rendered redacted)."""
    text = _clean(text)
    word = text.strip(" .!").lower()

    def done(reply: str | None, redacted: str | None, inbound: str, **kw) -> Outcome:
        return Outcome(reply=reply, reply_redacted=redacted, inbound_redacted=inbound, **kw)

    cmd = _COMMANDS.get(word)
    if cmd == "start":  # the only word that undoes STOP
        return done(START_REPLY, START_REPLY, "START")
    if muted:
        return done(None, None, "(muted chat)", muted=True)
    if cmd == "hello":
        return done(START_REPLY, START_REPLY, "hello")
    if cmd == "stop":
        return done(STOP_REPLY, STOP_REPLY, "STOP", muted=True)
    if cmd == "help":
        return done(HELP_REPLY, HELP_REPLY, "HELP")
    if not text:
        return done(EMPTY_TEXT_REPLY, EMPTY_TEXT_REPLY, "(no text)")
    if pending and word in _YES:
        return _apply(_Parsed(adds=[(pending, True)], ops=["yes"]), items)
    if pending and word in _NO:
        return done("OK, not added.", "OK, not added.", "no")
    return _apply(_parse(text), items)


def _apply(p: _Parsed, items: list[Item]) -> Outcome:
    open_items = list(items)
    added: list[str] = []
    already: list[str] = []
    overflow: list[str] = []
    for item, _ideas in p.adds:
        if any(same_item(item, it.text) for it in open_items) or any(same_item(item, a) for a in added):
            already.append(item)
        elif len(open_items) + len(added) >= MAX_ITEMS:
            overflow.append(item)
        else:
            added.append(item)

    crossed: list[Item] = []
    missing: list[str] = []
    ambiguous: list[list[Item]] = []
    if p.done_all:
        crossed = list(open_items)
    for q in p.dones:
        pool = [it for it in open_items if it not in crossed]
        hits = find(q, pool)
        if len(hits) == 1:
            crossed.append(hits[0])
        elif not hits:
            missing.append(q)
        else:
            ambiguous.append(hits)
    after = [it.text for it in open_items if it not in crossed] + added

    def render(name: Callable[[str], str]) -> str | None:
        parts: list[str] = []
        if p.query:
            if missing:
                parts.append(f"Couldn't find {join_names([name(m) for m in missing])}.")
            if ambiguous:
                parts.append(f"Which one: {join_names([name(it.text) for it in ambiguous[0]])}?")
            if added:
                parts.append(f"Added {join_names([name(a) for a in added])}.")
            parts.append(remaining([name(a) for a in after]))
            return " ".join(parts)
        if added:
            parts.append(f"Added {join_names([name(a) for a in added])}.")
        if already:
            parts.append(f"Already on your list: {join_names([name(a) for a in already])}.")
        if overflow:
            parts.append(f"Your list is full ({MAX_ITEMS} items), so I didn't add {join_names([name(a) for a in overflow])}.")
        if crossed:
            parts.append(f"Crossed off {join_names([name(c.text) for c in crossed])}.")
        if missing:
            parts.append(f"Couldn't find {join_names([name(m) for m in missing])} on your list.")
        if ambiguous:
            parts.append(f"Which one: {join_names([name(it.text) for it in ambiguous[0]])}?")
        if added or crossed:
            parts.append(f"{len(after)} on your list." if after else "Your list is empty.")
        if parts:
            return " ".join(parts)
        if p.unknown:
            return f'Add "{name(p.unknown[0])}" to your list? Reply YES.'
        if p.social:
            return "👍"
        return None

    reply = render(lambda s: s)
    redacted = render(lambda _s: REDACTED)
    offer = p.unknown[0] if (reply and reply.endswith("Reply YES.") and p.unknown) else None
    if reply is None:
        reply = redacted = HELP_REPLY
    return Outcome(reply=_cap(reply), reply_redacted=_cap(redacted or ""), inbound_redacted=" · ".join(p.ops) or "text",
                   add=added, done=[c.id for c in crossed], pending=offer)
