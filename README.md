# wowadmin

A small web control panel for a **local World of Warcraft emulator realm**.
Start and stop your database, auth and world servers in the right order, watch
each one's console, type into the world console, see who is online, and edit
your `.conf` files — in one browser tab.

It is built and tested for the
[Local Classic WoW](https://github.com/nzkritik/local-classic-wow-server)
realm (CMaNGOS Classic 1.12.1 with PlayerBots), and that is the only
supported setup. Every path, port, query, readiness signal and piece of
branding lives in one TOML file, so it can be pointed at other cores
(CMaNGOS TBC/WotLK, AzerothCore, TrinityCore or forks); the profiles for
those are unsupported starting points.

![The panel running a Local Classic WoW realm on Windows](docs/screenshot.png)

## Who this is for

People who run **one or two realms on their own machine** for themselves or a
handful of friends, and are tired of juggling three terminals in a fixed order.
If you run a public realm with other admins, you want something with accounts,
audit logs and a real process supervisor — this is not that (see
[Security](#security)).

| Setup | Status |
| --- | --- |
| **CMaNGOS Classic 1.12.1** + PlayerBots, as in Local Classic WoW (bundled MariaDB, `realmd` + `mangosd`), Linux and Windows | **Supported and tested**, every feature |
| AzerothCore 3.3.5a (`examples/azerothcore-wotlk.toml`) | Worked once against a live AzerothCore fork in 2026; that install is gone and it is no longer tested. No account transfer |
| CMaNGOS TBC/WotLK, TrinityCore (`examples/`) | Untested starting points. No account transfer |

Features that depend on the core are marked as such: bot views need a
`bot_pattern` and hide themselves without one, and account export/import is
CMaNGOS Classic only (it checks the database and refuses anything else).

## What it does

- **Ordered start and stop.** Servers start in the order they appear in the
  config, each one waited for, and stop in reverse. If one fails to come up,
  the rest are not started and every console says why.
- **Readiness that means something.** A server is "running" when its port
  opens or its own log says it is ready — not after a guessed delay.
- **A console per server**, streamed live, with command history.
- **Servers outlive the panel.** Each one writes to its own log file, which
  the panel tails, and takes console input through a FIFO. Neither stream
  belongs to the panel process, so closing it — or killing it, or a crash —
  leaves your realm running, and the next panel picks the consoles back up.
  On Windows a small holder process plays the FIFO's part; see
  [Windows](#windows).
- **Graceful shutdown first**: the world server is asked to shut down through
  its own console, then SIGTERM (Ctrl+Break on Windows), then a kill, with
  your timeout between.
- **Retries during startup** for the server that always loses the race with
  the database.
- **Who's online**, from your own SQL. Any number of named filters become a
  dropdown; the header shows a live count.
- **A config editor** for the files you list, with syntax highlighting,
  find, an "edited elsewhere" guard, a timestamped backup and an atomic write.
- **Adoption** of servers the panel did not start — from an earlier panel, or
  from your own terminal. They show up with their uptime, their console still
  streams, and they can be shut down through it rather than by signal
  (optional, needs `psutil`).
- **A "This PC only" / "Open to LAN" switch** that changes the address the
  realm list hands out and, with an optional root helper, opens or closes the
  firewall to match. See [Network](#network-this-pc-only-or-open-to-lan).
- **Account export and import** (CMaNGOS Classic): an account and all its
  characters to one file, and back onto this realm or another, with a choice
  of what to do when the account already exists. See
  [Accounts](#accounts-export-and-import).
- **Your branding**: title, logo, header banner, favicon and the whole colour
  palette, so two realms never get mistaken for each other.
- **A terminal mode** for servers you reach over SSH: the same realm in a
  tmux session, with a control window and a window per server. See
  [Terminal mode](#terminal-mode-tmux-over-ssh).

## What it does not do

- No account management, no GM tools, no web client — use your core's own
  console commands and your database.
- No installing, building or updating a core. It runs what you already have.
- No systemd units, no init integration, no running at boot. You open the
  panel when you want to play.
- No clustering, no multi-machine control. One box, one panel per realm.

## Requirements

- Linux or Windows 10/11 (see [Windows](#windows))
- Python **3.11+** — nothing else. The panel is stdlib-only.
- Optionally `psutil`, and only for one feature: detecting servers that were
  started outside the panel. Without it, those show as stopped. Install it
  from your distro (`python-psutil`, `python3-psutil`) or with
  `pip install -r requirements.txt`.
- A `mysql` or `mariadb` **command-line client** if you want the roster panel.
  The one bundled with your server is fine, and usually the right choice.

## Quick start

```bash
git clone https://github.com/nzkritik/wowadmin
cd wowadmin

# Start from the profile closest to your core, or from the fully commented
# wowadmin.example.toml if none of them fits.
cp examples/cmangos-classic.toml wowadmin.toml

# Edit the [vars] block at the top: for most installs that is the only
# section you must change.
$EDITOR wowadmin.toml

./run.sh          # run.bat on Windows
```

The panel opens itself in your browser at `http://127.0.0.1:8090`. Closing it
leaves the game servers running — it supervises them, it does not own them.
Open it again later and it finds them where it left them.

`./run.sh --no-browser` skips opening a tab. `./run.sh --print-config` shows
the config with every variable resolved, which is the fastest way to find a
path typo.

### Windows

Most WoW emulator repacks are Windows-native, so `run.bat` is there and the
panel does the same job as on Linux.

**Tested on Windows 11** (2026-12-20) with a CMaNGOS Classic realm (MariaDB
12.3, realmd, mangosd with playerbots) and with `tests/smoke.py`, using the
embeddable Python 3.13 and no psutil. What was checked:

| | Result |
| --- | --- |
| Start in order, readiness, live consoles | works |
| World console commands (`server info`) | works |
| Panel killed while the realm runs; new panel started | realm keeps running; the new panel finds all three servers and drives the world console |
| World stop through its console | clean, about 4 s |
| realmd and MariaDB stopped without a `stop_command` | clean: Ctrl+Break, "Halting process" / InnoDB "Shutdown complete" |
| Network card: LAN address, subnet, firewall rule on and off | works (run with administrator rights; the UAC prompt path is untested) |

**How it works: the console holder.** Linux keeps a server's console input
in a FIFO that outlives the panel. Windows pipes end when their last writer
closes, so on Windows the panel starts each server through a small holder
process (`wowhold.py`, run as `app.py --hold`). The holder owns the server's
stdin, takes requests over a named pipe that any later panel can reach
(authenticated with a per-user key in the state directory), and exits when
its server does. It also shares a hidden console with its server, so it can
send it **Ctrl+Break**, which emulator cores handle as "shut down": that is
the polite stop Windows otherwise lacks. And because a holder knows its
server's PID, the panel finds its servers again without psutil.

**A world server stuck at "Halting process...".** At shutdown a Windows
CMaNGOS core frees its console thread by faking an Enter key into its
console; with a pipe for stdin that key never arrives. The panel sends an
empty line every few seconds while a console server is stopping, which does
the same job (a running core ignores empty lines).

**A `stop_command` is still the best stop** for a database, since it does not
depend on how the program treats Ctrl+Break:

```toml
stop_command = ['C:/wow/mysql/bin/mysqladmin.exe', '--defaults-file=C:/wow/my.cnf', '-u', 'root', 'shutdown']
```

**The world server needs its console on** (`Console.Enable = 1`, the
default). With it off the panel can still start and stop the realm, but
commands go nowhere and a stop falls back to Ctrl+Break after the timeout.

**Write paths with forward slashes**, or TOML will read your backslashes as
escapes: `"C:\wow\bin"` is an invalid escape sequence and the config will
not load. `"C:/wow/bin"` works everywhere, and a TOML *literal* string in
single quotes, `'C:\wow\bin'`, takes backslashes as written. Remember the
`.exe` on every `executable`. A config saved as UTF-8 with a byte-order mark
(Notepad, PowerShell 5.1) is fine.

Logs, the holders' key and their state go to
`%LOCALAPPDATA%\wowadmin\<config name>\`.

`psutil` is optional here too (`py -m pip install psutil`): it adds servers
started entirely outside the panel, such as from a `.bat` file.

### A desktop launcher

```bash
sed -e "s|@INSTALL@|$PWD|g" -e "s|@CONFIG@|$PWD/wowadmin.toml|g" \
    wowadmin.desktop.in > ~/.local/share/applications/wowadmin.desktop
update-desktop-database ~/.local/share/applications
```

Closing the browser tab does not stop the panel; it keeps running in the
background, and the launcher then just opens it again. After you update
wowadmin, the next launch replaces a panel still running the old code (the
game servers keep running and the new panel picks them up). It leaves the
old one alone, and opens it instead, while an account export or import is
running or a server is starting or stopping. Replacing needs psutil for
panels older than this feature.

## Terminal mode: tmux over SSH

For a realm on a headless server you reach over SSH, `run-tmux.sh` runs the same
realm, from the same config, in a **tmux session** instead of a web page:

| Window | What it holds |
| --- | --- |
| `control` | A full-screen control panel: each server's state, PID, uptime, CPU and memory; the machine's CPU, load, RAM, swap and disk; players online |
| one per server | The server itself (e.g. `mysql`, `realm`, `world`), running directly on the window's terminal. The world console is the real one: switch to the window and type |

```bash
sudo apt install tmux python3          # Debian 12: tmux 3.3, Python 3.11
./run-tmux.sh --config ~/.config/wowadmin/myrealm.toml
```

That creates the session (`wowadmin-<config name>`) if it doesn't exist and
attaches to it. **Detach with `Ctrl-b d`, or `q` in the control window, and the
realm keeps running.** Log in again later and run the same command to get back
to it.

In the control window:

| Key | Action |
| --- | --- |
| `up` / `down`, `1`-`9` | Select a server |
| `Enter` | Open the selected server's window (back with `Ctrl-b w`, the window list) |
| `s` / `x` / `r` | Start / stop / restart the selected server |
| `S` / `X` / `R` | Start / stop / restart everything |
| `q` | Detach |

Stops and restarts ask for confirmation. A stop pressed during a long start
cancels the start. The same rules as the web panel apply: servers start in
config order, each waited for until its port opens or its ready line appears,
with the configured retries, and stop in reverse. A world server is stopped
through its own console (`stop_console_command`), then SIGTERM, then SIGKILL.

Everything also works without attaching, for scripts and quick checks:

```bash
./run-tmux.sh -c myrealm.toml status
./run-tmux.sh -c myrealm.toml start            # everything, in order
./run-tmux.sh -c myrealm.toml restart world    # one server, by its [servers.NAME] key
./run-tmux.sh -c myrealm.toml stop
./run-tmux.sh -c myrealm.toml down             # stop everything and close the session
```

`./run-tmux.sh --start` creates the session and starts the realm in one go, as
does `[app].autostart = true`.

Each server's output is kept in its window's scrollback (`Ctrl-b [` to scroll)
and copied to `tmux-<server>.log` in the panel's log directory.

**Web panel or tmux, not both.** Each recognises servers it didn't start as
"running outside" (by executable, and by arguments too when two servers share
one) and won't start a second copy. It can still stop them, but only with
SIGTERM, since their console belongs to the other front end.

The optional `[tmux]` table in the config sets the session name, the
scrollback length and the disk shown in the stats; see
`wowadmin.example.toml`. Terminal mode is Linux only (it reads `/proc`) and
needs tmux 3.0 or later.

## Adapting it to your core

Four things differ between cores. Everything else is shared.

**1. Paths.** Set `[vars].root` to your server install — the directory with
`bin/` and `etc/` in it. Every other path in the file is written as
`${root}/…`, so one line usually does it.

**2. Database names in the queries.** wowadmin never invents table names; the
SQL under `[database]` is yours. Run `SHOW DATABASES;` against your server and
make the queries match. The shipped profiles use each core's defaults:

| Core | Auth DB | Characters DB | GM level lives in |
|---|---|---|---|
| CMaNGOS Classic | `classicrealmd` | `classiccharacters` | `account.gmlevel` |
| AzerothCore | `acore_auth` | `acore_characters` | `account_access.gmlevel` |
| TrinityCore | `auth` | `characters` | `account_access.gmlevel` |

**3. The ready line.** `ready_pattern` is a regular expression matched against
the server's own output. Capitalisation differs — AzerothCore writes `World
Initialized`, CMaNGOS and TrinityCore write `World initialized`. Start your
world server by hand once, see what it prints when it finishes loading, and
use that. Where a port is enough, `ready_port` is cheaper and more reliable.

Point `executable` at the binary that actually runs, not at a wrapper script
that launches it in the background: the panel identifies a running server by
its executable, so a wrapper can be started but never recognised or stopped.

**4. Your bot account convention**, if you run bots. `[vars].bot_pattern` is
substituted into the queries, so the Players / Bots split works whatever your
bots are called.

If your core has no bots, leave `bot_pattern` unset and the bot-only views
disappear by themselves — see [Realms without bots](#realms-without-bots).

## Configuration

`wowadmin.example.toml` documents every key inline. The short version:

| Section | What it controls |
|---|---|
| `[vars]` | Your own `${name}` substitutions — paths, patterns, anything |
| `[app]` | Bind address, port, poll rates, shutdown timeouts, browser |
| `[branding]` | Title, logo, banner, icons, console hint, colour theme |
| `[realm]` | The line shown in the header |
| `[database]` | Client, credentials, the online count, the roster filters |
| `[servers.*]` | One section per managed process, in start order |
| `[configs]` | Which files the editor may open |
| `[network]` | The "This PC only" / "Open to LAN" switch |

### Variables

Any `${name}` in the file is replaced from `[vars]`, then from the
environment. It applies everywhere — paths, arguments, stop commands and SQL
alike. Two are always defined: `${config_dir}` (the directory this file is in)
and `${home}`. An unknown name is left as a literal `${…}` and warned about at
startup, rather than silently becoming an empty string.

### Servers

Each `[servers.<name>]` section is one process. They start top to bottom and
stop bottom to top.

| Key | Meaning |
|---|---|
| `executable` | Path, or a bare command looked up on `PATH` |
| `match_executable` | The real binary, when `executable` is a wrapper script |
| `log_file`, `log_append` | Where its output goes; appended rather than replaced |
| `args`, `working_dir`, `env` | How to launch it |
| `enabled` | `false` leaves it out of the panel entirely |
| `manage` | `false` = watch only; never start or stop it |
| `ready_port` / `ready_pattern` | How "starting" becomes "running" |
| `ready_timeout` | Seconds to wait for that before giving up watching |
| `retry_delay`, `max_retries` | Retry a server that dies *during* startup |
| `console` | It reads commands on stdin — gives it a command bar |
| `stop_console_command` | The graceful stop, `{delay}` is your warning time |
| `stop_command` | An external stop (e.g. `mysqladmin shutdown`) |
| `url` | A page it serves, e.g. `"http://{host}:8090/"` — an *Open* link while it runs |

With none of the stop options, a server gets SIGTERM and then, after
`shutdown_timeout`, SIGKILL.

### A database you do not manage

Running your distro's MySQL or MariaDB as a system service? Either leave it
out of `[servers]` entirely and set `[database].port` so the panel can still
tell whether it is up, or declare it with `manage = false` to see its status
in the list without the panel ever starting or stopping it.

### Branding

Point `[branding]` at your own image files — absolute paths, or relative to
your config. They are served by name, so your artwork can live next to your
server install and never enters this repository.

**No artwork ships with wowadmin, and you should not commit any into a fork.**
WoW logos, splash art and UI textures are Blizzard's. Use them locally all you
like; do not redistribute them.

### Realms without bots

Plenty of cores have no playerbots, and an "Online Bots" tab that is forever
empty is just noise. So a filter can declare that it needs them:

```toml
[database.filters]
"All Online"  = '''SELECT …'''
"Online Bots" = { needs_bots = true, sql = '''SELECT …''' }
```

A filter written as plain SQL is always offered; one written as a table with
`needs_bots = true` is hidden unless the realm has bots. Whether it does is
taken from `[database].bots`, or inferred from whether `[vars].bot_pattern` is
set — so on a realm that never mentions bots, the shipped profiles drop their
bot tab with no editing at all.

Only mark the views that are *about* bots. A filter that merely excludes them,
like an account list, needs no marking: `${bot_pattern}` is always defined, and
on a bot-free realm it is empty, so `NOT LIKE ''` excludes nothing and the
filter goes on showing everybody. That is the distinction the marking exists
to make, and it cannot be guessed from the SQL.

### Logs and consoles

Each managed server's output goes to `$XDG_STATE_HOME/wowadmin/<config name>/`
(usually `~/.local/state/wowadmin/…`) as `<server>.log`, alongside a
`<server>.stdin` FIFO for the ones that take console input. That directory is
per config file, so two realms never share either. Override it with
`[app].log_dir`, or a single server's with `log_file`.

A log is replaced at each start. Set `log_append = true` on a server to keep
the history instead — nothing rotates it for you. These are the panel's view
of the console, not a substitute for the logs your core writes itself.

### More than one realm

Give each realm its own TOML with its own `[app].port`, and run one panel per
realm from the same checkout:

```bash
./run.sh --config ~/realms/classic.toml     # :8090
./run.sh --config ~/realms/wotlk.toml       # :8091
```

Set a different `[branding.theme].accent` for each and you will never type a
command into the wrong one.

## Network: this PC only, or open to LAN

Most cores' servers already listen on every interface. What really decides
whether other PCs on your network can play is:

1. **the address the realm list hands out.** A client is told where the world
   server is from the auth database's `realmlist` table. With `127.0.0.1`
   there, a LAN client is told to connect to itself;
2. **the firewall**, which must let the LAN reach the auth and world ports.

The Network card switches both. **This PC only** sets the realm address to
`local_address` (normally `127.0.0.1`). **Open to LAN** sets it to this PC's
address on the default route (override with `lan_address`). The card shows
both addresses, the firewall state, and a warning when the stored address is
neither (a DHCP lease that moved, say). CMaNGOS re-reads `realmlist` every
`RealmsStateUpdateDelay` seconds, so no restart is needed. Other cores may
need the auth server restarted.

While the realm is open to the LAN, the card also lists each server's `url`
at the LAN address, ready to hand to other players.

The SQL is yours, as everywhere else: `address_query` reads the address and
`address_update` writes it, with `{address}` substituted. The panel only
accepts an IP literal or a hostname there.

**The firewall needs root, and the panel never has it.** It runs whatever
`firewall_open`, `firewall_close` and `firewall_status` commands you list
(argv lists, no shell). `firewall_status` must exit 0 when the ports are open
to the LAN and 3 when they are closed. Without them, the card shows
`firewall_hint` so you can open the ports once yourself.

On Linux with UFW, `tools/` has a ready-made helper:

```bash
sudo tools/install-firewall-helper.sh --ports 3724,8085           # once
sudo tools/install-firewall-helper.sh --remove                    # undo
```

It installs `/usr/local/sbin/wowadmin-firewall`, root-owned, with the ports
written in. It also installs a sudo rule that lets your user run that helper's
`open` and `close` actions without a password. The helper takes no other
input: it reads the LAN from the routing table and only ever adds or removes
one `allow from <LAN> to any port <ports> proto tcp` rule, tagged with the
comment `wowadmin realm`. `status` reads the world-readable
`/etc/ufw/user.rules` and needs no root. The profile then uses:

```toml
firewall_open   = ["sudo", "-n", "/usr/local/sbin/wowadmin-firewall", "open"]
firewall_close  = ["sudo", "-n", "/usr/local/sbin/wowadmin-firewall", "close"]
firewall_status = ["/usr/local/sbin/wowadmin-firewall", "status"]
```

Opening runs the firewall first and only then hands out the LAN address.
Closing does it the other way round, so clients are never sent somewhere they
cannot reach.

On Windows, `tools/wowadmin-firewall.ps1` does the same job with one inbound
rule named `wowadmin realm` (TCP, the given ports, `LocalSubnet` only).
`open` and `close` need administrator rights and ask through UAC when the
panel has none; `status` needs none:

```toml
firewall_open   = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "C:/wowadmin/tools/wowadmin-firewall.ps1", "open", "3724,8085"]
firewall_close  = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "C:/wowadmin/tools/wowadmin-firewall.ps1", "close", "3724,8085"]
firewall_status = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "C:/wowadmin/tools/wowadmin-firewall.ps1", "status", "3724,8085"]
```

If LAN players still cannot connect while the card says open, look for a
*block* rule for realmd or mangosd: Windows creates one when its "allow this
app?" prompt is cancelled, and block rules win over allow rules. The LAN
subnet on Windows comes from PowerShell (`Get-NetIPAddress`).

## Accounts: export and import

The Accounts card saves an account and its characters to one `.wowacct` file,
and loads such a file onto this realm or another. Each option has a **?**
next to it that explains it. Turn it on with a `[transfer]` section; see
`examples/cmangos-classic.toml`.

**CMaNGOS Classic only.** It uses CMaNGOS's `pdump` format and its SRP6
columns (`account.s`, `account.v`). Before doing anything it checks the
database for them and for `character_db_version`; on AzerothCore,
TrinityCore or anything else missing them, the card shows why and stays
disabled. CMaNGOS TBC/WotLK pass that check but are untested; their dumps
carry extra tables, which `[transfer] extra_dump_tables` would have to list.

- **What is in the file:** the account (name, password hash, GM level, email,
  join date) and, for each character, the core's own `pdump write` output:
  items, bags, bank, pets, quests, spells, reputation, mail. The password
  itself is never in it. Guild membership, friends, instance saves and
  playerbot settings are not carried over.
- **Importing** uses `pdump load`, which gives every character, item, pet and
  mail a new id, so nothing already on the realm is overwritten.
- **When the account already exists.** With the same password hash it is the
  same account, and the characters are simply added. With a different one
  you choose:
  - **Import under a new name**: a separate account. It needs a new password,
    because CMaNGOS derives the stored verifier from name *and* password.
  - **Add to the existing account**: it keeps its own password and characters.
  - **Overwrite**: its characters are deleted and it takes the imported
    password and GM level. The panel exports it to a backup file first, and
    you have to type the account name to confirm.
- **A character name already taken** can be renamed in the dialog; left empty,
  the game asks the player for a new name at the next login.
- Limits: the world server must be running from this panel (pdump is a console
  command), the characters involved must be logged out, and an account holds
  at most 10 characters. Bot accounts are never exported.

From a terminal, while the panel runs:

```bash
./app.py --export ALICE --out ~/alice.wowacct
./app.py --import ~/alice.wowacct                    # asks on a clash
./app.py --import ~/alice.wowacct --mode new --as ALICE2
./app.py --import ~/alice.wowacct --only Brightblade --rename Brightblade=Dawnblade
```

An import file is checked line by line before the core sees it: only the
`INSERT`s into character tables and the single version guard a real dump
contains are accepted, and anything else is refused. Even so, import only
files you trust.

## Security

**The panel has no authentication.** Anyone who can reach it can start and
stop your servers, edit the config files you listed, and type anything into
your world console. It therefore binds `127.0.0.1` and refuses any other
address unless you explicitly set `allow_remote_without_auth = true`.

To use it from another machine, tunnel rather than expose it:

```bash
ssh -N -L 8090:127.0.0.1:8090 you@your-server
```

Every POST must be `application/json`. A page on another site can make your
browser send a form or plain-text POST to `127.0.0.1`. A JSON body needs a
CORS preflight, which the panel never answers, so only its own page gets
through.

The firewall helper's sudo rule means anything running as your user can open
the listed ports to your LAN, and close them. It cannot open other ports or
other networks.

Two more things the panel does carefully: the browser never sends a filesystem
path (it sends a *name*, which the server looks up in your config, so there is
nothing to traverse), and a database password is passed to the client through
`MYSQL_PWD` rather than on the command line where any user on the box could
read it out of `/proc`. Better still, use a `--defaults-file` that only you
can read and keep the password out of the config altogether.

## Troubleshooting

**"cannot listen on 127.0.0.1:8090"** — another panel is already there. Change
`[app].port` or stop the other one.

**A server sits on "starting" forever** — its `ready_pattern` never matched or
its `ready_port` never opened. Watch its console tab: the server itself is
usually saying why. The process keeps running either way; only the badge is
wrong.

**"not executable: …"** — run `./run.sh --print-config` and check the resolved
path. A `${var}` left literal in the output is an undefined variable.

**The roster is empty but the server is up** — your SQL does not match your
schema. The exact client error is shown in the panel where the table would be.

**A server shows "stopped" although it is running** — you started it outside
the panel and `psutil` is not installed. That is the one feature that needs it.

## Developing

`python3 tests/smoke.py` (or `py -3 tests\smoke.py`) starts a panel against a stand-in server in a
temporary directory and exercises every endpoint — start, readiness, console,
config editor, graceful stop — once with bots configured and once without.
It also kills the panel mid-run and checks a new one takes over the running
servers and their console, that a server without a console is stopped
politely (SIGTERM, or Ctrl+Break through the holder on Windows), and on
Windows that a world server blocked at shutdown is nudged free. It runs on
Linux and Windows and needs no realm and no database. Run it before sending a change; a panel that
prints its banner can still fail on the first request.

`python3 tests/tmux_smoke.py` does the same for terminal mode, on a private
tmux server that can't touch your own sessions: ordered start with retries,
console and signal stops, servers running outside the session, and the
control window's keys. It needs `tmux`.

## Part of the Local Classic WoW set

wowadmin works with many cores (see [Who this is for](#who-this-is-for)),
but it is also one piece of the Local Classic WoW realm, whose repositories
are built and tested as one set:

| Repository | Role |
| --- | --- |
| [local-classic-wow-server](https://github.com/nzkritik/local-classic-wow-server) | The realm: SQL, config, tools, packaging; pins the next three as submodules |
| [mangos-classic](https://github.com/nzkritik/mangos-classic) (branch `custom`) | CMaNGOS Classic core with this realm's commits |
| [playerbots](https://github.com/nzkritik/playerbots) (branch `custom`) | CMaNGOS PlayerBots with this realm's commits |
| [cmangos/classic-db](https://github.com/cmangos/classic-db) | Stock world database, at the pinned commit |
| [wowadmin](https://github.com/nzkritik/wowadmin) | Server control panel; account export/import |
| [wowsite](https://github.com/nzkritik/wowsite) | Realm website: sign-up and account page |
| [wowlauncher](https://github.com/nzkritik/wowlauncher) | Client launcher |

The tested combination is the realm repository at a release tag, with the
core, PlayerBots and world-database commits that tag pins, and the latest
commit of wowadmin, wowsite and wowlauncher. Other combinations (upstream
CMaNGOS or PlayerBots, another branch, a different world-database revision,
older tools) may not compile, may fail the database updates, or may behave
differently. Mix them at your own risk.

This set is wowadmin's supported setup. For [account export and
import](#accounts-export-and-import), use matching versions on both realms: a
character dump only loads into a core with the same character database
version.

## Contributing

The focus is the Local Classic WoW realm. Fixes to the profiles for other
cores are welcome, especially tested ones: say in the header which core,
version and install layout you ran it against. Support for other cores
beyond the profiles is not planned.

## Licence

MIT — see [LICENSE](LICENSE).

Not affiliated with or endorsed by Blizzard Entertainment, nor by any
emulator project. World of Warcraft is a trademark of Blizzard Entertainment.
