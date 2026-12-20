#!/usr/bin/env python3
"""Unit tests for wowtransfer: the dump checker, SRP6 and SQL quoting.

The full export/import needs a running realm (pdump is a console command); this
covers the parts that decide what an uploaded file may do to a database.

    python3 tests/transfer_test.py
"""

from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import wowtransfer as wt  # noqa: E402

GOOD = """IMPORTANT NOTE: This sql queries not created for apply directly, use '.pdump load' command in console or client chat instead.
IMPORTANT NOTE: NOT APPLY ITS DIRECTLY to character DB or you will DAMAGE and CORRUPT character DB

UPDATE character_db_version SET required_z2819_01_characters_item_instance_text_id_fix = 1 WHERE FALSE;

INSERT INTO `characters` VALUES ('1803', '205', 'Kritik', '1', '2', 'it''s; fine', 'a\\'b;c');
INSERT INTO `character_inventory` VALUES ('1803', '0', '0', '4242', '6948');
INSERT INTO `item_instance` VALUES ('4242', '1803', '6948 1 0 ');
"""


class DumpCheck(unittest.TestCase):
    def test_real_shape_passes(self):
        self.assertIsNone(wt.check_dump(GOOD))

    def test_semicolon_inside_quotes_is_fine(self):
        self.assertIsNone(wt.check_dump(GOOD.replace("'1', '2'", "'1;2', 'x; DROP TABLE y'")))

    def test_second_statement_refused(self):
        bad = GOOD.replace("'6948');", "'6948'); DELETE FROM characters;")
        self.assertIn("more than one statement", wt.check_dump(bad) or "")

    def test_guard_line_must_be_exact(self):
        bad = GOOD.replace("WHERE FALSE;", "WHERE FALSE; DROP TABLE characters;")
        self.assertIn("UPDATE", wt.check_dump(bad))
        self.assertIsNotNone(wt.check_dump(GOOD + "UPDATE characters SET money = 99;\n"))

    def test_foreign_tables_refused(self):
        for table in ("account", "realmlist", "guild", "character_social"):
            self.assertIn("not a character table",
                          wt.check_dump(GOOD + f"INSERT INTO `{table}` VALUES ('1');\n"))

    def test_other_statements_refused(self):
        for stmt in ("DROP TABLE characters;", "DELETE FROM characters;", "SELECT 1;",
                     "-- comment", "/* x */ INSERT INTO `characters` VALUES ('1');"):
            self.assertIsNotNone(wt.check_dump(GOOD + stmt + "\n"), stmt)

    def test_unterminated_quote_refused(self):
        self.assertIsNotNone(wt.check_dump(GOOD + "INSERT INTO `mail` VALUES ('1);\n"))

    def test_needs_a_character(self):
        self.assertEqual(wt.check_dump("INSERT INTO `mail` VALUES ('1');\n"), "no character in the dump")


class Srp6(unittest.TestCase):
    def test_known_answer(self):
        # Fixed by hand from the core's formula so a refactor can't drift.
        s, v = wt.srp6_make("test", "pass")
        salt = int(s, 16)
        h = hashlib.sha1(b"TEST:PASS").digest()
        x = int.from_bytes(hashlib.sha1(salt.to_bytes(32, "little") + h).digest(), "little")
        self.assertEqual(int(v, 16), pow(7, x, wt._N))
        self.assertEqual(len(s), 64)              # top bit set: always 32 bytes
        self.assertTrue(int(s, 16) & 1)           # odd, like BN_rand(.., 1)

    def test_fresh_salt_each_time(self):
        self.assertNotEqual(wt.srp6_make("a", "b"), wt.srp6_make("a", "b"))


CMANGOS = {"account": ["id", "username", "s", "v", "gmlevel"],
           "characters": ["guid", "account", "name", "at_login"],
           "character_db_version": ["required_z2800_01_characters"]}
ACORE = {"account": ["id", "username", "salt", "verifier"],
         "characters": ["guid", "account", "name", "at_login"]}


def schema_query(tables):
    """A fake query(): information_schema answers from `tables`, else nothing."""
    def query(sql):
        if "information_schema.columns" in sql:
            for name, cols in tables.items():
                if f"table_name = '{name}'" in sql:
                    return {"columns": ["c"], "rows": [[c] for c in cols]}
        return {"columns": [], "rows": []}
    return query


cmangos_query = schema_query(CMANGOS)


class Schema(unittest.TestCase):
    def make(self, tables):
        return wt.Transfer({"realmd_db": "r", "characters_db": "c"}, schema_query(tables),
                           lambda: None, Path(tempfile.mkdtemp()))

    def test_cmangos_accepted(self):
        self.make(CMANGOS)._check_schema()

    def test_azerothcore_refused_before_anything_runs(self):
        t = self.make(ACORE)
        with self.assertRaises(wt.TransferError) as cm:
            t._check_schema()
        self.assertIn("r.account.s", str(cm.exception))
        self.assertIn("c.character_db_version", str(cm.exception))
        with self.assertRaises(wt.TransferError):
            t.export("ALICE")
        self.assertIn("blocked", t.ready())


class Quoting(unittest.TestCase):
    def test_sql_str(self):
        self.assertEqual(wt.sql_str("O'Brien\\"), "'O''Brien\\\\'")
        self.assertEqual(wt.sql_str(None), "NULL")
        with self.assertRaises(wt.TransferError):
            wt.sql_str("a\x00b")

    def test_names_refuse_trailing_newline(self):
        # A console command built from a name must never gain a second line.
        self.assertIsNone(wt.ACCOUNT_RX.match("ADMIN\n"))
        self.assertIsNone(wt.CHARNAME_RX.match("Bob\n"))
        self.assertTrue(wt.ACCOUNT_RX.match("Admin1"))


class Upload(unittest.TestCase):
    """inspect() refuses bad files before it ever looks at the database."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.t = wt.Transfer({"realmd_db": "r", "characters_db": "c"},
                             cmangos_query, lambda: None,
                             Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def pack(self, manifest, files):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("manifest.json", json.dumps(manifest))
            for n, text in files.items():
                z.writestr(n, text)
        return buf.getvalue()

    def manifest(self, **kw):
        m = {"format": wt.FORMAT, "version": wt.VERSION,
             "account": {"username": "BOB", "s": "AA", "v": "BB"},
             "characters": [{"file": "chars/1.dump", "name": "Kritik"}]}
        m.update(kw)
        return m

    def test_not_a_zip(self):
        with self.assertRaises(wt.TransferError):
            self.t.inspect(b"hello")

    def test_wrong_format(self):
        with self.assertRaises(wt.TransferError):
            self.t.inspect(self.pack(self.manifest(format="other"), {"chars/1.dump": GOOD}))

    def test_path_tricks_refused(self):
        m = self.manifest(characters=[{"file": "../../etc/passwd", "name": "Kritik"}])
        with self.assertRaises(wt.TransferError):
            self.t.inspect(self.pack(m, {"../../etc/passwd": GOOD}))

    def test_bad_names_refused(self):
        for m in (self.manifest(account={"username": "x'; DROP"}),
                  self.manifest(characters=[{"file": "chars/1.dump", "name": "Kri tik"}])):
            with self.assertRaises(wt.TransferError):
                self.t.inspect(self.pack(m, {"chars/1.dump": GOOD}))

    def test_tampered_dump_refused_and_nothing_kept(self):
        with self.assertRaises(wt.TransferError):
            self.t.inspect(self.pack(self.manifest(),
                                     {"chars/1.dump": GOOD + "DROP TABLE characters;\n"}))
        self.assertEqual(list((Path(self.tmp.name) / "incoming").iterdir()), [])

    def test_good_file_is_staged(self):
        plan = self.t.inspect(self.pack(self.manifest(), {"chars/1.dump": GOOD}))
        self.assertEqual(plan["account"], "BOB")
        self.assertFalse(plan["exists"])
        self.assertTrue((Path(self.tmp.name) / "incoming" / plan["token"] / "1.dump").is_file())

    def test_unknown_token_refused(self):
        for token in ("", "../x", "zz" * 8):
            with self.assertRaises(wt.TransferError):
                self.t.run_import(token, {})

    def test_download_names_are_contained(self):
        for name in ("../wowadmin.toml", "x.toml", "/etc/passwd.wowacct", "a/b.wowacct"):
            self.assertIsNone(self.t.file_path(name))


if __name__ == "__main__":
    unittest.main()
