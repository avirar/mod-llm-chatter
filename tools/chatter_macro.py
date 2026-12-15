"""Macro assistance for `.llmc macro` player requests.

A plain player utility: the player types what the macro
should do, C++ validates the request and queues
`player_macro_request`, and this handler generates the
macro against the compact 3.3.5a syntax guide,
validates every line (command whitelist, condition
grammar, retail-only syntax, the client's 255-character
whole-macro cap), and repairs failed output up to two
times. The result goes back to the asking player as
system messages — one macro line per message, because
the client renders every chat message on a single line.
No bot speaks these lines.
"""

import logging
import re

from chatter_db import insert_chat_message
from chatter_group_state import _mark_event
from chatter_identity import config_int
from chatter_llm import call_llm, get_llm_client
from chatter_shared import PromptParts, parse_extra_data

logger = logging.getLogger(__name__)

# The 3.3.5a macro editor's multi-line box caps the whole
# macro at 255 characters, newlines included
# (Blizzard_MacroUI: EditBox letters="255"). A single
# legal line can be 255 characters, so the cap can
# never be stricter than the client's.
_MACRO_CHAR_LIMIT = 255

# The first line goes out shortly after generation and
# each later line one readable beat behind it. The C++
# delivery sequence gate keeps the lines in order even
# when a line has to be retried.
_MACRO_BASE_DELAY_SECONDS = 0.75
_MACRO_LINE_DELAY_SECONDS = 1.0

_MACRO_MAX_TOKENS = 500

# First generation plus two repairs.
_MACRO_MAX_ATTEMPTS = 3

MACRO_SYNTAX_GUIDE = """You are writing macros for World of Warcraft version 3.3.5a (Wrath of the Lich King private server). Follow these syntax rules exactly:

MACRO BASICS
- One command per line. The whole macro must stay under 255 characters.
- First line is usually the metacommand: #showtooltip SpellName (sets icon and tooltip).
- Only 3.3.5a syntax exists. NEVER use modern retail syntax such as [@cursor], [known:...], /castgear, or spells that did not exist in WotLK.

TARGETING COMMANDS
- /targetenemy [options]  target the nearest hostile unit; /targetfriend for friendly units; /targetexact PlayerName
- /focus Unit, /clearfocus, /cleartarget, /assist PlayerName
- These accept the same [options] as /cast, e.g. /targetenemy [noexists]

CORE COMMANDS
- /cast SpellName            cast a spell (aliases: /spell)
- /castsequence reset=X Spell1, Spell2, ...   cast in order; comma-separated list
- /castrandom Spell1, Spell2 cast a random one from the list
- /use ItemName              use an item; /use 13 and /use 14 use trinket slots 1 and 2
- /equip ItemName            equip an item
- /stopcasting, /startattack, /stopattack
- /cancelaura AuraName, /cancelform, /stopmacro [conditions]
- /castglyph GlyphName

CONDITIONS IN SQUARE BRACKETS (comma-combine several = ALL must be true: [flyable,nocombat])
- Put "no" in front of a condition to invert it (lowercase, any token over 2 chars, arguments included): nodead, nocombat, nostealth, noswimming, nomounted, noflyable, nopet, noexists, nomod:shift/ctrl, nostance:1
- mod / modifier (no argument = any modifier held), mod:shift, mod:ctrl, mod:alt, nomod; slash-combine modifiers: mod:shift/ctrl (shift OR ctrl held), nomod:shift/ctrl (neither held)
- button:N or btn:N (which mouse button clicked the macro: 1-5 or LeftButton / RightButton / MiddleButton; names case-insensitive)
- harm (target is hostile), nohelp; help (target is friendly), noharm
- dead, nodead, exists, noexists
- combat, nocombat, stealth, nostealth
- flying (you are flying), flyable (zone allows flying), noflyable
- outdoors, indoors, swimming, noswimming, mounted, nomounted
- pet, nopet, pet:type
- party (target is in your party), raid, group:party, group:raid
- channeling:SpellName (you are channeling that spell)
- stance:# or form:# (shapeshift form number, e.g. stance:1, stance:2, stance:3; no number = any form)
- equipped:ItemName or equipped:SlotType (e.g. equipped:Shield, equipped:Two-Hand); worn:... works the same
- spec:1, spec:2 (active talent group)
- actionbar:# (which action bar the macro button sits on), bonusbar:# (bonus action bar offset), vehicleui, unithasvehicleui (vehicle UI on you / on the target unit)
- cursor:item|money|spell|merchant|macro|guildbankmoney|equipmentset (what the cursor holds)
- An empty group [] is always true.
- Boolean conditions (combat, exists, help, harm, party, raid, dead, flyable, indoors, outdoors, swimming, flying, mounted, stealth) also accept :0 / :1 to compare the value: [dead:0], [combat:1]
- target=UnitId casts on a unit WITHOUT changing your current target. Shorthand @UnitId: @mouseover, @target, @targettarget, @focus, @pet, @player, @party1..4, @raid1..4
- Example: /cast [@mouseover,help] Flash of Light; Flash of Light

CONDITIONAL CHAINS
- /cast [condition] SpellA; SpellB  -> first matching condition wins; the trailing SpellB is the unconditional default.
- /cast [@mouseover,harm] Kidney Shot; Kidney Shot

MULTIPLE BRACKET GROUPS ON ONE LINE
- Conditions inside ONE bracket group combine with commas: ALL must be true (AND).
- Adjacent bracket groups combine with OR: the command fires when ANY group is fully true. /targetenemy [noexists][dead][noharm] retargets when the target is missing, dead, or friendly — valid, long-used 3.3.5a syntax.
- Never tell a player that adjacent bracket groups are invalid syntax; they work in 3.3.5a and are the way to express OR.

CASTSEQUENCE RESETS
- reset=X where X is: combat, target, shift, ctrl, alt, or a number of seconds (reset=10)
- Combine several with "/": reset=combat/10, reset=target/5, reset=shift/15
- Modifier resets are valid 3.3.5a syntax: reset=shift resets the sequence when shift is pressed
- /castsequence also takes conditional chains like /cast: /castsequence [nohelp]Charge,Intercept;[help]Intervene

PET COMMANDS
- /petattack, /petpassive, /petdefensive, /petstay, /petfollow
- /petautocaston SpellName, /petautocastoff SpellName
- Summoning: /cast [nopet] Call Pet 1

OTHER USABLE COMMANDS
- Chat: /say, /y, /p, /ra (raid), /g, /rw, /whisper PlayerName, text
- /target (alias /tar), /dismount, /stand, /invite, /ginvite
- /run and /script execute Lua, but prefer plain macro commands.

ADVANCED EXAMPLES (verified working 3.3.5a macros)

Warrior charge / intercept / intervene (Warbringer):
#showtooltip
/targetenemy [noexists][dead][mod:shift]
/targetparty [noexists][dead]
/startattack [harm,nodead]
/castsequence [nohelp]reset=shift/15 Charge,Intercept,Charge;[help]Intervene

Stance-dancing Charge / Intercept:
#showtooltip [combat,stance:3]Intercept;Charge
/dismount
/targetenemy [dead][noharm]
/startattack
/cast [nocombat,nostance:1]Battle Stance;[combat,nostance:3]Berserker Stance
/cast [combat,stance:3]Intercept;[nocombat,stance:1]Charge

Tank cooldowns on modifier keys:
#showtooltip
/cast [nostance:2]Defensive Stance
/castsequence [nomod:ctrl/shift]Shield Block;[mod:shift] reset=60 Last Stand,Lifeblood,Enraged Regeneration;[mod:ctrl]Shield Wall
/use [mod:shift/ctrl]14
"""

# The `.llmc macro` output contract: bare macro lines, no
# wrapper. The Macro Companion handler reuses the syntax
# guide above with its own editing protocol instead.
MACRO_GUIDE = MACRO_SYNTAX_GUIDE + """
OUTPUT FORMAT
Reply with ONLY the macro lines, one command per line. No explanations, no markdown, no code fences."""

# Commands a 3.3.5a macro may contain. Mirrors the
# bake-off validator that scored 12/12 guided generations.
MACRO_CMDS = {
    'cast', 'spell', 'use', 'castsequence', 'castrandom',
    'equip', 'equipslot', 'stopcasting', 'startattack',
    'stopattack', 'cancelaura', 'cancelform', 'castglyph',
    'stopmacro', 'petattack', 'petdefensive', 'petpassive',
    'petstay', 'petfollow', 'petautocaston', 'petautocastoff',
    'petautocasttoggle', 'target', 'targetexact', 'targetenemy',
    'targetfriend', 'targetenemyplayer', 'targetfriendplayer',
    'targetlasttarget', 'targetlastenemy', 'targetlastfriend',
    'targetparty', 'targetraid', 'changeactionbar',
    'swapactionbar', 'cleartarget', 'clearfocus', 'focus',
    'assist', 'follow', 'say', 's', 'y', 'shout', 'p', 'party',
    'g', 'guild', 'guildc', 'rw', 'whisper', 'w', 't', 'tell',
    'reply', 'r', 'run', 'script', 'click', 'in', 'join',
    'emote', 'e', 'me',
    'ra', 'raid', 'tar', 'dismount', 'stand',
    'invite', 'ginvite',
}
WARN_CMDS = {
    'console', 'reload', 'camp', 'logout', 'gm', 'toggle',
}

# Condition pairs that can never be true together inside one
# comma group (commas AND). Deterministic antonyms only; the
# no-prefix forms are normalized to their base token.
_CONTRADICTORY_PAIRS = {
    frozenset({'exists', 'noexists'}),
    frozenset({'dead', 'nodead'}),
    frozenset({'harm', 'noharm'}),
    frozenset({'harm', 'help'}),
    frozenset({'combat', 'nocombat'}),
    frozenset({'stealth', 'nostealth'}),
    frozenset({'mounted', 'nomounted'}),
    frozenset({'indoors', 'outdoors'}),
    frozenset({'swimming', 'noswimming'}),
    frozenset({'pet', 'nopet'}),
    frozenset({'flyable', 'noflyable'}),
}

# Slash-combined modifiers: mod:shift/ctrl matches shift OR ctrl
# held; nomod:shift/ctrl matches when neither is held (3.3.5a
# syntax used by the realm's working macros). Bare mod/modifier
# means any modifier held; the boolean conditions take an optional
# numeric argument (dead:0, combat:1).
_MOD_COMBO = r'(?:shift|ctrl|alt)(?:/(?:shift|ctrl|alt))*'
_ARG = r'(?::\s*\S+)?'
COND_RE = re.compile(
    r'^(?:nomod(?::\s*' + _MOD_COMBO + r')?|(?:no)?(?:'
    r'actionbar' + _ARG + r'|bar' + _ARG + r'|bonusbar' + _ARG + r'|'
    r'button' + _ARG + r'|btn' + _ARG + r'|'
    r'channeling' + _ARG + r'|combat' + _ARG + r'|dead' + _ARG + r'|'
    r'equipped' + _ARG + r'|worn' + _ARG + r'|exists' + _ARG + r'|'
    r'flyable' + _ARG + r'|flying' + _ARG + r'|group' + _ARG + r'|'
    r'harm' + _ARG + r'|nohelp' + _ARG + r'|help' + _ARG + r'|noharm' + _ARG + r'|'
    r'indoors' + _ARG + r'|mod(?:ifier)?(?::\s*' + _MOD_COMBO + r')?|'
    r'mounted' + _ARG + r'|outdoors' + _ARG + r'|party' + _ARG + r'|'
    r'pet' + _ARG + r'|raid' + _ARG + r'|stance' + _ARG + r'|form' + _ARG + r'|'
    r'spec' + _ARG + r'|stealth' + _ARG + r'|swimming' + _ARG + r'|'
    r'target=[a-z0-9#]+|unithasvehicleui|vehicleui|cursor' + _ARG +
    r'))$|^@[\w#]+$', re.I)

RETAIL_PATTERNS = [
    (r'\[@cursor', 'retail-only [@cursor]'),
    (r'\[known:', 'retail-only [known:]'),
    (r'\[mem:', 'retail-only [mem:]'),
    (r'/castgear\b', 'retail/addon command /castgear'),
    (r'/capacitor\b', 'nonexistent command'),
    (r'petassist', '/petassist is patch 4.2+, not 3.3.5a'),
    (r'/mount\b', '/mount was removed (use /cast)'),
]

# Issue wording that means the macro cannot work in
# 3.3.5a; anything else is suspicious but deliverable.
# '6.0+' catches modifier castsequence resets, which the
# guide rules out and the era's macro docs confirm.
_FAIL_KEYWORDS = (
    'invalid', 'unknown', 'missing', 'retail', 'nonexistent',
    '4.2+', 'was removed', 'nonsense', '>255', '> 255',
    'hallucinated', 'comma-separated', 'duplicate',
    'contradictory',
)


def _strip_fences(text):
    text = re.sub(r'```[a-zA-Z]*\n', '', text)
    return text.replace('```', '')


def _macro_lines(text):
    """Command lines out of a reply, prose ignored."""
    out = []
    for raw in _strip_fences(text).splitlines():
        line = raw.strip().strip('`').strip()
        if not line:
            continue
        if line.startswith('/') or line.startswith('#'):
            out.append(line)
    return out


def validate_macro(text):
    """Check generated macro text against 3.3.5a grammar.

    Args:
        text: Raw LLM reply; may be None.

    Returns:
        Tuple of (lines, verdict, issues). `lines` are the
        command lines found, `verdict` is 'PASS', 'WARN'
        (suspicious but plausibly working) or 'FAIL'
        (definitely not 3.3.5a), and `issues` lists what
        was found.
    """
    text = text or ''
    issues = []
    lines = _macro_lines(text)
    if not lines:
        return [], 'FAIL', ['no macro lines found in response']

    total_len = sum(len(line) for line in lines) + len(lines) - 1
    if total_len > _MACRO_CHAR_LIMIT:
        issues.append(
            f'total {total_len} chars > '
            f'{_MACRO_CHAR_LIMIT}-char macro limit')

    for pat, why in RETAIL_PATTERNS:
        if re.search(pat, text, re.I):
            issues.append(why)

    use_slots = {}
    for line in lines:
        meta = re.match(r'^#(\w+)\s*(.*)$', line)
        if meta:
            if meta.group(1).lower() not in (
                    'showtooltip', 'show', 'cooldown'):
                issues.append(
                    f'unknown metacommand: #{meta.group(1)}')
            continue
        cmd_line = re.match(r'^/(\w+)\s*(.*)$', line)
        if not cmd_line:
            issues.append(f'not a command line: {line[:50]}')
            continue
        cmd, rest = cmd_line.group(1).lower(), cmd_line.group(2)
        if cmd in WARN_CMDS:
            issues.append(f'dubious command in macro: /{cmd}')
        elif cmd not in MACRO_CMDS:
            issues.append(f'invalid/unknown command: /{cmd}')
        if cmd == 'castsequence':
            # Every ; segment is its own conditional chain with
            # its own spell list. Only a space-separated list of
            # three or more words signals a missing comma: two
            # words can be a single spell name ("Heroic Strike").
            for segment in rest.split(';'):
                cleaned = re.sub(r'\[[^\]]*\]', ' ', segment)
                cleaned = re.sub(
                    r'reset=\S+', ' ', cleaned).strip()
                if (',' not in cleaned
                        and len(cleaned.split()) >= 3):
                    issues.append(
                        'castsequence spell list must be '
                        'comma-separated')
                    break
        for slot in re.findall(
                r'/use\s+(?:\[[^\]]*\]\s*)?(\d+)\b',
                line, re.I):
            use_slots[slot] = use_slots.get(slot, 0) + 1
        for cond in re.findall(r'\[([^\]]*)\]', rest):
            tokens = [t.strip().lower() for t in cond.split(',')]
            for pair in _CONTRADICTORY_PAIRS:
                held = {t for t in tokens if t in pair}
                if len(held) == len(pair):
                    issues.append(
                        'contradictory conditions [' + cond
                        + ']: they can never be true together')
                    break
            for token in tokens:
                if not token or COND_RE.match(token):
                    continue
                if re.match(
                        r'^(@cursor|known:.+|mem:.+)$',
                        token, re.I):
                    issues.append(
                        f'retail-only condition [{token}]')
                else:
                    issues.append(
                        f'hallucinated condition [{token}] '
                        '(not 3.3.5a)')
        reset = re.search(r'reset=(\S+)', rest)
        if reset:
            val = reset.group(1)
            parts = val.split('/')
            # 3.3.5a supports modifier resets (reset=shift,
            # reset=shift/15) alongside combat, target and
            # seconds, combined with "/".
            if not all(
                    re.match(
                        r'^(combat|target|\d+|shift|ctrl|alt)$',
                        p, re.I)
                    for p in parts):
                issues.append(
                    f'suspicious castsequence reset={val}')
    for slot, count in use_slots.items():
        if count > 1:
            issues.append(
                f'duplicate /use slot {slot} ({count}x)')

    if not issues:
        return lines, 'PASS', []
    fails = [i for i in issues if any(
        key in i for key in _FAIL_KEYWORDS)]
    return lines, ('FAIL' if fails else 'WARN'), issues


def _deliver_system_lines(
        db, event_id, player_guid, messages):
    """One system message per line, staggered, in sequence.

    The rows carry no bot: macro assistance speaks to the
    asking player as plain server text.
    """
    for i, message in enumerate(messages):
        insert_chat_message(
            db,
            bot_guid=0,
            bot_name='',
            message=message,
            channel='system',
            delay_seconds=(
                _MACRO_BASE_DELAY_SECONDS
                + i * _MACRO_LINE_DELAY_SECONDS
            ),
            event_id=event_id,
            sequence=i,
            player_guid=player_guid,
            addressee_player_guid=player_guid,
            owner_subsystem='macro',
        )


def process_macro_request_event(db, client, config, event):
    """Generate one player-requested macro and send it back.

    The macro rides consecutive system messages, one line
    each: the client renders every chat message on a
    single line, and the delivery sequence gate plus the
    staggered delays keep the lines in order at a
    readable pace.
    """
    event_id = event['id']
    extra = parse_extra_data(
        event.get('extra_data'), event_id,
        'player_macro_request',
    )
    player_guid = int(extra.get('player_guid') or 0)
    request = str(extra.get('request') or '').strip()
    if not player_guid or not request:
        _mark_event(db, event_id, 'skipped')
        return False
    if config_int(
            config, 'LLMChatter.Macro.Enable', 1,
            minimum=0, maximum=1) != 1:
        _mark_event(db, event_id, 'skipped')
        return False

    lines, verdict, issues = [], 'FAIL', []
    attempt = 0
    while attempt < _MACRO_MAX_ATTEMPTS:
        attempt += 1
        prompt = PromptParts(
            request if attempt == 1
            else (
                request
                + "\n\nYour last reply had problems:\n"
                + "\n".join(f"- {issue}" for issue in issues)
                + "\nFix them and reply with ONLY the"
                  " corrected macro lines."
            ),
            MACRO_GUIDE,
        )
        response = call_llm(
            get_llm_client(config), prompt, config,
            max_tokens_override=_MACRO_MAX_TOKENS,
            context='macro',
            label='macro',
            free_text=True,
        )
        lines, verdict, issues = validate_macro(response)
        if verdict != 'FAIL':
            break

    if verdict == 'PASS':
        _deliver_system_lines(
            db, event_id, player_guid, lines)
    elif verdict == 'WARN' and lines:
        # Suspicious but plausibly working: the player
        # can test it in game, silence cannot.
        logger.warning(
            "macro delivered with suspicions: %s",
            '; '.join(issues),
        )
        _deliver_system_lines(
            db, event_id, player_guid, lines)
    else:
        reason = '; '.join(issues[:2]) or 'the reply never parsed'
        _deliver_system_lines(
            db, event_id, player_guid,
            [
                "Macro assistance could not build a valid"
                f" 3.3.5a macro for that request ({reason})."
            ],
        )
        logger.info(
            "macro request unrepairable: %s",
            '; '.join(issues),
        )

    _mark_event(db, event_id, 'completed')
    return True
