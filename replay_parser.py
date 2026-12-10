"""Parse singles Showdown replays with 1–6 Pokémon per side without changing league data.

Usage: python replay_parser.py <replay URL or local file> --rosters teams.json
Protocol: https://github.com/smogon/pokemon-showdown/blob/master/sim/SIM-PROTOCOL.md
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import urljoin, urlsplit, urlunsplit

from roster import (
    RegisteredTeam, load_roster_file, match_roster_species,
    validate_registered_team, showdown_id, species_family,
)


MAX_REPLAY_BYTES = 5 * 1024 * 1024
DEFAULT_HOSTS = {"champsnatdex.dedyn.io", "replay.pokemonshowdown.com"}
SACRIFICE_MOVES = {
    "explosion", "selfdestruct", "finalgambit", "memento",
    "healingwish", "lunardance", "mistyexplosion",
}
HP_COST_MOVES = {"curse", "mindblown", "steelbeam", "chloroblast"}
SELF_DAMAGE = {
    "recoil", "confusion", "lifeorb", "jumpkick", "highjumpkick",
    "axekick", "mindblown", "steelbeam", "chloroblast",
}


class ReplayError(ValueError):
    """An unavailable, incomplete, or unsupported replay."""


def to_id(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", value.lower())


class _LogHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.in_log = False
        self.parts: list[str] = []
        self.logs: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag == "script" and "battle-log-data" in (attributes.get("class") or "").split():
            self.in_log = True
            self.parts = []

    def handle_data(self, data: str) -> None:
        if self.in_log:
            self.parts.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "script" and self.in_log:
            self.logs.append("".join(self.parts))
            self.in_log = False


def extract_log(content: str) -> str:
    """Accept exported replay HTML, a raw protocol log, or replay JSON."""
    if len(content.encode("utf-8")) > MAX_REPLAY_BYTES:
        raise ReplayError("Replay exceeds the 5 MB limit.")
    content = content.lstrip("\ufeff \r\n\t")
    if content.startswith("{"):
        try:
            payload = json.loads(content)
        except json.JSONDecodeError as error:
            raise ReplayError("The replay JSON is invalid.") from error
        if not isinstance(payload.get("log"), str):
            raise ReplayError("The replay JSON does not contain a battle log.")
        return payload["log"]
    if content.startswith(("|", ">battle-")):
        return content
    parser = _LogHTMLParser()
    parser.feed(content)
    if len(parser.logs) != 1:
        raise ReplayError("The page must contain exactly one embedded Showdown battle log.")
    return parser.logs[0]


@dataclass(eq=False)
class PokemonStats:
    species: str
    nickname: str | None = None
    kills: int = 0
    faints: int = 0
    fainted: bool = False
    preview_species: str | None = None
    forms: set[str] = field(default_factory=set, repr=False)

    def __post_init__(self) -> None:
        if self.preview_species is None:
            self.preview_species = self.species
        self.forms.add(self.species)
        self.forms.add(self.preview_species)

    def matches_species(self, species: str) -> bool:
        return species_family(species) == species_family(self.species)

    def as_dict(self) -> dict:
        return {key: getattr(self, key) for key in (
            "species", "preview_species", "nickname", "kills", "faints", "fainted",
        )}


@dataclass
class TeamStats:
    side: str
    player: str = ""
    pokemon: list[PokemonStats] = field(default_factory=list)
    team_name: str | None = None
    showdown_username: str | None = None
    member_id: int | None = None
    team_id: int | None = None

    @property
    def survivors(self) -> int:
        return sum(not pokemon.fainted for pokemon in self.pokemon)


@dataclass
class BattleResult:
    teams: list[TeamStats]
    winner_side: str | None
    turns: int
    faint_events: list[dict]
    log_sha256: str
    replay_url: str | None = None

    @property
    def winner(self) -> TeamStats | None:
        return next((team for team in self.teams if team.side == self.winner_side), None)

    @property
    def loser(self) -> TeamStats | None:
        return next((team for team in self.teams if self.winner and team is not self.winner), None)

    @property
    def differential(self) -> int:
        return self.winner.survivors if self.winner else 0

    def as_dict(self) -> dict:
        return {
            "schema_version": 2,
            "replay_url": self.replay_url,
            "log_sha256": self.log_sha256,
            "turns": self.turns,
            "winner": self.winner.player if self.winner else None,
            "loser": self.loser.player if self.loser else None,
            "winner_team": self.winner.team_name if self.winner else None,
            "loser_team": self.loser.team_name if self.loser else None,
            "tie": self.winner is None,
            "differential": self.differential,
            "teams": [
                {
                    "side": team.side, "player": team.player,
                    "team_name": team.team_name,
                    "showdown_username": team.showdown_username,
                    "member_id": team.member_id,
                    "team_id": team.team_id,
                    "pokemon": [pokemon.as_dict() for pokemon in team.pokemon],
                    "survivors": team.survivors,
                    "wins_added": int(team is self.winner),
                    "losses_added": int(team is self.loser),
                    "differential_change": (
                        self.differential if team is self.winner else -self.differential
                    ),
                }
                for team in self.teams
            ],
            "faint_events": self.faint_events,
        }


@dataclass
class ForfeitedResult:
    """A manual-entry result with no calculated standings increments."""

    forfeited_by: str
    log_sha256: str
    replay_url: str | None = None

    def as_dict(self) -> dict:
        return {
            "schema_version": 1,
            "status": "Forfeited",
            "manual_entry_required": True,
            "forfeited_by": self.forfeited_by,
            "replay_url": self.replay_url,
            "log_sha256": self.log_sha256,
        }


def _forfeited_player(log: str) -> str | None:
    # Showdown emits |-message|PLAYER forfeited. Player chat can contain
    # the same words, so only inspect server messages naming a participant.
    players = {}
    messages = []
    for line in log.splitlines():
        parts = line.split("|")
        if len(parts) >= 4 and parts[:2] == ["", "player"]:
            if parts[2] in {"p1", "p2"} and parts[3]:
                players[to_id(parts[3])] = parts[3]
        elif parts[:2] == ["", "-message"]:
            messages.append("|".join(parts[2:]))
    for message in messages:
        match = re.fullmatch(r"(.+) forfeited(?: by changing their name)?[.!]?", message, re.I)
        if match and to_id(match[1]) in players:
            return players[to_id(match[1])]
    return None


def _identity(ident: str) -> tuple[str, str]:
    match = re.fullmatch(r"(p[12])a: (.+)", ident)
    if not match:
        raise ReplayError("Unsupported Pokémon identity; this parser requires singles battles.")
    return match[1], match[2]


def _species(details: str) -> str:
    species = details.split(",", 1)[0].strip()
    if not species or len(species) > 100:
        raise ReplayError("Invalid Pokémon species in the log.")
    return species


def _effect(tags: list[str]) -> str:
    value = next((tag[7:].strip() for tag in tags if tag.startswith("[from] ")), "")
    return re.sub(r"^(move|item|ability):\s*", "", value, flags=re.I)


@dataclass
class ReplayInspection:
    teams: list[TeamStats]
    log: str
    log_sha256: str
    replay_url: str | None = None


def inspect_replay(
    content: str, replay_url: str | None = None, *,
    registered_teams: list[RegisteredTeam] | None = None,
) -> ReplayInspection | ForfeitedResult:
    """Read the displayed preview from its protocol source and bind it to rosters."""
    log = extract_log(content)
    log_sha256 = hashlib.sha256(log.replace("\r\n", "\n").encode("utf-8")).hexdigest()
    forfeited_by = _forfeited_player(log)
    if forfeited_by is not None:
        return ForfeitedResult(forfeited_by, log_sha256, replay_url)
    players: dict[str, str] = {}
    previews: dict[str, list[str]] = {"p1": [], "p2": []}
    team_sizes: dict[str, int] = {}
    game_type = ""
    started = False
    try:
        for line in log.splitlines():
            parts = line.split("|")
            if len(parts) < 2 or parts[0]:
                continue
            command, args = parts[1], parts[2:]
            if command == "start":
                started = True
                break
            if command == "gametype":
                game_type = args[0]
            elif command == "player":
                if args[0] not in previews:
                    raise ReplayError("The replay must contain exactly two named players.")
                if args[1]:
                    players[args[0]] = args[1]
            elif command == "clearpoke":
                previews = {"p1": [], "p2": []}
            elif command == "poke":
                previews[args[0]].append(_species(args[1]))
            elif command == "teamsize":
                if args[0] not in previews or not 1 <= int(args[1]) <= 6:
                    raise ReplayError("Each battle team must bring 1–6 Pokémon.")
                if args[0] in team_sizes and team_sizes[args[0]] != int(args[1]):
                    raise ReplayError("The replay contains conflicting team sizes.")
                team_sizes[args[0]] = int(args[1])
        if game_type != "singles":
            raise ReplayError("Only singles replays are supported.")
        if not started or set(players) != set(previews) or any(not 1 <= len(p) <= 6 for p in previews.values()):
            raise ReplayError("A battle start and complete team preview with 1–6 Pokémon per player are required.")
        if any(len(previews[side]) != size for side, size in team_sizes.items()):
            raise ReplayError("The team preview does not match the number of Pokémon brought to battle.")
        requested = {showdown_id(name) for name in players.values()}
        if len(requested) != 2 or "" in requested:
            raise ReplayError("The two players must have different names.")
        if registered_teams is None:
            raise ReplayError("Registered team rosters are required. Use /set_team_roster before analyzing a replay.")
        teams = []
        for side in ("p1", "p2"):
            player = players[side]
            candidates = [team for team in registered_teams
                          if showdown_id(team.showdown_username) == showdown_id(player)]
            if not candidates:
                raise ReplayError(
                    f"No registered roster is linked to Showdown player {player!r}. "
                    "Check the team's Showdown usernames and full Pokémon roster with /edit_team "
                    "(or /set_team_roster for legacy leagues)."
                )
            # Shared accounts are allowed. The preview Pokemon must identify
            # exactly one registered team; never choose the first matching account.
            matches = []
            errors = []
            for candidate in candidates:
                try:
                    candidate = validate_registered_team(candidate)
                    for species in previews[side]:
                        match_roster_species(species, candidate)
                except ValueError as error:
                    errors.append(str(error))
                    continue
                matches.append(candidate)
            if not matches:
                raise ReplayError(errors[0])
            if len(matches) != 1:
                raise ReplayError(f"Showdown player {player!r} matches more than one team roster. Use manual battle entry.")
            registered = matches[0]
            if any((t.team_id == registered.team_id if registered.team_id is not None else t.team_name == registered.team_name) for t in teams):
                raise ReplayError('Both replay players match the same registered team.')
            pokemon = [
                PokemonStats(match_roster_species(species, registered), preview_species=species)
                for species in previews[side]
            ]
            if len({species_family(p.species) for p in pokemon}) != len(pokemon):
                raise ReplayError("The preview maps multiple Pokémon to the same roster entry.")
            teams.append(TeamStats(
                side, player, pokemon, registered.team_name,
                registered.showdown_username, registered.member_id, registered.team_id,
            ))
        return ReplayInspection(teams, log, log_sha256, replay_url)
    except (IndexError, KeyError, ValueError, AttributeError) as error:
        if isinstance(error, ReplayError):
            raise
        raise ReplayError(f"Cannot inspect the team preview: {error}") from error


def parse_replay(
    content: str, replay_url: str | None = None, *,
    registered_teams: list[RegisteredTeam] | None = None,
) -> BattleResult | ForfeitedResult:
    """Credit the opposing field occupant at each faint, except self-KOs.

    Registered roster entries are stable identities. Preview names and nicknames
    resolve to those entries; form changes and Transform never change ownership.
    """
    inspection = inspect_replay(content, replay_url, registered_teams=registered_teams)
    if isinstance(inspection, ForfeitedResult):
        return inspection
    log, log_sha256 = inspection.log, inspection.log_sha256
    teams = {team.side: team for team in inspection.teams}
    active: dict[str, PokemonStats] = {}
    lethal_damage: dict[PokemonStats, tuple[str, bool]] = {}
    events: list[dict] = []
    current_move: tuple[PokemonStats, str] | None = None
    turn = 0
    started = False
    ended = False
    winner_side = None
    game_type = ""

    def occupant(ident: str) -> tuple[str, PokemonStats]:
        side, nickname = _identity(ident)
        pokemon = active.get(side)
        if pokemon is None or pokemon.nickname != nickname:
            raise ReplayError(f"Cannot resolve active Pokémon {ident!r}.")
        return side, pokemon

    def reference(side: str, pokemon: PokemonStats) -> dict:
        return {
            "side": side, "player": teams[side].player,
            "team_name": teams[side].team_name, "member_id": teams[side].member_id,
            "species": pokemon.species,
        }

    for number, raw_line in enumerate(log.splitlines(), 1):
        parts = raw_line.rstrip("\r").split("|")
        if len(parts) < 2 or parts[0]:
            continue
        command, args = parts[1], parts[2:]
        if ended:
            if command in {"win", "tie", "faint", "move", "switch", "start"}:
                raise ReplayError("The log contains battle actions after its result.")
            continue
        try:
            if command == "gametype":
                game_type = args[0]
                if game_type != "singles":
                    raise ReplayError("Only singles replays are supported; doubles kill credit is ambiguous.")
            elif command == "player":
                if args[0] not in teams or len(args[1]) > 100:
                    raise ReplayError("The replay must contain exactly two named players.")
                if args[1] and showdown_id(args[1]) != showdown_id(teams[args[0]].player):
                    raise ReplayError("A player's identity changed during the battle; manual review is required.")
            elif command == "clearpoke":
                if started:
                    raise ReplayError("Unexpected team reset during the battle.")
            elif command == "poke":
                if started or args[0] not in teams:
                    raise ReplayError("Invalid team preview.")
            elif command == "teamsize":
                if args[0] not in teams or int(args[1]) != len(teams[args[0]].pokemon):
                    raise ReplayError("The team size does not match the complete team preview.")
            elif command == "start":
                if started or game_type != "singles":
                    raise ReplayError("Missing or invalid singles battle start.")
                for team in teams.values():
                    if not team.player or not 1 <= len(team.pokemon) <= 6:
                        raise ReplayError("A complete team preview with 1–6 Pokémon per player is required.")
                    if len({pokemon.species for pokemon in team.pokemon}) != len(team.pokemon):
                        raise ReplayError("Duplicate species cannot be identified reliably in this replay.")
                    if any(species_family(pokemon.species) in {"zoroark", "zorua"}
                           for pokemon in team.pokemon):
                        raise ReplayError("Illusion teams need manual review to avoid crediting a disguised Pokémon.")
                if to_id(teams["p1"].player) == to_id(teams["p2"].player):
                    raise ReplayError("The two players must have different names.")
                started = True
            elif command in {"switch", "drag"}:
                if not started:
                    raise ReplayError("The replay is missing its battle start.")
                side, nickname = _identity(args[0])
                if len(nickname) > 100:
                    raise ReplayError("Invalid nickname in the replay.")
                species = _species(args[1])
                candidates = [pokemon for pokemon in teams[side].pokemon if pokemon.matches_species(species)]
                if len(candidates) != 1:
                    raise ReplayError(f"Cannot match {species!r} to exactly one team-preview Pokémon.")
                pokemon = candidates[0]
                if pokemon.nickname not in (None, nickname) or pokemon.fainted:
                    raise ReplayError("An inconsistent nickname or fainted Pokémon switched in.")
                pokemon.forms.add(species)
                pokemon.nickname = nickname
                active[side] = pokemon
                current_move = None
            elif command in {"detailschange", "-formechange"}:
                _, pokemon = occupant(args[0])
                pokemon.forms.add(_species(args[1]))
            elif command == "replace":
                raise ReplayError("Illusion disguises require manual review in this version.")
            elif command in {"-revive", "-heal"}:
                # Revived Pokémon can faint more than once; do not infer lives
                # from a raw count of faint lines. Require review for now.
                if command == "-revive" or any("revivalblessing" in to_id(tag) for tag in args):
                    raise ReplayError("Revival Blessing replays require manual review in this version.")
            elif command == "turn":
                turn = int(args[0])
                current_move = None
            elif command == "move":
                _, pokemon = occupant(args[0])
                current_move = (pokemon, args[1])
            elif command in {"cant", "upkeep", ""}:
                current_move = None
            elif command == "-fail":
                if current_move and occupant(args[0])[1] is current_move[0]:
                    current_move = None
            elif command == "-damage":
                _, pokemon = occupant(args[0])
                if args[1].split()[0].split("/")[0] == "0" or "fnt" in args[1].split():
                    cause = _effect(args[2:])
                    self_ko = to_id(cause) in SELF_DAMAGE
                    if current_move and current_move[0] is pokemon:
                        move = current_move[1]
                        if (to_id(move) in SACRIFICE_MOVES | HP_COST_MOVES
                                and (not cause or to_id(cause) == to_id(move))):
                            self_ko, cause = True, move
                    lethal_damage[pokemon] = (cause, self_ko)
            elif command == "faint":
                side, victim = occupant(args[0])
                if victim.fainted:
                    raise ReplayError("The log repeats a faint without a revival.")
                cause, self_ko = lethal_damage.pop(victim, ("", False))
                if not cause and current_move and current_move[0] is victim:
                    if to_id(current_move[1]) in SACRIFICE_MOVES:
                        self_ko, cause = True, current_move[1]
                other_side = "p2" if side == "p1" else "p1"
                killer = None if self_ko else active.get(other_side)
                if not self_ko and killer is None:
                    raise ReplayError("Cannot determine the opposing Pokémon at a faint.")
                victim.faints += 1
                victim.fainted = True
                if killer:
                    killer.kills += 1
                events.append({
                    "turn": turn, "fainted": reference(side, victim),
                    "credited_to": reference(other_side, killer) if killer else None,
                    "self_ko": self_ko,
                    "cause": cause or (current_move[1] if current_move else "unspecified"),
                })
                # Keep the field occupant until a switch: Explosion and recoil
                # can produce two faint messages in either order.
            elif command in {"win", "tie"}:
                if not started:
                    raise ReplayError("The battle result has no preceding battle.")
                if command == "win":
                    matching = [side for side, team in teams.items() if to_id(team.player) == to_id(args[0])]
                    if len(matching) != 1:
                        raise ReplayError("The winner does not match either player.")
                    winner_side = matching[0]
                ended = True
        except (IndexError, KeyError, ValueError) as error:
            if isinstance(error, ReplayError):
                raise
            raise ReplayError(f"Malformed battle event on log line {number} ({command}).") from error
    if not ended:
        raise ReplayError("The replay is unfinished or missing its win/tie result.")
    if lethal_damage:
        raise ReplayError("The log contains lethal damage without a matching faint event.")
    return BattleResult(
        list(teams.values()), winner_side, turn, events,
        log_sha256, replay_url,
    )


def validate_replay_url(url: str) -> str:
    url = url.strip().removeprefix("<").removesuffix(">")
    allowed = DEFAULT_HOSTS | {
        host.strip().lower() for host in os.getenv("REPLAY_ALLOWED_HOSTS", "").split(",") if host.strip()
    }
    try:
        parsed = urlsplit(url)
        valid = (
            parsed.scheme == "https" and parsed.hostname in allowed
            and parsed.port in (None, 443) and not parsed.username and not parsed.password
            and not any(character.isspace() or ord(character) < 32 for character in url)
        )
    except ValueError:
        valid = False
    if not valid:
        raise ReplayError("Use an HTTPS replay link from " + ", ".join(sorted(allowed)) + ".")
    path = parsed.path
    if parsed.hostname == "replay.pokemonshowdown.com" and not path.endswith((".log", ".json", ".html")):
        path = path.rstrip("/") + ".log"
    return urlunsplit((parsed.scheme, parsed.netloc, path, parsed.query, ""))


async def fetch_replay(url: str) -> str:
    """Fetch only configured replay hosts, with bounded time, size and redirects."""
    import aiohttp

    url = validate_replay_url(url)
    try:
        async with asyncio.timeout(30):
            async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=30),
                headers={"User-Agent": "PokemonLeagueBot/1.0 replay-parser"},
                trust_env=False,
            ) as session:
                for _ in range(6):
                    async with session.get(url, allow_redirects=False) as response:
                        if response.status in {301, 302, 303, 307, 308}:
                            location = response.headers.get("Location")
                            if not location:
                                raise ReplayError("The replay server returned an invalid redirect.")
                            url = validate_replay_url(urljoin(url, location))
                            continue
                        if response.status != 200:
                            raise ReplayError(f"The replay server returned HTTP {response.status}.")
                        chunks = bytearray()
                        async for chunk in response.content.iter_chunked(65536):
                            chunks.extend(chunk)
                            if len(chunks) > MAX_REPLAY_BYTES:
                                raise ReplayError("Replay exceeds the 5 MB limit.")
                        return chunks.decode("utf-8-sig")
                raise ReplayError("The replay link redirected too many times.")
    except (aiohttp.ClientError, TimeoutError, UnicodeError) as error:
        raise ReplayError("Could not download the replay. Check the link and try again.") from error


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", help="Replay URL or local HTML, log, or JSON file")
    parser.add_argument("--rosters", type=Path, help="JSON file containing registered teams, Showdown usernames, and rosters")
    parser.add_argument("--output", type=Path, help="Write JSON to this file instead of stdout")
    args = parser.parse_args()
    try:
        is_url = args.source.startswith(("https://", "http://"))
        if is_url:
            content = asyncio.run(fetch_replay(args.source))
        else:
            with Path(args.source).open("rb") as replay_file:
                data = replay_file.read(MAX_REPLAY_BYTES + 1)
            if len(data) > MAX_REPLAY_BYTES:
                raise ReplayError("Replay exceeds the 5 MB limit.")
            content = data.decode("utf-8-sig")
        registered_teams = load_roster_file(args.rosters) if args.rosters else None
        result = parse_replay(content, args.source if is_url else None, registered_teams=registered_teams)
        output = json.dumps(result.as_dict(), ensure_ascii=False, indent=2)
        if args.output:
            args.output.write_text(output + "\n", encoding="utf-8")
        else:
            print(output)
    except (ValueError, OSError, UnicodeError) as error:
        parser.exit(1, f"Replay error: {error}\n")


if __name__ == "__main__":
    main()
