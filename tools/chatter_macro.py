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

MACRO_SYNTAX_GUIDE = """You are writing macros for World of Warcraft version 3.3.5a (Wrath of the Lich King private server). Follow these 3.3.5a rules exactly:

MACRO BASICS
- One command per line. The whole macro must stay within 255 characters (the client's macro EditBox cap; stored bodies truncate at 256 UTF-8 characters).
- First line is usually the metacommand #showtooltip SpellName (or #show). Lines starting with # or - are never executed.
- Only 3.3.5a syntax exists. NEVER use modern retail syntax such as [@cursor], [known:...], /castgear, or spells that did not exist in WotLK.
- A command whose arguments are exactly none stops macro parsing at that line.

CONDITIONS ([...] options in front of a command's arguments)
- Commas INSIDE one bracket group mean AND (all must be true): [flyable,nocombat].
- ADJACENT bracket groups on one line mean OR - the first satisfied group wins: /targetenemy [noexists][dead][noharm] fires when the target is missing OR dead OR friendly.
- An empty group [] is always true.
- ";" separates conditional clauses: /cast [mod:shift] Cleave; Cleave - the first matching clause is used; a clause without conditions is the default.
- A lowercase prefix "no" (on tokens longer than 2 characters) negates a condition, arguments included: nodead, nomod, nomod:shift/ctrl, nostance:1.
- Condition names are lowercase and case-sensitive. Arguments follow ":" and are separated with "/" (any of them matches): mod:shift/ctrl = shift OR ctrl held. Bare [mod] / [modifier] = any modifier held.
- target=Unit or @Unit sets the conditional target for that group without changing your real target: /cast [@mouseover,harm] Moonfire; Moonfire
- Conditions marked (*) also accept :0 / :1 to compare the boolean value, e.g. [dead:0] or [combat:1].

3.3.5a CONDITION NAMES
- combat*, exists*, help*, harm*, party*, raid*, dead*, flyable*, indoors*, outdoors*, swimming*, flying*, mounted*, stealth*
- group[:party|:raid] (no argument = any group)
- stance:N / form:N (shapeshift form/stance number; no argument = any form)
- mod / modifier (any modifier), mod:shift, mod:ctrl, mod:alt, nomod
- button (alias btn):N or LeftButton / RightButton / MiddleButton (mouse button used)
- actionbar:N / bar:N (current action bar page, 1-6), bonusbar:N (bonus bar offset)
- equipped:Shield / equipped:Two-Hand / equipped:Head (slot type name) or item class text; worn: is the same
- channeling[:SpellName] (no argument = any channel)
- pet[:family|:PetName], nopet
- spec:1, spec:2 (active talent group)
- vehicleui, unithasvehicleui (vehicle UI on the player / on the target unit)
- cursor[:item|money|spell|merchant|macro|guildbankmoney|equipmentset]

CONDITIONAL CHAINS
- /cast [condition] SpellA; SpellB -> first matching clause wins; trailing SpellB is the unconditional default.
- /cast [@mouseover,harm] Kidney Shot; Kidney Shot

CASTSEQUENCE RESETS
- /castsequence [conditions] reset=n/target/combat/shift/alt/ctrl Spell1, Spell2, ...
- Combine reset conditions with "/": reset=combat/10, reset=target/5, reset=shift/15
- n = seconds of inactivity; target = target changed; combat = leaving combat; shift/ctrl/alt = used with that key held (valid 3.3.5a syntax).
- /castsequence also takes conditional ";" chains: /castsequence [nohelp]reset=shift/15 Charge,Intercept,Charge;[help]Intervene

TARGETING COMMANDS
- /targetenemy [options] (nearest hostile), /targetfriend, /targetenemyplayer, /targetfriendplayer, /targetparty, /targetraid, /targetexact Name, /target Name (alias /tar), /targetlasttarget, /targetlastenemy, /targetlastfriend
- /focus Unit, /clearfocus, /cleartarget, /assist Name, /follow Name
- target=UnitId casts on a unit WITHOUT changing your current target. Shorthand @UnitId: @mouseover, @target, @targettarget, @focus, @pet, @player, @party1..4, @raid1..4
- Example: /cast [@mouseover,help] Flash of Light; Flash of Light

CORE COMMANDS
- /cast SpellName (alias /spell), /castrandom Spell1, Spell2, /castsequence ...
- /use ItemName (slots: /use 13, /use 14), /use [@mouseover] ItemName
- /equip ItemName, /equipslot N ItemName, /equipset Name, /click ButtonName
- /stopcasting, /startattack, /stopattack, /cancelaura AuraName, /cancelform, /stopmacro [conditions], /dismount, /stand
- /changeactionbar N (1-6), /swapactionbar A B
- /petattack, /petfollow, /petstay, /petdefensive, /petpassive, /petautocaston Spell, /petautocastoff Spell, /petautocasttoggle Spell
- Summoning: /cast [nopet] Call Pet 1
- Chat: /say, /yell, /p, /ra (raid), /g, /rw, /w Name, /e, /run and /script (Lua; prefer plain commands)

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

Revenge (castsequence chain, modifier reset):
#showtooltip
/targetenemy [noexists][dead][noharm]
/startattack [harm,nodead]
/castsequence [mod:ctrl]Heroic Strike;reset=shift/3 Revenge,Heroic Strike
/cast [mod:shift]Cleave



CLASS EXAMPLES FROM THE ERA WIKI

Healer (Any) - Heal priority template (alt=self, mouseover, target, target's target, self) (3.3.3):
#showtooltip
/cast [mod:alt,@player][@mouseover,help,nodead][@mouseovertarget,help,nodead][help,nodead][@targettarget,help,nodead][@player] Flash Heal

Healer (Any) - Heal target's target when target is unfriendly (3.3.3):
#showtooltip
/cast [mod:alt,@player][help,nodead][@targettarget,help,nodead][] Flash Heal

Death Knight - Strangulate / Mind Freeze on mouseover (3.3.3):
#showtooltip Strangulate
/cast [target=mouseover,exists] Strangulate; Strangulate
/cast [target=mouseover,exists] Mind Freeze; Mind Freeze

Death Knight - Death Grip a named target (Power Spark), guarded by /stopmacro (3.1.3):
#showtooltip
/cleartarget
/clearfocus
/tar Power Spark
/stopmacro [@target,noexists]
/focus
/cast [@focus] Death Grip

Druid - Mouseover Swiftmend (fallback to target, then self) (3.1.1):
#showtooltip
/cast [target=mouseover,help,nodead][help][target=player] Swiftmend

Druid - Lazy bear tanking castsequence (3.1.1):
#showtooltip
/castsequence reset=4 Mangle (Bear), Lacerate, Swipe (Bear), Lacerate

Hunter - Misdirection chain (focus, pet, default) (wiki):
#showtooltip
/cast [target=focus,help] Misdirection; [target=pet,exists] Misdirection; Misdirection

Hunter - Bestial Wrath burst opener (WotLK):
#showtooltip Bestial Wrath
/use Potion of Speed
/cast Bestial Wrath
/cast Intimidation
/petattack

Mage - Instant Polymorph to focus (Presence of Mind in combat) (WotLK):
#showtooltip Polymorph
/stopcasting
/use [combat] Presence of Mind
/use [@focus] Polymorph

Mage - One-button conjure / ritual / eat (3.3.5):
#showtooltip
/cast [btn:2][mod:shift] Conjure Refreshment
/cast [btn:3][mod:ctrl] Ritual of Refreshment
/stopmacro [mod]
/use [btn:1] Conjured Mana Strudel

Paladin - Taunt: mouseover friendly -> Righteous Defense; mouseover/target hostile -> Hand of Reckoning (3.3.2):
#showtooltip
/cast [@mouseover,help,nodead][help,nodead] Righteous Defense; [@mouseover,harm,nodead][harm,nodead][] Hand of Reckoning

Paladin - Seal and libram swap by mouse button (3.2):
#showtooltip
/cast [button:1] Seal of Corruption; [button:2] Seal of Command
/equip [button:1] Libram of valiance; [button:2] Deadly Gladiator's Libram of Fortitude

Priest - Guardian Spirit: alt=self, ctrl=target, focus if friendly, else target (3.3.3a):
#showtooltip
/cast [mod:alt,target=player][mod:ctrl,target=target][target=focus,exists,nodead,noharm][target=target] Guardian Spirit

Rogue - Stealth / Cloak of Shadows / Vanish by combat state (wiki):
#showtooltip
/castsequence [combat] reset=60 Cloak of Shadows, Vanish; Stealth

Rogue - Tricks of the Trade or Killing Spree on target (wiki):
#showtooltip Killing Spree
/target [target=target,help] targettarget; party1
/cast [help] Tricks of the Trade; [harm] Killing Spree

Shaman - One button harm or heal (WotLK):
/cast [harm] Lightning Bolt; [help] Healing Wave

Shaman - Focus interrupt with Wind Shear (WotLK):
#showtooltip Wind Shear
/dismount
/stopcasting
/cast [target=focus,exists] Wind Shear
/cast Wind Shear
/cast Lightning Bolt

Warlock - Summon any demon by modifier (3.3.5):
#showtooltip [mod:shift] Summon Voidwalker;[mod:ctrl] Summon Succubus;[mod:alt] Summon Felhunter;[nomod] Summon Imp
/cast [mod:shift] Summon Voidwalker;[mod:ctrl] Summon Succubus;[mod:alt] Summon Felhunter;[nomod] Summon Imp

Warlock - Faster Imp casting (Firebolt on pet target, then Incinerate) (3.3):
#showtooltip Incinerate
/cast [target=pettarget,exists] Firebolt
/cast Incinerate

Warlock - Haunt then Curse of Exhaustion (combined reset) (3.1.3):
#showtooltip
/castsequence reset=target/combat/5 Haunt, Curse of Exhaustion

Warrior - Mouseover taunt (alt+mouseover, target, target's target) (3.3.5):
#showtooltip
/cast [mod:alt,@mouseover,harm][harm][@targettarget] Taunt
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
