"""
Curated catalogs and normalization helpers for TCGplayer Seller Scout:
1. COMMANDER_STAPLES: widely-played legal Commander staples (Sol Ring, Signets,
   Talismans, Counterspells, Ramp, Removal, Card Draw, Tutors, Utility, Lands).
2. POPULAR_CREATURE_TYPES + normalize_creature_type / matches_creature_type for
   matching TCGplayer `customAttributes.fullType` strings.
"""

from __future__ import annotations

import re
from typing import Dict, Optional, Tuple

from card_utils import get_card_match_keys

# Curated legal Commander staples mapped to concise category labels.
# Excludes banned Commander cards (Dockside Extortionist, Mana Crypt, Jeweled Lotus, Nadu).
COMMANDER_STAPLES: Dict[str, str] = {
    # Ramp
    "Sol Ring": "Ramp",
    "Arcane Signet": "Ramp",
    "Azorius Signet": "Ramp",
    "Dimir Signet": "Ramp",
    "Rakdos Signet": "Ramp",
    "Gruul Signet": "Ramp",
    "Selesnya Signet": "Ramp",
    "Orzhov Signet": "Ramp",
    "Izzet Signet": "Ramp",
    "Golgari Signet": "Ramp",
    "Boros Signet": "Ramp",
    "Simic Signet": "Ramp",
    "Talisman of Progress": "Ramp",
    "Talisman of Dominance": "Ramp",
    "Talisman of Indulgence": "Ramp",
    "Talisman of Impulse": "Ramp",
    "Talisman of Unity": "Ramp",
    "Talisman of Hierarchy": "Ramp",
    "Talisman of Creativity": "Ramp",
    "Talisman of Resilience": "Ramp",
    "Talisman of Conviction": "Ramp",
    "Talisman of Curiosity": "Ramp",
    "Fellwar Stone": "Ramp",
    "Mind Stone": "Ramp",
    "Thought Vessel": "Ramp",
    "Liquimetal Torque": "Ramp",
    "Chromatic Lantern": "Ramp",
    "Commander's Sphere": "Ramp",
    "Wayfarer's Bauble": "Ramp",
    "Decanter of Endless Water": "Ramp",
    "Relic of Legends": "Ramp",
    "Thran Dynamo": "Ramp",
    "Gilded Lotus": "Ramp",
    "Worn Powerstone": "Ramp",
    "Cultivate": "Ramp",
    "Kodama's Reach": "Ramp",
    "Rampant Growth": "Ramp",
    "Farseek": "Ramp",
    "Nature's Lore": "Ramp",
    "Three Visits": "Ramp",
    "Sakura-Tribe Elder": "Ramp",
    "Birds of Paradise": "Ramp",
    "Llanowar Elves": "Ramp",
    "Elvish Mystic": "Ramp",
    "Fyndhorn Elves": "Ramp",
    "Delighted Halfling": "Ramp",
    "Bloom Tender": "Ramp",
    "Avacyn's Pilgrim": "Ramp",
    "Harrow": "Ramp",
    "Skyshroud Claim": "Ramp",
    "Explore": "Ramp",
    "Growth Spiral": "Ramp",
    "Smothering Tithe": "Ramp",
    "Dark Ritual": "Ramp",
    "Jeska's Will": "Ramp",
    "Land Tax": "Ramp",
    "Archaeomancer's Map": "Ramp",
    "Sword of the Animist": "Ramp",
    "Solemn Simulacrum": "Ramp",
    "Burnished Hart": "Ramp",
    # Counterspell & Protection
    "Counterspell": "Counterspell",
    "Arcane Denial": "Counterspell",
    "Swan Song": "Counterspell",
    "Negate": "Counterspell",
    "An Offer You Can't Refuse": "Counterspell",
    "Dovin's Veto": "Counterspell",
    "Fierce Guardianship": "Counterspell",
    "Force of Will": "Counterspell",
    "Force of Negation": "Counterspell",
    "Mana Drain": "Counterspell",
    "Pact of Negation": "Counterspell",
    "Dispel": "Counterspell",
    "Flusterstorm": "Counterspell",
    "Spell Pierce": "Counterspell",
    "Delay": "Counterspell",
    "Stubborn Denial": "Counterspell",
    "Wash Away": "Counterspell",
    "Narset's Reversal": "Counterspell",
    "Deflecting Swat": "Protection",
    "Heroic Intervention": "Protection",
    "Teferi's Protection": "Protection",
    "Flawless Maneuver": "Protection",
    "Clever Concealment": "Protection",
    "Lightning Greaves": "Protection",
    "Swiftfoot Boots": "Protection",
    "Mithril Coat": "Protection",
    "Red Elemental Blast": "Counterspell",
    "Pyroblast": "Counterspell",
    "Veil of Summer": "Protection",
    # Removal & Board Wipes
    "Swords to Plowshares": "Removal",
    "Path to Exile": "Removal",
    "Generous Gift": "Removal",
    "Beast Within": "Removal",
    "Chaos Warp": "Removal",
    "Assassin's Trophy": "Removal",
    "Anguished Unmaking": "Removal",
    "Despark": "Removal",
    "Vindicate": "Removal",
    "Mortify": "Removal",
    "Putrefy": "Removal",
    "Terminate": "Removal",
    "Bedevil": "Removal",
    "Pongify": "Removal",
    "Rapid Hybridization": "Removal",
    "Reality Shift": "Removal",
    "Resculpt": "Removal",
    "Infernal Grasp": "Removal",
    "Feed the Swarm": "Removal",
    "Go for the Throat": "Removal",
    "Deadly Rollick": "Removal",
    "Fatal Push": "Removal",
    "Snuff Out": "Removal",
    "Nature's Claim": "Removal",
    "Krosan Grip": "Removal",
    "Abrade": "Removal",
    "Vandalblast": "Removal",
    "Wear // Tear": "Removal",
    "Aura Shards": "Removal",
    "Stroke of Midnight": "Removal",
    "Return to Dust": "Removal",
    "Bane of Progress": "Board Wipe",
    "Blasphemous Act": "Board Wipe",
    "Cyclonic Rift": "Board Wipe",
    "Toxic Deluge": "Board Wipe",
    "Wrath of God": "Board Wipe",
    "Farewell": "Board Wipe",
    "Austere Command": "Board Wipe",
    "Damn": "Board Wipe",
    "Damnation": "Board Wipe",
    "Vanquish the Horde": "Board Wipe",
    "Supreme Verdict": "Board Wipe",
    "Merciless Eviction": "Board Wipe",
    "Living Death": "Board Wipe",
    "The Meathook Massacre": "Board Wipe",
    # Card Draw
    "Rhystic Study": "Card Draw",
    "Mystic Remora": "Card Draw",
    "Esper Sentinel": "Card Draw",
    "Skullclamp": "Card Draw",
    "Sylvan Library": "Card Draw",
    "Phyrexian Arena": "Card Draw",
    "Black Market Connections": "Card Draw",
    "Night's Whisper": "Card Draw",
    "Sign in Blood": "Card Draw",
    "Read the Bones": "Card Draw",
    "Deadly Dispute": "Card Draw",
    "Village Rites": "Card Draw",
    "Brainstorm": "Card Draw",
    "Ponder": "Card Draw",
    "Preordain": "Card Draw",
    "Opt": "Card Draw",
    "Consider": "Card Draw",
    "Frantic Search": "Card Draw",
    "Windfall": "Card Draw",
    "Faithless Looting": "Card Draw",
    "Thrill of Possibility": "Card Draw",
    "Big Score": "Card Draw",
    "Unexpected Windfall": "Card Draw",
    "Harmonize": "Card Draw",
    "Return of the Wildspeaker": "Card Draw",
    "Rishkar's Expertise": "Card Draw",
    "Guardian Project": "Card Draw",
    "Beast Whisperer": "Card Draw",
    "The Great Henge": "Card Draw",
    "The One Ring": "Card Draw",
    "Trouble in Pairs": "Card Draw",
    "Smuggler's Share": "Card Draw",
    "Consecrated Sphinx": "Card Draw",
    "Fact or Fiction": "Card Draw",
    "Bolas's Citadel": "Card Draw",
    "Necropotence": "Card Draw",
    # Tutors & Utility
    "Demonic Tutor": "Tutor",
    "Vampiric Tutor": "Tutor",
    "Diabolic Intent": "Tutor",
    "Enlightened Tutor": "Tutor",
    "Mystical Tutor": "Tutor",
    "Worldly Tutor": "Tutor",
    "Gamble": "Tutor",
    "Fabricate": "Tutor",
    "Idyllic Tutor": "Tutor",
    "Eladamri's Call": "Tutor",
    "Chord of Calling": "Tutor",
    "Finale of Devastation": "Tutor",
    "Green Sun's Zenith": "Tutor",
    "Crop Rotation": "Tutor",
    "Expedition Map": "Tutor",
    "Eternal Witness": "Utility",
    "Reanimate": "Utility",
    "Animate Dead": "Utility",
    "Bala Ged Recovery": "Utility",
    "Noxious Revival": "Utility",
    "Sun Titan": "Utility",
    "Regrowth": "Utility",
    "Sevinne's Reclamation": "Utility",
    "Panharmonicon": "Utility",
    "Seedborn Muse": "Utility",
    "Sensei's Divining Top": "Utility",
    "Scroll Rack": "Utility",
    "Ashnod's Altar": "Utility",
    "Phyrexian Altar": "Utility",
    "Goblin Bombardment": "Utility",
    "Impact Tremors": "Utility",
    "Parallel Lives": "Utility",
    "Anointed Procession": "Utility",
    "Doubling Season": "Utility",
    "Mondrak, Glory Dominus": "Utility",
    # Lands
    "Command Tower": "Land",
    "Exotic Orchard": "Land",
    "Reliquary Tower": "Land",
    "Bojuka Bog": "Land",
    "Rogue's Passage": "Land",
    "Path of Ancestry": "Land",
    "Evolving Wilds": "Land",
    "Terramorphic Expanse": "Land",
    "Myriad Landscape": "Land",
    "Fabled Passage": "Land",
    "Mana Confluence": "Land",
    "City of Brass": "Land",
    "Reflecting Pool": "Land",
    "Cavern of Souls": "Land",
    "Ancient Tomb": "Land",
    "Urborg, Tomb of Yawgmoth": "Land",
    "Yavimaya, Cradle of Growth": "Land",
    "Boseiju, Who Endures": "Land",
    "Otawara, Soaring City": "Land",
    "Takenuma, Abandoned Mire": "Land",
    "Nykthos, Shrine to Nyx": "Land",
    "Field of the Dead": "Land",
    "Homeward Path": "Land",
    "Strip Mine": "Land",
    "Demolition Field": "Land",
    "Ghost Quarter": "Land",
    "Scavenger Grounds": "Land",
    "Temple of the False God": "Land",
    "War Room": "Land",
    "Bonders' Enclave": "Land",
}


def build_commander_staple_lookup() -> Dict[str, Tuple[str, str]]:
    """Builds a canonical match-key index mapping key -> (canonical_name, category)."""
    lookup: Dict[str, Tuple[str, str]] = {}
    for card_name, category in COMMANDER_STAPLES.items():
        for k in get_card_match_keys(card_name):
            lookup.setdefault(k, (card_name, category))
    return lookup


COMMANDER_STAPLE_LOOKUP: Dict[str, Tuple[str, str]] = build_commander_staple_lookup()


POPULAR_CREATURE_TYPES: Tuple[str, ...] = (
    "Ally",
    "Angel",
    "Artificer",
    "Assassin",
    "Avatar",
    "Bat",
    "Bear",
    "Beast",
    "Bird",
    "Cat",
    "Cleric",
    "Construct",
    "Demon",
    "Dinosaur",
    "Dog",
    "Dragon",
    "Drake",
    "Druid",
    "Dwarf",
    "Eldrazi",
    "Elemental",
    "Elephant",
    "Elf",
    "Faerie",
    "Frog",
    "Fungus",
    "Giant",
    "Goblin",
    "God",
    "Golem",
    "Griffin",
    "Halfling",
    "Harpy",
    "Horror",
    "Human",
    "Hydra",
    "Illusion",
    "Imp",
    "Insect",
    "Kavu",
    "Kithkin",
    "Knight",
    "Kobold",
    "Kraken",
    "Leviathan",
    "Lizard",
    "Merfolk",
    "Minotaur",
    "Monk",
    "Mouse",
    "Mutant",
    "Myr",
    "Ninja",
    "Noble",
    "Octopus",
    "Ogre",
    "Ooze",
    "Orc",
    "Otter",
    "Phoenix",
    "Phyrexian",
    "Pirate",
    "Plant",
    "Praetor",
    "Rabbit",
    "Raccoon",
    "Rat",
    "Rogue",
    "Samurai",
    "Saproling",
    "Scarecrow",
    "Scout",
    "Serpent",
    "Shade",
    "Shaman",
    "Shapeshifter",
    "Skeleton",
    "Sliver",
    "Snake",
    "Soldier",
    "Sphinx",
    "Spider",
    "Spirit",
    "Squirrel",
    "Thopter",
    "Time Lord",
    "Treefolk",
    "Troll",
    "Turtle",
    "Tyranid",
    "Unicorn",
    "Vampire",
    "Wall",
    "Warrior",
    "Werewolf",
    "Whale",
    "Wizard",
    "Wolf",
    "Wurm",
    "Zombie",
)

_POPULAR_TYPE_MAP: Dict[str, str] = {t.lower(): t for t in POPULAR_CREATURE_TYPES}

CREATURE_TYPE_PLURAL_ALIASES: Dict[str, str] = {
    "elves": "Elf",
    "dwarves": "Dwarf",
    "wolves": "Wolf",
    "werewolves": "Werewolf",
    "mice": "Mouse",
    "fungi": "Fungus",
    "sphinxes": "Sphinx",
    "phoenixes": "Phoenix",
    "octopuses": "Octopus",
    "octopi": "Octopus",
    "allies": "Ally",
    "faeries": "Faerie",
    "harpies": "Harpy",
    "time lords": "Time Lord",
}

_CREATURE_MARKER_WORDS = {"creature", "tribal", "kindred", "summon"}
_NON_SUBTYPE_WORDS = {
    "legendary",
    "basic",
    "snow",
    "world",
    "ongoing",
    "token",
    "creature",
    "artifact",
    "enchantment",
    "land",
    "instant",
    "sorcery",
    "planeswalker",
    "battle",
    "tribal",
    "kindred",
    "summon",
}


def normalize_creature_type(raw: Optional[str]) -> str:
    """
    Normalizes a user-supplied creature type string (handles plurals like 'Elves' -> 'Elf',
    strips disallowed punctuation, and maps to canonical capitalization).
    """
    if not raw:
        return ""
    cleaned = re.sub(r"[^A-Za-z\s'\-]", "", str(raw)).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)[:40].strip()
    if not cleaned:
        return ""

    low = cleaned.lower()
    if low in CREATURE_TYPE_PLURAL_ALIASES:
        return CREATURE_TYPE_PLURAL_ALIASES[low]
    if low in _POPULAR_TYPE_MAP:
        return _POPULAR_TYPE_MAP[low]

    if low.endswith("s") and len(low) > 2:
        singular = low[:-1]
        if singular in _POPULAR_TYPE_MAP:
            return _POPULAR_TYPE_MAP[singular]

    return cleaned.title()


def matches_creature_type(full_type: Optional[str], target_type: Optional[str]) -> bool:
    """
    Returns True if `full_type` (e.g. 'Legendary Creature — Elf Druid',
    'Creature —\\xa0Phyrexian Elf Warrior', 'Creature Dragon', or DFC 'Front // Back')
    represents a Creature or Kindred/Tribal card with the normalized `target_type` subtype.
    """
    norm_target = normalize_creature_type(target_type)
    if not full_type or not norm_target:
        return False

    cleaned_type = str(full_type).replace("\xa0", " ").replace("\u200b", " ")
    cleaned_type = re.sub(r"\s+", " ", cleaned_type).strip()
    if not cleaned_type:
        return False

    target_low = norm_target.lower()
    subtype_pat = re.compile(rf"(?<![a-z]){re.escape(target_low)}(?![a-z])")

    for face in cleaned_type.split("//"):
        face_str = face.strip()
        if not face_str:
            continue

        dash_match = re.split(r"\s*(?:—|–|\s-\s)\s*", face_str, maxsplit=1)
        if len(dash_match) == 2:
            left_low = dash_match[0].lower()
            right_low = dash_match[1].lower()
            left_tokens = set(re.findall(r"[a-z]+", left_low))
            if not (left_tokens & _CREATURE_MARKER_WORDS):
                continue
            if subtype_pat.search(right_low):
                return True
        else:
            face_low = face_str.lower()
            face_tokens = re.findall(r"[a-z]+", face_low)
            if not (set(face_tokens) & _CREATURE_MARKER_WORDS):
                continue
            remaining = " ".join(tok for tok in face_tokens if tok not in _NON_SUBTYPE_WORDS)
            if remaining and subtype_pat.search(remaining):
                return True

    return False
