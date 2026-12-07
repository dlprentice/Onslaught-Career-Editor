#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Battle Engine Aquila content catalogue: an evidence-based inventory of a retail PC install.

It surveys every file of a selected install (container families, counts, sizes, the loader that reads each family
and whether a repository parser already reads it) and catalogues: loose DDS textures; the texture records in the
resource archives (TEXT, and those inside imposter IMPS, font PLAT and goodie GDIE chunks); individual imposter
identities with validated atlas rectangles and mesh/atlas links; loose and embedded CMSH meshes with their animation
modes; levels with their decoded world bodies (WRES: placements of units, squads and
features, markers for every other thing, waypoint paths, the compiled mission scripts and what their literal call
arguments name, with the thing names joined on the level's registry of named things, tools/named_things.py) and terrain
payloads (ERES heightfield and mixers, SURF, SSHD; tools/world_resources_decode.py), the base archive's vertex shaders
(VSDS), landscape patch strips (PMIB) and damage texture (DMKR), the physics definitions they instantiate; the battle engine configurations and the sounds.sfx effects
(tools/game_tables_decode.py); goodies; particle effects; XAP samples, Ogg Vorbis music and voice (with the
transcript line that names each voice file), Bink films; and an inventory of mission scripts, text and symbol
tables. It joins the texture names code builds with sprintf from the map's numbers (sky cube, water, detail mixer)
and the HUD's, and with --decomp also the texture and mesh names game code looks up literally. Each mesh and texture
gets a usage summary (placements, levels, unit/feature names, effects, goodies, code sites) from its relationships.

Every asset gets a stable id, its container and coordinates, a SHA-256 of its bytes, format metadata, an "upscale"
section and provenance. Relationships are recorded only when a loader rule in the decompilation or the data itself
establishes them, and every relationship names its evidence. Descriptions stay null unless evidenced.

The install is only read. The generated catalogue contains retail-derived names and hashes (never retail payload
bytes), so it is written only below this checkout's ignored local-data/ directory and is never committed; every
generated file carries the generatedRetailDerived marker that tools/public_allowlist_safety_check.py rejects.
The schema is tools/content_catalog.schema.json.

Run:  python ./tools/content_catalog.py --game GAME_FOLDER [--decomp ONSLAUGHT_DECOMP] [--out local-data/content-catalog]
      python ./tools/content_catalog.py --self-test
"""
from __future__ import annotations

import argparse
import collections
import datetime
import hashlib
import json
import math
import os
import re
import stat
import struct
import subprocess
import sys
import zlib
from pathlib import Path, PurePosixPath

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent
sys.path.insert(0, str(TOOLS))

import aya_archive_inventory as aai  # noqa: E402
import aya_cross_platform_compare as cross  # noqa: E402
import aya_texture_fidelity_census as packed  # noqa: E402
import cmsh_animation_usage_census as meshcensus  # noqa: E402
import dds_census  # noqa: E402
import game_tables_decode as gtd  # noqa: E402
import imposter_records  # noqa: E402
import install_discovery as discovery  # noqa: E402
import language_dat_decode  # noqa: E402
import media_readers  # noqa: E402
import named_things  # noqa: E402
import particle_set_walk as psw  # noqa: E402
import physics_values_decode as pvd  # noqa: E402
import world_resources_decode as wrd  # noqa: E402
import worldheaders_decode  # noqa: E402
import xap_bank_walk  # noqa: E402
from model_transform_catalog import requested_texture_format  # noqa: E402
from safe_generated_output import SecuredOutputRoot, UnsafeGeneratedOutputError, validate_disjoint_output_root  # noqa: E402

SCHEMA_VERSION = 1
# Stored-name statuses (model_transform_catalog.stored_name) for which the field is a name: readable, or known to be empty.
# Any other status (unterminated, invalid-utf8) means the field is not a name: unknown, never empty.
KNOWN_NAME_STATUSES = ("utf8-decoded", "empty")
ASSET_SCHEMA = "onslaught.content-catalog.asset.v1"
SURVEY_SCHEMA = "onslaught.content-catalog.survey.v1"
COVERAGE_SCHEMA = "onslaught.content-catalog.coverage.v1"
MANIFEST_SCHEMA = "onslaught.content-catalog.manifest.v1"
GENERATED_MARKER = "generatedRetailDerived"  # the safety check rejects tracked files that set it
MAX_FILE_BYTES = 128 * 1024 * 1024
TOOL = "tools/content_catalog.py"
DECOMP = "onslaught-decomp"


class CatalogInputError(ValueError):
    """A selected input cannot be safely admitted to the catalogue."""


def cite(source: str, function: str, va: str) -> str:
    return f"{DECOMP} src/{source} {function} @{va}"


# Loader citations (function bodies in the public decompilation, by source file, function and retail address).
L_READ_RESOURCES = cite("ResourceAccumulator.cpp", "CResourceAccumulator::ReadResources", "0x004d7200")
L_RESOURCE_NAME = cite("ResourceAccumulator.cpp", "CResourceAccumulator::GetFileName", "0x004d6f70")
L_TEX_DESERIALIZE = cite("DXTexture.cpp", "CDXTexture::Deserialize", "0x00559be0")
L_TEX_LOADFRAME = cite("DXTexture.cpp", "CDXTexture::LoadFrame", "0x00557300")
L_TEX_FIND = cite("texture.cpp", "CDXTexture::FindTexture", "0x004f27f0")
L_MESH_DESERIALIZE = cite("mesh.cpp", "CMesh::Deserialize", "0x004aab90")
L_MESH_FINDTEX = cite("mesh.cpp", "CMesh::FindTexture", "0x004aa410")
L_PART_DESERIALIZE = cite("MeshPart.cpp", "CMeshPart::Deserialize", "0x004b27a0")
L_MESH_VB = cite("DXMeshVB.cpp", "CDXMeshVB::Load", "0x0054e160")
L_ANIM = cite("mesh.cpp", "CMesh::GetFrameIncrement", "0x004aa7e0")
L_XAP = cite("pcsoundmanager.cpp", "CPCSoundManager::LoadSampleBank", "0x00517d00")
L_SFX = cite("SoundManager.cpp", "CEffect::LoadSFXFile", "0x004e2530")
L_VOICE = cite("MessageBox.cpp", "data\\sounds\\%s.ogg voice path (COggLoader)", "n/a")
L_OGG_READ = cite("OggFileRead.cpp", "COggFileRead::Open", "0x005246a0")
L_MUSIC = cite("PCMusic.cpp", "CPCMusic::DevicePlay", "0x00515350")
L_FMV = cite("DXFMV.cpp", "CDXFMV::Play", "0x0053f190")
L_FEVIDEO = cite("DXFrontEndVideo.cpp", "CDXFrontEndVideo::Open", "0x005412e0")
L_BRIEFING = cite("FEPBriefing.cpp", "CFEPBriefing::ActiveNotification", "0x00452460")
L_TEXT = cite("text.cpp", "CText::Init", "0x004f2150")
L_PARTICLES = cite("ParticleSet.cpp", "CParticleSet::LoadAllFromDisk", "0x004cda60")
L_HEADERS = cite("world.cpp", "CWorld::LoadHeader", "0x0050d4c0")
L_PHYSICS = cite("WorldPhysicsManager.cpp", "UPhysicsManager::Reload", "0x00510800")
# UBattleEngineConfigurations::Load (0x0040f180) reads a world header's configuration names; the .dat file is read by
# UPhysicsManager::Reload -> UBattleEngineDataManager::Load -> CBattleEngineData::Load (tools/game_tables_decode.py).
L_BECONFIG = gtd.L_BE_RELOAD + " -> " + gtd.L_BE_LOAD
L_BYTESPRITE = cite("bytesprite.cpp", "CByteSprite::Load", "0x004184c0")
L_GOODIES = cite("FEPGoodies.cpp", "CFEPGoodies::Deserialise", "0x0045c870")
L_TEX_INITDEV = cite("DXTexture.cpp", "CDXTexture::InitDeviceObjects", "0x00557a90")
L_SYSTEM_RUN = cite("System.cpp", "CSystem::Run", "0x004f0330")
L_PARTICLE_FIND = cite("ParticleSet.cpp", "CParticleSet::FindByName", "0x004cd7a0")
L_PD_MESH = cite("ParticleDescriptor.cpp", "CPDMesh::Load", "0x004c4b00")
L_RTMESH_INIT = cite("rtmesh.cpp", "CRTMesh::Init", "0x004dc370")
L_BUILDING_INIT = cite("Building.cpp", "CBuilding::InitRenderThing", "0x004176c0")
L_RTBUILDING_INIT = cite("RTBuilding.cpp", "CRTBuilding::Init", "0x004db8f0")
L_WEAPON_LANG = cite("CPhysicsScriptStatements.cpp", "CWeaponLanguageName::Apply", "0x0043e660")
L_WEAPON_ICON = cite("CPhysicsScriptStatements.cpp", "CWeaponIconName::Apply", "0x00434f20")
L_WEAPON_ICON_FORMAT = (cite("BattleEngineDataManager.cpp", "CBattleEngineData::AccumulateResources (hud\\%s.tga)", "n/a")
                        + "; " + cite("BattleEngineJetPart.cpp", "CBattleEngineJetPart::AccumulateResources", "n/a"))
L_UNIT_WEAPON = cite("Unit.cpp", "CUnit::EnableWeapon / DisableWeapon", "0x004fe2b0")
L_UNIT_SPAWNER = cite("Unit.cpp", "CUnit::EnableSpawner / DisableSpawner", "0x004fe390")
L_SCRIPT_GOODIE = cite("MissionScript/IScript.cpp", "IScript::SetGoodieState / GetGoodieState", "0x00533a70")
L_SCRIPT_HELP = cite("MissionScript/IScript.cpp", "IScript::AddHelpMessage", "0x00533b30")
L_PCTEXT_GET = cite("PCText.cpp", "Localization_GetStringById", "0x00524830")
L_SCRIPT_CONTAINED = cite("MissionScript/IScript.cpp", "IScript::NumContained", "0x00535d70")

# Survey families: (id, matcher on the lower-cased relative path, content kind, loader, existing parser, status).
# Status: "catalogued" = this tool emits asset records; "parsed-elsewhere" = a repository tool parses it but this phase
# does not catalogue it; "unparsed" = no repository parser reads its contents; "not-content" = code, install metadata.
FAMILIES = (
    ("lvlr-resource-archive", lambda p: p.startswith("data/resources/") and p.endswith("_res_pc.aya")
     and p.count("/") == 2, "archive (textures, meshes, world, goodies)", L_READ_RESOURCES + "; name: " + L_RESOURCE_NAME,
     "tools/aya_archive_inventory.py; tools/cmsh_animation_usage_census.py", "catalogued"),
    ("dds-texture-dxtn", lambda p: p.startswith("data/resources/dxtntextures/") and p.endswith(".aya"),
     "texture", L_TEX_LOADFRAME, "tools/dds_census.py", "catalogued"),
    ("dds-texture-uncompressed", lambda p: p.startswith("data/resources/textures/") and p.endswith(".aya"),
     "texture", L_TEX_LOADFRAME, "tools/dds_census.py", "catalogued"),
    ("cmsh-mesh", lambda p: p.startswith("data/resources/meshes/") and p.endswith(".aya"),
     "mesh + animation", L_MESH_DESERIALIZE + "; " + L_PART_DESERIALIZE + "; " + L_MESH_VB,
     "tools/cmsh_static_preview.py; tools/cmsh_grammar_walk.py", "catalogued"),
    ("xap-sample-bank", lambda p: p.startswith("data/sounds/") and p.endswith(".xap"),
     "sound effects", L_XAP, "tools/xap_bank_walk.py", "catalogued"),
    ("ogg-music", lambda p: p.startswith("data/music/") and p.endswith(".ogg"),
     "music", L_MUSIC + " (CPCMusic::DeviceAddDirectoryExtsToPlaylist builds the playlist)",
     "tools/content_catalog.py (Ogg/Vorbis headers)", "catalogued"),
    ("ogg-voice", lambda p: p.startswith("data/sounds/") and p.endswith(".ogg"),
     "voice", L_VOICE + "; " + L_OGG_READ, "tools/content_catalog.py (Ogg/Vorbis headers)", "catalogued"),
    ("bink-video", lambda p: p.startswith("data/video/") and p.endswith(".vid"),
     "film", L_FMV + "; " + L_FEVIDEO + "; " + L_BRIEFING,
     "tools/content_catalog.py (Bink header)", "catalogued"),
    ("sfx-catalog", lambda p: p.startswith("data/sounds/") and p.endswith(".sfx"),
     "sound-event table", gtd.L_SFX_INIT + " -> " + L_SFX + " (the PC reads data\\sounds\\sounds.sfx only)",
     "tools/game_tables_decode.py:parse_sfx", "catalogued"),
    ("language-dat", lambda p: p.startswith("data/language/") and p.endswith(".dat"),
     "localized text", L_TEXT, "tools/language_dat_decode.py (entries, voice names, goodie titles)", "catalogued"),
    ("mission-script-msl", lambda p: p.startswith("data/missionscripts/") and (p.endswith(".msl") or p.endswith(".h")),
     "mission script source", "no runtime reader: the compiled form travels in WRES (" + wrd.L_LOADSCRIPTS + "); "
     "onsldef.msl is #included by Career.cpp and game.cpp", "inventory; contents from the compiled copies "
     "(tools/world_resources_decode.py:read_object_code, analyse_script)", "inventoried"),
    ("mission-text-txt", lambda p: p.startswith("data/missionscripts/") and p.endswith(".txt"),
     "mission text", "runtime owner unknown", "inventory only", "inventoried"),
    ("stf-text-table", lambda p: p.endswith(".stf"), "text symbol table",
     "#included by FrontEndText.cpp, MenuItem.cpp, FEPGoodies.cpp (build-time)",
     "tools/language_dat_decode.py:parse_text_stf (symbol names)", "inventoried"),
    ("particle-set-par", lambda p: p.startswith("data/particlesets/") and p.endswith(".par"),
     "particle effects", L_PARTICLES, "tools/particle_set_walk.py; tools/content_catalog.py "
     "(descriptor coordinates, types, textures, meshes, internal references)", "catalogued"),
    ("world-headers-dat", lambda p: p == "data/worldheaders.dat", "level headers", L_HEADERS,
     "tools/worldheaders_decode.py", "catalogued"),
    ("default-physics-dat", lambda p: p == "data/default physics.dat", "physics/unit definitions", L_PHYSICS,
     "tools/physics_values_decode.py; tools/content_catalog.py (all 9 statement kinds, typed values, joins)", "catalogued"),
    ("battle-engine-config-dat", lambda p: p == "data/battle engine configurations.dat", "battle engine loadouts",
     L_BECONFIG, "tools/game_tables_decode.py:parse_battle_engine_configurations; tools/battle_engine_config_decode.py "
     "(byte spans)", "catalogued"),
    ("dial-raw", lambda p: p == "data/dial.raw", "HUD sprite (raw 8-bit indexed frames)",
     L_BYTESPRITE + " (data\\%s.raw, 16x16, max 20 frames, key 4; DXCompass.cpp)",
     "tools/content_catalog.py:catalog_images", "catalogued"),
    ("splash-tga", lambda p: p.startswith("data/textures/") and p.endswith(".tga"), "image",
     "onslaught-decomp src/System.cpp CSystem::Init @0x004efb10 / " + L_SYSTEM_RUN + " -> " + L_TEX_FIND + " -> "
     + L_TEX_INITDEV + " (gFMVSplash in " + L_FMV + ")",
     "tools/media_readers.py:walk_tga; tools/content_catalog.py:catalog_images", "catalogued"),
    ("manual", lambda p: p.startswith("manuals/"), "manual (HTML and images)", "not read by the game", "none",
     "not-content"),
    ("executable-code", lambda p: "/" not in p and (p.endswith(".exe") or p.endswith(".dll")), "code",
     "operating system", "none", "not-content"),
    ("install-metadata", lambda p: "/" not in p and p.endswith((".txt", ".log", ".bea")),
     "install/runtime state", "various", "none", "not-content"),
    ("save-game", lambda p: p.startswith("savegames/"), "career save", "career loader", "companion", "not-content"),
)

# The CDXTexture record inside a TEXT payload: DXTX(8) CTEX(8) then the 0x158-byte object; its CTexture core sits at
# object +0x08 (field layout: onslaught-decomp src/Texture.h, src/DXTexture.h). Offsets below are payload offsets.
TEXT_OBJECT = 16
TEXT_CORE = TEXT_OBJECT + 8
TEX_FORMAT_NAMES = {0: "UNKNOWN", 1: "A1R5G5B5", 2: "A4R4G4B4", 3: "X8R8G8B8", 4: "A8R8G8B8", 5: "R5G6B5",
                    6: "DXT1", 7: "DXT2", 8: "DXT4", 9: "V8U8", 10: "Q8W8V8U8"}  # CDXTexture::FormatToString
PATH_NAME_LIMIT = 0x41  # LoadFrame's path cut: a file part longer than 65 characters keeps 61 and gains ".aya"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fold(value: str) -> str:
    """stricmp equality key (the loaders compare names case-insensitively)."""
    return value.replace("/", "\\").casefold()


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


def _open_regular_nofollow(path: Path) -> int:
    raw = Path(path)
    if ".." in raw.parts:
        raise CatalogInputError(f"not a regular file (parent traversal in path): {path}")
    abs_path = Path(os.path.abspath(raw))
    parts = abs_path.parts
    if len(parts) < 2:
        raise CatalogInputError(f"not a regular file: {path}")
    if hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW"):
        dir_flags = (
            os.O_RDONLY
            | os.O_DIRECTORY
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
        )
        file_flags = (
            os.O_RDONLY
            | os.O_NOFOLLOW
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_CLOEXEC", 0)
            | getattr(os, "O_BINARY", 0)
        )
        current_fd: int | None = None
        try:
            current_fd = os.open(parts[0], dir_flags)
            for index, component in enumerate(parts[1:]):
                is_last = index == len(parts) - 2
                child_fd = os.open(component, file_flags if is_last else dir_flags, dir_fd=current_fd)
                os.close(current_fd)
                current_fd = child_fd
            return current_fd
        except OSError as error:
            if current_fd is not None:
                os.close(current_fd)
            raise CatalogInputError(f"could not safely open selected file: {path}") from error
    if _has_traversal_or_reparse(abs_path):
        raise CatalogInputError(f"not a regular file (symlink or reparse component): {path}")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        return os.open(abs_path, flags)
    except OSError as error:
        raise CatalogInputError(f"could not safely open selected file: {path}") from error


def read_install_file(path: Path) -> bytes:
    """Read a bounded regular file once, refusing ancestor/leaf symlinks, '..' traversal, or identity changes."""
    def identity(info: os.stat_result) -> tuple[int, ...]:
        return (info.st_dev, info.st_ino, info.st_mode, info.st_nlink, info.st_size, info.st_mtime_ns, info.st_ctime_ns)

    raw_path = Path(path)
    if ".." in raw_path.parts:
        raise CatalogInputError(f"not a regular file (parent traversal in path): {path}")
    abs_path = Path(os.path.abspath(raw_path))
    try:
        path_before = abs_path.lstat()
        if not stat.S_ISREG(path_before.st_mode):
            raise CatalogInputError(f"not a regular file: {path}")
        if _has_traversal_or_reparse(abs_path):
            raise CatalogInputError(f"not a regular file (symlink or reparse component): {path}")
    except CatalogInputError:
        raise
    except OSError as error:
        raise CatalogInputError(f"could not safely open selected file: {path}") from error
    fd = _open_regular_nofollow(abs_path)
    try:
        before = os.fstat(fd)
        if not stat.S_ISREG(before.st_mode) or identity(before) != identity(path_before):
            raise CatalogInputError(f"file changed while it was read: {path}")
        if before.st_size > MAX_FILE_BYTES:
            raise CatalogInputError(f"file exceeds the {MAX_FILE_BYTES}-byte admission limit: {path}")
        chunks, total = [], 0
        while total < before.st_size:
            chunk = os.read(fd, min(1 << 20, before.st_size - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        after = os.fstat(fd)
        try:
            if _has_traversal_or_reparse(abs_path):
                raise CatalogInputError(f"file changed while it was read: {path}")
            path_after = abs_path.lstat()
        except CatalogInputError:
            raise
        except OSError as error:
            raise CatalogInputError(f"file changed while it was read: {path}") from error
        if total != before.st_size or identity(after) != identity(before) or identity(path_after) != identity(before):
            raise CatalogInputError(f"file changed while it was read: {path}")
        return b"".join(chunks)
    finally:
        os.close(fd)


def evidence(kind: str, source: str, rule: str) -> dict:
    return {"kind": kind, "source": source, "rule": rule}


def relation(rtype: str, target: str | None, status: str, ev: list[dict], **extra) -> dict:
    row = {"type": rtype, "target": target, "status": status, "evidence": ev}
    row.update(extra)
    return row


def base_record(asset_id: str, atype: str, name: str, container: str, container_sha: str, *, envelope: str,
                offset: int | None, length: int, raw_sha: str, sha_scope: str, parser: str,
                chunk_path: list[int] | None = None) -> dict:
    return {
        "schema": ASSET_SCHEMA, "id": asset_id, "type": atype, "name": name,
        "source": {"container": container, "containerSha256": container_sha, "envelope": envelope,
                   "offset": offset, "chunkPath": chunk_path or [], "length": length},
        "sha256": raw_sha, "sha256Scope": sha_scope,
        "description": {"text": None, "evidence": None},
        "relationships": [], "upscale": None,
        "provenance": {"tool": TOOL, "parser": parser, "schemaVersion": SCHEMA_VERSION},
    }


# ---------------------------------------------------------------------------------------------------------- survey
def walk_install(game: Path) -> list[dict]:
    """Every entry below the install. A link or special file, including a link to a directory (which os.walk lists
    among the directories and does not enter), is a non-regular row: it is listed, never followed. A folder that cannot
    be listed, or lists its names but cannot be searched, is refused (CatalogInputError) rather than its files silently
    left out."""
    raw_game = Path(game)
    if _has_traversal_or_reparse(raw_game) or not raw_game.is_dir():
        raise CatalogInputError("the selected folder is a link or is not a directory")
    game = Path(os.path.abspath(raw_game))

    def unlistable(error: OSError) -> None:
        where = Path(error.filename) if error.filename else game
        name = where.relative_to(game).as_posix() if where.is_relative_to(game) else "the selected folder"
        raise CatalogInputError(f"{name}: a folder the walk cannot list ({error.strerror})") from error

    rows = []
    for dirpath, dirnames, filenames in os.walk(game, onerror=unlistable, followlinks=False):
        dirnames.sort()
        try:
            os.stat(os.path.join(dirpath, "."))
            linked = sorted(
                name for name in dirnames
                if discovery.is_reparse((Path(dirpath) / name).lstat())
            )
            dirnames[:] = [name for name in dirnames if name not in linked]
            for filename in sorted(filenames + linked):
                full = Path(dirpath) / filename
                info = full.lstat()
                rel = full.relative_to(game).as_posix()
                if discovery.is_reparse(info) or not stat.S_ISREG(info.st_mode):
                    rows.append({"path": rel, "size": None, "family": "non-regular", "sha256": None})
                    continue
                rows.append({"path": rel, "size": info.st_size, "family": classify(rel)})
        except OSError as error:  # a folder that lists its names but cannot be searched, so its entries cannot be examined
            name = Path(dirpath).relative_to(game).as_posix()
            raise CatalogInputError(f"{name}: a folder the walk cannot search ({error.strerror})") from error
    return rows


def classify(rel: str) -> str:
    lower = rel.casefold()
    for family, match, *_ in FAMILIES:
        if match(lower):
            return family
    return "unclassified"


def build_survey(files: list[dict]) -> dict:
    by_family: dict[str, list[dict]] = collections.defaultdict(list)
    for row in files:
        by_family[row["family"]].append(row)
    families = []
    for family, _match, kind, loader, parser, status in FAMILIES:
        rows = by_family.get(family, [])
        extensions = collections.Counter(PurePosixPath(r["path"]).suffix.casefold() or "(none)" for r in rows)
        families.append({"family": family, "contentKind": kind, "files": len(rows),
                         "bytes": sum(r["size"] or 0 for r in rows), "extensions": dict(sorted(extensions.items())),
                         "loader": loader, "existingParser": parser, "status": status})
    unclassified = sorted(r["path"] for r in by_family.get("unclassified", []) + by_family.get("non-regular", []))
    return {"schema": SURVEY_SCHEMA, GENERATED_MARKER: True, "files": len(files),
            "bytes": sum(r["size"] or 0 for r in files), "families": families, "unclassified": unclassified}


# -------------------------------------------------------------------------------------------------------- textures
TEXTURE_FILE_RE = re.compile(r"^(?P<mustbe>mustbe_)?(?P<name>.*)\((?P<frame>[0-9]+)\)(?P<format>[A-Za-z0-9]*)\.aya$",
                             re.IGNORECASE)


def texture_upscale(meta: dict, source_format: str | None) -> dict:
    stored = meta.get("stored_format")
    header = meta.get("header") or {}
    width, height = header.get("width"), header.get("height")
    valid = meta.get("status") == "valid"
    alpha = (meta.get("alpha") or {}).get("classification", "unknown") if valid else "unknown"
    mips = len(meta.get("mips") or []) if valid else 0
    compressed = stored.startswith("DXT") if valid else None
    # DXT2/4 declare premultiplied alpha; DXT3/5 declare non-premultiplied alpha. DXT1 and admitted RGB
    # layouts do not establish an association, and an unadmitted header does not establish a valid format.
    association = {"DXT2": True, "DXT3": False, "DXT4": True, "DXT5": False}.get(stored) if valid else None
    treatment = []
    if compressed:
        treatment.append("the admitted format uses DXT block compression; inspect decoded pixels and validate "
                         "replacement compression against the intended renderer")
    if association is True:
        treatment.append("the DXT format declares premultiplied alpha; validate association and zero-alpha handling "
                         "before choosing a replacement conversion")
    if alpha == "binary":
        treatment.append("top-mip alpha contains only fully opaque or transparent texels; check mask coverage "
                         "when evaluating a replacement")
    elif alpha == "graded":
        treatment.append("top-mip alpha contains intermediate values; check alpha handling when evaluating a replacement")
    if valid and width and height and max(width, height) <= 32:
        treatment.append("very small source: consider redrawing rather than upscaling")
    if mips > 1:
        treatment.append("validate the replacement mip chain and its transitions against the intended renderer")
    return {"sourceResolution": [width, height], "storedFormat": stored, "sourceFormat": source_format,
            "mipLevels": mips, "alpha": alpha, "compressed": compressed, "palette": None,
            "premultipliedAlpha": association,
            "tiling": {"status": "no-mesh-evidence", "uvRange": None, "meshes": 0},
            "suggestedTreatment": treatment,
            "treatmentBasis": ("admitted format convention and top-mip alpha; mesh UV evidence is separate; "
                               "no visual review or renderer validation" if valid else
                               "texture not admitted; no processing treatment is inferred")}


def catalog_dds_header(header: dict | None) -> dict | None:
    """Selected raw DDS header values, not a claim that the payload is valid or the image is visually correct."""
    if header is None:
        return None
    pixel = header["pixel_format"]
    return {"flags": header["flags"], "pitchOrLinearSize": header["pitch"], "depth": header["depth"],
            "declaredMipCount": header["mips"], "caps1": header["caps1"], "caps2": header["caps2"],
            "pixelFormat": {"flags": pixel["flags"], "fourCCBytesHex": pixel["fourcc_hex"],
                            "rgbBitCount": pixel["bits"], "rgbaMasks": list(pixel["masks"])}}


def catalog_textures(game: Path, files: list[dict]) -> tuple[list[dict], dict[str, dict]]:
    """One record per loose DDS-in-AYA file. Returns the records and a folded relative-path index."""
    records, index = [], {}
    for row in files:
        if row["family"] not in ("dds-texture-dxtn", "dds-texture-uncompressed"):
            continue
        rel = row["path"]
        source = read_install_file(game / rel)
        try:
            meta = dds_census.texture_metadata(source, envelope="aya")
        except dds_census.TextureError as error:
            meta = {
                "status": "malformed",
                "source": {"envelope": "aya", "size": len(source), "sha256": sha256(source)},
                "dds": None, "header": None, "stored_format": None, "mips": [],
                "alpha": {"classification": "unknown", "scope": "top-mip-valid-texels", "reason": "texture not admitted"},
                "problems": [str(error)],
            }
        filename = PurePosixPath(rel).name
        match = TEXTURE_FILE_RE.match(filename)
        logical = frame = source_format = None
        truncated = len(filename) == 4 + 0x3D and match is None
        if match:
            logical = match.group("name").replace("%", "\\")
            frame = int(match.group("frame"))
            source_format = match.group("format").upper() or None
            if source_format not in TEX_FORMAT_NAMES.values():
                truncated, source_format = True, None
        name = logical or filename
        dds = meta.get("dds") or {}
        rec = base_record("texture:" + rel.casefold(), "texture", name, rel, meta["source"]["sha256"],
                          envelope="aya-zlib-members(dds)", offset=0, length=dds.get("size") or 0,
                          raw_sha=dds.get("sha256") or meta["source"]["sha256"],
                          sha_scope="inflated DDS file" if dds else "stored container (did not inflate)",
                          parser="tools/dds_census.py:texture_metadata")
        header = meta.get("header") or {}
        rec["texture"] = {
            "status": meta["status"], "shelf": PurePosixPath(rel).parent.name,
            "mustbe": bool(match and match.group("mustbe")), "frame": frame,
            "sourceFormatFromName": source_format, "fileNameTruncated": truncated,
            "width": header.get("width"), "height": header.get("height"), "storedFormat": meta.get("stored_format"),
            "ddsHeader": catalog_dds_header(meta.get("header")),
            # Offsets and hashes describe stored mip bytes inside the inflated
            # DDS, not offsets in the compressed AYA or decoded image pixels.
            "mips": [{"index": m["index"], "width": m["width"], "height": m["height"],
                      "ddsOffset": m["offset"], "length": m["length"], "sha256": m["sha256"]}
                     for m in meta["mips"]],
            "alpha": meta.get("alpha"), "problems": meta.get("problems") or []}
        rec["upscale"] = texture_upscale(meta, source_format)
        records.append(rec)
        index[rel.casefold()] = rec
    return records, index


DIAL_FRAME_SIDE = 16
DIAL_FRAME_BYTES = DIAL_FRAME_SIDE * DIAL_FRAME_SIDE
DIAL_MAX_FRAMES = 20
DIAL_TRANSPARENCY_KEY = 4
DIAL_PALETTE_A4R4G4B4 = ["0x0000", "0x2222", "0x2444", "0x2666"]  # CDXCompass::DrawThreats (DXCompass.cpp)


def catalog_images(game: Path, files: list[dict]) -> list[dict]:
    """Standalone non-DDS image assets read directly from disk: data/textures/*.tga (splash.tga) and data/Dial.raw."""
    records = []
    for row in files:
        fam, rel = row["family"], row["path"]
        if fam not in ("splash-tga", "dial-raw"):
            continue
        data = read_install_file(game / rel)
        digest = sha256(data)
        name = PurePosixPath(rel).name
        if fam == "splash-tga":
            rec = base_record("image:" + rel.casefold(), "image", name, rel, digest, envelope="tga", offset=0,
                              length=len(data), raw_sha=digest, sha_scope="whole file",
                              parser="tools/media_readers.py:walk_tga + " + TOOL + ":catalog_images")
            rec["provenance"]["loader"] = (L_SYSTEM_INIT + "; " + L_SYSTEM_RUN + " -> " + L_TEX_FIND + " -> "
                                           + L_TEX_INITDEV + "; " + L_FMV)
            try:
                walk = media_readers.walk_tga(data)
            except media_readers.FormatError as error:
                rec["image"] = {"status": "unparsed", "format": "tga", "width": None, "height": None,
                                "reason": str(error)}
            else:
                facts = walk.facts
                alpha_bits = facts["descriptor"] & 0x0F
                rec["image"] = {"status": "parsed", "format": "tga", "width": facts["width"],
                                "height": facts["height"], "bitsPerPixel": facts["bitsPerPixel"],
                                "descriptor": facts["descriptor"], "alphaBits": alpha_bits,
                                "role": "fmv-splash" if name.casefold() == "splash.tga" else "standalone-tga"}
                rec["upscale"] = {"sourceResolution": [facts["width"], facts["height"]],
                                  "storedFormat": f"TGA-{facts['bitsPerPixel']}bpp", "sourceFormat": "TGA",
                                  "mipLevels": 1, "alpha": "graded" if alpha_bits else "none", "compressed": False,
                                  "palette": None, "premultipliedAlpha": None,
                                  "tiling": {"status": "no-mesh-evidence", "uvRange": None, "meshes": 0},
                                  "suggestedTreatment": ["uncompressed TGA source; preserve aspect ratio and dimensions for fullscreen FMV splash"],
                                  "treatmentBasis": "rule-derived from TGA header; no visual review"}
            records.append(rec)
        else:
            rec = base_record("image:" + rel.casefold(), "image", name, rel, digest, envelope="byte-sprite", offset=0,
                              length=len(data), raw_sha=digest, sha_scope="whole file",
                              parser=TOOL + ":catalog_images")
            rec["provenance"]["loader"] = L_BYTESPRITE + " (CCompass::PlatformInit, CDXCompass::DrawThreats, DXCompass.cpp)"
            whole_frames = len(data) // DIAL_FRAME_BYTES
            frame_opaque = []
            stopping_frame = None
            for fi in range(min(DIAL_MAX_FRAMES, whole_frames)):
                chunk = data[fi * DIAL_FRAME_BYTES:(fi + 1) * DIAL_FRAME_BYTES]
                opaque = sum(1 for b in chunk if b < DIAL_TRANSPARENCY_KEY)
                if opaque == 0:
                    stopping_frame = fi
                    break
                frame_opaque.append(opaque)
            frames_read = (stopping_frame + 1) if stopping_frame is not None else min(DIAL_MAX_FRAMES, whole_frames)
            bytes_read = frames_read * DIAL_FRAME_BYTES
            trailing = len(data) - bytes_read
            rec["image"] = {
                "status": "parsed" if whole_frames > 0 else "unparsed",
                "format": "byte-sprite-8bit-indexed", "width": DIAL_FRAME_SIDE, "height": DIAL_FRAME_SIDE,
                "maxFrames": DIAL_MAX_FRAMES, "transparencyKey": DIAL_TRANSPARENCY_KEY,
                "framesLoaded": len(frame_opaque), "stoppingFrame": stopping_frame,
                "bytesRead": bytes_read, "trailingBytes": trailing, "wholeFramesByLength": whole_frames,
                "frameOpaquePixels": frame_opaque, "usedFramesInDrawThreats": [0, 1, 2],
                "paletteA4R4G4B4": DIAL_PALETTE_A4R4G4B4,
                "role": "hud-compass-dial",
            }
            if whole_frames > 0:
                rec["upscale"] = {
                    "sourceResolution": [DIAL_FRAME_SIDE, DIAL_FRAME_SIDE],
                    "storedFormat": "8-bit indexed byte-sprite", "sourceFormat": None,
                    "mipLevels": 1, "alpha": "binary", "compressed": False,
                    "palette": None, "premultipliedAlpha": None,
                    "tiling": {"status": "no-mesh-evidence", "uvRange": None, "meshes": 0},
                    "suggestedTreatment": [
                        f"very small 16x16 indexed HUD sprite ({len(frame_opaque)} loaded frame(s); "
                        "retail DrawThreats draws frames 0-2): redraw cleanly rather than upscaling"],
                    "treatmentBasis": "rule-derived from CByteSprite::Load (16x16, key 4); no visual review"}
            records.append(rec)
    return records


def expected_texture_file(name: str, frame: int, tex_format: int, compressible: bool) -> str:
    """CDXTexture::LoadFrame's resource path with the default -dxtntextures setting (BuildTextureFramePath)."""
    flat = name.replace("\\", "%")
    if compressible:
        shelf, prefix = "dxtntextures", ""
    else:
        shelf, prefix = "textures", "mustbe_"
    file_part = f"{prefix}{flat}({frame}){TEX_FORMAT_NAMES.get(tex_format, 'nk')}.aya"
    if len(file_part) > PATH_NAME_LIMIT:
        file_part = file_part[:PATH_NAME_LIMIT - 4] + ".aya"
    return f"data/resources/{shelf}/{file_part}"


def find_install_file(game: Path, rel: str) -> Path | None:
    """Resolve a loader path including directories and non-regular entries absent from the file survey."""
    try:
        return discovery.resolve_path(game, rel)
    except discovery.DiscoveryError as error:
        raise CatalogInputError(str(error)) from error


def parse_text_record(payload: bytes) -> dict:
    texture = packed.parse_serialized_texture(payload, platform="PC")
    u8 = lambda o: payload[o]
    i16 = lambda o: struct.unpack_from("<h", payload, o)[0]
    i32 = lambda o: struct.unpack_from("<i", payload, o)[0]
    return {
        "name": texture.name, "width": texture.width, "height": texture.height,
        "frames": len(texture.frames), "mipLevelsPerFrame": [len(f.mips) for f in texture.frames],
        "texFormat": i32(TEXT_OBJECT + 0x144), "requestedFormat": i32(TEXT_CORE + 0xA0),
        "levels": i32(TEXT_OBJECT + 0x148), "resourceLevels": i16(TEXT_OBJECT + 0x156),
        "compressible": u8(TEXT_OBJECT + 0x154), "mipFilter": i32(TEXT_OBJECT + 0x13C),
        "blendMode": i32(TEXT_CORE + 0x80), "lit": i32(TEXT_CORE + 0xAC),
        "uvTransform": [v if v == v and abs(v) != float("inf") else None
                        for v in struct.unpack_from("<4f", payload, TEXT_CORE + 0x84)],
    }


# -------------------------------------------------------------------------------------------------------- archives
ARCHIVE_RE = re.compile(r"^(?:(?P<level>[0-9]{3})|goodie_(?P<goodie>[0-9]+)|(?P<special>base|frontend|loading))"
                        r"_res_pc\.aya$", re.IGNORECASE)


def catalog_archives(game: Path, texture_index: dict[str, dict], loose_meshes: dict[str, dict],
                     collect: dict | None = None) -> tuple[list[dict], list[dict], list[tuple[str, bytes, dict]], dict]:
    """Archive records, texture-descriptor records, anonymous embedded mesh streams and per-archive mesh names."""
    archives, descriptors = [], {}
    embedded: list[tuple[str, bytes, dict]] = []
    stats = collections.Counter()
    try:
        resource_root = discovery.resolve_path(game, "data/resources", want_dir=True)
        paths = sorted(discovery.pc_resource_files(resource_root)) if resource_root is not None else []
    except discovery.DiscoveryError as error:
        raise CatalogInputError(str(error)) from error
    for path in paths:
        rel = path.relative_to(Path(os.path.abspath(game))).as_posix()
        source = read_install_file(path)
        source_sha = sha256(source)
        match = ARCHIVE_RE.match(PurePosixPath(rel).name)
        kind = ("level" if match and match.group("level") else "goodie" if match and match.group("goodie")
                else (match.group("special").casefold() if match else "unknown"))
        try:
            raw, chunks, members, _env = aai.decode_archive_envelope(source, "pc-chunked-zlib")
        except (ValueError, zlib.error, struct.error) as error:
            rec = base_record("archive:" + rel.casefold(), "resource-archive", PurePosixPath(rel).name, rel, source_sha,
                              envelope="aya-zlib-members(lvlr-tag-stream)", offset=0, length=0,
                              raw_sha=source_sha, sha_scope="stored container (did not decode)",
                              parser="tools/aya_archive_inventory.py:decode_archive_envelope")
            rec["archive"] = {"kind": kind, "members": 0, "topLevelChunks": 0, "tagCounts": {}, "meshChunks": [],
                              "status": "unparsed", "reason": str(error)}
            if kind == "level":
                level = int(match.group("level"))
                rec["archive"]["level"] = level
                rec["relationships"].append(relation(
                    "resources-of-level", f"level:{level:03d}", "resolved",
                    [evidence("loader-code", L_RESOURCE_NAME, 'level N reads data\\Resources\\%03d_res_%s.aya')],
                    targetKind="logical-level"))
            elif kind == "goodie":
                rec["archive"]["goodie"] = int(match.group("goodie"))
            archives.append(rec)
            stats["archivesUnparsed"] += 1
            continue
        rec = base_record("archive:" + rel.casefold(), "resource-archive", PurePosixPath(rel).name, rel, source_sha,
                          envelope="aya-zlib-members(lvlr-tag-stream)", offset=0, length=len(raw),
                          raw_sha=sha256(raw), sha_scope="inflated LVLR tag stream",
                          parser="tools/aya_archive_inventory.py:decode_archive_envelope")
        tags = collections.Counter(c.tag for c in chunks)
        if tags["WRES"] > 1:
            raise CatalogInputError(f"resource archive {rel}: ambiguous world layout (multiple WRES chunks)")
        rec["archive"] = {"kind": kind, "members": members, "topLevelChunks": len(chunks),
                          "tagCounts": dict(sorted(tags.items()))}
        if kind == "level":
            level = int(match.group("level"))
            rec["archive"]["level"] = level
            rec["relationships"].append(relation(
                "resources-of-level", f"level:{level:03d}", "resolved",
                [evidence("loader-code", L_RESOURCE_NAME, 'level N reads data\\Resources\\%03d_res_%s.aya')],
                targetKind="logical-level"))
        elif kind == "goodie":
            rec["archive"]["goodie"] = int(match.group("goodie"))
        mesh_rows = []
        for chunk in chunks:
            payload = raw[chunk.offset + 8:chunk.offset + 8 + chunk.size]
            if chunk.tag == "TEXT":
                stats["textChunks"] += 1
                add_descriptor(descriptors, rel, source_sha, chunk.index, chunk.offset + 8, payload, texture_index,
                               stats)
            elif chunk.tag == "MESH":
                stats["meshChunks"] += 1
                try:
                    _key, display, method = cross.logical_key("MESH", payload)
                except ValueError as error:
                    mesh_rows.append({"chunk": chunk.index, "status": "unparsed", "reason": str(error)})
                    continue
                name_at = 16 if method.startswith("PMSH/PMS2") else 8
                runtime_id = (struct.unpack_from("<i", payload, name_at + 300)[0]
                              if len(payload) >= name_at + 304 else None)
                if display:
                    target_file = f"data/resources/meshes/m_{display}.aya".casefold()
                    target = loose_meshes.get(target_file)
                    mesh_rows.append({"chunk": chunk.index, "name": display, "nameField": method,
                                      "runtimeId": runtime_id, "target": target["id"] if target else None})
                    stats["namedMeshResolved" if target else "namedMeshUnresolved"] += 1
                else:
                    try:
                        stream, stream_offset = meshcensus._direct_embedded_cmsh_with_offset(payload)
                    except ValueError as error:
                        mesh_rows.append({"chunk": chunk.index, "name": "", "status": "unparsed",
                                          "reason": str(error)})
                        stats["embeddedMeshUnparsed"] += 1
                        continue
                    offset = chunk.offset + 8 + stream_offset
                    embedded.append((rel, stream, {"archive": rec, "chunk": chunk.index, "offset": offset,
                                                   "archiveSha": source_sha}))
                    mesh_rows.append({"chunk": chunk.index, "name": "", "runtimeId": runtime_id,
                                      "target": f"mesh:embedded:{rel.casefold()}#{chunk.index}"})
                    stats["embeddedMeshes"] += 1
            elif chunk.tag == "WRES":
                try:
                    world_chunks = aai.parse_top_level_chunks_bounded(payload)
                except ValueError as error:
                    raise CatalogInputError(f"resource archive {rel}: ambiguous or invalid world layout") from error
                if sum(c.tag == "WRLD" for c in world_chunks) != 1:
                    raise CatalogInputError(f"resource archive {rel}: ambiguous or invalid world layout")
                if collect is not None:
                    collect_chunk(collect, rel, rec, source_sha, chunk, payload, descriptors, texture_index, stats)
            elif collect is not None and chunk.tag not in ("LVLR", "TARG", "AYAD"):
                collect_chunk(collect, rel, rec, source_sha, chunk, payload, descriptors, texture_index, stats)
        rec["archive"]["meshChunks"] = mesh_rows
        if collect is not None:
            counts = collections.Counter(m.get("runtimeId") for m in mesh_rows if m.get("runtimeId") is not None)
            collect["meshIds"][rel] = {m["runtimeId"]: m["target"] for m in mesh_rows
                                       if counts[m.get("runtimeId")] == 1 and m.get("target")}
        for mrow in mesh_rows:
            if mrow.get("target"):
                rule = ("a named MESH record opens data\\resources\\meshes\\m_<name>.aya" if mrow.get("name")
                        else "an unnamed MESH record carries its CMSH stream inline (PMS2 + 309-byte header)")
                rec["relationships"].append(relation(
                    "loads-mesh", mrow["target"], "resolved",
                    [evidence("loader-code", L_READ_RESOURCES + " -> " + L_MESH_DESERIALIZE, rule),
                     evidence("data", rel, f"MESH chunk {mrow['chunk']}")], chunk=mrow["chunk"]))
            elif mrow.get("name"):
                rec["relationships"].append(relation(
                    "loads-mesh", None, "unresolved", [evidence("data", rel, f"MESH chunk {mrow['chunk']}")],
                    targetName=mrow["name"], chunk=mrow["chunk"]))
        archives.append(rec)
    for desc in descriptors.values():
        occurrences = desc["textureDescriptor"]["occurrences"]
        archive_ids = sorted({"archive:" + o["archive"].casefold() for o in occurrences})
        for archive_id in archive_ids:
            desc["relationships"].append(relation(
                "loaded-by-archive", archive_id, "resolved",
                [evidence("loader-code", L_READ_RESOURCES + " -> " + L_TEX_DESERIALIZE,
                          "each TEXT chunk, and the texture records inside IMPS, PLAT and GDIE, deserialize one "
                          "texture (CDXImposter::DeserializeAll, CPCPlatform::Deserialize, CFEPGoodies::Deserialise)")]))
    return archives, list(descriptors.values()), embedded, stats


def add_descriptor(descriptors: dict, rel: str, archive_sha: str, chunk_index: int, offset: int, payload: bytes,
                   texture_index: dict, stats: collections.Counter, via: str = "TEXT") -> str:
    """Record one serialized texture (a DXTX payload) and return its descriptor id."""
    payload_sha = sha256(payload)
    occurrence = {"archive": rel, "chunk": chunk_index, "offset": offset, "via": via}
    if payload_sha in descriptors:
        descriptors[payload_sha]["textureDescriptor"]["occurrences"].append(occurrence)
        return descriptors[payload_sha]["id"]
    try:
        fields = parse_text_record(payload)
    except (ValueError, struct.error) as error:
        stats["textUnparsed"] += 1
        rec = base_record(f"texture-descriptor:unparsed:{payload_sha[:16]}", "texture-descriptor", "", rel,
                          archive_sha, envelope=f"lvlr-chunk({via})", offset=offset, length=len(payload),
                          raw_sha=payload_sha, sha_scope="DXTX texture record", parser=TOOL + ":parse_text_record",
                          chunk_path=[chunk_index])
        rec["textureDescriptor"] = {"status": "unparsed", "reason": str(error), "occurrences": [occurrence]}
        descriptors[payload_sha] = rec
        return rec["id"]
    name = fields["name"]
    rec = base_record(f"texture-descriptor:{fold(name)}:{payload_sha[:12]}", "texture-descriptor", name, rel,
                      archive_sha, envelope=f"lvlr-chunk({via})", offset=offset, length=len(payload),
                      raw_sha=payload_sha, sha_scope="DXTX texture record (DXTX/CTEX/TFRM)",
                      parser="tools/aya_texture_fidelity_census.py:parse_serialized_texture + " + TOOL,
                      chunk_path=[chunk_index])
    fields["texFormatName"] = TEX_FORMAT_NAMES.get(fields["texFormat"], "nk")
    rec["textureDescriptor"] = {"status": "parsed", **fields, "occurrences": [occurrence],
                                "fieldLayout": "onslaught-decomp src/Texture.h, src/DXTexture.h"}
    for frame in range(fields["frames"]):
        expected = expected_texture_file(name, frame, fields["texFormat"], bool(fields["compressible"]))
        target = texture_index.get(expected.casefold())
        rec["relationships"].append(relation(
            "pixels-from", target["id"] if target else None, "resolved" if target else "unresolved",
            [evidence("loader-code", L_TEX_DESERIALIZE + " -> " + L_TEX_LOADFRAME,
                      "every PC caller passes fromresources=0, so each frame loads the file "
                      "data\\resources\\(dxtntextures|textures\\mustbe_)\\<name, \\ as %>(<frame>)<format>.aya "
                      "chosen by the record's compressible flag, cut to 61 characters + .aya")],
            frame=frame, expectedPath=expected))
        stats["descriptorFramesResolved" if target else "descriptorFramesUnresolved"] += 1
    descriptors[payload_sha] = rec
    return rec["id"]


# ---------------------------------------------------------------------------------------------------------- meshes
def mesh_texture_format(texture_path: str) -> int | None:
    """The format CMesh::FindTexture requests for a readable stored name; None when none is inferred (see the shared rule)."""
    return requested_texture_format(texture_path, "utf8-decoded")


def uv_ranges(mesh) -> dict[int, list[float]]:
    """Per texture slot: [umin, vmin, umax, vmax] over the vertices its strips index (every bound layer)."""
    ranges: dict[int, list[float]] = {}
    for part in mesh.file_parts():
        if not part.groups or not part.vertices:
            continue
        for group in part.groups:
            slots = {s for s in group.raw_texr_u32 if s < 0x80000000}
            if not slots:
                continue
            us, vs = [], []
            for index in set(group.indices):
                if index < len(part.vertices) and part.vertices[index].uv is not None:
                    u, v = part.vertices[index].uv
                    if u == u and abs(u) != float("inf") and v == v and abs(v) != float("inf"):
                        us.append(u)
                        vs.append(v)
            if not us:
                continue
            for slot in slots:
                r = ranges.setdefault(slot, [min(us), min(vs), max(us), max(vs)])
                r[0], r[1], r[2], r[3] = min(r[0], min(us)), min(r[1], min(vs)), max(r[2], max(us)), max(r[3], max(vs))
    return ranges


def words_to_floats(words: list[int]) -> list[float | None]:
    """Stored float32 bit patterns as numbers (None for a non-finite value, which JSON cannot carry)."""
    values = [struct.unpack("<f", struct.pack("<I", w))[0] for w in words]
    return [v if v == v and abs(v) != float("inf") else None for v in values]


def stored_part_bounds(words: list[int]) -> dict:
    """Project the stored part BBOX; no hierarchy or animation is applied.

    CMeshPart::ReadBoundingBox reads two 16-byte vectors, an i32 flag and a
    float radius. The vectors' fourth words are not coordinates. A non-finite
    field is unknown in JSON, and the stored flag is not a validity guarantee.
    """
    if len(words) != 10:
        raise ValueError("part BBOX must contain ten words")
    valid = words[8] if words[8] < 0x80000000 else words[8] - 0x100000000
    return {"center": words_to_floats(words[0:3]),
            "halfExtents": words_to_floats(words[4:7]),
            "validFlag": valid, "radius": words_to_floats([words[9]])[0]}


def mesh_summary(meta: dict) -> dict:
    known = meta.get("status") in ("parsed", "partial")
    parts = meta.get("parts") or []
    vertices = sum(p["geometry"]["originalVertexCount"] for p in parts)
    strip = sum(g["stripPrimitiveCount"] for p in parts for g in p["geometry"]["pieces"])
    tris = sum(g["distinctIndexTriangleCount"] for p in parts for g in p["geometry"]["pieces"])
    bones = sorted({b for p in parts for b in p["skinning"]["bonePartOrdinals"]})
    lods = meta.get("lodChildren") or []
    return {"status": meta.get("status"), "reason": meta.get("reason"),
            "parts": len(parts) if known else None, "vertices": vertices if known else None,
            "stripPrimitives": strip if known else None, "triangles": tris if known else None,
            "skinnedParts": sum(1 for p in parts if p["skinning"]["bonePartOrdinals"]) if known else None,
            "boneParts": len(bones) if known else None,
            "referenceParts": sum(1 for p in parts if p["geometry"]["ownership"] == "reference") if known else None,
            "partTypes": dict(sorted(collections.Counter(str(p["partType"]) for p in parts).items())) if known else None,
            "lodChildren": len(lods) if known and "LOD presence marker and decoded child disagree" not in meta.get("unknowns", []) else None,
            "lodChildParts": [None if c["model"]["status"] == "unparsed"
                              else len(c["model"].get("parts") or []) for c in lods],
            "nestedMeshDetails": [{"relationship": c["relationship"], "status": c["model"]["status"],
                                   "partCount": None if c["model"]["status"] == "unparsed"
                                   else len(c["model"].get("parts") or []),
                                   "framingPrefixBytes": c["framingPrefixBytes"],
                                   "payloadSha256": c["model"]["identity"]["payloadSha256"],
                                   "reason": c.get("relationshipReason"),
                                   "scope": c.get("relationshipScope", "unresolved; runtime loading not established")}
                                  for c in lods],
            "hierarchy": [{"ordinal": p["ordinal"], "name": p["name"], "parent": p["relations"]["parentOrdinal"],
                           "type": p["partType"], "virtualFrames": p["frameLanes"]["virtualFrameCount"],
                           "hierarchyPoses": p["frameLanes"]["hierarchyPoseCount"],
                           "bones": p["skinning"]["bonePartOrdinals"],
                           "partRecordSha256": p["recordSha256"], "partPayloadSha256": p["payloadSha256"],
                           "storedBounds": stored_part_bounds(p["boundingBoxWords"])} for p in parts]}


def catalog_mesh(stream: bytes, *, asset_id: str, name: str, container: str, container_sha: str, envelope: str,
                 offset: int, chunk_path: list[int]) -> tuple[dict, list[dict], dict]:
    record, mesh = meshcensus.mesh_record_from_stream(stream, source_path=container, archive_sha256=container_sha,
                                                      platform="pc", payload_offset=offset,
                                                      chunk_path=tuple(chunk_path),
                                                      source_context={"aya-zlib-members(cmsh)": "loose-mesh",
                                                                      "lvlr-chunk(MESH/PMSH/PMS2)": "embedded-mesh"}.get(envelope))
    meta = record["modelMetadata"]
    rec = base_record(asset_id, "mesh", name or record.get("internalName") or "", container, container_sha,
                      envelope=envelope, offset=offset, length=len(stream), raw_sha=sha256(stream),
                      sha_scope="CMSH stream (inflated)", chunk_path=chunk_path,
                      parser="tools/cmsh_static_preview.py:parse_cmsh_stream + "
                             "tools/cmsh_animation_usage_census.py:mesh_record_from_stream")
    emitters = meta.get("emitters") or {}
    emitter_rows = emitters.get("rows") or []
    emitter_count = len(emitter_rows) if emitters.get("status") in ("decoded", "absent") else None
    effect_emitters = sorted({r["name"] for r in emitter_rows if isinstance(r.get("name"), str)
                              and r["name"].startswith("_")})
    rec["mesh"] = {"internalName": record.get("internalName"), **mesh_summary(meta),
                   "textures": [], "emitters": emitter_count, "effectEmitters": effect_emitters}
    slot_uv = uv_ranges(mesh) if mesh is not None else {}
    for slot in meta.get("textures") or []:
        fmt = requested_texture_format(slot["name"], slot["nameStatus"])
        rec["mesh"]["textures"].append({"slot": slot["slotOrdinal"], "name": slot["name"],
                                        "nameStatus": slot["nameStatus"], "nameBytesSha256": slot["nameBytesSha256"],
                                        "requestedFormat": fmt,
                                        "frames": slot["declaredFrameCount"], "uvRange": slot_uv.get(slot["slotOrdinal"]),
                                        "lanes": dict(zip(slot["laneOrder"], words_to_floats(slot["storedLaneWords"][:5])))
                                        if slot["declaredFrameCount"] == 1 else None})
    animations = []
    anim_rows = (meta.get("animations") or {}).get("rows") or []
    moving = [h["name"] for h in rec["mesh"]["hierarchy"] if h["hierarchyPoses"] > 1]
    for row in anim_rows:
        rate = words_to_floats([row["rateBits"]])[0]
        anim = base_record(f"animation:{asset_id}/{row['ordinal']}", "animation", row["name"], container,
                           container_sha, envelope=envelope, offset=row["payloadOffset"], length=36, raw_sha=row["recordSha256"],
                           sha_scope="36-byte CAMD record", chunk_path=chunk_path,
                           parser="tools/cmsh_animation_usage_census.py:_animation_metadata")
        anim["animation"] = {"mode": row["mode"], "startFrame": row["start"], "lastFrame": row["last"],
                             "frameCount": abs(row["last"] - row["start"]) + 1, "frameScaler": row["frameScaler"],
                             "rate": rate, "rateBits": row["rateBits"], "rateSemantics": row["rateSemantics"],
                             "skeleton": {"mesh": asset_id, "parts": rec["mesh"]["parts"],
                                          "animatedParts": moving},
                             "keyStorage": "per-part HORI/HPOS poses selected per virtual frame by VHFM (in the mesh)"}
        anim["relationships"].append(relation(
            "animates", asset_id, "resolved",
            [evidence("data", container, "CAMD record stored in this mesh's own CMSH stream"),
             evidence("loader-code", L_MESH_DESERIALIZE + "; " + L_ANIM, "the mesh reads its animation modes")]))
        animations.append(anim)
    if anim_rows:
        rec["relationships"].extend(relation("has-animation", a["id"], "resolved",
                                             [evidence("data", container, "CAMD record in this CMSH stream")])
                                    for a in animations)
    if rec["mesh"]["status"] in ("parsed", "partial"):
        rec["upscale"] = {"sourceVertices": rec["mesh"]["vertices"], "sourceTriangles": rec["mesh"]["triangles"],
                          "preserve": ["part names and hierarchy (animation and emitters bind by part)",
                                       "texture slot order and names", "LOD chain"],
                          "suggestedTreatment": ["retopologise or subdivide per part; keep pivots and part transforms",
                                                 "rebake to the upscaled textures using the recorded UV ranges"],
                          "treatmentBasis": "rule-derived from structure; no visual review"}
    return rec, animations, slot_uv


def link_mesh_textures(meshes: list[dict], descriptors: list[dict], archives: list[dict]) -> None:
    by_key: dict[tuple[str, int], list[dict]] = collections.defaultdict(list)
    for desc in descriptors:
        d = desc["textureDescriptor"]
        if d["status"] == "parsed" and d["levels"] == -1:
            by_key[(fold(d["name"]), d["requestedFormat"])].append(desc)
    archives_of_mesh: dict[str, set[str]] = collections.defaultdict(set)
    for arc in archives:
        for rel in arc["relationships"]:
            if rel["type"] == "loads-mesh" and rel["target"]:
                archives_of_mesh[rel["target"]].add(arc["source"]["container"].casefold())
    for mesh in meshes:
        mesh_archives = archives_of_mesh.get(mesh["id"], set())
        for arc in sorted(mesh_archives):
            mesh["relationships"].append(relation(
                "loaded-by-archive", "archive:" + arc, "resolved",
                [evidence("loader-code", L_READ_RESOURCES + " -> " + L_MESH_DESERIALIZE, "MESH chunk in this archive")]))
        for slot in mesh["mesh"]["textures"]:
            scope = ("descriptors in the archives that load this mesh" if mesh_archives else
                     "all archives (this mesh is not loaded by a level archive MESH record)")
            name_status = slot["nameStatus"]
            if name_status not in KNOWN_NAME_STATUSES or slot["requestedFormat"] is None:
                # Nothing is joined. An unreadable name is unknown (it is not a name), a stored empty name is known to be
                # empty, and a short name has no suffix at byte 8 to classify; the three stay distinct in the status.
                where = mesh["source"]["container"]
                if name_status not in KNOWN_NAME_STATUSES:
                    status = "unknown-name"
                    ev = [evidence("data", where, f"TEXB name field of slot {slot['slot']} is {name_status}: it is not read as a "
                                                  "name, so no format is inferred and no texture is joined")]
                else:
                    status = "empty-name" if name_status == "empty" else "unresolved"
                    why = ("the stored name is empty (its first byte is NUL); this catalogue joins nothing, and the loader warns of "
                           "a null texture name when the suffix from byte 8 is empty" if name_status == "empty" else
                           "the stored name is shorter than 9 bytes, so it has no suffix from byte 8 to classify; this catalogue "
                           "joins nothing")
                    ev = [evidence("data", where, f"TEXB texture name of slot {slot['slot']}"),
                          evidence("loader-code", L_MESH_FINDTEX, why)]
                mesh["relationships"].append(relation(
                    "uses-texture", None, status, ev, slot=slot["slot"], targetName=slot["name"],
                    targetNameStatus=name_status, requestedFormat=None, scope=scope))
                continue
            candidates = by_key.get((fold(slot["name"]), slot["requestedFormat"]), [])
            scoped = [d for d in candidates
                      if {o["archive"].casefold() for o in d["textureDescriptor"]["occurrences"]} & mesh_archives]
            targets = scoped if mesh_archives else candidates
            ev = [evidence("data", mesh["source"]["container"], f"TEXB texture name of slot {slot['slot']}"),
                  evidence("loader-code", L_MESH_DESERIALIZE + " -> " + L_MESH_FINDTEX + " -> " + L_TEX_FIND,
                           "stricmp name match among loaded textures, requested format from the suffix at byte 8 "
                           "(A8 -> 4, A4 -> 2, else 1) and mip levels -1")]
            status = ("resolved" if len(targets) == 1 else "resolved-per-archive" if targets
                      else "unresolved")
            if mesh_archives and not targets:
                status = "unresolved-in-loading-archives"
            mesh["relationships"].append(relation(
                "uses-texture", targets[0]["id"] if len(targets) == 1 else None, status, ev,
                targets=[d["id"] for d in targets] if len(targets) > 1 else None,
                slot=slot["slot"], targetName=slot["name"], targetNameStatus=name_status,
                requestedFormat=slot["requestedFormat"], scope=scope))


def apply_tiling(meshes: list[dict], descriptors: list[dict], textures: list[dict]) -> None:
    """Carry mesh UV ranges to the descriptor and then to its pixel files (data evidence for wrap/tiling)."""
    desc_by_id = {d["id"]: d for d in descriptors}
    tex_by_id = {t["id"]: t for t in textures}
    uv_meshes_seen: dict[str, set[str]] = collections.defaultdict(set)
    for mesh in meshes:
        uv_by_slot = {s["slot"]: s["uvRange"] for s in mesh["mesh"]["textures"]}
        for rel in mesh["relationships"]:
            if rel["type"] != "uses-texture":
                continue
            uv = uv_by_slot.get(rel["slot"])
            valid_uv = (uv is not None and len(uv) == 4
                        and all(isinstance(v, (int, float)) and v == v and abs(v) != float("inf") for v in uv))
            for target in ([rel["target"]] if rel["target"] else rel.get("targets") or []):
                desc = desc_by_id[target]
                drefs = desc.setdefault("referencedBy", [])
                if mesh["id"] not in drefs:
                    drefs.append(mesh["id"])
                for prel in desc["relationships"]:
                    if prel["type"] == "pixels-from" and prel["target"]:
                        tex = tex_by_id[prel["target"]]
                        refs = tex.setdefault("referencedBy", [])
                        if mesh["id"] not in refs:
                            refs.append(mesh["id"])
                        if not valid_uv:
                            continue
                        tiling = tex["upscale"]["tiling"]
                        if mesh["id"] not in uv_meshes_seen[tex["id"]]:
                            uv_meshes_seen[tex["id"]].add(mesh["id"])
                            tiling["meshes"] += 1
                        r = tiling["uvRange"] or list(uv)
                        tiling["uvRange"] = [min(r[0], uv[0]), min(r[1], uv[1]), max(r[2], uv[2]), max(r[3], uv[3])]
    for tex in textures:
        tiling = tex["upscale"]["tiling"]
        r = tiling["uvRange"]
        if r is None:
            continue
        repeats = r[0] < -0.01 or r[1] < -0.01 or r[2] > 1.01 or r[3] > 1.01
        tiling["status"] = "repeats-beyond-0-1" if repeats else "within-0-1"
        tiling["evidence"] = ("vertex UV ranges (the single stored UV set) of the mesh strips that bind this texture "
                              "in any layer, before the texture's stored offset/scale lanes (data)")
        if repeats and tex["texture"]["status"] == "valid":
            tex["upscale"]["suggestedTreatment"].append("stored mesh UVs extend beyond 0..1; check transforms and "
                                                        "sampler address modes before choosing tile-aware processing")
    for desc in descriptors:
        for prel in desc["relationships"]:
            if prel["type"] == "pixels-from" and prel["target"]:
                refs = tex_by_id[prel["target"]].setdefault("loadedByDescriptors", [])
                refs.append(desc["id"])


def link_unloaded_mesh_names(textures: list[dict], meshes: list[dict]) -> None:
    """A texture file no texture record loads, whose name equals a slot of a mesh no archive loads (data only)."""
    loaded = {m["id"] for m in meshes if any(r["type"] == "loaded-by-archive" for r in m["relationships"])}
    slots = collections.defaultdict(list)
    for m in meshes:
        if m["id"] in loaded:
            continue
        for slot in m["mesh"]["textures"]:
            if slot["nameStatus"] == "utf8-decoded":     # an unknown or empty name equals no file name
                slots[fold(slot["name"])].append(m["id"])
    loaded_files = collections.defaultdict(list)
    for t in textures:
        if t.get("loadedByDescriptors"):
            loaded_files[(fold(t["name"]), t["texture"]["frame"])].append(t["id"])
    for t in textures:
        if t.get("loadedByDescriptors") or t["texture"]["frame"] is None:
            continue
        twins = loaded_files.get((fold(t["name"]), t["texture"]["frame"]))
        if twins:
            t["relationships"].append(relation(
                "same-name-other-shelf", None, "name-match-unloaded", [evidence(
                    "loader-code", L_TEX_LOADFRAME, "every texture record of this name selects the other shelf by "
                    "its compressible flag, so this copy is not read")], targets=twins))
        owners = slots.get(fold(t["name"]))
        if owners:
            t["relationships"].append(relation(
                "same-name-as-mesh-slot", None, "name-match-unloaded", [evidence(
                    "data", t["source"]["container"], "the file's flattened name equals a texture slot name of a "
                    "mesh that no retail archive loads; no loader joins them")], targets=sorted(set(owners))))


# ----------------------------------------------------------------------------------------------------------- audio
VOICE_LANG_RE = re.compile(r"^data/sounds/(?P<lang>[a-z]+)/", re.IGNORECASE)
SAMPLE_BANK_RE = re.compile(r"^data/sounds/sounds_(?P<lang>english|french|german|spanish|italian)_pc\.xap$",
                            re.IGNORECASE)


def ogg_metadata(data: bytes) -> dict:
    """Ogg page framing, CRC-32, and all three Vorbis headers via tools/media_readers.py:walk_ogg."""
    facts = media_readers.walk_ogg(data).facts
    rate = facts["sampleRate"]
    samples = facts["samples"]
    return {"codec": "vorbis", "channels": facts["channels"], "sampleRate": rate,
            "nominalBitrate": facts["nominalBitrate"], "samples": samples,
            "seconds": round(samples / rate, 3)}


def catalog_audio(game: Path, files: list[dict]) -> list[dict]:
    records = []
    for row in files:
        rel, family = row["path"], row["family"]
        if family in ("ogg-music", "ogg-voice"):
            data = read_install_file(game / rel)
            rec = base_record("audio:" + rel.casefold(), "audio", PurePosixPath(rel).stem, rel, sha256(data),
                              envelope="ogg", offset=0, length=len(data), raw_sha=sha256(data),
                              sha_scope="whole file", parser=TOOL + ":ogg_metadata")
            try:
                meta = {"status": "parsed", **ogg_metadata(data)}
            except ValueError as error:
                meta = {"status": "unparsed", "reason": str(error)}
            meta["role"] = "music" if family == "ogg-music" else "voice"
            lang = VOICE_LANG_RE.match(rel)
            meta["languageLane"] = lang.group("lang").casefold() if lang and family == "ogg-voice" else None
            rec["audio"] = meta
            rec["provenance"]["loader"] = L_MUSIC if family == "ogg-music" else L_VOICE + "; " + L_OGG_READ
            if meta["status"] == "parsed":
                rec["upscale"] = {"sourceSampleRate": meta.get("sampleRate"), "channels": meta.get("channels"),
                                  "compressed": True, "suggestedTreatment": [
                                      "lossy Vorbis source: restore from the decoded PCM; keep length and timing exact"],
                                  "treatmentBasis": "rule-derived from codec; no listening review"}
            records.append(rec)
        elif family == "xap-sample-bank":
            data = read_install_file(game / rel)
            bank_sha = sha256(data)
            bank_path = SAMPLE_BANK_RE.fullmatch(rel)
            language = bank_path.group("lang").casefold() if bank_path else None
            try:
                magic, samples = xap_bank_walk.read_bank(data)
            except (xap_bank_walk.BankError, ValueError, struct.error):
                continue
            position = 8
            for ordinal, (name, pcm_bytes, adpcm) in enumerate(samples):
                position += 4 + xap_bank_walk.NAME_BYTES + 4
                rec = base_record(f"audio:{rel.casefold()}#{ordinal}", "audio", name, rel, bank_sha,
                                  envelope=f"xap({magic})", offset=position, length=len(adpcm),
                                  raw_sha=sha256(adpcm), sha_scope="stored IMA ADPCM sample bytes",
                                  parser="tools/xap_bank_walk.py:read_bank", chunk_path=[ordinal])
                rec["audio"] = {"status": "parsed", "role": "sound-effect", "codec": "ima-adpcm-4bit",
                                "channels": 1, "sampleRate": xap_bank_walk.SAMPLE_RATE,
                                "samples": pcm_bytes // 2, "seconds": round(pcm_bytes / 2 / xap_bank_walk.SAMPLE_RATE, 3),
                                "languageLane": language}
                rec["provenance"]["loader"] = (L_XAP if bank_path else
                                                "runtime sample-bank path not established for this file")
                rec["upscale"] = {"sourceSampleRate": xap_bank_walk.SAMPLE_RATE, "channels": 1, "compressed": True,
                                  "suggestedTreatment": ["4-bit ADPCM source: decode, denoise, keep sample length"],
                                  "treatmentBasis": "rule-derived from codec; no listening review"}
                records.append(rec)
                position += len(adpcm)
    return records


# ----------------------------------------------------------------------------------------------------------- video
BRIEFING_RE = re.compile(r"^pc_(?P<level>[0-9]{3})(?:_exact|_25)?\.vid$", re.IGNORECASE)


def bink_metadata(data: bytes) -> dict:
    """Bink 1 header, frame index, and per-frame audio packet framing via tools/media_readers.py:walk_bink."""
    facts = media_readers.walk_bink(data).facts
    frames = facts["frames"]
    num, den = facts["fps"]
    return {"codec": "bink-BIK" + facts["version"], "frames": frames, "width": facts["width"],
            "height": facts["height"], "fps": round(num / den, 3), "fpsRational": [num, den],
            "seconds": round(frames * den / num, 3), "audioTracks": facts["audioTracks"], "flags": facts["flags"]}


def catalog_video(game: Path, files: list[dict]) -> list[dict]:
    records = []
    for row in files:
        if row["family"] != "bink-video":
            continue
        rel = row["path"]
        data = read_install_file(game / rel)
        rec = base_record("video:" + rel.casefold(), "video", PurePosixPath(rel).stem, rel, sha256(data),
                          envelope="bink", offset=0, length=len(data), raw_sha=sha256(data), sha_scope="whole file",
                          parser=TOOL + ":bink_metadata")
        try:
            meta = {"status": "parsed", **bink_metadata(data)}
        except (ValueError, struct.error) as error:
            meta = {"status": "unparsed", "reason": str(error)}
        rec["video"] = meta
        rec["provenance"]["loader"] = L_FMV + "; " + L_FEVIDEO
        briefing = BRIEFING_RE.match(PurePosixPath(rel).name)
        if briefing and PurePosixPath(rel).parent.name.casefold() == "briefings":
            rec["relationships"].append(relation(
                "briefing-for-level", f"level:{briefing.group('level')}", "resolved",
                [evidence("loader-code", L_BRIEFING, "opens data\\video\\Briefings\\PC_%03d_exact.vid, else "
                          "PC_%03d.vid, else PC_%03d_25.vid for the briefing level (some campaign levels map to "
                          "a shared briefing level in that function's switch)")], targetKind="logical-level"))
        if meta["status"] == "parsed":
            rec["upscale"] = {"sourceResolution": [meta.get("width"), meta.get("height")], "fps": meta.get("fps"),
                              "compressed": True, "suggestedTreatment": [
                                  "Bink 1 source: decode frames, upscale temporally-consistently, keep frame count"],
                              "treatmentBasis": "rule-derived from codec; no viewing review"}
        records.append(rec)
    return records


# ------------------------------------------------------------------------------------- phase 2: nested resources
L_IMPOSTERS = cite("DXImposter.cpp", "CDXImposter::DeserializeAll", "0x00543d90")
L_IMPOSTER_CREATE = cite("DXImposter.cpp", "CDXImposter::Create", "0x00543f50")
L_MESH_BY_ID = cite("mesh.cpp", "CMesh::GetMeshByResourceID", "0x004ab330")
L_PLATFORM = cite("PCPlatform.cpp", "CPCPlatform::Deserialize", "0x00515b10")
L_GOODIE_FMV = cite("FEPGoodies.cpp", "get_goodie_fmv (CFEPGoodies::Process)", "0x0045dac3")
L_CUTSCENE_NAME = cite("game.cpp", "MakeCutsceneName", "0x0046d810")
L_GOODIE_LEVEL = cite("FEPGoodies.cpp", "get_goodie_level", "n/a")
L_GOODIE_TITLE = cite("FEPGoodies.cpp", "get_goodie_title, get_goodie_num_texts, get_goodie_text_type_hack", "0x0045ff80")
L_FOLLOWING = cite("text.cpp", "CText::GetFollowingString", "0x004f2500")
L_SOUNDNAME = cite("text.cpp", "CText::GetSoundName", "0x004f24b0")
L_MSGBOX = cite("MessageBox.cpp", "CMessageBox::StartMessage", "0x004b7ea0")
L_TEXT_LOAD = cite("text.cpp", "CText::Load", "0x004f21f0")
L_WORLD = cite("world.cpp", "CWorld::Deserialize", "0x0050b780")
L_PARTICLE_TEX = cite("DXParticleTexture.cpp", "CDXParticleTexture::Get", "0x0054fbc0")
L_PARTICLE_READ = cite("ParticleSet.cpp", "CParticleSet::ReadData", "0x004cd7f0")
L_FMV_PLAY = cite("fmv.cpp", "CFMV::PlayFullscreen", "0x00465640")
PAYLOAD_LOADERS = {
    "ERES": cite("engine.cpp", "CEngine::Deserialize", "0x0044a6e0"),
    "SURF": cite("DXSurf.cpp", "CDXSurf::Deserialize", "0x00556490"),
    "SSHD": cite("StaticShadows.cpp", "CStaticShadows::DeserializeAll", "0x004ee8a0"),
    "VSDS": wrd.L_VSDS,
    "LNDS": "skipped on PC by " + L_READ_RESOURCES,
    "PMIB": wrd.L_PMIB + " (PATCHMANAGER)",
    "DMKR": wrd.L_DMKR + " (CDXLandscape::mDamage)",
    "WRES": L_WORLD,
}
WORLD_KINDS = ("BSWD", "RLWD")
GOODIE_TYPES = {0: "image", 1: "mesh", 2: "fmv", 3: "level", 4: "cheat"}  # EGoodieType, FEPgoodies.h


def scan_dxtx(payload: bytes) -> list[tuple[int, bytes]]:
    """Every complete, parseable DXTX texture record inside a payload (offset, record bytes)."""
    found, cursor = [], 0
    while True:
        at = payload.find(b"DXTX", cursor)
        if at < 0 or at + 8 > len(payload):
            return found
        size = struct.unpack_from("<I", payload, at + 4)[0]
        record = payload[at:at + 8 + size]
        cursor = at + 4
        if len(record) == 8 + size and record[8:12] == b"CTEX":
            try:
                parse_text_record(record)
            except (ValueError, struct.error):
                continue
            found.append((at, record))
            cursor = at + 8 + size


def chunk_list(data: bytes) -> list[tuple[str, int, bytes]] | None:
    rows, pos = [], 0
    while pos + 8 <= len(data):
        tag = data[pos:pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        if not all(0x20 <= b < 0x7F for b in tag) or pos + 8 + size > len(data):
            return None
        rows.append((tag.decode("ascii"), pos, data[pos + 8:pos + 8 + size]))
        pos += 8 + size
    return rows if pos == len(data) else None


def parse_imposters(payload: bytes) -> list[dict]:
    """Framed IMPT identities and validated VIEW metadata, never a tag search inside opaque fields."""
    return imposter_records.parse_imposter_set(payload)["records"]


def collect_chunk(collect: dict, rel: str, rec: dict, source_sha: str, chunk, payload: bytes, descriptors: dict,
                  texture_index: dict, stats: collections.Counter) -> None:
    base = chunk.offset + 8
    tag = chunk.tag
    if tag in ("IMPS", "PLAT", "GDIE"):
        ids = [add_descriptor(descriptors, rel, source_sha, chunk.index, base + at, record, texture_index, stats, via=tag)
               for at, record in scan_dxtx(payload)]
        stats[f"nestedTextures{tag}"] += len(ids)
        if tag == "IMPS":
            atlas_ids = []
            atlas_size = None
            try:
                parsed = imposter_records.parse_imposter_set(payload)
                imposters = parsed["records"]
                atlas_size = dict(parsed["atlasSize"]) if parsed["atlasSize"] is not None else None
                atlas = parsed["atlas"]
                if atlas is not None:
                    atlas_sha = sha256(payload[atlas["offset"]:atlas["offset"] + atlas["length"]])
                    descriptor = descriptors.get(atlas_sha)
                    if descriptor is not None and descriptor["id"] in ids:
                        atlas_ids = [descriptor["id"]]
                        if atlas_size is not None and descriptor["textureDescriptor"].get("status") == "parsed":
                            td = descriptor["textureDescriptor"]
                            atlas_size["matchesBtxt"] = (
                                atlas_size["width"] == td.get("width") and atlas_size["height"] == td.get("height"))
                if atlas_size is not None and "matchesBtxt" not in atlas_size:
                    atlas_size["matchesBtxt"] = None
                for imp in imposters:
                    imp["sha256"] = sha256(payload[imp["offset"]:imp["offset"] + imp["length"]])
            except (ValueError, struct.error) as error:
                imposters, stats["imposterUnparsed"] = [], stats["imposterUnparsed"] + 1
                rec["archive"]["imposterError"] = str(error)
            collect["imposters"].append({"archive": rel, "archiveRec": rec, "descriptors": atlas_ids,
                                         "atlasSize": atlas_size, "imposters": imposters, "sha": source_sha,
                                         "base": base, "chunk": chunk.index})
        elif tag == "PLAT":
            collect["platform"].append({"archive": rel, "descriptors": ids})
        else:
            if len(payload) < 16:
                stats["goodieUnparsed"] += 1
                return
            number, gtype = struct.unpack_from("<ii", payload, 8)
            mesh_name = None
            at = payload.find(b"PMSH")
            if at >= 0 and at + 8 <= len(payload):
                size = struct.unpack_from("<I", payload, at + 4)[0]
                if at + 8 + size <= len(payload):
                    try:
                        _k, mesh_name, _m = cross.logical_key("MESH", payload[at:at + 8 + size])
                    except ValueError:
                        mesh_name = None
            collect["goodies"].append({"archive": rel, "archiveRec": rec, "sha": source_sha, "chunk": chunk.index,
                                       "number": number, "type": gtype, "descriptors": ids, "meshName": mesh_name})
        return
    if tag == "WRES":
        collect["wres"][rel] = payload
    rows = chunk_list(payload)
    collect["payloads"].append({"archive": rel, "archiveRec": rec, "sha": source_sha, "tag": tag,
                                "chunk": chunk.index, "offset": base, "length": len(payload),
                                "payloadSha": sha256(payload),
                                "innerTags": [t for t, _p, _d in rows][:16] if rows else None,
                                "decoded": decode_payload(tag, payload)
                                if tag in DECODED_TAGS or tag == "LNDS" else None})


class DescriptorIndex:
    """CDXTexture::FindTexture's match: stricmp name, requested format (0 = any) and mip levels (-1 or exact)."""

    def __init__(self, descriptors: list[dict]):
        self.by_name: dict[str, list[dict]] = collections.defaultdict(list)
        for d in descriptors:
            if d["textureDescriptor"]["status"] == "parsed":
                self.by_name[fold(d["name"])].append(d)

    def find(self, name: str, fmt: int | None, levels: int | None, archives: set[str] | None = None) -> list[dict]:
        out = []
        for d in self.by_name.get(fold(name), []):
            td = d["textureDescriptor"]
            if fmt not in (None, 0) and td["requestedFormat"] != fmt:
                continue
            if levels is not None and td["levels"] != levels:
                continue
            if archives is not None and not ({o["archive"].casefold() for o in td["occurrences"]} & archives):
                continue
            out.append(d)
        return out


def find_relation(rtype: str, found: list[dict], ev: list[dict], **extra) -> dict:
    status = "resolved" if len(found) == 1 else "resolved-per-archive" if found else "unresolved"
    return relation(rtype, found[0]["id"] if len(found) == 1 else None, status, ev,
                    targets=[d["id"] for d in found] if len(found) > 1 else None, **extra)


def catalog_goodies(collect: dict, game: Path, loose: dict, dindex: DescriptorIndex, videos: dict, text: dict
                    ) -> list[dict]:
    titles = goodie_titles(text)
    records = []
    for g in sorted(collect["goodies"], key=lambda x: x["number"]):
        number = g["number"]
        rec = base_record(f"goodie:{number:03d}", "goodie", titles.get(number) or f"goodie {number}", g["archive"],
                          g["sha"], envelope="lvlr-chunk(GDIE)", offset=None, length=0, raw_sha=g["sha"],
                          sha_scope="stored goodie archive", parser=TOOL + ":collect_chunk", chunk_path=[g["chunk"]])
        rec["goodie"] = {"number": number, "goodieType": GOODIE_TYPES.get(g["type"], str(g["type"])),
                         "archive": g["archive"]}
        rec["provenance"]["loader"] = L_GOODIES
        if number in titles:
            rec["description"] = {"text": titles[number], "evidence": "english.dat entry GOODIE_TEXT_1_TITLE + the "
                                  "goodie's text offset (" + L_GOODIE_TITLE + "; " + L_FOLLOWING + ")"}
        for did in g["descriptors"]:
            rec["relationships"].append(relation("shows-texture", did, "resolved", [evidence(
                "loader-code", L_GOODIES + " -> " + L_TEX_DESERIALIZE, "the goodie's texture records")]))
        if g["meshName"]:
            target = loose.get(f"data/resources/meshes/m_{g['meshName']}.aya".casefold())
            rec["relationships"].append(relation("shows-mesh", target["id"] if target else None,
                                                 "resolved" if target else "unresolved", [evidence(
                    "loader-code", L_GOODIES + " -> " + L_MESH_DESERIALIZE,
                    "a named MESH record opens data\\resources\\meshes\\m_<name>.aya")], targetName=g["meshName"]))
        if rec["goodie"]["goodieType"] == "fmv":
            if 201 <= number <= 232:
                n = 33 if number == 232 else number - 200
                names = [f"cutscenes/{n:02d}", f"cutscenes/{n:02d}_small"]
                rule = "goodies 201-232 play MakeCutsceneName(n): cutscenes\\%02d.vid, else cutscenes\\%02d_small.vid"
            else:
                names = ["UsTheMovie"] if number == 77 else ["GILL_M_on_a_fork"]
                rule = "goodie 77 plays UsTheMovie, every other FMV goodie GILL_M_on_a_fork"
            target = next((videos[k] for k in (f"video:data/video/{n}.vid".casefold() for n in names) if k in videos), None)
            rec["relationships"].append(relation("plays-video", target, "resolved" if target else "unresolved",
                                                 [evidence("loader-code", L_GOODIE_FMV + "; " + L_CUTSCENE_NAME + "; "
                                                           + L_FMV_PLAY, rule)]))
        if rec["goodie"]["goodieType"] == "level":
            level = {66: 901, 67: 902, 68: 903, 69: 904, 70: 905}.get(number, 901)
            rec["relationships"].append(relation("opens-level", f"level:{level:03d}", "resolved", [evidence(
                "loader-code", L_GOODIE_LEVEL, "goodies 66-70 open levels 901-905 (default 901)")]))
        records.append(rec)
    return records


def goodie_titles(text: dict) -> dict[int, str]:
    """get_goodie_title: English entry GOODIE_TEXT_1_TITLE followed by the sum of the earlier goodies' text counts."""
    english = text.get("english")
    symbol_ids = text.get("symbols", {})
    first = symbol_ids.get("GOODIE_TEXT_1_TITLE")
    if not english or first is None:
        return {}
    entries = english["entries"]
    start = next((i for i, e in enumerate(entries) if e["id"] == first), None)
    if start is None:
        return {}

    def num_texts(n: int) -> int:
        if n > 77:
            return 0
        if n > 65:
            return 9
        return 12 if n <= 7 else 9

    titles, offset = {}, 0
    for n in range(78):
        if start + offset < len(entries) and entries[start + offset]["text"]:
            titles[n] = entries[start + offset]["text"]
        offset += num_texts(n)
    return titles


def link_imposters(collect: dict, descriptors_by_id: dict) -> list[dict]:
    """Keep existing atlas-to-mesh edges and add individually located imposter records.

    The label is display metadata, never a filename to open or a mesh lookup key.
    The atlas link names only the framed BTXT record, not any DXTX-looking bytes
    elsewhere in the imposter set. The mesh id is resolved in the owning archive.
    """
    records = []
    for row in collect["imposters"]:
        mesh_ids = collect["meshIds"].get(row["archive"], {})
        def mesh_relation(imp: dict) -> dict:
            target = mesh_ids.get(imp["meshResourceId"])
            occurrences = sum(m.get("runtimeId") == imp["meshResourceId"]
                              for m in row["archiveRec"]["archive"]["meshChunks"])
            detail = ("IMSH resource id matched to a unique runtime id in this archive's MESH records"
                      if target else "MESH runtime id is duplicated; no lookup precedence is assumed"
                      if occurrences > 1 else "no unique available mesh matches this archive's IMSH resource id")
            return relation(
                "imposter-of-mesh", target, "resolved" if target else "unresolved",
                [evidence("loader-code", L_IMPOSTERS + " -> " + L_IMPOSTER_CREATE + " -> " + L_MESH_BY_ID, detail)],
                archive=row["archive"].casefold(), meshResourceId=imp["meshResourceId"])
        for imp in row["imposters"]:
            asset_id = f"imposter:{row['archive'].casefold()}#{row['chunk']}/{imp['ordinal']}"
            asset = base_record(asset_id, "imposter", imp["storedLabel"] or "", row["archive"], row["sha"],
                                envelope="lvlr-chunk(IMPS/IMPS/IMPO/IMPT)", offset=row["base"] + imp["offset"],
                                length=imp["length"], raw_sha=imp["sha256"], sha_scope="framed IMPT record",
                                parser="tools/imposter_records.py:parse_imposter_set", chunk_path=[row["chunk"]])
            asset["imposter"] = {
                "status": "partial", "ordinal": imp["ordinal"], "meshResourceId": imp["meshResourceId"],
                "storedLabel": imp["storedLabel"], "labelStatus": imp["labelStatus"],
                "cimpFields": imp["cimpFields"], "atlasSize": row.get("atlasSize"),
                "viewCountMatchesCimp": imp["viewCountMatchesCimp"],
                "viewMetadata": imp["viewMetadata"],
                "uninterpreted": [{**part, "offset": row["base"] + part["offset"]} for part in imp["uninterpreted"]],
                "limits": "CIMP runtime pointers (mNext, mMesh, mFrames) and mUnknown28 remain uninterpreted; "
                          "mName[32], mUnknown30, mAlt, mUnknown38, mViews, mNumFrames and mAnimated are decoded from "
                          "CDXImposter (imposter.h, DXImposter.cpp); IMPS/DATA stores two SINTs read into unused "
                          "sUnknown8c0/sUnknown8c4 that empirically match enclosing BTXT (width, height) across retail "
                          "(cross-checked in atlasSize.matchesBtxt); view count is verified against mViews * mNumFrames, "
                          "not runtime angle selection or observed use"}
            asset["relationships"].append(mesh_relation(imp))
            asset["relationships"].append(relation(
                "loaded-by-archive", row["archiveRec"]["id"], "resolved",
                [evidence("loader-code", L_IMPOSTERS, "framed IMPT in this archive's IMPS set")]))
            atlas = row["descriptors"][0] if row["descriptors"] else None
            asset["relationships"].append(relation(
                "uses-texture", atlas, "resolved" if atlas else "unresolved",
                [evidence("loader-code", L_IMPOSTERS, "the enclosing IMPS set's framed BTXT atlas record")],
                role="imposter-atlas"))
            row["archiveRec"]["relationships"].append(relation(
                "has-imposter", asset_id, "resolved",
                [evidence("data", row["archive"], "length-delimited IMPO record order")]))
            records.append(asset)
        for did in row["descriptors"]:
            desc = descriptors_by_id[did]
            for imp in row["imposters"]:
                desc["relationships"].append(mesh_relation(imp))
    return records


# EPhysicsStatement (CPhysicsScriptStatements.h): all nine statement kinds in default physics.dat
PHYSICS_STATEMENTS = dict(pvd.STATEMENT_KINDS)
# Which behaviours have a squad (UPhysicsManager::SpawnSquad, 0050f4b0) is tools/named_things.py:squad_class; LoadWorld
# asks it of the first unit definition of a name.
L_SPAWNSQUAD = cite("WorldPhysicsManager.cpp", "UPhysicsManager::SpawnSquad", "0x0050f4b0")
PLACEMENT_OIDS = (8, 25, 28, 35)  # unit, building, squad, feature: the LoadWorld arms that name a physics definition
TEXT_TABLE_ID = "text-table:data/language/english.dat"


def physics_names(data: bytes) -> dict:
    """All physics statement names per kind in load order (UPhysicsManager::Reload; each kind's list is appended to,
    and its lookups take the first strcmp match)."""
    parsed = pvd.parse_physics(data)
    out: dict[str, list[str]] = {kind: [] for kind in PHYSICS_STATEMENTS.values()}
    for stmt in parsed["statements"]:
        out[stmt["kind"]].append(stmt["name"])
    return out


def world_scripts_order(worlds: dict) -> list[tuple[str, dict]]:
    """WORLD.mScripts as GetCopyOfScript walks it: LoadWorld reads the real world's scripts, then Load(base) appends
    the base world's."""
    return [(tag, s) for tag in ("RLWD", "BSWD") for s in worlds.get(tag, {}).get("scripts", [])]


def world_paths_order(worlds: dict) -> list[tuple[str, dict]]:
    """CWaypointManager::mPaths as FindNearest walks it: the nested base load appends its paths before the real
    world reaches its own CWaypointManager::Load."""
    return [(tag, p) for tag in ("BSWD", "RLWD") for p in worlds.get(tag, {}).get("waypointPaths", [])]


# The named-things registry (tools/named_things.py) as catalogue fields and joins.
NAMED_EVIDENCE = [evidence("loader-code", named_things.L_LOADWORLD + " -> " + named_things.L_SETNAME + " -> "
                           + named_things.L_ADD, "a thing joins WORLD.mNamedThings when CWorld::LoadWorld initialises "
                           "its slot (the base world's slots before the real world's) and its Init reaches "
                           "CComplexThing::Init with a name; each joins at the front")]
L_CUTSCENE_START = cite("Cutscene.cpp", "CCutscene::Start (looks its link-to name up when it starts)", "0x0043f340")
FOUND_TEXT = {
    "found": "the name finds this record in every career right after loading",
    "found-if-kept": "the name finds this record if the career keeps it (no real-world thing has the name and no later "
                     "base-world one does)",
    "found-if-later-not-kept": "a base-world record behind later base-world records of the same name: found only if "
                               "the career drops every later one",
    "shadowed": "a real-world thing of the same name joined later, so the name finds that one while it stays on the "
                "list",
    "not-joined": "never on the list, so its name finds something else or nothing",
    "unknown": "the world layout or a world body is incomplete, so the name lookup cannot be determined",
}


def world_layout_parts(tags: list[str], base_level: int | None, real_level: int | None, level: int) -> list[str]:
    """Missing/unusable world parts, given the children in the order CWorld::Deserialize reads them.

    A missing WDAT or a real-world number for a different level cannot establish which worlds the selected archive
    supplies. A named base world needs BSWD and every archive needs RLWD; duplicated, unexpected or reordered chunks
    make the observed layout incomplete too. Do not call a registry made from such data complete.
    """
    incomplete = []
    if "WDAT" not in tags or base_level is None or real_level != level:
        incomplete.append("WDAT")
    if "RLWD" not in tags:
        incomplete.append("RLWD")
    if base_level is not None and base_level != -1 and "BSWD" not in tags:
        incomplete.append("BSWD")
    if not incomplete:
        expected = ["WDAT"] + (["BSWD"] if base_level != -1 else []) + ["RLWD"]
        if tags != expected:
            incomplete.append("WRLD")
    return sorted(incomplete)


def named_thing_summary(outcome: dict, entries: list[dict], name: str, undecoded: list[str]) -> dict:
    """A named placement or marker: whether and how it joins WORLD.mNamedThings, and whether its name finds it."""
    found = "not-joined"
    if undecoded:
        found = "unknown"
    elif outcome["joins"]:
        result = named_things.find(entries, name)
        mine = [k for k, e in enumerate(result["candidates"])
                if (e["world"], e["ordinal"]) == (outcome["world"], outcome["ordinal"])]
        if mine and mine[0] == 0:
            found = "found" if result["status"] == "resolved" else "found-if-kept"
        else:
            found = "shadowed" if result["status"] == "resolved" else "found-if-later-not-kept"
    row = {"joins": outcome["joins"], "object": outcome["object"], "orders": outcome["orders"], "foundByName": found,
           "foundRule": FOUND_TEXT[found], "rule": outcome["rule"],
           "loader": named_things.L_LOADWORLD + "; " + named_things.L_SETNAME}
    if undecoded:
        row["registryIncomplete"] = undecoded
    for key in ("reason", "squad", "members", "keep"):
        if key in outcome:
            row[key] = outcome[key]
    if "keep" in outcome:
        row["keepRule"] = ("a base-world slot is initialised only if the career keeps it (careerBit) and its dies-on "
                           "world (diesOn, -1 for none) is not before the level (" + named_things.L_BASE_KEEP + ")")
    if outcome["object"] in ("squad-member", "squad-members"):
        row["loader"] += "; " + named_things.L_SQUAD_INIT
    return row


def level_registry(registry: dict, thing_rid: dict, runtime: list[dict], undecoded: list[str]) -> dict:
    """Source-modelled WORLD.mNamedThings just after a successful load, in joining order, with each entry's record id. undecoded
    names the world bodies that did not decode: their things are missing, so the list is incomplete."""
    entries = []
    for e in registry["entries"]:
        row = {"order": e["order"], "name": e["name"], "thing": thing_rid[(e["world"], e["ordinal"])],
               "world": e["world"], "slot": e["slot"], "object": e["object"], "member": e["member"],
               "conditional": e["conditional"]}
        if "keep" in e:
            row["keep"] = e["keep"]
        entries.append(row)
    counts = collections.Counter(e["name"] for e in registry["entries"])
    not_joined = collections.Counter(o.get("reason") or "empty squad" for o in registry["outcomes"].values()
                                     if not o["joins"])
    return {"entries": entries, "baseEntries": sum(1 for e in entries if e["conditional"]),
            "realEntries": sum(1 for e in entries if not e["conditional"]), "names": len(counts),
            "namesOnSeveralEntries": sorted(n for n, c in counts.items() if c > 1),
            "namedRecordsNotJoined": dict(sorted(not_joined.items())),
            "runtimeNames": runtime, "complete": not undecoded, "undecodedWorlds": undecoded,
            "rule": "FindThingByName walks this list from the most recent entry and returns the first exact (strcmp) "
                    "name; a base-world entry joins only if the career keeps its slot",
            "loader": named_things.L_LOADWORLD + "; " + named_things.L_SETNAME + "; " + named_things.L_ADD + "; "
                      + named_things.L_FIND}


def names_thing_relation(name: str, natives: list[str], entries: list[dict], thing_rid: dict,
                         runtime: list[dict], undecoded: list[str], *, link: bool = False) -> dict:
    """A source-modelled lookup of a script's literal name (or, with link, a cutscene's link-to name) after a successful
    load. It is not a runtime observation. When a world body did not decode, its things are missing: the
    answer is marked registryIncomplete."""
    result = named_things.find(entries, name)
    ids: list[str] = []
    for e in result["candidates"]:
        rid = thing_rid[(e["world"], e["ordinal"])]
        if rid not in ids:
            ids.append(rid)  # a squad's members are one record
    if link:
        first = evidence("loader-code", L_CUTSCENE_START + " -> " + named_things.L_FIND, "the cutscene's link-to "
                         "name is compared (strcmp) with the names on WORLD.mNamedThings from the most recent entry "
                         "when the cutscene starts, and the cutscene follows the thing found")
    else:
        first = evidence("loader-code", named_things.L_NATIVES + " -> " + named_things.L_FIND,
                         "the argument is compared (strcmp) with the names on WORLD.mNamedThings from the most recent "
                         "entry")
    ev = [first, *(dict(e) for e in NAMED_EVIDENCE)]
    extra: dict = {"targetName": name}
    if link:
        extra["via"] = "cutscene-link"
    else:
        extra["natives"] = natives
    if undecoded:
        extra["registryIncomplete"] = undecoded
        if ids:
            extra["candidates"] = ids
        ev.append(evidence("loader-code", named_things.L_LOADWORLD,
                           "the world layout or a world body is incomplete, so the partial list cannot determine "
                           "this lookup"))
        return relation("names-thing", None, "incomplete", ev, **extra)
    status = result["status"]
    target = ids[0] if ids else None
    if status == "resolved":
        extra["registryOrder"] = result["entry"]["order"]
        if len(ids) > 1:
            extra["shadowed"] = ids[1:]
    elif status == "career-dependent":
        extra["registryOrder"] = result["entry"]["order"]
        extra["candidates"] = ids
        ev.append(evidence("loader-code", named_things.L_BASE_KEEP, "every entry of the name is a base-world one: the "
                           "name finds the first candidate the career keeps, or nothing"))
    else:
        setters = [r for r in runtime if r["name"] is not None and named_things.strcmp_key(r["name"])
                   == named_things.strcmp_key(name) and named_things.strcmp_key(name)]
        if setters:
            status = "runtime-name"
            extra["setBy"] = [{"script": r["script"], "pc": r["pc"]} for r in setters]
            ev.append(evidence("loader-code", named_things.L_SCRIPT_SETNAME, "the model finds no thing with this name "
                               "just after load; a script contains a SetName call with this literal, which can give "
                               "the name to its own thing if executed"))
    if "PlayCutscene" in natives and target is not None:
        kinds = {e["kind"] for e in result["candidates"][:1]}
        extra["isCutscene"] = kinds == {"cutscene"}
        ev.append(evidence("loader-code", cite("MissionScript/IScript.cpp", "IScript::PlayCutscene", "0x00535890"),
                           "starts the thing found only if it is a cutscene"))
    return relation("names-thing", target, status, ev, **extra)


def catalog_world(collect: dict, game: Path, loose: dict, archives: list[dict], script_ids: set[str],
                  text: dict, stats: collections.Counter) -> dict:
    """WRES world bodies decoded in CWorld::LoadWorld's order: definitions (all 9 physics statement kinds),
    placements (things naming a physics definition), markers (every other thing), waypoint paths and the compiled
    mission scripts, with their joins."""
    out = {"definitions": [], "defByKindName": {}, "defByKindFold": {}, "physicsStatements": [],
           "placements": [], "markers": [], "paths": [], "scripts": [], "worlds": {}, "registries": {}}
    physics_path = find_install_file(game, "data/default physics.dat")
    if physics_path is None:
        return out
    physics_bytes = read_install_file(physics_path)
    try:
        physics = meshcensus._physics_mesh_definitions(physics_bytes)
        parsed_physics = pvd.parse_physics(physics_bytes)
    except (pvd.PhysicsError, ValueError, struct.error):
        stats["physicsFileUndecoded"] += 1
        return out
    names: dict[str, list[str]] = {kind: [] for kind in PHYSICS_STATEMENTS.values()}
    for stmt in parsed_physics["statements"]:
        names[stmt["kind"]].append(stmt["name"])
    physics_sha = sha256(physics_bytes)
    unit_shell_by_name: dict[str, list[dict]] = collections.defaultdict(list)
    for unit in physics["unitDefinitions"]:
        unit_shell_by_name[unit["definition"]].append(unit)
    # GetUnitData returns the first unit definition of a name (UPhysicsManager::Reload appends them in file order)
    behaviours = named_things.first_behaviours(physics["unitDefinitions"])
    lookup = {"units": set(names["unit"]), "features": set(names["feature"]), "hazards": set(names["hazard"]),
              "squadless": {name for name, behaviour in behaviours.items()
                            if named_things.squad_class(behaviour) is None}}
    def_by_kind_name: dict[tuple[str, str], dict] = {}
    def_by_kind_fold: dict[tuple[str, str], dict] = {}
    seen_ids: collections.Counter = collections.Counter()
    seen_exact: set[tuple[str, str]] = set()
    unit_shell_cursor: collections.Counter = collections.Counter()
    # Track effective unit raw behaviour in file order, including CUnitBasedOn inheritance (WorldPhysicsManager.h).
    unit_raw_beh_by_name: dict[str, int | None] = {}
    for stmt_index, stmt in enumerate(parsed_physics["statements"]):
        kind, name = stmt["kind"], stmt["name"]
        base_id = f"definition:{kind}:{fold(name)}"
        dup = seen_ids[base_id]
        seen_ids[base_id] += 1
        rid = base_id if dup == 0 else f"{base_id}#{dup}"
        found_by_name = (kind, name) not in seen_exact
        seen_exact.add((kind, name))
        stmt_bytes = physics_bytes[stmt["offset"]:stmt["end"]]
        rec = base_record(rid, "definition", name, "data/default physics.dat", physics_sha,
                          envelope=f"physics-statement({kind})", offset=stmt["offset"], length=len(stmt_bytes),
                          raw_sha=sha256(stmt_bytes), sha_scope="physics statement bytes",
                          parser="tools/physics_values_decode.py:parse_physics + " + TOOL + ":catalog_world",
                          chunk_path=[stmt_index])
        rec["provenance"]["loader"] = L_PHYSICS
        shell = None
        if kind == "unit":
            shells = unit_shell_by_name.get(name, [])
            idx = unit_shell_cursor[name]
            unit_shell_cursor[name] += 1
            shell = shells[idx] if idx < len(shells) else (shells[0] if shells else None)
        read_values = [v for v in stmt["values"] if v["status"] == "read"]
        unread_values = len(stmt["values"]) - len(read_values)
        raw_behaviour = None
        if kind == "unit":
            for v in read_values:
                if v["field"] == "basedOn":
                    inherited = unit_raw_beh_by_name.get(v["args"][0])
                    if inherited is not None:
                        raw_behaviour = inherited
                elif v["field"] == "behaviour":
                    raw_behaviour = v["args"][0]
            if found_by_name:
                unit_raw_beh_by_name[name] = raw_behaviour
        is_building = kind == "unit" and raw_behaviour == pvd.UNIT_BEHAVIOUR_BUILDING
        mesh_names: list[str] = []
        for v in read_values:
            for role, target_name in pvd.named_references(kind, v["id"], v["args"]):
                if role == pvd.MESH:
                    eff = target_name + ".msh" if is_building else target_name
                    mesh_names.append(eff)
        if is_building:
            mesh_names.append(pvd.DEFAULT_BUILDING_RUBBLE_MESH + ".msh")
        rec["definition"] = {
            "status": "parsed" if unread_values == 0 else "partial",
            "kind": kind, "kinds": [kind], "statementIndex": stmt_index,
            "foundByName": found_by_name,
            "memberShell": shell["memberShell"] if shell else None,
            "behaviour": shell["factorySelector"] if shell else None,
            "meshNames": mesh_names,
            "valueCount": len(stmt["values"]),
            "unreadValues": unread_values,
            "values": [{"id": v["id"], "field": v["field"],
                        "args": [None if (isinstance(a, float) and not (a == a and abs(a) != float("inf"))) else a
                                 for a in v["args"]]} for v in read_values],
        }
        out["definitions"].append(rec)
        out["physicsStatements"].append((rec, stmt, is_building))
        if found_by_name:
            def_by_kind_name[(kind, name)] = rec
        def_by_kind_fold.setdefault((kind, psw.fold(name)), rec)
    out["defByKindName"] = def_by_kind_name
    out["defByKindFold"] = def_by_kind_fold
    archive_by_rel = {a["source"]["container"]: a for a in archives}
    english = text.get("english")
    text_ids = {e["id"] for e in english["entries"]} if english else set()
    symbol_of = {ident: name for name, ident in text.get("symbols", {}).items()}

    def def_relation(rtype: str, kind: str, name: str, rule: str, source: str = wrd.L_LOADWORLD) -> dict:
        d = def_by_kind_name.get((kind, name))
        return relation(rtype, d["id"] if d else None, "resolved" if d else "unresolved",
                        [evidence("loader-code", source, rule)], targetName=name)

    for rel, wres in sorted(collect["wres"].items()):
        arc = archive_by_rel[rel]
        level = arc["archive"].get("level")
        if level is None:
            continue
        try:
            wrld = meshcensus._chunk_payload(wres, "WRLD", rel)
        except ValueError:
            stats["worldBodiesUndecoded"] += 1
            continue
        worlds = {}
        try:
            chunks = aai.parse_top_level_chunks(wrld)
        except (ValueError, struct.error):
            stats["worldBodiesUndecoded"] += 1
            continue
        wdat_chunks = [c for c in chunks if c.tag == "WDAT"]
        wdat = (wrld[wdat_chunks[0].offset + 8:wdat_chunks[0].offset + 16]
                if len(wdat_chunks) == 1 and wdat_chunks[0].size == 8 else None)
        # CWorld::Deserialize reads the base and the real world's level numbers from WDAT
        base_level, real_level = struct.unpack("<ii", wdat) if wdat else (None, level)
        folder_of = {"RLWD": real_level, "BSWD": base_level}
        world_chunks_by_tag: dict[str, list] = {tag: [] for tag in WORLD_KINDS}
        for wc in chunks:
            if wc.tag in world_chunks_by_tag:
                world_chunks_by_tag[wc.tag].append(wc)
        for tag in WORLD_KINDS:
            kind_chunks = world_chunks_by_tag[tag]
            if not kind_chunks:
                continue
            if len(kind_chunks) > 1:
                stats["worldBodiesUndecoded"] += len(kind_chunks)
                worlds[tag] = {"error": f"duplicate {tag} chunks ({len(kind_chunks)})"}
                continue
            wc = kind_chunks[0]
            body = wrld[wc.offset + 8:wc.offset + 8 + wc.size]
            try:
                worlds[tag] = wrd.parse_world_body(body, lookup, base=tag == "BSWD")
            except (wrd.DecodeError, struct.error) as error:
                stats["worldBodiesUndecoded"] += 1
                worlds[tag] = {"error": str(error)}
                continue
            stats["worldBodiesDecoded"] += 1
        layout_parts = world_layout_parts([c.tag for c in chunks], base_level, real_level if wdat else None, level)
        for part in layout_parts:
            if part not in worlds:
                worlds[part] = {"error": "world layout is incomplete or inconsistent with WDAT"}
        if layout_parts:
            stats["worldLayoutsIncomplete"] += 1
        undecoded = sorted(t for t, w in worlds.items() if "error" in w)
        decoded = {t: w for t, w in worlds.items() if "error" not in w}
        out["worlds"][level] = worlds
        named = {meshcensus._normalized_mesh_identity(m["name"]): m for m in arc["archive"]["meshChunks"] if m.get("name")}
        script_ids_here: list[tuple[str, str, dict]] = []  # (world, id, script) in GetCopyOfScript order
        for tag, s in world_scripts_order(decoded):
            script_ids_here.append((tag, f"script-code:{level:03d}:{tag.lower()}#{s['ordinal']}", s))
        path_ids_here = [(tag, f"waypoint-path:{level:03d}:{tag.lower()}#{p['ordinal']}", p)
                         for tag, p in world_paths_order(decoded)]
        # Source model of LoadWorld's registry: which named records join and in which order (tools/named_things.py).
        try:
            registry = named_things.build_registry(decoded, behaviours)
        except named_things.RegistryLimitError as error:
            raise named_things.RegistryLimitError(f"level {level:03d}: {error}") from error
        thing_rid: dict[tuple[str, int], str] = {}  # (world, ordinal) -> placement/marker id
        cutscene_links: list[tuple[dict, str]] = []  # (cutscene marker, its link-to name)

        def script_relation(rtype: str, name: str, source_rule: str) -> dict:
            hit = next((sid for _t, sid, s in script_ids_here if s["name"] == name), None)
            return relation(rtype, hit, "resolved" if hit else "unresolved", [evidence(
                "loader-code", wrd.L_SETSCRIPT + " -> " + wrd.L_COPYSCRIPT, source_rule + "; GetCopyOfScript takes the first "
                "strcmp match in WORLD.mScripts (" + wrd.L_LOADWORLD + " reads the real world's scripts before the base "
                "world's)")], targetName=name)

        def msl_path(tag: str, name: str) -> str:
            folder = folder_of.get(tag)
            return f"data/MissionScripts/level{folder if folder is not None else level:03d}/{name}.msl"

        def thing_common(rec: dict, init: dict, tag: str) -> None:
            if init["script"]:
                rec["relationships"].append(script_relation("runs-script", init["script"],
                                                            "the thing's script string names its compiled script"))
                msl = msl_path(tag, init["script"])
                sid = "script:" + msl.casefold()
                found = sid in script_ids
                rec["relationships"].append(relation(
                    "script-source", sid if found else None, "name-match" if found else "unresolved",
                    [evidence("data", rel, "placement script string " + (
                        "equals the .msl file stem in the world's MissionScripts folder (WDAT's level number; no "
                        "runtime loader reads .msl files, the compiled script travels in WRES)" if found else
                        "has no .msl file of that stem in the world's MissionScripts folder"))],
                    targetName=msl))

        for tag, w in sorted(decoded.items()):
            world_ev = "lvlr-chunk(WRES/WRLD/" + tag + ")"
            for t in w["things"]:
                init = t["init"]
                oid = t["oid"]
                is_placement = oid in PLACEMENT_OIDS
                rid = f"{'placement' if is_placement else 'marker'}:{level:03d}:{tag.lower()}@{t['offset']}"
                rec = base_record(rid, "placement" if is_placement else "marker",
                                  init["name"] or t.get("definition") or t["kind"], rel,
                                  arc["source"]["containerSha256"], envelope=world_ev, offset=t["offset"],
                                  length=t["length"], raw_sha=arc["sha256"],
                                  sha_scope="inflated archive (world records are not hashed separately)",
                                  parser="tools/world_resources_decode.py:parse_world_body")
                rec["provenance"]["loader"] = wrd.L_LOADWORLD + "; " + wrd.L_SPAWNINIT + "; " + wrd.L_INITLOAD
                common = {"level": level, "world": tag, "worldLevel": folder_of.get(tag), "thingType": oid,
                          "kind": t["kind"], "ordinal": t["ordinal"],
                          "slot": t["slot"], "position": init["position"], "orientation": init["orientation"],
                          "allegiance": init["allegiance"], "active": bool(init["active"]),
                          "attachScriptsToUnits": None if init["attachScriptsToUnits"] is None
                          else bool(init["attachScriptsToUnits"]), "meshNumber": init["meshNumber"],
                          "target": init["target"], "name": init["name"] or None, "script": init["script"] or None,
                          "spawnScript": init["spawnScript"] or None}
                if is_placement:
                    rec["placement"] = {**common, "definition": t["definition"], "diesOn": t["diesOn"]}
                    if oid == 28:
                        rec["placement"]["squad"] = init["squad"]
                    rec["relationships"].append(def_relation(
                        "instance-of", "feature" if oid == 35 else "unit", t["definition"],
                        "the record's name string is passed to UPhysicsManager::GetFeatureData (strcmp)" if oid == 35
                        else "the record's name string is passed to UPhysicsManager::GetUnitData (strcmp)"))
                    want = 35 if oid == 35 else 8
                    exact = []
                    for cand in physics["definitions"].get(t["definition"], []):
                        if int(cand["wresThingType"]) != want:
                            continue
                        row = named.get(meshcensus._normalized_mesh_identity(cand["mesh"]))
                        if row and row.get("target"):
                            exact.append(row)
                    if len(exact) == 1:
                        rec["relationships"].append(relation("uses-mesh", exact[0]["target"], "resolved", [
                            evidence("data", "data/default physics.dat", "definition mesh field"),
                            evidence("loader-code", L_READ_RESOURCES + " -> " + L_MESH_DESERIALIZE,
                                     f"this archive's MESH chunk {exact[0]['chunk']} loads that mesh")]))
                    else:
                        reason = f"{len(exact)} same-archive named MESH candidates"
                        if tag == "BSWD" and t["diesOn"] != -1 and t["diesOn"] < level:
                            reason += " (base-world record dies before this level, so LoadWorld skips its mesh)"
                        elif oid == 28 and init["squad"]["amount"] == 0:
                            reason += " (squad amount is 0, so CSquad::Init spawns no units)"
                        rec["relationships"].append(relation("uses-mesh", None, "unresolved", [evidence(
                            "data", "data/default physics.dat", reason)]))
                    stats["placements"] += 1
                else:
                    rec["marker"] = dict(common)
                    for key in ("spawner", "start", "sphereTrigger", "cutscene", "tree", "wall"):
                        if key in init:
                            rec["marker"][key] = init[key]
                    if init.get("cutscene", {}).get("linkTo"):
                        cutscene_links.append((rec, init["cutscene"]["linkTo"]))
                    if oid == 39:
                        rec["marker"]["definition"] = t["definition"]
                        rec["marker"]["diesOn"] = t["diesOn"]
                        rec["relationships"].append(def_relation(
                            "instance-of", "hazard", t["definition"], "a hazard's name string is passed to "
                            "UPhysicsManager::GetHazardData (strcmp)"))
                    if "spawner" in init:
                        sp = init["spawner"]
                        if sp["spawnUnit"]:
                            rec["relationships"].append(def_relation(
                                "spawns-unit", "unit", sp["spawnUnit"], "a spawner's spawn-unit string names a unit "
                                "definition (CSpawnerInitThing::Load; strcmp lookup)", wrd.L_INITLOAD))
                        if sp["spawnerSpawnScript"]:
                            rec["relationships"].append(script_relation(
                                "sets-script", sp["spawnerSpawnScript"], "the spawner's spawn script names the "
                                "script its spawned units run"))
                    stats["markers"] += 1
                thing_common(rec, init, tag)
                thing_rid[(tag, t["ordinal"])] = rid
                if init["name"]:
                    outcome = registry["outcomes"][(tag, t["ordinal"])]
                    (rec["placement"] if is_placement else rec["marker"])["namedThing"] = named_thing_summary(
                        outcome, registry["entries"], init["name"], undecoded)
                    stats["namedRecordsJoined" if outcome["joins"] else "namedRecordsNotJoined"] += 1
                (out["placements"] if is_placement else out["markers"]).append(rec)
        # waypoint paths: CWaypointPath::Load indexes LoadWorld's things[] (the record's slot), keeping waypoints only
        for tag, pid, p in path_ids_here:
            w = decoded[tag]
            by_ordinal = {t["ordinal"]: t for t in w["things"]}
            rec = base_record(pid, "waypoint-path", p["name"], rel, arc["source"]["containerSha256"],
                              envelope="lvlr-chunk(WRES/WRLD/" + tag + ")", offset=p["offset"], length=0,
                              raw_sha=arc["sha256"], sha_scope="inflated archive (paths are not hashed separately)",
                              parser="tools/world_resources_decode.py:parse_world_body")
            rec["provenance"]["loader"] = wrd.L_WAYPOINTS
            kept = [m for m in p["members"] if m["isWaypoint"]]
            rec["waypointPath"] = {"level": level, "world": tag, "ordinal": p["ordinal"], "members": len(p["members"]),
                                   "waypoints": len(kept), "ignoredByLoader": len(p["members"]) - len(kept)}
            for n, m in enumerate(kept):
                t = by_ordinal[m["thingOrdinal"]]
                rec["relationships"].append(relation(
                    "path-member", f"marker:{level:03d}:{tag.lower()}@{t['offset']}", "resolved", [evidence(
                        "loader-code", wrd.L_WAYPOINTS, "the path's index is a slot of LoadWorld's things[] (a record "
                        "takes a slot only when its physics lookup or SpawnThing succeeds) and the thing is a "
                        "waypoint")], order=n))
            stats["pathMembersResolved"] += len(kept)
            stats["pathMembersIgnored"] += len(p["members"]) - len(kept)
            out["paths"].append(rec)
        # compiled scripts
        script_calls: list[tuple[str, list[dict]]] = []
        for tag, sid, s in script_ids_here:
            code = s["code"]
            analysis = wrd.analyse_script(code)
            calls = analysis["calls"]
            script_calls.append((sid, calls))
            rec = base_record(sid, "script-code", s["name"], rel, arc["source"]["containerSha256"],
                              envelope="lvlr-chunk(WRES/WRLD/" + tag + ")/script", offset=s["offset"],
                              length=s["length"], raw_sha=s["sha256"],
                              sha_scope="compiled script bytes (name, object code, 10-byte pad)",
                              parser="tools/world_resources_decode.py:read_object_code + analyse_script")
            rec["provenance"]["loader"] = wrd.L_LOADSCRIPTS + "; " + wrd.L_OBJECTCODE + "; " + wrd.L_SYMTAB
            roles = {role: wrd.literal_args(calls, role) for role in sorted({r for r in wrd.ARG_ROLES.values()})}
            # string literals only for string-typed roles (Teleport also takes a position; non-strings are ignored)
            string_values = lambda role: sorted({a["value"] for a in roles[role] if isinstance(a["value"], str)})
            int_values = lambda role: sorted({a["value"] for a in roles[role] if type(a["value"]) is int})

            def safe_arg_value(val):
                if isinstance(val, float):
                    return val if math.isfinite(val) else None
                if isinstance(val, list):
                    return [v if not isinstance(v, float) or math.isfinite(v) else None for v in val]
                return val

            objectives = [{"native": c["native"], "pc": c["pc"],
                           "args": [None if a is None else safe_arg_value(a["value"]) for a in c["args"]]}
                          for c in calls if c["native"] in wrd.OBJECTIVE_NATIVES]
            rec["scriptCode"] = {
                "level": level, "world": tag, "worldLevel": folder_of.get(tag), "ordinal": s["ordinal"],
                "instructions": len(code["instructions"]),
                "symbols": len(code["symbols"]), "eventFunctions": len(code["eventFunctions"]),
                "handledEvents": analysis["handledEvents"], "fixedEventHandlers": analysis["fixedEventHandlers"],
                "nativeCalls": dict(sorted(collections.Counter(c["native"] for c in calls).items())),
                "objectives": objectives,
                # the VM holds a signed int; CText::GetString takes the DWORD id (exclude bool, a Python int subclass)
                "textIds": sorted({a["value"] & 0xFFFFFFFF for r in ("text", "text-speaker") for a in roles[r]
                                   if type(a["value"]) is int}),
                "helpTextIds": sorted({a["value"] & 0xFFFFFFFF for a in roles["help-text"]
                                       if type(a["value"]) is int}),
                "units": string_values("unit"), "containedUnits": string_values("unit-contained"),
                "waypointPaths": string_values("waypoint-path"), "thingNames": string_values("thing-name"),
                "scripts": [v for v in string_values("script") if v], "postedEvents": string_values("event"),
                "samples": string_values("sample"), "effects": string_values("effect"),
                "spawners": string_values("spawner"), "weapons": string_values("weapon"),
                "goodies": int_values("goodie"), "animations": string_values("animation"),
                "segments": string_values("segment"), "emitters": string_values("emitter"),
                "nonLiteralArguments": {r: sum(1 for a in roles[r] if a["value"] is None) for r in roles
                                        if any(a["value"] is None for a in roles[r])},
                "argumentRule": "a CALL's arguments are its n preceding OP_PUSH instructions (" + wrd.L_SPAWNMESHES
                                + "); a pushed symbol is literal when it holds a stored value and no OP_POP/OP_GETTOP "
                                "writes it (" + wrd.L_PUSH + ")"}
            stats["scriptCalls"] += len(calls)
            stats["scriptCallArguments"] += sum(len(c["args"]) for c in calls)
            stats["scriptCallArgumentsLiteral"] += sum(1 for c in calls for a in c["args"] if a is not None)
            msl = msl_path(tag, s["name"])
            msl_id = "script:" + msl.casefold()
            if msl_id in script_ids:
                rec["relationships"].append(relation("compiled-from", msl_id, "name-match", [evidence(
                    "data", rel, "the compiled script's name equals the .msl file stem in the world's MissionScripts "
                    "folder (WDAT's level number; the compiler is not part of the game; no loader reads .msl files)")],
                    targetName=msl))
            else:
                rec["relationships"].append(relation("compiled-from", None, "unresolved", [evidence(
                    "data", rel, "no .msl file of that stem in the world's MissionScripts folder")], targetName=msl))
            seen = set()
            for role in ("text-speaker", "text"):
                for a in roles[role]:
                    if type(a["value"]) is not int or (role, a["value"] & 0xFFFFFFFF) in seen:
                        continue
                    text_id = a["value"] & 0xFFFFFFFF
                    seen.add((role, text_id))
                    ok = text_id in text_ids
                    stats["scriptTextIdsResolved" if ok else "scriptTextIdsUnresolved"] += 1
                    rec["relationships"].append(relation(
                        "uses-text", TEXT_TABLE_ID if ok else None, "resolved" if ok else "unresolved", [evidence(
                            "loader-code", wrd.L_NATIVES + " " + a["native"] + " -> " + wrd.L_TEXTGET,
                            f"argument {a['argument']} is a text id (the int as a DWORD); english.dat " + (
                                "has an entry with that id" if ok else "has no entry with that id"))],
                        textId=text_id, textSymbol=symbol_of.get(text_id), role=role))
            for text_id in rec["scriptCode"]["helpTextIds"]:
                ok = text_id in text_ids
                stats["scriptHelpTextIdsMatched" if ok else "scriptHelpTextIdsUnresolved"] += 1
                guard = ("; this literal matches the 2302408 retail guard" if text_id == 2302408 else
                         "; this literal is ignored by retail PC")
                if ok:
                    ev = [
                        evidence("data", TEXT_TABLE_ID,
                                 f"english.dat carries an entry with id {text_id} ({text_id:#010x})"),
                        evidence("loader-code", L_SCRIPT_HELP + "; " + L_PCTEXT_GET,
                                 "retail PC AddHelpMessage never queries english.dat: it only acts on 2302408 "
                                 "(via Localization_GetStringById(0xdd)) and ignores all other ids" + guard),
                    ]
                    rec["relationships"].append(relation(
                        "uses-text", TEXT_TABLE_ID, "name-match", ev,
                        textId=text_id, textSymbol=symbol_of.get(text_id), role="help"))
                else:
                    ev = [evidence("loader-code", L_SCRIPT_HELP + "; " + L_PCTEXT_GET,
                                   f"english.dat has no entry with id {text_id} ({text_id:#010x}); retail PC "
                                   "AddHelpMessage never queries english.dat and only acts on 2302408 "
                                   "(via Localization_GetStringById(0xdd))" + guard)]
                    rec["relationships"].append(relation(
                        "uses-text", None, "unresolved", ev,
                        textId=text_id, textSymbol=symbol_of.get(text_id), role="help"))
            for name in string_values("unit"):
                stats["scriptUnitsResolved" if ("unit", name) in def_by_kind_name else "scriptUnitsUnresolved"] += 1
                rec["relationships"].append(def_relation(
                    "spawns-unit", "unit", name, "SpawnThing's first argument goes to UPhysicsManager::GetUnitData and "
                    "SpawnThingByName (strcmp)", wrd.L_NATIVES + " SpawnThing"))
            for name in string_values("unit-contained"):
                stats["scriptContainedUnitsResolved" if ("unit", name) in def_by_kind_name
                      else "scriptContainedUnitsUnresolved"] += 1
                rec["relationships"].append(def_relation(
                    "references-unit", "unit", name, "NumContained compares its argument with each contained unit's "
                    "mUnitData->mName (strcmp)", L_SCRIPT_CONTAINED))
            for name in string_values("waypoint-path"):
                hit = next((pid for _t, pid, p in path_ids_here if fold(p["name"]) == fold(name)), None)
                stats["scriptPathsResolved" if hit else "scriptPathsUnresolved"] += 1
                rec["relationships"].append(relation(
                    "follows-path", hit, "resolved" if hit else "unresolved", [evidence(
                        "loader-code", wrd.L_NATIVES + " FollowWaypoint -> " + wrd.L_FINDNEAREST,
                        "the first path whose name matches (_stricmp) in CWaypointManager::mPaths (the base world's "
                        "paths load first)")], targetName=name))
            for name in string_values("script"):
                if not name:
                    # IScript::SpawnThing and CComplexThing::SetScript treat an empty string as no script.
                    continue
                rec["relationships"].append(script_relation("sets-script", name, "SpawnThing's fourth argument, "
                                                            "SetScript's and SetSpawnScript's names a script"))
            # string literals only: Teleport also takes a position, which names nothing
            name_natives: dict[str, set] = collections.defaultdict(set)
            for c in calls:
                for k, arg in enumerate(c["args"]):
                    if (wrd.ARG_ROLES.get((c["native"], k)) == "thing-name" and arg is not None
                            and isinstance(arg["value"], str)):
                        name_natives[arg["value"]].add(c["native"])
            rec["_thingNames"] = sorted((n, sorted(v)) for n, v in name_natives.items())
            out["scripts"].append(rec)
        # names a script of this level gives its own thing at run time (IScript::SetName)
        runtime = [{"name": n["name"], "script": sid, "pc": n["pc"]} for sid, calls in script_calls
                   for n in named_things.runtime_names(calls)]
        out["registries"][level] = level_registry(registry, thing_rid, runtime, undecoded)
        stats["namedThingEntries"] += len(registry["entries"])
        for rec, link in cutscene_links:
            rel_row = names_thing_relation(link, [], registry["entries"], thing_rid, runtime, undecoded, link=True)
            stats["cutsceneLinks:" + rel_row["status"]] += 1
            rec["relationships"].append(rel_row)
        for rec in out["scripts"]:
            if rec["scriptCode"]["level"] != level or "_thingNames" not in rec:
                continue
            for name, natives in rec.pop("_thingNames"):
                rel_row = names_thing_relation(name, natives, registry["entries"], thing_rid, runtime, undecoded)
                stats["scriptThingNames:" + rel_row["status"]] += 1
                rec["relationships"].append(rel_row)
    return out


DECODED_TAGS = {"ERES": "parse_eres", "SURF": "parse_surf", "SSHD": "parse_sshd", "VSDS": "parse_vsds",
                "PMIB": "parse_pmib", "DMKR": "parse_dmkr"}
L_SYSTEM_INIT = cite("System.cpp", "CSystem::Init (reads the base archive at start-up, before any CGame::RunLevel)",
                     "0x004efb10")
DAMAGE_TEXTURE_FILE = "data\\textures\\mixers\\damage0.tga"
L_KEMPY = cite("DXKempyCube.cpp", "CDXKempyCube::Load", "0x005440a0") + " -> " + cite(
    "landscape.cpp", "GetCubeTextureName", "0x0048de30")
L_WATER = cite("DXWater.cpp", "CDXWater::Load", "0x0055b230")
L_DETAIL = cite("landscape.cpp", "CLandscape::LoadMixerTexture", "0x0048dec0")
L_MIXERS = cite("maptex.cpp", "CMapTex::LoadAll", "0x004914b0")
L_HUD_SPEAKERS = cite("Hud.cpp", "CHud::InitResources", "0x00481650")
CUBE_FACES = ("cent", "up", "right", "down", "left")
MIXER_NAMES = ("grass", "rock", "sand", "snow", "road", "concrete")  # maptex.cpp MIXER_NAMES (0062da98)
HUD_SPEAKERS = 6  # HUD_NUM_SPEAKERS (Hud.h)


def decode_payload(tag: str, payload: bytes) -> dict:
    """The structure a PC loader reads from a level payload, or the reason it could not be decoded."""
    if tag == "LNDS":
        return {"status": "skipped-by-pc-loader", "bytes": len(payload)}
    try:
        return {"status": "decoded", **getattr(wrd, DECODED_TAGS[tag])(payload)}
    except (wrd.DecodeError, struct.error, ValueError) as error:
        return {"status": "undecoded", "reason": str(error)}


def level_rule_textures(terrain: dict) -> list[dict]:
    """Texture names the level's map settings make the code build with sprintf (CMap::Deserialize's calls)."""
    hf = terrain["heightField"]
    rows = []
    for face in CUBE_FACES:
        rows.append({"role": "sky-cube", "name": f"cubes\\cube{hf['skyCube']:02d}_{face}.tga", "format": 0, "levels": 1,
                     "site": L_KEMPY, "rule": "cubes\\cube%.2d_%s.tga from the map's sky-cube number (CMap::Deserialize "
                     "-> CEngine::SetKempyCube) and the face (cent, up, right, down, left); FindTexture(name, 0, 0, 1)"})
    for kind in ("reflection", "caustic"):
        rows.append({"role": "water", "name": f"mixers\\{kind}{hf['water']:02d}.tga", "format": 0, "levels": -1,
                     "site": L_WATER, "rule": f"mixers\\{kind}%.2d.tga from the map's water number (CMap::Deserialize "
                     "-> CEngine::SetWater); FindTexture(name, 0, 0, -1)"})
    rows.append({"role": "terrain-detail", "name": f"mixers\\detail{hf['detailMixer']:02d}.tga", "format": 0,
                 "levels": -1, "site": L_DETAIL, "rule": "mixers\\detail%.2d.tga from the map's detail number "
                 "(CMap::Deserialize); GetTextureByName(name) with its default format 0 and levels -1"})
    return rows


def hud_rule_textures() -> list[dict]:
    return [{"role": "hud-speaker", "name": f"hud\\speaker{i}.tga", "format": 0, "levels": 1, "site": L_HUD_SPEAKERS,
             "rule": "hud\\speaker%1d.tga for i in 0..HUD_NUM_SPEAKERS-1; GetTextureByName(name, TEXFMT_UNKNOWN, "
             "TEX_NORMAL, 1)"} for i in range(HUD_SPEAKERS)]


def link_rule_textures(levels: list[dict], terrain_by_level: dict, dindex: DescriptorIndex, descriptors_by_id: dict,
                       stats: collections.Counter) -> list[dict]:
    """Join the sprintf-built names to the loaded texture records: per level within its own archive, the HUD's in any
    archive. Each joined record gets one named-by-code relation per rule role (the levels are listed in it)."""
    report = []
    reached: dict[tuple[str, str, str], list] = collections.defaultdict(list)
    for lvl in levels:
        n = lvl["level"]["number"]
        terrain = terrain_by_level.get(n)
        if not terrain:
            continue
        archive = lvl["level"]["resourceArchive"]
        rel = archive.split(":", 1)[1] if archive else None
        for row in level_rule_textures(terrain):
            found = dindex.find(row["name"], row["format"], row["levels"], {rel} if rel else set())
            stats["ruleTextureNamesResolved" if found else "ruleTextureNamesUnresolved"] += 1
            lvl["relationships"].append(find_relation("texture-by-rule", found, [evidence(
                "loader-code", row["site"], row["rule"] + "; looked up in this level's archive")],
                role=row["role"], targetName=row["name"]))
            for d in found:
                reached[(d["id"], row["role"], row["site"] + "\t" + row["rule"])].append(f"{n:03d}")
            report.append({"level": f"{n:03d}", "role": row["role"], "name": row["name"],
                           "resolved": [d["id"] for d in found]})
        hf = terrain["heightField"]
        loaded = terrain["mixerMips"][0]["set"] != hf["mixerSet"] if terrain["mixerMips"] else None
        lvl["level"]["terrain"]["mixerTextureFiles"] = {
            "names": [f"data\\textures\\mixers\\{m}{hf['mixerSet']:02d}.tga" for m in MIXER_NAMES],
            "readFromDisk": loaded, "rule": L_MIXERS + ": data\\textures\\mixers\\%s%.2d.tga for MIXER_NAMES and the "
            "map's mixer set, read only when the deserialized set differs; " + (
                "the ERES mixer mips already hold this set, so no file is read (the pixels are in ERES)"
                if loaded is False else "the ERES mixer set differs, so the files would be read (none is installed)")}
    for row in hud_rule_textures():
        found = dindex.find(row["name"], row["format"], row["levels"])
        stats["ruleTextureNamesResolved" if found else "ruleTextureNamesUnresolved"] += 1
        for d in found:
            reached[(d["id"], row["role"], row["site"] + "\t" + row["rule"])].append("all")
        report.append({"level": None, "role": row["role"], "name": row["name"], "resolved": [d["id"] for d in found]})
    for (did, role, site_rule), where in sorted(reached.items()):
        site, rule = site_rule.split("\t", 1)
        scope = "front end and every level" if where == ["all"] else "levels " + ", ".join(sorted(set(where)))
        descriptors_by_id[did]["relationships"].append(relation("named-by-code", None, "code-rule", [evidence(
            "loader-code", site, rule + f" ({scope})")], role=role))
    return report


def world_summary(w: dict) -> dict:
    if "error" in w:
        return {"status": "undecoded", "reason": w["error"]}
    return {"status": "decoded", "version": w["version"], "worldType": w["header"]["worldType"],
            "battleEngineConfigurations": w["header"]["battleEngineConfigurations"], "baseLevel": w["baseLevel"],
            "mapNumber": w["mapNumber"], "namedMeshes": w["namedMeshes"], "scripts": len(w["scripts"]),
            "things": len(w["things"]), "thingSlots": w["slotsCounted"],
            "thingsByKind": dict(sorted(collections.Counter(t["kind"] for t in w["things"]).items())),
            "thingsWithoutSlot": sorted({t.get("definition") or t["kind"] for t in w["things"] if t["slot"] is None}),
            "treeGroups": w["treeGroups"], "treesInGroups": w["treesInGroups"],
            "treeTypes": [{"name": t["name"], "count": t["count"]} for t in w["treeTypes"]],
            "influenceMap": w["influenceMap"], "waypointPaths": len(w["waypointPaths"]), "timings": w["timings"],
            "occupancyGridVersions": w["occupancyGridVersions"], "levelStartTime": w["levelStartTime"],
            "loader": wrd.L_LOADWORLD}


PAR_TEXTURE_PREFIX = 32  # CDXParticleTexture::Get looks up path + 32 ("C:\dev\Onslaught2\data\textures\")


def catalog_particles(game: Path, files: list[dict], dindex: DescriptorIndex, loose: dict,
                      stats: collections.Counter) -> list[dict]:
    """Particle descriptors from data/ParticleSets/*.par walked by tools/particle_set_walk.py.

    Resolves texture slots (Blend_Mode defaults to 0 per ParticleDescriptor constructors, so mBlendMode + 1 == 1 ->
    TEXFMT_R5G6B5 unless overridden), PD_MESH mesh lookups (CPDMesh::Load strips to the last backslash and calls
    CMesh::GetMesh), and all internal REFERENCE / FLOAT_REFERENCE links within each set (stricmp).
    """
    records = []
    for row in files:
        if row["family"] != "particle-set-par":
            continue
        rel = row["path"]
        data = read_install_file(game / rel)
        file_sha = sha256(data)
        walked_error = None
        try:
            walked = psw.walk_descriptors(data)
            blocks = walked["descriptors"]
        except psw.ParticleSetError as error:
            walked_error = str(error)
            # Fallback for partial/malformed particle files: preserve descriptor identity without claiming a full walk.
            lines = data.decode("latin-1").splitlines()
            blocks, current = [], None
            for line in lines:
                key, _, value = line.partition(" ")
                if key == "Particle_Descriptor_Type":
                    try:
                        kind = int(value)
                    except ValueError:
                        current = None
                        continue
                    current = {"ordinal": len(blocks), "offset": None, "length": 0, "type": kind,
                               "typeName": psw.TYPES.get(kind, (str(kind), ()))[0], "name": "", "blendMode": None,
                               "textures": [], "meshes": [], "references": [], "floatReferences": []}
                    blocks.append(current)
                elif current is not None:
                    if key == "Particle_Descriptor_Name":
                        current["name"] = value
                    elif key == "Blend_Mode":
                        try:
                            current["blendMode"] = int(value)
                        except ValueError:
                            current["blendMode"] = None
                    elif key == "Texture":
                        current["textures"].append({"path": value, "blendMode": 0, "blendModeExplicit": False})
                    elif key == "Mesh":
                        current["meshes"].append(value)
                    elif key in psw.REFERENCE and value and value != "NONE":
                        current["references"].append({"token": key, "target": value})
                    elif key in psw.FLOAT_REFERENCE:
                        parts = value.split(" ", 1)
                        if len(parts) == 2 and parts[1] and parts[1] != "NONE":
                            current["floatReferences"].append({"token": key, "value": None, "target": parts[1]})
            for block in blocks:
                bm = block["blendMode"]
                for tex in block["textures"]:
                    tex["blendMode"] = 0 if bm is None else bm
                    tex["blendModeExplicit"] = bm is not None
        file_records: list[tuple[dict, dict]] = []
        by_name_in_file: dict[str, dict] = {}
        for block in blocks:
            ordinal = block["ordinal"]
            offset, length = block["offset"], block["length"]
            raw_sha = sha256(data[offset:offset + length]) if offset is not None and length > 0 else file_sha
            sha_scope = ("descriptor lines (Particle_Descriptor_Type through separator)"
                         if offset is not None and length > 0 else "whole particle-set file")
            rec = base_record(f"effect:{rel.casefold()}#{ordinal}", "effect", block["name"], rel, file_sha,
                              envelope="token-archive-text", offset=offset, length=length, raw_sha=raw_sha,
                              sha_scope=sha_scope,
                              parser="tools/particle_set_walk.py:walk_descriptors + " + TOOL + ":catalog_particles",
                              chunk_path=[ordinal])
            rec["provenance"]["loader"] = L_PARTICLES + "; " + L_PARTICLE_READ
            textures_used = [t for t in block["textures"] if len(t["path"]) > PAR_TEXTURE_PREFIX]
            ref_names = [r["target"] for r in block["references"]]
            fref_names = [r["target"] for r in block["floatReferences"]]
            rec["effect"] = {
                "status": "parsed" if walked_error is None else "partial",
                "descriptorType": block["type"], "descriptorTypeName": block["typeName"],
                "blendMode": block["blendMode"],
                "textures": [t["path"] for t in textures_used],
                "meshes": list(block["meshes"]),
                "references": ref_names,
                "floatReferences": fref_names,
            }
            if walked_error is not None:
                rec["effect"]["walkError"] = walked_error
            for tex in textures_used:
                path, mode, explicit = tex["path"], tex["blendMode"], tex["blendModeExplicit"]
                lookup = path[PAR_TEXTURE_PREFIX:]
                # CPDSimpleSprite/CPDTrail/CPDPMesh constructors set mBlendMode = 0; Texture calls
                # CDXParticleTexture::Get(sval, mBlendMode + 1) -> A4R4G4B4 (2) for 2..3, else R5G6B5 (5).
                fmt = 2 if 2 <= mode + 1 <= 3 else 5
                rec["relationships"].append(find_relation(
                    "uses-texture", dindex.find(lookup, fmt, 1),
                    [evidence("data", rel, f"Texture token of descriptor {block['name']!r} "
                              f"(Blend_Mode {mode}{'' if explicit else ', constructor default 0'})"),
                     evidence("loader-code", cite("ParticleDescriptor.cpp", "texture token: Get(sval, mBlendMode + 1)",
                                                  "n/a") + " -> " + L_PARTICLE_TEX + " -> " + L_TEX_FIND,
                              "name = path + 32; format A4R4G4B4 when Blend_Mode + 1 is 2-3, else R5G6B5 (default "
                              "mBlendMode 0 -> R5G6B5); mip levels 1")],
                    targetName=lookup, requestedFormat=fmt))
            for mesh_path in block["meshes"]:
                filename = mesh_path.rsplit("\\", 1)[-1]
                target = loose.get("data/resources/meshes/" + meshcensus._loose_mesh_key(filename))
                stats["particleMeshes" + ("Resolved" if target else "Unresolved")] += 1
                rec["relationships"].append(relation(
                    "uses-mesh", target["id"] if target else None, "resolved" if target else "unresolved",
                    [evidence("data", rel, f"PD_MESH Mesh token {mesh_path!r}"),
                     evidence("loader-code", L_PD_MESH, "CPDMesh::Load strips through the last backslash and calls "
                              "CMesh::GetMesh(filename, TRUE)")],
                    targetName=filename, role="particle-mesh"))
            file_records.append((rec, block))
            by_name_in_file.setdefault(psw.fold(block["name"]), rec)
        for rec, block in file_records:
            for ref in block["references"]:
                target = by_name_in_file.get(psw.fold(ref["target"]))
                stats["particleInternalRefs" + ("Resolved" if target else "Unresolved")] += 1
                rec["relationships"].append(relation(
                    "uses-effect", target["id"] if target else None, "resolved" if target else "unresolved",
                    [evidence("data", rel, f"{ref['token']} token of {block['name']!r}"),
                     evidence("loader-code", L_PARTICLE_READ + " -> " + L_PARTICLE_FIND,
                              "CTokenArchive::HandleRelocation resolves descriptor references case-insensitively "
                              "within the same particle set")],
                    targetName=ref["target"], role=ref["token"]))
            for fref in block["floatReferences"]:
                target = by_name_in_file.get(psw.fold(fref["target"]))
                stats["particleInternalRefs" + ("Resolved" if target else "Unresolved")] += 1
                rec["relationships"].append(relation(
                    "uses-effect", target["id"] if target else None, "resolved" if target else "unresolved",
                    [evidence("data", rel, f"{fref['token']} function binding of {block['name']!r}"),
                     evidence("loader-code", L_PARTICLE_READ + " -> " + L_PARTICLE_FIND,
                              "CTokenArchive::HandleRelocation resolves float-function references case-insensitively "
                              "within the same particle set")],
                    targetName=fref["target"], role=fref["token"]))
            records.append(rec)
    return records


def effect_index_by_set(effects: list[dict]) -> tuple[dict[str, dict], dict[str, dict]]:
    """Case-insensitive effect lookup tables for MainSet.par (in-game) and Frontend.par (frontend)."""
    mainset: dict[str, dict] = {}
    frontend: dict[str, dict] = {}
    for e in effects:
        container = e["source"]["container"].casefold()
        key = psw.fold(e["name"])
        if container == "data/particlesets/mainset.par":
            mainset.setdefault(key, e)
        elif container == "data/particlesets/frontend.par":
            frontend.setdefault(key, e)
    return mainset, frontend


def link_mesh_effects(meshes: list[dict], mainset: dict[str, dict], stats: collections.Counter) -> None:
    """CRTMesh::Init loads PARTICLE_SET.FindByName(emitter + 1) for every '_'-prefixed mesh emitter."""
    for mesh in meshes:
        for emitter in mesh["mesh"].get("effectEmitters", []):
            lookup = emitter[1:]
            target = mainset.get(psw.fold(lookup)) if lookup else None
            stats["meshEffectEmitters" + ("Resolved" if target else "Unresolved")] += 1
            mesh["relationships"].append(relation(
                "uses-effect", target["id"] if target else None, "resolved" if target else "unresolved",
                [evidence("data", mesh["source"]["container"], f"CEMT emitter {emitter!r} begins with '_'"),
                 evidence("loader-code", L_RTMESH_INIT + " -> " + L_PARTICLE_FIND,
                          "CRTMesh::Init loads PARTICLE_SET.FindByName(name + 1) case-insensitively from MainSet.par")],
                targetName=lookup, emitterName=emitter, role="mesh-emitter"))


PHYSICS_REL_MAP = {
    pvd.WEAPON: ("uses-weapon", "weapon"),
    pvd.MODE: ("uses-weapon-mode", "weapon-mode"),
    pvd.ROUND: ("uses-round", "round"),
    pvd.SPAWNER: ("uses-spawner", "spawner"),
    pvd.COMPONENT: ("uses-component", "component"),
    pvd.EXPLOSION: ("uses-explosion", "explosion"),
    pvd.THING: ("spawns-unit", "unit"),
}


def link_physics_definitions(world: dict, loose: dict, dindex: DescriptorIndex, mainset: dict[str, dict],
                             sound_effects: list[dict], text: dict, stats: collections.Counter) -> None:
    """Join all 9 physics statement kinds' decoded values to other definitions, meshes, effects, sounds, icons and text."""
    def_by_kind_name = world["defByKindName"]
    sfx_heads: dict[bytes, dict] = {}
    for e in sound_effects:
        if e["soundEffect"]["variant"] == 0:
            sfx_heads.setdefault(gtd.stricmp_key(e["name"]), e)
    english = text.get("english")
    text_ids = {e["id"] for e in english["entries"]} if english else set()
    symbol_of = {ident: name for name, ident in text.get("symbols", {}).items()}
    for rec, stmt, is_building in world["physicsStatements"]:
        kind = stmt["kind"]
        for v in stmt["values"]:
            if v["status"] != "read":
                continue
            field, args = v["field"], v["args"]
            if kind == "weapon" and field == "languageName":
                lang_case = args[0]
                text_id = pvd.WEAPON_LANGUAGE_TEXT_IDS.get(lang_case)
                if text_id is not None:
                    ok = text_id in text_ids
                    stats["physicsWeaponText" + ("Resolved" if ok else "Unresolved")] += 1
                    rec["relationships"].append(relation(
                        "uses-text", TEXT_TABLE_ID if ok else None, "resolved" if ok else "unresolved",
                        [evidence("loader-code", L_WEAPON_LANG, f"case {lang_case} maps to text id {text_id:#010x}; "
                                  "english.dat " + ("has" if ok else "has no") + " entry with that id")],
                        textId=text_id, textSymbol=symbol_of.get(text_id), role="weapon-name"))
            for role, target_name in pvd.named_references(kind, v["id"], args):
                if role == pvd.MOUNT:
                    continue
                if role == pvd.BASED_ON:
                    target = def_by_kind_name.get((kind, target_name))
                    stats["physicsDefs" + ("Resolved" if target else "Unresolved")] += 1
                    rec["relationships"].append(relation(
                        "based-on", target["id"] if target else None, "resolved" if target else "unresolved",
                        [evidence("loader-code", L_PHYSICS, f"{kind}.{field} copies defaults from {kind} "
                                  f"{target_name!r} (strcmp)")],
                        targetName=target_name, role=field))
                elif kind == "weapon-mode" and field == "weaponBasedOn" and role == pvd.WEAPON:
                    target = def_by_kind_name.get(("weapon", target_name))
                    stats["physicsDefs" + ("Resolved" if target else "Unresolved")] += 1
                    rec["relationships"].append(relation(
                        "based-on", target["id"] if target else None, "resolved" if target else "unresolved",
                        [evidence("loader-code", L_PHYSICS, f"CWeaponBasedOn (inside weapon-mode) calls "
                                  f"UPhysicsManager::GetWeaponData({target_name!r}) (strcmp)")],
                        targetName=target_name, role=field))
                elif role in PHYSICS_REL_MAP:
                    rtype, target_kind = PHYSICS_REL_MAP[role]
                    target = def_by_kind_name.get((target_kind, target_name))
                    stats["physicsDefs" + ("Resolved" if target else "Unresolved")] += 1
                    extra: dict = {"targetName": target_name, "role": field}
                    if field in ("weapon", "spawner") and len(args) >= 3:
                        extra["mount"] = args[1]
                        extra["slot"] = args[2]
                    elif field == "component" and len(args) >= 2:
                        extra["slot"] = args[1]
                    elif field == "chargeMode" and len(args) >= 1:
                        extra["chargeLevel"] = args[0]
                    rec["relationships"].append(relation(
                        rtype, target["id"] if target else None, "resolved" if target else "unresolved",
                        [evidence("loader-code", L_PHYSICS, f"{kind}.{field} looks up {target_kind} {target_name!r} "
                                  "by strcmp")], **extra))
                elif role == pvd.MESH:
                    eff_name = target_name + ".msh" if is_building else target_name
                    target = loose.get("data/resources/meshes/" + meshcensus._loose_mesh_key(eff_name))
                    stats["physicsMeshes" + ("Resolved" if target else "Unresolved")] += 1
                    ev = [evidence("data", "data/default physics.dat", f"{kind} value id {v['id']} ({field}) names "
                                   f"{target_name!r}")]
                    if is_building:
                        ev.append(evidence("loader-code", L_BUILDING_INIT, "UB_BUILDING appends '.msh' to mUnknown2c"))
                    elif kind == "weapon-mode" and field == "clip":
                        ev.append(evidence("loader-code", cite("weapon.cpp", "CWeapon::Fire (mode->mClipName)", "n/a")
                                           + " -> " + cite("Shell.cpp", "CShell::Init (CRTMesh::Init)", "0x004df550"),
                                           "weapon-mode.clip names a shell-casing mesh loaded by CShell"))
                    rec["relationships"].append(relation(
                        "uses-mesh", target["id"] if target else None, "resolved" if target else "unresolved",
                        ev, targetName=eff_name, role="clip" if kind == "weapon-mode" and field == "clip" else "mesh"))
                elif role == pvd.PARTICLE:
                    target = mainset.get(psw.fold(target_name))
                    stats["physicsEffects" + ("Resolved" if target else "Unresolved")] += 1
                    rec["relationships"].append(relation(
                        "uses-effect", target["id"] if target else None, "resolved" if target else "unresolved",
                        [evidence("loader-code", L_PHYSICS + " -> " + L_PARTICLE_FIND,
                                  f"{kind}.{field} looks up {target_name!r} case-insensitively in MainSet.par")],
                        targetName=target_name, role=field))
                elif role == pvd.SOUND:
                    target = sfx_heads.get(gtd.stricmp_key(target_name))
                    stats["physicsSounds" + ("Resolved" if target else "Unresolved")] += 1
                    rec["relationships"].append(relation(
                        "uses-sound-effect", target["id"] if target else None, "resolved" if target else "unresolved",
                        [evidence("loader-code", L_PHYSICS + " -> " + gtd.L_SFX_FIND,
                                  f"{kind}.{field} looks up {target_name!r} (stricmp) in data/sounds/sounds.sfx")],
                        targetName=target_name, role=field))
                elif role == pvd.ICON:
                    tex_name = f"hud\\{target_name}.tga"
                    found = dindex.find(tex_name, 0, -1)
                    stats["physicsIcons" + ("Resolved" if found else "Unresolved")] += 1
                    rec["relationships"].append(find_relation(
                        "uses-texture", found,
                        [evidence("loader-code", L_WEAPON_ICON + "; " + L_WEAPON_ICON_FORMAT + " -> " + L_TEX_FIND,
                                  f"CWeaponIconName stores mIconName; AccumulateResources formats hud\\{target_name}.tga "
                                  "and calls CTEXTURE::GetTextureByName (default format 0, levels -1)")],
                        targetName=tex_name, role="weapon-icon"))
        if is_building:
            rubble = pvd.DEFAULT_BUILDING_RUBBLE_MESH + ".msh"
            target = loose.get("data/resources/meshes/" + meshcensus._loose_mesh_key(rubble))
            stats["physicsBuildingRubble" + ("Resolved" if target else "Unresolved")] += 1
            rec["relationships"].append(relation(
                "uses-mesh", target["id"] if target else None, "resolved" if target else "unresolved",
                [evidence("loader-code", L_BUILDING_INIT + "; " + L_RTBUILDING_INIT,
                          "CUnitData initializes mUnknown30 to 'm-b-rubble'; CBuilding::InitRenderThing appends '.msh' "
                          "and CRTBuilding::Init loads m-b-rubble.msh")],
                targetName=rubble, role="rubble"))


def link_script_references(scripts: list[dict], mainset: dict[str, dict], def_by_kind_fold: dict[tuple[str, str], dict],
                           goodies: list[dict], stats: collections.Counter) -> None:
    """Link script-code SpawnParticle, Enable/DisableSpawner, Enable/DisableWeapon, and Get/SetGoodieState literals."""
    goodie_by_num = {g["goodie"]["number"]: g for g in goodies}
    for sc in scripts:
        code = sc["scriptCode"]
        for name in code.get("effects", []):
            if not isinstance(name, str):
                continue
            target = mainset.get(psw.fold(name))
            stats["scriptEffects" + ("Resolved" if target else "Unresolved")] += 1
            sc["relationships"].append(relation(
                "uses-effect", target["id"] if target else None, "resolved" if target else "unresolved",
                [evidence("loader-code", wrd.L_NATIVES + " SpawnParticle -> " + L_PARTICLE_FIND,
                          "SpawnParticle's first argument looks up a particle descriptor in MainSet.par (stricmp)")],
                targetName=name))
        for name in code.get("spawners", []):
            if not isinstance(name, str):
                continue
            target = def_by_kind_fold.get(("spawner", psw.fold(name)))
            stats["scriptSpawners" + ("Resolved" if target else "Unresolved")] += 1
            sc["relationships"].append(relation(
                "uses-spawner", target["id"] if target else None, "resolved" if target else "unresolved",
                [evidence("loader-code", wrd.L_NATIVES + " EnableSpawner/DisableSpawner -> " + L_UNIT_SPAWNER,
                          "matches the unit's spawner data name with stricmp")],
                targetName=name))
        for name in code.get("weapons", []):
            if not isinstance(name, str):
                continue
            target = def_by_kind_fold.get(("weapon", psw.fold(name)))
            stats["scriptWeapons" + ("Resolved" if target else "Unresolved")] += 1
            sc["relationships"].append(relation(
                "uses-weapon", target["id"] if target else None, "resolved" if target else "unresolved",
                [evidence("loader-code", wrd.L_NATIVES + " EnableWeapon/DisableWeapon -> " + L_UNIT_WEAPON,
                          "matches the unit's weapon name with stricmp")],
                targetName=name))
        for raw_num in code.get("goodies", []):
            if type(raw_num) is not int:
                continue
            zero_based = raw_num - 1
            target = goodie_by_num.get(zero_based)
            stats["scriptGoodies" + ("Resolved" if target else "Unresolved")] += 1
            sc["relationships"].append(relation(
                "references-goodie", target["id"] if target else None, "resolved" if target else "unresolved",
                [evidence("loader-code", L_SCRIPT_GOODIE,
                          f"scripts number goodies from 1; argument {raw_num} addresses goodie index {zero_based}")],
                scriptGoodieNumber=raw_num, goodieNumber=zero_based))


CODE_TEXTURE_RE = re.compile(r'\b(FindTexture|GetTextureByName)\(\s*"((?:[^"\\]|\\.)+)"\s*(,[^;]*?)?\)\s*[;,)]')
CODE_MESH_RE = re.compile(r'\bGetMesh\(\s*"((?:[^"\\]|\\.)+)"')
CODE_PARTICLE_RE = re.compile(r'\bPARTICLE_SET\.(FindByName|GetPD)\(\s*"((?:[^"\\]|\\.)+)"')
CODE_VIDEO_RE = re.compile(r'\bPlayFullscreen\(\s*"((?:[^"\\]|\\.)+)"')
FUNCTION_RE = re.compile(r"^(?P<sig>.*?\b(?P<name>[A-Za-z_][\w:~]*)\s*\([^;]*)//\s*FUNCTION:\s*(?P<va>0x[0-9a-fA-F]+)")


def code_int(token: str) -> int | None:
    token = token.strip()
    if re.fullmatch(r"-?\d+", token):
        return int(token)
    if token.startswith("TEXFMT_"):
        names = {v: k for k, v in TEX_FORMAT_NAMES.items()}
        return names.get(token[7:])
    return {"TEX_NORMAL": 0}.get(token)


def strip_line_comment(line: str) -> str:
    """Drop a C++ // line comment while preserving // inside string literals."""
    in_string = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_string:
            escaped = True
        elif ch == '"':
            in_string = not in_string
        elif ch == "/" and not in_string and i + 1 < len(line) and line[i + 1] == "/":
            return line[:i]
    return line


def code_references(decomp: Path | None) -> dict:
    """Literal texture, mesh, sound-effect, particle-effect and FMV names in the decompilation's sources (optional)."""
    refs = {"textures": [], "meshes": [], "effects": [], "particles": [], "videos": [], "source": None}
    if decomp is None:
        return refs
    try:
        src = discovery.resolve_path(decomp, "src", want_dir=True)
    except discovery.DiscoveryError as error:
        raise CatalogInputError(f"the selected source src directory is invalid: {error}") from error
    if src is None:
        raise CatalogInputError("the selected source has no src directory")
    decomp = src.parent
    head = git_head_of(decomp)
    refs["source"] = (f"selected source src/ (git HEAD {head}; working tree not verified)" if head else
                      "selected source src/ (unknown commit)")
    try:
        cpp_paths = discovery.matching_files(src, lambda name: name.endswith(".cpp"))
    except discovery.ReparseError as error:
        raise CatalogInputError(f"not a regular file (symlink or reparse entry): {error}") from error
    except discovery.DiscoveryError as error:
        raise CatalogInputError(f"the selected source src directory cannot be read: {error}") from error
    for path in cpp_paths:
        function = None
        for number, line in enumerate(read_install_file(path).decode("latin-1").splitlines(), 1):
            m = FUNCTION_RE.match(line)
            if m:
                function = f"{m.group('name')} @{m.group('va').lower()}"
            code_line = strip_line_comment(line)
            site = f"selected source src/{path.name}:{number} {function or '(file scope)'}"
            for m in CODE_TEXTURE_RE.finditer(code_line):
                args = [a for a in (m.group(3) or "").lstrip(",").split(",") if a.strip()]
                values = [code_int(a) for a in args]
                if m.group(1) == "GetTextureByName":
                    fmt = values[0] if len(values) > 0 else 0
                    levels = values[2] if len(values) > 2 else -1
                else:
                    fmt = values[0] if len(values) > 0 else None
                    levels = values[2] if len(values) > 2 else None
                refs["textures"].append({"name": m.group(2).replace("\\\\", "\\"), "format": fmt, "levels": levels,
                                         "site": site, "call": m.group(1)})
            for m in CODE_MESH_RE.finditer(code_line):
                refs["meshes"].append({"name": m.group(1).replace("\\\\", "\\"), "site": site})
            for m in CODE_EFFECT_RE.finditer(code_line):
                refs["effects"].append({"name": m.group(2).replace("\\\\", "\\"), "call": m.group(1), "site": site})
            for m in CODE_PARTICLE_RE.finditer(code_line):
                refs["particles"].append({"name": m.group(2).replace("\\\\", "\\"), "call": m.group(1),
                                          "file": path.name, "site": site})
            for m in CODE_VIDEO_RE.finditer(code_line):
                refs["videos"].append({"name": m.group(1).replace("\\\\", "\\"), "site": site})
    return refs


def git_head_of(path: Path) -> str | None:
    try:
        root = subprocess.run(["git", "-C", str(path), "rev-parse", "--show-toplevel"], capture_output=True,
                              text=True, check=True).stdout.strip()
        if Path(root).resolve(strict=True) != path.resolve(strict=True):
            return None
        return subprocess.run(["git", "-C", str(path), "rev-parse", "--verify", "HEAD"], capture_output=True,
                              text=True, check=True).stdout.strip()
    except (OSError, RuntimeError, subprocess.CalledProcessError):
        return None


def link_code_references(refs: dict, dindex: DescriptorIndex, descriptors_by_id: dict, loose: dict,
                         stats: collections.Counter, images: list[dict] | None = None) -> list[dict]:
    # CDXTexture::InitDeviceObjects reads disk textures relative to data\textures\ (never Dial.raw or other dirs).
    tex_prefix = "data/textures/"
    images_by_name = {fold(img["source"]["container"][len(tex_prefix):]): img for img in (images or [])
                      if img["source"]["container"].casefold().startswith(tex_prefix)}
    unresolved = []
    for ref in refs["textures"]:
        found = dindex.find(ref["name"], ref["format"], ref["levels"])
        stats["codeTextureSites"] += 1
        if not found:
            img = images_by_name.get(fold(ref["name"]))
            if img is not None:
                img["relationships"].append(relation("named-by-code", None, "code-site", [evidence(
                    "loader-code", ref["site"], f"{ref['call']}(\"{ref['name']}\", ...) reads this disk image via "
                    + L_TEX_INITDEV + " when mAllowManualTextures is enabled")]))
                continue
            stats["codeTextureSitesUnresolved"] += 1
            unresolved.append(ref)
        for d in found:
            d["relationships"].append(relation("named-by-code", None, "code-site", [evidence(
                "loader-code", ref["site"], f"{ref['call']}(\"{ref['name']}\", format {ref['format']}, levels "
                f"{ref['levels']}) finds this loaded texture by name" + (
                    "" if ref["format"] is not None and ref["levels"] is not None else
                    " (non-literal format or levels: name-only match)"))]))
    for ref in refs["meshes"]:
        target = loose.get("data/resources/meshes/" + meshcensus._loose_mesh_key(ref["name"]))
        stats["codeMeshSites"] += 1
        if target is None:
            stats["codeMeshSitesUnresolved"] += 1
            continue
        target["relationships"].append(relation("named-by-code", None, "code-site", [evidence(
            "loader-code", ref["site"], f"CMesh::GetMesh(\"{ref['name']}\") names this mesh")]))
    return unresolved


def link_code_particles(refs: dict, mainset: dict[str, dict], frontend: dict[str, dict],
                        stats: collections.Counter) -> list[str]:
    """Literal particle names game code asks PARTICLE_SET.FindByName / GetPD for (with --decomp)."""
    unresolved = []
    for ref in refs.get("particles", []):
        stats["codeParticleSites"] += 1
        key = psw.fold(ref["name"])
        is_fe = ref["file"].upper().startswith("FEP")
        target = (frontend.get(key) or mainset.get(key)) if is_fe else mainset.get(key)
        if target is None:
            stats["codeParticleSitesUnresolved"] += 1
            unresolved.append(ref["name"])
            continue
        target["relationships"].append(relation("named-by-code", None, "code-site", [evidence(
            "loader-code", ref["site"], f"PARTICLE_SET.{ref['call']}(\"{ref['name']}\") finds this descriptor "
            "(" + L_PARTICLE_FIND + "; " + ("Frontend.par" if is_fe and key in frontend else "MainSet.par") + ")")]))
    return sorted(set(unresolved))


def link_code_videos(refs: dict, videos: list[dict], stats: collections.Counter) -> list[str]:
    """Literal FMV names passed to PlayFullscreen (with --decomp)."""
    by_rel = {v["source"]["container"].casefold(): v for v in videos}
    unresolved = []
    for ref in refs.get("videos", []):
        stats["codeVideoSites"] += 1
        rel = f"data/video/{ref['name'].replace(chr(92), '/')}.vid".casefold()
        target = by_rel.get(rel)
        if target is None:
            stats["codeVideoSitesUnresolved"] += 1
            unresolved.append(ref["name"])
            continue
        target["relationships"].append(relation("named-by-code", None, "code-site", [evidence(
            "loader-code", ref["site"], f"PlayFullscreen(\"{ref['name']}\") plays {target['source']['container']} "
            "(" + L_FMV_PLAY + ")")]))
    return sorted(set(unresolved))


LANGUAGE_LANES = ("english", "french", "german", "spanish", "italian")


def read_text_tables(game: Path, files: list[dict]) -> dict:
    """Language tables (entries with id, text and voice name) and the text.stf symbol ids."""
    out: dict = {"tables": {}, "symbols": {}, "_snapshots": {}}

    def snapshot(rel: str, data: bytes) -> None:
        out["_snapshots"][rel] = {"sha": sha256(data), "size": len(data), "lines": data.count(b"\n")}
        if rel.casefold().endswith(".stf"):
            out["_snapshots"][rel]["defines"] = len(re.findall(rb"(?m)^\s*#define\s", data))

    seen_lanes: set[str] = set()
    for row in files:
        if row["family"] == "language-dat":
            path = game / row["path"]
            data = read_install_file(path)
            lane = PurePosixPath(row["path"]).stem.casefold()
            if lane in seen_lanes:
                raise CatalogInputError("ambiguous language table name")
            seen_lanes.add(lane)
            snapshot(row["path"], data)
            try:
                lang = language_dat_decode.parse_lang_dat_bytes(data, path=path)
                entries = [language_dat_decode.entry_record(lang, data, e) for e in lang.entries]
            except (ValueError, struct.error) as error:
                out.setdefault("errors", {})[row["path"]] = str(error)
                continue
            out["tables"][lane] = {"path": row["path"], "sha": sha256(data), "entries": entries, "version": lang.ver}
    symbols = [row for row in files if row["path"].casefold() == "data/missionscripts/text/text.stf"]
    if len(symbols) > 1:
        raise CatalogInputError("ambiguous text symbol table path")
    if symbols:
        row = symbols[0]
        if row["family"] != "stf-text-table":
            raise CatalogInputError(f"not a regular file: {row['path']}")
        data = read_install_file(game / row["path"])
        snapshot(row["path"], data)
        try:
            out["symbols"] = {name: ident for ident, name in language_dat_decode.parse_text_stf_bytes(data).items()}
        except (ValueError, struct.error) as error:
            out.setdefault("errors", {})[row["path"]] = str(error)
    out["english"] = out["tables"].get("english")
    return out


def link_voice(text: dict, audio_by_path: dict, stats: collections.Counter) -> None:
    names = {ident: name for name, ident in text["symbols"].items()}
    for lane in LANGUAGE_LANES:
        table = text["tables"].get(lane)
        if not table:
            continue
        for entry in table["entries"]:
            if not entry["audio"]:
                continue
            path = f"data/sounds/{lane}/messagebox/{entry['audio']}.ogg".casefold()
            rec = audio_by_path.get(path)
            stats["voiceEntries"] += 1
            if rec is None:
                stats["voiceEntriesWithoutFile"] += 1
                continue
            stats["voiceFilesLinked"] += 1
            rec["description"] = {"text": entry["text"], "evidence": f"{table['path']} entry {entry['hex']} "
                                  f"({names.get(entry['id']) or 'no text.stf symbol'}) names this sound; "
                                  f"{L_SOUNDNAME} -> {L_MSGBOX} plays data\\sounds\\<language>\\messagebox\\<name>.ogg"}
            rec["audio"]["textId"] = entry["id"]
            rec["audio"]["textSymbol"] = names.get(entry["id"])


def catalog_text_inventory(game: Path, files: list[dict], text: dict) -> list[dict]:
    records = []
    for row in files:
        fam, rel = row["family"], row["path"]
        if fam not in ("mission-script-msl", "mission-text-txt", "stf-text-table", "language-dat", "sfx-catalog"):
            continue
        snapshot = text.get("_snapshots", {}).get(rel)
        data = None if snapshot is not None else read_install_file(game / rel)
        file_sha = snapshot["sha"] if snapshot is not None else sha256(data)
        file_size = snapshot["size"] if snapshot is not None else len(data)
        atype = {"mission-script-msl": "script", "mission-text-txt": "mission-text", "stf-text-table": "text-symbols",
                 "language-dat": "text-table", "sfx-catalog": "sound-table"}[fam]
        rec = base_record(f"{atype}:{rel.casefold()}", atype, PurePosixPath(rel).name, rel, file_sha,
                          envelope="file", offset=0, length=file_size, raw_sha=file_sha, sha_scope="whole file",
                          parser=TOOL + ":catalog_text_inventory")
        info: dict = {"lines": snapshot["lines"] if snapshot is not None else data.count(b"\n")}
        level = re.match(r"data/missionscripts/level(\d{3})/", rel, re.IGNORECASE)
        if level:
            info["levelFolder"] = int(level.group(1))
        if fam == "stf-text-table":
            info["defines"] = (snapshot["defines"] if snapshot is not None else
                               len(re.findall(rb"(?m)^\s*#define\s", data)))
            rec["provenance"]["loader"] = "build-time #include (FrontEndText.cpp, MenuItem.cpp, FEPGoodies.cpp)"
        elif fam == "language-dat":
            table = text["tables"].get(PurePosixPath(rel).stem.casefold())
            if table:
                info.update(entries=len(table["entries"]), withVoice=sum(1 for e in table["entries"] if e["audio"]),
                            version=table["version"])
            rec["provenance"]["loader"] = L_TEXT_LOAD
            rec["provenance"]["parser"] = "tools/language_dat_decode.py:parse_lang_dat_bytes"
        elif fam == "mission-script-msl":
            info["includes"] = re.findall(r'(?m)^\s*#include\s+"([^"]+)"', data.decode("latin-1"))[:32]
            rec["provenance"]["loader"] = "runtime reader not established (compiled scripts travel in the level data)"
        elif fam == "sfx-catalog":
            rec["provenance"]["loader"] = L_SFX
        else:
            rec["provenance"]["loader"] = "runtime owner unknown"
        rec["file"] = info
        records.append(rec)
    return records


def link_compiled_scripts(inventory: list[dict], scripts: list[dict]) -> None:
    """Each .msl record lists the compiled scripts whose name matches its stem in its level folder, and what they
    reference (the union over those copies; the compiled form is the evidence, the .msl text is not parsed)."""
    by_msl: dict[str, list[dict]] = collections.defaultdict(list)
    for sc in scripts:
        for r in sc["relationships"]:
            if r["type"] == "compiled-from" and r["target"]:
                by_msl[r["target"]].append(sc)
    for rec in inventory:
        if rec["type"] != "script":
            continue
        copies = sorted(by_msl.get(rec["id"], []), key=lambda x: x["id"])
        for sc in copies:
            rec["relationships"].append(relation("compiled-as", sc["id"], "name-match", [evidence(
                "data", sc["source"]["container"], "a compiled script in a level's WRES carries this file's stem as "
                "its name (no loader reads .msl files)")]))
        if not copies:
            continue
        union = lambda key: sorted({v for sc in copies for v in sc["scriptCode"][key]}, key=str)
        rec["file"]["compiled"] = {
            "copies": len(copies), "units": union("units"), "containedUnits": union("containedUnits"),
            "textIds": union("textIds"), "helpTextIds": union("helpTextIds"),
            "waypointPaths": union("waypointPaths"), "thingNames": union("thingNames"), "scripts": union("scripts"),
            "postedEvents": union("postedEvents"), "handledEvents": union("handledEvents"),
            "effects": union("effects"), "spawners": union("spawners"), "weapons": union("weapons"),
            "goodies": union("goodies"), "animations": union("animations"), "segments": union("segments"),
            "objectiveCallsPerCopy": max(len(sc["scriptCode"]["objectives"]) for sc in copies),
            "objectiveNatives": sorted({o["native"] for sc in copies for o in sc["scriptCode"]["objectives"]}),
            "basis": "the compiled copies' literal call arguments (" + wrd.L_OBJECTCODE + ")"}


def payload_use(tag: str, decoded: dict, archive: str) -> dict | None:
    """What the game does with a decoded VSDS, PMIB or DMKR payload, by the code that reads its result."""
    if decoded["status"] != "decoded":
        return None
    if tag == "VSDS":
        return {"rule": "each shader joins CVertexShader's list; CVertexShader::Create returns a listed declaration "
                        "shader whose type and declaration bytes equal the caller's (CVertexShader::BuildRenderInfoShader "
                        "asks by render state), and any other only for the caller's own function pointer, so these are "
                        "found by key, never by name",
                "loader": wrd.L_VS_CREATE}
    if tag == "PMIB":
        return {"rule": "CLandscapeIB::CreateIndexBuffer copies the words from a set's offset to the next as the index "
                        "strip of the landscape patches of that level (2 << level cells a side) and edge mask, whose "
                        "vertices CLandscapeVB::Create makes (cells + 1) squared",
                "loader": wrd.L_PATCH_IB + "; " + wrd.L_PATCH_VB}
    if tag == "DMKR":
        base = PurePosixPath(archive).name.casefold() == "base_res_pc.aya"
        return {"rule": "CDamage::DeserializeAll sets mLoaded, and CDamage::Init (from CDXLandscape::Init) builds the "
                        "texture from " + DAMAGE_TEXTURE_FILE + " only when nothing was deserialized; "
                        + ("the base archive is read at start-up (" + L_SYSTEM_INIT + "), before any level's "
                           "CDXLandscape::Init, so that file is never read" if base else
                           "this payload replaces the texture when its archive is read"),
                "replacesFile": DAMAGE_TEXTURE_FILE, "fileReadFromDisk": False if base else None,
                "loader": wrd.L_DMKR + "; " + wrd.L_DAMAGE_INIT}
    return None


def catalog_payloads(collect: dict, registries: dict) -> list[dict]:
    records = []
    for p in collect["payloads"]:
        rec = base_record(f"level-payload:{p['archive'].casefold()}#{p['chunk']}", "level-payload",
                          f"{p['tag']} of {PurePosixPath(p['archive']).name}", p["archive"], p["sha"],
                          envelope=f"lvlr-chunk({p['tag']})", offset=p["offset"], length=p["length"],
                          raw_sha=p["payloadSha"], sha_scope=f"{p['tag']} chunk payload", parser=TOOL + ":collect_chunk",
                          chunk_path=[p["chunk"]])
        rec["provenance"]["loader"] = PAYLOAD_LOADERS.get(p["tag"], "unknown tag (traced and skipped)")
        rec["payload"] = {"tag": p["tag"], "innerTags": p["innerTags"]}
        if p["tag"] == "WRES":
            level = p["archiveRec"]["archive"].get("level")
            registry = registries.get(level)
            if registry is None:
                decoded = {"status": "undecoded", "reason": "no complete world analysis was available"}
            elif registry["complete"]:
                decoded = {"status": "decoded"}
            else:
                decoded = {"status": "incomplete", "parts": registry["undecodedWorlds"]}
            rec["payload"]["structure"] = decoded["status"]
            rec["payload"]["decoded"] = decoded
        elif p["decoded"] is not None:
            rec["payload"]["structure"] = p["decoded"]["status"]
            rec["payload"]["decoded"] = p["decoded"]
            use = payload_use(p["tag"], p["decoded"], p["archive"])
            if use:
                rec["payload"]["use"] = use
        else:
            rec["payload"]["structure"] = "not itemised yet"
        records.append(rec)
    return records


# CFEPBriefing::ActiveNotification: the briefing a selected level shows (a level's variants share the first one's).
BRIEFING_LEVEL = {**{n: n for n in (100, 110, 200, 211, 221, 231, 300, 311, 321, 331, 400, 411, 421, 431, 500, 511,
                                    512, 521, 523, 600, 611, 621, 700, 710, 720, 731, 741, 800)},
                  212: 211, 222: 221, 232: 231, 312: 311, 322: 321, 332: 331, 412: 411, 422: 421, 432: 431,
                  522: 521, 524: 523, 612: 611, 622: 621, 732: 731, 742: 741}


def catalog_levels(archives: list[dict], placements: list[dict], videos: list[dict], game: Path, files: list[dict],
                   worlds: dict | None = None, payloads: list[dict] | None = None,
                   registries: dict | None = None) -> list[dict]:
    headers = {}
    wh_path = find_install_file(game, "data/worldheaders.dat")
    if wh_path is not None:
        try:
            for r in worldheaders_decode.parse_worldheaders(read_install_file(wh_path)).records:
                headers[r.world_id] = r.configs
        except (worldheaders_decode.WorldHeadersError, ValueError, struct.error):
            pass
    folders = collections.Counter()
    for row in files:
        m = re.match(r"data/missionscripts/level(\d{3})/", row["path"], re.IGNORECASE)
        if m:
            folders[int(m.group(1))] += 1
    by_level = collections.defaultdict(list)
    for p in placements:
        by_level[p["placement"]["level"]].append(p)
    briefings = collections.defaultdict(list)
    for v in videos:
        for r in v["relationships"]:
            if r["type"] == "briefing-for-level":
                briefings[int(r["target"].split(":")[1])].append(v["id"])
    levels = []
    numbers = sorted({a["archive"]["level"] for a in archives if a["archive"].get("level") is not None}
                     | set(headers) | set(folders))
    for n in numbers:
        arc = next((a for a in archives if a["archive"].get("level") == n), None)
        rec = base_record(f"level:{n:03d}", "level", f"level {n:03d}", arc["source"]["container"] if arc else
                          "data/worldheaders.dat", arc["source"]["containerSha256"] if arc else "0" * 64,
                          envelope="logical", offset=None, length=0, raw_sha=arc["sha256"] if arc else "0" * 64,
                          sha_scope="the level's inflated resource archive" if arc else "none (no resource archive)",
                          parser=TOOL + ":catalog_levels")
        defs = collections.Counter(p["placement"]["definition"] for p in by_level.get(n, []))
        rec["level"] = {"number": n, "resourceArchive": arc["id"] if arc else None,
                        "worldHeaderConfigurations": headers.get(n),
                        "missionScriptFiles": folders.get(n, 0), "placements": len(by_level.get(n, [])),
                        "placementsByDefinition": dict(defs.most_common()),
                        "meshesLoaded": len(arc["archive"]["meshChunks"]) if arc else 0,
                        "briefingVideos": briefings.get(n, []),
                        "worlds": {tag: world_summary(w) for tag, w in sorted((worlds or {}).get(n, {}).items())},
                        "terrain": level_terrain(arc, payloads or [])}
        if registries and n in registries:
            rec["level"]["namedThings"] = registries[n]
        if arc:
            rec["relationships"].append(relation("resources", arc["id"], "resolved", [evidence(
                "loader-code", L_RESOURCE_NAME, "level N reads data\\Resources\\%03d_res_%s.aya")]))
        shown = BRIEFING_LEVEL.get(n)
        if shown is not None:
            for vid in briefings.get(shown, []):
                rec["relationships"].append(relation("briefing-video", vid, "resolved", [evidence(
                    "loader-code", L_BRIEFING, f"the briefing for level {n} is level {shown}'s "
                    "(the switch on the selected level)")]))
        if n in headers:
            rec["relationships"].append(relation("world-header", None, "resolved", [evidence(
                "loader-code", L_HEADERS, f"worldheaders.dat record world_id {n}")]))
        levels.append(rec)
    return levels


def level_terrain(arc: dict | None, payloads: list[dict]) -> dict:
    """The decoded ERES, SURF, SSHD and LNDS payloads of the level's archive (summaries; no pixel or height bytes)."""
    if arc is None:
        return {}
    out: dict = {}
    for p in payloads:
        if p["archive"] != arc["source"]["container"] or p["decoded"] is None:
            continue
        d = p["decoded"]
        if p["tag"] == "ERES" and d["status"] == "decoded":
            out["mapNumber"] = d["mapNumber"]
            out["heightField"] = d["heightField"]
            out["mixerMips"] = [{k: m[k] for k in ("mip", "set", "size", "textures")} for m in d["mixerMips"]]
            out["mixerMap"] = d["mixerMap"]
        key = {"ERES": "engine", "SURF": "surf", "SSHD": "staticShadows", "LNDS": "landscape", "VSDS": "vertexShaders",
               "PMIB": "patchStrips", "DMKR": "damageTexture"}[p["tag"]]
        out.setdefault("payloads", {})[key] = {"status": d["status"], "payload": f"level-payload:"
                                               f"{p['archive'].casefold()}#{p['chunk']}"}
        if p["tag"] in ("SURF", "SSHD") and d["status"] == "decoded":
            out[key] = {k: v for k, v in d.items() if k != "status"}
    return out


LEVEL_ARCHIVE_RE = re.compile(r"data/resources/(\d{3})_res_pc\.aya$")


def compute_usage(assets: list[dict]) -> None:
    """Per-asset usage from the resolved relationships (derived; every fact traces to a relationship).

    Placements are counted per (mesh, level) pair once, and a texture record only counts the levels whose
    archive carries it, so per-archive copies of one texture never multiply a placement.
    """
    by_id = {a["id"]: a for a in assets}
    pair_count: collections.Counter = collections.Counter()
    pair_defs: dict[tuple, set] = collections.defaultdict(set)
    mesh_extra: dict[str, dict] = collections.defaultdict(lambda: {"goodies": set(), "archiveLevels": set(),
                                                                    "imposterLevels": set(), "codeSites": 0})
    for a in assets:
        for r in a["relationships"]:
            targets = [r["target"]] if r.get("target") else (r.get("targets") or [])
            for t in targets:
                if not t.startswith("mesh:"):
                    continue
                if a["type"] == "placement" and r["type"] == "uses-mesh":
                    key = (t, a["placement"]["level"])
                    pair_count[key] += 1
                    pair_defs[key].add(a["placement"]["definition"])
                elif a["type"] == "goodie":
                    mesh_extra[t]["goodies"].add(a["goodie"]["number"])
                elif a["type"] == "resource-archive" and r["type"] == "loads-mesh" and a["archive"].get("level") is not None:
                    mesh_extra[t]["archiveLevels"].add(a["archive"]["level"])
                elif r["type"] == "imposter-of-mesh":
                    m = LEVEL_ARCHIVE_RE.search(r["archive"])
                    if m:
                        mesh_extra[t]["imposterLevels"].add(int(m.group(1)))
        if a["type"] == "mesh":
            mesh_extra[a["id"]]["codeSites"] += sum(1 for r in a["relationships"] if r["type"] == "named-by-code")
    pairs_of_mesh: dict[str, set] = collections.defaultdict(set)
    for key in pair_count:
        pairs_of_mesh[key[0]].add(key)

    def from_pairs(pairs: set) -> dict:
        defs = set()
        for key in pairs:
            defs |= pair_defs[key]
        return {"placements": sum(pair_count[k] for k in pairs), "levels": sorted({f"{k[1]:03d}" for k in pairs}),
                "definitions": sorted(defs)}

    basis = "derived from resolved relationships in this catalogue; placements counted once per (mesh, level)"
    for a in assets:
        if a["type"] != "mesh":
            continue
        extra = mesh_extra[a["id"]]
        u = {**from_pairs(pairs_of_mesh[a["id"]]), "goodies": sorted(extra["goodies"]),
             "archiveLevels": [f"{n:03d}" for n in sorted(extra["archiveLevels"])],
             "imposterLevels": [f"{n:03d}" for n in sorted(extra["imposterLevels"])], "codeSites": extra["codeSites"]}
        a["usage"] = {**u, "summary": usage_sentence(u, "mesh"), "basis": basis}
    desc_state: dict[str, dict] = {}
    for a in assets:
        if a["type"] != "texture-descriptor":
            continue
        td = a["textureDescriptor"]
        levels = set()
        for o in td["occurrences"]:
            m = LEVEL_ARCHIVE_RE.search(o["archive"].casefold())
            if m:
                levels.add(int(m.group(1)))
        desc_state[a["id"]] = {"pairs": set(), "levelsCarried": levels, "meshes": set(), "effects": set(),
                               "goodies": set(), "archives": {o["archive"] for o in td["occurrences"]},
                               "roles": {{"TEXT": "level/front-end texture", "IMPS": "imposter atlas", "PLAT": "font",
                                          "GDIE": "goodie"}[o.get("via", "TEXT")] for o in td["occurrences"]},
                               "codeSites": sum(1 for r in a["relationships"] if r["type"] == "named-by-code")}
    for a in assets:
        for r in a["relationships"]:
            targets = [r["target"]] if r.get("target") else (r.get("targets") or [])
            for t in targets:
                st = desc_state.get(t)
                if st is None:
                    continue
                if a["type"] == "mesh" and r["type"] == "uses-texture":
                    st["meshes"].add(a["id"])
                    st["pairs"] |= {k for k in pairs_of_mesh[a["id"]] if k[1] in st["levelsCarried"]}
                elif a["type"] == "effect":
                    st["effects"].add(a["name"])
                elif a["type"] == "goodie":
                    st["goodies"].add(a["goodie"]["number"])
                elif a["type"] == "definition" and r["type"] == "uses-texture":
                    st["roles"].add(r.get("role") or "definition")

    def texture_usage(states: list[dict]) -> dict:
        pairs, out = set(), {"meshes": set(), "effects": set(), "goodies": set(), "archives": set(), "roles": set()}
        code = 0
        for st in states:
            pairs |= st["pairs"]
            code += st["codeSites"]
            for k in out:
                out[k] |= st[k]
        u = {**from_pairs(pairs), **{k: sorted(v) for k, v in out.items()}, "codeSites": code}
        u["archives"] = len(u["archives"])
        return u

    for a in assets:
        if a["type"] == "texture-descriptor":
            u = texture_usage([desc_state[a["id"]]])
        elif a["type"] == "texture":
            u = texture_usage([desc_state[d] for d in a.get("loadedByDescriptors", [])])
        else:
            continue
        a["usage"] = {**u, "summary": usage_sentence(u, "texture"), "basis": basis}


def usage_sentence(u: dict, kind: str) -> str:
    parts = []
    if u.get("definitions"):
        names = u["definitions"]
        parts.append(f"placed {u['placements']} times as {', '.join(names[:4])}"
                     + (f" (+{len(names) - 4} more)" if len(names) > 4 else "")
                     + f" in levels {', '.join(u['levels'][:8])}" + (" ..." if len(u["levels"]) > 8 else ""))
    if kind == "mesh" and u.get("archiveLevels"):
        parts.append(f"loaded by {len(u['archiveLevels'])} level archive(s)")
    if kind == "mesh" and u.get("imposterLevels"):
        parts.append(f"has imposters in {len(u['imposterLevels'])} level(s)")
    if kind == "texture" and u.get("meshes"):
        parts.append(f"on {len(u['meshes'])} mesh(es)")
    if u.get("effects"):
        parts.append(f"in {len(u['effects'])} particle effect(s)")
    if u.get("goodies"):
        parts.append("goodie " + ", ".join(str(g) for g in u["goodies"][:6]))
    if u.get("codeSites"):
        parts.append(f"named by {u['codeSites']} code site(s)")
    roles = [r for r in u.get("roles", []) if r in ("font", "imposter atlas", "weapon-icon")]
    if roles:
        parts.append(" and ".join(roles))
    if not parts and u.get("archives"):
        parts.append(f"carried by {u['archives']} archive(s); no mesh, effect, goodie or code use established")
    return "; ".join(parts) or "no use established"


# --------------------------------------------------------------- battle engine configurations and sound effects
CODE_EFFECT_RE = re.compile(r'\b(GetEffectByName|PlayNamedEffect)\(\s*"((?:[^"\\]|\\.)+)"')
L_SCRIPT_SAMPLE = cite("MissionScript/IScript.cpp", "IScript::PlaySample -> CSoundManager::PlayNamedSample", "0x005381f0")
L_SAMPLE_BANK = cite("pcsoundmanager.cpp", "CPCSoundManager::LoadSampleBank (the current language's XAP bank)",
                     "0x00517d00")
L_FE_CONFIG = cite("FEPBEConfig.cpp", "CFEPBEConfig::Load (worldheaders.dat: a level's configuration names, appended) and "
                   "GetConfigName, then UBattleEngineDataManager::GetConfiguration(name)", "0x0044fe70")


def float_field(value: dict | None) -> float | None:
    return None if value is None else value["value"]


def catalog_configurations(game: Path, files: list[dict], defs_by_kind_name: dict, loose: dict, text: dict,
                           stats: collections.Counter) -> tuple[list[dict], dict | None]:
    """The battle engine configurations as CBattleEngineData::Load reads them, with what each names."""
    del files
    path = find_install_file(game, "data/battle engine configurations.dat")
    if path is None:
        return [], None
    rel = path.relative_to(Path(os.path.abspath(game))).as_posix()
    data = read_install_file(path)
    try:
        parsed = gtd.parse_battle_engine_configurations(data)
    except gtd.DecodeError as error:
        stats["configurationFileUndecoded"] += 1
        return [], {"status": "undecoded", "reason": str(error), "container": rel}
    english = text.get("english")
    text_ids = {e["id"] for e in english["entries"]} if english else set()
    symbol_of = {ident: name for name, ident in text.get("symbols", {}).items()}
    records = []
    for c in parsed["records"]:
        rid = f"configuration:{rel.casefold()}#{c['index']}"
        rec = base_record(rid, "configuration", c["name"], rel, sha256(data), envelope="battle-engine-configurations",
                          offset=c["offset"], length=c["length"], raw_sha=c["sha256"], sha_scope="the record's bytes",
                          parser="tools/game_tables_decode.py:parse_battle_engine_configurations")
        rec["provenance"]["loader"] = gtd.L_BE_RELOAD + "; " + gtd.L_BE_INIT + "; " + gtd.L_BE_LOAD + "; " + gtd.L_BE_MANAGER
        shown = gtd.find_configuration(parsed["records"], c["name"])
        values = {k: float_field(c["effectiveValues"][k]) for k in gtd.BE_VALUES}
        rec["configuration"] = {
            "index": c["index"], "listPosition": c["listPosition"], "version": c["version"], "values": values,
            "walkerWeapons": c["walkerWeapons"], "jetWeapons": c["jetWeapons"], "primaryWeapon": c["primaryWeapon"],
            "augWeapon": c["augWeapon"], "explosion": c["explosion"], "cockpit": c["cockpit"],
            "stores": [{"heat": st["heat"], "value": float_field(st["value"])} for st in c["effectiveStores"]],
            "languageName": c["languageName"], "defaulted": c["defaulted"],
            "foundByName": shown is c, "fallback": c["listPosition"] == 0,
            "rule": "each record joins the front of the list: its name finds the last record of that name, and a world "
                    "header's name that matches nothing gets the front (the last record)"}
        if c["defaulted"]:
            # Stored None means absent or non-finite; effective None means a non-finite float.
            rec["configuration"]["storedValues"] = {k: float_field(c[k]) for k in gtd.BE_VALUES}
            rec["configuration"]["storedStores"] = (None if c["stores"] is None else
                [{"heat": st["heat"], "value": float_field(st["value"])} for st in c["stores"]])

        def definition(rtype: str, kind: str, name: str, rule: str, source: str, **extra) -> dict:
            d = defs_by_kind_name.get((kind, name))
            ok = d is not None
            stats[f"configuration{kind.title()}s{'Resolved' if ok else 'Unresolved'}"] += 1
            return relation(rtype, d["id"] if ok else None, "resolved" if ok else "unresolved",
                            [evidence("loader-code", source, rule + (" (strcmp; the first definition of the name)"
                                                                      if ok else "; no " + kind + " has that name"))],
                            targetName=name, **extra)

        for role, names in (("walker", c["walkerWeapons"]), ("jet", c["jetWeapons"]),
                            ("primary", [c["primaryWeapon"]] if c["primaryWeapon"] else []),
                            ("aug", [c["augWeapon"]] if c["augWeapon"] else [])):
            for order, name in enumerate(names):
                rec["relationships"].append(definition(
                    "uses-weapon", "weapon", name, "UPhysicsManager::SpawnWeapon gives the battle engine the weapon "
                    "of that name", gtd.L_BE_WEAPONS, role=role, order=order))
        rec["relationships"].append(definition("uses-explosion", "explosion", c["explosion"], "the battle engine's "
                                               "death spawns the explosion of that name", gtd.L_BE_EXPLOSION))
        target = loose.get("data/resources/meshes/" + meshcensus._loose_mesh_key(c["cockpit"]))
        stats["configurationCockpits" + ("Resolved" if target else "Unresolved")] += 1
        rec["relationships"].append(relation(
            "uses-mesh", target["id"] if target else None, "resolved" if target else "unresolved", [evidence(
                "loader-code", gtd.L_BE_COCKPIT, "the cockpit is a CRTMesh whose name CMesh::GetMesh looks up (a loose "
                "mesh m_<name>.aya)")], targetName=c["cockpit"], role="cockpit"))
        text_id = gtd.BE_DESCRIPTION_TEXT.get(c["languageName"])
        if text_id is None:
            rec["relationships"].append(relation("uses-text", None, "unresolved", [evidence(
                "loader-code", gtd.L_BE_DESCRIPTION, f"the description switch has no case {c['languageName']}, so the "
                "configuration page shows its fixed text for an unknown configuration")], role="description"))
        else:
            ok = text_id in text_ids
            rec["relationships"].append(relation(
                "uses-text", TEXT_TABLE_ID if ok else None, "resolved" if ok else "unresolved", [evidence(
                    "loader-code", gtd.L_BE_DESCRIPTION, f"case {c['languageName']} shows text id {text_id:#010x}; "
                    "english.dat " + ("has" if ok else "has no") + " entry with that id")],
                textId=text_id, textSymbol=symbol_of.get(text_id), role="description"))
        records.append(rec)
    stats["configurations"] += len(records)
    return records, {"status": "decoded", "container": rel, "records": parsed["records"]}


def link_level_configurations(levels: list[dict], worlds: dict, configs: dict | None, stats: collections.Counter
                              ) -> None:
    """Each level's configuration names, from worldheaders.dat (the configuration page, by name) and from its world
    body's header (in game, by the index chosen on that page, with the fallback), joined to the records."""
    if not configs or configs["status"] != "decoded":
        return
    records = configs["records"]
    rid = lambda c: f"configuration:{configs['container'].casefold()}#{c['index']}"
    for lvl in levels:
        n = lvl["level"]["number"]
        listed = lvl["level"].get("worldHeaderConfigurations")
        page = listed or []
        rl = (worlds or {}).get(n, {}).get("RLWD", {})
        header = rl.get("header", {}).get("battleEngineConfigurations") if "error" not in rl else None
        for slot, name in enumerate(page):
            found = gtd.find_configuration(records, name)
            stats["levelPageConfigurations" + ("Resolved" if found else "Unresolved")] += 1
            lvl["relationships"].append(relation(
                "offers-configuration", rid(found) if found else None, "resolved" if found else "unresolved",
                [evidence("loader-code", L_FE_CONFIG, "the configuration page lists the name and looks it up by "
                          "strcmp from the front of the list (no fallback)")], targetName=name, role="page", slot=slot))
        for slot, name in enumerate(header or []):
            found, matched = gtd.world_configuration(records, name)
            stats["levelWorldConfigurations" + ("Resolved" if matched else "Fallback")] += 1
            lvl["relationships"].append(relation(
                "offers-configuration", rid(found) if matched else None, "resolved" if matched else "unresolved",
                [evidence("loader-code", gtd.L_BE_WORLD, "in game the page's chosen slot indexes the world header's "
                          "names; " + ("the name finds this record" if matched else
                                       "the name matches nothing, so GetConfiguration(0) gives the last record"))],
                targetName=name, role="world-header", slot=slot,
                fallback=None if matched or found is None else rid(found)))
        if header is not None and listed is not None:
            lvl["level"]["configurationListsAgree"] = list(header) == list(page)
            stats["levelConfigurationListsAgree" if list(header) == list(page) else
                  "levelConfigurationListsDiffer"] += 1


def sample_index(audio: list[dict]) -> dict[bytes, list[dict]]:
    """Sample records in standard language banks, indexed by GetSample's stricmp key."""
    out: dict[bytes, list[dict]] = collections.defaultdict(list)
    for a in audio:
        if a["audio"].get("status") == "parsed" and a["audio"].get("role") == "sound-effect" and a["audio"].get("languageLane") is not None:
            out[gtd.stricmp_key(a["name"])].append(a)
    return out


def sample_relation(name: str, samples: dict, ev: list[dict], **extra) -> dict:
    found = sorted(samples.get(gtd.stricmp_key(name), []), key=lambda a: a["id"])
    counts = collections.Counter(a["source"]["container"].casefold() for a in found)
    if any(count > 1 for count in counts.values()):
        ev = [*ev, evidence(
            "loader-code", "SoundManager.cpp::CSoundManager::CreateSample (0x004e0890); " + gtd.L_SAMPLE,
            "for an initial load, the last successful same-name creation is found first; actual creation, "
            "failures and reload behavior are not observed, so these records are candidates")]
        return relation("plays-sample", None, "incomplete", ev, targetName=name,
                        candidates=[a["id"] for a in found], **extra)
    return find_relation("plays-sample", found, ev, targetName=name, **extra)


def catalog_sound_effects(game: Path, files: list[dict], samples: dict, stats: collections.Counter
                          ) -> tuple[list[dict], dict | None]:
    """The sound effects as CEffect::LoadSFXFile reads data\\sounds\\sounds.sfx, each joined to its bank samples."""
    del files
    path = find_install_file(game, "data/sounds/sounds.sfx")
    if path is None:
        return [], None
    rel = path.relative_to(Path(os.path.abspath(game))).as_posix()
    data = read_install_file(path)
    try:
        parsed = gtd.parse_sfx(data)
    except gtd.DecodeError as error:
        stats["soundEffectFileUndecoded"] += 1
        return [], {"status": "undecoded", "reason": str(error), "container": rel}
    rid = lambda e: f"sound-effect:{rel.casefold()}#{e['index']}"
    records = []
    for e in parsed["effects"]:
        rec = base_record(rid(e), "sound-effect", e["name"], rel, sha256(data), envelope="sfx-text-lines",
                          offset=e["offset"], length=e["length"], raw_sha=e["sha256"],
                          sha_scope="the effect's lines (name to comment line)",
                          parser="tools/game_tables_decode.py:parse_sfx")
        rec["provenance"]["loader"] = gtd.L_SFX_INIT + "; " + gtd.L_SFX_LOAD + "; " + gtd.L_SFX_LINE
        rec["soundEffect"] = {k: e[k] for k in ("index", "line", "sample", "lowpassSample", "volume", "falloff",
                                                 "pitchVariance", "looping", "languageDependent", "variant",
                                                 "variants")}
        rec["soundEffect"]["chainHead"] = rid(parsed["effects"][e["head"]])
        rec["soundEffect"]["rule"] = ("the list keeps the first effect of each name (stricmp); a later one joins that "
                                      "effect's chain, and PlayEffect plays one effect of the chain at random")
        ev = [evidence("loader-code", gtd.L_SFX_PLAY + " -> " + gtd.L_SAMPLE, "the effect's sample is looked up "
                       "(stricmp) among the samples of the language's XAP bank (" + L_SAMPLE_BANK + "); "
                       "actual loading is not observed")]
        sample = sample_relation(e["sample"], samples, ev, role="sample")
        rec["relationships"].append(sample)
        stats["soundEffectSamples" + ("Incomplete" if sample["status"] == "incomplete" else
                                      "Unresolved" if sample["status"] == "unresolved" else "Resolved")] += 1
        if e["lowpassSample"]:
            rec["relationships"].append(sample_relation(e["lowpassSample"], samples, [evidence(
                "loader-code", gtd.L_SFX_PRECACHE + " -> " + gtd.L_SAMPLE, "the low-pass sample is looked up the same "
                "way")], role="lowpass"))
        if e["variant"]:
            rec["relationships"].append(relation("variant-of", rid(parsed["effects"][e["head"]]), "resolved", [evidence(
                "loader-code", gtd.L_SFX_LOAD + "; " + gtd.L_SFX_PLAY, "an effect whose name equals one already on "
                "the list joins that effect's chain; the chain plays one of its effects at random")],
                variant=e["variant"]))
        records.append(rec)
    stats["soundEffects"] += len(records)
    return records, {"status": "decoded", "container": rel, "version": parsed["version"], "names": parsed["names"],
                     "chained": parsed["chained"], "trailingBytes": parsed["trailingBytes"]}


def link_script_samples(scripts: list[dict], samples: dict, stats: collections.Counter) -> None:
    """A script's literal PlaySample argument names a bank sample, not a sounds.sfx effect (PlayNamedSample)."""
    for sc in scripts:
        for name in sc["scriptCode"].get("samples", []):
            if not isinstance(name, str):
                continue
            row = sample_relation(name, samples, [evidence("loader-code", L_SCRIPT_SAMPLE + " -> " + gtd.L_SAMPLE,
                                                           "the argument is looked up (stricmp) among the samples of "
                                                           "the language's XAP bank; actual loading is not observed")],
                                  role="script")
            stats["scriptSamples" + ("Incomplete" if row["status"] == "incomplete" else
                                     "Unresolved" if row["status"] == "unresolved" else "Resolved")] += 1
            sc["relationships"].append(row)


def link_code_effects(refs: dict, effects: list[dict], stats: collections.Counter) -> list[str]:
    """Literal effect names game code asks CEffect::GetEffectByName for (with --decomp)."""
    heads: dict[bytes, dict] = {}
    for e in effects:
        if e["soundEffect"]["variant"] == 0:
            heads.setdefault(gtd.stricmp_key(e["name"]), e)
    unresolved = []
    for ref in refs.get("effects", []):
        stats["codeEffectSites"] += 1
        target = heads.get(gtd.effect_lookup_key(ref["name"]))
        if target is None:
            stats["codeEffectSitesUnresolved"] += 1
            unresolved.append(ref["name"])
            continue
        target["relationships"].append(relation("named-by-code", None, "code-site", [evidence(
            "loader-code", ref["site"], f"{ref['call']}(\"{ref['name']}\") finds this effect ("
            + gtd.L_SFX_FIND + ")")]))
    return sorted(set(unresolved))


# -------------------------------------------------------------------------------------------------------- pipeline
def relationship_ids(r: dict) -> list[str]:
    """Every record id a relationship names: its target, targets, candidates, shadowed records, setting scripts and a
    configuration fallback."""
    out = [r["target"]] if r.get("target") else []
    if r.get("fallback"):
        out.append(r["fallback"])
    for key in ("targets", "candidates", "shadowed"):
        out += list(r.get(key) or [])
    out += [s["script"] for s in r.get("setBy") or []]
    return out


def dangling_targets(assets: list[dict]) -> list[str]:
    """Relationship targets that name no catalogued asset (every target must be an asset id or null), and registry
    entries that name no record."""
    ids = {a["id"] for a in assets}
    named = [t for a in assets for r in a["relationships"] for t in relationship_ids(r)]
    named += [e["thing"] for a in assets if a.get("type") == "level"
              for e in a.get("level", {}).get("namedThings", {}).get("entries", [])]
    named += [n["script"] for a in assets if a.get("type") == "level"
              for n in a.get("level", {}).get("namedThings", {}).get("runtimeNames", [])]
    return sorted({t for t in named if t not in ids})


def build_catalog(game: Path, decomp: Path | None = None) -> dict:
    files = walk_install(game)
    survey = build_survey(files)
    textures, texture_index = catalog_textures(game, files)
    images = catalog_images(game, files)
    meshes, animations = [], []
    loose: dict[str, dict] = {}
    for row in files:
        if row["family"] != "cmsh-mesh":
            continue
        rel = row["path"]
        source = read_install_file(game / rel)
        try:
            stream = aai.inflate_aya_bytes(source)
        except aai.ArchiveObservationError as error:
            raise CatalogInputError(f"loose mesh {rel}: {error.category}") from error
        rec, anims, _uv = catalog_mesh(stream, asset_id="mesh:" + rel.casefold(),
                                       name=PurePosixPath(rel).name[2:-4], container=rel, container_sha=sha256(source),
                                       envelope="aya-zlib-members(cmsh)", offset=0, chunk_path=[])
        meshes.append(rec)
        animations.extend(anims)
        loose[rel.casefold()] = rec
    collect = {"imposters": [], "platform": [], "goodies": [], "wres": {}, "payloads": [], "meshIds": {}}
    archives, descriptors, embedded, archive_stats = catalog_archives(game, texture_index, loose, collect)
    for rel, stream, where in embedded:
        rec, anims, _uv = catalog_mesh(stream, asset_id=f"mesh:embedded:{rel.casefold()}#{where['chunk']}", name="",
                                       container=rel, container_sha=where["archiveSha"],
                                       envelope="lvlr-chunk(MESH/PMSH/PMS2)", offset=where["offset"],
                                       chunk_path=[where["chunk"]])
        rec["mesh"]["embedded"] = True
        meshes.append(rec)
        animations.extend(anims)
    link_mesh_textures(meshes, descriptors, archives)
    apply_tiling(meshes, descriptors, textures)
    dindex = DescriptorIndex(descriptors)
    descriptors_by_id = {d["id"]: d for d in descriptors}
    imposters = link_imposters(collect, descriptors_by_id)
    audio = catalog_audio(game, files)
    video = catalog_video(game, files)
    text = read_text_tables(game, files)
    link_voice(text, {a["source"]["container"].casefold(): a for a in audio if a["source"]["envelope"] == "ogg"},
               archive_stats)
    goodies = catalog_goodies(collect, game, loose, dindex, {v["id"]: v["id"] for v in video}, text)
    script_ids = {"script:" + r["path"].casefold() for r in files if r["family"] == "mission-script-msl"}
    world = catalog_world(collect, game, loose, archives, script_ids, text, archive_stats)
    definitions, placements = world["definitions"], world["placements"]
    effects = catalog_particles(game, files, dindex, loose, archive_stats)
    mainset_effects, frontend_effects = effect_index_by_set(effects)
    link_mesh_effects(meshes, mainset_effects, archive_stats)
    configurations, config_meta = catalog_configurations(game, files, world["defByKindName"], loose, text,
                                                         archive_stats)
    samples = sample_index(audio)
    sound_effects, sfx_meta = catalog_sound_effects(game, files, samples, archive_stats)
    link_physics_definitions(world, loose, dindex, mainset_effects, sound_effects, text, archive_stats)
    link_script_references(world["scripts"], mainset_effects, world["defByKindFold"], goodies, archive_stats)
    link_script_samples(world["scripts"], samples, archive_stats)
    refs = code_references(decomp)
    unresolved_code = link_code_references(refs, dindex, descriptors_by_id, loose, archive_stats, images=images)
    unresolved_effects = link_code_effects(refs, sound_effects, archive_stats)
    unresolved_particles = link_code_particles(refs, mainset_effects, frontend_effects, archive_stats)
    unresolved_videos = link_code_videos(refs, video, archive_stats)
    link_unloaded_mesh_names(textures, meshes)
    inventory = catalog_text_inventory(game, files, text)
    link_compiled_scripts(inventory, world["scripts"])
    payloads = catalog_payloads(collect, world["registries"])
    levels = catalog_levels(archives, placements, video, game, files, world["worlds"], collect["payloads"],
                            world["registries"])
    level_ids = {lvl["id"] for lvl in levels}
    for rec in (*video, *goodies):
        for rel in rec["relationships"]:
            if rel["type"] in ("briefing-for-level", "opens-level") and rel["target"] and rel["target"] not in level_ids:
                rel["targetName"] = rel["target"]
                rel["target"] = None
                rel["status"] = "unresolved"
    link_level_configurations(levels, world["worlds"], config_meta, archive_stats)
    terrain = {lvl["level"]["number"]: d for lvl in levels for d in [next(
        (p["decoded"] for p in collect["payloads"] if p["tag"] == "ERES" and p["decoded"]["status"] == "decoded"
         and lvl["level"]["resourceArchive"] == "archive:" + p["archive"].casefold()), None)] if d}
    rule_names = link_rule_textures(levels, terrain, dindex, descriptors_by_id, archive_stats)
    assets = (levels + archives + payloads + descriptors + textures + images + meshes + animations + definitions
              + placements + world["markers"] + world["paths"] + world["scripts"] + goodies + effects + audio + video
              + inventory + configurations + sound_effects + imposters)
    compute_usage(assets)
    dangling = dangling_targets(assets)
    if dangling:
        raise CatalogInputError(f"relationships target absent ids: {dangling[:5]}")
    ids = collections.Counter(a["id"] for a in assets)
    duplicates = [i for i, n in ids.items() if n > 1]
    if duplicates:
        raise CatalogInputError(f"duplicate asset ids: {duplicates[:5]}")
    return {"files": files, "survey": survey, "assets": assets, "archiveStats": dict(archive_stats),
            "tables": {"configurations": None if config_meta is None else
                       {k: v for k, v in config_meta.items() if k != "records"},
                       "soundEffects": sfx_meta},
            "codeReferences": {"source": refs["source"], "textureSites": len(refs["textures"]),
                               "meshSites": len(refs["meshes"]), "effectSites": len(refs["effects"]),
                               "particleSites": len(refs["particles"]), "videoSites": len(refs["videos"]),
                               "unresolvedEffectNames": unresolved_effects,
                               "unresolvedParticleNames": unresolved_particles,
                               "unresolvedVideoNames": unresolved_videos,
                               "unresolvedTextureNames": sorted({r["name"] for r in unresolved_code}),
                               "ruleBuiltTextureNames": len(rule_names),
                               "ruleBuiltTextureNamesUnresolved": sorted({(r["level"] or "all") + " " + r["name"]
                                                                          for r in rule_names if not r["resolved"]})}}


def asset_report_status(asset: dict) -> str:
    """Report an explicit parser status; a record alone does not establish parsing."""
    details = (asset.get("texture") or asset.get("textureDescriptor") or asset.get("image") or asset.get("mesh") or
               asset.get("audio") or asset.get("video") or asset.get("animation") or asset.get("imposter") or
               asset.get("definition") or asset.get("effect") or {})
    status = details.get("status") if isinstance(details, dict) else None
    return status if isinstance(status, str) and status else "not-recorded"


def build_source_file_coverage(files: list[dict] | None, assets: list[dict]) -> dict:
    """Count represented source files without treating a record as a full decode.

    Only an explicit resolved relationship with one target ID counts as a reference.
    The result contains no file names or per-record information.
    """
    if files is None:
        return {"status": "not-recorded"}

    known_families = {family for family, *_ in FAMILIES} | {"unclassified"}
    paths: dict[str, list[dict]] = collections.defaultdict(list)
    excluded_nonregular = excluded_invalid = 0
    for row in files:
        if not isinstance(row, dict):
            excluded_invalid += 1
            continue
        path, size = row.get("path"), row.get("size")
        if size is None:
            excluded_nonregular += 1
        elif not isinstance(path, str) or not path or type(size) is not int or size < 0:
            excluded_invalid += 1
        else:
            paths[path.replace("\\", "/")].append(row)

    duplicate_paths = sum(len(rows) for rows in paths.values() if len(rows) != 1)
    unique = {path: rows[0] for path, rows in paths.items() if len(rows) == 1}
    folded: dict[str, list[str]] = collections.defaultdict(list)
    for path in paths:
        folded[path.casefold()].append(path)

    represented: set[str] = set()
    origins_by_id: dict[str, set[str]] = collections.defaultdict(set)
    seen_ids: collections.Counter = collections.Counter()
    unmatched = ambiguous = 0
    for asset in assets:
        if not isinstance(asset, dict):
            unmatched += 1
            continue
        asset_id = asset.get("id")
        if isinstance(asset_id, str):
            seen_ids[asset_id] += 1
        source = asset.get("source")
        container = source.get("container") if isinstance(source, dict) else None
        if not isinstance(container, str) or not container:
            unmatched += 1
            continue
        path = container.replace("\\", "/")
        if path in paths and path not in unique:
            ambiguous += 1
            continue
        if path not in unique:
            candidates = folded.get(path.casefold(), [])
            if len(candidates) > 1 or (candidates and candidates[0] not in unique):
                ambiguous += 1
                continue
            if not candidates:
                unmatched += 1
                continue
            path = candidates[0]
        represented.add(path)
        if isinstance(asset_id, str):
            origins_by_id[asset_id].add(path)

    referenced: set[str] = set()
    for asset in assets:
        relationships = asset.get("relationships") if isinstance(asset, dict) else None
        for rel in relationships if isinstance(relationships, list) else ():
            if not isinstance(rel, dict):
                continue
            target = rel.get("target")
            if rel.get("status") == "resolved" and isinstance(target, str) and seen_ids[target] == 1:
                referenced.update(origins_by_id.get(target, ()))

    families: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
    for path, row in unique.items():
        family = row.get("family")
        family = family if isinstance(family, str) and family in known_families else "unclassified"
        counts = families[family]
        counts["files"] += 1
        counts["bytes"] += row["size"]
        if path in represented:
            counts["filesWithRecords"] += 1
            counts["bytesInFilesWithRecords"] += row["size"]
        if path in referenced:
            counts["filesWithResolvedIncomingRelationship"] += 1
            counts["bytesInFilesWithResolvedIncomingRelationship"] += row["size"]
    keys = ("files", "bytes", "filesWithRecords", "bytesInFilesWithRecords",
            "filesWithResolvedIncomingRelationship", "bytesInFilesWithResolvedIncomingRelationship")
    by_family = [{"family": family, **{key: counts[key] for key in keys}}
                 for family, counts in sorted(families.items())]
    return {
        "status": "counted",
        "scope": "regular source files in the selected input tree; bytes are stored file sizes",
        "limits": "a record or resolved relationship does not prove a full decode or runtime use",
        "eligibleFiles": len(unique),
        "excludedNonRegularEntries": excluded_nonregular,
        "excludedInvalidEntries": excluded_invalid,
        "excludedDuplicatePathEntries": duplicate_paths,
        "unmatchedRecordSources": unmatched,
        "ambiguousRecordSources": ambiguous,
        "families": by_family,
    }


def build_coverage(catalog: dict) -> dict:
    survey, assets = catalog["survey"], catalog["assets"]
    by_type = collections.Counter(a["type"] for a in assets)
    by_type_status = collections.defaultdict(collections.Counter)
    for a in assets:
        by_type_status[a["type"]][asset_report_status(a)] += 1
    rel_status = collections.defaultdict(collections.Counter)
    for a in assets:
        for r in a["relationships"]:
            rel_status[r["type"]][r["status"]] += 1
    families = {f["family"]: f for f in survey["families"]}
    file_coverage = []
    for fam in survey["families"]:
        file_coverage.append({"family": fam["family"], "files": fam["files"], "status": fam["status"]})
    textures = [a for a in assets if a["type"] == "texture"]
    return {
        "schema": COVERAGE_SCHEMA, GENERATED_MARKER: True,
        "installFiles": survey["files"], "installBytes": survey["bytes"],
        "sourceFileCoverage": build_source_file_coverage(catalog.get("files"), assets),
        "filesInCataloguedFamilies": sum(f["files"] for f in survey["families"] if f["status"] == "catalogued"),
        "filesInParsedElsewhereFamilies": sum(f["files"] for f in survey["families"] if f["status"] == "parsed-elsewhere"),
        "filesInInventoriedFamilies": sum(f["files"] for f in survey["families"] if f["status"] == "inventoried"),
        "filesInUnparsedFamilies": sum(f["files"] for f in survey["families"] if f["status"] == "unparsed"),
        "filesNotContent": sum(f["files"] for f in survey["families"] if f["status"] == "not-content"),
        "unclassified": survey["unclassified"],
        "assetsByType": dict(sorted(by_type.items())),
        "assetStatusByType": {k: dict(sorted(v.items())) for k, v in sorted(by_type_status.items())},
        "relationshipStatus": {k: dict(sorted(v.items())) for k, v in sorted(rel_status.items())},
        "archiveStats": catalog["archiveStats"],
        "textureFilesReferencedByADescriptor": sum(1 for t in textures if t.get("loadedByDescriptors")),
        "textureFilesUsedByAMesh": sum(1 for t in textures if t.get("referencedBy")),
        "textureFilesWithAnEstablishedUse": sum(1 for t in textures if t["usage"]["meshes"] or t["usage"]["effects"]
                                                or t["usage"]["goodies"] or t["usage"]["codeSites"]
                                                or {"font", "imposter atlas", "weapon-icon"} & set(t["usage"]["roles"])),
        "textureFilesNotLoaded": sorted(t["source"]["container"] for t in textures if not t.get("loadedByDescriptors")),
        "codeReferences": catalog["codeReferences"],
        "placementsByLevel": dict(sorted(collections.Counter(
            f"{a['placement']['level']:03d}" for a in assets if a["type"] == "placement").items())),
        "textureTiling": dict(collections.Counter(t["upscale"]["tiling"]["status"] for t in textures)),
        "meshTextureNameStatus": dict(sorted(collections.Counter(
            slot["nameStatus"] for a in assets if a["type"] == "mesh" for slot in a["mesh"]["textures"]).items())),
        "families": file_coverage,
        "unparsedFamilies": [f["family"] for f in survey["families"] if f["status"] in ("unparsed", "inventoried")],
        "tables": catalog["tables"],
        "namedThings": {
            "entries": sum(len(a["level"].get("namedThings", {}).get("entries", [])) for a in assets
                           if a["type"] == "level"),
            "recordsByFoundByName": dict(sorted(collections.Counter(
                (a.get("placement") or a.get("marker"))["namedThing"]["foundByName"] for a in assets
                if a["type"] in ("placement", "marker") and "namedThing" in (a.get("placement") or a.get("marker"))
            ).items()))},
        "markersByKind": dict(sorted(collections.Counter(a["marker"]["kind"] for a in assets
                                                         if a["type"] == "marker").items())),
        "placementsByKind": dict(sorted(collections.Counter(a["placement"]["kind"] for a in assets
                                                            if a["type"] == "placement").items())),
        "levelPayloadDecode": dict(sorted(collections.Counter(
            f"{a['payload']['tag']}:{a['payload']['structure']}" for a in assets if a["type"] == "level-payload").items())),
        "notYetCatalogued": [
            "VSDS, PMIB and DMKR are decoded to summaries and hashes (shader declarations, constants and assembly "
            "text; patch strip words; damage mip bytes), not exported",
            "the mixer-map slot entries, heightfield samples and static-shadow cells are summarised (counts, ranges, "
            "hashes), not itemised per cell",
            "script arguments that are not literal pushes (computed values, variables) stay unresolved and are counted "
            "per role; names-thing joins use WORLD.mNamedThings as it stands right after loading: which base-world "
            "things a career keeps is the career's, and names given at run time (SetName), things spawned in play and "
            "things that leave the list (Shutdown) are listed or noted, not followed",
            "screenshot and texture-dump paths (written, not read)",
            "the .msl source text itself is not parsed (its compiled form is the evidence); mission text .txt",
            "CIMP runtime pointers (mNext, mMesh, mFrames) and mUnknown28 remain uninterpreted spans on imposter records",
        ],
        "notes": {"loaderCitations": families["cmsh-mesh"]["loader"]},
    }


def install_fingerprint(game: Path, files: list[dict]) -> str:
    lines = []
    for row in files:
        if row["size"] is None:
            continue
        lines.append(f"{row['path']}\t{row['size']}")
    return sha256("\n".join(lines).encode("utf-8"))


def git_head() -> str | None:
    try:
        return subprocess.run(["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def output_is_ignored_local_data(out: Path) -> bool:
    if ".." in Path(out).parts:
        return False
    allowed = Path(os.path.abspath(ROOT / "local-data"))
    candidate = Path(os.path.abspath(out))
    try:
        if os.path.commonpath((candidate, allowed)) != str(allowed):
            return False
    except ValueError:
        return False
    probe = candidate / "probe.json"
    result = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", str(probe)], capture_output=True)
    return result.returncode == 0


def write_outputs(out: Path, game: Path, catalog: dict, coverage: dict, *, decomp: Path | None = None) -> list[Path]:
    manifest = {"schema": MANIFEST_SCHEMA, GENERATED_MARKER: True, "schemaVersion": SCHEMA_VERSION,
                "generatedAt": datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "tool": TOOL, "toolCommit": git_head(), "assetSchema": "tools/content_catalog.schema.json",
                "install": {"files": len(catalog["files"]), "pathSizeFingerprint": install_fingerprint(game, catalog["files"])},
                "assetCount": len(catalog["assets"]),
                "boundary": "retail-derived metadata including names, sizes, hashes and numeric summaries; "
                            "no retail payload bytes; never commit"}
    outputs = {"manifest.json": json.dumps(manifest, indent=2, sort_keys=True, allow_nan=False) + "\n",
               "survey.json": json.dumps(catalog["survey"], indent=2, sort_keys=True, allow_nan=False) + "\n",
               "coverage.json": json.dumps(coverage, indent=2, sort_keys=True, allow_nan=False) + "\n",
               "assets.jsonl": "".join(json.dumps({**a, GENERATED_MARKER: True}, sort_keys=True, allow_nan=False) + "\n"
                                       for a in catalog["assets"])}
    written = []
    protected = [game] + ([decomp] if decomp is not None else [])
    with SecuredOutputRoot(out, protected_sources=protected) as secured:
        for name, text in outputs.items():
            with secured.atomic_text_writer(out / name) as writer:
                writer.write(text)
            written.append(out / name)
    return written


# ------------------------------------------------------------------------------------------------------- self-test
def run_self_test() -> int:
    failures = []

    def check(condition: bool, label: str) -> None:
        if not condition:
            failures.append(label)

    # LoadFrame's path rule: flattening, shelf/prefix choice and the 61 + ".aya" cut.
    check(expected_texture_file("meshtex\\arachtex.tga", 0, 1, True)
          == "data/resources/dxtntextures/meshtex%arachtex.tga(0)A1R5G5B5.aya", "dxtn path")
    check(expected_texture_file("font.tga", 2, 4, False)
          == "data/resources/textures/mustbe_font.tga(2)A8R8G8B8.aya", "mustbe path")
    long_name = "goodies\\ca_cutscene_locations\\ca_cl_f_command_room_interior.tga"
    cut = PurePosixPath(expected_texture_file(long_name, 0, 4, True)).name
    check(cut == "goodies%ca_cutscene_locations%ca_cl_f_command_room_interior.t.aya" and len(cut) == 65, "path cut")
    check(expected_texture_file("x", 0, 99, True).endswith("(0)nk.aya"), "unknown format string")
    # CMesh::FindTexture's requested format from the name after "meshtex\\".
    check(mesh_texture_format("meshtex\\A8trust5.tga") == 4 and mesh_texture_format("meshtex\\a4x.tga") == 2
          and mesh_texture_format("meshtex\\grass.tga") == 1, "mesh texture format prefix")
    # Survey classification.
    check(classify("data/resources/100_res_PC.aya") == "lvlr-resource-archive", "classify archive")
    check(classify("data/resources/dxtntextures/a(0)DXT1.aya") == "dds-texture-dxtn", "classify dxtn")
    check(classify("data/sounds/english/MessageBox/x.ogg") == "ogg-voice", "classify voice")
    check(classify("data/Music/track.ogg") == "ogg-music", "classify music")
    check(classify("data/video/briefings/PC_100.vid") == "bink-video", "classify video")
    check(classify("BEA.exe") == "executable-code", "classify exe")
    check(classify("data/unknown.bin") == "unclassified", "classify unknown")
    # A synthetic TEXT payload exercises the field offsets (project-authored bytes, not retail data).
    obj = bytearray(0x158)
    obj[0x08:0x08 + 9] = b"hud\\a.tga"
    struct.pack_into("<i", obj, 0x08 + 0xA0, 1)      # mFormat
    struct.pack_into("<i", obj, 0x08 + 0xA4, 64)     # mWidth
    struct.pack_into("<h", obj, 0x08 + 0xA8, 32)     # mHeight
    struct.pack_into("<i", obj, 0x138, 1)            # mNumFrames
    struct.pack_into("<i", obj, 0x144, 1)            # mTexFormat
    struct.pack_into("<i", obj, 0x148, -1)           # mLevels
    obj[0x154] = 1                                    # mCompressible
    ctex = b"CTEX" + struct.pack("<I", len(obj)) + bytes(obj)
    tfrm = b"TFRM" + struct.pack("<I", 4) + struct.pack("<I", 7)
    body = ctex + tfrm
    payload = b"DXTX" + struct.pack("<I", len(body)) + body
    fields = parse_text_record(payload)
    check(fields["name"] == "hud\\a.tga" and fields["width"] == 64 and fields["height"] == 32, "text geometry")
    check(fields["texFormat"] == 1 and fields["requestedFormat"] == 1 and fields["levels"] == -1
          and fields["compressible"] == 1 and fields["mipLevelsPerFrame"] == [7], "text fields")
    # Structurally valid Ogg/Vorbis (CRC-32 + all three headers) and Bink 1 (index + frames) synthetic bytes.
    def _ogg_page(flags: int, granule: int, seq: int, packets: list[bytes]) -> bytes:
        lacing, body = bytearray(), bytearray()
        for pkt in packets:
            rem = len(pkt)
            while rem >= 255:
                lacing.append(255)
                rem -= 255
            lacing.append(rem)
            body += pkt
        raw = b"OggS" + bytes([0, flags]) + struct.pack("<qIII", granule, 1, seq, 0) + bytes([len(lacing)]) + bytes(lacing) + bytes(body)
        return raw[:22] + struct.pack("<I", media_readers.ogg_crc(raw)) + raw[26:]

    bits_val, bits_cnt = 0, 0
    for val, width in (
        (1, 8),                                                   # 2 codebooks
        (0x564342, 24), (1, 16), (2, 24), (0, 1), (0, 1), (0, 5), (0, 5), (0, 4),  # book 0 (scalar)
        (0x564342, 24), (2, 16), (4, 24), (0, 1), (0, 1), (1, 5), (1, 5), (1, 5), (1, 5),
        (1, 4), (0, 32), (0, 32), (3, 4), (0, 1), (0, 8),         # book 1 (vq lookup type 1)
        (0, 6), (0, 16),                                          # 1 time domain (type 0)
        (0, 6), (1, 16), (1, 5), (0, 4), (0, 3), (0, 2), (1, 8), (1, 2), (6, 4), (32, 6),  # 1 floor 1
        (0, 6), (1, 16), (0, 24), (128, 24), (15, 24), (0, 6), (0, 8), (1, 3), (0, 1), (1, 8),  # 1 residue
        (0, 6), (0, 16), (0, 1), (1, 1), (0, 8), (0, 1), (1, 1), (0, 2), (0, 8), (0, 8), (0, 8),  # 1 stereo mapping
        (0, 6), (0, 1), (0, 16), (0, 16), (0, 8),                 # 1 mode
        (1, 1),                                                   # framing bit
    ):
        bits_val |= val << bits_cnt
        bits_cnt += width
    ident = b"\x01vorbis" + struct.pack("<IBIiiiBB", 0, 2, 44100, 0, 128000, 0, 0xB8, 1)
    comment = b"\x03vorbis" + struct.pack("<II", 0, 0) + b"\x01"
    setup = b"\x05vorbis" + bits_val.to_bytes((bits_cnt + 7) // 8, "little")
    ogg = ogg_metadata(_ogg_page(2, 0, 0, [ident]) + _ogg_page(0, 0, 1, [comment, setup]) + _ogg_page(4, 88200, 2, [b"\x01\x02\x03"]))
    check(ogg["channels"] == 2 and ogg["sampleRate"] == 44100 and ogg["nominalBitrate"] == 128000 and ogg["seconds"] == 2.0, "ogg header")
    frame_body = struct.pack("<I", 4) + b"\x10" * 4 + b"\x20" * 8
    table_end = 44 + 12 + 4 * 51
    offsets = [table_end + k * len(frame_body) for k in range(51)]
    offsets[0] |= 1
    total_size = table_end + 50 * len(frame_body)
    bik = (b"BIKi" + struct.pack("<10I", total_size - 8, 50, len(frame_body), 50, 640, 480, 25, 1, 0, 1)
           + bytes(12) + struct.pack("<51I", *offsets) + frame_body * 50)
    meta = bink_metadata(bik)
    check(meta["frames"] == 50 and meta["width"] == 640 and meta["seconds"] == 2.0 and meta["audioTracks"] == 1,
          "bink header")
    # The generated-output boundary: only an ignored path below local-data/ is accepted.
    check(not output_is_ignored_local_data(ROOT / "tools"), "tools/ refused")
    check(not output_is_ignored_local_data(ROOT.parent), "outside checkout refused")
    if (ROOT / ".git").exists():
        check(output_is_ignored_local_data(ROOT / "local-data" / "content-catalog"), "local-data accepted")
    for label in failures:
        print(f"FAIL {label}")
    print(f"content_catalog self-test: {'failed' if failures else 'passed'} ({len(failures)} failures)")
    return 1 if failures else 0


def _nonempty_path(value: str) -> Path:
    if not value:
        raise argparse.ArgumentTypeError("a non-empty path is required")
    return Path(value)


def _absolutize_preserving_traversal(path: Path) -> Path:
    raw = Path(path)
    if ".." in raw.parts:
        return raw if raw.is_absolute() else (Path(os.getcwd()) / raw)
    return Path(os.path.abspath(raw))



_TARGET_WORLD_RE = re.compile(r"^data/worlds/world([0-9]{3})\.wrd$", re.IGNORECASE)
_TARGET_ARCHIVE_LEVEL_RE = re.compile(r"^data/resources/([0-9]{3})_res_pc\.aya$", re.IGNORECASE)
_TARGET_SHORT_NAME_RE = re.compile(r"~[0-9]")
_TARGET_FORBIDDEN_CHARS = set('\\:*?"<>|')
_TARGET_WINDOWS_DEVICES = frozenset(
    {"con", "prn", "aux", "nul", "conin$", "conout$"}
    | {f"com{i}" for i in range(10)}
    | {f"lpt{i}" for i in range(10)}
)
_MAX_TARGET_CATALOG_BYTES = 128 << 20


def _is_valid_mod_target_path(path: str) -> bool:
    if not isinstance(path, str) or not path or len(path) > 240:
        return False
    if not path.startswith("data/") or path.endswith("/"):
        return False
    if any(not 0x20 <= ord(ch) < 0x7F or ch in _TARGET_FORBIDDEN_CHARS for ch in path):
        return False
    parts = path.split("/")
    if len(parts) > 12:
        return False
    for part in parts:
        if not part or part in (".", "..") or len(part) > 128:
            return False
        if part[0] == " " or part[-1] in (" ", "."):
            return False
        if _TARGET_SHORT_NAME_RE.search(part):
            return False
        if part.split(".", 1)[0].rstrip(" ").casefold() in _TARGET_WINDOWS_DEVICES:
            return False
    return True


def _classify_target_kind(path: str, asset_types: set[str]) -> str:
    low = path.casefold()
    if _TARGET_WORLD_RE.fullmatch(low):
        return "world"
    if _TARGET_ARCHIVE_LEVEL_RE.fullmatch(low):
        return "archive"
    if low.startswith("data/resources/dxtntextures/") or low.startswith("data/resources/textures/"):
        return "texture"
    if low.startswith("data/resources/meshes/"):
        return "mesh"
    if low.startswith("data/sounds/") or low.startswith("data/music/"):
        return "audio"
    if low.startswith("data/video/"):
        return "video"
    if low.startswith("data/language/") or low.endswith((".dat", ".par", ".sfx")):
        return "table"
    if asset_types:
        return sorted(asset_types)[0]
    return "file"


def _has_traversal_or_symlink(path: Path) -> bool:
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
        if stat.S_ISLNK(info.st_mode):
            return True
    return False


def _read_regular_catalog_bytes(path: Path, max_bytes: int = _MAX_TARGET_CATALOG_BYTES) -> bytes:
    raw = Path(path)
    if ".." in raw.parts:
        raise CatalogInputError(f"refusing parent directory traversal in path: {path}")
    abs_path = Path(os.path.abspath(raw))
    parts = abs_path.parts
    if len(parts) < 2:
        raise CatalogInputError(f"{path}: must be a regular file")
    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    current_fd: int | None = None
    try:
        current_fd = os.open(parts[0], dir_flags)
        for index, component in enumerate(parts[1:]):
            is_last = index == len(parts) - 2
            child_fd = os.open(component, file_flags if is_last else dir_flags, dir_fd=current_fd)
            os.close(current_fd)
            current_fd = child_fd
        fd = current_fd
        current_fd = None
    except OSError as error:
        if current_fd is not None:
            os.close(current_fd)
        raise CatalogInputError(f"cannot open {path}: {error}") from error
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise CatalogInputError(f"{path}: must be a regular file (not a directory, FIFO or symlink)")
        if info.st_size > max_bytes:
            raise CatalogInputError(f"{path}: exceeds {max_bytes} byte limit")
        chunks: list[bytes] = []
        total = 0
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            while True:
                block = handle.read(65536)
                if not block:
                    break
                total += len(block)
                if total > max_bytes:
                    raise CatalogInputError(f"{path}: exceeds {max_bytes} byte limit")
                chunks.append(block)
        return b"".join(chunks)
    except OSError as error:
        raise CatalogInputError(f"cannot read {path}: {error}") from error
    finally:
        if fd >= 0:
            os.close(fd)


def _iter_catalog_records(catalog_path: Path):
    """Yield asset/file dicts from a content_catalog directory, .jsonl file, or .json file."""
    raw = Path(catalog_path)
    if _has_traversal_or_symlink(raw):
        if raw.exists() or raw.is_symlink() or ".." in raw.parts:
            raise CatalogInputError(f"refusing symlink or traversal in catalog path: {catalog_path}")
        raise CatalogInputError(f"catalog not found: {catalog_path}")
    target = Path(os.path.abspath(raw))
    if target.is_dir():
        try:
            jsonl = discovery.resolve_path(target, "assets.jsonl")
        except discovery.DiscoveryError as error:
            raise CatalogInputError(f"{catalog_path}: {error}") from error
        if jsonl is not None:
            target = jsonl
        else:
            try:
                candidates = sorted(discovery.matching_files(target, lambda name: name.endswith(".json")))
            except discovery.DiscoveryError as error:
                raise CatalogInputError(f"{catalog_path}: {error}") from error
            if not candidates:
                raise CatalogInputError(f"{catalog_path}: directory contains no assets.jsonl or .json catalog")
            target = candidates[0]
    if target.is_symlink() or not target.is_file():
        raise CatalogInputError(f"catalog not found: {catalog_path}")

    raw_bytes = _read_regular_catalog_bytes(target)
    try:
        decoded = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as error:
        raise CatalogInputError(f"{target}: catalog is not valid UTF-8: {error}") from error

    if target.suffix.casefold() == ".jsonl":
        for lineno, line in enumerate(decoded.splitlines(), 1):
            text = line.strip()
            if not text:
                continue
            try:
                record = json.loads(text)
            except json.JSONDecodeError as error:
                raise CatalogInputError(f"{target}:{lineno}: invalid JSON: {error}") from error
            if isinstance(record, dict):
                yield record
        return

    try:
        payload = json.loads(decoded)
    except json.JSONDecodeError as error:
        raise CatalogInputError(f"{target}: cannot read JSON catalog: {error}") from error
    if isinstance(payload, list):
        for record in payload:
            if isinstance(record, dict):
                yield record
    elif isinstance(payload, dict):
        for key in ("assets", "files", "records", "items"):
            value = payload.get(key)
            if isinstance(value, list):
                for record in value:
                    if isinstance(record, dict):
                        yield record
                return
        raise CatalogInputError(f"{target}: JSON object does not contain an assets/files/records list")
    else:
        raise CatalogInputError(f"{target}: unsupported catalog root type")


def discover_catalog_targets(
    catalog_path: Path,
    *,
    target_type: str = "all",
    query: str = "",
    limit: int | None = None,
) -> dict[str, object]:
    """Extract valid replaceable `data/...` target paths and level IDs from a Content Catalogue."""
    containers: dict[str, set[str]] = {}
    levels: set[int] = set()
    records_read = 0

    for record in _iter_catalog_records(catalog_path):
        records_read += 1
        rec_type = str(record.get("type") or "").strip()
        source = record.get("source")
        raw_path: str | None = None
        if isinstance(source, dict) and isinstance(source.get("container"), str):
            raw_path = source["container"]
        elif isinstance(record.get("path"), str):
            raw_path = record["path"]

        if raw_path:
            normalized = raw_path.replace("\\", "/")
            if normalized.casefold().startswith("data/"):
                normalized = "data/" + normalized[5:]
            if _is_valid_mod_target_path(normalized):
                containers.setdefault(normalized, set())
                if rec_type:
                    containers[normalized].add(rec_type)
                match = _TARGET_ARCHIVE_LEVEL_RE.fullmatch(normalized)
                if match:
                    levels.add(int(match.group(1)))

        if rec_type == "level":
            level_obj = record.get("level")
            if isinstance(level_obj, dict) and type(level_obj.get("number")) is int:
                if 0 <= level_obj["number"] <= 999:
                    levels.add(level_obj["number"])
            elif type(record.get("levelNumber")) is int and 0 <= record["levelNumber"] <= 999:
                levels.add(record["levelNumber"])

    targets: list[dict[str, object]] = []
    for path in sorted(containers):
        kind = _classify_target_kind(path, containers[path])
        targets.append(
            {
                "path": path,
                "kind": kind,
                "mode": "replace",
                "catalogTypes": sorted(containers[path]),
            }
        )
    for level in sorted(levels):
        wrd = f"data/worlds/world{level:03d}.wrd"
        if wrd not in containers:
            targets.append(
                {
                    "path": wrd,
                    "kind": "world",
                    "mode": "add-or-replace",
                    "level": level,
                    "catalogTypes": ["level"],
                }
            )

    wanted_type = (target_type or "all").strip().casefold()
    wanted_query = (query or "").strip().casefold()
    filtered = [
        row
        for row in targets
        if (wanted_type == "all" or str(row["kind"]).casefold() == wanted_type)
        and (not wanted_query or wanted_query in str(row["path"]).casefold())
    ]
    total_matching = len(filtered)
    if limit is not None and limit >= 0:
        filtered = filtered[:limit]

    return {
        "catalog": str(catalog_path),
        "recordsRead": records_read,
        "levels": sorted(levels),
        "totalTargets": len(targets),
        "matchingTargets": total_matching,
        "targets": filtered,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--game", type=_nonempty_path, default=os.environ.get("BEA_GAME") or None)
    parser.add_argument("--out", type=_nonempty_path, default=ROOT / "local-data" / "content-catalog")
    parser.add_argument("--decomp", type=_nonempty_path, help="optional onslaught-decomp checkout: adds texture and mesh "
                        "names that game code looks up literally")
    parser.add_argument("--catalog", type=_nonempty_path, help="existing content_catalog output dir, assets.jsonl, or JSON file for --list-targets")
    parser.add_argument("--list-targets", action="store_true", help="list valid replaceable data/... paths and level IDs from --catalog")
    parser.add_argument("--type", default="all", help="filter --list-targets by kind (all, texture, mesh, world, archive, audio, video, table)")
    parser.add_argument("--filter", default="", help="case-insensitive substring filter for --list-targets")
    parser.add_argument("--limit", type=int, default=None, help="maximum targets printed by --list-targets")
    parser.add_argument("--json", action="store_true", help="emit machine-readable JSON for --list-targets")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    if args.list_targets:
        if args.catalog is None:
            parser.error("--list-targets requires --catalog <path>")
        try:
            report = discover_catalog_targets(
                args.catalog, target_type=args.type, query=args.filter, limit=args.limit
            )
        except CatalogInputError as error:
            parser.error(str(error))
        if args.json:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(
                f"Catalog: {report['catalog']} "
                f"({report['recordsRead']} records, {len(report['levels'])} levels, "
                f"{report['matchingTargets']}/{report['totalTargets']} matching targets)"
            )
            for row in report["targets"]:
                print(f"  [{row['kind']:7s}] ({row['mode']:14s}) {row['path']}")
        return 0
    if args.game is None:
        parser.error("--game (or BEA_GAME) is required")
    game = _absolutize_preserving_traversal(args.game)
    out = _absolutize_preserving_traversal(args.out)
    decomp = _absolutize_preserving_traversal(args.decomp) if args.decomp else None
    if not output_is_ignored_local_data(out):
        parser.error("--out must be a git-ignored directory below this checkout's local-data/")
    try:
        validate_disjoint_output_root(out, [game] + ([decomp] if decomp is not None else []))
    except UnsafeGeneratedOutputError as error:
        parser.error(str(error))
    try:
        catalog = build_catalog(game, decomp)
    except (named_things.RegistryLimitError, CatalogInputError) as error:
        parser.error(str(error))
    coverage = build_coverage(catalog)
    try:
        for path in write_outputs(out, game, catalog, coverage, decomp=decomp):
            print(path)
    except UnsafeGeneratedOutputError as error:
        parser.error(str(error))
    print(json.dumps({"assetsByType": coverage["assetsByType"], "relationshipStatus": coverage["relationshipStatus"]},
                     sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
