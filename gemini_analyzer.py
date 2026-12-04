"""
Gemini Commander Deck Analyzer module for Chimaera MTG.
Integrates with Google Gemini API to produce tactical Commander deck analyses,
card-by-card 1-10 ratings, strategic summaries, win-conditions, and upgrade recommendations.
"""

import json
import logging
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import requests
from requests.adapters import HTTPAdapter

_ORIG_REQUESTS_POST = requests.post
_HTTP_SESSION = requests.Session()
_HTTP_SESSION.mount("https://", HTTPAdapter(pool_connections=4, pool_maxsize=16))


def _post_json(url: str, json_payload: dict, timeout) -> requests.Response:
    """Posts JSON using a pooled keep-alive session, falling back if requests.post is patched in tests."""
    if requests.post is not _ORIG_REQUESTS_POST:
        return requests.post(
            url,
            json=json_payload,
            headers={"Content-Type": "application/json"},
            timeout=timeout,
        )
    return _HTTP_SESSION.post(
        url,
        json=json_payload,
        headers={"Content-Type": "application/json"},
        timeout=timeout,
    )

try:
    import zoneinfo
    EASTERN_TZ = zoneinfo.ZoneInfo("America/New_York")
except Exception:
    import datetime as dt
    EASTERN_TZ = dt.timezone(dt.timedelta(hours=-5), name="EST")


def get_est_timestamp_str(dt_val: datetime | None = None) -> str:
    """Returns formatted datetime string in Eastern Time with EST label."""
    now = dt_val or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    est_dt = now.astimezone(EASTERN_TZ)
    return est_dt.strftime("%Y-%m-%d %H:%M:%S EST")


logger = logging.getLogger(__name__)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_MODEL = "gemini-4-hydrogen"

SUPPORTED_MODELS = [
    {
        "id": "gemini-4-hydrogen",
        "name": "Gemini 4 Hydrogen (Deeper Guidance)",
        "description": "1M unified context Gemini 4 model for deeper strategic guidance, deck analysis, tactics, and fleet synergy.",
    },
    {
        "id": "gemini-3.5-flash-lite",
        "name": "Gemini 3.5 Flash-Lite (Quick Analysis)",
        "description": "Fastest, lowest-cost model for parallel card ratings, quick tactical evaluations, extractions, and API pings.",
    },
]

MODEL_TIER_SEQUENCE = [
    "gemini-4-hydrogen",
    "gemini-3.5-flash-lite",
]

ALLOWED_MODEL_IDS = {m["id"] for m in SUPPORTED_MODELS}

TASK_MODEL_MAP = {
    "deck_analysis": "gemini-4-hydrogen",
    "deck_tactics": "gemini-4-hydrogen",
    "fleet_synergy": "gemini-4-hydrogen",
    "card_ratings": "gemini-3.5-flash-lite",
    "card_evaluation": "gemini-3.5-flash-lite",
    "data_extraction": "gemini-3.5-flash-lite",
    "api_test": "gemini-3.5-flash-lite",
}

MODEL_FALLBACK_MAP = {
    "gemini-4": "gemini-4-hydrogen",
    "gemini-4-hydrogen": "gemini-4-hydrogen",
    "gemini-4-flash": "gemini-4-hydrogen",
    "4": "gemini-4-hydrogen",
    "hydrogen": "gemini-4-hydrogen",
    "gemini-3.8-flash": "gemini-4-hydrogen",
    "gemini-3.8": "gemini-4-hydrogen",
    "gemini-3.8-pro": "gemini-4-hydrogen",
    "3.8": "gemini-4-hydrogen",
    "gemini-3.7-flash": "gemini-4-hydrogen",
    "gemini-3.7": "gemini-4-hydrogen",
    "3.7": "gemini-4-hydrogen",
    "gemini-3.6-flash": "gemini-4-hydrogen",
    "gemini-3.6": "gemini-4-hydrogen",
    "gemini-3.5-flash": "gemini-3.5-flash-lite",
    "gemini-3.5": "gemini-3.5-flash-lite",
    "3.5": "gemini-3.5-flash-lite",
    "3.5-lite": "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.5-pro": "gemini-4-hydrogen",
    "gemini-3.1-pro-preview": "gemini-4-hydrogen",
    "gemini-2.5-flash": "gemini-4-hydrogen",
    "gemini-2.5-flash-lite": "gemini-3.5-flash-lite",
    "gemini-2.0-flash": "gemini-4-hydrogen",
    "gemini-2.0-flash-lite": "gemini-3.5-flash-lite",
    "gemini-1.5-pro": "gemini-4-hydrogen",
    "gemini-1.5-flash": "gemini-3.5-flash-lite",
    "gemini-pro": "gemini-4-hydrogen",
}

DEEPER_GUIDANCE_TASKS = {"deck_analysis", "deck_tactics", "fleet_synergy"}


def get_model_for_task(task_type: str, preferred_model: str | None = None) -> str:
    """
    Resolves the appropriate Gemini model (strictly one of the two supported models:
    gemini-4-hydrogen for deeper guidance or gemini-3.5-flash-lite for quick analysis).
    - If preferred_model is 'auto', None, or empty, routes to the task-optimized model.
    - Otherwise, honors explicit user model selection (mapping legacy aliases to supported models).
    """
    if preferred_model and str(preferred_model).strip().lower() not in ("auto", "default", "none", ""):
        clean_pref = str(preferred_model).strip()
        resolved = MODEL_FALLBACK_MAP.get(clean_pref, clean_pref)
        if resolved in ALLOWED_MODEL_IDS:
            return resolved
    return TASK_MODEL_MAP.get(task_type, DEFAULT_MODEL)


def get_thinking_level_for_task(model: str, task_type: str = "deck_analysis") -> str | None:
    """Returns optimal thinkingLevel for Gemini 3/4 models without sending unsupported 'minimal' to Gemini 4."""
    if "gemini-4" in model:
        return "medium" if task_type in DEEPER_GUIDANCE_TASKS else "low"
    if "gemini-3" in model:
        if "flash-lite" in model and task_type in ("api_test", "data_extraction", "card_ratings"):
            return "minimal"
        return "low"
    return None


def extract_text_from_parts(parts: list[dict]) -> str:
    """Extracts final answer text from generateContent parts, skipping any thought parts."""
    text_chunks = [
        p.get("text", "")
        for p in (parts or [])
        if isinstance(p, dict) and not p.get("thought") and p.get("text")
    ]
    return "".join(text_chunks).strip()


TACTICS_SECTIONS = {
    "opening_hand": {
        "title": "Opening Hand & Mulligan Guide",
        "description": "What to look for in an opening hand, keep/mulligan criteria, key cards, and red flags.",
        "icon": "✋",
    },
    "combos": {
        "title": "Combos & Synergy Lines",
        "description": "Infinite loops, game-winning combos, and high-synergy lines present in the deck with step-by-step instructions.",
        "icon": "⚡",
    },
    "game_plan": {
        "title": "Game Plan by Phase",
        "description": "Turn-by-turn priorities across early, mid, and late game, sequencing, and pivot signals.",
        "icon": "🗺️",
    },
    "threats": {
        "title": "Threats & Interaction",
        "description": "Removal priorities, threat coverage, bad matchups, and playing around board wipes.",
        "icon": "🎯",
    },
    "commander_usage": {
        "title": "Commander Usage & Timing",
        "description": "Ideal cast timing, protection options, recast thresholds, and commander tax management.",
        "icon": "👑",
    },
}

CARD_RATING_ITEM_SCHEMA = {
    "type": "object",
    "properties": {
        "card_name": {"type": "string"},
        "quantity": {"type": "integer"},
        "rating": {"type": "number"},
        "role": {"type": "string"},
        "purpose": {"type": "string"},
        "verdict": {"type": "string"},
    },
    "required": ["card_name", "quantity", "rating", "role", "purpose", "verdict"],
}

CARD_RATINGS_SCHEMA = {
    "type": "object",
    "properties": {
        "card_ratings": {
            "type": "array",
            "items": CARD_RATING_ITEM_SCHEMA,
        }
    },
    "required": ["card_ratings"],
}

_CORE_PROPERTIES = {
    "deck_name": {"type": "string"},
    "commander": {"type": "array", "items": {"type": "string"}},
    "partner_or_companion": {"type": ["string", "null"]},
    "color_identity": {"type": "array", "items": {"type": "string"}},
    "archetype": {"type": "string"},
    "estimated_power_level": {"type": "number"},
    "power_bracket": {"type": "string"},
    "overall_summary": {"type": "string"},
    "mana_base_analysis": {"type": "string"},
    "key_synergies": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "cards": {"type": "array", "items": {"type": "string"}},
                "description": {"type": "string"},
            },
            "required": ["name", "cards", "description"],
        },
    },
    "win_conditions": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "type": {"type": "string"},
                "description": {"type": "string"},
                "key_cards": {"type": "array", "items": {"type": "string"}},
                "difficulty_or_speed": {"type": "string"},
            },
            "required": ["title", "type", "description", "key_cards", "difficulty_or_speed"],
        },
    },
    "upgrades": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "card_in": {"type": "string"},
                "card_out": {"type": "string"},
                "category": {"type": "string"},
                "rationale": {"type": "string"},
                "estimated_impact": {"type": "string"},
                "color_identity": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["card_in", "card_out", "category", "rationale", "estimated_impact", "color_identity"],
        },
    },
    "cut_recommendations": {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "card_name": {"type": "string"},
                "reason": {"type": "string"},
            },
            "required": ["card_name", "reason"],
        },
    },
}

_CORE_REQUIRED = [
    "deck_name",
    "commander",
    "color_identity",
    "archetype",
    "estimated_power_level",
    "power_bracket",
    "overall_summary",
    "mana_base_analysis",
    "key_synergies",
    "win_conditions",
    "upgrades",
    "cut_recommendations",
]

DECK_CORE_SCHEMA = {
    "type": "object",
    "properties": _CORE_PROPERTIES,
    "required": _CORE_REQUIRED,
}

FULL_DECK_SCHEMA = {
    "type": "object",
    "properties": {
        **_CORE_PROPERTIES,
        "card_ratings": {
            "type": "array",
            "items": CARD_RATING_ITEM_SCHEMA,
        },
    },
    "required": [*_CORE_REQUIRED, "card_ratings"],
}

TACTICS_SCHEMAS = {
    "opening_hand": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "keep_criteria": {"type": "array", "items": {"type": "string"}},
            "priority_cards": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"card_name": {"type": "string"}, "why": {"type": "string"}},
                    "required": ["card_name", "why"],
                },
            },
            "red_flags": {"type": "array", "items": {"type": "string"}},
            "ideal_land_count": {"type": "string"},
            "example_keeps": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "hand": {"type": "array", "items": {"type": "string"}},
                        "verdict": {"type": "string"},
                        "reason": {"type": "string"},
                    },
                    "required": ["hand", "verdict", "reason"],
                },
            },
            "mulligan_tips": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "keep_criteria", "priority_cards", "red_flags", "ideal_land_count", "example_keeps", "mulligan_tips"],
    },
    "combos": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "combos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "type": {"type": "string"},
                        "cards": {"type": "array", "items": {"type": "string"}},
                        "steps": {"type": "array", "items": {"type": "string"}},
                        "result": {"type": "string"},
                        "tutors_or_redundancy": {"type": "array", "items": {"type": "string"}},
                        "vulnerabilities": {"type": "string"},
                    },
                    "required": ["name", "type", "cards", "steps", "result", "tutors_or_redundancy", "vulnerabilities"],
                },
            },
            "near_combos": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "cards_in_deck": {"type": "array", "items": {"type": "string"}},
                        "missing": {"type": "string"},
                        "result": {"type": "string"},
                    },
                    "required": ["name", "cards_in_deck", "missing", "result"],
                },
            },
        },
        "required": ["summary", "combos", "near_combos"],
    },
    "game_plan": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "phases": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "phase": {"type": "string"},
                        "goals": {"type": "array", "items": {"type": "string"}},
                        "key_plays": {"type": "array", "items": {"type": "string"}},
                        "avoid": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["phase", "goals", "key_plays", "avoid"],
                },
            },
            "pivot_signals": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "phases", "pivot_signals"],
    },
    "threats": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "removal_priorities": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "threat": {"type": "string"},
                        "why": {"type": "string"},
                        "answers_in_deck": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["threat", "why", "answers_in_deck"],
                },
            },
            "bad_matchups": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "archetype": {"type": "string"},
                        "why": {"type": "string"},
                        "how_to_adapt": {"type": "string"},
                    },
                    "required": ["archetype", "why", "how_to_adapt"],
                },
            },
            "board_wipe_plan": {"type": "string"},
            "hold_up_tips": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "removal_priorities", "bad_matchups", "board_wipe_plan", "hold_up_tips"],
    },
    "commander_usage": {
        "type": "object",
        "properties": {
            "summary": {"type": "string"},
            "ideal_cast_turn": {"type": "string"},
            "cast_timing_tips": {"type": "array", "items": {"type": "string"}},
            "protection_options": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"card_name": {"type": "string"}, "how": {"type": "string"}},
                    "required": ["card_name", "how"],
                },
            },
            "recast_threshold": {"type": "string"},
            "when_not_to_cast": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["summary", "ideal_cast_turn", "cast_timing_tips", "protection_options", "recast_threshold", "when_not_to_cast"],
    },
}


class GeminiAnalysisError(Exception):
    """Raised when Gemini API analysis fails."""
    pass


class GeminiAnalyzer:
    """Handles prompt construction, API dispatch to Google Gemini, and structured JSON parsing."""

    def __init__(self, api_key: str | None = None, model: str | None = None):
        self.api_key = api_key or os.getenv("GEMINI_API_KEY", "").strip()
        raw_model = model or os.getenv("GEMINI_DEFAULT_MODEL", DEFAULT_MODEL)
        self.requested_model = raw_model
        self.model = get_model_for_task("deck_analysis", preferred_model=raw_model)

    @staticmethod
    def get_available_models(api_key: str | None = None) -> list[dict]:
        """Returns the curated list of supported models for Gemini Strategic Intel."""
        return list(SUPPORTED_MODELS)

    @staticmethod
    def test_api_key(api_key: str, model: str | None = None) -> tuple[bool, str]:
        """Tests whether a Gemini API key is valid using the quick analysis model by default."""
        if not api_key or not str(api_key).strip():
            return False, "Gemini API key is required."

        clean_key = str(api_key).strip()
        # For health check / ping, use lightweight model (gemini-3.5-flash-lite) by default,
        # or the explicitly requested model if specified
        test_model = get_model_for_task("api_test", preferred_model=model)
        url = f"{GEMINI_API_BASE}/{test_model}:generateContent?key={clean_key}"
        gen_config: dict = {
            "maxOutputTokens": 256 if "gemini-4" in test_model else 64,
        }
        thinking_level = get_thinking_level_for_task(test_model, "api_test")
        if thinking_level:
            gen_config["thinkingConfig"] = {"thinkingLevel": thinking_level}

        payload = {
            "contents": [
                {"parts": [{"text": "Reply with only the word: OK"}]}
            ],
            "generationConfig": gen_config,
        }

        # Direct execution with short retry on transient errors
        for attempt in range(2):
            try:
                resp = _post_json(url, payload, timeout=(5, 10))
                if resp.status_code == 200:
                    return True, "API Key successfully verified."
                elif resp.status_code in (429, 503) and attempt == 0:
                    time.sleep(1)
                    continue
                else:
                    try:
                        err_json = resp.json()
                        msg = err_json.get("error", {}).get("message", f"HTTP {resp.status_code}")
                    except Exception:
                        msg = f"HTTP {resp.status_code}: {resp.text[:150]}"
                    return False, f"Gemini API Error ({test_model}): {msg}"
            except Exception as e:
                if attempt == 0:
                    time.sleep(1)
                    continue
                return False, f"Connection failed ({test_model}): {str(e)}"

        return False, f"Gemini API ping timed out or failed ({test_model})."

    @staticmethod
    def _dedupe_cards_for_rating(cards: list[dict], commanders: list[str]) -> list[dict]:
        """Deduplicates cards by lowercase name while preserving order, quantities, and commander flag."""
        cmdr_set = {c.strip().lower() for c in (commanders or []) if c and str(c).strip()}
        deduped: list[dict] = []
        by_name: dict[str, dict] = {}
        for c in cards:
            name = (c.get("name") or "").strip()
            if not name:
                continue
            key = name.lower()
            qty = max(1, int(c.get("quantity", 1) or 1))
            is_cmdr = (c.get("section") == "commander") or (key in cmdr_set)
            if key in by_name:
                by_name[key]["quantity"] += qty
                by_name[key]["is_commander"] = by_name[key]["is_commander"] or is_cmdr
            else:
                entry = {"name": name, "quantity": qty, "is_commander": is_cmdr}
                by_name[key] = entry
                deduped.append(entry)
        return deduped

    def _build_deck_context(
        self,
        deck_data: dict,
        scryfall_metadata: dict | None = None,
        custom_instructions: str = "",
    ) -> dict:
        """Builds shared prompt context, format rules, and deduplicated card list for deck analysis."""
        deck_name = deck_data.get("deck_name", "Commander Deck")
        commanders = deck_data.get("commander", [])
        cards = deck_data.get("cards", [])

        card_lines = []
        for c in cards:
            c_name = c["name"]
            qty = c.get("quantity", 1)
            section = c.get("section", "mainboard")
            meta = (scryfall_metadata or {}).get(c_name.lower(), {})
            type_line = meta.get("type_line", "")
            mana_cost = meta.get("mana_cost", "")
            price = meta.get("prices", {}).get("usd", "")

            extra_str = f" [{type_line}]" if type_line else ""
            if mana_cost:
                extra_str += f" ({mana_cost})"
            if price:
                extra_str += f" ~${price}"

            prefix = "[COMMANDER] " if section == "commander" or c_name in commanders else ""
            card_lines.append(f"{prefix}{qty}x {c_name}{extra_str}")

        decklist_prompt_text = "\n".join(card_lines)

        is_pauper = bool(
            deck_data.get("is_pauper")
            or deck_data.get("deck_format") == "pauper_commander"
        )

        cid_list = deck_data.get("color_identity") or []
        if not cid_list and "stats" in deck_data and isinstance(deck_data["stats"], dict):
            cid_list = deck_data["stats"].get("color_identity", [])
        cid_str = ", ".join(cid_list) if cid_list else "Colorless"

        if is_pauper:
            system_instruction = (
                "You are an elite Magic: The Gathering Pauper Commander (PDH / Pauper EDH) tactical deck analyst, tournament judge, "
                "and deck-building architect. You evaluate decks with clinical precision, strategic depth, and high authority. "
                "CRITICAL FORMAT RULES FOR PAUPER COMMANDER: "
                "1. The Commander must be an UNCOMMON creature (it does NOT have to be legendary). "
                "2. The 99 cards in the library must have ALL been printed at COMMON rarity in paper MTG or MTGO. "
                "3. Mystic Remora and Rhystic Study are BANNED in Pauper Commander. "
                "4. ALL upgrade suggestions ('card_in') MUST be 100% legal in Pauper Commander (strictly COMMON cards; no uncommons, rares, or mythics allowed in the 99). "
                f"5. ALL upgrade suggestions ('card_in') MUST strictly conform to the Commander's color identity [{cid_str}]. "
                "You must output ONLY valid JSON matching the exact required schema."
            )
            format_header = f"FORMAT: Pauper Commander (PDH / Pauper EDH) | COMMANDER COLOR IDENTITY: [{cid_str}]"
            upgrade_constraint = " (CRITICAL PAUPER COMMANDER CONSTRAINT: Every single 'card_in' MUST be printed at COMMON rarity. Do NOT recommend Rares, Mythics, or Uncommons for the 99-card deck, and do NOT recommend Rhystic Study or Mystic Remora.)"
        else:
            system_instruction = (
                "You are an elite Magic: The Gathering Commander (EDH) tactical deck analyst, tournament judge, "
                "and deck-building architect. You evaluate decks with clinical precision, strategic depth, and high authority. "
                f"CRITICAL COMMANDER RULE: Every card upgrade ('card_in') MUST strictly match the designated Commander's color identity [{cid_str}]. Never recommend cards containing mana symbols or hybrid mana outside [{cid_str}]. "
                "You must output ONLY valid JSON matching the exact required schema."
            )
            format_header = f"FORMAT: Regular Commander (EDH) | COMMANDER COLOR IDENTITY: [{cid_str}]"
            upgrade_constraint = ""

        total_count = sum(c.get("quantity", 1) for c in cards)
        deck_header = (
            f"{format_header}\n"
            f"DECK NAME: {deck_name}\n"
            f"DESIGNATED COMMANDER(S): {', '.join(commanders) if commanders else 'Not explicitly specified'}\n"
            f"COMMANDER COLOR IDENTITY: [{cid_str}]\n"
            f"TOTAL CARD COUNT: {total_count}\n\n"
            f"DECK LIST:\n{decklist_prompt_text}\n"
        )
        if custom_instructions:
            deck_header += f"\nUSER NOTES / CUSTOM INSTRUCTIONS: {custom_instructions}\n"

        return {
            "deck_name": deck_name,
            "commanders": commanders,
            "cid_list": cid_list,
            "cid_str": cid_str,
            "system_instruction": system_instruction,
            "upgrade_constraint": upgrade_constraint,
            "deck_header": deck_header,
            "unique_cards": self._dedupe_cards_for_rating(cards, commanders),
        }

    def _finalize_analysis(self, parsed_json: dict, ctx: dict, model_used: str) -> dict:
        """Normalizes defaults and filters off-color upgrade recommendations."""
        parsed_json.setdefault("deck_name", ctx["deck_name"])
        parsed_json.setdefault("commander", ctx["commanders"])
        parsed_json.setdefault("card_ratings", [])
        parsed_json.setdefault("win_conditions", [])

        cid_list = ctx["cid_list"]
        raw_upgrades = parsed_json.get("upgrades", [])
        if cid_list and isinstance(raw_upgrades, list):
            allowed_set = {c.upper() for c in cid_list if c}
            filtered_upgrades = []
            for u in raw_upgrades:
                u_cid = u.get("color_identity")
                if isinstance(u_cid, (list, set)):
                    u_pips = {c.upper() for c in u_cid if c and c.upper() in ("W", "U", "B", "R", "G")}
                    if not u_pips.issubset(allowed_set):
                        logger.warning(
                            f"Dropping off-color Gemini upgrade recommendation: '{u.get('card_in')}' "
                            f"(colors: {sorted(list(u_pips))} not in deck colors {sorted(list(allowed_set))})"
                        )
                        continue
                filtered_upgrades.append(u)
            parsed_json["upgrades"] = filtered_upgrades
        else:
            parsed_json.setdefault("upgrades", [])

        parsed_json.setdefault("cut_recommendations", [])
        parsed_json.setdefault("overall_summary", "Deck analysis complete.")
        parsed_json["_model_used"] = model_used
        self.model = model_used
        return parsed_json

    def analyze_deck(
        self,
        deck_data: dict,
        scryfall_metadata: dict | None = None,
        custom_instructions: str = "",
    ) -> dict:
        """
        Submits full Commander deck details to Gemini and parses the structured tactical analysis.
        For decks larger than 30 unique cards, splits core strategy from chunked card ratings in parallel.
        """
        if not self.api_key:
            raise GeminiAnalysisError(
                "Gemini API Key is not configured. Please enter your Gemini API key in the settings modal or set GEMINI_API_KEY in .env."
            )

        cards = deck_data.get("cards", [])
        if not cards:
            raise GeminiAnalysisError("Deck contains no cards to analyze.")

        ctx = self._build_deck_context(deck_data, scryfall_metadata, custom_instructions)
        target_model = get_model_for_task("deck_analysis", preferred_model=self.model)
        cid_str = ctx["cid_str"]
        deck_name = ctx["deck_name"]
        commanders = ctx["commanders"]
        cid_list = ctx["cid_list"]
        upgrade_constraint = ctx["upgrade_constraint"]
        unique_cards = ctx["unique_cards"]

        core_requirements = f"""TASK REQUIREMENTS:
1. OVERALL STRATEGY & IDENTITY:
   - Identify the deck's primary archetype, tempo/speed, gameplan, and estimated power level (1.0 to 10.0 scale, e.g. 7.5).
   - Assign a Power Bracket: 'Casual (1-4)', 'Focused (5-6)', 'Optimized (7-8)', 'High-Power (8-9)', or 'cEDH (9-10)'.
   - Evaluate mana base health, ramp package, color balance, and curve.

2. WIN CONDITIONS & COMBOS:
   - Identify primary win conditions (combat damage, combo lines, commander damage, aristocrats drain, alternate win-cons, etc.).
   - List the exact key cards needed, execution steps, and resilience/speed rating.

3. PROPOSED CARD UPGRADES & SWAPS:
   - Suggest 4 to 8 high-impact card upgrades.{upgrade_constraint}
   - CRITICAL COMMANDER COLOR IDENTITY RULE: Every suggested 'card_in' MUST strictly match the Commander's color identity [{cid_str}]. For example, in a Mono-Green deck, ALL suggestions MUST be Green or Colorless. Never recommend cards containing mana symbols or hybrid mana outside [{cid_str}] (e.g., no Blue, Black, Red, or White cards for a Mono-Green deck).
   - STRATEGY ALIGNMENT: Recommend upgrades that offer the STRONGEST BUFFS to what this deck is actually doing (amplifying core engines, enablers, payoffs, or finishers) or solving critical curve, draw, and interaction deficits.
   - For each upgrade, specify 'card_in' (the recommended addition), 'card_out' (the card to cut from the current list), 'category' ('Power', 'Synergy', 'Mana Base', 'Protection', 'Speed', 'Budget'), 'rationale' (clear explanation of why this swap improves speed, consistency, or power), 'estimated_impact' ('High', 'Medium', 'Low'), and 'color_identity' (array of color letters e.g. ["G"] or []).

4. CUT RECOMMENDATIONS:
   - List the 3 to 6 weakest cards in the deck with reasons why they should be replaced."""

        ratings_rules = """CARD RATINGS REQUIREMENTS:
- Provide an entry in 'card_ratings' for each target card:
  * 'card_name': Exact card name
  * 'quantity': Number of copies
  * 'rating': Effectiveness score on a 1.0 to 10.0 scale specifically within THIS deck's synergy and strategy (10 = absolute pillar/staple for this commander, 7 = strong synergizer, 5 = functional filler, 1-4 = suboptimal/cut candidate).
  * 'role': One of ['Commander', 'Ramp', 'Card Advantage', 'Spot Removal', 'Board Wipe', 'Finisher / Win-Con', 'Enabler / Synergy Engine', 'Protection / Counterspell', 'Tutor', 'Utility', 'Land']
  * 'purpose': 1-2 concise sentences explaining its tactical role and synergy in this deck.
  * 'verdict': One of ['Core Staple', 'Strong Synergizer', 'Solid Role Player', 'Potential Cut']"""

        if len(unique_cards) <= 30:
            user_prompt = f"""Analyze this Magic: The Gathering Commander deck in full clinical detail.

{ctx["deck_header"]}
{core_requirements}

5. CARD-BY-CARD EFFECTIVENESS RATINGS & PURPOSE:
   - Rate EVERY unique card in the deck (including Commander and mainboard).
{ratings_rules}

CRITICAL INSTRUCTION: You must respond ONLY with a raw JSON object adhering strictly to this schema:
{{
  "deck_name": "{deck_name}",
  "commander": ["{commanders[0] if commanders else ''}"],
  "partner_or_companion": null,
  "color_identity": {json.dumps(cid_list)},
  "archetype": "string",
  "estimated_power_level": 7.5,
  "power_bracket": "Optimized (7-8)",
  "overall_summary": "string",
  "mana_base_analysis": "string",
  "key_synergies": [
    {{"name": "string", "cards": ["string"], "description": "string"}}
  ],
  "win_conditions": [
    {{
      "title": "string",
      "type": "string",
      "description": "string",
      "key_cards": ["string"],
      "difficulty_or_speed": "string"
    }}
  ],
  "card_ratings": [
    {{
      "card_name": "string",
      "quantity": 1,
      "rating": 9.0,
      "role": "string",
      "purpose": "1-2 concise sentences on tactical role and synergy.",
      "verdict": "Core Staple"
    }}
  ],
  "upgrades": [
    {{
      "card_in": "string",
      "card_out": "string",
      "category": "string",
      "rationale": "string",
      "estimated_impact": "High",
      "color_identity": ["G"]
    }}
  ],
  "cut_recommendations": [
    {{
      "card_name": "string",
      "reason": "string"
    }}
  ]
}}
"""
            parsed_json, model_used = self._call_gemini_json(
                system_instruction=ctx["system_instruction"],
                user_prompt=user_prompt,
                task_type="deck_analysis",
                max_output_tokens=32768,
                preferred_model=target_model,
                response_schema=FULL_DECK_SCHEMA,
            )
            return self._finalize_analysis(parsed_json, ctx, model_used)

        # Large deck path (>30 unique cards): parallel core analysis + chunked card ratings
        core_prompt = f"""Analyze this Magic: The Gathering Commander deck's overall strategy, win conditions, upgrades, and cuts.
Do NOT output per-card ratings in this response (those are evaluated in a separate pass).

{ctx["deck_header"]}
{core_requirements}

CRITICAL INSTRUCTION: Respond ONLY with a raw JSON object matching the required schema (without card_ratings)."""

        chunk_size = 35
        chunks = [unique_cards[i : i + chunk_size] for i in range(0, len(unique_cards), chunk_size)]

        def _make_ratings_prompt(chunk: list[dict]) -> str:
            target_lines = []
            for item in chunk:
                prefix = "[COMMANDER] " if item["is_commander"] else ""
                target_lines.append(f"- {prefix}{item['quantity']}x {item['name']}")
            targets_text = "\n".join(target_lines)
            return f"""Using the full decklist context below, rate ONLY the {len(chunk)} target cards listed in TARGET CARDS TO RATE.

{ctx["deck_header"]}
TARGET CARDS TO RATE (output one card_ratings entry per card listed here, and NO others):
{targets_text}

{ratings_rules}

Respond ONLY with a raw JSON object matching {{"card_ratings": [...]}}."""

        rating_model = get_model_for_task("card_ratings")
        t_start = time.monotonic()
        with ThreadPoolExecutor(max_workers=4) as pool:
            core_future = pool.submit(
                self._call_gemini_json,
                ctx["system_instruction"],
                core_prompt,
                "deck_analysis",
                32768,
                target_model,
                DECK_CORE_SCHEMA,
            )
            rating_futures = [
                pool.submit(
                    self._call_gemini_json,
                    ctx["system_instruction"],
                    _make_ratings_prompt(chunk),
                    "card_ratings",
                    16384,
                    rating_model,
                    CARD_RATINGS_SCHEMA,
                )
                for chunk in chunks
            ]

            parsed_json, model_used = core_future.result()

            merged_ratings: list[dict] = []
            seen_rated: set[str] = set()
            for idx, rf in enumerate(rating_futures):
                try:
                    chunk_json, _ = rf.result()
                    for item in chunk_json.get("card_ratings", []) or []:
                        if not isinstance(item, dict):
                            continue
                        cname = (item.get("card_name") or "").strip().lower()
                        if cname and cname in seen_rated:
                            continue
                        if cname:
                            seen_rated.add(cname)
                        merged_ratings.append(item)
                except Exception as chunk_err:
                    logger.warning(f"Gemini card ratings chunk {idx + 1}/{len(chunks)} failed: {chunk_err}")

        logger.info(
            f"Parallel deck analysis finished in {time.monotonic() - t_start:.2f}s "
            f"(1 core on {model_used} + {len(chunks)} rating chunks on {rating_model}, "
            f"{len(merged_ratings)}/{len(unique_cards)} cards rated)."
        )
        parsed_json["card_ratings"] = merged_ratings
        return self._finalize_analysis(parsed_json, ctx, model_used)

    def _call_gemini_json(
        self,
        system_instruction: str,
        user_prompt: str,
        task_type: str = "deck_analysis",
        max_output_tokens: int = 32768,
        preferred_model: str | None = None,
        response_schema: dict | None = None,
        read_timeout: int | None = None,
    ) -> tuple[dict, str]:
        """
        Submits prompt to Google Gemini in JSON response mode with schema enforcement,
        keep-alive HTTP reuse, and smart retries (never retrying on read timeout or MAX_TOKENS).
        Returns tuple of (parsed_json, target_model).
        """
        if not self.api_key:
            raise GeminiAnalysisError(
                "Gemini API Key is not configured. Please enter your Gemini API key in the settings modal or set GEMINI_API_KEY in .env."
            )

        target_model = get_model_for_task(task_type, preferred_model=preferred_model or self.model)
        attempt_ts = get_est_timestamp_str()
        url = f"{GEMINI_API_BASE}/{target_model}:generateContent?key={self.api_key}"
        logger.info(f"Submitting task '{task_type}' to Gemini ({target_model}) at {attempt_ts}...")

        base_gen_config: dict = {
            "maxOutputTokens": max_output_tokens,
            "responseMimeType": "application/json",
        }
        if response_schema:
            base_gen_config["responseJsonSchema"] = response_schema
        thinking_level = get_thinking_level_for_task(target_model, task_type)
        if thinking_level:
            base_gen_config["thinkingConfig"] = {"thinkingLevel": thinking_level}

        model_payload = {
            "contents": [
                {"role": "user", "parts": [{"text": user_prompt}]}
            ],
            "systemInstruction": {
                "parts": [{"text": system_instruction}]
            },
            "generationConfig": base_gen_config,
        }

        effective_read_timeout = read_timeout if read_timeout is not None else (90 if "flash-lite" not in target_model else 45)
        max_retries = 2
        last_err = ""
        last_status = 0
        pending_retry_after: float | None = None

        for attempt in range(max_retries + 1):
            if attempt > 0:
                if pending_retry_after is not None:
                    backoff_sec = pending_retry_after
                    pending_retry_after = None
                else:
                    backoff_sec = 1.0 * attempt + random.uniform(0.05, 0.25)
                logger.info(
                    f"Retrying Gemini call ({target_model}) attempt {attempt + 1}/{max_retries + 1} "
                    f"after {backoff_sec:.2f}s delay..."
                )
                time.sleep(backoff_sec)

            req_start = time.monotonic()
            finish_reason = None
            try:
                resp = _post_json(url, model_payload, timeout=(5, effective_read_timeout))
                elapsed_s = time.monotonic() - req_start

                if resp.status_code == 200:
                    data = resp.json()
                    candidates = data.get("candidates", [])
                    if not candidates:
                        last_err = "Gemini returned no response candidates."
                        last_status = 200
                        continue

                    candidate = candidates[0]
                    finish_reason = candidate.get("finishReason")
                    content_parts = candidate.get("content", {}).get("parts", [])
                    if not content_parts:
                        last_err = "Gemini response contained empty content."
                        last_status = 200
                        continue

                    raw_text = extract_text_from_parts(content_parts)
                    if not raw_text:
                        last_err = "Gemini response contained empty text."
                        last_status = 200
                        continue
                    try:
                        parsed_json = self._clean_and_parse_json(raw_text)
                    except GeminiAnalysisError as parse_err:
                        if finish_reason == "MAX_TOKENS":
                            raise GeminiAnalysisError(
                                f"Gemini output was truncated at MAX_TOKENS on model '{target_model}'. "
                                "Try reducing prompt size or retrying."
                            ) from parse_err
                        raise

                    usage = data.get("usageMetadata")
                    if isinstance(usage, dict):
                        logger.info(
                            f"Gemini '{task_type}' ({target_model}) completed in {elapsed_s:.2f}s "
                            f"[prompt={usage.get('promptTokenCount', '?')}, "
                            f"cached={usage.get('cachedContentTokenCount', 0)}, "
                            f"output={usage.get('candidatesTokenCount', '?')}, "
                            f"thoughts={usage.get('thoughtsTokenCount', 0)}]"
                        )
                    else:
                        logger.info(f"Gemini '{task_type}' ({target_model}) completed in {elapsed_s:.2f}s")
                    return parsed_json, target_model

                last_status = resp.status_code
                try:
                    err_json = resp.json()
                    last_err = err_json.get("error", {}).get("message", "")
                except Exception:
                    last_err = resp.text[:200]

                logger.warning(f"Model '{target_model}' request returned HTTP {resp.status_code}: {last_err}")
                if resp.status_code in (429, 500, 503) and attempt < max_retries:
                    headers_obj = getattr(resp, "headers", None)
                    retry_after_raw = headers_obj.get("Retry-After") if headers_obj is not None else None
                    if isinstance(retry_after_raw, (str, int, float)):
                        try:
                            ra_val = float(retry_after_raw)
                            if ra_val > 0:
                                pending_retry_after = min(10.0, max(0.5, ra_val)) + random.uniform(0.05, 0.3)
                        except (ValueError, TypeError):
                            pass
                    continue
                break

            except requests.Timeout as timeout_err:
                elapsed_s = time.monotonic() - req_start
                err_report = (
                    f"Gemini analysis timed out on model '{target_model}' after {elapsed_s:.1f}s "
                    f"(limit {effective_read_timeout}s): {timeout_err}"
                )
                logger.error(err_report)
                raise GeminiAnalysisError(err_report) from timeout_err
            except requests.RequestException as req_err:
                last_err = f"Network error: {str(req_err)}"
                last_status = 0
                if attempt < max_retries:
                    logger.warning(f"Model '{target_model}' network failure: {req_err}. Retrying...")
                    continue
            except GeminiAnalysisError as parse_err:
                if finish_reason == "MAX_TOKENS":
                    logger.error(str(parse_err))
                    raise
                last_err = f"Output parsing error: {str(parse_err)}"
                last_status = 200
                if attempt < max_retries:
                    continue
                break

        sc_str = f"HTTP {last_status}: " if last_status else ""
        err_report = f"Gemini analysis failed on model '{target_model}': {sc_str}{last_err}"
        logger.error(err_report)
        raise GeminiAnalysisError(err_report)

    @staticmethod
    def _build_decklist_prompt_text(
        cards: list[dict],
        commanders: list[str],
        scryfall_metadata: dict | None = None,
        include_oracle: bool = True,
    ) -> str:
        """Formats cards list into a detailed text inventory with type, mana, and trimmed oracle text."""
        card_lines = []
        for c in cards:
            c_name = c.get("name", "")
            qty = c.get("quantity", 1)
            section = c.get("section", "mainboard")
            meta = (scryfall_metadata or {}).get(c_name.lower(), {})
            type_line = meta.get("type_line") or c.get("type_line", "")
            mana_cost = meta.get("mana_cost") or c.get("mana_cost", "")

            extra_str = f" [{type_line}]" if type_line else ""
            if mana_cost:
                extra_str += f" ({mana_cost})"

            if include_oracle and "land" not in type_line.lower():
                raw_oracle = meta.get("oracle_text") or c.get("oracle_text", "")
                if raw_oracle:
                    clean_oracle = re.sub(r"\s+", " ", raw_oracle.strip())
                    if len(clean_oracle) > 180:
                        clean_oracle = clean_oracle[:180] + "..."
                    extra_str += f" | {clean_oracle}"

            prefix = "[COMMANDER] " if section == "commander" or c_name in commanders else ""
            card_lines.append(f"{prefix}{qty}x {c_name}{extra_str}")
        return "\n".join(card_lines)

    @staticmethod
    def _validate_cards_in_deck(obj: any, deck_card_names_norm: set[str], cmdrs_norm: set[str]) -> any:
        """Recursively walks parsed JSON to flag MTG card references with an in_deck boolean."""
        if isinstance(obj, dict):
            # If dict has a single card reference key
            for card_key in ("card_name", "card"):
                if card_key in obj and isinstance(obj[card_key], str):
                    cname = obj[card_key].strip().lower()
                    is_in = (
                        cname in deck_card_names_norm
                        or cname in cmdrs_norm
                        or any(cname == dn.split(" // ")[0].strip() for dn in deck_card_names_norm)
                    )
                    obj["in_deck"] = is_in
                    break

            # If dict has 'cards' list e.g. in combo
            if "cards" in obj and isinstance(obj["cards"], list):
                obj["cards_detail"] = []
                for c in obj["cards"]:
                    if isinstance(c, str):
                        cn = c.strip().lower()
                        is_in = (
                            cn in deck_card_names_norm
                            or cn in cmdrs_norm
                            or any(cn == dn.split(" // ")[0].strip() for dn in deck_card_names_norm)
                        )
                        obj["cards_detail"].append({"name": c, "in_deck": is_in})

            # If dict has 'hand' list in example_keeps
            if "hand" in obj and isinstance(obj["hand"], list):
                obj["hand_detail"] = []
                for c in obj["hand"]:
                    if isinstance(c, str):
                        cn = c.strip().lower()
                        is_in = (
                            cn in deck_card_names_norm
                            or cn in cmdrs_norm
                            or any(cn == dn.split(" // ")[0].strip() for dn in deck_card_names_norm)
                        )
                        obj["hand_detail"].append({"name": c, "in_deck": is_in})

            # If dict has 'answers_in_deck' list
            if "answers_in_deck" in obj and isinstance(obj["answers_in_deck"], list):
                obj["answers_detail"] = []
                for c in obj["answers_in_deck"]:
                    if isinstance(c, str):
                        cn = c.strip().lower()
                        is_in = (
                            cn in deck_card_names_norm
                            or cn in cmdrs_norm
                            or any(cn == dn.split(" // ")[0].strip() for dn in deck_card_names_norm)
                        )
                        obj["answers_detail"].append({"name": c, "in_deck": is_in})

            for k, v in list(obj.items()):
                if k not in ("cards_detail", "hand_detail", "answers_detail"):
                    obj[k] = GeminiAnalyzer._validate_cards_in_deck(v, deck_card_names_norm, cmdrs_norm)
            return obj
        elif isinstance(obj, list):
            return [GeminiAnalyzer._validate_cards_in_deck(item, deck_card_names_norm, cmdrs_norm) for item in obj]
        return obj

    def generate_tactics_section(
        self,
        section: str,
        deck_data: dict,
        scryfall_metadata: dict | None = None,
        extra_context: str = "",
        preferred_model: str | None = None,
    ) -> dict:
        """
        Generates tactical advice for a specific section ('opening_hand', 'combos', 'game_plan',
        'threats', 'commander_usage') using Gemini AI grounded in the provided deck list.
        """
        if section not in TACTICS_SECTIONS:
            allowed = ", ".join(TACTICS_SECTIONS.keys())
            raise GeminiAnalysisError(f"Unknown tactics section '{section}'. Allowed: {allowed}")

        cards = deck_data.get("cards", [])
        if not cards:
            raise GeminiAnalysisError("Deck contains no cards to analyze for tactics.")

        deck_name = deck_data.get("deck_name", "Commander Deck")
        commanders = deck_data.get("commander", [])
        if isinstance(commanders, str):
            commanders = [c.strip() for c in commanders.split(",") if c.strip()]

        cid_list = deck_data.get("color_identity") or []
        if not cid_list and "stats" in deck_data and isinstance(deck_data["stats"], dict):
            cid_list = deck_data["stats"].get("color_identity", [])
        cid_str = ", ".join(cid_list) if cid_list else "Colorless"

        is_pauper = bool(
            deck_data.get("is_pauper")
            or deck_data.get("deck_format") == "pauper_commander"
        )

        decklist_text = self._build_decklist_prompt_text(
            cards=cards,
            commanders=commanders,
            scryfall_metadata=scryfall_metadata,
            include_oracle=True,
        )

        format_str = "Pauper Commander (PDH / Pauper EDH)" if is_pauper else "Regular Commander (EDH)"
        pauper_rules = (
            "CRITICAL FORMAT RULES: This is Pauper Commander. Commander is an Uncommon creature; "
            "the 99-card deck consists strictly of Common cards. Rhystic Study and Mystic Remora are banned. "
            if is_pauper else ""
        )

        system_instruction = (
            f"You are an elite Magic: The Gathering Commander gameplay coach, judge, and tactical tournament strategist. "
            f"You provide clinical, high-authority advice tailored strictly to the user's specific deck list and Commander. "
            f"{pauper_rules}"
            f"CRITICAL CONSTRAINT: You must ONLY reference cards that actually exist in this deck list, "
            f"except when explicitly discussing near-combos or opponent archetypes. "
            f"You must respond ONLY with raw valid JSON adhering strictly to the required schema."
        )

        section_prompts = {
            "opening_hand": f"""Provide an in-depth Opening Hand & Mulligan Guide for this Commander deck.

FORMAT: {format_str} | COMMANDER COLOR IDENTITY: [{cid_str}]
DECK: {deck_name}
COMMANDER: {', '.join(commanders) if commanders else 'Not specified'}

DECK LIST:
{decklist_text}

{f"ADDITIONAL CONTEXT: {extra_context}" if extra_context else ""}

TASK REQUIREMENTS:
1. 'summary': Clear 2-3 sentence overview of what this deck fundamentally needs in its opening hand.
2. 'keep_criteria': 3 to 5 actionable bullet points defining an ideal keepable 7-card hand.
3. 'priority_cards': 4 to 7 high-priority cards in this deck list that dramatically improve an opening hand, with 'card_name' and 'why'.
4. 'red_flags': 3 to 5 trap hands or warning signs that warrant an immediate mulligan.
5. 'ideal_land_count': The sweet-spot opening land count (e.g. '3-4 lands').
6. 'example_keeps': 2 to 3 sample 7-card hands using real cards from this deck list, with 'hand' (array of 7 card names), 'verdict' ('Keep' or 'Mulligan'), and tactical 'reason'.
7. 'mulligan_tips': 2 to 4 tips regarding aggressive vs. conservative mulligans and using the free Commander mulligan.

Respond ONLY with valid JSON:
{{
  "summary": "string",
  "keep_criteria": ["string"],
  "priority_cards": [{{"card_name": "string", "why": "string"}}],
  "red_flags": ["string"],
  "ideal_land_count": "3-4",
  "example_keeps": [{{"hand": ["string"], "verdict": "Keep", "reason": "string"}}],
  "mulligan_tips": ["string"]
}}""",

            "combos": f"""Identify all infinite combos, high-potency synergy loops, and near-combos for this Commander deck.

FORMAT: {format_str} | COMMANDER COLOR IDENTITY: [{cid_str}]
DECK: {deck_name}
COMMANDER: {', '.join(commanders) if commanders else 'Not specified'}

DECK LIST:
{decklist_text}

{f"KNOWN COMBO GROUNDING DATA: {extra_context}" if extra_context else ""}

TASK REQUIREMENTS:
1. 'summary': Overview of the deck's combo posture (primary win-con vs. incidental value vs. non-combo synergy).
2. 'combos': Every complete combo, infinite loop, or game-ending engine where ALL pieces are present in this deck list.
   For each combo, provide:
   - 'name': Descriptive name of the line
   - 'type': One of ['Infinite Combo', 'Game-Ending Synergy', 'Value Engine', 'Combat Lock']
   - 'cards': Exact card names in this deck needed to execute
   - 'steps': Step-by-step ordered list of instructions to execute the combo
   - 'result': Exact outcome (e.g. 'Infinite Mana', 'Infinite Damage', 'Infinite Card Draw')
   - 'tutors_or_redundancy': Tutors or backup pieces in this deck that locate or substitute for pieces
   - 'vulnerabilities': How opponents can disrupt or interact with this line
   (If this deck runs zero infinite loops, document its 2 to 4 highest-impact non-infinite synergistic loops and board combos).
3. 'near_combos': 2 to 4 recognized combos where this deck already runs 2+ pieces and is missing only 1 card.
   - 'name': Combo name
   - 'cards_in_deck': Array of card names currently in the deck
   - 'missing': The single missing card name
   - 'result': Outcome if completed

Respond ONLY with valid JSON:
{{
  "summary": "string",
  "combos": [
    {{
      "name": "string",
      "type": "string",
      "cards": ["string"],
      "steps": ["string"],
      "result": "string",
      "tutors_or_redundancy": ["string"],
      "vulnerabilities": "string"
    }}
  ],
  "near_combos": [
    {{
      "name": "string",
      "cards_in_deck": ["string"],
      "missing": "string",
      "result": "string"
    }}
  ]
}}""",

            "game_plan": f"""Construct a phased, turn-by-turn game plan for this Commander deck.

FORMAT: {format_str} | COMMANDER COLOR IDENTITY: [{cid_str}]
DECK: {deck_name}
COMMANDER: {', '.join(commanders) if commanders else 'Not specified'}

DECK LIST:
{decklist_text}

{f"ADDITIONAL CONTEXT: {extra_context}" if extra_context else ""}

TASK REQUIREMENTS:
1. 'summary': Executive strategic thesis and sequencing philosophy.
2. 'phases': Exactly 3 phase breakdowns:
   - 'Early Game (Turns 1-3)': ramp, fixing, early board state, avoiding overcommitment.
   - 'Mid Game (Turns 4-6)': deploying the commander, establishing engines, policing threats.
   - 'Late Game (Turns 7+)': closing the game, breaking parity, navigating board wipes.
   Each phase must include:
   - 'phase': Name of phase
   - 'goals': 2 to 4 actionable objectives
   - 'key_plays': 3 to 5 specific cards or sequences from this deck list to execute
   - 'avoid': 2 to 3 common tactical mistakes in this phase
3. 'pivot_signals': 2 to 4 specific board signals indicating when to shift gears (e.g. shift from defensive control to all-in alpha strike, or hold up interaction against an impending combo).

Respond ONLY with valid JSON:
{{
  "summary": "string",
  "phases": [
    {{"phase": "Early Game (Turns 1-3)", "goals": ["string"], "key_plays": ["string"], "avoid": ["string"]}},
    {{"phase": "Mid Game (Turns 4-6)", "goals": ["string"], "key_plays": ["string"], "avoid": ["string"]}},
    {{"phase": "Late Game (Turns 7+)", "goals": ["string"], "key_plays": ["string"], "avoid": ["string"]}}
  ],
  "pivot_signals": ["string"]
}}""",

            "threats": f"""Provide a defensive interaction, threat assessment, and wipe management guide for this Commander deck.

FORMAT: {format_str} | COMMANDER COLOR IDENTITY: [{cid_str}]
DECK: {deck_name}
COMMANDER: {', '.join(commanders) if commanders else 'Not specified'}

DECK LIST:
{decklist_text}

{f"ADDITIONAL CONTEXT: {extra_context}" if extra_context else ""}

TASK REQUIREMENTS:
1. 'summary': The deck's interaction posture (proactive vs. reactive vs. tap-out).
2. 'removal_priorities': 3 to 5 critical opposing threat categories to save interaction for, with 'threat', 'why', and 'answers_in_deck' (specific removal cards present in this deck list).
3. 'bad_matchups': 2 to 4 challenging opponent archetypes (e.g. Fast Spell Combo, Stax / Tax, Graveyard Reanimator, Go-Wide Tokens), with 'archetype', 'why' it poses a threat, and 'how_to_adapt'.
4. 'board_wipe_plan': Specific instructions on how this deck plays around, recovers from, or executes board wipes.
5. 'hold_up_tips': 2 to 4 practical guidelines on when to hold open mana for instant-speed interaction vs. spending mana on development.

Respond ONLY with valid JSON:
{{
  "summary": "string",
  "removal_priorities": [{{"threat": "string", "why": "string", "answers_in_deck": ["string"]}}],
  "bad_matchups": [{{"archetype": "string", "why": "string", "how_to_adapt": "string"}}],
  "board_wipe_plan": "string",
  "hold_up_tips": ["string"]
}}""",

            "commander_usage": f"""Provide optimal Commander usage, timing, and protection guidelines for this Commander deck.

FORMAT: {format_str} | COMMANDER COLOR IDENTITY: [{cid_str}]
DECK: {deck_name}
COMMANDER: {', '.join(commanders) if commanders else 'Not specified'}

DECK LIST:
{decklist_text}

{f"ADDITIONAL CONTEXT: {extra_context}" if extra_context else ""}

TASK REQUIREMENTS:
1. 'summary': The commander's strategic role (e.g. centerpiece combo engine, value engine, finisher, utility).
2. 'ideal_cast_turn': When to deploy the commander (e.g. 'Turn 3 with haste / Turn 4 with protection open').
3. 'cast_timing_tips': 3 to 5 golden rules on when and how to deploy the commander.
4. 'protection_options': 3 to 6 specific cards in this deck list that protect, recur, or shield the commander, with 'card_name' and 'how'.
5. 'recast_threshold': Clear guidance on commander tax management and when to stop recasting from the command zone.
6. 'when_not_to_cast': 2 to 4 scenarios where it is a mistake to cast the commander.

Respond ONLY with valid JSON:
{{
  "summary": "string",
  "ideal_cast_turn": "string",
  "cast_timing_tips": ["string"],
  "protection_options": [{{"card_name": "string", "how": "string"}}],
  "recast_threshold": "string",
  "when_not_to_cast": ["string"]
}}""",
        }

        user_prompt = section_prompts[section]

        parsed_json, model_used = self._call_gemini_json(
            system_instruction=system_instruction,
            user_prompt=user_prompt,
            task_type="deck_tactics",
            max_output_tokens=32768,
            preferred_model=preferred_model or self.model,
            response_schema=TACTICS_SCHEMAS.get(section),
        )

        # Build normalized card name lookup sets for hallucination checks
        deck_card_names_norm = {c.get("name", "").strip().lower() for c in cards if c.get("name")}
        cmdrs_norm = {c.strip().lower() for c in commanders if c.strip()}

        validated_json = self._validate_cards_in_deck(parsed_json, deck_card_names_norm, cmdrs_norm)
        validated_json["_section"] = section
        validated_json["_model_used"] = model_used

        return validated_json

    def _clean_and_parse_json(self, raw: str) -> dict:
        """Strips markdown code fences and cleans json before parsing."""
        clean = raw.strip()
        if clean.startswith("```"):
            clean = re.sub(r"^```(?:json)?\s*", "", clean, flags=re.IGNORECASE)
            clean = re.sub(r"\s*```$", "", clean)

        clean = clean.strip()
        try:
            return json.loads(clean)
        except json.JSONDecodeError as e:
            logger.warning(f"Initial JSON decode failed, attempting bracket slice extraction: {e}")
            start = clean.find("{")
            end = clean.rfind("}")
            if start != -1 and end != -1 and end > start:
                try:
                    return json.loads(clean[start : end + 1])
                except Exception:
                    pass
            raise GeminiAnalysisError(f"Could not parse Gemini JSON response: {str(e)}. Raw output: {raw[:300]}")
