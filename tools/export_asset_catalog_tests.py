#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Authored catalog projection controls; no game files or asset conversion."""
from pathlib import Path
import contextlib
import hashlib
import io
import json
import os
import tempfile
import unittest
from unittest.mock import patch
import zlib

import export_asset_catalog as catalog
import aya_texture_fidelity_census as packed
import safe_generated_output as safe_output
from aya_texture_fidelity_census_tests import texture_payload
from dds_census_tests import dds
from safe_generated_output import UnsafeGeneratedOutputError


def envelope(payload, level=6):
    member = zlib.compress(payload, level)
    return len(member).to_bytes(4, "little") + member


def archive_chunk(tag, payload=b""):
    return tag + len(payload).to_bytes(4, "little") + payload


class CatalogExportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.packed = {key: [] for key in ("text_texture_refs", "gdie_texture_refs",
                                         "reference_mesh_refs", "gdie_mesh_refs")}

    def rows(self, status, *, output=True):
        row = {"input": str(self.root / "meshes/m_fixture.aya"), "status": status}
        if output:
            row["output"] = str(self.bundle / "exports/fixture.fbx")
        return [row]

    def test_failed_export_never_advertises_missing_or_stale_output(self):
        for exists in (False, True):
            if exists:
                output = self.bundle / "exports/fixture.fbx"
                output.parent.mkdir()
                output.write_bytes(b"a stale unrelated output is not proof")
            row = catalog.build_loose_mesh_catalog(self.rows("error"), self.packed, self.root, self.bundle)[0]
            self.assertEqual(0, row["export_fbx_count"])
            self.assertEqual([], row["export_fbx_paths"])
            self.assertEqual("failed", row["export_records"][0]["verification_status"])
            self.assertEqual(1, row["source_aya_count"])

    def test_legacy_success_skip_and_absent_status_remain_unverified(self):
        for status in ("ok", "skipped_existing", None, "verified"):
            with self.subTest(status=status):
                row = catalog.build_texture_catalog(self.rows(status), self.packed, self.root, self.bundle)[0]
                self.assertEqual([], row["export_png_paths"])
                self.assertEqual(0, row["export_png_count"])
                self.assertEqual("unverified", row["export_records"][0]["verification_status"])
                self.assertIsNone(row["export_records"][0]["verified_output_path"])

    def test_supplied_verification_words_and_digest_cannot_self_attest_output(self):
        raw = self.rows("ok")[0]
        raw.update(verified=True, output_sha256="a" * 64, source_sha256="b" * 64)
        attempt = catalog.legacy_export_attempt(raw, self.bundle, "fbx")
        self.assertEqual("unverified", attempt["verification_status"])
        self.assertIsNone(attempt["verified_output_path"])

    def test_missing_output_retains_the_failed_source(self):
        row = catalog.build_loose_mesh_catalog(self.rows("error", output=False), self.packed,
                                               self.root, self.bundle)[0]
        self.assertEqual("mesh:fixture", row["catalog_id"])
        self.assertIsNone(row["export_records"][0]["requested_output_path"])
        self.assertEqual(1, row["source_aya_count"])

    def test_embedded_output_is_null_until_bound_evidence_exists(self):
        row = catalog.build_embedded_mesh_catalog(self.rows("ok"), self.root, self.bundle)[0]
        self.assertIsNone(row["export_fbx_path"])
        self.assertEqual("exports\\fixture.fbx", row["export_records"][0]["requested_output_path"])

    def test_even_failed_requested_paths_must_stay_in_bundle(self):
        raw = self.rows("error")[0]
        raw["output"] = str(self.root / "outside.fbx")
        with self.assertRaisesRegex(SystemExit, "outside --bundle-root"):
            catalog.build_loose_mesh_catalog([raw], self.packed, self.root, self.bundle)

    def test_reordered_attempts_preserve_canonical_catalog(self):
        rows = self.rows("ok") + self.rows("error") + self.rows("skipped_existing")
        expected = catalog.build_loose_mesh_catalog(rows, self.packed, self.root, self.bundle)
        self.assertEqual(expected, catalog.build_loose_mesh_catalog(list(reversed(rows)), self.packed,
                                                                   self.root, self.bundle))
        self.assertEqual(3, len(expected[0]["export_records"]))

    def test_names_do_not_become_visually_verified_descriptions(self):
        for row in (catalog.build_texture_catalog(self.rows("ok"), self.packed, self.root, self.bundle)[0],
                    catalog.build_loose_mesh_catalog(self.rows("ok"), self.packed, self.root, self.bundle)[0],
                    catalog.build_embedded_mesh_catalog(self.rows("ok"), self.root, self.bundle)[0]):
            self.assertIsNone(row["description"])
            self.assertEqual("not-visually-reviewed", row["description_status"])

    def test_alias_union_does_not_depend_on_source_order(self):
        rows = self.rows("ok")
        other = dict(rows[0], input=str(self.root / "meshes/fixture.aya"))
        one = catalog.build_loose_mesh_catalog(rows + [other], self.packed, self.root, self.bundle)
        two = catalog.build_loose_mesh_catalog([other] + rows, self.packed, self.root, self.bundle)
        self.assertEqual(one, two)
        self.assertEqual(["fixture", "m_fixture"], one[0]["aliases"])

    def test_embedded_legacy_id_collisions_remain_separate_and_explicit(self):
        rows = [dict(self.rows("ok")[0], input=str(self.root / prefix / "same.aya/body00.cmsbody"))
                for prefix in ("one", "two")]
        one = catalog.build_embedded_mesh_catalog(rows, self.root, self.bundle)
        two = catalog.build_embedded_mesh_catalog(list(reversed(rows)), self.root, self.bundle)
        self.assertEqual(one, two)
        self.assertEqual(2, len(one))
        self.assertTrue(all(row["logical_id_ambiguous"] for row in one))
        self.assertEqual(2, len({row["source_body_path"] for row in one}))


class CatalogSourceInspectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.repo = Path(self.temp.name)
        self.sources = self.repo / "sources"
        self.sources.mkdir()
        self.bundle = self.repo / "bundle"
        self.bundle.mkdir()
        self.packed = {key: [] for key in ("text_texture_refs", "gdie_texture_refs",
                                         "reference_mesh_refs", "gdie_mesh_refs")}
        self.inputs = {}

    def source(self, name, data):
        path = self.sources / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def row(self, path, status="error"):
        return {"input": str(path), "output": str(self.bundle / "attempt.bin"), "status": status}

    def texture_catalog(self, paths):
        manifest = [self.row(path) for path in paths]
        rows = catalog.build_texture_catalog(manifest, self.packed, self.repo, self.bundle)
        self.inputs[id(rows)] = (rows, manifest)
        return rows

    def inspect(self, textures=(), meshes=(), embedded=(), *, texture_sources=None,
                mesh_sources=(), embedded_sources=()):
        if texture_sources is None:
            texture_sources = self.inputs[id(textures)][1] if textures else []
        return catalog.inspect_catalog_sources(list(textures), list(meshes), list(embedded),
                                               source_root=self.sources, repo_root=self.repo,
                                               source_manifests=(list(texture_sources), list(mesh_sources), list(embedded_sources)))

    def test_identical_payload_repacked_at_two_paths_has_one_variant_two_occurrences(self):
        payload = dds(4, 4)
        paths = [self.source("textures/foo.tga.aya", envelope(payload, 0)),
                 self.source("dxtntextures/mustbe_foo.tga.aya", envelope(payload, 9))]
        rows = self.texture_catalog(paths)
        selection = self.inspect(rows)
        self.assertEqual("explicit-manifest-source-selection-not-full-aya-universe", selection["scope"])
        self.assertEqual(1, rows[0]["exact_variant_count"])
        self.assertEqual(2, rows[0]["occurrence_count"])
        self.assertEqual(2, len({row["occurrence_id"] for row in rows[0]["occurrences"]}))
        self.assertEqual(2, len({row["source_identity"]["sha256"] for row in rows[0]["occurrences"]}))
        identity = rows[0]["variants"][0]["payload_identity"]
        self.assertEqual({"length": len(payload), "sha256": hashlib.sha256(payload).hexdigest()}, identity)
        self.assertEqual(["foo.tga", "mustbe_foo.tga"], rows[0]["aliases"])
        self.assertEqual([], rows[0]["export_png_paths"])

    def test_identical_names_with_distinct_payloads_remain_two_variants(self):
        paths = [self.source("textures/foo.tga.aya", envelope(dds(4, 4))),
                 self.source("dxtntextures/foo.tga.aya", envelope(dds(4, 4, payload=b"\x01" * 8)))]
        one, two = self.texture_catalog(paths), self.texture_catalog(list(reversed(paths)))
        self.assertEqual(self.inspect(one), self.inspect(two))
        self.assertEqual(one, two)
        self.assertEqual(2, one[0]["exact_variant_count"])
        self.assertEqual(2, one[0]["occurrence_count"])

    def test_source_hash_is_measured_and_does_not_trust_manifest_words(self):
        path = self.source("textures/foo.tga.aya", envelope(dds(4, 4)))
        raw = dict(self.row(path, "ok"), source_sha256="a" * 64, verified=True)
        rows = catalog.build_texture_catalog([raw], self.packed, self.repo, self.bundle)
        self.inspect(rows, texture_sources=[raw])
        self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), rows[0]["occurrences"][0]["source_identity"]["sha256"])
        self.assertEqual([], rows[0]["export_png_paths"])
        self.assertIsNone(rows[0]["description"])

    def test_selection_namespace_and_occurrences_are_root_location_independent(self):
        path = self.source("textures/foo.tga.aya", envelope(dds(4, 4)))
        one = self.texture_catalog([path])
        first = self.inspect(one)
        other_root = self.repo / "relocated"
        other = other_root / "textures/foo.tga.aya"
        other.parent.mkdir(parents=True)
        other.write_bytes(path.read_bytes())
        two = self.texture_catalog([other])
        second = catalog.inspect_catalog_sources(two, [], [], source_root=other_root, repo_root=self.repo,
                                                  source_manifests=(self.inputs[id(two)][1], [], []))
        self.assertEqual(first["selection_namespace"], second["selection_namespace"])
        self.assertEqual(one[0]["occurrences"], two[0]["occurrences"])
        self.assertEqual(one[0]["variants"], two[0]["variants"])

    def test_missing_malformed_and_unsupported_sources_keep_explicit_dispositions(self):
        unsupported = bytearray(dds(4, 4))
        unsupported[84:88] = b"DX10"
        paths = [self.sources / "missing.tga.aya",
                 self.source("bad.tga.aya", b"malformed AYA"),
                 self.source("unsupported.dds", bytes(unsupported))]
        rows = self.texture_catalog(paths)
        result = self.inspect(rows)
        self.assertEqual({"malformed": 1, "unavailable": 1, "unsupported": 1}, result["status_counts"])
        missing = next(row for row in rows if row["canonical_ref"] == "missing.tga")
        self.assertEqual(1, missing["occurrence_count"])
        self.assertIsNone(missing["occurrences"][0]["occurrence_id"])
        self.assertIsNone(missing["occurrences"][0]["source_identity"])
        self.assertTrue(all(not row["export_png_paths"] for row in rows))

    def test_source_links_parent_links_hardlinks_and_root_escape_are_rejected(self):
        good = self.source("textures/good.tga.aya", envelope(dds(4, 4)))
        leaf = self.sources / "leaf.tga.aya"
        leaf.symlink_to(good)
        parent = self.sources / "linked"
        parent.symlink_to(good.parent, target_is_directory=True)
        outside = self.repo / "outside.tga.aya"
        outside.write_bytes(good.read_bytes())
        hard = self.sources / "hard.tga.aya"
        os.link(good, hard)
        rows = self.texture_catalog([leaf, parent / good.name, hard, outside])
        result = self.inspect(rows)
        self.assertEqual({"rejected": 4}, result["status_counts"])
        self.assertTrue(all(row["occurrences"][0]["source_identity"] is None for row in rows))

    def test_changed_file_during_held_read_cannot_acquire_an_identity(self):
        path = self.source("textures/foo.tga.aya", envelope(dds(4, 4)))
        original = os.read
        changed = False
        def mutating_read(fd, count):
            nonlocal changed
            data = original(fd, count)
            if data and not changed:
                changed = True
                path.write_bytes(b"different bytes")
            return data
        rows = self.texture_catalog([path])
        with patch.object(catalog.os, "read", side_effect=mutating_read):
            result = self.inspect(rows)
        self.assertEqual({"rejected": 1}, result["status_counts"])
        self.assertIsNone(rows[0]["occurrences"][0]["source_identity"])

    def test_count_and_byte_budgets_keep_unattempted_rows(self):
        paths = [self.source(name + ".tga.aya", envelope(dds(4, 4))) for name in ("a", "b")]
        rows = self.texture_catalog(paths)
        with patch.object(catalog, "MAX_INSPECTED_SOURCES", 1):
            result = self.inspect(rows)
        self.assertEqual({"notAttempted": 1, "valid": 1}, result["status_counts"])
        self.assertEqual(2, len(rows))
        with patch.object(catalog, "MAX_INSPECTED_SOURCE_BYTES", 1):
            result = self.inspect(self.texture_catalog(paths))
        self.assertEqual({"notAttempted": 2}, result["status_counts"])
        self.assertEqual(0, result["source_bytes_read"])

    def test_rejected_changed_reads_consume_the_aggregate_byte_budget(self):
        paths = [self.source(f"{index}.tga.aya", b"abc") for index in range(4)]
        rows = self.texture_catalog(paths)
        original_read = os.read
        read_bytes = 0
        def changed_read(fd, count):
            nonlocal read_bytes
            data = original_read(fd, count)
            read_bytes += len(data)
            if data:
                paths[0].write_bytes(b"changed")
            return data
        with patch.object(catalog, "MAX_INSPECTED_SOURCE_BYTES", 3), \
                patch.object(catalog.os, "read", side_effect=changed_read):
            result = self.inspect(rows)
        self.assertEqual(3, read_bytes)
        self.assertEqual(read_bytes, result["source_bytes_read"])
        self.assertEqual({"notAttempted": 3, "rejected": 1}, result["status_counts"])
        self.assertTrue(all(row["occurrences"][0]["source_identity"] is None for row in rows))

    def test_growing_source_never_reads_past_its_admitted_size(self):
        path = self.source("growing.tga.aya", b"abc")
        rows = self.texture_catalog([path])
        original_read = os.read
        requests, read_bytes = [], 0
        def growing_read(fd, count):
            nonlocal read_bytes
            requests.append(count)
            data = original_read(fd, count)
            read_bytes += len(data)
            if data:
                with path.open("ab") as stream:
                    stream.write(b"appended beyond the admitted limit")
            return data
        with patch.object(catalog, "MAX_INSPECTED_SOURCE_BYTES", 3), \
                patch.object(catalog.os, "read", side_effect=growing_read):
            result = self.inspect(rows)
        self.assertEqual([3], requests)
        self.assertEqual(3, read_bytes)
        self.assertEqual(3, result["source_bytes_read"])
        self.assertEqual({"rejected": 1}, result["status_counts"])

    def test_partial_read_then_error_is_also_charged(self):
        paths = [self.source(f"{index}.tga.aya", b"abc") for index in range(2)]
        rows = self.texture_catalog(paths)
        original_read = os.read
        calls = 0
        def failing_read(fd, count):
            nonlocal calls
            calls += 1
            if calls == 1:
                return original_read(fd, 2)
            raise OSError(5, "authored I/O failure")
        with patch.object(catalog, "MAX_INSPECTED_SOURCE_BYTES", 3), \
                patch.object(catalog.os, "read", side_effect=failing_read):
            result = self.inspect(rows)
        self.assertEqual(2, calls)
        self.assertEqual(2, result["source_bytes_read"])
        self.assertEqual({"notAttempted": 1, "unavailable": 1}, result["status_counts"])

    def test_oversize_source_refuses_without_a_payload_read(self):
        path = self.source("oversize.tga.aya", b"abcd")
        rows = self.texture_catalog([path])
        with patch.object(catalog, "MAX_SINGLE_SOURCE_BYTES", 3), \
                patch.object(catalog.os, "read", side_effect=AssertionError("oversize source read")):
            result = self.inspect(rows)
        self.assertEqual({"unsupported": 1}, result["status_counts"])
        self.assertEqual(0, result["source_bytes_read"])

    def test_oversized_reader_result_is_rejected_charged_and_stops_later_reads(self):
        paths = [self.source(f"{index}.tga.aya", b"abc") for index in range(2)]
        rows = self.texture_catalog(paths)
        # os.read cannot actually exceed count; this adverse API seam proves accounting still
        # reports every returned byte and never tries a second source after such a violation.
        with patch.object(catalog, "MAX_INSPECTED_SOURCE_BYTES", 3), \
                patch.object(catalog.os, "read", return_value=b"abcd") as read:
            result = self.inspect(rows)
        self.assertEqual(1, read.call_count)
        self.assertEqual(3, read.call_args.args[1])
        self.assertEqual(4, result["source_bytes_read"])
        self.assertEqual({"notAttempted": 1, "rejected": 1}, result["status_counts"])

    def _inspection_cli(self, source, inspection_root):
        inputs = {"packed": dict(self.packed, gdie_families=[]), "texture": [self.row(source)],
                  "mesh": [], "embedded": [], "video": {"files": []}, "language": {"rows": []}}
        flags = {"packed": "--packed-manifest", "texture": "--texture-manifest",
                 "mesh": "--loose-mesh-manifest", "embedded": "--embedded-mesh-manifest",
                 "video": "--video-manifest", "language": "--language-matrix"}
        args = ["export_asset_catalog.py", "--repo-root", str(self.repo), "--bundle-root", str(self.bundle),
                "--out-dir", str(self.bundle / "asset_catalog"), "--inspect-source-root", str(inspection_root)]
        for name, data in inputs.items():
            manifest = self.repo / (name + ".json")
            manifest.write_text(json.dumps(data))
            args += [flags[name], str(manifest)]
        return args

    def test_actual_cli_refuses_selected_source_under_output_without_overwriting_it(self):
        output = self.bundle / "asset_catalog"
        output.mkdir()
        source = output / "catalog.json"
        original = dds(4, 4)
        source.write_bytes(original)
        # Relative declarations use the same repo-root anchor as normal inspection.
        args = self._inspection_cli(source.relative_to(self.repo), self.bundle)
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "overlap protected source"):
            catalog.main()
        self.assertEqual(original, source.read_bytes())
        self.assertFalse((output / "summary.json").exists())

    def test_default_cli_also_protects_declared_source_without_inspection(self):
        output = self.bundle / "asset_catalog"
        output.mkdir()
        source = output / "catalog.json"
        original = b"original source, not a generated result"
        source.write_bytes(original)
        args = self._inspection_cli(source, self.repo)
        index = args.index("--inspect-source-root")
        del args[index:index + 2]
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "overlap protected source"):
            catalog.main()
        self.assertEqual(original, source.read_bytes())
        self.assertFalse((output / "summary.json").exists())

    def test_actual_cli_parent_swap_after_inspection_cannot_overwrite_sources(self):
        source = self.source("catalog.json", b"original source")
        args = self._inspection_cli(source, self.repo)
        inspect = catalog.inspect_catalog_sources
        def swap(*arguments, **keywords):
            result = inspect(*arguments, **keywords)
            output = self.bundle / "asset_catalog"
            output.rename(self.bundle / "held-catalog-output")
            output.symlink_to(self.sources, target_is_directory=True)
            return result
        with patch("sys.argv", args), patch.object(catalog, "inspect_catalog_sources", side_effect=swap), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaises(UnsafeGeneratedOutputError):
            catalog.main()
        self.assertEqual(b"original source", source.read_bytes())
        self.assertFalse((self.sources / "summary.json").exists())

    def test_dangling_selected_source_link_retains_its_rejected_row(self):
        source = self.sources / "missing.tga.aya"
        source.symlink_to(self.sources / "nonexistent")
        args = self._inspection_cli(source, self.repo)
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        result = json.loads((self.bundle / "asset_catalog/catalog.json").read_text())
        self.assertEqual({"rejected": 1}, result["source_inspection"]["status_counts"])
        self.assertIsNone(result["textures"][0]["occurrences"][0]["source_identity"])
        self.assertTrue(source.is_symlink())

    def test_broad_inspection_root_allows_disjoint_selected_source_and_output(self):
        source = self.source("textures/good.dds", dds(4, 4))
        args = self._inspection_cli(source, self.repo)
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        result = json.loads((self.bundle / "asset_catalog/catalog.json").read_text())
        self.assertEqual({"valid": 1}, result["source_inspection"]["status_counts"])
        self.assertEqual(dds(4, 4), source.read_bytes())

    def test_raw_embedded_framing_is_unknown_until_complete_cmsh_is_supplied(self):
        from cmsh_animation_usage_census_tests import _catalog_stream
        raw = self.source("one/archive.aya/body.cmsbody", _catalog_stream())
        unknown = self.source("two/archive.aya/body.cmsbody", b"authored body with unknown framing")
        rows = catalog.build_embedded_mesh_catalog([self.row(raw), self.row(unknown)], self.repo, self.bundle)
        result = self.inspect(embedded=rows, embedded_sources=[self.row(raw), self.row(unknown)])
        self.assertEqual({"parsed": 1, "unknown": 1}, result["status_counts"])
        self.assertEqual(2, len(rows))
        self.assertTrue(all(row["logical_id_ambiguous"] for row in rows))
        parsed = next(row for row in rows if row["variants"])
        self.assertEqual("cmsh-stream", parsed["variants"][0]["payload_domain"])
        self.assertNotIn("identity", parsed["variants"][0]["measured"])
        self.assertIsNone(parsed["export_fbx_path"])
        refused = next(row for row in rows if not row["variants"])
        self.assertEqual("unknown", refused["occurrences"][0]["status"])

    def test_loose_mesh_repacked_twins_share_payload_identity(self):
        from cmsh_animation_usage_census_tests import _catalog_stream
        stream = _catalog_stream()
        paths = [self.source("meshes/m_fixture.aya", envelope(stream, 0)),
                 self.source("meshes/fixture.aya", envelope(stream, 9))]
        rows = catalog.build_loose_mesh_catalog([self.row(path) for path in paths], self.packed,
                                               self.repo, self.bundle)
        result = self.inspect(meshes=rows, mesh_sources=[self.row(path) for path in paths])
        self.assertEqual({"parsed": 2}, result["status_counts"])
        self.assertEqual(1, rows[0]["exact_variant_count"])
        self.assertEqual(2, rows[0]["occurrence_count"])
        self.assertEqual([], rows[0]["export_fbx_paths"])

    def test_mesh_variant_metadata_is_independent_of_source_occurrences(self):
        from cmsh_animation_usage_census_tests import _catalog_animation, _catalog_stream, mesh_fixtures
        clip = _catalog_animation("Walk")
        emitters = mesh_fixtures.MeshEmitterBindingTests._payload(("GunA", 7, 0))
        child = _catalog_stream(name="Child", animations=clip, animation_count=1,
                                emitters=emitters, emitter_count=1)
        stream = _catalog_stream(animations=clip, animation_count=1, emitters=emitters, emitter_count=1,
                                 lod=child, next_marker=True)
        one = self.source("one/m_fixture.aya", envelope(stream, 0))
        two = self.source("two/m_fixture.aya", envelope(stream, 9))
        first_status, first = catalog._source_metadata("loose_mesh", one.read_bytes(), one, "one/m_fixture.aya")
        second_status, second = catalog._source_metadata("loose_mesh", two.read_bytes(), two, "two/m_fixture.aya")
        _, raw = catalog._source_metadata("embedded_mesh", stream, Path("raw.cmsbody"), "raw.cmsbody")
        self.assertEqual(first_status, second_status)
        self.assertEqual(first, second)
        self.assertEqual(first, raw)
        encoded = json.dumps(first, sort_keys=True)
        self.assertNotIn("occurrenceId", encoded)
        self.assertNotIn("one/m_fixture.aya", encoded)
        self.assertNotIn("two/m_fixture.aya", encoded)
        child_meta = first["measured"]["lodChildren"][0]["model"]
        self.assertEqual(hashlib.sha256(child).hexdigest(), child_meta["contentIdentity"]["payloadSha256"])
        self.assertEqual("cmsh-stream", child_meta["contentIdentity"]["coordinateSpace"])
        self.assertEqual("cmsh-stream", child_meta["animations"]["rows"][0]["coordinateSpace"])
        self.assertEqual(len(stream) - len(child), child_meta["contentIdentity"]["payloadOffset"])
        declarations = [self.row(one), self.row(two)]
        rows = catalog.build_loose_mesh_catalog(declarations, self.packed, self.repo, self.bundle)
        self.inspect(meshes=rows, mesh_sources=declarations)
        self.assertEqual((1, 2), (rows[0]["exact_variant_count"], rows[0]["occurrence_count"]))
        self.assertEqual(2, len({r["occurrence_id"] for r in rows[0]["occurrences"]}))
        self.assertEqual(2, len({r["source_identity"]["sha256"] for r in rows[0]["occurrences"]}))

    def test_selected_variant_does_not_infer_reader_context_from_its_manifest_kind(self):
        from cmsh_animation_usage_census_tests import _catalog_stream
        stream = _catalog_stream(lod=_catalog_stream(name="Child"), next_marker=True)
        loose, variant = catalog._source_metadata("loose_mesh", envelope(stream),
                                                  Path("authored.aya"), "authored.aya")
        self.assertEqual("partial", loose["status"])
        self.assertIsNone(variant["measured"]["sourceContext"])
        edge = variant["measured"]["lodChildren"][0]
        self.assertEqual(("unresolved-nested-mesh", "reader context is unknown"),
                         (edge["relationship"], edge["relationshipReason"]))

    def test_default_cli_does_not_inspect_and_explicit_root_enables_join(self):
        path = self.source("textures/foo.tga.aya", envelope(dds(4, 4)))
        inputs = {"packed": dict(self.packed, gdie_families=[]), "texture": [self.row(path)],
                  "mesh": [], "embedded": [], "video": {"files": []}, "language": {"rows": []}}
        flags = {"packed": "--packed-manifest", "texture": "--texture-manifest",
                 "mesh": "--loose-mesh-manifest", "embedded": "--embedded-mesh-manifest",
                 "video": "--video-manifest", "language": "--language-matrix"}
        args = ["export_asset_catalog.py", "--repo-root", str(self.repo), "--bundle-root", str(self.bundle),
                "--out-dir", str(self.bundle / "asset_catalog")]
        for name, data in inputs.items():
            manifest = self.repo / (name + ".json")
            manifest.write_text(json.dumps(data))
            args += [flags[name], str(manifest)]
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()), \
                patch.object(catalog, "_read_selected_source", side_effect=AssertionError("implicit source read")):
            self.assertEqual(0, catalog.main())
        result = json.loads((self.bundle / "asset_catalog/catalog.json").read_text())
        self.assertEqual({"status": "notRequested"}, result["source_inspection"])
        self.assertNotIn("variants", result["textures"][0])
        with patch("sys.argv", args + ["--inspect-source-root", str(self.sources)]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        result = json.loads((self.bundle / "asset_catalog/catalog.json").read_text())
        self.assertEqual({"valid": 1}, result["source_inspection"]["status_counts"])
        self.assertEqual(1, result["textures"][0]["exact_variant_count"])

    def packed_row(self, path, platform="PC", **inspection):
        return dict(self.row(path), source_inspection=dict(kind="packed-text", platform=platform, **inspection))

    def inspect_packed(self, declarations):
        rows = catalog.build_texture_catalog(declarations, self.packed, self.repo, self.bundle)
        result = self.inspect(rows, texture_sources=declarations)
        return rows, result

    def test_explicit_raw_text_projects_multiframe_metadata_without_verified_name_or_archive_join(self):
        payload = texture_payload(platform="PC", name="meshtex\\actual.tga", frame_mips=(2, 1))
        path = self.source("raw/filename.tga.text", payload)
        origin = dict(source_path="data/resources/100_res_PC.aya", archive_sha256="a" * 64,
                      payload_offset=1234, chunk_path=[7])
        rows, result = self.inspect_packed([self.packed_row(path, origin=origin)])
        self.assertEqual({"parsed": 1}, result["status_counts"])
        self.assertEqual(3, result["packed_texture_mips_projected"])
        self.assertIn("not-original-archive-selection", result["packed_texture_scope"])
        self.assertEqual("filename.tga", rows[0]["canonical_ref"])
        variant = rows[0]["variants"][0]
        self.assertEqual("serialized-TEXT-PC", variant["payload_domain"])
        self.assertEqual(hashlib.sha256(payload).hexdigest(), variant["payload_identity"]["sha256"])
        measured = variant["measured"]
        self.assertEqual("meshtex\\actual.tga", measured["descriptor"]["name"])
        self.assertEqual([2, 1], [f["declaredMipCount"] for f in measured["frames"]])
        self.assertNotIn("identity", measured)
        self.assertNotIn("limits", measured)
        self.assertTrue(all("occurrenceId" not in f for f in measured["frames"]))
        self.assertTrue(all(m["sha256"] is None for f in measured["frames"] for m in f["mips"]))
        occurrence = rows[0]["occurrences"][0]
        self.assertEqual(hashlib.sha256(payload).hexdigest(), occurrence["source_identity"]["sha256"])
        self.assertEqual({"declared": origin, "verification": "caller-supplied-not-verified"}, occurrence["origin_annotation"])
        self.assertIn("not verified", occurrence["catalog_name_join"])
        self.assertNotIn("origin", json.dumps(variant))
        self.assertEqual([], rows[0]["export_png_paths"])

    def test_origin_annotations_cannot_change_measured_variant_or_occurrence_identity(self):
        path = self.source("raw/foo.tga.text", texture_payload(platform="PC"))
        one, first = self.inspect_packed([self.packed_row(path, origin={"archive_sha256": "a" * 64})])
        two, second = self.inspect_packed([self.packed_row(path, origin={"archive_sha256": "b" * 64})])
        self.assertEqual(one[0]["variants"], two[0]["variants"])
        self.assertEqual(first["selection_namespace"], second["selection_namespace"])
        self.assertEqual(one[0]["occurrences"][0]["occurrence_id"], two[0]["occurrences"][0]["occurrence_id"])
        self.assertNotEqual(one[0]["occurrences"][0]["origin_annotation"], two[0]["occurrences"][0]["origin_annotation"])

    def test_same_payload_at_two_locations_deduplicates_without_deduplicating_occurrences(self):
        payload = texture_payload(platform="PC")
        paths = [self.source(name, payload) for name in ("one/foo.tga.text", "two/foo.tga.text")]
        rows, _result = self.inspect_packed([self.packed_row(p) for p in paths])
        self.assertEqual(1, rows[0]["exact_variant_count"])
        self.assertEqual(2, rows[0]["observed_occurrence_count"])
        self.assertEqual(2, len({o["occurrence_id"] for o in rows[0]["occurrences"]}))
        self.assertNotIn(str(self.sources), json.dumps(rows[0]["variants"]))

    def test_distinct_same_named_texts_and_dds_remain_separate_unjoined_variants(self):
        first = texture_payload(platform="PC")
        second = bytearray(first)
        second[packed.CTEX_BODY_START + 0x94] ^= 1
        a = self.source("one/foo.tga.text", first)
        b = self.source("two/foo.tga.text", bytes(second))
        d = self.source("textures/foo.tga.dds", dds(4, 4))
        rows, _result = self.inspect_packed([self.packed_row(a), self.packed_row(b), self.row(d)])
        self.assertEqual(3, rows[0]["exact_variant_count"])
        self.assertEqual({"serialized-TEXT-PC", "dds-stream"}, {v["payload_domain"] for v in rows[0]["variants"]})
        for variant in rows[0]["variants"]:
            if variant["payload_domain"] == "serialized-TEXT-PC":
                self.assertIsNone(variant["measured"]["descriptor"]["ddsStorageFormat"])

    def test_xbox_inline_mips_keep_actual_hashes_and_unproved_pc_fields_null(self):
        payload = texture_payload(platform="XBOX", frame_mips=(2, 1))
        path = self.source("raw/foo.tga.text", payload)
        rows, _result = self.inspect_packed([self.packed_row(path, platform="XBOX")])
        variant = rows[0]["variants"][0]
        self.assertEqual("serialized-TEXT-XBOX", variant["payload_domain"])
        measured = variant["measured"]
        self.assertIsNone(measured["descriptor"]["lossShiftRaw"])
        for frame in measured["frames"]:
            for mip in frame["mips"]:
                start = mip["offsetWithinPayload"]
                self.assertEqual(hashlib.sha256(payload[start:start + mip["byteLength"]]).hexdigest(), mip["sha256"])

    def test_missing_declaration_retains_legacy_dds_path_and_no_new_summary_keys(self):
        path = self.source("raw/foo.tga.text", texture_payload(platform="PC"))
        with patch.object(packed, "serialized_texture_metadata", side_effect=AssertionError("implicit TEXT parser")):
            rows, result = self.inspect_packed([self.row(path)])
        self.assertEqual([], rows[0]["variants"])
        self.assertNotIn("packed_texture_scope", result)
        good = self.source("textures/foo.tga.dds", dds(4, 4))
        legacy, first = self.inspect_packed([self.row(good)])
        explicit_null, second = self.inspect_packed([dict(self.row(good), source_inspection=None)])
        self.assertEqual(legacy, explicit_null)
        self.assertEqual(first, second)

    def test_conflicting_duplicate_selectors_refuse_instead_of_first_wins(self):
        path = self.source("raw/foo.tga.text", texture_payload(platform="PC"))
        selectors = [self.packed_row(path), self.packed_row(path, platform="XBOX")]
        with patch.object(packed, "serialized_texture_metadata", side_effect=AssertionError("ambiguous projection")):
            rows, first = self.inspect_packed(selectors)
            reordered, second = self.inspect_packed(list(reversed(selectors)))
        self.assertEqual(rows, reordered)
        self.assertEqual(first, second)
        self.assertEqual({"rejected": 1}, first["status_counts"])
        self.assertEqual([], rows[0]["variants"])
        self.assertIsNotNone(rows[0]["occurrences"][0]["source_identity"])

    def test_invalid_or_unbounded_annotations_remain_rejected_measured_sources(self):
        path = self.source("raw/foo.tga.text", texture_payload(platform="PC"))
        invalid = [True, {}, {"kind": "packed-text", "platform": "auto"},
                   {"kind": "packed-text", "platform": "PC", "extra": True}]
        invalid += [dict(kind="packed-text", platform="PC", origin=origin) for origin in (
            {"source_path": "/home/player/private.aya"}, {"source_path": "../x"},
            {"source_path": "x" * 4097}, {"archive_sha256": "A" * 64},
            {"payload_offset": True}, {"payload_offset": 2**64},
            {"chunk_path": [True]}, {"chunk_path": [0] * 33}, {"unknown": "x"})]
        with patch.object(packed, "serialized_texture_metadata", side_effect=AssertionError("invalid annotation parser")):
            for annotation in invalid:
                with self.subTest(annotation=annotation):
                    rows, result = self.inspect_packed([dict(self.row(path), source_inspection=annotation)])
                    self.assertEqual({"rejected": 1}, result["status_counts"])
                    self.assertEqual(hashlib.sha256(path.read_bytes()).hexdigest(), rows[0]["occurrences"][0]["source_identity"]["sha256"])

    def test_global_mip_budget_refuses_before_second_legacy_parser_expansion(self):
        paths = [self.source(f"raw/{n}.tga.text", texture_payload(platform="PC", frame_mips=(3,))) for n in (0, 1)]
        with patch.object(catalog, "MAX_PACKED_TEXTURE_MIPS", 4), \
                patch.object(packed, "parse_serialized_texture", wraps=packed.parse_serialized_texture) as parse:
            rows, result = self.inspect_packed([self.packed_row(p) for p in paths])
        self.assertEqual(1, parse.call_count)
        self.assertEqual(3, result["packed_texture_mips_projected"])
        self.assertEqual({"parsed": 1, "notAttempted": 1}, result["status_counts"])
        refused = next(o for row in rows for o in row["occurrences"] if o["status"] == "notAttempted")
        self.assertEqual([], refused["measured"]["frames"])

    def test_global_mip_exact_boundary_and_exhausted_budget(self):
        declarations = [self.packed_row(self.source(f"raw/{n}.tga.text", texture_payload(platform="PC", frame_mips=(2,)))) for n in range(3)]
        with patch.object(catalog, "MAX_PACKED_TEXTURE_MIPS", 4), \
                patch.object(packed, "serialized_texture_metadata", wraps=packed.serialized_texture_metadata) as project:
            _rows, result = self.inspect_packed(declarations)
        self.assertEqual(2, project.call_count)
        self.assertEqual(4, result["packed_texture_mips_projected"])
        self.assertEqual({"parsed": 2, "notAttempted": 1}, result["status_counts"])

    def test_malformed_selected_text_preserves_source_and_no_partial_variant(self):
        payload = texture_payload(platform="PC", frame_mips=(2, 1))[:-1]
        path = self.source("raw/foo.tga.text", payload)
        rows, result = self.inspect_packed([self.packed_row(path)])
        self.assertEqual({"unparsed": 1}, result["status_counts"])
        self.assertEqual([], rows[0]["variants"])
        occurrence = rows[0]["occurrences"][0]
        self.assertEqual([], occurrence["measured"]["frames"])
        self.assertEqual(hashlib.sha256(payload).hexdigest(), occurrence["source_identity"]["sha256"])

    def test_annotation_does_not_decode_an_original_archive(self):
        path = self.source("raw/foo.tga.aya", envelope(texture_payload(platform="PC")))
        with patch.object(catalog.aai, "decode_archive_envelope", side_effect=AssertionError("implicit archive discovery")):
            rows, result = self.inspect_packed([self.packed_row(path)])
        self.assertEqual({"unparsed": 1}, result["status_counts"])
        self.assertEqual([], rows[0]["variants"])

    def test_parent_replacement_with_identical_bytes_is_refused_before_metadata(self):
        payload = texture_payload(platform="PC")
        path = self.source("raw/foo.tga.text", payload)
        read = catalog.os.read
        changed = False
        before = path.stat()
        def replace_parent(fd, count):
            nonlocal changed
            data = read(fd, count)
            if not changed:
                changed = True
                path.parent.rename(self.sources / "held-raw")
                path.parent.mkdir()
                path.write_bytes(payload)
            return data
        with patch.object(catalog.os, "read", side_effect=replace_parent), \
                patch.object(packed, "serialized_texture_metadata", side_effect=AssertionError("changed path reached parser")):
            rows, result = self.inspect_packed([self.packed_row(path)])
        held = (self.sources / "held-raw" / path.name).stat()
        self.assertEqual(catalog._file_fingerprint(before), catalog._file_fingerprint(held))
        self.assertEqual({"rejected": 1}, result["status_counts"])
        self.assertIsNone(rows[0]["occurrences"][0]["source_identity"])
        self.assertEqual(len(payload), result["source_bytes_read"])

    def test_actual_cli_publishes_only_opted_in_descriptor_metadata(self):
        payload = texture_payload(platform="PC", frame_mips=(2, 1))
        path = self.source("raw/foo.tga.text", payload)
        arguments = self._inspection_cli(path, self.sources)
        manifest = self.repo / "texture.json"
        manifest.write_text(json.dumps([self.packed_row(path)]))
        with patch("sys.argv", arguments), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        result = json.loads((self.bundle / "asset_catalog/catalog.json").read_text())
        self.assertEqual(3, result["schema_version"])
        self.assertEqual(2, len(result["textures"][0]["variants"][0]["measured"]["frames"]))
        self.assertEqual([], result["textures"][0]["export_png_paths"])
        self.assertEqual(payload, path.read_bytes())
        index = arguments.index("--inspect-source-root")
        del arguments[index:index + 2]
        with patch("sys.argv", arguments), contextlib.redirect_stdout(io.StringIO()), \
                patch.object(packed, "serialized_texture_metadata", side_effect=AssertionError("non-opt-in projection")):
            self.assertEqual(0, catalog.main())
        legacy = json.loads((self.bundle / "asset_catalog/catalog.json").read_text())
        self.assertEqual({"status": "notRequested"}, legacy["source_inspection"])
        self.assertNotIn("variants", legacy["textures"][0])

    def test_packed_origin_annotations_cannot_bypass_source_output_overlap_guard(self):
        output = self.bundle / "asset_catalog"
        output.mkdir()
        path = output / "catalog.json"
        payload = texture_payload(platform="PC")
        path.write_bytes(payload)
        arguments = self._inspection_cli(path, self.bundle)
        (self.repo / "texture.json").write_text(json.dumps([
            self.packed_row(path, origin={"source_path": "elsewhere/source.aya"})]))
        with patch("sys.argv", arguments), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "overlap protected source"):
            catalog.main()
        self.assertEqual(payload, path.read_bytes())
        self.assertFalse((output / "summary.json").exists())

    def test_one_archive_measures_exact_occurrences_without_name_or_dds_joins(self):
        first = texture_payload(platform="PC", name="MeshTex/Foo.tga", frame_mips=(2, 1))
        other = texture_payload(platform="PC", name="meshtex\\foo.tga", format_code=2, frame_mips=(1,))
        marker = b"PRIVATE-NON-TEXT-PAYLOAD-MUST-NOT-BE-EMITTED"
        prefix = archive_chunk(b"MESH", marker)
        raw = prefix + archive_chunk(b"TEXT", first) + archive_chunk(b"TEXT", first) + archive_chunk(b"TEXT", other)
        split = len(prefix) + 27  # A member boundary may occur inside a TEXT payload.
        archive = envelope(raw[:split]) + envelope(raw[split:])
        source = self.source("archive/selected.aya", archive)
        result = catalog.inspect_pc_texture_archive(self.sources, source)
        self.assertEqual("complete", result["status"])
        self.assertEqual({"length": len(archive), "sha256": hashlib.sha256(archive).hexdigest()}, result["archive_identity"])
        self.assertEqual({"length": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}, result["inflated_identity"])
        self.assertEqual((2, 4, 3, 0, 7), (result["member_count"], result["top_level_chunk_count"],
                         result["observed_text_count"], result["omitted_text_count"], result["projected_mips"]))
        rows = result["occurrences"]
        self.assertEqual([1, 2, 3], [r["top_level_ordinal"] for r in rows])
        self.assertEqual([len(prefix) + 8, len(prefix) + len(first) + 16,
                          len(prefix) + 2 * len(first) + 24], [r["inflated_payload_offset"] for r in rows])
        self.assertEqual([hashlib.sha256(p).hexdigest() for p in (first, first, other)],
                         [r["payload_identity"]["sha256"] for r in rows])
        self.assertEqual(3, len({r["occurrence_id"] for r in rows}))
        self.assertEqual({1, 2}, {r["metadata"]["descriptor"]["serializedFormatCode"] for r in rows})
        groups = result["duplicate_normalized_names"]
        self.assertEqual(1, len(groups))
        self.assertEqual("meshtex\\foo.tga", groups[0]["normalized_name"])
        self.assertEqual([r["occurrence_id"] for r in rows], groups[0]["occurrence_ids"])
        self.assertTrue(all(value == "not-established" for value in result["joins"].values()))
        self.assertTrue(all(r["metadata"]["descriptor"]["ddsStorageFormat"] is None for r in rows))
        self.assertTrue(all(m["sha256"] is None for r in rows for f in r["metadata"]["frames"] for m in f["mips"]))
        self.assertNotIn(marker.decode(), json.dumps(result))
        self.assertNotIn("archiveProvenance", json.dumps(result))
        self.assertNotIn(str(self.sources), json.dumps(result))
        standalone = packed.serialized_texture_metadata(first, platform="PC", source_path="standalone.text",
                                                        archive_sha256=hashlib.sha256(first).hexdigest())
        self.assertEqual(standalone["descriptor"], rows[0]["metadata"]["descriptor"])
        self.assertEqual(archive, source.read_bytes())

    def test_same_payload_in_different_archives_has_distinct_occurrences_and_stable_payload_hash(self):
        payload = texture_payload(platform="PC")
        first = self.source("one/file.aya", envelope(archive_chunk(b"TEXT", payload)))
        second = self.source("two/file.aya", envelope(archive_chunk(b"MESH", b"other") + archive_chunk(b"TEXT", payload)))
        a = catalog.inspect_pc_texture_archive(self.sources / "one", Path("file.aya"))
        b = catalog.inspect_pc_texture_archive(self.sources / "two", Path("file.aya"))
        self.assertEqual(a, catalog.inspect_pc_texture_archive(self.sources / "one", first))
        self.assertNotEqual(a["archive_identity"]["sha256"], b["archive_identity"]["sha256"])
        self.assertEqual(a["occurrences"][0]["payload_identity"], b["occurrences"][0]["payload_identity"])
        self.assertNotEqual(a["occurrences"][0]["occurrence_id"], b["occurrences"][0]["occurrence_id"])
        self.assertNotEqual(first.read_bytes(), second.read_bytes())

    def test_bad_archive_framing_and_zlib_are_terminal_but_measured(self):
        raw = archive_chunk(b"TEXT", texture_payload(platform="PC"))
        compressed = zlib.compress(raw)
        cases = [
            (b"", "empty_archive"),
            (b"\x01\x00", "truncated_member_header"),
            (len(compressed).to_bytes(4, "little") + compressed[:-1], "member_overrun"),
            ((len(compressed) - 1).to_bytes(4, "little") + compressed[:-1], "incomplete_zlib_member"),
            ((len(compressed) + 1).to_bytes(4, "little") + compressed + b"X", "trailing_zlib_data"),
            (envelope(b"TEXT\x10\x00\x00\x00short"), "chunk_overrun"),
        ]
        for index, (archive, category) in enumerate(cases):
            with self.subTest(category=category):
                source = self.source(f"bad/{index}.aya", archive)
                result = catalog.inspect_pc_texture_archive(self.sources, source)
                self.assertEqual("unparsed", result["status"])
                self.assertEqual(category, result["reason"]["category"])
                self.assertEqual(hashlib.sha256(archive).hexdigest(), result["archive_identity"]["sha256"])
                self.assertIsNone(result["inflated_identity"])
                self.assertEqual([], result["occurrences"])

    def test_archive_and_chunk_limits_refuse_without_unbounded_decoding(self):
        raw = archive_chunk(b"TEXT", texture_payload(platform="PC")) * 2
        source = self.source("bounds/selected.aya", envelope(raw))
        for target, name, limit, category in ((catalog.aai, "MAX_INFLATED_BYTES", 32, "inflate_limit"),
                                               (catalog.aai, "MAX_TOP_LEVEL_CHUNKS", 1, "chunk_count_limit"),
                                               (catalog.aai, "MAX_MEMBER_COMPRESSED_BYTES", 1, "member_length_limit")):
            with self.subTest(category=category), patch.object(target, name, limit):
                result = catalog.inspect_pc_texture_archive(self.sources, source)
                self.assertEqual("unsupported", result["status"])
                self.assertEqual(category, result["reason"]["category"])
                self.assertEqual([], result["occurrences"])
        with patch.object(catalog, "MAX_SINGLE_SOURCE_BYTES", 1), \
                patch.object(catalog.os, "read", side_effect=AssertionError("oversized archive read")):
            result = catalog.inspect_pc_texture_archive(self.sources, source)
        self.assertEqual("unsupported", result["status"])
        self.assertEqual(0, result["source_bytes_read"])
        self.assertIsNone(result["archive_identity"])

    def test_record_mip_and_descriptor_caps_retain_partial_dispositions(self):
        three = texture_payload(platform="PC", frame_mips=(3,))
        one = texture_payload(platform="PC", frame_mips=(1,))
        raw = b"".join(archive_chunk(b"TEXT", payload) for payload in (three, three, one, one))
        source = self.source("bounds/records.aya", envelope(raw))
        with patch.object(catalog, "MAX_PACKED_TEXTURE_MIPS", 4), \
                patch.object(packed, "parse_serialized_texture", wraps=packed.parse_serialized_texture) as parse:
            result = catalog.inspect_pc_texture_archive(self.sources, source)
        self.assertEqual("partial", result["status"])
        self.assertEqual(2, parse.call_count)
        self.assertEqual(["parsed", "notAttempted", "parsed", "notAttempted"],
                         [r["status"] for r in result["occurrences"]])
        self.assertEqual(4, result["projected_mips"])
        self.assertEqual(4, len({r["occurrence_id"] for r in result["occurrences"]}))
        self.assertTrue(all(r["payload_identity"]["sha256"] for r in result["occurrences"]))
        with patch.object(catalog, "MAX_ARCHIVE_TEXTURE_RECORDS", 2):
            result = catalog.inspect_pc_texture_archive(self.sources, source)
        self.assertEqual(("partial", 4, 2, 2), (result["status"], result["observed_text_count"],
                         result["omitted_text_count"], len(result["occurrences"])))
        too_large = b"X" * (packed.TextureDescriptorLimits().max_source_bytes + 1)
        large_source = self.source("bounds/large.aya", envelope(archive_chunk(b"TEXT", too_large)))
        with patch.object(packed, "serialized_texture_metadata", side_effect=AssertionError("oversized payload parsed")):
            result = catalog.inspect_pc_texture_archive(self.sources, large_source)
        self.assertEqual("partial", result["status"])
        self.assertEqual("unsupported", result["occurrences"][0]["status"])
        self.assertEqual(hashlib.sha256(too_large).hexdigest(), result["occurrences"][0]["payload_identity"]["sha256"])

    def test_bad_text_does_not_discard_an_independently_framed_later_occurrence(self):
        valid = texture_payload(platform="PC")
        raw = archive_chunk(b"TEXT", valid[:-1]) + archive_chunk(b"TEXT", valid)
        result = catalog.inspect_pc_texture_archive(self.sources, self.source("bad/text.aya", envelope(raw)))
        self.assertEqual("partial", result["status"])
        self.assertEqual(["unparsed", "parsed"], [r["status"] for r in result["occurrences"]])
        self.assertEqual([], result["occurrences"][0]["metadata"]["frames"])
        self.assertEqual(hashlib.sha256(valid[:-1]).hexdigest(), result["occurrences"][0]["payload_identity"]["sha256"])

    def test_failed_parser_work_is_charged_against_the_aggregate_mip_budget(self):
        malformed = bytearray(texture_payload(platform="PC", frame_mips=(2, 1)))
        malformed.append(0)  # Preflight accepts the framed tail; the PC parser rejects it in frame two.
        malformed[4:8] = (len(malformed) - 8).to_bytes(4, "little")
        size_offset = packed.CTEX_END + 12 + 4
        malformed[size_offset:size_offset + 4] = (5).to_bytes(4, "little")
        three = texture_payload(platform="PC", frame_mips=(3,))
        one = texture_payload(platform="PC", frame_mips=(1,))
        source = self.source("bounds/invalid-format.aya", envelope(b"".join(
            archive_chunk(b"TEXT", payload) for payload in (bytes(malformed), three, one, one))))
        with patch.object(catalog, "MAX_PACKED_TEXTURE_MIPS", 4), \
                patch.object(packed, "parse_serialized_texture", wraps=packed.parse_serialized_texture) as parse:
            result = catalog.inspect_pc_texture_archive(self.sources, source)
        self.assertEqual(["unparsed", "notAttempted", "parsed", "notAttempted"],
                         [r["status"] for r in result["occurrences"]])
        self.assertEqual(2, parse.call_count)
        self.assertEqual((4, 1), (result["admitted_mips"], result["projected_mips"]))
        self.assertEqual(4, result["limits"]["admitted_mips"])
        self.assertEqual((256, 32, 1024), (result["limits"]["frames_per_record"],
                          result["limits"]["mips_per_frame"], result["limits"]["mips_per_record"]))

    def test_archive_path_links_hardlinks_and_escape_are_rejected_before_decode(self):
        good = self.source("safe/selected.aya", envelope(archive_chunk(b"TEXT", texture_payload(platform="PC"))))
        leaf = self.sources / "leaf.aya"
        leaf.symlink_to(good)
        parent = self.sources / "parent"
        parent.symlink_to(good.parent, target_is_directory=True)
        hard = self.sources / "hard.aya"
        os.link(good, hard)
        outside = self.repo / "outside.aya"
        outside.write_bytes(good.read_bytes())
        with patch.object(catalog.aai, "decode_archive_envelope", side_effect=AssertionError("unsafe source decoded")):
            for path in (leaf, parent / good.name, hard, outside, Path("../outside.aya")):
                with self.subTest(path=path):
                    result = catalog.inspect_pc_texture_archive(self.sources, path)
                    self.assertEqual("rejected", result["status"])
                    self.assertIsNone(result["archive_identity"])
                    self.assertEqual([], result["occurrences"])

    def test_archive_file_and_parent_replacements_are_rejected_before_decoding(self):
        archive = envelope(archive_chunk(b"TEXT", texture_payload(platform="PC")))
        for which in ("file", "parent"):
            with self.subTest(which=which):
                source = self.source(f"race-{which}/selected.aya", archive)
                read = catalog.os.read
                changed = False
                def replace(fd, count):
                    nonlocal changed
                    data = read(fd, count)
                    if not changed:
                        changed = True
                        if which == "file":
                            source.rename(source.with_name("held.aya"))
                            source.write_bytes(archive)
                        else:
                            source.parent.rename(self.sources / ("held-" + which))
                            source.parent.mkdir()
                            source.write_bytes(archive)
                    return data
                with patch.object(catalog.os, "read", side_effect=replace), \
                        patch.object(catalog.aai, "decode_archive_envelope", side_effect=AssertionError("changed archive decoded")):
                    result = catalog.inspect_pc_texture_archive(self.sources, source)
                self.assertEqual("rejected", result["status"])
                self.assertEqual(len(archive), result["source_bytes_read"])
                self.assertIsNone(result["archive_identity"])

    def test_archive_cli_is_single_opt_in_and_cannot_overwrite_source(self):
        loose = self.source("textures/loose.dds", dds(4, 4))
        archive = envelope(archive_chunk(b"TEXT", texture_payload(platform="PC")))
        source = self.source("archive/selected.aya", archive)
        args = self._inspection_cli(loose, self.sources)
        index = args.index("--inspect-source-root")
        del args[index:index + 2]
        with patch("sys.argv", args), patch.object(catalog.aai, "decode_archive_envelope", side_effect=AssertionError("implicit archive read")), \
                contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        output = self.bundle / "asset_catalog"
        legacy = json.loads((output / "catalog.json").read_text())
        self.assertNotIn("pc_archive_texture_inspection", legacy)
        flags = ["--archive-source-root", str(self.sources), "--inspect-pc-text-archive", "archive/selected.aya"]
        previous = {path.name: path.read_bytes() for path in output.iterdir()}
        with patch("sys.argv", args + flags), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "already exists"):
            catalog.main()
        self.assertEqual(previous, {path.name: path.read_bytes() for path in output.iterdir()})
        self.bundle = self.repo / "fresh-bundle"
        self.bundle.mkdir()
        args = self._inspection_cli(loose, self.sources)
        index = args.index("--inspect-source-root")
        del args[index:index + 2]
        with patch("sys.argv", args + flags), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        output = self.bundle / "asset_catalog"
        result = json.loads((output / "catalog.json").read_text())
        inspection = result.pop("pc_archive_texture_inspection")
        self.assertEqual(legacy, result)
        self.assertEqual("complete", inspection["status"])
        self.assertEqual("archive/selected.aya", inspection["logical_source_path"])
        self.assertEqual(archive, source.read_bytes())
        conflicting_args = self._inspection_cli(source, self.sources) + flags
        with patch("sys.argv", conflicting_args), \
                patch.object(catalog, "_read_selected_source", side_effect=AssertionError("duplicate source read")), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(SystemExit, "cannot also be a manifest source"):
            catalog.main()
        for incomplete in (["--inspect-pc-text-archive", str(source)], ["--archive-source-root", str(self.sources)],
                           flags + ["--inspect-pc-text-archive", str(source)], flags + ["--archive-source-root", str(self.sources)]):
            with self.subTest(flags=incomplete), patch("sys.argv", args + incomplete), \
                    self.assertRaisesRegex(SystemExit, "exactly one"):
                catalog.main()
        overlapping = output / "catalog.json"
        overlapping.write_bytes(archive)
        with patch("sys.argv", args + ["--archive-source-root", str(self.bundle),
                                       "--inspect-pc-text-archive", "asset_catalog/catalog.json"]), \
                contextlib.redirect_stdout(io.StringIO()), self.assertRaisesRegex(UnsafeGeneratedOutputError, "overlap protected source"):
            catalog.main()
        self.assertEqual(archive, overlapping.read_bytes())

    def test_archive_moved_into_output_after_inspection_is_not_overwritten(self):
        loose = self.source("textures/loose.dds", dds(4, 4))
        archive = envelope(archive_chunk(b"TEXT", texture_payload(platform="PC")))
        source = self.source("selected/archive.aya", archive)
        original = source.stat()
        args = self._inspection_cli(loose, self.sources)
        index = args.index("--inspect-source-root")
        del args[index:index + 2]
        args += ["--archive-source-root", str(self.sources), "--inspect-pc-text-archive", "selected/archive.aya"]
        destination = self.bundle / "asset_catalog/catalog.json"
        inspect = catalog.inspect_pc_texture_archive
        def move_after_inspection(*arguments, **keywords):
            result = inspect(*arguments, **keywords)
            os.rename(source, destination)
            return result
        with patch("sys.argv", args), \
                patch.object(catalog, "inspect_pc_texture_archive", side_effect=move_after_inspection), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "already exists"):
            catalog.main()
        self.assertEqual(archive, destination.read_bytes())
        self.assertEqual((original.st_dev, original.st_ino), (destination.stat().st_dev, destination.stat().st_ino))
        self.assertFalse((destination.parent / "summary.json").exists())

    def test_archive_preflight_preserves_existing_later_output_before_writing_anything(self):
        loose = self.source("textures/loose.dds", dds(4, 4))
        archive = envelope(archive_chunk(b"TEXT", texture_payload(platform="PC")))
        source = self.source("selected/archive.aya", archive)
        output = self.bundle / "asset_catalog"
        output.mkdir()
        existing = output / "goodies.json"
        existing.write_bytes(b"previous output")
        args = self._inspection_cli(loose, self.sources)
        index = args.index("--inspect-source-root")
        del args[index:index + 2]
        args += ["--archive-source-root", str(self.sources), "--inspect-pc-text-archive", "selected/archive.aya"]
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "already exists"):
            catalog.main()
        self.assertEqual(b"previous output", existing.read_bytes())
        self.assertEqual(["goodies.json"], sorted(path.name for path in output.iterdir()))
        self.assertEqual(archive, source.read_bytes())

    @unittest.skipIf(os.name == "nt", "POSIX no-replace race control")
    def test_archive_moved_after_output_preflight_is_not_replaced_at_publish(self):
        loose = self.source("textures/loose.dds", dds(4, 4))
        archive = envelope(archive_chunk(b"TEXT", texture_payload(platform="PC")))
        source = self.source("selected/archive.aya", archive)
        original = source.stat()
        args = self._inspection_cli(loose, self.sources)
        index = args.index("--inspect-source-root")
        del args[index:index + 2]
        args += ["--archive-source-root", str(self.sources), "--inspect-pc-text-archive", "selected/archive.aya"]
        destination = self.bundle / "asset_catalog/catalog.json"
        rename = safe_output._posix_rename_no_replace
        def move_during_publish(directory_fd, temporary_name, destination_name):
            if destination_name == "catalog.json":
                os.rename(source, destination)
            return rename(directory_fd, temporary_name, destination_name)
        with patch("sys.argv", args), \
                patch.object(safe_output, "_posix_rename_no_replace", side_effect=move_during_publish), \
                contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "already exists"):
            catalog.main()
        self.assertEqual(archive, destination.read_bytes())
        self.assertEqual((original.st_dev, original.st_ino), (destination.stat().st_dev, destination.stat().st_ino))
        self.assertTrue((destination.parent / "summary.json").exists())  # Earlier fresh outputs may remain.
        self.assertEqual([], list(destination.parent.glob(".*.tmp-*")))

    def test_goodie_232_is_deduplicated_and_default_out_dir_matches_layout(self):
        goodies = catalog.build_goodie_catalog(
            packed_manifest={"records": []},
            videos=[
                {"filename": "33.vid", "relative_path": "cutscenes/33.vid", "family": "cutscene_numeric", "sequence_id": "33"},
                {"filename": "33.vid", "relative_path": "cutscenes/33.vid", "family": "cutscene_numeric", "sequence_id": "33"},
            ],
            language_rows=[
                {"text_id": 232, "name": "GOODIE_232", "texts": {"english": "Ending"}},
            ],
        )
        indices = [row["index"] for row in goodies]
        self.assertEqual(1, indices.count(232))
        with patch("sys.argv", ["export_asset_catalog.py"]):
            parsed = catalog.parse_args()
        self.assertEqual("asset_catalog", parsed.out_dir.name)
        # Parent-directory traversal in source_path must be rejected before abspath collapses symlink/..
        good = self.source("textures/ok.dds", dds(4, 4))
        with self.assertRaisesRegex(catalog.SourceInspectionError, "parent directory traversal"):
            catalog._read_selected_source(self.sources, self.sources / "textures" / ".." / "textures" / "ok.dds",
                                          catalog.SourceReadBudget(1 << 20))

    def test_public_entry_points_reject_symlink_parent_traversal_before_abspath(self):
        outside = self.repo / "outside-dir"
        outside.mkdir()
        sym_dir = self.sources / "sym_dir"
        sym_dir.symlink_to(outside, target_is_directory=True)
        good_dds = self.source("real/ok.dds", dds(4, 4))
        traversed_dds = self.sources / "sym_dir" / ".." / "real" / "ok.dds"
        # Reject via inspect_catalog_sources even when both valid and traversed paths refer to the same file.
        rows = self.texture_catalog([good_dds, traversed_dds])
        selection = self.inspect(rows)
        self.assertEqual({"rejected": 1, "valid": 1}, selection["status_counts"])
        statuses = {row["status"]: row for row in rows[0]["occurrences"]}
        self.assertIn("rejected", statuses)
        self.assertIsNone(statuses["rejected"]["logical_source_path"])
        self.assertEqual("parent directory traversal is not permitted", statuses["rejected"]["reason"]["category"])
        # Reject when source_root itself contains parent traversal.
        bad_root_rows = self.texture_catalog([good_dds])
        bad_root_sel = catalog.inspect_catalog_sources(
            bad_root_rows, [], [],
            source_root=self.sources / "sym_dir" / ".." / "real",
            repo_root=self.repo,
            source_manifests=(self.inputs[id(bad_root_rows)][1], [], []),
        )
        self.assertEqual({"rejected": 1}, bad_root_sel["status_counts"])
        # Reject via inspect_pc_texture_archive (relative, absolute, and root with ..).
        good_aya = self.source("real/ok.aya", envelope(archive_chunk(b"TEXT", texture_payload(platform="PC"))))
        for arc_root, arc_path in (
            (self.sources, Path("sym_dir/../real/ok.aya")),
            (self.sources, self.sources / "sym_dir" / ".." / "real" / "ok.aya"),
            (self.sources / "sym_dir" / ".." / "real", Path("ok.aya")),
        ):
            with self.subTest(arc_root=arc_root, arc_path=arc_path):
                res = catalog.inspect_pc_texture_archive(arc_root, arc_path)
                self.assertEqual("rejected", res["status"])
                self.assertIsNone(res["logical_source_path"])
                self.assertIsNone(res["archive_identity"])
        # Reject through CLI main() without collapsing --inspect-pc-text-archive before inspection.
        args = self._inspection_cli(good_dds, self.sources)
        idx = args.index("--inspect-source-root")
        del args[idx:idx + 2]
        args += ["--archive-source-root", str(self.sources), "--inspect-pc-text-archive", "sym_dir/../real/ok.aya"]
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        written = json.loads((self.bundle / "asset_catalog" / "catalog.json").read_text(encoding="utf-8"))
        self.assertEqual("rejected", written["pc_archive_texture_inspection"]["status"])
        self.assertEqual("parent directory traversal is not permitted",
                         written["pc_archive_texture_inspection"]["reason"]["category"])

        # Reject parent traversal in repo_root for both direct inspect_catalog_sources() and CLI main().
        real_repo = self.repo / "real_repo"
        (real_repo / "data").mkdir(parents=True)
        (real_repo / "data" / "cloud.dds").write_bytes(b"DDS " + b"\x00" * 124)
        repo_sym = self.repo / "repo_sym"
        repo_sym.symlink_to(outside, target_is_directory=True)
        traversed_repo_root = repo_sym / ".." / "real_repo"
        rel_manifest = [{"input": "data/cloud.dds", "output": str(self.bundle / "cloud.png")}]
        rel_textures = catalog.build_texture_catalog(rel_manifest, {"text_texture_refs": [], "gdie_texture_refs": []},
                                                     real_repo, self.bundle)
        rel_inspection = catalog.inspect_catalog_sources(
            rel_textures, [], [],
            source_root=real_repo, repo_root=traversed_repo_root,
            source_manifests=(rel_manifest, [], []),
        )
        self.assertEqual({"rejected": 1}, rel_inspection["status_counts"])
        self.assertEqual(0, rel_inspection["source_bytes_read"])
        self.assertIsNone(rel_textures[0]["occurrences"][0]["logical_source_path"])
        self.assertEqual("parent directory traversal is not permitted",
                         rel_textures[0]["occurrences"][0]["reason"]["category"])

        # CLI main() must not collapse --repo-root before inspect_catalog_sources() or protect_catalog_source_locations().
        cli_bundle = self.repo / "cli_traversed_repo_bundle"
        cli_bundle.mkdir()
        manifests_dir = self.repo / "cli_traversed_manifests"
        manifests_dir.mkdir()
        packed = manifests_dir / "packed.json"
        tex_m = manifests_dir / "tex.json"
        loose_m = manifests_dir / "loose.json"
        emb_m = manifests_dir / "emb.json"
        vid_m = manifests_dir / "vid.json"
        lang_m = manifests_dir / "lang.json"
        packed.write_text(json.dumps({"text_texture_refs": [], "gdie_texture_refs": [], "reference_mesh_refs": [],
                                      "gdie_mesh_refs": [], "gdie_families": []}))
        tex_m.write_text(json.dumps([{"input": "data/cloud.dds", "output": str(cli_bundle / "cloud.png")}]))
        loose_m.write_text("[]")
        emb_m.write_text("[]")
        vid_m.write_text(json.dumps({"files": []}))
        lang_m.write_text(json.dumps({"rows": []}))
        cli_args = [
            "export_asset_catalog.py",
            "--repo-root", str(traversed_repo_root),
            "--bundle-root", str(cli_bundle),
            "--out-dir", str(cli_bundle / "asset_catalog"),
            "--packed-manifest", str(packed),
            "--texture-manifest", str(tex_m),
            "--loose-mesh-manifest", str(loose_m),
            "--embedded-mesh-manifest", str(emb_m),
            "--video-manifest", str(vid_m),
            "--language-matrix", str(lang_m),
            "--inspect-source-root", str(real_repo),
        ]
        with patch("sys.argv", cli_args), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(0, catalog.main())
        cli_written = json.loads((cli_bundle / "asset_catalog" / "catalog.json").read_text(encoding="utf-8"))
        self.assertEqual({"rejected": 1}, cli_written["source_inspection"]["status_counts"])
        self.assertEqual(0, cli_written["source_inspection"]["source_bytes_read"])

        # protect_catalog_source_locations() must see raw --repo-root traversal pointing into --out-dir via a symlink.
        overlap_bundle = self.repo / "overlap_bundle"
        overlap_out = overlap_bundle / "asset_catalog"
        (overlap_out / "sub").mkdir(parents=True)
        sym_into_out = self.repo / "sym_into_out"
        sym_into_out.symlink_to(overlap_out / "sub", target_is_directory=True)
        overlap_args = [
            "export_asset_catalog.py",
            "--repo-root", str(sym_into_out / ".."),
            "--bundle-root", str(overlap_bundle),
            "--out-dir", str(overlap_out),
            "--packed-manifest", str(packed),
            "--texture-manifest", str(tex_m),
            "--loose-mesh-manifest", str(loose_m),
            "--embedded-mesh-manifest", str(emb_m),
            "--video-manifest", str(vid_m),
            "--language-matrix", str(lang_m),
        ]
        with patch("sys.argv", overlap_args), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "overlap protected source"):
            catalog.main()

        # read_json() must refuse leaf symlinks, ancestor symlinks, and '..' traversal.
        real_json_dir = self.repo / "real_json"
        real_json_dir.mkdir()
        real_json = real_json_dir / "m.json"
        real_json.write_text("[]", encoding="utf-8")
        sym_json_dir = self.repo / "sym_json"
        sym_json_dir.symlink_to(real_json_dir, target_is_directory=True)
        leaf_json = self.repo / "leaf.json"
        leaf_json.symlink_to(real_json)
        for bad_json in (leaf_json, sym_json_dir / "m.json", sym_json_dir / ".." / "real_json" / "m.json"):
            with self.subTest(bad_json=bad_json), self.assertRaises(SystemExit):
                catalog.read_json(bad_json)

    def test_posix_colon_path_records_rejected_and_out_dir_not_created_on_source_overlap(self):
        # A POSIX path containing ':' passed to serialized_texture_metadata must record 'rejected', not crash.
        colon_source = self.source("textures/tex:01.bin", b"not-a-dxtx")
        row = self.row(colon_source)
        row["source_inspection"] = {"profile": "packed-text", "platform": "PC"}
        tex_rows = catalog.build_texture_catalog([row], self.packed, self.repo, self.bundle)
        result = catalog.inspect_catalog_sources(
            tex_rows, [], [], source_root=self.sources, source_manifests=([row], [], []), repo_root=self.repo
        )
        self.assertEqual({"rejected": 1}, result["status_counts"])

        # Output inside a dedicated --inspect-source-root or overlapping a declared source must refuse
        # BEFORE creating --out-dir.
        good = self.source("textures/ok.dds", dds(4, 4))
        nested_bundle = self.sources / "nested_bundle"
        nested_out = nested_bundle / "asset_catalog"
        args = self._inspection_cli(good, self.sources)
        args[args.index("--bundle-root") + 1] = str(nested_bundle)
        args[args.index("--out-dir") + 1] = str(nested_out)
        with patch("sys.argv", args), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaisesRegex(UnsafeGeneratedOutputError, "overlap protected source"):
            catalog.main()
        self.assertFalse(nested_out.exists())


if __name__ == "__main__":
    unittest.main()
