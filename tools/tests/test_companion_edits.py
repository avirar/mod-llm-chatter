#!/usr/bin/env python3
"""Regression checks for the Macro Companion conversation.

The editing model is harness-style: the LLM sees the canvas
as numbered lines, answers with targeted line edits, and the
handler applies them exactly the way the client applies the
opcodes it receives, then validates the result against the
same 3.3.5a grammar as `.llmc macro` and closes the turn
with a reconciling full-macro burst.

Run directly from the module root:
  python tools/tests/test_companion_edits.py
"""

import re
import sys
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parents[2]
TOOLS_DIR = MODULE_DIR / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import chatter_companion  # noqa: E402
import chatter_macro  # noqa: E402
from chatter_event_registry import (  # noqa: E402
    EVENT_REGISTRY,
    build_handler_map,
)

BASE_SQL = (
    MODULE_DIR / "data" / "sql" / "characters" / "base"
    / "00000000_llm_chatter_tables.sql"
)
MIGRATION_SQL = (
    MODULE_DIR / "data" / "sql" / "characters" / "updates"
    / "20261215_companion_chat_event.sql"
)
CONF_DIST = MODULE_DIR / "conf" / "mod_llm_chatter.conf.dist"

CANVAS = """#showtooltip Revenge
/startattack
/castsequence reset=combat Revenge, Heroic Strike"""


def test_edits_apply_in_order_sequentially():
    # Each edit sees the result of the edits before it,
    # exactly like the client's opcode handling.
    canvas = "/cast A\n/cast B"
    edits = [
        {"op": "insert", "after": 0, "text": "/startattack"},
        {"op": "edit", "line": 3, "text": "/cast B [harm]"},
        {"op": "delete", "line": 1},
    ]
    new, notes = chatter_companion.apply_companion_edits(
        canvas, edits)
    assert notes == [], notes
    assert new.splitlines() == ["/cast A", "/cast B [harm]"]


def test_out_of_range_edits_are_skipped_with_notes():
    canvas = "/cast A"
    edits = [
        {"op": "edit", "line": 5, "text": "/cast B"},
        {"op": "delete", "line": 0},
        {"op": "insert", "after": 3, "text": "/cast C"},
    ]
    new, notes = chatter_companion.apply_companion_edits(
        canvas, edits)
    assert new == canvas
    assert len(notes) == 3, notes
    assert any("line 5 does not exist" in n for n in notes)
    assert any("after line 3 does not exist" in n
               for n in notes)
    assert any("not a well-formed edit" in n for n in notes)


def test_insert_positions():
    canvas = "/cast A\n/cast B"
    new, notes = chatter_companion.apply_companion_edits(
        canvas, [{"op": "insert", "after": 2, "text": "/cast C"}])
    assert new == "/cast A\n/cast B\n/cast C"
    assert notes == []

    # An empty canvas accepts only the top insert.
    new, notes = chatter_companion.apply_companion_edits(
        "", [{"op": "insert", "after": 0, "text": "/cast A"}])
    assert new == "/cast A"
    assert notes == []
    new, notes = chatter_companion.apply_companion_edits(
        "", [{"op": "insert", "after": 1, "text": "/cast A"}])
    assert new == ""
    assert len(notes) == 1


def test_malformed_edits_are_noted_not_applied():
    canvas = "/cast A"
    edits = [
        "not an object",
        {"op": "fly", "line": 1},
        {"op": "edit", "line": 1, "text": "/cast B\n/cast C"},
        # A digit-string line number is the model's typo,
        # not a reason to lose the edit.
        {"op": "edit", "line": "1", "text": "/cast B"},
    ]
    new, notes = chatter_companion.apply_companion_edits(
        canvas, edits)
    assert new == "/cast B"
    assert len(notes) == 3, notes


def test_one_turn_is_capped():
    canvas = "\n".join(f"/cast {i}" for i in range(20))
    edits = [{"op": "delete", "line": 1}
             for _ in range(15)]
    new, notes = chatter_companion.apply_companion_edits(
        canvas, edits)
    assert any("first 12" in n for n in notes)
    assert len(new.splitlines()) == 8


def test_edits_that_are_not_a_list():
    new, notes = chatter_companion.apply_companion_edits(
        "/cast A", {"op": "delete", "line": 1})
    assert new == "/cast A"
    assert notes == ["edits were not a list; skipped"]


def test_edit_opcodes_mirror_the_client_protocol():
    edits = [
        {"op": "edit", "line": 2, "text": "/cast B [harm]"},
        {"op": "insert", "after": 0, "text": "/startattack"},
        {"op": "delete", "line": 1},
        {"op": "edit", "line": 0, "text": "x"},
        {"op": "edit", "line": 1, "text": "a\nb"},
    ]
    ops = chatter_companion.companion_edit_opcodes(edits)
    # Well-formed edits travel in order; both sides
    # bounds-check independently against the same canvas.
    assert ops == [
        ("EDIT", "2~/cast B [harm]"),
        ("INSERT", "0~/startattack"),
        ("DELETE", "1"),
    ]


def test_extract_companion_reply():
    extract = chatter_companion.extract_companion_reply
    assert extract('{"reply": "ok"}') == {"reply": "ok"}
    assert extract(
        'Sure!\n```json\n{"reply": "ok"}\n```\nDone'
    ) == {"reply": "ok"}
    assert extract(
        'prefix {"reply": "a { } b", "edits": []} suffix'
    ) == {"reply": "a { } b", "edits": []}
    assert extract(
        '{"reply": "quote \\" inside"}'
    ) == {"reply": 'quote " inside'}
    assert extract('no json here') is None
    assert extract('{"reply": "truncated", "edits": [') is None
    assert extract(None) is None
    assert extract('') is None


def test_wire_text_is_single_line_and_bounded():
    wire = chatter_companion._wire_text
    assert wire("one\n two\tthree") == "one two three"
    assert wire(None) == ""
    bounded = wire("x" * 500, limit=100)
    assert len(bounded) == 103
    assert bounded.endswith("...")


def test_prompt_shows_the_canvas_numbered():
    prompt = chatter_companion.build_companion_prompt(
        "make shift do cleave", CANVAS)
    assert "PLAYER REQUEST\nmake shift do cleave" \
        in prompt.user_prompt
    assert "1: #showtooltip Revenge" in prompt.user_prompt
    assert "3 lines, " in prompt.user_prompt
    assert "/255 characters)" in prompt.user_prompt
    assert "255 characters" in prompt.system_prompt
    assert "COMPANION EDITING PROTOCOL" in prompt.system_prompt


def test_prompt_repair_feedback_and_empty_canvas():
    prompt = chatter_companion.build_companion_prompt(
        "req", "", issues=["bad line"])
    assert "Your last reply had problems" in prompt.user_prompt
    assert "- bad line" in prompt.user_prompt
    empty = chatter_companion.build_companion_prompt("req", "")
    assert "CANVAS (empty - 0/255 characters)" \
        in empty.user_prompt


def test_prompt_carries_the_conversation_history():
    history = [
        ("make a revenge macro", "Created it."),
        ("now add shift cleave", "Added the modifier line."),
    ]
    prompt = chatter_companion.build_companion_prompt(
        "why did you do that?", "/cast A", history=history)
    assert "CONVERSATION SO FAR (most recent last)" \
        in prompt.user_prompt
    assert "Player: make a revenge macro" in prompt.user_prompt
    assert "You: Added the modifier line." in prompt.user_prompt
    # The current turn still leads: request + canvas come
    # after the history block.
    assert prompt.user_prompt.index("PLAYER REQUEST") > \
        prompt.user_prompt.index("CONVERSATION SO FAR")
    assert "1: /cast A" in prompt.user_prompt


def test_memory_round_trip_and_turn_cap():
    guid = 91001
    cc_remember = chatter_companion.remember_companion_turn
    for i in range(10):
        cc_remember(guid, f"request {i}", f"reply {i}",
                    f"/cast {i}")
    canvas, history = chatter_companion.companion_turn_memory(
        guid)
    assert canvas == "/cast 9"
    assert len(history) == chatter_companion._MEMORY_TURNS
    assert history[-1] == ("request 9", "reply 9")
    assert history[0][0] == "request 4"  # oldest kept

    # Memory is per player.
    assert chatter_companion.companion_turn_memory(91002) \
        == ("", [])


def test_memory_expires_after_silence():
    guid = 91003
    chatter_companion.remember_companion_turn(
        guid, "q", "a", "/cast A")
    # Backdate the last turn past the TTL.
    with chatter_companion._memory_lock:
        chatter_companion._companion_memory[guid][0] -= \
            chatter_companion._MEMORY_TTL_SECONDS + 1
    assert chatter_companion.companion_turn_memory(guid) \
        == ("", [])


def test_rows_prose_edits_notes_then_burst():
    rows = chatter_companion.build_companion_rows(
        "Done.", [("EDIT", "2~/cast B")],
        ["edit skipped: x"], "WARN", ["suspicious reset"],
        ["/cast A"], True)
    assert rows == [
        ("ASK_REPLY", "Done."),
        ("EDIT", "2~/cast B"),
        ("MACRO_NOTE", "edit skipped: x"),
        ("MACRO_NOTE",
         "delivered with suspicions: suspicious reset"),
        ("MACRO_BEGIN", ""),
        ("MACRO", "/cast A"),
        ("MACRO_DONE", ""),
    ]


def test_pure_answer_never_bursts():
    # A question answered without touching the canvas must
    # not clear or rewrite what the player is looking at.
    rows = chatter_companion.build_companion_rows(
        "reset=combat resets after combat.", [], [],
        "PASS", [], [], False)
    assert rows == [
        ("ASK_REPLY", "reset=combat resets after combat."),
    ]


def test_deletion_to_empty_still_reconciles():
    rows = chatter_companion.build_companion_rows(
        "Deleted.", [], [], "PASS", [], [], True)
    assert rows == [
        ("ASK_REPLY", "Deleted."),
        ("MACRO_BEGIN", ""),
        ("MACRO_DONE", ""),
    ]


def test_companion_reuses_the_macro_syntax_guide():
    # The companion contract must not drift from the guide
    # `.llmc macro` validates against.
    assert chatter_companion.MACRO_SYNTAX_GUIDE \
        is chatter_macro.MACRO_SYNTAX_GUIDE
    assert chatter_companion.COMPANION_SYSTEM_PROMPT.startswith(
        chatter_macro.MACRO_SYNTAX_GUIDE)
    assert "255 characters" \
        in chatter_companion.COMPANION_SYSTEM_PROMPT


def test_registry_routes_companion_chat():
    handlers = build_handler_map()
    assert (handlers["player_companion_chat"]
            is chatter_companion.process_companion_chat_event)
    spec = EVENT_REGISTRY["player_companion_chat"]
    assert spec.producer == 'LLMChatterCommand.cpp'
    assert spec.payload_fields['request'][0] is str
    # The canvas is optional: a fresh ask carries none.
    assert spec.payload_fields['canvas'][1] is False
    assert 'bot_guid' not in spec.payload_fields


def test_schema_contains_companion_chat():
    for path in (BASE_SQL, MIGRATION_SQL):
        text = path.read_text(encoding="utf-8")
        assert "'player_companion_chat'" in text, path


def test_cpp_companion_guards():
    command = (
        MODULE_DIR / "src" / "LLMChatterCommand.cpp"
    ).read_text(encoding="utf-8")
    assert '"player_companion_chat"' in command
    assert '"companion:" + std::to_string(playerGuid)' \
        in command
    assert '_companionEnable' in command
    assert 'SendCompanionAddonPacket(' in command
    # The canvas upload stages like the profile chunks and
    # `ask` consumes it.
    assert 'g_companionSessions' in command
    assert 'kMaxMacroChars' in command

    delivery = (
        MODULE_DIR / "src" / "LLMChatterDelivery.cpp"
    ).read_text(encoding="utf-8")
    assert 'companion_addressee_gone' in delivery
    assert '"companion_disabled"' in delivery
    assert 'channel == "companion"' in delivery

    shared_h = (
        MODULE_DIR / "src" / "LLMChatterShared.h"
    ).read_text(encoding="utf-8")
    shared_cpp = (
        MODULE_DIR / "src" / "LLMChatterShared.cpp"
    ).read_text(encoding="utf-8")
    assert 'SendCompanionAddonPacket' in shared_h
    assert 'SendCompanionAddonPacket' in shared_cpp
    assert 'kLLMChatterCompanionProtocol' in shared_h

    config = (
        MODULE_DIR / "src" / "LLMChatterConfig.cpp"
    ).read_text(encoding="utf-8")
    assert '"LLMChatter.Companion.Enable"' in config
    assert '"LLMChatter.Companion.CooldownSeconds"' \
        in config


def test_conf_dist_documents_companion():
    text = CONF_DIST.read_text(encoding="utf-8")
    assert re.search(
        r"^LLMChatter\.Companion\.Enable = \d+$", text, re.M)
    assert re.search(
        r"^LLMChatter\.Companion\.CooldownSeconds = \d+$",
        text, re.M)


def main() -> int:
    test_edits_apply_in_order_sequentially()
    test_out_of_range_edits_are_skipped_with_notes()
    test_insert_positions()
    test_malformed_edits_are_noted_not_applied()
    test_one_turn_is_capped()
    test_edits_that_are_not_a_list()
    test_edit_opcodes_mirror_the_client_protocol()
    test_extract_companion_reply()
    test_wire_text_is_single_line_and_bounded()
    test_prompt_shows_the_canvas_numbered()
    test_prompt_repair_feedback_and_empty_canvas()
    test_prompt_carries_the_conversation_history()
    test_memory_round_trip_and_turn_cap()
    test_memory_expires_after_silence()
    test_rows_prose_edits_notes_then_burst()
    test_pure_answer_never_bursts()
    test_deletion_to_empty_still_reconciles()
    test_companion_reuses_the_macro_syntax_guide()
    test_registry_routes_companion_chat()
    test_schema_contains_companion_chat()
    test_cpp_companion_guards()
    test_conf_dist_documents_companion()
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
