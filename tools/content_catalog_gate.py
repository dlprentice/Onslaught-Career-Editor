#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""The retail gate for the content catalogue's loader-rule decoders: run them over an installed game and check what
only the real data can show. tools/content_catalog_tests.py and tools/named_things_tests.py check the rules on
authored data; this checks that the shipped data meets the rules' assumptions and that the two ways of answering a
lookup agree on every real case.

named things (tools/named_things.py), for every level archive:
  - every world body decodes in CWorld::LoadWorld's order (tools/world_resources_decode.py) and its slots are the
    loader's (in record order, from 0)
  - every registry entry names a slotted record whose class reaches CComplexThing::Init (not a tree or waypoint), under
    that record's own name; the base world's entries come before the real world's; every base-world slot that joins
    has a career bit (the career keeps 288)
  - no record takes a slot with nothing made for it (a UB_JEEP unit), which LoadWorld would initialise as a null thing
  - for every literal thing name of every script of the level (GetThingRef, Teleport, PlayCutscene) and every
    cutscene's link-to name, the lookup (named_things.find) agrees with the loader's walk (named_things.find_by_walk)
    with every base-world thing kept, with none kept and with only every other one kept

payloads (tools/world_resources_decode.py), for every resource archive (data/resources/*_res_PC.aya):
  - every payload a PC loader decodes (ERES, SURF, SSHD, VSDS, PMIB, DMKR) is read in its loader's order and consumes
    exactly its chunk, so ReadResources' next GetNext lands on the next chunk
  - every PMIB set is a range of the word table whose indices stay inside its level's patch of vertices

tables (tools/game_tables_decode.py):
  - data/battle engine configurations.dat decodes in CBattleEngineData::Load's order and data/sounds/sounds.sfx in
    CEffect::LoadSFXFile's, each consumed as the loader consumes it
  - counted, not failed: the weapon and explosion names the configurations give that no physics definition of that
    kind has, cockpits with no loose mesh, effects whose sample a language bank lacks, and the levels whose world body
    header names other configurations than worldheaders.dat lists for them (the page shows one list, the game indexes
    the other)

The gate reads the game folder and writes nothing. It prints counts (and, with --table, one row per level, derived
from the game: keep it private); the exit code is 0 only when every check passes.

    python3 tools/content_catalog_gate.py --game GAME [--table] [--level N]
"""
from __future__ import annotations

import argparse
import collections
import os
import stat
import struct
import sys
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))

import cmsh_animation_usage_census as meshcensus  # noqa: E402
import content_catalog as cc  # noqa: E402
import game_tables_decode as gtd  # noqa: E402
import imposter_records  # noqa: E402
import particle_set_walk  # noqa: E402
import physics_values_decode as pvd  # noqa: E402
import worldheaders_decode  # noqa: E402
import xap_bank_walk  # noqa: E402
import named_things as nt  # noqa: E402
import world_resources_decode as wrd  # noqa: E402
import world_resources_encode as wre  # noqa: E402

PAYLOAD_DECODERS = {"ERES": wrd.parse_eres, "SURF": wrd.parse_surf, "SSHD": wrd.parse_sshd, "VSDS": wrd.parse_vsds,
                    "PMIB": wrd.parse_pmib, "DMKR": wrd.parse_dmkr}
KEEPS = {"all base things kept": lambda e: True, "no base thing kept": lambda e: not e["conditional"],
         "every other base slot kept": lambda e: not e["conditional"] or e["slot"] % 2 == 0}

def physics_of(game: Path) -> tuple[dict, dict]:
    """The definition lookups parse_world_body needs, and unit name -> behaviour (the first definition of a name)."""
    path = _resolve_gate_path(game, "data/default physics.dat", want_dir=False)
    if path is None:
        raise wre.EncodeError("missing data/default physics.dat")
    data = cc.read_install_file(path)
    names = cc.physics_names(data)
    behaviours = nt.first_behaviours(meshcensus._physics_mesh_definitions(data)["unitDefinitions"])
    lookup = {"units": set(names["unit"]), "features": set(names["feature"]), "hazards": set(names["hazard"]),
              "squadless": {n for n, b in behaviours.items() if nt.squad_class(b) is None}}
    return lookup, behaviours


def level_bodies(path: Path, level: int) -> dict:
    raw = b"".join(wre.inflate(wre.read_members(wre.read_retail(path))))
    # The loader reads WDAT and then the required bodies in order. A missing body, wrong level number, duplicate or
    # misordered chunk must not count as a successfully checked level merely because the remaining bodies decode.
    def one(chunks, wanted: str) -> tuple[int, int]:
        found = None
        for tag, at, size in chunks:
            if tag == wanted:
                if found is not None:
                    raise wre.EncodeError(f"world layout requires exactly one {wanted} chunk")
                found = (at, size)
        if found is None:
            raise wre.EncodeError(f"world layout requires exactly one {wanted} chunk")
        return found

    at, size = one(wre.chunks(raw), "WRES")
    start, length = one(wre.chunks(raw, at, at + size), "WRLD")
    worlds = wre.level_worlds(raw)
    tags = []
    for name, _offset, _length in wre.chunks(raw, start, start + length):
        if len(tags) == 3:
            raise wre.EncodeError("incomplete or inconsistent world layout: too many world chunks")
        tags.append(name)
    parts = cc.world_layout_parts(tags, worlds.get("baseLevel"), worlds.get("realLevel"), level)
    if parts:
        raise wre.EncodeError("incomplete or inconsistent world layout: " + ", ".join(parts))
    return worlds


def thing_name_literals(worlds: dict) -> list[tuple[str, str, str, str]]:
    """(world, script, native, name) for each string literal a script passes as a thing name, and (world, cutscene
    ordinal, "cutscene link", name) for each cutscene's link-to name (CCutscene::Start looks it up)."""
    out = []
    for tag in ("RLWD", "BSWD"):
        for t in worlds.get(tag, {}).get("things", []):
            if t["init"].get("cutscene", {}).get("linkTo"):
                out.append((tag, f"cutscene {t['ordinal']}", "cutscene link", t["init"]["cutscene"]["linkTo"]))
    for tag in ("RLWD", "BSWD"):
        for s in worlds.get(tag, {}).get("scripts", []):
            for c in wrd.analyse_script(s["code"])["calls"]:
                for k, arg in enumerate(c["args"]):
                    if (wrd.ARG_ROLES.get((c["native"], k)) == "thing-name" and arg is not None
                            and isinstance(arg["value"], str)):
                        out.append((tag, s["name"], c["native"], arg["value"]))
    return out


def check_named_things(level: int, worlds: dict, behaviours: dict, counts: collections.Counter,
                       failures: list[str]) -> dict:
    """The named-things checks for one level's decoded worlds; returns the level's table row."""
    reg = nt.build_registry(worlds, behaviours)
    entries = reg["entries"]
    by_key = {(tag, t["ordinal"]): t for tag, w in worlds.items() for t in w["things"]}
    seen_real = False
    for n, e in enumerate(entries):
        t = by_key[(e["world"], e["ordinal"])]
        problems = []
        if e["order"] != n:
            problems.append("its order is not its place")
        if t["slot"] is None or t["oid"] in nt.NOT_COMPLEX:
            problems.append("its record takes no slot or is a tree or waypoint")
        if not e["name"] or e["name"] != t["init"]["name"]:
            problems.append("its name is not its record's")
        if e["world"] == "RLWD":
            seen_real = True
        elif seen_real:
            problems.append("a base-world entry after a real-world one")
        if e["conditional"] and not e["keep"]["careerBitInRange"]:
            problems.append(f"base slot {e['slot']} has no career bit (the career keeps {nt.CAREER_BASE_BITS})")
        for p in problems:
            failures.append(f"{level:03d} entry {n} ({e['world']} slot {e['slot']}): {p}")
    for (tag, _ordinal), t in by_key.items():
        if t["slot"] is not None and t["oid"] in (nt.OID_UNIT, nt.OID_BUILDING) \
                and behaviours.get(t["definition"]) == nt.UB_JEEP:
            failures.append(f"{level:03d} {tag} thing {t['ordinal']}: a UB_JEEP unit takes a slot, and LoadWorld would "
                            "initialise a null thing")
    runtime = {nt.strcmp_key(r["name"]) for tag in worlds for s in worlds[tag]["scripts"]
               for r in nt.runtime_names(wrd.analyse_script(s["code"])["calls"]) if r["name"]}
    statuses: collections.Counter = collections.Counter()
    named_records = {t["init"]["name"] for t in by_key.values() if t["init"]["name"]}
    for tag, script, native, name in thing_name_literals(worlds):
        found = nt.find(entries, name)
        status = found["status"]
        if status == "unresolved" and nt.strcmp_key(name) and nt.strcmp_key(name) in runtime:
            status = "runtime-name"
        statuses[status] += 1
        counts[f"literal {native} {status}"] += 1
        if status == "unresolved" and nt.strcmp_key(name) in named_records:
            counts["literal names a record that never joins"] += 1
        if status == "resolved" and len({(e["world"], e["ordinal"]) for e in found["candidates"]}) > 1:
            counts["literal finds one of several records"] += 1
        for label, kept in KEEPS.items():
            walk = nt.find_by_walk(entries, name, kept)
            expected = next((e for e in found["candidates"] if kept(e)), None)
            if walk is not expected:
                failures.append(f"{level:03d} {tag} {script} {native}: the lookup and the walk disagree ({label})")
    names = collections.Counter(e["name"] for e in entries)
    not_joined = collections.Counter(o.get("reason") or "empty squad" for o in reg["outcomes"].values()
                                     if not o["joins"])
    for e in entries:
        counts[f"entries {e['world']} {e['object']}"] += 1
    for reason, n in not_joined.items():
        counts[f"named records not joined: {reason}"] += n
    counts["levels"] += 1
    counts["names on several entries"] += sum(1 for c in names.values() if c > 1)
    counts["runtime names"] += len(runtime)
    return {"level": f"{level:03d}", "base": sum(e["conditional"] for e in entries),
            "real": sum(not e["conditional"] for e in entries), "names": len(names),
            "several": sum(1 for c in names.values() if c > 1), "notJoined": dict(sorted(not_joined.items())),
            "literals": dict(sorted(statuses.items()))}


def _is_reparse(info: os.stat_result) -> bool:
    return stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400)


def _check_dir_searchable(folder: Path, label: str) -> None:
    """Confirm folder is a plain, searchable directory (chmod 0o400 fails stat(dir + '/.') even when empty)."""
    try:
        info = os.lstat(folder)
    except OSError as error:
        raise wre.EncodeError(f"{label}: cannot stat directory: {error}") from error
    if _is_reparse(info) or not stat.S_ISDIR(info.st_mode):
        raise wre.EncodeError(f"{label}: not a plain directory")
    try:
        os.stat(os.path.join(os.fspath(folder), "."))
    except OSError as error:
        raise wre.EncodeError(f"{label}: directory cannot be searched: {error}") from error


def _scan_dir_entries(folder: Path, label: str) -> list[tuple[os.DirEntry, os.stat_result]]:
    """List folder with explicit searchability and lstat checks; never swallows PermissionError like Path.is_file()."""
    _check_dir_searchable(folder, label)
    rows: list[tuple[os.DirEntry, os.stat_result]] = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                rows.append((entry, info))
    except OSError as error:
        raise wre.EncodeError(f"{label}: could not list directory: {error}") from error
    rows.sort(key=lambda item: item[0].name)
    return rows


def _resolve_gate_path(game: Path, rel: str, *, want_dir: bool) -> Path | None:
    """Resolve one plain file or directory inside game case-insensitively.

    Returns None only when a path component is genuinely absent. Raises wre.EncodeError on symlinks/reparse points,
    case collisions, wrong entry types, or unreadable/unsearchable directories so optional gate inputs fail closed.
    """
    raw_game = Path(game)
    if _has_traversal_or_reparse(raw_game):
        raise wre.EncodeError("selected game folder must not contain symlinks or '..' traversal")
    here = Path(os.path.abspath(raw_game))
    _check_dir_searchable(here, "selected game folder")
    parts = rel.split("/")
    for index, part in enumerate(parts):
        expect_dir = True if index < len(parts) - 1 else want_dir
        cur_label = "/".join(parts[:index]) or "selected game folder"
        entries = _scan_dir_entries(here, cur_label)
        matches = [(entry, info) for entry, info in entries if entry.name.casefold() == part.casefold()]
        if not matches:
            return None
        target_label = "/".join(parts[:index + 1])
        if len(matches) > 1:
            names = ", ".join(entry.name for entry, _info in matches)
            raise wre.EncodeError(f"{target_label}: ambiguous case-colliding entries ({names})")
        entry, info = matches[0]
        if _is_reparse(info):
            raise wre.EncodeError(f"{target_label}: symlink or reparse point is not allowed ({entry.name})")
        if expect_dir:
            if not stat.S_ISDIR(info.st_mode):
                raise wre.EncodeError(f"{target_label}: expected a plain directory ({entry.name})")
            _check_dir_searchable(Path(entry.path), target_label)
        elif not stat.S_ISREG(info.st_mode):
            raise wre.EncodeError(f"{target_label}: expected a plain file ({entry.name})")
        here = Path(entry.path)
    return here


def find_dir(game: Path, rel: str) -> Path | None:
    """A plain searchable directory of the game folder by its path, in any letter case, never following links."""
    raw_game = Path(game)
    if _has_traversal_or_reparse(raw_game) or not raw_game.is_dir():
        return None
    here = Path(os.path.abspath(raw_game))
    try:
        os.stat(os.path.join(os.fspath(here), "."))
    except OSError:
        return None
    for part in rel.split("/"):
        try:
            with os.scandir(here) as entries:
                items = [(entry, entry.stat(follow_symlinks=False)) for entry in entries]
        except OSError:
            return None
        matches = [
            Path(entry.path)
            for entry, info in sorted(items, key=lambda pair: pair[0].name)
            if entry.name.casefold() == part.casefold() and not _is_reparse(info) and stat.S_ISDIR(info.st_mode)
        ]
        if len(matches) != 1:
            return None
        here = matches[0]
        try:
            os.stat(os.path.join(os.fspath(here), "."))
        except OSError:
            return None
    return here


def resource_archives(game: Path) -> list[Path]:
    folder = _resolve_gate_path(game, "data/resources", want_dir=True)
    if folder is None:
        return []
    entries = _scan_dir_entries(folder, "data/resources")
    found: list[Path] = []
    seen: dict[str, str] = {}
    for entry, info in entries:
        folded = entry.name.casefold()
        if not folded.endswith("_res_pc.aya"):
            continue
        if folded in seen:
            raise wre.EncodeError(f"ambiguous resource archive name: {seen[folded]} and {entry.name}")
        seen[folded] = entry.name
        if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
            raise wre.EncodeError(f"resource archive is not a regular file: {entry.name}")
        found.append(Path(entry.path))
    return found


def level_archives_checked(game: Path) -> dict[int, Path]:
    """Keep every selected level visible; refuse symlinks and case collisions instead of overwriting a dictionary entry."""
    return wre.level_archives(game, allow_dir_symlinks=False)


def check_payloads(path: Path, counts: collections.Counter, failures: list[str]) -> None:
    """Decode every payload of one archive that a PC loader decodes, and check what it holds."""
    raw = b"".join(wre.inflate(wre.read_members(wre.read_retail(path))))
    counts["archives read"] += 1
    for tag, at, size in wre.chunks(raw):
        if tag == "IMPS":
            try:
                parsed = imposter_records.parse_imposter_set(raw[at:at + size])
            except (imposter_records.ImposterFormatError, struct.error) as error:
                failures.append(f"{path.name} IMPS at {at}: does not decode: {error}")
                continue
            counts["IMPS sets decoded"] += 1
            btxt_dims = None
            if parsed["atlas"] is not None:
                try:
                    a = parsed["atlas"]
                    tex = cc.parse_text_record(raw[at + a["offset"]:at + a["offset"] + a["length"]])
                    btxt_dims = (tex["width"], tex["height"])
                except (ValueError, struct.error):
                    btxt_dims = None
            if parsed["atlasSize"] is None:
                failures.append(f"{path.name} IMPS at {at}: DATA does not carry positive dimensions")
            elif btxt_dims is not None and (parsed["atlasSize"]["width"], parsed["atlasSize"]["height"]) != btxt_dims:
                failures.append(f"{path.name} IMPS at {at}: DATA words disagree with enclosing BTXT dimensions")
            for imp in parsed["records"]:
                counts["IMPT records decoded"] += 1
                if imp["labelStatus"] not in ("terminated-latin1", "empty"):
                    failures.append(f"{path.name} IMPS record {imp['ordinal']}: CIMP label status {imp['labelStatus']}")
                if imp["cimpFields"] is None:
                    failures.append(f"{path.name} IMPS record {imp['ordinal']}: CIMP shorter than CDXImposter (76 bytes)")
                if imp["viewMetadata"]["status"] != "parsed":
                    failures.append(f"{path.name} IMPS record {imp['ordinal']}: VIEW unparsed: {imp['viewMetadata']['reason']}")
                if imp["viewCountMatchesCimp"] is not True:
                    failures.append(f"{path.name} IMPS record {imp['ordinal']}: VIEW count disagrees with CIMP views * numFrames")
            continue
        decoder = PAYLOAD_DECODERS.get(tag)
        if decoder is None:
            continue
        try:
            decoded = decoder(raw[at:at + size])
        except (wrd.DecodeError, struct.error, ValueError) as error:
            failures.append(f"{path.name} {tag} at {at}: does not decode: {error}")
            continue
        counts[f"payload {tag} decoded"] += 1
        if tag == "PMIB":
            for problem in decoded["problems"]:
                failures.append(f"{path.name} PMIB: {problem}")
            counts["PMIB sets"] += decoded["sets"]
        elif tag == "VSDS":
            counts["VSDS shaders"] += decoded["shaders"]
            counts["VSDS declaration shaders"] += decoded["fromDeclaration"]
            counts["VSDS shaders whose name field has no terminator"] += sum(
                1 for sh in decoded["shaderList"] if not sh["nameTerminated"])
            counts["VSDS declaration keys held by more than one shader"] += decoded["declarationKeysShared"]
        elif tag == "DMKR":
            counts[f"DMKR with {decoded['levels'] + 1} mip levels"] += 1


def check_physics_and_particles(game: Path, counts: collections.Counter, failures: list[str]) -> None:
    """Every physics statement/value in default physics.dat and every particle set in data/ParticleSets/*.par."""
    try:
        phys_path = _resolve_gate_path(game, "data/default physics.dat", want_dir=False)
    except (wre.EncodeError, OSError) as error:
        failures.append(f"default physics.dat: {error}")
        phys_path = None
    if phys_path is not None:
        try:
            parsed = pvd.parse_physics(cc.read_install_file(phys_path))
        except (pvd.PhysicsError, cc.CatalogInputError, ValueError, struct.error, OSError) as error:
            failures.append(f"default physics.dat does not decode: {error}")
        else:
            counts["physics statements decoded"] += len(parsed["statements"])
            vstatus = collections.Counter(v["status"] for s in parsed["statements"] for v in s["values"])
            counts["physics values decoded"] += vstatus["read"]
            if vstatus["unknown-id"]:
                failures.append(f"default physics.dat has {vstatus['unknown-id']} unknown value id(s)")
            if vstatus["mis-sized"]:
                failures.append(f"default physics.dat has {vstatus['mis-sized']} mis-sized value(s)")
            if parsed["trailingBytes"]:
                failures.append(f"default physics.dat has {parsed['trailingBytes']} trailing byte(s)")
    try:
        par_dir = _resolve_gate_path(game, "data/ParticleSets", want_dir=True)
    except (wre.EncodeError, OSError) as error:
        failures.append(f"data/ParticleSets: {error}")
        return
    if par_dir is not None:
        try:
            par_entries = _scan_dir_entries(par_dir, "data/ParticleSets")
        except (wre.EncodeError, OSError) as error:
            failures.append(f"data/ParticleSets: could not list particle sets: {error}")
            return
        par_files: list[Path] = []
        seen_pars: dict[str, str] = {}
        for entry, info in par_entries:
            folded = entry.name.casefold()
            if not folded.endswith(".par"):
                continue
            if folded in seen_pars:
                failures.append(f"data/ParticleSets: ambiguous particle set name: {seen_pars[folded]} and {entry.name}")
                continue
            seen_pars[folded] = entry.name
            if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
                failures.append(f"data/ParticleSets/{entry.name}: particle set is not a regular file")
                continue
            par_files.append(Path(entry.path))
        for par in par_files:
            try:
                walked = particle_set_walk.walk_descriptors(cc.read_install_file(par))
            except (particle_set_walk.ParticleSetError, cc.CatalogInputError, ValueError, struct.error, OSError) as error:
                failures.append(f"{par.name}: particle set walk failed: {error}")
                continue
            summary = walked["walk"]
            counts["particle set files walked"] += 1
            counts["particle descriptors walked"] += summary["descriptors"]
            unmatched = summary["references"].get("unmatched", 0)
            if unmatched:
                failures.append(f"{par.name}: {unmatched} unmatched internal descriptor reference(s)")


def find_file(game: Path, rel: str) -> Path | None:
    """A plain file of the game folder by its path, in any letter case (a Windows install's names), without following links."""
    raw_game = Path(game)
    if _has_traversal_or_reparse(raw_game) or not raw_game.is_dir():
        return None
    here = Path(os.path.abspath(raw_game))
    try:
        os.stat(os.path.join(os.fspath(here), "."))
    except OSError:
        return None
    parts = rel.split("/")
    for index, part in enumerate(parts):
        want_dir = index < len(parts) - 1
        try:
            with os.scandir(here) as entries:
                items = [(entry, entry.stat(follow_symlinks=False)) for entry in entries]
        except OSError:
            return None
        matches = [
            Path(entry.path)
            for entry, info in sorted(items, key=lambda pair: pair[0].name)
            if entry.name.casefold() == part.casefold()
            and not _is_reparse(info)
            and (stat.S_ISDIR(info.st_mode) if want_dir else stat.S_ISREG(info.st_mode))
        ]
        if len(matches) != 1:
            return None
        here = matches[0]
        if want_dir:
            try:
                os.stat(os.path.join(os.fspath(here), "."))
            except OSError:
                return None
    return here


def check_tables(game: Path, worlds_by_level: dict, counts: collections.Counter, failures: list[str]) -> None:
    """The configurations and the sound effect table: decoded, and what they name counted."""
    try:
        phys_path = _resolve_gate_path(game, "data/default physics.dat", want_dir=False)
    except (wre.EncodeError, OSError) as error:
        failures.append(f"default physics.dat: {error}")
        return
    if phys_path is None:
        failures.append("no data/default physics.dat")
        return
    try:
        physics = cc.physics_names(cc.read_install_file(phys_path))
    except (pvd.PhysicsError, cc.CatalogInputError, ValueError, struct.error, OSError) as error:
        failures.append(f"default physics.dat does not decode: {error}")
        return
    try:
        path = _resolve_gate_path(game, "data/battle engine configurations.dat", want_dir=False)
    except (wre.EncodeError, OSError) as error:
        failures.append(f"battle engine configurations.dat: {error}")
        path = None
        records = []
    else:
        records = []
        if path is None:
            failures.append("no data/battle engine configurations.dat")
        else:
            try:
                records = gtd.parse_battle_engine_configurations(cc.read_install_file(path))["records"]
            except (gtd.DecodeError, cc.CatalogInputError, ValueError, struct.error, OSError) as error:
                failures.append(f"the battle engine configurations do not decode: {error}")
    counts["configurations"] += len(records)
    mesh_files: set[str] = set()
    meshes_ok = True
    if records:
        try:
            meshes_dir = _resolve_gate_path(game, "data/resources/meshes", want_dir=True)
        except (wre.EncodeError, OSError) as error:
            failures.append(f"data/resources/meshes: {error}")
            meshes_ok = False
        else:
            if meshes_dir is not None:
                try:
                    mesh_entries = _scan_dir_entries(meshes_dir, "data/resources/meshes")
                except (wre.EncodeError, OSError) as error:
                    failures.append(f"data/resources/meshes: {error}")
                    meshes_ok = False
                else:
                    seen_meshes: dict[str, str] = {}
                    for entry, info in mesh_entries:
                        folded = entry.name.casefold()
                        if folded in seen_meshes:
                            failures.append(
                                f"data/resources/meshes: ambiguous mesh name: {seen_meshes[folded]} and {entry.name}"
                            )
                            continue
                        seen_meshes[folded] = entry.name
                        if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
                            if folded.endswith(".aya"):
                                failures.append(f"data/resources/meshes/{entry.name}: loose mesh is not a regular file")
                            continue
                        mesh_files.add(folded)
    for c in records:
        for name in [*c["walkerWeapons"], *c["jetWeapons"], c["primaryWeapon"] or "", c["augWeapon"] or ""]:
            if name:
                counts["configuration weapon names" + ("" if name in physics["weapon"] else " with no weapon")] += 1
        counts["configuration explosions" + ("" if c["explosion"] in physics["explosion"] else " with no explosion")] += 1
        if meshes_ok and meshcensus._loose_mesh_key(c["cockpit"]) not in mesh_files:
            counts["configuration cockpits with no loose mesh"] += 1
        if c["languageName"] not in gtd.BE_DESCRIPTION_TEXT:
            counts["configurations the description switch has no case for"] += 1
    try:
        headers_path = _resolve_gate_path(game, "data/worldheaders.dat", want_dir=False)
    except (wre.EncodeError, OSError) as error:
        failures.append(f"worldheaders.dat: {error}")
        headers_path = None
    pages = {}
    if headers_path is not None:
        try:
            pages = {r.world_id: r.configs for r in
                     worldheaders_decode.parse_worldheaders(cc.read_install_file(headers_path)).records}
        except (worldheaders_decode.WorldHeadersError, cc.CatalogInputError, ValueError, struct.error, OSError) as error:
            failures.append(f"worldheaders.dat does not decode: {error}")
    for level, worlds in sorted(worlds_by_level.items()):
        header = worlds.get("RLWD", {}).get("header", {}).get("battleEngineConfigurations")
        if header is None or level not in pages:
            continue
        counts["levels whose two configuration lists agree" if list(header) == list(pages[level])
               else "levels whose two configuration lists differ"] += 1
        for name in header:
            counts["world header configuration names" + ("" if gtd.find_configuration(records, name)
                                                         else " that fall back")] += 1
    try:
        path = _resolve_gate_path(game, "data/sounds/sounds.sfx", want_dir=False)
    except (wre.EncodeError, OSError) as error:
        failures.append(f"data/sounds/sounds.sfx: {error}")
        return
    if path is None:
        failures.append("no data/sounds/sounds.sfx")
        return
    try:
        table = gtd.parse_sfx(cc.read_install_file(path))
    except (gtd.DecodeError, cc.CatalogInputError, ValueError, struct.error, OSError) as error:
        failures.append(f"sounds.sfx does not decode: {error}")
        return
    counts["sound effects"] += table["count"]
    counts["sound effect names (stricmp)"] += table["names"]
    counts["sound effects chained to an earlier one"] += table["chained"]
    if table["trailingBytes"]:
        counts["sounds.sfx bytes after the last effect"] += table["trailingBytes"]
    try:
        sound_entries = _scan_dir_entries(path.parent, "data/sounds")
    except (wre.EncodeError, OSError) as error:
        failures.append(f"data/sounds: could not list sample banks: {error}")
        return
    banks: list[Path] = []
    seen_banks: dict[str, str] = {}
    for entry, info in sound_entries:
        folded = entry.name.casefold()
        if not folded.endswith("_pc.xap"):
            continue
        if folded in seen_banks:
            failures.append(f"data/sounds: ambiguous sample bank name: {seen_banks[folded]} and {entry.name}")
            continue
        seen_banks[folded] = entry.name
        if _is_reparse(info) or not stat.S_ISREG(info.st_mode):
            failures.append(f"data/sounds/{entry.name}: sample bank is not a regular file")
            continue
        banks.append(Path(entry.path))
    for bank in banks:
        try:
            _magic, samples = xap_bank_walk.read_bank(cc.read_install_file(bank))
        except (xap_bank_walk.BankError, cc.CatalogInputError, ValueError, struct.error, OSError) as error:
            failures.append(f"{bank.name}: sample bank does not decode: {error}")
            continue
        names = {gtd.stricmp_key(name) for name, _size, _data in samples}
        missing = sum(1 for e in table["effects"] if gtd.stricmp_key(e["sample"]) not in names)
        counts[f"sound effects whose sample {bank.name} lacks"] += missing
        counts["sample banks"] += 1


def _has_traversal_or_reparse(path: Path) -> bool:
    raw = Path(path)
    if ".." in raw.parts:
        return True
    abs_path = Path(os.path.abspath(raw))
    current = Path(abs_path.anchor)
    for component in abs_path.parts[1:]:
        current /= component
        try:
            info = os.lstat(current)
        except OSError:
            return True
        if stat.S_ISLNK(info.st_mode) or bool(getattr(info, "st_file_attributes", 0) & 0x400):
            return True
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--game", required=True, type=wre.nonempty_path, help="an installed game folder (read only)")
    parser.add_argument("--table", action="store_true", help="print one tab-separated row per level")
    parser.add_argument("--level", type=int, help="only the archive of this level")
    args = parser.parse_args(argv)
    try:
        if _has_traversal_or_reparse(args.game):
            raise wre.EncodeError("selected game folder must not contain symlinks or '..' traversal")
        raw_game = Path(os.path.abspath(args.game))
        game = wre.selected_game_root(raw_game)
        archives = level_archives_checked(game)
        lookup, behaviours = physics_of(game)
    except (wre.EncodeError, cc.CatalogInputError, pvd.PhysicsError, ValueError, struct.error, OSError) as error:
        print(f"FAIL {error}")
        print("content catalogue gate: failed (1 failures)")
        return 1
    counts: collections.Counter = collections.Counter()
    failures: list[str] = []
    rows = []
    worlds_by_level = {}
    for level, path in archives.items():
        if args.level is not None and level != args.level:
            continue
        try:
            raw = level_bodies(path, level)
            worlds = {tag: wrd.parse_world_body(body, lookup, base=tag == "BSWD")
                      for tag, body in sorted(raw["bodies"].items())}
        except (wre.EncodeError, wrd.DecodeError, struct.error, ValueError, OSError) as error:
            failures.append(f"{level:03d}: the world bodies do not decode: {error}")
            continue
        worlds_by_level[level] = worlds
        try:
            rows.append(check_named_things(level, worlds, behaviours, counts, failures))
        except (ValueError, struct.error) as error:
            failures.append(f"{level:03d}: the registry does not build: {error}")
    if not rows:
        failures.append("no level archive was checked: choose a game folder whose data/resources holds level archives")
    if args.level is None:
        check_tables(game, worlds_by_level, counts, failures)
        check_physics_and_particles(game, counts, failures)
    try:
        payload_archives = resource_archives(game)
    except (wre.EncodeError, OSError) as error:
        failures.append(f"data/resources: {error}")
        payload_archives = []
    for path in payload_archives:
        if args.level is not None and not path.name.startswith(f"{args.level:03d}_"):
            continue
        try:
            check_payloads(path, counts, failures)
        except (wre.EncodeError, struct.error, ValueError, OSError) as error:
            failures.append(f"{path.name}: the archive does not read: {error}")
    if args.table:
        print("level\tbase entries\treal entries\tnames\tnames on several\tnot joined\tliterals")
        for r in rows:
            print("\t".join(str(r[k]) for k in ("level", "base", "real", "names", "several", "notJoined", "literals")))
    for key in sorted(counts):
        print(f"{key}: {counts[key]}")
    for line in failures:
        print("FAIL", line)
    print("content catalogue gate: " + ("failed" if failures else "passed") + f" ({len(failures)} failures)")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
