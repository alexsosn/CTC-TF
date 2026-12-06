"""Cross-version audit must compare occurrences, not CUC node IDs (#156)."""
import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import patch

from scripts import audit_burns_alignment as audit
from test_headword_candidate_research import _index, _record
from ugarit_context_parsing.alignment import align_burns_source
from ugarit_context_parsing.annotations import normalize_workbook_records


class CucMigrationAuditTests(unittest.TestCase):
    def setUp(self):
        self.records = tuple(
            _record(i, word, line)
            for i, (word, line) in enumerate((
                ("secretlexeme", 10), ("losslexeme", 20),
                ("gainlexeme", 30), ("shiftlexeme", 40),
            ), 1)
        )
        self.source = normalize_workbook_records(self.records)
        self.old = _index({
            10: ("secretlexeme",), 20: ("losslexeme",),
            30: ("unmatched",), 40: ("shiftlexeme",),
        })
        self.new = _index({
            1: ("extra",), 10: ("secretlexeme",), 20: ("changed",),
            30: ("gainlexeme",), 40: ("", "shiftlexeme"),
        })

    def test_compare_matches_by_source_identity_and_reports_position_changes(self):
        old = align_burns_source(self.source, self.old)
        new = align_burns_source(self.source, self.new)
        stats = audit.aggregate_cuc_migration(
            baseline=old, candidate=new, baseline_index=self.old, candidate_index=self.new,
        )
        self.assertEqual(stats["occurrences"], 4)
        self.assertEqual(stats["exact_lexical"], {
            "baseline": 3, "candidate": 3, "retained": 2, "lost": 1, "gained": 1,
        })
        self.assertEqual(stats["retained_anchor_comparison"], {
            "same_section_tokens_and_word_positions": 1,
            "same_section_and_tokens_shifted_position": 1,
            "different_section_or_tokens": 0,
        })
        self.assertEqual(sum(stats["occurrence_transitions"].values()), 4)
        self.assertEqual(sum(stats["annotation_transitions"].values()), 4)
        self.assertEqual(stats, audit.aggregate_cuc_migration(
            baseline=tuple(reversed(old)), candidate=new,
            baseline_index=self.old, candidate_index=self.new,
        ))
        public = json.dumps(stats)
        for secret in ("secretlexeme", "losslexeme", "gainlexeme", "shiftlexeme", "KTU 1.14",
                       self.source.annotations[0].annotation_id):
            self.assertNotIn(secret, public)

    def test_missing_or_duplicate_source_identity_fails_closed(self):
        old = align_burns_source(self.source, self.old)
        new = align_burns_source(self.source, self.new)
        for damaged in (new[:-1], (*new, new[0])):
            with self.subTest(count=len(damaged)), self.assertRaisesRegex(ValueError, "identity"):
                audit.aggregate_cuc_migration(
                    baseline=old, candidate=damaged,
                    baseline_index=self.old, candidate_index=self.new,
                )

    def test_previously_absent_tablet_contributes_source_targets_and_new_matches(self):
        old_index = replace(self.old, tablet_nodes={})
        old = align_burns_source(self.source, old_index)
        new = align_burns_source(self.source, self.new)
        self.assertTrue(all(not annotation.occurrences for annotation in old))
        stats = audit.aggregate_cuc_migration(
            baseline=old, candidate=new,
            baseline_index=old_index, candidate_index=self.new,
        )
        self.assertEqual(stats["occurrences"], 4)
        self.assertEqual(stats["exact_lexical"], {
            "baseline": 0, "candidate": 3, "retained": 0, "lost": 0, "gained": 3,
        })
        self.assertEqual(stats["occurrence_transitions"]["out_of_cuc:tablet_not_in_cuc->exact_lexical"], 3)
        # A missing occurrence in an aligned annotation is corruption, not
        # an implicit missing-tablet target.
        damaged = (replace(new[0], occurrences=()), *new[1:])
        with self.assertRaisesRegex(ValueError, "identity"):
            audit.aggregate_cuc_migration(
                baseline=old, candidate=damaged,
                baseline_index=old_index, candidate_index=self.new,
            )

    def test_cli_comparison_loads_source_once_and_keeps_stdout_aggregate_only(self):
        stdout = io.StringIO()
        pdf = SimpleNamespace(files=("synthetic.pdf",), records=self.records)
        with (
            patch.object(audit, "load_pdf_directory", return_value=pdf) as load_pdf,
            patch.object(audit, "build_reviewed_cuc_index", return_value=self.old) as baseline,
            patch.object(audit, "build_provisional_cuc_index", return_value=self.new) as candidate,
            patch.object(audit, "ensure", side_effect=AssertionError("unexpected download")),
            patch.object(audit, "_write_private_report") as private,
            redirect_stdout(stdout),
        ):
            self.assertEqual(audit.main([
                "--workbooks", "/synthetic/Workbooks",
                "--cuc", "/synthetic/cuc/0.2.8",
                "--compare-cuc-040", "/synthetic/cuc/0.4.0",
            ]), 0)
            load_pdf.assert_called_once()
            baseline.assert_called_once()
            candidate.assert_called_once()
            private.assert_not_called()
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["cuc_migration"]["exact_lexical"]["lost"], 1)
        self.assertNotIn("secretlexeme", stdout.getvalue())


if __name__ == "__main__":
    unittest.main()
