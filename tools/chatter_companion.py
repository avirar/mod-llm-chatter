"""Macro Companion conversation and canvas editing.

`.llmc companion ask` carries one conversation turn: the
player's request plus the canvas they are looking at
(staged by `.llmc companion canvasput`, consumed by the
ask). The LLM answers like a coding harness — short prose
plus targeted line edits — and this handler applies the
edits to the canvas exactly the way the client applies the
opcodes it receives, validates the result against the same
3.3.5a grammar as `.llmc macro`, repairs failures, and
sends the turn back as hidden LLMC addon packets: prose,
the applied edits, then a full-macro burst that
reconciles the player's canvas.
"""

import json
import logging
import re
import threading
import time

from chatter_db import insert_chat_message
from chatter_group_state import _mark_event
from chatter_identity import config_int
from chatter_llm import call_llm, get_llm_client
from chatter_macro import MACRO_SYNTAX_GUIDE, validate_macro
from chatter_shared import PromptParts, parse_extra_data
from chatter_text import repair_json_string

logger = logging.getLogger(__name__)

# The client's canvas edit box caps the whole macro at 255
# characters (Blizzard_MacroUI EditBox letters="255"), the
# same limit chatter_macro validates against.
_CANVAS_CHAR_LIMIT = 255

# Hidden packets arrive one per row, staggered tightly:
# the delivery sequence gate keeps them in order under
# retries even when a row has to be re-armed.
_COMPANION_BASE_DELAY_SECONDS = 0.5
_COMPANION_LINE_DELAY_SECONDS = 0.35

_COMPANION_MAX_TOKENS = 800

# First generation plus two repairs.
_COMPANION_MAX_ATTEMPTS = 3

# Bounds for one turn's edit batch: enough for a real
# restructuring, few enough that a runaway model cannot
# flood the pane or the burst.
_COMPANION_MAX_EDITS = 12

# Prose payloads are single-line chat-adjacent text: one
# short sentence, bounded so a verbose model cannot bury
# the pane.
_COMPANION_MAX_REPLY_CHARS = 400

# Conversation memory, per player. The addon uploads the
# canvas only when the player edited it, and the server
# consumes the upload on every ask — a follow-up question
# without a hand edit would otherwise see an empty canvas
# and the model would have no idea what was just
# discussed. The bridge therefore remembers the canvas as
# the last turn left it, plus the recent turns, bounded
# like the party thread store: a handful of turns, half
# an hour of silence, one lock. A relog re-uploads anyway
# (the saved draft arrives dirty).
_MEMORY_TURNS = 6
_MEMORY_TTL_SECONDS = 1800

_memory_lock = threading.Lock()
# player_guid -> [last_turn_at, canvas, [(request, reply)]]
_companion_memory: dict = {}


def _prune_memory(now):
    expired = [guid
               for guid, entry in _companion_memory.items()
               if now - entry[0] > _MEMORY_TTL_SECONDS]
    for guid in expired:
        del _companion_memory[guid]


def remember_companion_turn(player_guid, request, reply,
                            canvas):
    """Record one delivered turn as the player's new state."""
    now = time.time()
    with _memory_lock:
        _prune_memory(now)
        entry = _companion_memory.get(player_guid)
        if entry is None:
            entry = [now, '', []]
            _companion_memory[player_guid] = entry
        entry[0] = now
        entry[1] = canvas
        entry[2].append((request, reply))
        del entry[2][:-_MEMORY_TURNS]


def companion_turn_memory(player_guid):
    """What the server still remembers: (canvas, history)."""
    now = time.time()
    with _memory_lock:
        _prune_memory(now)
        entry = _companion_memory.get(player_guid)
        if entry is None:
            return '', []
        return entry[1], list(entry[2])

COMPANION_CONTRACT = """COMPANION EDITING PROTOCOL
You are editing the player's macro canvas line by line, like a coding harness edits code. The canvas is shown as numbered lines (1-based); an empty canvas means there is no macro yet.

Reply with ONLY one JSON object - no markdown, no code fences, no prose outside it:
{"reply": "<one short sentence: what you answered or changed>", "edits": [{"op": "edit", "line": <n>, "text": "<the full replacement line>"}, {"op": "insert", "after": <n>, "text": "<the new line>"}, {"op": "delete", "line": <n>}], "macro": "<optional complete replacement macro>"}

RULES
- Edits apply in the order you list them; each edit sees the result of the edits before it, so re-count the lines as you go.
- "edit" replaces one line (1-based); "insert" adds one line after the given line ("after": 0 inserts at the top); "delete" removes one line.
- "text" is exactly one line: never contain a newline. For a multi-line change, list several edits or use "macro".
- Use "macro" only for a wholesale replacement (a new macro from scratch, or a restructuring too tangled for line edits); it carries the complete macro with \\n between lines. Never mix "macro" with "edits".
- Keep the whole macro within 255 characters, newlines included.
- "reply" is one short sentence with no newlines. It may answer a question instead of editing when the player asked something, and it may stay empty when the edits speak for themselves.
- Never fabricate spell or item names the player did not mention; when a name is unknown, ask in "reply" instead of guessing.
- When 3.3.5a cannot express what the player asked for, say so in "reply" instead of silently approximating or deleting part of the request; when the guide is silent on how something combines, describe the parts you are sure of and say what you are unsure about.
- The syntax guide above is the complete authority on 3.3.5a macro syntax. When a syntax question falls outside it, say you are not sure instead of inventing a rule; never declare syntax invalid without a basis in the guide."""

COMPANION_SYSTEM_PROMPT = (
    MACRO_SYNTAX_GUIDE + "\n\n" + COMPANION_CONTRACT)

_FENCE_RE = re.compile(r"```[a-zA-Z]*")


def _wire_text(text, limit=_COMPANION_MAX_REPLY_CHARS):
    """One-line, bounded prose for a wire payload."""
    text = " ".join(str(text or "").split())
    if len(text) > limit:
        text = text[:limit].rstrip() + "..."
    return text


def _numbered_canvas(canvas_text):
    """The canvas as the model sees it: numbered lines."""
    lines = (canvas_text.splitlines()
             if canvas_text.strip() else [])
    if not lines:
        return ("CANVAS (empty - 0/"
                f"{_CANVAS_CHAR_LIMIT} characters)")
    body = "\n".join(
        f"{i}: {line}" for i, line in enumerate(lines, 1))
    return (f"CANVAS ({len(lines)} lines, "
            f"{len(canvas_text)}/{_CANVAS_CHAR_LIMIT}"
            f" characters)\n{body}")


def build_companion_prompt(
        request, canvas_text, issues=None, history=None):
    """One turn's prompt: syntax guide, history, canvas, request.

    A repair attempt appends the previous attempt's issues
    and asks for the corrected JSON object, the same shape
    the macro handler's repair loop uses. `history` are the
    recent (request, reply) turns of this conversation, so
    follow-ups land on what was actually discussed.
    """
    user = (
        "PLAYER REQUEST\n" + request + "\n\n"
        + _numbered_canvas(canvas_text)
    )
    if history:
        past = ["CONVERSATION SO FAR (most recent last)"]
        for turn_request, turn_reply in history:
            past.append(f"Player: {turn_request}")
            past.append(f"You: {turn_reply}")
        user = ("\n\n".join(past) + "\n\n" + user)
    if issues:
        user += (
            "\n\nYour last reply had problems:\n"
            + "\n".join(f"- {issue}" for issue in issues)
            + "\nFix them and reply with ONLY the"
              " corrected JSON object."
        )
    return PromptParts(user, COMPANION_SYSTEM_PROMPT)


def extract_companion_reply(text):
    """Pull the one JSON object out of a model reply.

    Prose around the object is ignored and a fenced object
    still parses; malformed JSON gets the module's shared
    string repair before it is given up on. Returns the
    parsed object or None.
    """
    if not text:
        return None

    cleaned = _FENCE_RE.sub("", str(text))
    start = cleaned.find("{")
    if start < 0:
        return None

    depth = 0
    in_string = False
    escaped = False
    for i in range(start, len(cleaned)):
        ch = cleaned[i]
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            continue
        if ch == '"':
            in_string = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth != 0:
                continue
            candidate = cleaned[start:i + 1]
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                pass
            try:
                return json.loads(repair_json_string(candidate))
            except Exception:
                return None
    return None


def _edit_index(value):
    """A 1-based line number the model may have typed as a
    number or a digit string; None for anything else."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 1 else None
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip()) or None
    return None


def _normalized_edit(edit):
    """One well-formed edit as (op, index, text), or None.

    `index` is the 1-based line for edit/delete and the
    0-based insertion point for insert. Shape only: the
    range is checked by whoever applies the edit, so the
    client and the server decide independently on text
    they both hold.
    """
    if not isinstance(edit, dict):
        return None
    op = str(edit.get("op") or "").lower()
    if op not in ("edit", "insert", "delete"):
        return None
    if op == "delete":
        line = _edit_index(edit.get("line"))
        return (op, line, "") if line else None
    text = edit.get("text")
    if not isinstance(text, str) or "\n" in text or "\r" in text:
        return None
    text = text.strip()
    if op == "edit":
        line = _edit_index(edit.get("line"))
        return (op, line, text) if line else None
    after = edit.get("after")
    if isinstance(after, bool) or not isinstance(after, int) \
            or after < 0:
        return None
    return (op, after, text)


def apply_companion_edits(canvas_text, edits):
    """Apply harness-style line edits to the canvas.

    Edits apply in order and each sees the result of the
    ones before it — exactly how the client applies the
    opcodes it receives. Out-of-range or malformed edits
    are skipped with a note; the caller reconciles the
    canvas with a full-macro burst afterwards anyway.

    Returns:
        Tuple of (new_canvas_text, notes).
    """
    lines = (canvas_text.splitlines()
             if canvas_text.strip() else [])
    notes = []
    if not isinstance(edits, list):
        return canvas_text, ["edits were not a list; skipped"]
    if len(edits) > _COMPANION_MAX_EDITS:
        notes.append(
            f"turn carried the first {_COMPANION_MAX_EDITS}"
            " edits; the rest were dropped")
        edits = edits[:_COMPANION_MAX_EDITS]

    for edit in edits:
        normalized = _normalized_edit(edit)
        if normalized is None:
            notes.append("edit skipped: not a well-formed edit")
            continue
        op, index, text = normalized
        if op == "edit":
            if index > len(lines):
                notes.append(
                    f"edit skipped: line {index} does not"
                    f" exist ({len(lines)} lines)")
                continue
            lines[index - 1] = text
        elif op == "insert":
            if index > len(lines):
                notes.append(
                    f"insert skipped: after line {index} does"
                    f" not exist ({len(lines)} lines)")
                continue
            lines.insert(index, text)
        else:
            if index > len(lines):
                notes.append(
                    f"delete skipped: line {index} does not"
                    f" exist ({len(lines)} lines)")
                continue
            del lines[index - 1]

    return "\n".join(lines), notes


def companion_edit_opcodes(edits):
    """Wire opcodes for the well-formed edits, in order.

    Every side bounds-checks independently: the client's
    canvas and the server's are the same text this turn,
    and the reconciling burst ends any disagreement.
    """
    out = []
    if not isinstance(edits, list):
        return out
    for edit in edits[:_COMPANION_MAX_EDITS]:
        normalized = _normalized_edit(edit)
        if normalized is None:
            continue
        op, index, text = normalized
        if op == "edit":
            out.append(("EDIT", f"{index}~{text}"))
        elif op == "insert":
            out.append(("INSERT", f"{index}~{text}"))
        else:
            out.append(("DELETE", str(index)))
    return out


def _deliver_companion_rows(db, event_id, player_guid, rows):
    """One hidden LLMC packet per row, staggered, in sequence.

    The rows carry no bot: the companion UI renders them in
    its own pane; chat never sees them. Each entry in
    `rows` is (opcode, payload); an empty payload means the
    opcode travels alone.
    """
    for i, (opcode, payload) in enumerate(rows):
        insert_chat_message(
            db,
            bot_guid=0,
            bot_name='',
            message=(
                f"{opcode}~{payload}" if payload else opcode
            ),
            channel='companion',
            delay_seconds=(
                _COMPANION_BASE_DELAY_SECONDS
                + i * _COMPANION_LINE_DELAY_SECONDS
            ),
            event_id=event_id,
            sequence=i,
            player_guid=player_guid,
            addressee_player_guid=player_guid,
            owner_subsystem='companion',
        )


def build_companion_rows(
        reply, edit_opcodes, notes, verdict, issues,
        lines, burst):
    """The turn's wire rows in delivery order.

    Prose first, then the edits as the player watches them
    apply, then any notes, then the reconciling burst.
    """
    rows = []
    if reply:
        rows.append(('ASK_REPLY', reply))
    rows.extend(edit_opcodes)
    rows.extend(
        ('MACRO_NOTE', _wire_text(note)) for note in notes)
    if verdict == 'WARN':
        # Suspicious but plausibly working, like the macro
        # path: deliver, and let the player see why.
        rows.extend(
            ('MACRO_NOTE',
             _wire_text(f'delivered with suspicions: {issue}'))
            for issue in issues[:3])
    if burst:
        rows.append(('MACRO_BEGIN', ''))
        rows.extend(('MACRO', line) for line in lines)
        rows.append(('MACRO_DONE', ''))
    return rows


def process_companion_chat_event(db, client, config, event):
    """Answer one Macro Companion conversation turn.

    The turn is the player's request plus the canvas they
    are looking at. The reply is prose plus line edits,
    applied here exactly as the client applies them, then
    validated against the 3.3.5a grammar shared with
    `.llmc macro`; the reconciled macro rides a burst of
    hidden packets at the end of the turn.
    """
    event_id = event['id']
    extra = parse_extra_data(
        event.get('extra_data'), event_id,
        'player_companion_chat',
    )
    player_guid = int(extra.get('player_guid') or 0)
    request = str(extra.get('request') or '').strip()
    canvas = str(extra.get('canvas') or '')
    if not player_guid or not request:
        _mark_event(db, event_id, 'skipped')
        return False
    if config_int(
            config, 'LLMChatter.Companion.Enable', 1,
            minimum=0, maximum=1) != 1:
        _mark_event(db, event_id, 'skipped')
        return False

    # The addon uploads the canvas only when the player
    # edited it; fall back to what the server still
    # remembers from the last turn, and carry the recent
    # conversation so follow-ups make sense.
    remembered_canvas, history = companion_turn_memory(
        player_guid)
    if not canvas.strip():
        canvas = remembered_canvas

    verdict, issues = 'FAIL', []
    # (reply, edit opcodes, notes, macro lines, burst) of
    # the last attempt that parsed; None until one does.
    accepted = None
    attempt = 0
    while attempt < _COMPANION_MAX_ATTEMPTS:
        attempt += 1
        prompt = build_companion_prompt(
            request, canvas,
            issues if attempt > 1 else None,
            history=history)
        response = call_llm(
            get_llm_client(config), prompt, config,
            max_tokens_override=_COMPANION_MAX_TOKENS,
            context='companion',
            label='companion',
            free_text=True,
        )
        data = extract_companion_reply(response)
        if not isinstance(data, dict):
            verdict = 'FAIL'
            issues = [
                'the reply was not the single JSON object'
                ' the protocol requires']
            continue

        reply = _wire_text(data.get('reply'))
        macro_field = data.get('macro')
        if isinstance(macro_field, str) and macro_field.strip():
            # Wholesale replacement: the protocol forbids
            # mixing it with edits, so any edits field is
            # ignored with a note.
            new_canvas = (macro_field
                          .replace('\r\n', '\n')
                          .replace('\r', '\n'))
            notes = []
            edit_opcodes = []
            if data.get('edits'):
                notes.append(
                    'a full "macro" replacement was sent;'
                    ' its edits field was ignored')
        else:
            edit_opcodes = companion_edit_opcodes(
                data.get('edits'))
            new_canvas, notes = apply_companion_edits(
                canvas, data.get('edits') or [])

        if new_canvas == canvas and not edit_opcodes \
                and not notes:
            # A pure answer: nothing to validate or
            # reconcile, the canvas already holds what
            # the player is looking at. An empty reply
            # with nothing else carried is a failure.
            if not reply:
                verdict = 'FAIL'
                issues = [
                    'the reply carried neither prose nor'
                    ' edits']
                continue
            accepted = (reply, [], [], [], False)
            verdict = 'PASS'
            issues = []
            break

        lines, verdict, issues = validate_macro(new_canvas)
        # The burst reconciles the player's canvas with
        # the validated server state, even when the turn
        # deleted everything.
        burst = bool(lines) or bool(canvas.strip())
        accepted = (reply, edit_opcodes, notes, lines, burst)
        if verdict != 'FAIL':
            break

    if verdict == 'FAIL':
        _deliver_companion_rows(
            db, event_id, player_guid,
            [('ERROR', _wire_text(
                'Companion could not build a valid 3.3.5a'
                ' macro for that ('
                + ('; '.join(issues[:2])
                   or 'the reply never parsed') + ').'))],
        )
        logger.info(
            "companion turn unrepairable: %s",
            '; '.join(issues))
        _mark_event(db, event_id, 'completed')
        return True

    reply, edit_opcodes, notes, lines, burst = accepted
    if verdict == 'WARN':
        logger.warning(
            "companion macro delivered with suspicions: %s",
            '; '.join(issues))
    rows = build_companion_rows(
        reply, edit_opcodes, notes, verdict, issues,
        lines, burst)

    _deliver_companion_rows(db, event_id, player_guid, rows)
    # The player's canvas after this turn: the reconciled
    # macro when the burst fired, the canvas otherwise.
    # This is what the next turn sees when the client did
    # not upload a hand-edited canvas.
    remember_companion_turn(
        player_guid, request, reply,
        "\n".join(lines) if burst else canvas)
    _mark_event(db, event_id, 'completed')
    return True
