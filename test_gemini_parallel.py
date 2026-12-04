"""
Tests for Phase 1 Gemini optimizations:
- Parallel chunked card ratings for >30 unique cards
- Partial rating chunk failure tolerance & core failure propagation
- Response JSON schema (responseJsonSchema) enforcement
- Fail-fast on requests.Timeout and finishReason=MAX_TOKENS
"""

import json
import unittest
from unittest.mock import MagicMock, patch
import requests

from gemini_analyzer import (
    GeminiAnalyzer,
    GeminiAnalysisError,
    DECK_CORE_SCHEMA,
    CARD_RATINGS_SCHEMA,
    FULL_DECK_SCHEMA,
    TACTICS_SCHEMAS,
    extract_text_from_parts,
)


def _mock_gemini_http_response(payload_dict: dict, finish_reason: str = "STOP") -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = {
        "candidates": [
            {
                "finishReason": finish_reason,
                "content": {"parts": [{"text": json.dumps(payload_dict)}]},
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 500,
            "candidatesTokenCount": 250,
        },
    }
    return resp


class TestGeminiParallelAndSchemas(unittest.TestCase):
    """Verifies parallel deck analysis, schema inclusion, and fail-fast timeout/truncation handling."""

    @staticmethod
    def _make_deck(num_cards: int) -> dict:
        cards = [{"name": "Atraxa, Praetors' Voice", "quantity": 1, "section": "commander"}]
        for i in range(1, num_cards):
            cards.append({"name": f"Test Card {i}", "quantity": 1, "section": "mainboard"})
        return {
            "deck_name": "Large Test Deck",
            "commander": ["Atraxa, Praetors' Voice"],
            "color_identity": ["W", "U", "B", "G"],
            "cards": cards,
        }

    @patch("gemini_analyzer.requests.post")
    def test_large_deck_splits_into_parallel_core_and_rating_chunks(self, mock_post):
        """A 75-card deck (>30 unique) should trigger 1 core call + 3 rating chunk calls (ceil(75/35)=3)."""
        deck_data = self._make_deck(75)

        def fake_post(url, json=None, headers=None, timeout=None):
            gen_cfg = (json or {}).get("generationConfig", {})
            schema = gen_cfg.get("responseJsonSchema")
            user_text = (json or {}).get("contents", [{}])[0].get("parts", [{}])[0].get("text", "")

            if schema == DECK_CORE_SCHEMA:
                return _mock_gemini_http_response({
                    "deck_name": "Large Test Deck",
                    "commander": ["Atraxa, Praetors' Voice"],
                    "partner_or_companion": None,
                    "color_identity": ["W", "U", "B", "G"],
                    "archetype": "Superfriends",
                    "estimated_power_level": 8.0,
                    "power_bracket": "Optimized (7-8)",
                    "overall_summary": "Proliferate value engine.",
                    "mana_base_analysis": "Solid 4-color fetch/shock suite.",
                    "key_synergies": [{"name": "Proliferate", "cards": ["Atraxa, Praetors' Voice"], "description": "Stacks counters."}],
                    "win_conditions": [{"title": "Planeswalker Ultimates", "type": "Value", "description": "Ultimate walkers.", "key_cards": ["Atraxa, Praetors' Voice"], "difficulty_or_speed": "Medium"}],
                    "upgrades": [
                        {
                            "card_in": "Doubling Season",
                            "card_out": "Test Card 1",
                            "category": "Synergy",
                            "rationale": "Doubles loyalty counters.",
                            "estimated_impact": "High",
                            "color_identity": ["G"],
                        },
                        {
                            "card_in": "Lightning Bolt",
                            "card_out": "Test Card 2",
                            "category": "Interaction",
                            "rationale": "Off-color test.",
                            "estimated_impact": "Low",
                            "color_identity": ["R"],
                        },
                    ],
                    "cut_recommendations": [{"card_name": "Test Card 1", "reason": "Too slow."}],
                })

            self.assertEqual(schema, CARD_RATINGS_SCHEMA)
            # Extract target card names from TARGET CARDS TO RATE block
            rated = []
            in_targets = False
            for line in user_text.splitlines():
                if line.startswith("TARGET CARDS TO RATE"):
                    in_targets = True
                    continue
                if in_targets:
                    if not line.strip():
                        break
                    # Format: "- [COMMANDER] 1x Card Name" or "- 1x Card Name"
                    cleaned = line.lstrip("- ").replace("[COMMANDER] ", "")
                    _, cname = cleaned.split("x ", 1)
                    rated.append({
                        "card_name": cname,
                        "quantity": 1,
                        "rating": 7.5,
                        "role": "Utility",
                        "purpose": "Supports the proliferate strategy.",
                        "verdict": "Solid Role Player",
                    })
            return _mock_gemini_http_response({"card_ratings": rated})

        mock_post.side_effect = fake_post

        analyzer = GeminiAnalyzer(api_key="test_key", model="gemini-4-hydrogen")
        result = analyzer.analyze_deck(deck_data)

        self.assertEqual(mock_post.call_count, 4)  # 1 core + 3 chunks (35 + 35 + 5)
        self.assertEqual(len(result["card_ratings"]), 75)
        self.assertEqual(result["archetype"], "Superfriends")
        # Off-color Lightning Bolt (R) should still be filtered out against [W, U, B, G]
        self.assertEqual(len(result["upgrades"]), 1)
        self.assertEqual(result["upgrades"][0]["card_in"], "Doubling Season")
        self.assertEqual(result["_model_used"], "gemini-4-hydrogen")

        # Verify hybrid parallel routing: core uses gemini-4-hydrogen (medium thinking),
        # while the 3 rating chunks offload to gemini-3.5-flash-lite (minimal thinking).
        core_calls = []
        rating_calls = []
        for c in mock_post.call_args_list:
            c_url = c[0][0]
            c_cfg = c.kwargs["json"]["generationConfig"]
            if c_cfg.get("responseJsonSchema") == DECK_CORE_SCHEMA:
                core_calls.append((c_url, c_cfg))
            else:
                rating_calls.append((c_url, c_cfg))

        self.assertEqual(len(core_calls), 1)
        self.assertIn("gemini-4-hydrogen", core_calls[0][0])
        self.assertEqual(core_calls[0][1]["thinkingConfig"], {"thinkingLevel": "medium"})
        self.assertEqual(core_calls[0][1]["maxOutputTokens"], 32768)

        self.assertEqual(len(rating_calls), 3)
        for r_url, r_cfg in rating_calls:
            self.assertIn("gemini-3.5-flash-lite", r_url)
            self.assertEqual(r_cfg["thinkingConfig"], {"thinkingLevel": "minimal"})
            self.assertEqual(r_cfg["maxOutputTokens"], 16384)

    @patch("gemini_analyzer.requests.post")
    def test_partial_rating_chunk_failure_still_returns_core_and_surviving_ratings(self, mock_post):
        """If one rating chunk fails, core analysis and the other chunks still succeed."""
        deck_data = self._make_deck(40)  # 1 core + 2 chunks (35 + 5)

        def fake_post(url, json=None, headers=None, timeout=None):
            schema = (json or {}).get("generationConfig", {}).get("responseJsonSchema")
            if schema == DECK_CORE_SCHEMA:
                return _mock_gemini_http_response({
                    "deck_name": "Large Test Deck",
                    "commander": ["Atraxa, Praetors' Voice"],
                    "color_identity": ["W", "U", "B", "G"],
                    "archetype": "Control",
                    "estimated_power_level": 7.0,
                    "power_bracket": "Focused (5-6)",
                    "overall_summary": "Steady control.",
                    "mana_base_analysis": "Fine.",
                    "key_synergies": [],
                    "win_conditions": [],
                    "upgrades": [],
                    "cut_recommendations": [],
                })
            user_text = (json or {}).get("contents", [{}])[0].get("parts", [{}])[0].get("text", "")
            if "Test Card 39" in user_text.split("TARGET CARDS TO RATE (", 1)[1]:
                raise requests.Timeout("Chunk 2 timed out")
            return _mock_gemini_http_response({
                "card_ratings": [
                    {
                        "card_name": "Atraxa, Praetors' Voice",
                        "quantity": 1,
                        "rating": 9.5,
                        "role": "Commander",
                        "purpose": "Core engine.",
                        "verdict": "Core Staple",
                    }
                ]
            })

        mock_post.side_effect = fake_post

        analyzer = GeminiAnalyzer(api_key="test_key", model="gemini-4-hydrogen")
        result = analyzer.analyze_deck(deck_data)
        self.assertEqual(result["archetype"], "Control")
        self.assertEqual(len(result["card_ratings"]), 1)

    @patch("gemini_analyzer.requests.post")
    def test_core_failure_raises_gemini_analysis_error(self, mock_post):
        """If the core call fails in parallel mode, GeminiAnalysisError is raised."""
        deck_data = self._make_deck(40)

        def fake_post(url, json=None, headers=None, timeout=None):
            schema = (json or {}).get("generationConfig", {}).get("responseJsonSchema")
            if schema == DECK_CORE_SCHEMA:
                bad = MagicMock()
                bad.status_code = 400
                bad.headers = {}
                bad.json.return_value = {"error": {"message": "Invalid request"}}
                return bad
            return _mock_gemini_http_response({"card_ratings": []})

        mock_post.side_effect = fake_post

        analyzer = GeminiAnalyzer(api_key="test_key")
        with self.assertRaises(GeminiAnalysisError) as ctx:
            analyzer.analyze_deck(deck_data)
        self.assertIn("Invalid request", str(ctx.exception))

    @patch("gemini_analyzer.requests.post")
    def test_no_retry_on_timeout(self, mock_post):
        """Read timeouts must fail immediately without retrying the full prompt."""
        mock_post.side_effect = requests.Timeout("Read timed out")

        analyzer = GeminiAnalyzer(api_key="test_key", model="gemini-4-hydrogen")
        with self.assertRaises(GeminiAnalysisError) as ctx:
            analyzer.analyze_deck(self._make_deck(2))

        self.assertEqual(mock_post.call_count, 1)
        self.assertIn("timed out", str(ctx.exception).lower())

    @patch("gemini_analyzer.requests.post")
    def test_no_retry_on_max_tokens_truncation(self, mock_post):
        """Truncated JSON with finishReason=MAX_TOKENS must fail fast instead of retrying."""
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {}
        resp.json.return_value = {
            "candidates": [
                {
                    "finishReason": "MAX_TOKENS",
                    "content": {"parts": [{"text": '{"deck_name": "Truncated"'}]},
                }
            ]
        }
        mock_post.return_value = resp

        analyzer = GeminiAnalyzer(api_key="test_key", model="gemini-4-hydrogen")
        with self.assertRaises(GeminiAnalysisError) as ctx:
            analyzer.analyze_deck(self._make_deck(2))

        self.assertEqual(mock_post.call_count, 1)
        self.assertIn("MAX_TOKENS", str(ctx.exception))

    @patch("gemini_analyzer.requests.post")
    def test_small_deck_and_tactics_include_response_json_schema(self, mock_post):
        """Small decks (<=30) send FULL_DECK_SCHEMA and tactics sections send TACTICS_SCHEMAS."""
        mock_post.return_value = _mock_gemini_http_response({
            "deck_name": "Small Deck",
            "commander": ["Atraxa, Praetors' Voice"],
            "color_identity": ["W", "U", "B", "G"],
            "archetype": "Control",
            "estimated_power_level": 7.0,
            "power_bracket": "Focused (5-6)",
            "overall_summary": "Summary",
            "mana_base_analysis": "Good",
            "key_synergies": [],
            "win_conditions": [],
            "card_ratings": [],
            "upgrades": [],
            "cut_recommendations": [],
        })

        analyzer = GeminiAnalyzer(api_key="test_key", model="gemini-4-hydrogen")
        analyzer.analyze_deck(self._make_deck(5))
        sent_cfg = mock_post.call_args.kwargs["json"]["generationConfig"]
        self.assertEqual(sent_cfg["responseJsonSchema"], FULL_DECK_SCHEMA)

        mock_post.return_value = _mock_gemini_http_response({
            "summary": "Keep 3 lands.",
            "keep_criteria": ["3 lands"],
            "priority_cards": [],
            "red_flags": [],
            "ideal_land_count": "3",
            "example_keeps": [],
            "mulligan_tips": [],
        })
        analyzer.generate_tactics_section("opening_hand", self._make_deck(5))
        tactics_cfg = mock_post.call_args.kwargs["json"]["generationConfig"]
        self.assertEqual(tactics_cfg["responseJsonSchema"], TACTICS_SCHEMAS["opening_hand"])
        self.assertEqual(tactics_cfg["thinkingConfig"], {"thinkingLevel": "medium"})

    @patch("gemini_analyzer.requests.post")
    def test_extract_text_from_parts_skips_thought_parts(self, mock_post):
        """Thought parts emitted before the JSON answer must be skipped cleanly."""
        parts = [
            {"thought": True, "text": "Internal reasoning {not valid json"},
            {"text": '{"deck_name": "Thought Skip", "commander": ["Sol"], "color_identity": [], '
                     '"archetype": "Aggro", "estimated_power_level": 6.0, "power_bracket": "Focused (5-6)", '
                     '"overall_summary": "Fast", "mana_base_analysis": "Clean", "key_synergies": [], '
                     '"win_conditions": [], "card_ratings": [], "upgrades": [], "cut_recommendations": []}'},
        ]
        self.assertTrue(extract_text_from_parts(parts).startswith('{"deck_name": "Thought Skip"'))

        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {}
        resp.json.return_value = {
            "candidates": [{"finishReason": "STOP", "content": {"parts": parts}}],
            "usageMetadata": {"promptTokenCount": 5000, "cachedContentTokenCount": 4096, "candidatesTokenCount": 120, "thoughtsTokenCount": 45},
        }
        mock_post.return_value = resp

        analyzer = GeminiAnalyzer(api_key="test_key", model="gemini-4-hydrogen")
        res = analyzer.analyze_deck(self._make_deck(2))
        self.assertEqual(res["deck_name"], "Thought Skip")
        self.assertEqual(res["_model_used"], "gemini-4-hydrogen")


if __name__ == "__main__":
    unittest.main()
