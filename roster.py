"""Registered league rosters and Pokémon form-family matching.

The roster's spelling is the reporting identity. Battle names are matched through
an offline Showdown species-family snapshot, never through nicknames or types.
"""

from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path


@dataclass(frozen=True)
class RegisteredTeam:
    team_name: str
    showdown_username: str
    pokemon: list[str]
    member_id: int | None = None
    team_id: int | None = None


def showdown_id(name: str) -> str:
    """Use Showdown's case/spacing/punctuation-insensitive account identifier."""
    return re.sub(r"[^a-z0-9]", "", name.lower())


def _species_id(name: str) -> str:
    name = unicodedata.normalize("NFKD", name).replace("♀", "f").replace("♂", "m")
    return showdown_id(name)


@lru_cache(maxsize=1)
def _families() -> dict[str, str]:
    path = Path(__file__).with_name("data") / "species_families.json"
    return json.loads(path.read_text(encoding="utf-8"))["families"]


# Common league labels. Preserve the stored label in results; aliases affect
# identity matching only. No fuzzy matching (e.g. a misspelling of a species).
_ALIASES = {
    "ogerponh": "ogerponhearthflame", "ogerponc": "ogerponcornerstone",
    "zygarde50": "zygarde",
    "zamazentac": "zamazentacrowned", "zamazentacrown": "zamazentacrowned",
    "zacianc": "zaciancrowned", "zaciancrown": "zaciancrowned",
    "urshifusingle": "urshifu", "urshifusinglestrike": "urshifu",
    "urshifurapid": "urshifurapidstrike",
}


def species_family(name: str) -> str:
    name = name.strip().removesuffix("-*")
    species_id = _species_id(name)
    species_id = _ALIASES.get(species_id, species_id)
    families = _families()
    if species_id in families:
        return families[species_id]
    # Custom league Megas may precede additions to the offline dex snapshot.
    # Do not split arbitrary hyphenated names: Porygon-Z is not Porygon.
    base = re.sub(r"-Mega(?:-[XY])?$", "", name, flags=re.I)
    if base != name:
        return species_family(base)
    return species_id


def parse_roster_text(text: str) -> list[str]:
    """Accept slash-, comma-, or newline-separated roster entry names."""
    return [name.strip() for name in re.split(r"[/,\r\n]+", text) if name.strip()]


def validate_registered_team(team: RegisteredTeam) -> RegisteredTeam:
    if not isinstance(team, RegisteredTeam):
        raise ValueError("Each registered team must be a RegisteredTeam.")
    if not isinstance(team.team_name, str) or not 1 <= len(team.team_name.strip()) <= 80:
        raise ValueError("Team names must be 1–80 characters.")
    if not isinstance(team.showdown_username, str):
        raise ValueError("A Pokémon Showdown username is required.")
    username = re.sub(r" +", " ", team.showdown_username.strip())
    if (not 1 <= len(showdown_id(username)) <= 18 or len(username) > 100
            or any(ord(character) < 32 or character == "|" for character in username)):
        raise ValueError("Enter a Showdown username with 1–18 letters/digits, without log delimiters.")
    if not isinstance(team.pokemon, (list, tuple)) or not 1 <= len(team.pokemon) <= 100:
        raise ValueError(f"{team.team_name} needs a full roster of 1–100 Pokémon.")
    pokemon = []
    families: dict[str, str] = {}
    for name in team.pokemon:
        if (not isinstance(name, str) or not 1 <= len(name.strip()) <= 100
                or any(character in name for character in "|/\r\n,*") or not _species_id(name)):
            raise ValueError("Roster entries must use actual Pokémon/form names, such as Altaria-Mega.")
        name = name.strip()
        family = species_family(name)
        if family in families:
            raise ValueError(
                f"{team.team_name} has two entries for the same species family: "
                f"{families[family]} and {name}. Keep only the drafted form."
            )
        families[family] = name
        pokemon.append(name)
    return RegisteredTeam(team.team_name.strip(), username, pokemon, team.member_id, team.team_id)


def registered_team_index(teams: list[RegisteredTeam]) -> dict[str, RegisteredTeam]:
    index: dict[str, RegisteredTeam] = {}
    for value in teams:
        team = validate_registered_team(value)
        player_id = showdown_id(team.showdown_username)
        if player_id in index:
            raise ValueError(f"Showdown username {team.showdown_username!r} belongs to more than one team.")
        index[player_id] = team
    return index


def match_roster_species(preview_species: str, team: RegisteredTeam) -> str:
    family = species_family(preview_species)
    matches = [name for name in team.pokemon if species_family(name) == family]
    if len(matches) != 1:
        raise ValueError(
            f"Cannot match {preview_species!r} to exactly one Pokémon on {team.team_name}'s roster. "
            "Check the registered roster before analyzing this replay."
        )
    return matches[0]


def load_roster_file(path: Path) -> list[RegisteredTeam]:
    """Load {\"teams\": [{team_name, showdown_username, pokemon, member_id?}]} JSON."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
        values = payload["teams"]
        if not isinstance(values, list):
            raise ValueError("teams must be a list")
        teams = [RegisteredTeam(**value) for value in values]
        return list(registered_team_index(teams).values())
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"Invalid roster file: {error}") from error
