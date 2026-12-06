"""Native Burns v3 publication on the exact released CUC 0.4.0 (#156)."""
import io
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from test_burns_tf_module import _index, _source
from ugarit_context_parsing import cli, cuc_index as ci
from ugarit_context_parsing.alignment import align_burns_source
from ugarit_context_parsing.feature_module import (
    build_feature_module, build_feature_module_report, write_feature_module,
)


def release_identity():
    return ci.CucCompatibility(
        repository=ci.REVIEWED_CUC_REPOSITORY,
        commit=ci.CUC_040_COMMIT,
        version=ci.CUC_040_VERSION,
        manifest_sha256=ci.CUC_040_MANIFEST_SHA256,
        files=tuple(sorted(ci.CUC_040_FILES.items())),
    )


class Cuc040NativeModuleTests(unittest.TestCase):
    def test_feature_metadata_and_report_follow_actual_parent_not_legacy_default(self):
        source = _source()
        legacy = _index()
        index = replace(legacy, compatibility=release_identity())
        alignments = align_burns_source(source, index)
        module = build_feature_module(source, alignments, index)
        report = build_feature_module_report(source, alignments, index, module)
        identity = report["cuc_compatibility"]
        self.assertEqual(identity["commit"], ci.CUC_040_COMMIT)
        self.assertEqual(identity["version"], "0.4.0")
        self.assertEqual(identity["manifest_sha256"], ci.CUC_040_MANIFEST_SHA256)
        self.assertEqual(identity["node_type_counts"], ci.CUC_040_COUNTS)
        self.assertEqual(identity["section_features"], ["tablet", "column", "line_label"])
        self.assertEqual(set(identity["required_files"]), set(ci.CUC_040_FILES))
        self.assertTrue(module.metadata)
        for metadata in module.metadata.values():
            self.assertEqual(metadata["cucCommit"], identity["commit"])
            self.assertEqual(metadata["cucVersion"], identity["version"])
            self.assertEqual(metadata["cucManifestSha256"], identity["manifest_sha256"])
        old_module = build_feature_module(source, align_burns_source(source, legacy), legacy)
        self.assertEqual(old_module.compatibility, ci.reviewed_cuc_compatibility_payload())

    def test_mixed_or_forged_new_parent_identity_is_refused(self):
        source = _source()
        identity = release_identity()
        for bad in (
            replace(identity, commit=ci.REVIEWED_CUC_COMMIT),
            replace(identity, manifest_sha256=ci.REVIEWED_CUC_MANIFEST_SHA256),
            replace(identity, files=identity.files[:-1]),
        ):
            index = replace(_index(), compatibility=bad)
            with self.subTest(identity=bad.version), self.assertRaisesRegex(ValueError, "identity|compatibility"):
                build_feature_module(source, align_burns_source(source, index), index)

    def test_writer_refuses_mixed_metadata_even_when_report_identity_matches(self):
        source = _source()
        index = replace(_index(), compatibility=release_identity())
        alignments = align_burns_source(source, index)
        module = build_feature_module(source, alignments, index)
        report = build_feature_module_report(source, alignments, index, module)
        metadata = {name: dict(value) for name, value in module.metadata.items()}
        metadata[next(iter(metadata))]["cucVersion"] = "0.2.8"
        with tempfile.TemporaryDirectory() as tmp:
            output = Path(tmp) / "output"
            with self.assertRaisesRegex(ValueError, "metadata.*compatibility"):
                write_feature_module(replace(module, metadata=metadata), report, output)
            self.assertFalse(output.exists())

    def test_native_cli_selects_new_loader_only_for_matching_warp(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source = root / "source"
            source.mkdir()
            cuc = root / "cuc"
            cuc.mkdir()
            output = root / "out"
            raw = SimpleNamespace(root=source, records=(1,), files=(1,))
            normalized = SimpleNamespace(records=(1,), annotations=(1,))
            with (
                patch.object(cli, "_load_source", return_value=raw),
                patch.object(cli, "normalize_workbook_records", return_value=normalized),
                patch.object(cli, "has_cuc_040_warp", return_value=True),
                patch.object(cli, "build_cuc_040_index", return_value="release-index") as new,
                patch.object(cli, "build_reviewed_cuc_index") as old,
                patch.object(cli, "align_burns_source", return_value=("alignment",)),
                patch.object(cli, "build_feature_module", return_value="module") as build,
                patch.object(cli, "build_feature_module_report", return_value="report"),
                patch.object(cli, "write_feature_module", return_value=True),
                redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(cli.main([
                    "module", str(source), "--input-format", "csv",
                    "--cuc", str(cuc), "--output", str(output),
                ]), 0)
                new.assert_called_once_with(cuc)
                old.assert_not_called()
                build.assert_called_once_with(normalized, ("alignment",), "release-index")

    def test_warp_selection_is_byte_based_not_directory_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wrong = root / "0.4.0"
            wrong.mkdir()
            arbitrary = root / "renamed"
            arbitrary.mkdir()
            (arbitrary / "otype.tf").write_bytes(b"\0" * ci.CUC_040_FILES["otype.tf"].size)
            with patch.object(ci, "_sha256_file", return_value=ci.CUC_040_FILES["otype.tf"].sha256):
                self.assertFalse(ci.has_cuc_040_warp(wrong))
                self.assertTrue(ci.has_cuc_040_warp(arbitrary))
            self.assertFalse(ci.has_cuc_040_warp(arbitrary))


if __name__ == "__main__":
    unittest.main()
