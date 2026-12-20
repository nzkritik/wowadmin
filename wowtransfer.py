"""Account and character export/import for CMaNGOS-family realms.

An export is one .wowacct file (a zip) per account:

    manifest.json        format, source realm, the account row, character list
    chars/<n>.dump       one `pdump write` per character, as the core wrote it

The characters are moved with the core's own `pdump write` / `pdump load`
console commands, which give every character, item, pet and mail a fresh id on
the way in, so an import can never collide with what is already on a realm.
The account row is copied with SQL. Its password is never in the file: only the
SRP6 salt and verifier the realm already stores, which keep working as long as
the account name stays the same. Importing under a new name therefore needs a
new password, because the verifier is derived from name and password together.

Needs the world server running with a console in this panel (pdump is a console
command) and the characters involved logged out.

Stdlib only, like the rest of wowadmin.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import re
import secrets
import shutil
import threading
import time
import zipfile
from datetime import datetime
from pathlib import Path

FORMAT = "wowadmin-account"
VERSION = 1
SUFFIX = ".wowacct"
MAX_UPLOAD = 20 * 1024 * 1024          # a big character dump is ~200 KB
MAX_DUMP = 8 * 1024 * 1024
ACCOUNT_RX = re.compile(r"^[A-Za-z0-9]{3,16}\Z")  # \Z: "$" would let a trailing newline through
CHARNAME_RX = re.compile(r"^[A-Za-z]{2,12}\Z")

# Columns of the account row never carried between realms: ids, sessions, and
# per-realm bookkeeping that would be wrong (or a lock-out) somewhere else.
SKIP_COLUMNS = {"id", "sessionkey", "token", "lockedIp", "failed_logins", "locked",
                "last_module", "module_day", "active_realm_id", "os", "platform",
                "last_ip", "last_login", "online"}

# What `pdump write` produces (Tools/PlayerDump.cpp), and so all an import will
# accept. The loader executes the db_version guard line as-is, and the INSERTs
# with light rewriting, so anything else in an uploaded file is refused.
DUMP_TABLES = {"characters", "character_action", "character_aura", "character_homebind",
               "character_honor_cp", "character_inventory", "character_queststatus",
               "character_pet", "character_reputation", "character_skills",
               "character_spell", "character_spell_cooldown", "character_ticket",
               "character_gifts", "mail", "mail_items", "pet_aura", "pet_spell",
               "pet_spell_cooldown", "item_instance", "item_loot", "item_text"}
GUARD_RX = re.compile(r"^UPDATE character_db_version SET required_[A-Za-z0-9_]+ = 1 WHERE FALSE;$")
INSERT_RX = re.compile(r"^INSERT INTO `?([a-z_]+)`? VALUES \(")

# Console replies (mangos_string, English). Used to stop waiting early; the
# outcome is always confirmed against the file or the database as well.
EXPORT_OK = ("Character dumped successfully",)
EXPORT_FAIL = ("Character dump failed", "Player not found", "Failed to open file")
LOAD_OK = ("Character loaded successfully",)
LOAD_FAIL = ("Failed to load the character", "Failed to open file", "broken data",
             "max amount allowed characters", "Invalid character", "in use!")
ERASE_OK = ("deleted",)
ERASE_FAIL = ("not found", "Player not found", "Incorrect")


class TransferError(Exception):
    """A refusal or failure with a message meant for the person at the panel."""


def sql_str(value) -> str:
    """A MariaDB string literal. Only used for values this module validated or
    read back from the database itself, but escaped all the same."""
    if value is None:
        return "NULL"
    s = str(value)
    if "\x00" in s:
        raise TransferError("refusing a value with a NUL byte")
    # '' rather than \' so the quoting holds under NO_BACKSLASH_ESCAPES too.
    return "'" + s.replace("\\", "\\\\").replace("'", "''") + "'"


def check_dump(text: str, allowed: set[str] = DUMP_TABLES) -> str | None:
    """None if `text` looks exactly like a pdump the core wrote, else why not."""
    tables = set()
    for n, line in enumerate(text.splitlines(), 1):
        s = line.strip()
        if not s or s.startswith("IMPORTANT NOTE:"):
            continue
        if s.startswith("UPDATE "):
            if not GUARD_RX.match(s):
                return f"line {n}: unexpected UPDATE"
            continue
        m = INSERT_RX.match(s)
        if not m or m.group(1) not in allowed:
            return f"line {n}: not a character table INSERT"
        if len(line) >= 32000:
            return f"line {n}: too long for the core's loader"
        # One statement only: no ';' outside quoted strings except the last char.
        quote, esc = None, False
        for i, ch in enumerate(s):
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif quote:
                if ch == quote:
                    quote = None
            elif ch in "'\"":
                quote = ch
            elif ch == ";" and i != len(s) - 1:
                return f"line {n}: more than one statement"
        if quote or not s.endswith(");"):
            return f"line {n}: malformed INSERT"
        tables.add(m.group(1))
    if "characters" not in tables:
        return "no character in the dump"
    return None


# --- SRP6, exactly as CMaNGOS computes it (AccountMgr / SRP6.cpp) -----------

_N = int("894B645E89E1535BBDAD5B8B290650530801B18EBFBF5E8FAB3C82872A3E9BB7", 16)


def _hex(n: int) -> str:
    h = format(n, "X")
    return h if len(h) % 2 == 0 else "0" + h


def srp6_make(username: str, password: str) -> tuple[str, str]:
    """(s, v) for a new password, as the account table stores them."""
    salt = secrets.randbits(256) | (1 << 255) | 1
    h = hashlib.sha1(f"{username.upper()}:{password.upper()}".encode("ascii")).digest()
    salt_le = salt.to_bytes((salt.bit_length() + 7) // 8, "little")
    x = int.from_bytes(hashlib.sha1(salt_le + h).digest(), "little")
    return _hex(salt), _hex(pow(7, x, _N))


# --- the transfer itself ----------------------------------------------------

class Transfer:
    def __init__(self, cfg: dict, query, console, workdir: Path, realm_name: str = ""):
        self.cfg = cfg
        self.query = query                  # sql -> {"columns","rows"} | {"error"} | {"offline"}
        self.console = console              # () -> Managed with a console, or None
        self.dir = workdir
        self.realm_name = realm_name
        self.rdb = cfg.get("realmd_db", "realmd")
        self.cdb = cfg.get("characters_db", "characters")
        self.realm_id = int(cfg.get("realm_id", 1))
        self.bots = str(cfg.get("bot_pattern", ""))
        self.max_chars = int(cfg.get("max_characters", 10))
        # Cores after Classic dump a few more tables (equipment sets, achievements…).
        extra = {str(t) for t in cfg.get("extra_dump_tables", [])}
        if any(not re.fullmatch(r"[a-z_]+", t) for t in extra):
            raise ValueError("[transfer] extra_dump_tables: lower-case table names only")
        self.tables = DUMP_TABLES | extra
        self.lock = threading.Lock()
        self._schema_ok = False
        for name in (self.rdb, self.cdb):
            if not re.fullmatch(r"[A-Za-z0-9_]+", name):
                raise ValueError(f"[transfer] database name {name!r}")

    # -- plumbing --

    def _q(self, sql: str) -> list[dict]:
        res = self.query(sql)
        if res.get("offline"):
            raise TransferError("The database is not running. Start it first.")
        if res.get("error"):
            raise TransferError(f"Database error: {res['error']}")
        cols = res.get("columns", [])
        return [{c: (None if v == "NULL" else v) for c, v in zip(cols, row)}
                for row in res.get("rows", [])]

    def _world(self):
        srv = self.console()
        if srv is not None:
            srv.refresh()
        if srv is None or not srv.is_running() or not srv.can_send():
            raise TransferError("The world server must be running, started from this "
                                "panel (character dumps are console commands).")
        return srv

    def _run(self, cmd: str, ok: tuple, fail: tuple, timeout: float = 45) -> tuple[bool | None, list[str]]:
        """Send a console command; True/False on a recognised reply, None on
        silence. The caller checks the real outcome either way."""
        srv = self._world()
        q = srv.subscribe()
        seen: list[str] = []
        try:
            sent, msg = srv.send(cmd)
            if not sent:
                raise TransferError(f"Could not send to the world console: {msg}")
            end = time.monotonic() + timeout
            while time.monotonic() < end:
                try:
                    line = q.get(timeout=0.5)
                except Exception:                                # queue.Empty
                    continue
                if line.startswith("> "):
                    continue
                seen.append(line)
                if any(s in line for s in ok):
                    return True, seen
                if any(s in line for s in fail):
                    return False, seen
            return None, seen
        finally:
            srv.unsubscribe(q)

    def _account(self, name: str) -> dict | None:
        rows = self._q(f"SELECT * FROM {self.rdb}.account WHERE username = {sql_str(name.upper())}")
        return rows[0] if rows else None

    def _characters(self, acct_id) -> list[dict]:
        return self._q(f"SELECT guid, name, level, race, class, online, at_login "
                       f"FROM {self.cdb}.characters WHERE account = {int(acct_id)} ORDER BY guid")

    def _is_bot(self, name: str) -> bool:
        if not self.bots:
            return False
        rx = "^" + re.escape(self.bots).replace("%", ".*").replace("_", ".") + "$"
        return re.match(rx, name.upper()) is not None

    def _name_taken(self, name: str) -> bool:
        return bool(self._q(f"SELECT guid FROM {self.cdb}.characters WHERE name = {sql_str(name)}"))

    def _unique_name(self) -> str:
        for _ in range(20):
            name = "Xfer" + "".join(secrets.choice("abcdefghijklmnopqrstuvwxyz") for _ in range(8))
            if not self._name_taken(name):
                return name
        raise TransferError("Could not find a free temporary name.")

    def _fix_char_count(self, acct_id) -> None:
        self._q(f"REPLACE INTO {self.rdb}.realmcharacters (realmid, acctid, numchars) "
                f"SELECT {self.realm_id}, {int(acct_id)}, COUNT(*) FROM {self.cdb}.characters "
                f"WHERE account = {int(acct_id)}")

    # What the transfer relies on, all CMaNGOS: SRP6 salt and verifier as
    # account.s / account.v, the GM level on the account row, and the
    # character_db_version guard that pdump writes. AzerothCore and TrinityCore
    # keep salt/verifier as binary columns and GM levels elsewhere, and their
    # dumps differ, so there the transfer refuses up front instead of failing
    # half-way through an import.
    SCHEMA = (("rdb", "account", ("username", "s", "v", "gmlevel")),
              ("cdb", "characters", ("guid", "account", "name", "at_login")),
              ("cdb", "character_db_version", ()))

    def _check_schema(self) -> None:
        if self._schema_ok:
            return
        missing = []
        for db_attr, table, cols in self.SCHEMA:
            db = getattr(self, db_attr)
            rows = self._q("SELECT column_name AS c FROM information_schema.columns "
                           f"WHERE table_schema = {sql_str(db)} AND table_name = {sql_str(table)}")
            have = {str(r["c"]).lower() for r in rows}
            if not have:
                missing.append(f"{db}.{table}")
            missing += [f"{db}.{table}.{c}" for c in cols if have and c not in have]
        if missing:
            raise TransferError("Account transfer needs a CMaNGOS database (tested on "
                                "CMaNGOS Classic); this one lacks " + ", ".join(missing[:4])
                                + ". Check [transfer] realmd_db / characters_db, or turn "
                                "[transfer] off for this core.")
        self._schema_ok = True

    def ready(self) -> dict:
        """Can a transfer run right now? For the panel to grey buttons out."""
        out = {"enabled": True}
        try:
            self._check_schema()
            self._world()
        except TransferError as exc:
            out["blocked"] = str(exc)
        return out

    def accounts(self) -> list[dict]:
        bot = f"AND a.username NOT LIKE {sql_str(self.bots)} " if self.bots else ""
        return self._q(f"SELECT a.username AS name, COUNT(c.guid) AS characters "
                       f"FROM {self.rdb}.account a LEFT JOIN {self.cdb}.characters c "
                       f"ON c.account = a.id WHERE 1 {bot}GROUP BY a.id ORDER BY a.username")

    # -- export --

    def export(self, name: str, dest: Path | None = None) -> dict:
        if not ACCOUNT_RX.match(name or ""):
            raise TransferError("Account names are 3–16 letters and digits.")
        if self._is_bot(name):
            raise TransferError("That is a playerbot account; those are not exported.")
        with self.lock:
            self._check_schema()
            return self._export(name.upper(), dest)

    def _export(self, name: str, dest: Path | None) -> dict:
        acct = self._account(name)
        if acct is None:
            raise TransferError(f"There is no account {name}.")
        chars = self._characters(acct["id"])
        online = [c["name"] for c in chars if c["online"] not in (None, "0")]
        if online:
            raise TransferError(f"Log out first: {', '.join(online)} "
                                f"{'is' if len(online) == 1 else 'are'} in the game.")
        if chars:
            self._world()
        work = self.dir / "work" / secrets.token_hex(6)
        work.mkdir(parents=True)
        try:
            listed = []
            for i, c in enumerate(chars, 1):
                path = work / f"{i}.dump"
                ok, lines = self._run(f'pdump write "{path}" {int(c["guid"])}',
                                      EXPORT_OK, EXPORT_FAIL)
                for _ in range(20):                 # the reply can beat the flush
                    if path.is_file() and path.stat().st_size:
                        break
                    time.sleep(0.25)
                text = path.read_text("utf-8", "replace") if path.is_file() else ""
                why = check_dump(text, self.tables) if text else "no file written"
                if ok is False or why:
                    raise TransferError(f"Could not dump {c['name']}: "
                                        f"{(lines[-1] if lines else why) or why}")
                listed.append({"file": f"chars/{i}.dump", "name": c["name"],
                               "level": int(c["level"]), "race": int(c["race"]),
                               "class": int(c["class"])})
            manifest = {
                "format": FORMAT, "version": VERSION,
                "exported_at": datetime.now().isoformat(timespec="seconds"),
                "source_realm": self.realm_name,
                "account": {k: v for k, v in acct.items() if k not in SKIP_COLUMNS},
                "characters": listed,
            }
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            out = dest or (self.dir / f"{name}-{stamp}{SUFFIX}")
            out.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr("manifest.json", json.dumps(manifest, indent=1))
                for i, _ in enumerate(listed, 1):
                    z.write(work / f"{i}.dump", f"chars/{i}.dump")
        finally:
            shutil.rmtree(work, ignore_errors=True)
        return {"ok": True, "account": name, "file": out.name, "path": str(out),
                "characters": [c["name"] for c in listed]}

    # -- import: inspect --

    def inspect(self, data: bytes) -> dict:
        """Check an uploaded file and describe what importing it would do."""
        if len(data) > MAX_UPLOAD:
            raise TransferError("That file is far too big to be an account export.")
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
            names = set(z.namelist())
            manifest = json.loads(z.read("manifest.json"))
        except (zipfile.BadZipFile, KeyError, ValueError):
            raise TransferError("That is not a wowadmin account export (.wowacct).") from None
        if manifest.get("format") != FORMAT or manifest.get("version") != VERSION:
            raise TransferError("Unknown export format or version.")
        acct = manifest.get("account") or {}
        if not ACCOUNT_RX.match(str(acct.get("username", ""))):
            raise TransferError("The export has no valid account name.")
        chars = manifest.get("characters") or []
        token = secrets.token_hex(8)
        inbox = self.dir / "incoming" / token
        inbox.mkdir(parents=True)
        try:
            for i, c in enumerate(chars, 1):
                f = c.get("file", "")
                if f != f"chars/{i}.dump" or f not in names or not CHARNAME_RX.match(str(c.get("name", ""))):
                    raise TransferError("The export's character list is damaged.")
                if z.getinfo(f).file_size > MAX_DUMP:
                    raise TransferError(f"{c['name']}'s dump is too big.")
                text = z.read(f).decode("utf-8", "replace")
                why = check_dump(text, self.tables)
                if why:
                    raise TransferError(f"{c['name']}'s dump does not look like one the "
                                        f"server wrote ({why}); refusing it.")
                (inbox / f"{i}.dump").write_text(text, "utf-8")
            self._check_schema()    # after the file checks: a bad file says so even offline
            (inbox / "manifest.json").write_text(json.dumps(manifest), "utf-8")
        except Exception:
            shutil.rmtree(inbox, ignore_errors=True)
            raise
        return {"token": token, **self._plan(manifest)}

    def _plan(self, manifest: dict) -> dict:
        acct = manifest["account"]
        name = acct["username"].upper()
        here = self._account(name)
        plan = {"account": name, "exported_at": manifest.get("exported_at"),
                "source_realm": manifest.get("source_realm"),
                "gmlevel": acct.get("gmlevel"), "max_characters": self.max_chars,
                "exists": here is not None, "characters": []}
        if here is not None:
            plan["same_password"] = (here.get("s") == acct.get("s")
                                     and here.get("v") == acct.get("v"))
            existing = self._characters(here["id"])
            plan["existing"] = [c["name"] for c in existing]
            plan["online"] = any(c["online"] not in (None, "0") for c in existing)
        for i, c in enumerate(manifest["characters"], 1):
            plan["characters"].append({"index": i, "name": c["name"], "level": c.get("level"),
                                       "race": c.get("race"), "class": c.get("class"),
                                       "name_taken": self._name_taken(c["name"])})
        return plan

    # -- import: run --

    def run_import(self, token: str, opts: dict) -> dict:
        if not re.fullmatch(r"[0-9a-f]{16}", token or ""):
            raise TransferError("Unknown upload; choose the file again.")
        inbox = self.dir / "incoming" / token
        if not (inbox / "manifest.json").is_file():
            raise TransferError("That upload has expired; choose the file again.")
        with self.lock:
            self._check_schema()
            opts = dict(opts)
            try:
                res = self._import(inbox, opts)
            except TransferError:
                # A refusal before anything changed (a taken name, a typo in a
                # password) keeps the upload, so the dialog can simply retry.
                if opts.get("_started"):
                    shutil.rmtree(inbox, ignore_errors=True)
                raise
            shutil.rmtree(inbox, ignore_errors=True)
            return res

    def _import(self, inbox: Path, opts: dict) -> dict:
        manifest = json.loads((inbox / "manifest.json").read_text("utf-8"))
        acct = manifest["account"]
        src_name = acct["username"].upper()
        mode = opts.get("mode") or "auto"
        picked = opts.get("characters")
        chars = [c for i, c in enumerate(manifest["characters"], 1)
                 if picked is None or i in {int(x) for x in picked}]
        renames = {k: v.strip() for k, v in (opts.get("renames") or {}).items() if v and v.strip()}
        notes: list[str] = []

        # Validate everything before touching the database.
        for old, new in renames.items():
            if not CHARNAME_RX.match(new):
                raise TransferError(f"{new!r}: character names are 2–12 letters, no spaces or digits.")
        new_names = [renames.get(c["name"], c["name"]) for c in chars]
        if len({n.lower() for n in new_names}) != len(new_names):
            raise TransferError("Two characters would end up with the same name.")
        for old, new in renames.items():
            if self._name_taken(new):
                raise TransferError(f"The name {new} is already taken on this realm.")
        if chars:
            self._world()

        here = self._account(src_name)
        target_name = src_name
        if here is None:
            mode = "create"
        elif mode == "auto":
            if here.get("s") == acct.get("s") and here.get("v") == acct.get("v"):
                mode = "merge"
            else:
                raise TransferError(f"An account {src_name} already exists with a different "
                                    f"password. Choose what to do with it.")
        if mode not in ("create", "merge", "new", "overwrite"):
            raise TransferError(f"Unknown import mode {mode!r}.")

        if mode == "new":
            target_name = str(opts.get("new_account", "")).strip().upper()
            password = str(opts.get("password", ""))
            if not ACCOUNT_RX.match(target_name):
                raise TransferError("The new account name must be 3–16 letters and digits.")
            if self._account(target_name):
                raise TransferError(f"An account {target_name} exists as well; pick another name.")
            if not 4 <= len(password) <= 16 or not password.isascii() or " " in password:
                raise TransferError("The new password must be 4–16 characters, no spaces.")
        if mode == "overwrite" and str(opts.get("confirm", "")).upper() != src_name:
            raise TransferError(f"To overwrite, type the account name {src_name} to confirm.")

        target = self._account(target_name) if mode in ("merge", "overwrite") else None
        if target is not None:
            current = self._characters(target["id"])
            if any(c["online"] not in (None, "0") for c in current):
                raise TransferError(f"Someone is logged in on {target_name}; log out first.")
            keep = 0 if mode == "overwrite" else len(current)
            if keep + len(chars) > self.max_chars:
                raise TransferError(f"{target_name} has {keep} characters; {len(chars)} more would "
                                    f"pass the limit of {self.max_chars}. Untick some.")
        elif len(chars) > self.max_chars:
            raise TransferError(f"At most {self.max_chars} characters fit on one account.")

        opts["_started"] = True
        # Overwrite: keep a copy of what is about to go, then clear it out.
        backup = None
        if mode == "overwrite":
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            backup = self._export(src_name, self.dir / f"{src_name}-before-overwrite-{stamp}{SUFFIX}")
            for c in self._characters(target["id"]):
                # `character erase` finds its victim by name, first match, and
                # names are not unique here (a character waiting to rename at
                # login shares its old name). A unique throwaway name first
                # makes sure exactly this character goes.
                tmp = self._unique_name()
                self._q(f"UPDATE {self.cdb}.characters SET name = {sql_str(tmp)} "
                        f"WHERE guid = {int(c['guid'])} AND online = 0")
                ok, lines = self._run(f"character erase {tmp}", ERASE_OK, ERASE_FAIL)
                gone = False
                for _ in range(40 if ok is not False else 1):
                    if not self._q(f"SELECT guid FROM {self.cdb}.characters WHERE guid = {int(c['guid'])}"):
                        gone = True
                        break
                    time.sleep(0.5)
                if not gone:
                    raise TransferError(f"Could not delete {c['name']} "
                                        f"({lines[-1] if lines else 'no reply'}); stopped. "
                                        f"Backup: {backup['file']}")

        # The account row.
        if mode in ("create", "new"):
            cols = {r["Field"] for r in self._q(f"SHOW COLUMNS FROM {self.rdb}.account")}
            row = {k: v for k, v in acct.items() if k in cols and k not in SKIP_COLUMNS}
            row["username"] = target_name
            if mode == "new":
                row["s"], row["v"] = srp6_make(target_name, str(opts["password"]))
            keys = ", ".join(f"`{k}`" for k in row)
            vals = ", ".join(sql_str(v) for v in row.values())
            self._q(f"INSERT INTO {self.rdb}.account ({keys}) VALUES ({vals})")
            target = self._account(target_name)
            if target is None:
                raise TransferError("The account was not created.")
        elif mode == "overwrite":
            sets = ", ".join(f"`{k}` = {sql_str(acct.get(k))}" for k in ("s", "v", "gmlevel", "email")
                             if k in acct)
            self._q(f"UPDATE {self.rdb}.account SET {sets} WHERE id = {int(target['id'])}")

        # The characters, one pdump load each.
        loaded = []
        for c in chars:
            i = manifest["characters"].index(c) + 1
            path = inbox / f"{i}.dump"
            want = renames.get(c["name"], "")
            before = {r["guid"] for r in self._characters(target["id"])}
            cmd = f'pdump load "{path}" {int(target["id"])}' + (f" {want}" if want else "")
            ok, lines = self._run(cmd, LOAD_OK, LOAD_FAIL, timeout=90)
            # The core replies before its database thread has committed the
            # load, so give the new row a moment to appear.
            new = []
            for _ in range(40 if ok is not False else 1):
                new = [r for r in self._characters(target["id"]) if r["guid"] not in before]
                if new:
                    break
                time.sleep(0.5)
            if not new:
                why = lines[-1] if lines else "no reply from the world server"
                notes.append(f"{c['name']}: not imported ({why})")
                continue
            r = new[0]
            entry = {"from": c["name"], "name": r["name"],
                     "rename_at_login": bool(int(r["at_login"] or 0) & 1)}
            loaded.append(entry)
            if entry["rename_at_login"]:
                notes.append(f"{c['name']}: that name is taken here, so the game will "
                             f"ask for a new one at the next login.")
        self._fix_char_count(target["id"])

        result = {"ok": bool(loaded) or not chars, "mode": mode, "account": target_name,
                  "loaded": loaded, "notes": notes}
        if backup:
            result["backup"] = backup["file"]
        if mode == "new":
            result["notes"].insert(0, f"Log in as {target_name} with the new password.")
        return result

    # -- files --

    def exported(self) -> list[dict]:
        if not self.dir.is_dir():
            return []
        files = sorted(self.dir.glob(f"*{SUFFIX}"), key=lambda p: p.stat().st_mtime, reverse=True)
        return [{"file": p.name, "bytes": p.stat().st_size,
                 "when": datetime.fromtimestamp(p.stat().st_mtime).isoformat(timespec="seconds")}
                for p in files[:50]]

    def file_path(self, name: str) -> Path | None:
        if not re.fullmatch(r"[A-Za-z0-9._-]+" + re.escape(SUFFIX), name or ""):
            return None
        p = self.dir / name
        return p if p.is_file() else None

    def cleanup(self, max_age: float = 3600) -> None:
        """Drop uploads nobody went on to import."""
        root = self.dir / "incoming"
        if not root.is_dir():
            return
        for d in root.iterdir():
            try:
                if time.time() - d.stat().st_mtime > max_age:
                    shutil.rmtree(d, ignore_errors=True)
            except OSError:
                pass


def encode_upload(path: Path) -> str:
    return base64.b64encode(path.read_bytes()).decode("ascii")


# --- command line -------------------------------------------------------------
# `wowadmin --export NAME` / `wowadmin --import FILE`: a client of the panel that
# is already running for this config, because the world console belongs to it.

def _api(url: str, path: str, body: dict | None = None):
    import urllib.error
    import urllib.request
    req = urllib.request.Request(url + path, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=900) as r:
            raw = r.read()
            return json.loads(raw) if r.headers.get_content_type() == "application/json" else raw
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except ValueError:
            return {"error": f"HTTP {e.code}"}
    except OSError as e:
        raise SystemExit(f"Cannot reach the panel at {url} ({e}). Start wowadmin first.")


def _ask(prompt: str, opts, default=None) -> str:
    import sys
    if opts.yes or not sys.stdin.isatty():
        if default is not None:
            return default
        raise SystemExit(f"{prompt.strip()} — needs an answer; run it in a terminal "
                         f"or give the matching option.")
    return input(prompt).strip()


def cli(opts, url: str) -> int:
    import getpass
    import sys
    from urllib.parse import quote

    if opts.export:
        r = _api(url, "/api/transfer/export", {"account": opts.export})
        if r.get("error"):
            print(r["error"], file=sys.stderr)
            return 1
        data = _api(url, f"/api/transfer/file?name={quote(r['file'])}")
        if isinstance(data, dict):
            print(data.get("error", "download failed"), file=sys.stderr)
            return 1
        out = Path(opts.out) if opts.out else Path.cwd() / r["file"]
        if out.is_dir():
            out = out / r["file"]
        out.write_bytes(data)
        chars = ", ".join(r["characters"]) or "no characters"
        print(f"Exported {r['account']} ({chars}) to {out}")
        return 0

    src = Path(opts.import_file).expanduser()
    if not src.is_file():
        print(f"No such file: {src}", file=sys.stderr)
        return 1
    plan = _api(url, "/api/transfer/inspect", {"data": encode_upload(src)})
    if plan.get("error"):
        print(plan["error"], file=sys.stderr)
        return 1
    print(f"{src.name}: account {plan['account']}, exported {plan.get('exported_at')}"
          + (f" from {plan['source_realm']}" if plan.get("source_realm") else ""))
    body: dict = {"token": plan["token"]}

    chars = plan["characters"]
    if opts.only:
        want = {n.lower() for n in opts.only}
        body["characters"] = [c["index"] for c in chars if c["name"].lower() in want]
        chars = [c for c in chars if c["name"].lower() in want]
    for c in chars:
        print(f"  {c['name']:<12} level {c['level']}" + ("   (name taken here)" if c["name_taken"] else ""))

    renames = {}
    for item in opts.rename:
        old, _, new = item.partition("=")
        if not new:
            raise SystemExit(f"--rename wants OLD=NEW, not {item!r}")
        renames[old.strip().capitalize()] = new.strip().capitalize()
    for c in chars:
        if c["name_taken"] and c["name"] not in renames:
            new = _ask(f"{c['name']} is taken on this realm. New name "
                       f"(Enter = choose one in the game at next login): ", opts, "")
            if new:
                renames[c["name"]] = new.capitalize()
    body["renames"] = renames

    if plan["exists"] and not plan.get("same_password"):
        mode = opts.mode
        if not mode:
            print(f"\nAn account {plan['account']} already exists here, with a different password "
                  f"({len(plan.get('existing', []))} characters: {', '.join(plan.get('existing', [])) or 'none'}).")
            print("  1) import under a new account name (you set its password)")
            print("  2) add the characters to the existing account (keeps its password)")
            print("  3) overwrite it: delete its characters and use the imported account "
                  "(a backup export is made first)")
            mode = {"1": "new", "2": "merge", "3": "overwrite"}.get(_ask("Choose 1, 2 or 3: ", opts))
            if not mode:
                print("Cancelled.")
                return 1
        body["mode"] = mode
        if mode == "new":
            body["new_account"] = opts.as_name or _ask("New account name: ", opts)
            pw = getpass.getpass("Password for it: ")
            if pw != getpass.getpass("Again: "):
                print("The passwords do not match.", file=sys.stderr)
                return 1
            body["password"] = pw
        if mode == "overwrite":
            body["confirm"] = _ask(f"Type {plan['account']} to confirm the overwrite: ", opts,
                                   plan["account"] if opts.yes else None)
    elif plan["exists"]:
        print(f"Account {plan['account']} exists here with the same password: "
              f"the characters are added to it.")
        body["mode"] = "merge"

    r = _api(url, "/api/transfer/import", body)
    if r.get("error"):
        print(r["error"], file=sys.stderr)
        return 1
    for c in r["loaded"]:
        print(f"  imported {c['from']}" + (f" as {c['name']}" if c["name"] != c["from"] else ""))
    for n in r["notes"]:
        print(f"  note: {n}")
    if r.get("backup"):
        print(f"  the replaced account was saved first as {r['backup']}")
    print(f"Done: account {r['account']} ({r['mode']}).")
    return 0 if r.get("ok") else 1
