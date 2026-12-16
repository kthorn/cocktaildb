"""Unit tests for name-search similarity ranking SQL and cursor logic.

These tests exercise the SQL builders, cursor encoding/decoding, and
Database._search_recipes_paginated wiring without requiring a running
PostgreSQL instance.
"""

import base64
import json
from unittest.mock import MagicMock

import pytest
from core.exceptions import ValidationException

from api.db.db_core import Database
from api.db.sql_queries import (
    NAME_SIMILARITY_EXPR,
    build_search_recipes_keyset_sql,
    build_search_recipes_paginated_sql,
)


def _bare_db() -> Database:
    """Create a Database instance without opening a PostgreSQL pool."""
    return Database.__new__(Database)


class TestSimilaritySqlBuilders:
    def test_paginated_sql_ranks_by_similarity_when_enabled(self):
        sql = build_search_recipes_paginated_sql(
            must_conditions=[],
            must_not_conditions=[],
            sort_by="name",
            sort_order="asc",
            inventory_filter=True,
            abv_filter=True,
            rank_by_similarity=True,
        )

        assert NAME_SIMILARITY_EXPR in sql
        assert "AS similarity_score" in sql
        assert (
            "similarity_score DESC,\n            r.name ASC,\n            r.id ASC"
            in sql
        )
        assert (
            "sr.similarity_score DESC,\n            sr.name ASC,\n            sr.id ASC,"
            in sql
        )

    def test_paginated_sql_omits_similarity_when_disabled_or_random(self):
        default_sql = build_search_recipes_paginated_sql(
            must_conditions=[],
            must_not_conditions=[],
            sort_by="name",
            sort_order="asc",
            rank_by_similarity=False,
        )
        assert "similarity(" not in default_sql
        assert "r.name ASC,\n            r.id ASC" in default_sql

        random_sql = build_search_recipes_paginated_sql(
            must_conditions=[],
            must_not_conditions=[],
            sort_by="random",
            sort_order="asc",
            rank_by_similarity=True,
        )
        assert "similarity(" not in random_sql
        assert "ORDER BY RANDOM()" in random_sql

    def test_keyset_sql_uses_similarity_and_name_id_tiebreakers(self):
        sql = build_search_recipes_keyset_sql(
            must_conditions=[],
            must_not_conditions=[],
            sort_by="name",
            sort_order="asc",
            inventory_filter=True,
            abv_filter=True,
            rank_by_similarity=True,
        )

        assert f"{NAME_SIMILARITY_EXPR} AS sort_value" in sql
        assert "%(cursor_sort)s::double precision" in sql
        assert "r.name > %(cursor_name)s" in sql
        assert "r.name = %(cursor_name)s AND r.id > %(cursor_id)s" in sql
        assert "sort_value DESC,\n            r.name ASC,\n            r.id ASC" in sql
        assert (
            "sr.sort_value DESC,\n            sr.name ASC,\n            sr.id ASC,"
            in sql
        )

    def test_keyset_sql_omits_similarity_when_disabled(self):
        sql = build_search_recipes_keyset_sql(
            must_conditions=[],
            must_not_conditions=[],
            sort_by="name",
            sort_order="asc",
            rank_by_similarity=False,
        )

        assert "similarity(" not in sql
        assert "cursor_name" not in sql
        assert "sort_value ASC,\n            r.id ASC" in sql


class TestSimilarityCursorCodec:
    def test_similarity_cursor_round_trips_score_name_and_id(self):
        db = _bare_db()
        score = 0.7142857313156128

        cursor = db._encode_search_cursor(
            "name",
            "asc",
            score,
            20,
            similarity=True,
            recipe_name="Dry Manhattan",
        )
        decoded = db._decode_search_cursor(cursor, "name", "asc", similarity=True)

        assert decoded == {
            "sort_value": score,
            "name": "Dry Manhattan",
            "id": 20,
        }

    def test_rejects_mismatched_similarity_and_plain_cursors(self):
        db = _bare_db()
        plain_cursor = db._encode_search_cursor("name", "asc", "Manhattan", 1)
        sim_cursor = db._encode_search_cursor(
            "name",
            "asc",
            2.0,
            1,
            similarity=True,
            recipe_name="Manhattan",
        )

        with pytest.raises(ValidationException, match="sort parameters"):
            db._decode_search_cursor(plain_cursor, "name", "asc", similarity=True)

        with pytest.raises(ValidationException, match="sort parameters"):
            db._decode_search_cursor(sim_cursor, "name", "asc", similarity=False)

    @pytest.mark.parametrize(
        "payload",
        [
            {
                "sort_by": "name",
                "sort_order": "asc",
                "similarity": True,
                "sort_value": "not-a-float",
                "name": "Manhattan",
                "id": 1,
            },
            {
                "sort_by": "name",
                "sort_order": "asc",
                "similarity": True,
                "sort_value": True,
                "name": "Manhattan",
                "id": 1,
            },
            {
                "sort_by": "name",
                "sort_order": "asc",
                "similarity": True,
                "sort_value": float("nan"),
                "name": "Manhattan",
                "id": 1,
            },
            {
                "sort_by": "name",
                "sort_order": "asc",
                "similarity": True,
                "sort_value": 0.625,
                "id": 1,
            },
        ],
    )
    def test_rejects_malformed_similarity_cursor_payload(self, payload):
        db = _bare_db()
        encoded = base64.urlsafe_b64encode(
            json.dumps(payload, allow_nan=True).encode("utf-8")
        ).decode("ascii")

        with pytest.raises(ValidationException):
            db._decode_search_cursor(encoded, "name", "asc", similarity=True)


class TestSearchRecipesPaginatedSimilarityWiring:
    def _mock_row(self, recipe_id: int, name: str, sort_value: float) -> dict:
        return {
            "id": recipe_id,
            "name": name,
            "instructions": "Stir",
            "description": None,
            "image_url": None,
            "source": None,
            "source_url": None,
            "avg_rating": 0,
            "rating_count": 0,
            "user_rating": None,
            "created_by": None,
            "public_tags_data": None,
            "private_tags_data": None,
            "sort_value": sort_value,
            "recipe_ingredient_id": None,
        }

    def test_name_query_enables_similarity_and_encodes_similarity_cursor(self):
        db = _bare_db()
        captured = {}

        def fake_execute(sql, params):
            captured["sql"] = sql
            captured["params"] = params
            return [
                self._mock_row(10, "Manhattan", 2.0),
                self._mock_row(20, "Black Manhattan", 0.625),
            ]

        db.execute_query = fake_execute
        db._add_recipe_abv = MagicMock()

        page1 = db.search_recipes_paginated(
            {"q": "  Manhattan  "},
            limit=1,
            offset=0,
            sort_by="name",
            sort_order="asc",
            return_pagination=True,
        )

        assert "similarity(" in captured["sql"]
        assert captured["params"]["search_query"] == "Manhattan"
        assert captured["params"]["search_query_with_wildcards"] == "%Manhattan%"
        assert page1["has_next"] is True
        assert [r["name"] for r in page1["recipes"]] == ["Manhattan"]

        # Pass the returned cursor back for page 2
        db.search_recipes_paginated(
            {"q": "Manhattan"},
            limit=1,
            offset=0,
            sort_by="name",
            sort_order="asc",
            cursor=page1["next_cursor"],
            return_pagination=True,
        )
        assert captured["params"]["cursor_sort"] == 2.0
        assert captured["params"]["cursor_name"] == "Manhattan"
        assert captured["params"]["cursor_id"] == 10

    @pytest.mark.parametrize(
        ("search_params", "sort_by", "sort_order"),
        [
            ({}, "name", "asc"),
            ({"q": "   "}, "name", "asc"),
            ({"q": "Manhattan"}, "name", "desc"),
            ({"q": "Manhattan"}, "avg_rating", "desc"),
            ({"q": "Manhattan"}, "created_at", "desc"),
            ({"q": "Manhattan"}, "random", "asc"),
        ],
    )
    def test_non_default_sorts_or_empty_query_do_not_rank_by_similarity(
        self, search_params, sort_by, sort_order
    ):
        db = _bare_db()
        captured = {}

        def fake_execute(sql, params):
            captured["sql"] = sql
            return []

        db.execute_query = fake_execute
        db._add_recipe_abv = MagicMock()

        db.search_recipes_paginated(
            search_params,
            limit=10,
            offset=0,
            sort_by=sort_by,
            sort_order=sort_order,
            return_pagination=True,
        )

        assert "similarity(" not in captured["sql"]

    def test_offset_and_non_paginated_calls_also_rank_by_similarity(self):
        db = _bare_db()
        captured = []

        def fake_execute(sql, params):
            captured.append(sql)
            return []

        db.execute_query = fake_execute
        db._add_recipe_abv = MagicMock()

        # Offset pagination (e.g. page=2 without cursor)
        db.search_recipes_paginated(
            {"q": "Manhattan"},
            limit=10,
            offset=10,
            sort_by="name",
            sort_order="asc",
            return_pagination=True,
        )
        # Non-paginated (e.g. /recipe/by-name)
        db.search_recipes_paginated(
            {"q": "Manhattan"},
            limit=1,
            offset=0,
            return_pagination=False,
        )

        assert len(captured) == 2
        assert all("similarity(" in sql for sql in captured)
        assert all("similarity_score DESC" in sql for sql in captured)
