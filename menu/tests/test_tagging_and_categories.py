from types import SimpleNamespace

import pytest

from menu.models.categories import build_clean_slug
from menu.services.tagging import (
    _normalize,
    _similarity_score,
    suggest_tags_for_category,
)


class TestBuildCleanSlug:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            ("Fast Food", "fast-food"),
            ("  Jollof   Rice  ", "jollof-rice"),
            ("Gluten-Free", "gluten-free"),
            ("Fast_Food & Drinks!", "fastfood-drinks"),
            ("Café & Bar", "cafe-bar"),
            ("UPPER CASE 123", "upper-case-123"),
            ("foo---bar   baz", "foo-bar-baz"),
            ("!!!@@@###", ""),
            ("", ""),
        ],
    )
    def test_slug_rules(self, raw, expected):
        result = build_clean_slug(raw)
        assert result == expected
        assert result == result.lower()
        assert "_" not in result
        assert " " not in result

    def test_slug_respects_max_length(self):
        long_name = "a" * 30 + " " + "b" * 30
        result = build_clean_slug(long_name, max_length=50)
        assert len(result) <= 50
        assert not result.endswith("-")


class TestTaggingSimilarityAndSuggestions:
    def test_exact_and_whole_word_matches(self):
        assert _similarity_score("Burgers", "burgers") == 1.0
        assert _similarity_score("Grilled Chicken", "Chicken") == 0.9
        assert _similarity_score("Classic Burgers", "Burgers") == 0.9

    def test_no_false_positive_substrings(self):
        # "Ice" should not get a 0.9 substring match against "Jollof Rice"
        assert _similarity_score("Jollof Rice", "Ice") < 0.5
        # "Tea" should not get a 0.9 substring match against "Steak"
        assert _similarity_score("Steak", "Tea") < 0.9

    def test_exclude_ids_applied_before_limit(self):
        tags = [
            SimpleNamespace(id=1, name="Chicken"),
            SimpleNamespace(id=2, name="Grilled Chicken"),
            SimpleNamespace(id=3, name="Fried Chicken"),
        ]
        suggestions = suggest_tags_for_category(
            "Grilled Chicken",
            tags,
            threshold=0.5,
            limit=1,
            exclude_ids={2},
        )
        assert len(suggestions) == 1
        assert suggestions[0].tag_id != 2

    def test_normalize_collapses_whitespace_and_punctuation(self):
        assert _normalize("  Suya &   Grill!! ") == "suya grill"
