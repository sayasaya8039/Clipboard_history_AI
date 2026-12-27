import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from csv_transfer import export_snippets_csv, import_snippets_csv
from database import (
    create_snippet,
    delete_snippet,
    init_database,
    list_snippets,
    move_snippet,
    toggle_snippet_favorite,
    update_snippet,
)


class SnippetOrderTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db_path = Path(directory.name) / "snippets.db"
        db_patch = patch("database.DATABASE_PATH", self.db_path)
        db_patch.start()
        self.addCleanup(db_patch.stop)

    def ids(self) -> list[int]:
        return [row["id"] for row in list_snippets()]

    def test_manual_add_favorite_and_edit_move_only_to_group_head(self) -> None:
        init_database()
        regular = create_snippet("R", "regular", created_at="2026-12-31")
        old_favorite = create_snippet("F", "favorite", favorite=True)
        new_favorite = create_snippet("New", "new favorite", favorite=True, created_at="2020-01-01")
        new_regular = create_snippet("Next", "next regular", created_at="2020-01-01")
        self.assertEqual(self.ids(), [new_favorite, old_favorite, new_regular, regular])

        self.assertTrue(toggle_snippet_favorite(regular))
        self.assertEqual(self.ids(), [regular, new_favorite, old_favorite, new_regular])
        self.assertTrue(update_snippet(new_favorite, "Renamed", "changed", favorite=True))
        self.assertEqual(self.ids(), [regular, new_favorite, old_favorite, new_regular])
        self.assertTrue(update_snippet(old_favorite, "F", "favorite", favorite=False))
        self.assertEqual(self.ids(), [regular, new_favorite, old_favorite, new_regular])
        self.assertTrue(toggle_snippet_favorite(regular))
        self.assertEqual(self.ids(), [new_favorite, regular, old_favorite, new_regular])

    def test_moves_after_deletion_and_rejects_group_boundaries(self) -> None:
        init_database()
        bottom = create_snippet("C", "3")
        removed = create_snippet("removed", "4")
        middle = create_snippet("B", "2")
        top = create_snippet("A", "1")
        favorite = create_snippet("F", "5", favorite=True)
        self.assertTrue(delete_snippet(removed))
        self.assertFalse(move_snippet(top, direction=-1))
        self.assertFalse(move_snippet(bottom, direction=1))
        self.assertFalse(move_snippet(top, target_id=favorite))
        self.assertFalse(move_snippet(top, target_id=top))
        self.assertFalse(move_snippet(top, target_id=removed))
        self.assertTrue(move_snippet(middle, direction=1))
        self.assertEqual(self.ids(), [favorite, top, bottom, middle])
        self.assertTrue(move_snippet(top, target_id=middle, after=True))
        self.assertEqual(self.ids(), [favorite, bottom, middle, top])
        self.assertTrue(move_snippet(top, target_id=bottom))
        self.assertEqual(self.ids(), [favorite, top, bottom, middle])
        self.assertTrue(move_snippet(middle, direction=-1))
        self.assertEqual(self.ids(), [favorite, top, middle, bottom])

    def test_legacy_database_is_migrated_once_in_each_group(self) -> None:
        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""CREATE TABLE snippets (
                id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, content TEXT NOT NULL,
                description TEXT, tags TEXT NOT NULL DEFAULT '', favorite BOOLEAN, created_at DATETIME
            )""")
            conn.executemany(
                "INSERT INTO snippets (name, content, tags, favorite, created_at) VALUES (?, ?, ?, ?, ?)",
                [
                    ("old", "body", "tag", 0, "2025/12/31 00:00"),
                    ("new", "body", "", 0, "2026-03-01T10:00:00"),
                    ("tie", "body", "", None, "2026/3/1 10:00"),
                    ("favorite older", "body", "", 1, "2025-01-01 00:00:00"),
                    ("favorite newer", "body", "", 1, "2025-11-01 00:00:00"),
                    ("invalid date", "body", "", 0, "unknown"),
                ],
            )
        init_database()
        self.assertEqual(self.ids(), [5, 4, 3, 2, 1, 6])
        before = list_snippets()
        self.assertTrue(move_snippet(1, target_id=3))
        init_database()
        self.assertEqual(self.ids(), [5, 4, 1, 3, 2, 6])
        after_by_id = {row["id"]: row for row in list_snippets()}
        for row in before:
            self.assertEqual(
                {key: value for key, value in row.items() if key != "sort_order"},
                {key: value for key, value in after_by_id[row["id"]].items() if key != "sort_order"},
            )


    def test_csv_preserves_group_order_and_duplicate_positions(self) -> None:
        init_database()
        create_snippet("existing-favorite", "1", favorite=True)
        create_snippet("existing", "2")
        create_snippet("move", "3")
        headers = "name,content,description,tags,favorite,created_at"
        source = self.db_path.with_name("sorted.csv")
        source.write_text(
            headers + "\n"
            "通常1,4,,,0,2020-01-01\n"
            "星1,5,,,1,2020-01-01\n"
            "move,3,changed,,1,2021-01-01\n"
            "existing,2,edited,,0,2030-01-01\n"
            "通常2,6,,,0,2030-01-01\n"
            "星1,5,updated,,1,2030-01-01\n"
            "星2,7,,,1,2030-01-01\n",
            encoding="shift_jis",
        )
        result = import_snippets_csv(source, encoding="shift_jis")
        self.assertEqual((result.added_count, result.updated_count, result.cleared_count), (4, 3, 0))
        expected = ["existing-favorite", "星1", "move", "星2", "existing", "通常1", "通常2"]
        self.assertEqual([row["name"] for row in list_snippets()], expected)
        self.assertEqual(next(row["description"] for row in list_snippets() if row["name"] == "星1"), "updated")

        exported = self.db_path.with_name("exported.csv")
        self.assertEqual(export_snippets_csv(exported), len(expected))
        lines = exported.read_text(encoding="utf-8").splitlines()
        self.assertEqual(lines[0], headers)
        self.assertEqual([line.split(",")[0] for line in lines[1:]], expected)
        result = import_snippets_csv(exported, clear_existing=True)
        self.assertEqual((result.added_count, result.cleared_count), (7, 7))
        self.assertEqual([row["name"] for row in list_snippets()], expected)

        result = import_snippets_csv(source, encoding="shift_jis", clear_existing=True)
        self.assertEqual((result.added_count, result.updated_count, result.cleared_count), (6, 1, 7))
        self.assertEqual([row["name"] for row in list_snippets()], ["星1", "move", "星2", "通常1", "existing", "通常2"])

    def test_clear_csv_import_rolls_back_on_file_or_database_failure(self) -> None:
        init_database()
        old = create_snippet("Old", "body")
        create_snippet("New", "other")
        create_snippet("Favorite", "third", favorite=True)
        self.assertTrue(move_snippet(old, direction=-1))
        expected = list_snippets()
        source = self.db_path.with_name("input.csv")
        with self.assertRaises(FileNotFoundError):
            import_snippets_csv(source, clear_existing=True)
        self.assertEqual(list_snippets(), expected)
        source.write_text("invalid,header\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            import_snippets_csv(source, clear_existing=True)
        self.assertEqual(list_snippets(), expected)

        headers = b"name,content,description,tags,favorite,created_at\n"
        good_row = b"valid,body,,,0,2026-01-01\n"
        source.write_bytes(headers + good_row * 500 + b"\xff")
        with self.assertRaises(UnicodeDecodeError):
            import_snippets_csv(source, clear_existing=True)
        self.assertEqual(list_snippets(), expected)
        source.write_bytes(headers + good_row + b'"unterminated')
        with self.assertRaisesRegex(ValueError, "形式が正しくありません"):
            import_snippets_csv(source, clear_existing=True)
        self.assertEqual(list_snippets(), expected)

        with closing(sqlite3.connect(self.db_path)) as conn, conn:
            conn.execute("""CREATE TRIGGER forbid_insert BEFORE INSERT ON snippets
                            WHEN NEW.name = 'fail' BEGIN SELECT RAISE(ABORT, 'test failure'); END""")
        source.write_bytes(headers + good_row + b"fail,body,,,0,2026-01-01\n")
        with self.assertRaisesRegex(ValueError, "取り込み前の状態に戻しました"):
            import_snippets_csv(source, clear_existing=True)
        self.assertEqual(list_snippets(), expected)
