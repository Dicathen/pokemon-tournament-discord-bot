PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS schema_version (version INTEGER PRIMARY KEY);
INSERT OR IGNORE INTO schema_version VALUES (1);
CREATE TABLE IF NOT EXISTS id_counters (
 entity TEXT PRIMARY KEY, last_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (
 team_id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, discord_user_id TEXT NOT NULL,
 team_name TEXT NOT NULL COLLATE NOCASE, logo_file_key TEXT,
 pokemon_showdown_username TEXT NOT NULL, showdown_id TEXT NOT NULL,
 showdown_usernames TEXT NOT NULL DEFAULT '[]',
 deleted_at TEXT,
 UNIQUE(guild_id, team_name)
);
CREATE TABLE IF NOT EXISTS tournaments (
 tournament_id INTEGER PRIMARY KEY, guild_id TEXT NOT NULL, name TEXT NOT NULL COLLATE NOCASE,
 status TEXT NOT NULL CHECK(status IN ('pending_draft','drafting','ready','scheduled','active','finals','complete')),
 draft_format TEXT NOT NULL CHECK(draft_format IN ('point','manual')),
 points_per_team INTEGER CHECK(points_per_team > 0), schedule TEXT NOT NULL,
 trade_limit INTEGER CHECK(trade_limit IS NULL OR trade_limit >= 0),
 total_rounds INTEGER NOT NULL CHECK(total_rounds > 0), min_roster INTEGER NOT NULL CHECK(min_roster > 0),
 max_roster INTEGER NOT NULL CHECK(max_roster >= min_roster), finals_format TEXT NOT NULL,
 finals_size INTEGER NOT NULL, wildcards INTEGER NOT NULL DEFAULT 0,
 announcement_channel_id TEXT NOT NULL, role_id TEXT,
 draft_cursor INTEGER NOT NULL DEFAULT 0, draft_starts_at TEXT, draft_deadline TEXT,
 draft_turn_minutes INTEGER NOT NULL DEFAULT 3 CHECK(draft_turn_minutes BETWEEN 1 AND 5),
 start_at TEXT, round_days INTEGER CHECK(round_days BETWEEN 1 AND 7),
 current_round INTEGER NOT NULL DEFAULT 0, next_round_at TEXT, finals_state TEXT,
 champion_entry_id INTEGER REFERENCES tournament_teams(tournament_team_id),
 UNIQUE(guild_id,name)
);
CREATE UNIQUE INDEX IF NOT EXISTS one_live_draft ON tournaments((1)) WHERE status='drafting';
CREATE TABLE IF NOT EXISTS pokemon (
 pokemon_id TEXT PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
 primary_type TEXT NOT NULL, secondary_type TEXT
);
CREATE TABLE IF NOT EXISTS tournament_pokemon_costs (
 tournament_id INTEGER NOT NULL REFERENCES tournaments ON DELETE CASCADE,
 pokemon_id TEXT NOT NULL REFERENCES pokemon,
 point_cost INTEGER NOT NULL CHECK(point_cost >= 0), tera_cost INTEGER CHECK(tera_cost >= 0), dex_entry TEXT NOT NULL,
 PRIMARY KEY(tournament_id,pokemon_id)
);
CREATE TABLE IF NOT EXISTS tournament_teams (
 tournament_team_id INTEGER PRIMARY KEY, tournament_id INTEGER NOT NULL REFERENCES tournaments,
 team_id INTEGER NOT NULL REFERENCES teams, draft_position INTEGER NOT NULL,
 draft_done INTEGER NOT NULL DEFAULT 0 CHECK(draft_done IN (0,1)), division INTEGER,
 roster_revision INTEGER NOT NULL DEFAULT 0,
 seed_lottery REAL NOT NULL, UNIQUE(tournament_id,team_id), UNIQUE(tournament_id,draft_position)
);
CREATE TABLE IF NOT EXISTS tournament_roster (
 roster_id INTEGER PRIMARY KEY, tournament_team_id INTEGER NOT NULL REFERENCES tournament_teams,
 pokemon_id TEXT NOT NULL REFERENCES pokemon, is_active INTEGER NOT NULL DEFAULT 1 CHECK(is_active IN (0,1)),
 with_tera INTEGER NOT NULL DEFAULT 0 CHECK(with_tera IN (0,1)),
 paid_cost INTEGER NOT NULL CHECK(paid_cost >= 0), UNIQUE(tournament_team_id,pokemon_id)
);
CREATE TABLE IF NOT EXISTS rounds (
 round_id INTEGER PRIMARY KEY, tournament_id INTEGER NOT NULL REFERENCES tournaments,
 round_number INTEGER NOT NULL, name TEXT, phase TEXT NOT NULL DEFAULT 'regular', finals_state TEXT,
 UNIQUE(tournament_id,round_number)
);
CREATE TABLE IF NOT EXISTS battles (
 battle_id INTEGER PRIMARY KEY, round_id INTEGER NOT NULL REFERENCES rounds,
 team_a_entry_id INTEGER NOT NULL REFERENCES tournament_teams,
 team_b_entry_id INTEGER NOT NULL REFERENCES tournament_teams,
 winner_entry_id INTEGER REFERENCES tournament_teams,
 status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','complete')),
 battle_url TEXT, log_sha256 TEXT UNIQUE, differential INTEGER CHECK(differential BETWEEN 1 AND 6),
 CHECK(team_a_entry_id <> team_b_entry_id),
 CHECK(winner_entry_id IS NULL OR winner_entry_id IN (team_a_entry_id,team_b_entry_id)),
 CHECK((status='pending' AND winner_entry_id IS NULL AND differential IS NULL) OR
       (status='complete' AND winner_entry_id IS NOT NULL AND differential IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS battle_pokemon_stats (
 battle_id INTEGER NOT NULL REFERENCES battles ON DELETE CASCADE,
 roster_id INTEGER NOT NULL REFERENCES tournament_roster,
 kills INTEGER NOT NULL CHECK(kills BETWEEN 0 AND 6), deaths INTEGER NOT NULL CHECK(deaths IN (0,1)),
 PRIMARY KEY(battle_id,roster_id)
);
CREATE TABLE IF NOT EXISTS round_byes (
 round_id INTEGER NOT NULL REFERENCES rounds, tournament_team_id INTEGER NOT NULL REFERENCES tournament_teams,
 PRIMARY KEY(round_id,tournament_team_id)
);
CREATE TABLE IF NOT EXISTS guild_settings (
 guild_id TEXT PRIMARY KEY, command_channel_id TEXT, announcement_channel_id TEXT
);
CREATE TABLE IF NOT EXISTS announcements (
 announcement_id INTEGER PRIMARY KEY, tournament_id INTEGER NOT NULL REFERENCES tournaments,
 content TEXT NOT NULL, sent_at TEXT, attempts INTEGER NOT NULL DEFAULT 0, mention_user_id TEXT
);
CREATE TABLE IF NOT EXISTS battle_audit (
 audit_id INTEGER PRIMARY KEY, battle_id INTEGER NOT NULL REFERENCES battles,
 actor_id TEXT NOT NULL, recorded_at TEXT NOT NULL, previous_result TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS roster_entry ON tournament_roster(tournament_team_id);
CREATE INDEX IF NOT EXISTS battle_round ON battles(round_id);
CREATE TRIGGER IF NOT EXISTS roster_board BEFORE INSERT ON tournament_roster BEGIN
 SELECT CASE WHEN NOT EXISTS (
  SELECT 1 FROM tournament_teams e JOIN tournament_pokemon_costs c USING(tournament_id)
  WHERE e.tournament_team_id=NEW.tournament_team_id AND c.pokemon_id=NEW.pokemon_id
 ) THEN RAISE(ABORT,'Pokemon is not on this tournament board') END;
 SELECT CASE WHEN EXISTS (
  SELECT 1 FROM tournament_roster r JOIN tournament_teams e USING(tournament_team_id)
  WHERE r.pokemon_id=NEW.pokemon_id AND r.is_active=1 AND NEW.is_active=1 AND e.tournament_id=
  (SELECT tournament_id FROM tournament_teams WHERE tournament_team_id=NEW.tournament_team_id)
 ) THEN RAISE(ABORT,'Pokemon already drafted in this tournament') END;
END;
CREATE TRIGGER IF NOT EXISTS roster_reactivation BEFORE UPDATE OF is_active ON tournament_roster
WHEN NEW.is_active=1 BEGIN
 SELECT CASE WHEN EXISTS (
  SELECT 1 FROM tournament_roster r JOIN tournament_teams e USING(tournament_team_id)
  WHERE r.roster_id<>NEW.roster_id AND r.pokemon_id=NEW.pokemon_id AND r.is_active=1
  AND e.tournament_id=(SELECT tournament_id FROM tournament_teams WHERE tournament_team_id=NEW.tournament_team_id)
 ) THEN RAISE(ABORT,'Pokemon already owned in this tournament') END;
END;
CREATE TRIGGER IF NOT EXISTS roster_identity_immutable
BEFORE UPDATE OF tournament_team_id,pokemon_id ON tournament_roster
WHEN NEW.tournament_team_id<>OLD.tournament_team_id OR NEW.pokemon_id<>OLD.pokemon_id BEGIN
 SELECT RAISE(ABORT,'Roster identity is historical; deactivate it and create a new membership');
END;
CREATE TABLE IF NOT EXISTS trades (
 trade_id INTEGER PRIMARY KEY, tournament_id INTEGER NOT NULL REFERENCES tournaments,
 kind TEXT NOT NULL CHECK(kind IN ('bank','player')),
 proposer_entry_id INTEGER NOT NULL REFERENCES tournament_teams,
 recipient_entry_id INTEGER REFERENCES tournament_teams,
 proposed_by TEXT NOT NULL, recipient_user_id TEXT,
 status TEXT NOT NULL CHECK(status IN ('pending','completed','declined','expired','invalid','canceled')),
 created_at TEXT NOT NULL, expires_at TEXT, resolved_at TEXT, resolved_by TEXT, reason TEXT,
 proposal_json TEXT NOT NULL, channel_id TEXT, message_id TEXT,
 CHECK((kind='bank' AND recipient_entry_id IS NULL) OR
       (kind='player' AND recipient_entry_id IS NOT NULL AND recipient_entry_id<>proposer_entry_id))
);
CREATE TABLE IF NOT EXISTS trade_participants (
 trade_id INTEGER NOT NULL REFERENCES trades, tournament_team_id INTEGER NOT NULL REFERENCES tournament_teams,
 pokemon_sent INTEGER NOT NULL CHECK(pokemon_sent>=0), pokemon_received INTEGER NOT NULL CHECK(pokemon_received>=0),
 trade_points INTEGER NOT NULL CHECK(trade_points>0 AND trade_points=MAX(pokemon_sent,pokemon_received)),
 roster_points_before INTEGER NOT NULL CHECK(roster_points_before>=0),
 roster_points_after INTEGER NOT NULL CHECK(roster_points_after>=0),
 PRIMARY KEY(trade_id,tournament_team_id)
);
CREATE TABLE IF NOT EXISTS trade_items (
 trade_id INTEGER NOT NULL REFERENCES trades, pokemon_id TEXT NOT NULL REFERENCES pokemon,
 from_entry_id INTEGER REFERENCES tournament_teams, to_entry_id INTEGER REFERENCES tournament_teams,
 source_roster_id INTEGER REFERENCES tournament_roster, received_roster_id INTEGER REFERENCES tournament_roster,
 paid_cost INTEGER NOT NULL CHECK(paid_cost>=0), with_tera INTEGER NOT NULL CHECK(with_tera IN (0,1)),
 PRIMARY KEY(trade_id,pokemon_id)
);
CREATE INDEX IF NOT EXISTS trade_pending ON trades(status,expires_at);
CREATE INDEX IF NOT EXISTS trade_team_usage ON trade_participants(tournament_team_id,trade_id);
CREATE TRIGGER IF NOT EXISTS battle_members BEFORE INSERT ON battles BEGIN
 SELECT CASE WHEN (SELECT tournament_id FROM tournament_teams WHERE tournament_team_id=NEW.team_a_entry_id)
  IS NOT (SELECT tournament_id FROM rounds WHERE round_id=NEW.round_id)
  OR (SELECT tournament_id FROM tournament_teams WHERE tournament_team_id=NEW.team_b_entry_id)
  IS NOT (SELECT tournament_id FROM rounds WHERE round_id=NEW.round_id)
 THEN RAISE(ABORT,'Battle teams must belong to the round tournament') END;
END;
CREATE TRIGGER IF NOT EXISTS stats_members BEFORE INSERT ON battle_pokemon_stats BEGIN
 SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM battles b JOIN tournament_roster r
 ON r.tournament_team_id IN (b.team_a_entry_id,b.team_b_entry_id)
 WHERE b.battle_id=NEW.battle_id AND r.roster_id=NEW.roster_id)
 THEN RAISE(ABORT,'Stats must belong to a battle participant') END;
END;
