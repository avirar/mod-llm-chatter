#!/usr/bin/env python3
"""Regression checks for `.llmc macro` assistance.

The validator mirrors the bake-off grammar checks: the
client's own macro editor caps a whole macro at 255
characters (Blizzard_MacroUI EditBox letters="255"),
modifier castsequence resets are 6.0+ syntax, and
retail-only commands never work on 3.3.5a.

Run directly from the module root:
  python tools/tests/test_macro_validation.py
"""

import re
import sys
from pathlib import Path


MODULE_DIR = Path(__file__).resolve().parents[2]
TOOLS_DIR = MODULE_DIR / "tools"
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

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
    / "20261215_macro_request_event.sql"
)
CONF_DIST = MODULE_DIR / "conf" / "mod_llm_chatter.conf.dist"

# The player's original example, whose castsequence
# carried a retail-only modifier reset.
PLAYER_EXAMPLE = """#showtooltip
/targetenemy [noexists][dead][noharm]
/startattack [harm,nodead]
/castsequence [mod:ctrl]Heroic Strike;reset=shift/3 Revenge,Heroic Strike
/cast [mod:shift]Cleave"""

# The same request with the modifier reset repaired.
REPAIRED_EXAMPLE = """#showtooltip
/targetenemy [noexists][dead][noharm]
/startattack [harm,nodead]
/castsequence reset=combat/3 Revenge,Heroic Strike
/cast [mod:ctrl]Heroic Strike
/cast [mod:shift]Cleave"""


def test_validator_accepts_a_valid_macro():
    lines, verdict, issues = chatter_macro.validate_macro(
        REPAIRED_EXAMPLE)
    assert verdict == 'PASS', issues
    assert len(lines) == 6
    assert issues == []


def test_modifier_reset_is_a_fail_not_a_warn():
    # The guide rules modifier resets out and the era's
    # macro docs confirm they are 6.0+ syntax, so the
    # repair loop must see a FAIL, not a deliverable WARN.
    lines, verdict, issues = chatter_macro.validate_macro(
        PLAYER_EXAMPLE)
    assert verdict == 'FAIL', issues
    assert any('reset=shift' in i for i in issues), issues


def test_retail_only_syntax_is_a_fail():
    _, verdict, issues = chatter_macro.validate_macro(
        '/cast [@cursor] Frost Nova')
    assert verdict == 'FAIL'
    assert any('retail-only [@cursor]' == i for i in issues)
    _, verdict, issues = chatter_macro.validate_macro(
        '/castgear equip Head Slot')
    assert verdict == 'FAIL'
    _, verdict, issues = chatter_macro.validate_macro(
        '/petassist Attack')
    assert verdict == 'FAIL'


def test_the_255_character_cap_is_enforced():
    # One legal line may itself be 255 characters, so the
    # whole-macro cap is exactly 255 including newlines.
    at_limit = '/cast ' + 'A' * (255 - len('/cast '))
    lines, verdict, issues = chatter_macro.validate_macro(
        at_limit)
    assert verdict == 'PASS', issues
    over_limit = at_limit + '\n' + '/cast ' + 'B'
    _, verdict, issues = chatter_macro.validate_macro(
        over_limit)
    assert verdict == 'FAIL'
    assert any('> 255' in i for i in issues), issues


def test_prose_and_fences_are_stripped():
    reply = (
        "Sure! Here you go:\n"
        "```\n"
        "#showtooltip Revenge\n"
        "/castsequence reset=combat Revenge,Heroic Strike\n"
        "```\n"
        "Hope that helps!"
    )
    lines, verdict, issues = chatter_macro.validate_macro(reply)
    assert verdict == 'PASS', issues
    assert lines == [
        '#showtooltip Revenge',
        '/castsequence reset=combat Revenge,Heroic Strike',
    ]


def test_contradictory_conditions_are_fails():
    # Commas AND inside one group: these can never fire.
    _, verdict, issues = chatter_macro.validate_macro(
        '/cast [dead,nodead] Spell')
    assert verdict == 'FAIL', issues
    assert any('contradictory' in i for i in issues), issues
    _, verdict, issues = chatter_macro.validate_macro(
        '/targetenemy [harm,help] Attack')
    assert verdict == 'FAIL', issues
    # Compatible redundancy is not a contradiction.
    _, verdict, issues = chatter_macro.validate_macro(
        '/cast [help,noharm] Heal')
    assert verdict != 'FAIL', issues
    # Adjacent groups are separate condition sets, not one
    # AND: the player-verified line must pass.
    lines, verdict, issues = chatter_macro.validate_macro(
        '/targetenemy [noexists][dead][noharm]')
    assert verdict == 'PASS', issues
    assert lines == ['/targetenemy [noexists][dead][noharm]']


def test_unknown_commands_and_conditions_are_fails():
    _, verdict, issues = chatter_macro.validate_macro(
        '/flybird to the moon')
    assert verdict == 'FAIL'
    assert any('invalid/unknown command' in i for i in issues)
    _, verdict, issues = chatter_macro.validate_macro(
        '/cast [fartinbag] Revenge')
    assert verdict == 'FAIL'
    assert any('hallucinated condition' in i for i in issues)


def test_suspicious_but_plausible_is_a_warn():
    # reset=dead is not on the guide's whitelist but is
    # not known-broken either: deliver, don't block.
    lines, verdict, issues = chatter_macro.validate_macro(
        '/castsequence reset=dead Revenge,Heroic Strike')
    assert verdict == 'WARN', issues
    assert lines


def test_empty_reply_is_a_fail():
    lines, verdict, issues = chatter_macro.validate_macro(None)
    assert verdict == 'FAIL'
    assert lines == []
    assert issues == ['no macro lines found in response']


def test_guide_states_the_client_limits():
    guide = chatter_macro.MACRO_GUIDE
    assert '255 characters' in guide
    assert '3.3.5a has NO modifier resets' in guide
    assert '[@cursor]' in guide
    # Adjacent bracket groups are valid 3.3.5a syntax and
    # the guide must say so; a silent guide made the model
    # invent an invalidity rule. The player-confirmed
    # semantics: commas AND within a group, groups OR.
    assert 'MULTIPLE BRACKET GROUPS ON ONE LINE' in guide
    assert '[noexists][dead][noharm]' in guide
    assert 'combine with OR' in guide
    assert 'Never tell a player that adjacent bracket groups' \
        in guide


def test_registry_routes_macro_request():
    handlers = build_handler_map()
    assert (handlers["player_macro_request"]
            is chatter_macro.process_macro_request_event)
    spec = EVENT_REGISTRY["player_macro_request"]
    assert spec.producer == 'LLMChatterCommand.cpp'
    assert spec.payload_fields['request'][0] is str
    assert 'bot_guid' not in spec.payload_fields


def test_schema_contains_macro_request():
    for path in (BASE_SQL, MIGRATION_SQL):
        text = path.read_text(encoding="utf-8")
        assert "'player_macro_request'" in text, path
        assert "'bot_macro_request'" not in text, path


def test_cpp_macro_guards():
    command = (
        MODULE_DIR / "src" / "LLMChatterCommand.cpp"
    ).read_text(encoding="utf-8")
    assert '"player_macro_request"' in command
    assert '"bot_macro_request"' not in command
    # Per-player window and the feature switch stand
    # between the chat line and the queue.
    assert '"macro:" + std::to_string(playerGuid)' in command
    assert '_macroEnable' in command
    # The acks are visible system text, not addon lines.
    assert 'handler->SendSysMessage(' in command

    delivery = (
        MODULE_DIR / "src" / "LLMChatterDelivery.cpp"
    ).read_text(encoding="utf-8")
    assert 'CHAT_MSG_SYSTEM' in delivery
    assert 'system_addressee_gone' in delivery
    assert '"macro_disabled"' in delivery
    # Both poll variants order system and companion lines
    # by the sequence gate, like say/msay.
    assert delivery.count(
        "NOT IN ('say', 'msay', 'system', 'companion')") == 2

    config = (
        MODULE_DIR / "src" / "LLMChatterConfig.cpp"
    ).read_text(encoding="utf-8")
    assert '"LLMChatter.Macro.Enable"' in config
    assert '"LLMChatter.Macro.CooldownSeconds"' in config


def test_conf_dist_documents_macro():
    text = CONF_DIST.read_text(encoding="utf-8")
    assert re.search(
        r"^LLMChatter\.Macro\.Enable = \d+$", text, re.M)
    assert re.search(
        r"^LLMChatter\.Macro\.CooldownSeconds = \d+$",
        text, re.M)


def main() -> int:
    test_validator_accepts_a_valid_macro()
    test_modifier_reset_is_a_fail_not_a_warn()
    test_retail_only_syntax_is_a_fail()
    test_the_255_character_cap_is_enforced()
    test_prose_and_fences_are_stripped()
    test_contradictory_conditions_are_fails()
    test_unknown_commands_and_conditions_are_fails()
    test_suspicious_but_plausible_is_a_warn()
    test_empty_reply_is_a_fail()
    test_guide_states_the_client_limits()
    test_registry_routes_macro_request()
    test_schema_contains_macro_request()
    test_cpp_macro_guards()
    test_conf_dist_documents_macro()
    print("OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
