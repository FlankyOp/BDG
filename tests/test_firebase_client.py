import unittest
from unittest import mock

import firebase_client


class FakeDoc:
    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return self._data


class FakeQuery:
    def __init__(self, client):
        self.client = client

    def where(self, field, op, value):
        self.client.calls.append(("where", field, op, value))
        return self

    def order_by(self, field, direction=None):
        self.client.calls.append(("order_by", field, direction))
        return self

    def limit(self, n):
        self.client.calls.append(("limit", n))
        return self

    def get(self):
        rows = [
            {"number": 7, "period": "105", "game_code": "WinGo_1M"},
            {"number": 42, "period": "104", "game_code": "WinGo_1M"},
            {"number": 3, "period": "103", "game_code": "WinGo_1M"},
            {"number": "x", "period": "102", "game_code": "WinGo_1M"},
            # Legacy doc without ts: still counts (period ordering).
            {"number": 5, "period": "101", "game_code": "WinGo_1M"},
        ]
        return [FakeDoc(r) for r in rows]


class FakeSnapshot:
    exists = False

    def to_dict(self):
        return None


class FakeDocRef:
    def __init__(self, client, doc_id):
        self.client, self.doc_id = client, doc_id

    def get(self):
        return FakeSnapshot()

    def set(self, data, merge=False):
        self.client.writes.append((self.doc_id, data, merge))


class FakeCollection(FakeQuery):
    def document(self, doc_id):
        return FakeDocRef(self.client, doc_id)


class FakeClient:
    def __init__(self):
        self.calls, self.writes = [], []

    def collection(self, name):
        self.calls.append(("collection", name))
        return FakeCollection(self)


class TestFirestoreHelpers(unittest.TestCase):
    def test_doc_id_scoped_by_game(self):
        self.assertEqual(
            firebase_client.firestore_doc_id("123", "WinGo_1M"),
            "WinGo_1M_123")
        self.assertNotEqual(
            firebase_client.firestore_doc_id("123", "WinGo_1M"),
            firebase_client.firestore_doc_id("123", "WinGo_5M"))

    def test_history_latest_first_filtered_by_game(self):
        client = FakeClient()
        draws = firebase_client.fetch_firestore_history(
            limit=10, game_code="WinGo_1M", client=client)
        self.assertEqual(draws, [7, 3, 5])  # invalid rows dropped, order kept
        self.assertIn(("where", "game_code", "==", "WinGo_1M"), client.calls)
        order = [c for c in client.calls if c[0] == "order_by"][0]
        self.assertEqual(order[1], "period_num")
        self.assertIn("DESC", str(order[2]))

    def test_push_uses_scoped_id_and_game_code(self):
        client = FakeClient()
        ok = firebase_client.push_draw_to_firestore(
            "123", 7, "Green", "Big", game_code="WinGo_3M", client=client)
        self.assertTrue(ok)
        doc_id, data, merge = client.writes[0]
        self.assertEqual(doc_id, "WinGo_3M_123")
        self.assertEqual(data["game_code"], "WinGo_3M")
        self.assertFalse(merge)


class TestFirestoreDedupeAndValidation(unittest.TestCase):
    def test_dedupe_key_includes_game_and_normalised_period(self):
        docs = [
            FakeDoc({"number": 1, "period": "100",
                     "game_code": "WinGo_1M", "period_num": 100}),
            FakeDoc({"number": 2, "period": "100",
                     "game_code": "WinGo_5M", "period_num": 100}),
            # Legacy unscoped duplicate of period 100: scoped wins.
            FakeDoc({"number": 3, "period": "0100"}),
            FakeDoc({"number": 4, "period": "00",
                     "game_code": "WinGo_1M"}),
            # "0" and "00" are the same period; period_num doc wins.
            FakeDoc({"number": 5, "period": "0",
                     "game_code": "WinGo_1M", "period_num": 0}),
            # Period-less phantom docs are dropped, never kept.
            FakeDoc({"number": 6}),
            FakeDoc({"number": 7, "period": ""}),
            FakeDoc({"number": 8, "period": "   "}),
            FakeDoc({"number": 9, "period": None}),
        ]
        self.assertEqual(
            firebase_client._numbers_from_docs(docs, game_code=None),
            [1, 2, 5])
        self.assertEqual(
            firebase_client._numbers_from_docs(docs, game_code="WinGo_5M"),
            [2])
        self.assertEqual(
            firebase_client._numbers_from_docs(docs, game_code="WinGo_1M"),
            [1, 5])

    def test_push_rejects_invalid_periods_before_doc_id(self):
        bad_periods = [
            "12/3", "../123", "123/456", "1" * 19, "12 3", " 12 3 ",
            "+123", "-123", "12.0", "", "   ", None, True, 12.0, -5,
            "\u0661\u0662\u0663",  # Arabic-Indic digits
            "\uff11\uff12\uff13",  # fullwidth digits
        ]
        for period in bad_periods:
            client = FakeClient()
            self.assertFalse(
                firebase_client.push_draw_to_firestore(
                    period, 7, "Green", "Big",
                    game_code="WinGo_1M", client=client),
                repr(period))
            self.assertEqual(client.writes, [], repr(period))
            self.assertEqual(client.calls, [], repr(period))

    def test_push_strips_outer_whitespace_and_bounds_length(self):
        client = FakeClient()
        self.assertTrue(firebase_client.push_draw_to_firestore(
            " 00123 ", 7, "Green", "Big",
            game_code="WinGo_1M", client=client))
        doc_id, data, _merge = client.writes[0]
        self.assertEqual(doc_id, "WinGo_1M_00123")
        self.assertEqual(data["period"], "00123")
        self.assertEqual(data["period_num"], 123)
        client = FakeClient()
        self.assertTrue(firebase_client.push_draw_to_firestore(
            "1" * 18, 7, "Green", "Big",
            game_code="WinGo_1M", client=client))

    def test_doc_id_validates_and_strips(self):
        self.assertEqual(
            firebase_client.firestore_doc_id(" 123 ", " WinGo_1M "),
            "WinGo_1M_123")
        for period, game in [("12/3", "WinGo_1M"), ("1" * 19, "WinGo_1M"),
                             ("123", "WinGo/1M"), ("123", "Win Go")]:
            with self.assertRaises(ValueError):
                firebase_client.firestore_doc_id(period, game)
        client = FakeClient()
        self.assertFalse(firebase_client.push_draw_to_firestore(
            "123", 7, "Green", "Big", game_code="WinGo/1M",
            client=client))
        self.assertEqual(client.writes, [])


class _FakeRef:
    def __init__(self, store, name):
        self.store, self.name = store, name

    def child(self, name):
        return _FakeRef(self.store, name)

    def set(self, data):
        self.store[self.name] = data

    def push(self, data):
        self.store.setdefault("history_rows", []).append(data)

    def get(self):
        return {}

    def transaction(self, fn):
        self.store["summary"] = fn(self.store.get("current_summary"))


class TestHitMissSummaryUnscored(unittest.TestCase):
    def test_unscored_excluded_from_denominators(self):
        current = {"total_predictions": 10, "number_hit": 1,
                   "number_miss": 9, "color_hit": 1, "color_miss": 1,
                   "size_hit": 5, "size_miss": 5}
        summary = firebase_client._summarise_hit_miss(
            current, {"number": "HIT", "color": "UNSCORED",
                      "size": "MISS"}, evaluated_at="t")
        self.assertEqual(summary["total_predictions"], 11)
        self.assertEqual(summary["number_scored"], 11)
        self.assertEqual(summary["number_hit_rate"], round(200 / 11, 2))
        # Colour: 1/2 scored, not 1/11 total.
        self.assertEqual(summary["color_scored"], 2)
        self.assertEqual(summary["color_hit_rate"], 50.0)
        self.assertEqual(summary["size_scored"], 11)

    def test_all_unscored_field_rate_is_zero_not_division_error(self):
        summary = firebase_client._summarise_hit_miss(
            None, {"number": "UNSCORED", "color": "UNSCORED",
                   "size": "UNSCORED"})
        self.assertEqual(summary["total_predictions"], 1)
        for field in ("number", "color", "size"):
            self.assertEqual(summary[f"{field}_scored"], 0)
            self.assertEqual(summary[f"{field}_hit_rate"], 0.0)

    def test_push_hit_miss_status_uses_scored_denominators(self):
        store = {"current_summary": {
            "total_predictions": 4, "number_hit": 1, "number_miss": 3,
            "color_hit": 1, "color_miss": 0,
            "size_hit": 2, "size_miss": 2}}
        fake_db = mock.Mock()
        fake_db.reference.return_value = _FakeRef(store, "base")
        with mock.patch.object(firebase_client, "db", fake_db), \
                mock.patch.object(firebase_client, "init_firebase",
                                  return_value=True):
            firebase_client.push_hit_miss_status("WinGo_1M", {
                "status": {"number": "MISS", "color": "UNSCORED",
                           "size": "HIT"},
                "evaluated_at": "2026-01-01T00:00:00"})
        summary = store["summary"]
        self.assertEqual(summary["total_predictions"], 5)
        self.assertEqual(summary["color_scored"], 1)
        self.assertEqual(summary["color_hit_rate"], 100.0)
        self.assertEqual(summary["number_hit_rate"], 20.0)


if __name__ == "__main__":
    unittest.main()
