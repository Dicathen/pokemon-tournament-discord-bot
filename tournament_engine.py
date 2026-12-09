"""Transactional tournament rules. No Discord dependency; all lookups use SQLite."""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import sqlite3
from collections import Counter
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from roster import RegisteredTeam, showdown_id, species_family
from tournament_errors import RuleError
from tournament_trades import TradeStoreMixin

ROOT = Path(__file__).resolve().parent
DEFAULT_DATABASE = ROOT / 'tournament.db'
OFFSEASON_SNAPSHOT = ROOT / 'data' / 'offseason_7_5_test.sqlite3'
TYPES = set('Normal Fire Water Electric Grass Ice Fighting Poison Ground Flying Psychic Bug Rock Ghost Dragon Dark Steel Fairy'.split())


def utcnow():
    return datetime.now(timezone.utc)


def parse_showdown_usernames(value):
    """Accept comma/newline-separated accounts; accounts may belong to other teams."""
    values = re.split(r'[,\r\n]+', value) if isinstance(value, str) else value
    names, seen = [], set()
    for raw in values:
        name = raw.strip()
        if not name:
            continue
        key = showdown_id(name)
        if not key or '|' in name or any(ord(c) < 32 for c in name):
            raise RuleError('Enter valid Showdown usernames separated by commas or newlines.')
        if key not in seen:
            names.append(name)
            seen.add(key)
    if not names:
        raise RuleError('Enter at least one Showdown username.')
    return names


def team_usernames(team):
    return json.loads(team['showdown_usernames']) or [team['pokemon_showdown_username']]


def parse_board(text, manual=False):
    rows, ids, names = [], set(), set()
    for number, line in enumerate(text.lstrip('\ufeff').splitlines(), 1):
        if not line.strip():
            continue
        match = re.fullmatch(r'\s*\(\(([^()]*(?:\),\([^()]*)*)\)\)\s*', line)
        if not match:
            raise RuleError(f'Board line {number}: expected ((dex),(name),(type),(type),(cost),(tera)).')
        cells = [x.strip() for x in match[1].split('),(')]
        if len(cells) != (4 if manual else 6):
            raise RuleError(f'Board line {number}: wrong number of fields.')
        dex, name, primary, secondary = cells[:4]
        if not re.fullmatch(r'\d+\.\d+', dex) or not name or len(name) > 100:
            raise RuleError(f'Board line {number}: invalid dex ID or name.')
        primary = primary.title()
        secondary = None if secondary.lower() in ('none','null','-','') else secondary.title()
        if primary not in TYPES or (secondary and secondary not in TYPES):
            raise RuleError(f'Board line {number}: invalid Pokemon type.')
        try:
            cost = 0 if manual else int(cells[4])
            tera = None if manual or cells[5].lower() in ('-','none','null','') else int(cells[5])
            if cost < 0 or (tera is not None and tera < 0):
                raise ValueError
        except ValueError:
            raise RuleError(f'Board line {number}: costs must be nonnegative integers.') from None
        if dex in ids or name.casefold() in names:
            raise RuleError(f'Board line {number}: duplicate dex ID or Pokemon name.')
        ids.add(dex)
        names.add(name.casefold())
        rows.append((dex, name, primary, secondary, cost, tera))
    if not rows:
        raise RuleError('The draft board is empty.')
    return rows


def round_robin(entries, count, rng):
    """Circle method: every pair and every odd-team bye once per cycle."""
    result = []
    while len(result) < count:
        ring = list(entries)
        rng.shuffle(ring)
        if len(ring) % 2:
            ring.append(None)
        cycle = []
        for _ in range(len(ring)-1):
            pairs, byes = [], []
            for a, b in zip(ring[:len(ring)//2], reversed(ring[len(ring)//2:])):
                if a is None or b is None:
                    byes.append(b if a is None else a)
                else:
                    pairs.append((a,b))
            cycle.append((pairs,byes))
            ring = [ring[0], ring[-1], *ring[1:-1]]
        rng.shuffle(cycle)
        result.extend(cycle)
    return result[:count]


def validate_schedule(entries, rounds):
    for i, (pairs, byes) in enumerate(rounds,1):
        flat = [t for pair in pairs for t in pair] + list(byes)
        if len(flat) != len(set(flat)) or set(flat) != set(entries):
            raise RuleError(f'Round {i}: each tournament team must appear exactly once, in a match or bye.')


def make_schedule(entries, count, mode, divisions=None, rng=None):
    rng = rng or random.SystemRandom()
    if mode == 'avoid_repeats':
        return round_robin(entries,count,rng)
    if mode == 'random':
        return [round_robin(entries,1,rng)[0] for _ in range(count)]
    if mode != 'divisional':
        raise RuleError('Unknown schedule mode.')
    groups = {}
    for t in entries:
        groups.setdefault((divisions or {}).get(t), []).append(t)
    sizes = [len(g) for g in groups.values()]
    if None in groups or len(groups) not in (2,4,6,8) or max(sizes)-min(sizes)>1:
        raise RuleError('Divisions must be complete, nonempty and balanced, with 2, 4, 6 or 8 groups.')
    # Maximum-cardinality pairings, then minimize repeated pairings and byes.
    # A bounded randomized greedy search avoids exponential work for large leagues.
    history, bye_counts, result = Counter(), Counter(), []
    for number in range(1,count+1):
        best = None
        for _ in range(300):
            todo = list(entries)
            rng.shuffle(todo)
            pairs, byes = [], []
            while todo:
                a = todo.pop()
                candidates = [b for b in todo if (divisions[a] == divisions[b]) == (number%2 == 1)]
                if not candidates:
                    byes.append(a)
                    continue
                rng.shuffle(candidates)
                b = min(candidates,key=lambda b:history[tuple(sorted((a,b)))])
                todo.remove(b)
                pairs.append((a,b))
            score = (len(byes),sum(history[tuple(sorted(p))] for p in pairs),sum(bye_counts[x] for x in byes))
            if best is None or score < best[0]:
                best = (score,pairs,byes)
        _, pairs, byes = best
        history.update(tuple(sorted(p)) for p in pairs)
        bye_counts.update(byes)
        result.append((pairs,byes))
    return result


class TournamentStore(TradeStoreMixin):
    def __init__(self, path=None):
        self.path = str(path or DEFAULT_DATABASE)

    @contextmanager
    def db(self, write=False):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute('PRAGMA foreign_keys=ON')
        try:
            if write:
                db.execute('BEGIN IMMEDIATE')
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    def _install_default_snapshot(self, path):
        if path.resolve() != DEFAULT_DATABASE or path.exists() or not OFFSEASON_SNAPSHOT.is_file():
            return

        with NamedTemporaryFile(dir=path.parent, prefix=".tournament-seed-", delete=False) as temporary:
            temporary_path = Path(temporary.name)
        try:
            shutil.copyfile(OFFSEASON_SNAPSHOT, temporary_path)
            # Publish the complete copy atomically, including when two processes start together.
            try:
                os.link(temporary_path, path)
            except FileExistsError:
                pass
        finally:
            temporary_path.unlink(missing_ok=True)

    def initialize(self):
        path = Path(self.path)
        path.parent.mkdir(parents=True, exist_ok=True)
        self._install_default_snapshot(path)
        with self.db() as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE name='teams'").fetchone():
                if 'team_id' not in {r[1] for r in db.execute('PRAGMA table_info(teams)')}:
                    raise RuleError('This is the legacy database. Use a separate TOURNAMENT_DATABASE_PATH.')
            db.execute('PRAGMA journal_mode=WAL')
            db.executescript((ROOT/'schema.sql').read_text(encoding='utf-8'))
            # Rebuild old teams tables to remove username and owner UNIQUE constraints.
            # Disable foreign keys outside the transaction; IDs and all children survive.
            db.execute('PRAGMA foreign_keys=OFF')
            db.execute('BEGIN IMMEDIATE')
            if 'deleted_at' not in {r[1] for r in db.execute('PRAGMA table_info(teams)')}:
                db.execute('''CREATE TABLE teams_upgrade (
                    team_id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, discord_user_id TEXT NOT NULL,
                    team_name TEXT NOT NULL COLLATE NOCASE, logo_file_key TEXT,
                    pokemon_showdown_username TEXT NOT NULL, showdown_id TEXT NOT NULL,
                    showdown_usernames TEXT NOT NULL DEFAULT '[]', deleted_at TEXT,
                    UNIQUE(guild_id,team_name))''')
                for row in db.execute('SELECT * FROM teams').fetchall():
                    usernames=row['showdown_usernames'] if 'showdown_usernames' in row.keys() else json.dumps([row['pokemon_showdown_username']])
                    db.execute('INSERT INTO teams_upgrade VALUES(?,?,?,?,?,?,?,?,NULL)',
                        (row['team_id'],row['guild_id'],row['discord_user_id'],row['team_name'],row['logo_file_key'],
                         row['pokemon_showdown_username'],row['showdown_id'],usernames))
                db.execute('DROP TABLE teams')
                db.execute('ALTER TABLE teams_upgrade RENAME TO teams')
            if 'trade_limit' not in {r[1] for r in db.execute('PRAGMA table_info(tournaments)')}:
                db.execute('ALTER TABLE tournaments ADD COLUMN trade_limit INTEGER CHECK(trade_limit IS NULL OR trade_limit>=0)')
            if 'draft_turn_minutes' not in {r[1] for r in db.execute('PRAGMA table_info(tournaments)')}:
                db.execute('ALTER TABLE tournaments ADD COLUMN draft_turn_minutes INTEGER NOT NULL DEFAULT 3 CHECK(draft_turn_minutes BETWEEN 1 AND 5)')
            if 'mention_user_id' not in {r[1] for r in db.execute('PRAGMA table_info(announcements)')}:
                db.execute('ALTER TABLE announcements ADD COLUMN mention_user_id TEXT')
            if 'roster_revision' not in {r[1] for r in db.execute('PRAGMA table_info(tournament_teams)')}:
                db.execute('ALTER TABLE tournament_teams ADD COLUMN roster_revision INTEGER NOT NULL DEFAULT 0')
            db.execute('INSERT OR IGNORE INTO schema_version VALUES(2)')
            db.execute('INSERT OR IGNORE INTO schema_version VALUES(3)')
            db.execute('INSERT OR IGNORE INTO schema_version VALUES(4)')
            db.execute('INSERT OR IGNORE INTO schema_version VALUES(5)')
            # Keep externally referenced IDs unique even after hard deletions.
            for table,key in (('tournaments','tournament_id'),('trades','trade_id')):
                maximum=db.execute(f'SELECT COALESCE(MAX({key}),0) FROM {table}').fetchone()[0]
                db.execute('''INSERT INTO id_counters VALUES(?,?) ON CONFLICT(entity)
                    DO UPDATE SET last_id=MAX(last_id,excluded.last_id)''',(table,maximum))
            db.execute('INSERT OR IGNORE INTO schema_version VALUES(6)')
            for filename,manual in [('pokemon_draft_board.txt',False),('full pokemon draft board.txt',True)]:
                for dex,name,primary,secondary,cost,tera in parse_board((ROOT/filename).read_text(encoding='utf-8-sig'),manual):
                    db.execute('INSERT OR IGNORE INTO pokemon VALUES(?,?,?,?)',(name.casefold(),name,primary,secondary))
            if db.execute('PRAGMA foreign_key_check').fetchone():
                raise RuleError('Database migration failed its foreign-key check.')
            db.commit()
            db.execute('PRAGMA foreign_keys=ON')

    def query(self, sql, params=()):
        with self.db() as db:
            return [dict(r) for r in db.execute(sql,params)]

    def teams(self,guild):
        return self.query('SELECT * FROM teams WHERE guild_id=? AND deleted_at IS NULL ORDER BY team_name',(str(guild),))

    def tournaments(self,guild,statuses=None):
        rows = self.query('SELECT * FROM tournaments WHERE guild_id=? ORDER BY tournament_id DESC',(str(guild),))
        return [r for r in rows if statuses is None or r['status'] in statuses]

    def tournament(self,db,tid,guild):
        t = db.execute('SELECT * FROM tournaments WHERE tournament_id=? AND guild_id=?',(tid,str(guild))).fetchone()
        if not t:
            raise RuleError('Tournament not found in this server.')
        return t

    def _next_id(self,db,table):
        key={'tournaments':'tournament_id','trades':'trade_id'}[table]
        maximum=db.execute(f'SELECT COALESCE(MAX({key}),0) FROM {table}').fetchone()[0]
        db.execute('''INSERT INTO id_counters VALUES(?,?) ON CONFLICT(entity)
            DO UPDATE SET last_id=MAX(last_id,excluded.last_id-1)+1''',(table,maximum+1))
        return db.execute('SELECT last_id FROM id_counters WHERE entity=?',(table,)).fetchone()[0]

    def delete_tournament(self,tid,guild):
        with self.db(True) as db:
            tournament=dict(self.tournament(db,tid,guild))
            # Preserve high-water marks for older databases and externally inserted rows.
            for table,key in (('tournaments','tournament_id'),('trades','trade_id')):
                maximum=db.execute(f'SELECT COALESCE(MAX({key}),0) FROM {table}').fetchone()[0]
                db.execute('''INSERT INTO id_counters VALUES(?,?) ON CONFLICT(entity)
                    DO UPDATE SET last_id=MAX(last_id,excluded.last_id)''',(table,maximum))
            db.execute('UPDATE tournaments SET champion_entry_id=NULL WHERE tournament_id=?',(tid,))
            for table in ('trade_items','trade_participants'):
                db.execute(f'DELETE FROM {table} WHERE trade_id IN (SELECT trade_id FROM trades WHERE tournament_id=?)',(tid,))
            db.execute('DELETE FROM trades WHERE tournament_id=?',(tid,))
            db.execute('''DELETE FROM battle_audit WHERE battle_id IN
                (SELECT battle_id FROM battles JOIN rounds USING(round_id) WHERE tournament_id=?)''',(tid,))
            # Battle Pokemon statistics cascade with their battle.
            db.execute('DELETE FROM battles WHERE round_id IN (SELECT round_id FROM rounds WHERE tournament_id=?)',(tid,))
            db.execute('DELETE FROM round_byes WHERE round_id IN (SELECT round_id FROM rounds WHERE tournament_id=?)',(tid,))
            db.execute('DELETE FROM rounds WHERE tournament_id=?',(tid,))
            db.execute('''DELETE FROM tournament_roster WHERE tournament_team_id IN
                (SELECT tournament_team_id FROM tournament_teams WHERE tournament_id=?)''',(tid,))
            db.execute('DELETE FROM tournament_teams WHERE tournament_id=?',(tid,))
            db.execute('DELETE FROM announcements WHERE tournament_id=?',(tid,))
            # The tournament-specific point board cascades with its tournament.
            db.execute('DELETE FROM tournaments WHERE tournament_id=?',(tid,))
            return tournament

    def add_team(self,guild,user,name,showdown,logo=None):
        name, names = self._team_details(name,showdown)
        with self.db(True) as db:
            try:
                return db.execute('INSERT INTO teams(guild_id,discord_user_id,team_name,pokemon_showdown_username,showdown_id,logo_file_key,showdown_usernames) VALUES(?,?,?,?,?,?,?)',
                    (str(guild),str(user),name,names[0],showdown_id(names[0]),logo,json.dumps(names))).lastrowid
            except sqlite3.IntegrityError:
                raise RuleError('That team name is already registered in this server (including deleted teams).') from None

    @staticmethod
    def _team_details(name,showdown):
        name=name.strip()
        if not name or len(name)>80 or ',' in name or any(ord(c)<32 for c in name):
            raise RuleError('Use a team name of 1–80 characters without commas/newlines.')
        return name,parse_showdown_usernames(showdown)

    def update_team(self,guild,team_id,user,name,showdown,logo=None,*,expected=None,actor=None,is_admin=False):
        name,names=self._team_details(name,showdown)
        with self.db(True) as db:
            old=db.execute('SELECT * FROM teams WHERE guild_id=? AND team_id=? AND deleted_at IS NULL',(str(guild),team_id)).fetchone()
            if not old:
                raise RuleError('Team not found in this server.')
            if expected is not None and dict(old)!=dict(expected):
                raise RuleError('This team changed while you were editing. Run /edit_team again.')
            if old['discord_user_id']!=str(user) and actor is not None and str(actor)!=old['discord_user_id'] and not is_admin:
                raise RuleError('Only the team owner or a Discord administrator can change its owner.')
            try:
                db.execute('''UPDATE teams SET discord_user_id=?,team_name=?,pokemon_showdown_username=?,
                    showdown_id=?,showdown_usernames=?,logo_file_key=? WHERE team_id=?''',
                    (str(user),name,names[0],showdown_id(names[0]),json.dumps(names),logo,team_id))
            except sqlite3.IntegrityError:
                raise RuleError('That team name is already registered in this server (including deleted teams).') from None
            if old['discord_user_id']!=str(user):
                db.execute('UPDATE tournament_teams SET roster_revision=roster_revision+1 WHERE team_id=?',(team_id,))
                # Offers address a specific owner, so ownership changes invalidate them.
                offers=db.execute('''SELECT tr.trade_id,tr.tournament_id FROM trades tr
                    WHERE tr.status='pending' AND (tr.proposer_entry_id IN
                    (SELECT tournament_team_id FROM tournament_teams WHERE team_id=?) OR tr.recipient_entry_id IN
                    (SELECT tournament_team_id FROM tournament_teams WHERE team_id=?))''',(team_id,team_id)).fetchall()
                for offer in offers:
                    db.execute("UPDATE trades SET status='invalid',reason='Team owner changed',resolved_at=? WHERE trade_id=?",
                        (utcnow().isoformat(),offer['trade_id']))
                    self._announce(db,offer['tournament_id'],f"Trade #{offer['trade_id']} invalidated because a team owner changed.")

    def delete_team(self,guild,team_id,actor,*,is_admin=False):
        with self.db(True) as db:
            team=db.execute('SELECT * FROM teams WHERE guild_id=? AND team_id=? AND deleted_at IS NULL',
                (str(guild),team_id)).fetchone()
            if not team:
                raise RuleError('Team not found in this server.')
            if str(actor)!=team['discord_user_id'] and not is_admin:
                raise RuleError('Only the team owner or a Discord administrator can delete this team.')
            active=db.execute('''SELECT t.name FROM tournament_teams e JOIN tournaments t USING(tournament_id)
                WHERE e.team_id=? AND t.status<>'complete' LIMIT 1''',(team_id,)).fetchone()
            if active:
                raise RuleError(f"This team is in unfinished tournament {active['name']}. It cannot be deleted until that tournament finishes.")
            # Retain the stable identity and all historical foreign keys. Names stay reserved.
            db.execute('UPDATE teams SET deleted_at=? WHERE team_id=?',(utcnow().isoformat(),team_id))
            return dict(team)

    def create(self,guild,channel,*,name,team_ids,round_count,draft_format,board,points=None,
               minimum=6,maximum=12,mode='avoid_repeats',divisions=None,manual_schedule=None,
               finals='winners',finals_size=4,wildcards=0,trade_limit=None):
        self.validate_trade_limit(trade_limit)
        if not name.strip() or len(name)>80 or not 1<=round_count<=365:
            raise RuleError('Provide a tournament name (up to 80 characters) and 1–365 rounds.')
        if len(team_ids)<2 or len(set(team_ids))!=len(team_ids):
            raise RuleError('Choose at least two distinct registered teams.')
        if not 1<=minimum<=maximum<=30 or draft_format not in ('point','manual'):
            raise RuleError('Roster limits must satisfy 1 <= minimum <= maximum <= 30.')
        if draft_format=='point' and (points is None or points<=0):
            raise RuleError('Point drafts require a positive team budget.')
        if finals not in ('winners','redemption','divisional'):
            raise RuleError('Invalid finals format.')
        if finals=='winners' and (finals_size not in (2,4,6) or finals_size>len(team_ids)):
            raise RuleError('Winners finals need 2, 4 or 6 entrants, no more than the tournament has.')
        if finals=='redemption' and (finals_size not in (1,3,5) or finals_size>=len(team_ids)):
            raise RuleError('Redemption reserves 1, 3 or 5 places; at least one other team must compete.')
        if finals=='divisional' and (mode!='divisional' or wildcards not in (0,2,4)):
            raise RuleError('Division finals require a divisional schedule and 0, 2 or 4 wildcards.')
        if mode=='divisional' and finals!='divisional':
            raise RuleError('Divisional schedules use divisional finals.')
        if len(board)<len(team_ids)*minimum:
            raise RuleError('The board needs enough unique Pokemon to fill every minimum roster.')
        if draft_format=='point' and sum(sorted(r[4] for r in board)[:minimum])>points:
            raise RuleError('The budget cannot buy a minimum roster on this board.')
        schedule = manual_schedule if mode=='manual' else make_schedule(team_ids,round_count,mode,divisions)
        if not schedule or len(schedule)!=round_count:
            raise RuleError('Provide exactly the requested number of rounds.')
        validate_schedule(team_ids,schedule)
        if finals=='divisional' and len(set(divisions.values()))+wildcards>len(team_ids):
            raise RuleError('There are not enough teams for the requested wildcards.')
        with self.db(True) as db:
            registered={r[0] for r in db.execute('SELECT team_id FROM teams WHERE guild_id=? AND deleted_at IS NULL',(str(guild),))}
            if not set(team_ids)<=registered:
                raise RuleError('Invalid registered team entered.')
            try:
                tid=self._next_id(db,'tournaments')
                db.execute('''INSERT INTO tournaments(tournament_id,guild_id,name,status,draft_format,points_per_team,schedule,
                    total_rounds,min_roster,max_roster,finals_format,finals_size,wildcards,announcement_channel_id,trade_limit)
                    VALUES(?,?,?,'pending_draft',?,?,?,?,?,?,?,?,?,?,?)''',
                    (tid,str(guild),name.strip(),draft_format,points if draft_format=='point' else None,mode,round_count,
                     minimum,maximum,finals,finals_size,wildcards,str(channel),trade_limit))
            except sqlite3.IntegrityError:
                raise RuleError('That tournament name already exists in this server.') from None
            entry={}
            for pos,team in enumerate(team_ids):
                entry[team]=db.execute('INSERT INTO tournament_teams(tournament_id,team_id,draft_position,division,seed_lottery) VALUES(?,?,?,?,?)',
                    (tid,team,pos,(divisions or {}).get(team),random.random())).lastrowid
            for dex,pname,primary,secondary,cost,tera in board:
                # Supplied boards disagree on decimal form numbers (e.g. Rotom-Wash).
                # Catalog identity is a name key; preserve each source dex on its board.
                pid=pname.casefold()
                existing=db.execute('SELECT * FROM pokemon WHERE pokemon_id=? OR name=?',(pid,pname)).fetchall()
                if existing and any((r['pokemon_id'],r['name'].casefold(),r['primary_type'],r['secondary_type']) != (pid,pname.casefold(),primary,secondary) for r in existing):
                    raise RuleError(f'Board identity/type conflict for {pname} ({dex}); existing catalog entries cannot be changed by a board.')
                db.execute('INSERT OR IGNORE INTO pokemon VALUES(?,?,?,?)',(pid,pname,primary,secondary))
                db.execute('INSERT INTO tournament_pokemon_costs VALUES(?,?,?,?,?)',(tid,pid,cost,tera,dex))
            for number,(pairs,byes) in enumerate(schedule,1):
                self._round(db,tid,number,[(entry[a],entry[b]) for a,b in pairs],[entry[a] for a in byes])
            self._announce(db,tid,f'Tournament created: {name}\nTeams: '+', '.join(db.execute('SELECT team_name FROM teams WHERE team_id=?',(x,)).fetchone()[0] for x in team_ids)
                +f'\nDraft: {draft_format}'+(f' ({points} points per team)' if draft_format=='point' else '')
                +f"\nTrade-point limit per team: {trade_limit if trade_limit is not None else 'unlimited'}."
                +f'\nSchedule: {mode}. Use /start_draft when ready.')
            return tid

    def _round(self,db,tid,number,pairs,byes=(),phase='regular'):
        rid=db.execute('INSERT INTO rounds(tournament_id,round_number,name,phase) VALUES(?,?,?,?)',(tid,number,f'{phase.title()} {number}',phase)).lastrowid
        db.executemany('INSERT INTO battles(round_id,team_a_entry_id,team_b_entry_id) VALUES(?,?,?)',[(rid,a,b) for a,b in pairs])
        db.executemany('INSERT INTO round_byes VALUES(?,?)',[(rid,a) for a in byes])
        return rid

    def _announce(self,db,tid,text,mention_user_id=None):
        db.execute('INSERT INTO announcements(tournament_id,content,mention_user_id) VALUES(?,?,?)',(tid,text,mention_user_id))

    def _entries(self,db,tid):
        return db.execute('SELECT e.*,t.* FROM tournament_teams e JOIN teams t USING(team_id) WHERE tournament_id=? ORDER BY draft_position',(tid,)).fetchall()

    def entries(self,tid,guild):
        with self.db() as db:
            self.tournament(db,tid,guild)
            return [dict(r) for r in self._entries(db,tid)]

    def start_draft(self,tid,guild,now=None,*,countdown_minutes=1,turn_minutes=3):
        if type(countdown_minutes) is not int or countdown_minutes not in range(6):
            raise RuleError('Choose a countdown from 1 to 5 minutes, or no countdown.')
        if type(turn_minutes) is not int or turn_minutes not in range(1,6):
            raise RuleError('Choose a turn length from 1 to 5 minutes.')
        now=now or utcnow()
        with self.db(True) as db:
            t=self.tournament(db,tid,guild)
            if t['status']!='pending_draft':
                raise RuleError('This tournament is not awaiting its draft.')
            if db.execute("SELECT 1 FROM tournaments WHERE status='drafting'").fetchone():
                raise RuleError('Only one draft can run at a time.')
            starts_at=now+timedelta(minutes=countdown_minutes)
            db.execute("UPDATE tournaments SET status='drafting',draft_starts_at=?,draft_deadline=?,draft_turn_minutes=? WHERE tournament_id=?",
                (starts_at.isoformat() if countdown_minutes else None,starts_at.isoformat(),turn_minutes,tid))
            order=', '.join(e['team_name'] for e in self._entries(db,tid))
            timing=f"starts in {countdown_minutes} minute{'s' if countdown_minutes!=1 else ''}" if countdown_minutes else 'starts now'
            self._announce(db,tid,f"{t['name']} draft {timing}. Snake order: {order}.\nBudget: {t['points_per_team'] if t['draft_format']=='point' else 'points disabled'}. {turn_minutes} minute(s) per turn; timed-out turns are skipped, not auto-picked.")
            if countdown_minutes==0:
                self._advance_draft(db,tid,now)

    def _turn(self,db,t):
        entries=self._entries(db,t['tournament_id'])
        n=len(entries)
        cursor=t['draft_cursor']
        for _ in range(2*n):
            lap,pos=divmod(cursor,n)
            entry=entries[pos if lap%2==0 else n-1-pos]
            if not entry['draft_done']:
                return entry,cursor
            cursor+=1
        return None,cursor

    def _advance_draft(self,db,tid,now):
        t=db.execute('SELECT * FROM tournaments WHERE tournament_id=?',(tid,)).fetchone()
        entry,cursor=self._turn(db,t)
        if entry is None:
            db.execute("UPDATE tournaments SET status='ready',draft_deadline=NULL WHERE tournament_id=?",(tid,))
            self._announce(db,tid,f"Drafting for {t['name']} has concluded. Use /start_tournament.")
        else:
            db.execute('UPDATE tournaments SET draft_cursor=?,draft_deadline=?,draft_starts_at=NULL WHERE tournament_id=?',
                (cursor,(now+timedelta(minutes=t['draft_turn_minutes'])).isoformat(),tid))
            roster=db.execute('''SELECT r.paid_cost,r.with_tera,p.name FROM tournament_roster r
                JOIN pokemon p USING(pokemon_id) WHERE tournament_team_id=? AND is_active=1 ORDER BY roster_id''',
                (entry['tournament_team_id'],)).fetchall()
            remaining=t['points_per_team']-sum(p['paid_cost'] for p in roster) if t['draft_format']=='point' else 'disabled (manual draft)'
            names=', '.join(p['name']+(' (Tera)' if p['with_tera'] else '') for p in roster) or 'None yet'
            self._announce(db,tid,f"{entry['team_name']} is up to draft! {t['draft_turn_minutes']} minute(s) remaining."
                +f"\nPoints remaining: {remaining}\nPokemon: {len(roster)} | Minimum: {t['min_roster']} | Maximum: {t['max_roster']}"
                +f"\nCurrent roster: {names}\n/draft_pokemon, /draft_done, /lookup_pokemon, /lookup_board",
                mention_user_id=entry['discord_user_id'])

    def draft_context(self,guild,user):
        with self.db() as db:
            t=db.execute("SELECT * FROM tournaments WHERE guild_id=? AND status='drafting'",(str(guild),)).fetchone()
            if not t:
                raise RuleError('There is no active draft in this server.')
            owned=[e for e in self._entries(db,t['tournament_id']) if e['discord_user_id']==str(user)]
            current,_=self._turn(db,t)
            entry=current if current and current['discord_user_id']==str(user) else next(iter(owned),None)
            if not entry:
                raise RuleError('Your team is not in the active draft.')
            return dict(t),dict(entry)

    def roster(self,entry_id):
        return self.query('SELECT r.*,p.name,p.primary_type,p.secondary_type FROM tournament_roster r JOIN pokemon p USING(pokemon_id) WHERE tournament_team_id=? AND is_active=1 ORDER BY roster_id',(entry_id,))

    def draft(self,tid,guild,user,pokemon,tera=False,now=None,expected_cursor=None,team_id=None):
        now=now or utcnow()
        with self.db(True) as db:
            t=self.tournament(db,tid,guild)
            if t['status']!='drafting' or t['draft_starts_at']:
                raise RuleError('The draft is not ready for a pick yet.')
            e,cursor=self._turn(db,t)
            if not e or e['discord_user_id']!=str(user):
                raise RuleError('It is not your turn.')
            if team_id is not None and e['team_id']!=team_id:
                raise RuleError('It is no longer this team’s turn. Run /draft_pokemon again.')
            if expected_cursor is not None and expected_cursor!=cursor:
                raise RuleError('This confirmation is from a previous turn. Run /draft_pokemon again.')
            if datetime.fromisoformat(t['draft_deadline'])<=now:
                raise RuleError('Your turn expired; wait for the next turn.')
            p=db.execute('SELECT p.*,c.point_cost,c.tera_cost FROM pokemon p JOIN tournament_pokemon_costs c USING(pokemon_id) WHERE c.tournament_id=? AND (p.name=? OR c.dex_entry=?)',(tid,pokemon,pokemon)).fetchone()
            if not p:
                raise RuleError('That Pokemon is not on this tournament board.')
            roster=db.execute('SELECT r.*,p.name FROM tournament_roster r JOIN pokemon p USING(pokemon_id) WHERE tournament_team_id=? AND is_active=1',(e['tournament_team_id'],)).fetchall()
            if len(roster)>=t['max_roster'] or any(species_family(r['name'])==species_family(p['name']) for r in roster):
                raise RuleError('Roster is full or already contains a form of this species.')
            if tera and p['tera_cost'] is None:
                raise RuleError('This Pokemon cannot be drafted with Tera.')
            cost=(p['tera_cost'] if tera else p['point_cost']) if t['draft_format']=='point' else 0
            remaining=(t['points_per_team'] or 0)-sum(r['paid_cost'] for r in roster)-cost
            if t['draft_format']=='point' and remaining<0:
                raise RuleError('Not enough points.')
            if t['draft_format']=='point' and len(roster)+1<t['min_roster']:
                families={species_family(r['name']) for r in roster}|{species_family(p['name'])}
                cheapest={}
                available=db.execute('''SELECT p.name,c.point_cost FROM tournament_pokemon_costs c JOIN pokemon p USING(pokemon_id)
                    WHERE c.tournament_id=? AND c.pokemon_id<>? AND NOT EXISTS
                    (SELECT 1 FROM tournament_roster r JOIN tournament_teams e USING(tournament_team_id)
                     WHERE e.tournament_id=c.tournament_id AND r.pokemon_id=c.pokemon_id AND r.is_active=1)''',(tid,p['pokemon_id']))
                for a in available:
                    family=species_family(a['name'])
                    if family not in families:
                        cheapest[family]=min(cheapest.get(family,a['point_cost']),a['point_cost'])
                needed=t['min_roster']-len(roster)-1
                costs=sorted(cheapest.values())[:needed]
                if len(costs)<needed or sum(costs)>remaining:
                    raise RuleError('This pick would leave too few points or available Pokemon to reach the minimum roster.')
            try:
                db.execute('INSERT INTO tournament_roster(tournament_team_id,pokemon_id,with_tera,paid_cost) VALUES(?,?,?,?)',(e['tournament_team_id'],p['pokemon_id'],int(tera),cost))
            except sqlite3.IntegrityError:
                raise RuleError('That Pokemon has already been drafted.') from None
            self._announce(db,tid,f"{e['team_name']} drafts {p['name']}"+(' with Tera.' if tera else '.'))
            if len(roster)+1==t['max_roster'] or (t['draft_format']=='point' and remaining==0 and len(roster)+1>=t['min_roster']):
                db.execute('UPDATE tournament_teams SET draft_done=1 WHERE tournament_team_id=?',(e['tournament_team_id'],))
                self._announce(db,tid,f"{e['team_name']} has filled out its draft.")
            db.execute('UPDATE tournaments SET draft_cursor=? WHERE tournament_id=?',(cursor+1,tid))
            self._advance_draft(db,tid,now)

    def draft_done(self,tid,guild,user,now=None,team_id=None):
        with self.db(True) as db:
            t=self.tournament(db,tid,guild)
            if t['status']!='drafting':
                raise RuleError('No active draft.')
            owned=[e for e in self._entries(db,tid) if e['discord_user_id']==str(user) and not e['draft_done']
                and (team_id is None or e['team_id']==team_id)]
            current,cursor=self._turn(db,t)
            if team_id is None and current and current['discord_user_id']==str(user):
                owned=[current]
            if len(owned)>1:
                raise RuleError('You have multiple teams still drafting. Use /draft_done on the turn of the team you want to finish.')
            e=next(iter(owned),None)
            if not e:
                raise RuleError('Your team is not drafting.')
            count=db.execute('SELECT COUNT(*) FROM tournament_roster WHERE tournament_team_id=? AND is_active=1',(e['tournament_team_id'],)).fetchone()[0]
            if count<t['min_roster']:
                raise RuleError(f"You need at least {t['min_roster']} Pokemon before finishing.")
            db.execute('UPDATE tournament_teams SET draft_done=1 WHERE tournament_team_id=?',(e['tournament_team_id'],))
            self._announce(db,tid,f"{e['team_name']} has finished its draft.")
            if current['tournament_team_id']==e['tournament_team_id']:
                db.execute('UPDATE tournaments SET draft_cursor=? WHERE tournament_id=?',(cursor+1,tid))
                self._advance_draft(db,tid,now or utcnow())
            return dict(e)

    def board(self,tid,*,name=None,points=None,tera=None,type_name=None):
        return self.query('''SELECT p.*,c.point_cost,c.tera_cost,c.dex_entry,t.team_name AS drafted_by
            FROM tournament_pokemon_costs c JOIN pokemon p USING(pokemon_id)
            LEFT JOIN tournament_roster r ON r.pokemon_id=p.pokemon_id AND r.is_active=1 AND r.tournament_team_id IN
            (SELECT tournament_team_id FROM tournament_teams WHERE tournament_id=c.tournament_id)
            LEFT JOIN tournament_teams e ON e.tournament_team_id=r.tournament_team_id LEFT JOIN teams t ON t.team_id=e.team_id
            WHERE c.tournament_id=? AND (? IS NULL OR p.name=? COLLATE NOCASE OR c.dex_entry=?)
            AND (? IS NULL OR c.point_cost=?) AND (? IS NULL OR c.tera_cost=?)
            AND (? IS NULL OR p.primary_type=? COLLATE NOCASE OR p.secondary_type=? COLLATE NOCASE)
            ORDER BY c.point_cost DESC,p.name''',(tid,name,name,name,points,points,tera,tera,type_name,type_name,type_name))

    def registered_rosters(self,tid,guild):
        result=[]
        for e in self.entries(tid,guild):
            pokemon=[r['name'] for r in self.roster(e['tournament_team_id'])]
            result.extend(RegisteredTeam(e['team_name'],name,pokemon,int(e['discord_user_id']),e['team_id']) for name in team_usernames(e))
        return result

    def battles(self,tid,round_number=None):
        return self.query('''SELECT b.*,r.round_number,r.phase,a.team_name AS team_a,bteam.team_name AS team_b
            FROM battles b JOIN rounds r USING(round_id)
            JOIN tournament_teams ea ON ea.tournament_team_id=b.team_a_entry_id JOIN teams a ON a.team_id=ea.team_id
            JOIN tournament_teams eb ON eb.tournament_team_id=b.team_b_entry_id JOIN teams bteam ON bteam.team_id=eb.team_id
            WHERE r.tournament_id=? AND (? IS NULL OR r.round_number=?) ORDER BY b.battle_id''',(tid,round_number,round_number))

    def parse_scores(self,entry_id,text,battle_id=None):
        roster={r['name'].casefold():r for r in self.roster(entry_id)}
        if battle_id is not None:
            # Traded-away Pokemon remain available when correcting their old battle.
            historical=self.query('''SELECT r.*,p.name FROM battle_pokemon_stats s
                JOIN tournament_roster r USING(roster_id) JOIN pokemon p USING(pokemon_id)
                WHERE s.battle_id=? AND r.tournament_team_id=?''',(battle_id,entry_id))
            roster.update({r['name'].casefold():r for r in historical})
        result={}
        for chunk in text.split(','):
            match=re.fullmatch(r'\s*(.+?)\s*\(\s*(\d+)\s*/\s*([01])\s*\)\s*',chunk)
            if not match or match[1].casefold() not in roster:
                raise RuleError('Use drafted-name(kills/faints), with faints 0 or 1, for every Pokemon brought to battle.')
            r=roster[match[1].casefold()]
            if r['roster_id'] in result or int(match[2])>6:
                raise RuleError('Duplicate Pokemon or invalid kill count.')
            result[r['roster_id']]=(int(match[2]),int(match[3]))
        if not 1<=len(result)<=6:
            raise RuleError('Record all 1–6 Pokemon brought to battle, including unused Pokemon as (0/0).')
        return result

    def score_text(self,battle_id,entry_id):
        rows=self.query('''SELECT p.name,s.kills,s.deaths FROM battle_pokemon_stats s JOIN tournament_roster r USING(roster_id)
            JOIN pokemon p USING(pokemon_id) WHERE s.battle_id=? AND r.tournament_team_id=? ORDER BY r.roster_id''',(battle_id,entry_id))
        return ', '.join(f"{r['name']}({r['kills']}/{r['deaths']})" for r in rows)

    def record(self,tid,guild,battle_id,winner,scores_a,scores_b,actor,*,url=None,log_hash=None,correction=False):
        with self.db(True) as db:
            t=self.tournament(db,tid,guild)
            b=db.execute('SELECT b.*,r.round_number,r.phase FROM battles b JOIN rounds r USING(round_id) WHERE battle_id=? AND tournament_id=?',(battle_id,tid)).fetchone()
            if not b or winner not in (b['team_a_entry_id'],b['team_b_entry_id']):
                raise RuleError('Select a scheduled battle and one of its teams as winner.')
            if not correction and (t['status'] not in ('active','finals') or
                (b['round_number']!=t['current_round'] and not
                 (t['status']=='active' and b['phase']=='regular' and b['round_number']<t['current_round']))):
                raise RuleError('Only the current round or overdue regular-season battles can be recorded.')
            if correction and b['status']!='complete':
                raise RuleError('Only recorded battles can be corrected.')
            if not correction and b['status']=='complete':
                raise RuleError('This battle is already recorded. Use /change_battle.')
            groups=[]
            for entry,stats in ((b['team_a_entry_id'],scores_a),(b['team_b_entry_id'],scores_b)):
                valid={r[0] for r in db.execute('SELECT roster_id FROM tournament_roster WHERE tournament_team_id=?',(entry,))}
                if not 1<=len(stats)<=6 or not set(stats)<=valid or any(type(k)!=int or type(d)!=int or not 0<=k<=6 or d not in (0,1) for k,d in stats.values()):
                    raise RuleError('Each side needs 1–6 distinct roster Pokemon with valid kills/faints.')
                groups.append((sum(v[0] for v in stats.values()),sum(v[1] for v in stats.values())))
            if groups[0][0]>groups[1][1] or groups[1][0]>groups[0][1]:
                raise RuleError('A team cannot have more kills than the opposing team has faints.')
            winner_stats=scores_a if winner==b['team_a_entry_id'] else scores_b
            differential=len(winner_stats)-sum(v[1] for v in winner_stats.values())
            if differential<1:
                raise RuleError('The winner must have at least one surviving Pokemon.')
            regenerate=None
            if correction and (winner!=b['winner_entry_id'] or differential!=b['differential']):
                affects_future=(b['phase']=='regular' and t['status'] in ('finals','complete')) or (b['phase']!='regular' and b['round_number']<t['current_round'] and winner!=b['winner_entry_id'])
                if affects_future:
                    cutoff=b['round_number'] if b['phase']!='regular' else t['total_rounds']
                    descendants=db.execute('''SELECT b.status FROM battles b JOIN rounds r USING(round_id)
                        WHERE r.tournament_id=? AND r.phase<>'regular' AND r.round_number>?''',(tid,cutoff)).fetchall()
                    if any(r['status']=='complete' for r in descendants):
                        raise RuleError('This change would invalidate played finals. Pokemon stats can still be corrected if winner and differential stay unchanged; played descendant results are never erased automatically.')
                    # Rebuild unplayed descendants from the corrected result.
                    db.execute("DELETE FROM battles WHERE round_id IN (SELECT round_id FROM rounds WHERE tournament_id=? AND phase<>'regular' AND round_number>?)",(tid,cutoff))
                    db.execute("DELETE FROM round_byes WHERE round_id IN (SELECT round_id FROM rounds WHERE tournament_id=? AND phase<>'regular' AND round_number>?)",(tid,cutoff))
                    db.execute("DELETE FROM rounds WHERE tournament_id=? AND phase<>'regular' AND round_number>?",(tid,cutoff))
                    regenerate=dict(t)
                    regenerate['current_round']=cutoff
                    if b['phase']!='regular':
                        regenerate['finals_state']=db.execute('SELECT finals_state FROM rounds WHERE round_id=?',(b['round_id'],)).fetchone()[0]
            previous={'battle':dict(b),'stats':[dict(r) for r in db.execute('SELECT * FROM battle_pokemon_stats WHERE battle_id=?',(battle_id,))]}
            db.execute('INSERT INTO battle_audit(battle_id,actor_id,recorded_at,previous_result) VALUES(?,?,?,?)',(battle_id,str(actor),utcnow().isoformat(),json.dumps(previous)))
            try:
                db.execute("UPDATE battles SET winner_entry_id=?,status='complete',differential=?,battle_url=?,log_sha256=? WHERE battle_id=?",(winner,differential,url,log_hash,battle_id))
            except sqlite3.IntegrityError:
                raise RuleError('This replay has already been recorded.') from None
            db.execute('DELETE FROM battle_pokemon_stats WHERE battle_id=?',(battle_id,))
            db.executemany('INSERT INTO battle_pokemon_stats VALUES(?,?,?,?)',[(battle_id,rid,k,d) for stats in (scores_a,scores_b) for rid,(k,d) in stats.items()])
            names={e['tournament_team_id']:e['team_name'] for e in self._entries(db,tid)}
            loser=b['team_b_entry_id'] if winner==b['team_a_entry_id'] else b['team_a_entry_id']
            self._announce(db,tid,f"{'Corrected' if correction else 'Recorded'}: {names[winner]} (+{differential}) vs {names[loser]} (-{differential}).")
            if regenerate:
                if b['phase']=='regular':
                    self._start_finals(db,regenerate)
                else:
                    self._progress_finals(db,regenerate)
            elif t['status']=='complete' and b['phase']=='finals' and b['round_number']==t['current_round']:
                self._champion(db,t,winner)
            elif t['status']=='finals' and b['round_number']==t['current_round']:
                self._progress_finals(db,t)

    def record_replay(self,tid,guild,result,actor,round_number=None):
        from replay_parser import ForfeitedResult
        if isinstance(result,ForfeitedResult):
            raise RuleError('Forfeited replay: use manual /record_battle to enter the result.')
        if not result.winner:
            raise RuleError('A tied replay cannot decide a tournament battle.')
        entries=self.entries(tid,guild)
        by_id={e['team_id']:e for e in entries}
        by_name={e['team_name']:e for e in entries}
        def entry_for(team):
            return by_id[team.team_id] if team.team_id is not None else by_name[team.team_name]
        teams=list(result.teams)
        try:
            entry_ids={entry_for(x)['tournament_team_id'] for x in teams}
        except KeyError:
            raise RuleError('Replay players do not match this tournament.') from None
        t=next(t for t in self.tournaments(guild) if t['tournament_id']==tid)
        candidates=[b for b in self.battles(tid,round_number or t['current_round']) if {b['team_a_entry_id'],b['team_b_entry_id']}==entry_ids]
        if len(candidates)!=1:
            raise RuleError('Replay does not match exactly one scheduled battle in the current round.')
        battle=candidates[0]
        stats={}
        for team in teams:
            eid=entry_for(team)['tournament_team_id']
            mapping={r['name']:r['roster_id'] for r in self.roster(eid)}
            stats[eid]={mapping[p.species]:(p.kills,p.faints) for p in team.pokemon}
        self.record(tid,guild,battle['battle_id'],entry_for(result.winner)['tournament_team_id'],
            stats[battle['team_a_entry_id']],stats[battle['team_b_entry_id']],actor,url=result.replay_url,log_hash=result.log_sha256)

    def _standings(self,db,tid,regular=False):
        entries=[dict(r) for r in self._entries(db,tid)]
        battles=db.execute('''SELECT b.* FROM battles b JOIN rounds r USING(round_id)
            WHERE tournament_id=? AND b.status='complete' AND (?=0 OR r.phase='regular')''',(tid,int(regular))).fetchall()
        for e in entries:
            eid=e['tournament_team_id']
            played=[b for b in battles if eid in (b['team_a_entry_id'],b['team_b_entry_id'])]
            e.update(wins=sum(b['winner_entry_id']==eid for b in played),losses=sum(b['winner_entry_id']!=eid for b in played),
                differential=sum(b['differential']*(1 if b['winner_entry_id']==eid else -1) for b in played))
        # Head-to-head wins within each tied record/differential group, then stable lottery.
        for e in entries:
            tied={x['tournament_team_id'] for x in entries if (x['wins'],x['losses'],x['differential'])==(e['wins'],e['losses'],e['differential'])}
            e['head_to_head']=sum(b['winner_entry_id']==e['tournament_team_id'] for b in battles if b['team_a_entry_id'] in tied and b['team_b_entry_id'] in tied)
        return sorted(entries,key=lambda e:(-e['wins'],e['losses'],-e['differential'],-e['head_to_head'],e['seed_lottery']))

    def standings(self,tid,guild,regular=False):
        with self.db() as db:
            self.tournament(db,tid,guild)
            return self._standings(db,tid,regular)

    def leaderboard(self,tid,round_number=None,top=False):
        rows=self.query('''SELECT p.name,t.team_name,SUM(s.kills) kills,SUM(s.deaths) faints
            FROM battle_pokemon_stats s JOIN tournament_roster tr USING(roster_id) JOIN pokemon p USING(pokemon_id)
            JOIN tournament_teams e USING(tournament_team_id) JOIN teams t USING(team_id)
            JOIN battles b USING(battle_id) JOIN rounds r USING(round_id)
            WHERE r.tournament_id=? AND (? IS NULL OR r.round_number=?)
            GROUP BY tr.roster_id ORDER BY kills DESC,faints ASC,p.name''',(tid,round_number,round_number))
        if top and len(rows)>5:
            most=[r for r in rows if r['kills']==rows[0]['kills']]
            return most if len(most)>6 else rows[:5]
        return rows

    def team_stats(self,guild,team_id):
        team=next((t for t in self.teams(guild) if t['team_id']==team_id),None)
        if not team:
            raise RuleError('Team not found.')
        seasons=[]
        for t in self.tournaments(guild):
            e=next((e for e in self.standings(t['tournament_id'],guild) if e['team_id']==team_id),None)
            if e:
                with self.db() as db:
                    trade_points_used=self._trade_usage(db,e['tournament_team_id'])
                seasons.append({'tournament':t['name'],'status':t['status'],**{k:e[k] for k in ('wins','losses','differential')},
                    'trade_points_used':trade_points_used,'trade_limit':t['trade_limit'],
                    'roster':[r['name'] for r in self.roster(e['tournament_team_id'])]})
        return {'team':team,'tournaments':seasons,'career':{k:sum(s[k] for s in seasons) for k in ('wins','losses','differential')}}

    def pokemon_stats(self,guild,name):
        name=name.strip()
        pokemon=self.query('SELECT name FROM pokemon WHERE name=? COLLATE NOCASE',(name,))
        rows=self.query('''SELECT t.name AS tournament,t.status,p.name,MAX(tr.is_active) AS on_roster,
            COALESCE(SUM(s.kills),0) kills,COALESCE(SUM(s.deaths),0) faints,
            COALESCE(SUM(b.winner_entry_id=e.tournament_team_id),0) wins,
            COALESCE(SUM(b.winner_entry_id<>e.tournament_team_id),0) losses
            FROM tournament_roster tr JOIN pokemon p USING(pokemon_id)
            JOIN tournament_teams e USING(tournament_team_id) JOIN tournaments t USING(tournament_id)
            LEFT JOIN battle_pokemon_stats s USING(roster_id) LEFT JOIN battles b USING(battle_id)
            WHERE t.guild_id=? AND p.name=? COLLATE NOCASE
            GROUP BY t.tournament_id,p.pokemon_id ORDER BY t.tournament_id DESC''',(str(guild),name))
        return {'name':pokemon[0]['name'] if pokemon else name,'tournaments':rows,
            'career':{k:sum(r[k] for r in rows) for k in ('kills','faints','wins','losses')}}

    def schedule_start(self,tid,guild,start,days,now=None):
        if start.tzinfo is None or not 1<=days<=7:
            raise RuleError('Provide a timezone-aware start and 1–7 day rounds.')
        now=now or utcnow()
        with self.db(True) as db:
            t=self.tournament(db,tid,guild)
            if t['status']!='ready':
                raise RuleError('Finish drafting before scheduling the tournament.')
            if start<=now:
                db.execute("UPDATE tournaments SET start_at=?,round_days=? WHERE tournament_id=?",(now.isoformat(),days,tid))
                self._start_tournament(db,tid,t['name'],now,days)
                return
            db.execute("UPDATE tournaments SET status='scheduled',start_at=?,round_days=? WHERE tournament_id=?",(start.astimezone(timezone.utc).isoformat(),days,tid))
            self._announce(db,tid,f"{t['name']} starts {start.isoformat()}; rounds last {days} day(s).")

    def _start_tournament(self,db,tid,name,start,days):
        db.execute("UPDATE tournaments SET status='active',current_round=1,next_round_at=? WHERE tournament_id=?",
            ((start+timedelta(days=days)).isoformat(),tid))
        self._announce(db,tid,f"NOW STARTING {name}\nSTARTING ROUND 1\n"+self._schedule_text(db,tid,1))

    def tournaments_with_schedules(self,guild):
        return self.query('''SELECT t.* FROM tournaments t WHERE t.guild_id=? AND t.status<>'complete'
            AND EXISTS (SELECT 1 FROM rounds r WHERE r.tournament_id=t.tournament_id
                AND (EXISTS (SELECT 1 FROM battles b WHERE b.round_id=r.round_id)
                     OR EXISTS (SELECT 1 FROM round_byes bye WHERE bye.round_id=r.round_id)))
            ORDER BY t.tournament_id DESC''',(str(guild),))

    def full_schedule(self,tid,guild):
        with self.db() as db:
            t=self.tournament(db,tid,guild)
            if t['status']=='complete':
                raise RuleError('This tournament is complete. Choose an upcoming or ongoing tournament.')
            rounds=db.execute('SELECT * FROM rounds WHERE tournament_id=? ORDER BY round_number',(tid,)).fetchall()
            if not rounds:
                raise RuleError('This tournament does not have a schedule yet.')
            sections=[f"Full schedule — {t['name']}"]
            for r in rounds:
                heading=f"Round {r['round_number']} — {r['phase'].title()}"
                if t['status'] in ('active','finals') and r['round_number']==t['current_round']:
                    heading+=' (current round)'
                sections.append(heading+'\n'+(self._schedule_text(db,tid,r['round_number']) or 'No matchups scheduled for this round.'))
            sections.append('Later finals matchups will be added as standings and bracket results determine them.')
            return '\n\n'.join(sections)

    def _schedule_text(self,db,tid,number):
        names={e['tournament_team_id']:e['team_name'] for e in self._entries(db,tid)}
        rid=db.execute('SELECT round_id FROM rounds WHERE tournament_id=? AND round_number=?',(tid,number)).fetchone()
        if not rid:
            return ''
        lines=[]
        for b in db.execute('SELECT * FROM battles WHERE round_id=?',(rid[0],)):
            a,c=b['team_a_entry_id'],b['team_b_entry_id']
            if b['status']=='complete':
                diff=b['differential']*(1 if b['winner_entry_id']==a else -1)
                lines.append(f"{names[a]} ({diff:+}) vs {names[c]} ({-diff:+})")
            else:
                lines.append(f'{names[a]} vs {names[c]} — pending')
        lines.extend(f"Bye: {names[r[0]]}" for r in db.execute('SELECT tournament_team_id FROM round_byes WHERE round_id=?',(rid[0],)))
        return '\n'.join(lines)

    def _leaders_text(self,db,tid,number=None):
        rows=db.execute('''SELECT p.name,SUM(s.kills) kills,SUM(s.deaths) faints FROM battle_pokemon_stats s
            JOIN tournament_roster tr USING(roster_id) JOIN pokemon p USING(pokemon_id)
            JOIN battles b USING(battle_id) JOIN rounds r USING(round_id)
            WHERE r.tournament_id=? AND (? IS NULL OR r.round_number=?) GROUP BY tr.roster_id
            ORDER BY kills DESC,faints ASC,p.name''',(tid,number,number)).fetchall()
        most=[r for r in rows if r['kills']==rows[0]['kills']] if rows else []
        chosen=most if len(most)>6 else rows[:5]
        return ', '.join(f"{r['name']} {r['kills']}K/{r['faints']}F" for r in chosen) or 'No recorded Pokemon statistics.'

    def _end_round(self,db,t,now):
        tid,number=t['tournament_id'],t['current_round']
        self._announce(db,tid,f"Round {number} recap\n"+self._schedule_text(db,tid,number)
            +'\nRound leaders: '+self._leaders_text(db,tid,number)+'\nSeason leaders: '+self._leaders_text(db,tid))
        if number>=t['total_rounds']:
            self._start_finals(db,t)
        else:
            next_at=(datetime.fromisoformat(t['next_round_at']) if t['next_round_at'] else now)+timedelta(days=t['round_days'])
            db.execute('UPDATE tournaments SET current_round=?,next_round_at=? WHERE tournament_id=?',(number+1,next_at.isoformat(),tid))
            self._announce(db,tid,f'STARTING ROUND {number+1}\n'+self._schedule_text(db,tid,number+1))

    def skip_round(self,tid,guild,now=None):
        with self.db(True) as db:
            t=self.tournament(db,tid,guild)
            if t['status']!='active':
                raise RuleError('Only regular-season rounds can be skipped.')
            if t['current_round']==t['total_rounds'] and db.execute("SELECT 1 FROM battles b JOIN rounds r USING(round_id) WHERE tournament_id=? AND status='pending'",(tid,)).fetchone():
                raise RuleError('Record all regular-season battles before seeding finals.')
            # A manual skip resets the next deadline relative to the skip time.
            replacement=dict(t)
            replacement['next_round_at']=(now or utcnow()).isoformat()
            self._end_round(db,replacement,now or utcnow())

    def _start_finals(self,db,t):
        ranked=self._standings(db,t['tournament_id'],regular=True)
        ids=[e['tournament_team_id'] for e in ranked]
        state={'stage':'bracket','carry':[]}
        if t['finals_format']=='redemption':
            state={'stage':'ladder','qualified':ids[:t['finals_size']], 'remaining':ids[t['finals_size']:-2][::-1]}
            pair=ids[-2:]
            if len(ids)-t['finals_size']==1:
                self._seed_bracket(db,t,ids[:t['finals_size']]+[ids[-1]])
                return
            self._final_round(db,t,[(pair[1],pair[0])],[],state)
            return
        if t['finals_format']=='divisional':
            # Division winners first, ordered by win ratio, differential, then lottery.
            ranked=sorted(ranked,key=lambda e:(-e['wins']/max(1,e['wins']+e['losses']),-e['differential'],e['seed_lottery']))
            winners={}
            for e in ranked:
                winners.setdefault(e['division'],e['tournament_team_id'])
            ids=list(winners.values())+[e['tournament_team_id'] for e in ranked if e['tournament_team_id'] not in winners.values()][:t['wildcards']]
        else:
            ids=ids[:t['finals_size']]
        self._seed_bracket(db,t,ids)

    def _seed_bracket(self,db,t,ids):
        n=len(ids)
        if n==1:
            self._champion(db,t,ids[0])
            return
        if n==6:
            # Explicit DOCX bracket: 3 vs 6 feeds seed 1; 4 vs 5 feeds seed 2.
            pairs=[(ids[2],ids[5]),(ids[3],ids[4])]
            state={'stage':'six','carry':ids[:2]}
            self._final_round(db,t,pairs,ids[:2],state)
            return
        size=1
        while size<n:
            size*=2
        order=[1,2]
        while len(order)<size:
            total=2*len(order)+1
            order=[v for s in order for v in (s,total-s)]
        slots=[ids[s-1] if s<=n else None for s in order]
        pairs,carry,layout=[],[],[]
        for a,b in zip(slots[::2],slots[1::2]):
            if a is None or b is None:
                carry.append(a if a is not None else b)
                layout.append({'bye':carry[-1]})
            else:
                layout.append({'match':len(pairs)})
                pairs.append((a,b))
        self._final_round(db,t,pairs,carry,{'stage':'bracket','layout':layout})

    def _final_round(self,db,t,pairs,byes,state):
        number=t['current_round']+1
        rid=self._round(db,t['tournament_id'],number,pairs,byes,'finals')
        db.execute('UPDATE rounds SET finals_state=? WHERE round_id=?',(json.dumps(state),rid))
        db.execute("UPDATE tournaments SET status='finals',current_round=?,next_round_at=NULL,finals_state=? WHERE tournament_id=?",(number,json.dumps(state),t['tournament_id']))
        self._announce(db,t['tournament_id'],f'FINALS — round {number}\n'+self._schedule_text(db,t['tournament_id'],number))

    def _progress_finals(self,db,t):
        battles=db.execute('SELECT b.* FROM battles b JOIN rounds r USING(round_id) WHERE tournament_id=? AND round_number=? ORDER BY battle_id',(t['tournament_id'],t['current_round'])).fetchall()
        if not battles or any(b['status']!='complete' for b in battles):
            return
        winners=[b['winner_entry_id'] for b in battles]
        state=json.loads(t['finals_state'])
        if state['stage']=='ladder':
            remaining=state['remaining']
            if remaining:
                opponent=remaining.pop(0)
                self._final_round(db,t,[(winners[0],opponent)],[],state)
            else:
                self._seed_bracket(db,t,state['qualified']+[winners[0]])
        elif state['stage']=='six':
            self._final_round(db,t,[(state['carry'][0],winners[0]),(state['carry'][1],winners[1])],[],{'stage':'bracket','layout':[{'match':0},{'match':1}]})
        else:
            advancing=[x['bye'] if 'bye' in x else winners[x['match']] for x in state['layout']]
            if len(advancing)==1:
                self._champion(db,t,advancing[0])
            else:
                pairs=list(zip(advancing[::2],advancing[1::2]))
                self._final_round(db,t,pairs,[],{'stage':'bracket','layout':[{'match':i} for i in range(len(pairs))]})

    def _champion(self,db,t,winner):
        db.execute("UPDATE tournaments SET status='complete',champion_entry_id=?,next_round_at=NULL WHERE tournament_id=?",(winner,t['tournament_id']))
        name=db.execute('SELECT team_name FROM teams JOIN tournament_teams USING(team_id) WHERE tournament_team_id=?',(winner,)).fetchone()[0]
        self._announce(db,t['tournament_id'],f"{name} wins {t['name']}! Tournament complete.")

    def tick(self,now=None):
        now=now or utcnow()
        with self.db(True) as db:
            for t in db.execute("SELECT * FROM tournaments WHERE status IN ('drafting','scheduled','active')").fetchall():
                tid=t['tournament_id']
                if t['status']=='drafting' and t['draft_deadline'] and datetime.fromisoformat(t['draft_deadline'])<=now:
                    if not t['draft_starts_at']:
                        e,cursor=self._turn(db,t)
                        if e:
                            self._announce(db,tid,f"{e['team_name']}'s draft turn timed out; skipping this turn.")
                        db.execute('UPDATE tournaments SET draft_cursor=? WHERE tournament_id=?',(cursor+1,tid))
                    self._advance_draft(db,tid,now)
                elif t['status']=='scheduled' and datetime.fromisoformat(t['start_at'])<=now:
                    self._start_tournament(db,tid,t['name'],datetime.fromisoformat(t['start_at']),t['round_days'])
                elif t['status']=='active' and t['next_round_at'] and datetime.fromisoformat(t['next_round_at'])<=now:
                    pending=db.execute("SELECT 1 FROM battles b JOIN rounds r USING(round_id) WHERE tournament_id=? AND status='pending'",(tid,)).fetchone()
                    if t['current_round']==t['total_rounds'] and pending:
                        db.execute('UPDATE tournaments SET next_round_at=NULL WHERE tournament_id=?',(tid,))
                        self._announce(db,tid,'Regular-season time has ended. Finals are waiting for all regular-season results. Record missing results using /record_battle, then /skip_round to seed finals.')
                    else:
                        self._end_round(db,t,now)

    def configure(self,guild,command_channel,announcement_channel):
        with self.db(True) as db:
            db.execute('INSERT INTO guild_settings VALUES(?,?,?) ON CONFLICT(guild_id) DO UPDATE SET command_channel_id=excluded.command_channel_id,announcement_channel_id=excluded.announcement_channel_id',
                (str(guild),str(command_channel),str(announcement_channel)))

    def set_role(self,tid,guild,role):
        with self.db(True) as db:
            self.tournament(db,tid,guild)
            db.execute('UPDATE tournaments SET role_id=? WHERE tournament_id=?',(str(role),tid))
            self._announce(db,tid,'Tournament announcement role updated.')


if __name__=='__main__':
    import argparse
    parser=argparse.ArgumentParser(description='Initialize the tournament database without connecting to Discord.')
    parser.add_argument('--database',default=str(ROOT/'tournament.db'))
    args=parser.parse_args()
    store=TournamentStore(args.database)
    store.initialize()
    print(f'Database initialized: {store.path}')
