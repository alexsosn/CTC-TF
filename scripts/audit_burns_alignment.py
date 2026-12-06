#!/usr/bin/env python3
"""Audit Burns→CUC alignment locally without exposing source content by default.

The default stdout payload contains aggregate counts only. A full alignment
report, which necessarily contains Burns-derived source provenance and reference
text, is written only when the caller explicitly supplies ``--report``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import unicodedata
from collections import Counter, defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.sources import WORKBOOKS, ensure  # noqa: E402
from ugarit_context_parsing.alignment import (  # noqa: E402
    BurnsAlignmentConfidence,
    BurnsAlignmentDisposition,
    BurnsAlignmentReason,
    BurnsAnchorKind,
    BurnsAnnotationAlignment,
    _candidate_spans,
    _headword_tokens,
    _occurrence_id,
    align_burns_source,
    alignment_report_json,
)
from ugarit_context_parsing.annotations import (  # noqa: E402
    NormalizedBurnsSource,
    normalize_workbook_records,
)
from ugarit_context_parsing.cuc_index import (  # noqa: E402
    ReviewedCucIndex,
    build_cuc_040_index,
    build_reviewed_cuc_index,
)
from ugarit_context_parsing.headword_expression import (  # noqa: E402
    SquareBracketMask,
    headword_candidates,
    literal_headword_tokens,
    nfc,
    parenthesis_core_opaque_group_tokens,
    parse_square_bracket_mask,
    simple_parenthesis_candidate_tokens,
    simple_token_slash_candidate_tokens,
)
from ugarit_context_parsing.pdf_source import load_pdf_directory  # noqa: E402
from ugarit_context_parsing.references import BurnsReferenceStatus  # noqa: E402


def _counter_payload(counter: Counter[str | int]) -> dict[str, int]:
    return {
        str(key): value
        for key, value in sorted(counter.items(), key=lambda item: str(item[0]))
    }


_SAFE_PUNCTUATION = frozenset(".,;:-/?+()[]")


def _source_safe_shape(value: str) -> str:
    """Mask source text while retaining coarse reference syntax for aggregate audit."""

    text = " ".join((value or "").split())
    parts: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char.isdigit():
            end = index + 1
            while end < len(text) and text[end].isdigit():
                end += 1
            parts.append("N")
            index = end
            continue
        if char.isalpha():
            end = index + 1
            while end < len(text) and text[end].isalpha():
                end += 1
            run = text[index:end]
            if run and all(item in "IVXLCDM" for item in run):
                parts.append("R")
            elif run and all(item in "ivxlcdm" for item in run):
                parts.append("r")
            else:
                parts.append("A")
            index = end
            continue
        if char.isspace():
            parts.append(" ")
        elif char in _SAFE_PUNCTUATION:
            parts.append(char)
        else:
            parts.append("P")
        index += 1
    return "".join(parts).strip()


def _candidate_count_bucket(count: int) -> str:
    if count <= 0:
        return "0"
    if count == 1:
        return "1"
    return "2+"



_EDITORIAL_MARKERS = "*†!?"
_HEADWORD_AUDIT_OUTCOMES = ("ambiguous_span", "matched", "not_found")


def _delimiter_balance(value: str, opener: str, closer: str) -> tuple[bool, int, int]:
    """Return (unbalanced, opener_count, max_depth) for one delimiter pair."""

    depth = 0
    max_depth = 0
    openers = 0
    unbalanced = False
    for char in value:
        if char == opener:
            openers += 1
            depth += 1
            max_depth = max(max_depth, depth)
        elif char == closer:
            if depth == 0:
                unbalanced = True
            else:
                depth -= 1
    if depth:
        unbalanced = True
    return unbalanced, openers, max_depth


def _parenthesis_shape(value: str) -> str:
    has_parenthesis = "(" in value or ")" in value
    if not has_parenthesis:
        return "none"

    unbalanced, openers, max_depth = _delimiter_balance(value, "(", ")")
    if unbalanced:
        return "unbalanced"
    if openers > 1 or max_depth > 1:
        return "multiple_or_nested"

    text = value.strip()
    start = text.find("(")
    end = text.rfind(")")
    if start == 0 and end == len(text) - 1:
        return "whole_expression"
    if start == 0:
        return "leading"
    if end == len(text) - 1:
        return "trailing"
    return "medial"


def _trailing_editorial_markers(value: str) -> str:
    """Return the distinct documented trailing markers in canonical order."""

    seen: set[str] = set()
    for raw in value.split():
        token = raw
        while token and token[-1] in _EDITORIAL_MARKERS:
            seen.add(token[-1])
            token = token[:-1]
    return "".join(marker for marker in _EDITORIAL_MARKERS if marker in seen)


def classify_headword_expression(headword: str) -> dict[str, object]:
    """Classify authored headword punctuation without interpreting its semantics."""

    text = unicodedata.normalize("NFC", headword or "")
    parentheses = "(" in text or ")" in text
    square_brackets = "[" in text or "]" in text
    slash = "/" in text
    trailing_editorial_markers = _trailing_editorial_markers(text)
    trailing_editorial_marker = bool(trailing_editorial_markers)
    unbalanced_parentheses, _, _ = _delimiter_balance(text, "(", ")")
    unbalanced_square_brackets, _, _ = _delimiter_balance(text, "[", "]")

    if parentheses:
        exclusive_class = "parentheses"
    elif square_brackets:
        exclusive_class = "square_brackets"
    elif slash:
        exclusive_class = "slash"
    elif trailing_editorial_marker:
        exclusive_class = "marker_only"
    else:
        exclusive_class = "clean"

    return {
        "parentheses": parentheses,
        "square_brackets": square_brackets,
        "slash": slash,
        "trailing_editorial_marker": trailing_editorial_marker,
        "trailing_editorial_markers": trailing_editorial_markers,
        "unbalanced_parentheses": unbalanced_parentheses,
        "unbalanced_square_brackets": unbalanced_square_brackets,
        "parenthesis_shape": _parenthesis_shape(text),
        "exclusive_class": exclusive_class,
    }



@dataclass(frozen=True)
class ParenthesisBracketCore:
    tokens: tuple[str, ...]
    restored_positions: tuple[tuple[int, ...], ...]
    brackets_omitted_with_parenthesis: bool


def _balanced_square_segment(value: str) -> bool:
    depth = 0
    group_chars = 0
    for char in value:
        if char == "[":
            if depth:
                return False
            depth = 1
            group_chars = 0
        elif char == "]":
            if not depth or group_chars == 0:
                return False
            depth = 0
        elif depth and not char.isspace() and char not in _EDITORIAL_MARKERS:
            group_chars += 1
    return depth == 0


def parenthesis_core_with_bracket_mask(
    headword: str,
) -> ParenthesisBracketCore | None:
    """Research one simple parenthesis core while preserving surviving brackets."""

    text = nfc(headword or "")
    if "/" in text or "[" not in text and "]" not in text:
        return None
    unbalanced, openers, max_depth = _delimiter_balance(text, "(", ")")
    if unbalanced or openers != 1 or max_depth != 1 or text.count(")") != 1:
        return None
    start = text.index("(")
    end = text.index(")", start + 1)
    if start > 0 and not text[start - 1].isspace():
        return None
    if end + 1 < len(text) and not text[end + 1].isspace():
        return None

    before = text[:start].strip()
    inside = text[start + 1 : end].strip()
    after = text[end + 1 :].strip()
    if not inside:
        return None

    # A bracket group may not cross the boundary of material that the reviewed
    # parenthesis-core rule removes.
    if not all(_balanced_square_segment(part) for part in (before, inside, after)):
        return None

    core_text = " ".join(part for part in (before, after) if part)
    if not core_text:
        return None
    brackets_in_core = "[" in core_text or "]" in core_text
    brackets_in_omitted = "[" in inside or "]" in inside

    if brackets_in_core:
        parsed = parse_square_bracket_mask(core_text)
        if parsed is None:
            return None
        return ParenthesisBracketCore(
            tokens=parsed.tokens,
            restored_positions=parsed.restored_positions,
            brackets_omitted_with_parenthesis=False,
        )

    if not brackets_in_omitted:
        return None
    tokens = literal_headword_tokens(core_text)
    if not tokens:
        return None
    return ParenthesisBracketCore(
        tokens=tokens,
        restored_positions=tuple(() for _ in tokens),
        brackets_omitted_with_parenthesis=True,
    )


def opaque_parenthesis_core_with_inner_brackets(
    headword: str,
) -> tuple[str, ...] | None:
    """Research alias for the now evidenced production candidate rule."""

    return parenthesis_core_opaque_group_tokens(headword)


def compare_cuc_restoration_mask(
    *,
    candidate_tokens: tuple[str, ...],
    restored_positions: tuple[tuple[int, ...], ...],
    span: tuple[int, ...],
    index: ReviewedCucIndex,
    sign_values: dict[int, str],
    sign_emen: dict[int, str],
    sign_cert: dict[int, str],
    sign_alt: dict[int, str],
) -> dict[str, object]:
    """Compare Burns restoration positions with exact CUC sign-level evidence."""

    if len(candidate_tokens) != len(restored_positions) or len(span) != len(candidate_tokens):
        return {
            "restoration": "sign_mapping_mismatch",
            "missing_count": 0,
            "extra_count": 0,
            "cert_values": {},
            "alt_values": {},
        }

    expected_slots: set[int] = set()
    all_slots: list[int] = []
    for token, positions, word in zip(
        candidate_tokens, restored_positions, span, strict=True
    ):
        slots = tuple(index.word_slots.get(word, ()))
        if len(slots) != len(token):
            return {
                "restoration": "sign_mapping_mismatch",
                "missing_count": 0,
                "extra_count": 0,
                "cert_values": {},
                "alt_values": {},
            }
        try:
            signs = tuple(nfc(sign_values[slot]) for slot in slots)
        except KeyError:
            return {
                "restoration": "sign_mapping_mismatch",
                "missing_count": 0,
                "extra_count": 0,
                "cert_values": {},
                "alt_values": {},
            }
        if "".join(signs) != nfc(token):
            return {
                "restoration": "sign_mapping_mismatch",
                "missing_count": 0,
                "extra_count": 0,
                "cert_values": {},
                "alt_values": {},
            }
        if any(position < 0 or position >= len(slots) for position in positions):
            return {
                "restoration": "sign_mapping_mismatch",
                "missing_count": 0,
                "extra_count": 0,
                "cert_values": {},
                "alt_values": {},
            }
        expected_slots.update(slots[position] for position in positions)
        all_slots.extend(slots)

    actual_restored = {
        slot for slot in all_slots if sign_emen.get(slot) == "restored"
    }
    missing = expected_slots - actual_restored
    extra = actual_restored - expected_slots
    if missing and extra:
        restoration = "missing_and_extra"
    elif missing:
        restoration = "missing"
    elif extra:
        restoration = "extra"
    else:
        restoration = "exact"

    cert_counter = Counter(
        value for slot in all_slots if (value := sign_cert.get(slot))
    )
    alt_counter = Counter(
        value for slot in all_slots if (value := sign_alt.get(slot))
    )
    return {
        "restoration": restoration,
        "missing_count": len(missing),
        "extra_count": len(extra),
        "cert_values": dict(sorted(cert_counter.items())),
        "alt_values": dict(sorted(alt_counter.items())),
    }


def aggregate_bracket_restoration_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
    sign_values: dict[int, str],
    sign_emen: dict[int, str],
    sign_cert: dict[int, str],
    sign_alt: dict[int, str],
) -> dict[str, object]:
    """Audit bracketed resolved-line occurrences against exact CUC sign evidence.

    This audit is deliberately counterfactual: it recomputes candidate/evidence
    classes even after production starts resolving a class, so its denominator
    and research conclusion stay stable across matcher improvements.
    """

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in bracket restoration research")

    occurrences = 0
    syntax_classes: Counter[str] = Counter()
    lexical_outcomes: Counter[str] = Counter()
    restoration_outcomes: Counter[str] = Counter()
    cert_exact: Counter[str] = Counter()
    alt_exact: Counter[str] = Counter()
    omitted_unique = 0

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError(
                "alignment references unknown annotation in bracket restoration research"
            )
        headword = annotation.headword
        if "[" not in headword and "]" not in headword:
            continue

        for occurrence in alignment.occurrences:
            line_node = occurrence.context_line_node
            if line_node is None:
                continue
            if occurrence.reason not in {
                BurnsAlignmentReason.NONE,
                BurnsAlignmentReason.HEADWORD_NOT_FOUND,
                BurnsAlignmentReason.AMBIGUOUS_HEADWORD_SPAN,
            }:
                continue
            if line_node not in index.line_words:
                raise ValueError(
                    "bracket restoration research occurrence lacks indexed context line"
                )
            occurrences += 1

            candidate_tokens: tuple[str, ...] | None = None
            restored_positions: tuple[tuple[int, ...], ...] | None = None
            omitted = False

            if "(" in headword or ")" in headword:
                parenthesis = parenthesis_core_with_bracket_mask(headword)
                if parenthesis is not None:
                    candidate_tokens = parenthesis.tokens
                    restored_positions = parenthesis.restored_positions
                    omitted = parenthesis.brackets_omitted_with_parenthesis
                    syntax_class = (
                        "parenthesis_core_brackets_omitted"
                        if omitted
                        else "parenthesis_core_brackets_survive"
                    )
                else:
                    syntax_class = "unsupported"
            elif "/" in headword:
                syntax_class = "unsupported"
            else:
                parsed = parse_square_bracket_mask(headword)
                if parsed is not None:
                    candidate_tokens = parsed.tokens
                    restored_positions = parsed.restored_positions
                    syntax_class = "literal_bracket"
                else:
                    syntax_class = "unsupported"

            syntax_classes[syntax_class] += 1
            if candidate_tokens is None or restored_positions is None:
                opaque_core = opaque_parenthesis_core_with_inner_brackets(headword)
                if opaque_core is None:
                    lexical_outcomes["unsupported"] += 1
                    continue
                syntax_classes[syntax_class] -= 1
                if syntax_classes[syntax_class] == 0:
                    del syntax_classes[syntax_class]
                syntax_class = "parenthesis_core_opaque_bracketed_group"
                syntax_classes[syntax_class] += 1
                candidate_tokens = opaque_core
                restored_positions = tuple(() for _ in candidate_tokens)
                omitted = True

            spans = _candidate_spans(candidate_tokens, line_node, index)
            if not spans:
                lexical_outcomes["no_match"] += 1
                continue
            if len(spans) > 1:
                lexical_outcomes["ambiguous"] += 1
                continue

            lexical_outcomes["unique"] += 1
            if omitted:
                omitted_unique += 1
                continue

            evidence = compare_cuc_restoration_mask(
                candidate_tokens=candidate_tokens,
                restored_positions=restored_positions,
                span=spans[0],
                index=index,
                sign_values=sign_values,
                sign_emen=sign_emen,
                sign_cert=sign_cert,
                sign_alt=sign_alt,
            )
            restoration = str(evidence["restoration"])
            restoration_outcomes[restoration] += 1
            if restoration == "exact":
                cert_exact.update(
                    {
                        str(key): int(value)
                        for key, value in dict(evidence["cert_values"]).items()
                    }
                )
                alt_exact.update(
                    {
                        str(key): int(value)
                        for key, value in dict(evidence["alt_values"]).items()
                    }
                )

    return {
        "occurrences": occurrences,
        "syntax_classes": _counter_payload(syntax_classes),
        "lexical_outcomes": _counter_payload(lexical_outcomes),
        "restoration_outcomes": _counter_payload(restoration_outcomes),
        "omitted_bracket_group_unique_matches": omitted_unique,
        "cert_values_on_exact_restoration": _counter_payload(cert_exact),
        "alt_values_on_exact_restoration": _counter_payload(alt_exact),
    }



def classify_unsupported_bracket_expression(
    headword: str,
) -> dict[str, object] | None:
    """Classify only bracket expressions left structurally unsupported by #79.

    Returning ``None`` means the expression shape is already owned by the #79
    research model (literal bracket parsing, bracket-aware parenthesis core, or
    opaque markup wholly inside one omitted parenthesized group).
    """

    text = nfc(headword or "")
    if "[" not in text and "]" not in text:
        return None

    if "(" in text or ")" in text:
        if parenthesis_core_with_bracket_mask(text) is not None:
            return None
        if opaque_parenthesis_core_with_inner_brackets(text) is not None:
            return None
    elif "/" not in text and parse_square_bracket_mask(text) is not None:
        return None

    square_unbalanced, square_openers, _square_depth = _delimiter_balance(
        text, "[", "]"
    )
    paren_unbalanced, paren_openers, paren_depth = _delimiter_balance(
        text, "(", ")"
    )

    if square_unbalanced:
        shape = "unbalanced_square_brackets"
    elif paren_unbalanced:
        shape = "unbalanced_parentheses"
    elif paren_openers > 1 or paren_depth > 1:
        shape = "multiple_or_nested_parentheses"
    elif paren_openers == 1:
        shape = "simple_parenthesis_mixed_markup"
    elif "/" in text:
        shape = "bracket_slash_no_parenthesis"
    else:
        shape = "other_unsupported"

    return {
        "class": shape,
        "slash": "/" in text,
        "multiple_slashes": text.count("/") > 1,
        "multiple_bracket_groups": square_openers > 1,
        "trailing_editorial_marker": bool(_trailing_editorial_markers(text)),
        "debracketable": parse_square_bracket_mask(text) is not None,
    }


def aggregate_complex_headword_expression_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Audit #79-unsupported bracket/mixed expressions without lexical output."""

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in complex-expression research")

    occurrences = 0
    shapes: Counter[str] = Counter()
    flags: Counter[str] = Counter()
    literal_cardinality: Counter[str] = Counter()
    candidate_cardinality: Counter[str] = Counter()
    matching_rules: Counter[str] = Counter()

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError(
                "alignment references unknown annotation in complex-expression research"
            )
        classification = classify_unsupported_bracket_expression(
            annotation.headword
        )
        if classification is None:
            continue

        parsed = parse_square_bracket_mask(annotation.headword)
        for occurrence in alignment.occurrences:
            line_node = occurrence.context_line_node
            if line_node is None:
                continue
            if occurrence.reason not in {
                BurnsAlignmentReason.NONE,
                BurnsAlignmentReason.HEADWORD_NOT_FOUND,
                BurnsAlignmentReason.AMBIGUOUS_HEADWORD_SPAN,
            }:
                continue
            if line_node not in index.line_words:
                raise ValueError(
                    "complex-expression research occurrence lacks indexed context line"
                )

            occurrences += 1
            shapes[str(classification["class"])] += 1
            for name in (
                "slash",
                "multiple_slashes",
                "multiple_bracket_groups",
                "trailing_editorial_marker",
                "debracketable",
            ):
                if bool(classification[name]):
                    flags[name] += 1

            if parsed is None:
                continue

            literal_spans = _candidate_spans(
                literal_headword_tokens(parsed.debracketed),
                line_node,
                index,
            )
            literal_cardinality[_candidate_count_bucket(len(literal_spans))] += 1

            candidate_spans: set[tuple[int, ...]] = set()
            rules_with_matches: set[str] = set()
            for rule, tokens in headword_candidates(parsed.debracketed):
                spans = _candidate_spans(tokens, line_node, index)
                if spans:
                    rules_with_matches.add(rule)
                    candidate_spans.update(spans)
            candidate_cardinality[
                _candidate_count_bucket(len(candidate_spans))
            ] += 1
            for rule in sorted(rules_with_matches):
                matching_rules[rule] += 1

    return {
        "occurrences": occurrences,
        "shape_classes": _counter_payload(shapes),
        "flags": _counter_payload(flags),
        "debracketed_literal_span_cardinality": _counter_payload(
            literal_cardinality
        ),
        "debracketed_candidate_span_cardinality": _counter_payload(
            candidate_cardinality
        ),
        "debracketed_matching_rules": _counter_payload(matching_rules),
    }


_CANDIDATE_RESEARCH_PARENTHESES = (
    "ambiguous",
    "core_and_expanded",
    "core_only",
    "expanded_only",
    "no_match",
)
_CANDIDATE_RESEARCH_SLASH = (
    "ambiguous",
    "both_branches",
    "left_only",
    "no_match",
    "right_only",
)


def _candidate_research_payload(
    eligible: int,
    counter: Counter[str],
    outcomes: tuple[str, ...],
) -> dict[str, object]:
    return {
        "eligible_occurrences": eligible,
        "outcomes": {name: counter.get(name, 0) for name in outcomes},
    }


def aggregate_headword_candidate_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Measure narrow candidate interpretations without changing alignment.

    Resolved-line lexical occurrences enter the audit regardless of whether
    production currently resolves them, keeping the evidence counterfactual and
    stable across matcher improvements. The payload is aggregate-only and contains no source
    strings, identifiers, locators or node ids.
    """

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in headword candidate research")

    parenthesis_outcomes: Counter[str] = Counter()
    parenthesis_core_cardinality: Counter[str] = Counter()
    parenthesis_expanded_cardinality: Counter[str] = Counter()
    slash_outcomes: Counter[str] = Counter()
    slash_left_cardinality: Counter[str] = Counter()
    slash_right_cardinality: Counter[str] = Counter()
    parenthesis_eligible = 0
    slash_eligible = 0
    excluded = 0

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError(
                "alignment references unknown annotation in headword candidate research"
            )
        parenthesis_candidates = simple_parenthesis_candidate_tokens(
            annotation.headword
        )
        slash_candidates = simple_token_slash_candidate_tokens(annotation.headword)
        syntax_relevant = any(char in annotation.headword for char in "()/")

        for occurrence in alignment.occurrences:
            line_node = occurrence.context_line_node
            if line_node is None:
                continue
            if occurrence.reason not in {
                BurnsAlignmentReason.NONE,
                BurnsAlignmentReason.HEADWORD_NOT_FOUND,
                BurnsAlignmentReason.AMBIGUOUS_HEADWORD_SPAN,
            }:
                continue
            if line_node not in index.line_words:
                raise ValueError(
                    "headword candidate research occurrence lacks indexed context line"
                )

            if parenthesis_candidates is not None:
                parenthesis_eligible += 1
                core, expanded = parenthesis_candidates
                core_spans = _candidate_spans(core, line_node, index)
                expanded_spans = _candidate_spans(expanded, line_node, index)
                parenthesis_core_cardinality[
                    _candidate_count_bucket(len(core_spans))
                ] += 1
                parenthesis_expanded_cardinality[
                    _candidate_count_bucket(len(expanded_spans))
                ] += 1
                if len(core_spans) > 1 or len(expanded_spans) > 1:
                    parenthesis_outcomes["ambiguous"] += 1
                elif core_spans and expanded_spans:
                    parenthesis_outcomes["core_and_expanded"] += 1
                elif core_spans:
                    parenthesis_outcomes["core_only"] += 1
                elif expanded_spans:
                    parenthesis_outcomes["expanded_only"] += 1
                else:
                    parenthesis_outcomes["no_match"] += 1
                continue

            if slash_candidates is not None:
                slash_eligible += 1
                left, right = slash_candidates
                left_spans = _candidate_spans(left, line_node, index)
                right_spans = _candidate_spans(right, line_node, index)
                slash_left_cardinality[
                    _candidate_count_bucket(len(left_spans))
                ] += 1
                slash_right_cardinality[
                    _candidate_count_bucket(len(right_spans))
                ] += 1
                if len(left_spans) > 1 or len(right_spans) > 1:
                    slash_outcomes["ambiguous"] += 1
                elif left_spans and right_spans:
                    slash_outcomes["both_branches"] += 1
                elif left_spans:
                    slash_outcomes["left_only"] += 1
                elif right_spans:
                    slash_outcomes["right_only"] += 1
                else:
                    slash_outcomes["no_match"] += 1
                continue

            if syntax_relevant or "[" in annotation.headword or "]" in annotation.headword:
                excluded += 1

    return {
        "parentheses": {
            **_candidate_research_payload(
                parenthesis_eligible,
                parenthesis_outcomes,
                _CANDIDATE_RESEARCH_PARENTHESES,
            ),
            "core_span_cardinality": _counter_payload(parenthesis_core_cardinality),
            "expanded_span_cardinality": _counter_payload(parenthesis_expanded_cardinality),
        },
        "token_internal_slash": {
            **_candidate_research_payload(
                slash_eligible,
                slash_outcomes,
                _CANDIDATE_RESEARCH_SLASH,
            ),
            "left_span_cardinality": _counter_payload(slash_left_cardinality),
            "right_span_cardinality": _counter_payload(slash_right_cardinality),
        },
        "excluded_mixed_or_unsupported": excluded,
    }


def _headword_audit_outcome(occurrence) -> str | None:
    """Return a lexical-expression outcome only for an exactly resolved line context."""

    if occurrence.context_line_node is None:
        return None
    if (
        occurrence.anchor_kind is BurnsAnchorKind.WORD_SPAN
        and occurrence.confidence is BurnsAlignmentConfidence.EXACT_LEXICAL
        and occurrence.reason is BurnsAlignmentReason.NONE
    ):
        return "matched"
    if (
        occurrence.anchor_kind is BurnsAnchorKind.LINE
        and occurrence.reason is BurnsAlignmentReason.HEADWORD_NOT_FOUND
    ):
        return "not_found"
    if (
        occurrence.anchor_kind is BurnsAnchorKind.LINE
        and occurrence.reason is BurnsAlignmentReason.AMBIGUOUS_HEADWORD_SPAN
    ):
        return "ambiguous_span"
    return None


def _headword_audit_bucket(counter: Counter[str]) -> dict[str, int]:
    return {
        **{name: counter.get(name, 0) for name in _HEADWORD_AUDIT_OUTCOMES},
        "occurrences": sum(counter.values()),
    }


def aggregate_headword_expression_stats(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
) -> dict[str, object]:
    """Cross-tab authored headword shapes against current exact lexical outcomes.

    The payload contains only static shape labels and counts. It intentionally
    omits Burns strings, locators, ids, source provenance, and CUC line content.
    """

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in headword-expression audit source")

    outcomes: Counter[str] = Counter()
    flag_buckets: dict[str, Counter[str]] = defaultdict(Counter)
    exclusive_buckets: dict[str, Counter[str]] = defaultdict(Counter)
    parenthesis_buckets: dict[str, Counter[str]] = defaultdict(Counter)
    syntax_signature_buckets: dict[str, Counter[str]] = defaultdict(Counter)
    marker_signature_buckets: dict[str, Counter[str]] = defaultdict(Counter)

    boolean_flags = (
        "parentheses",
        "square_brackets",
        "slash",
        "trailing_editorial_marker",
        "unbalanced_parentheses",
        "unbalanced_square_brackets",
    )

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError(
                "alignment references unknown annotation in headword-expression audit"
            )
        shape = classify_headword_expression(annotation.headword)
        for occurrence in alignment.occurrences:
            outcome = _headword_audit_outcome(occurrence)
            if outcome is None:
                continue
            outcomes[outcome] += 1
            exclusive_buckets[str(shape["exclusive_class"])][outcome] += 1

            signature_parts = [
                label
                for flag, label in (
                    ("parentheses", "parentheses"),
                    ("square_brackets", "square_brackets"),
                    ("slash", "slash"),
                    ("trailing_editorial_marker", "marker"),
                )
                if bool(shape[flag])
            ]
            syntax_signature = "+".join(signature_parts) if signature_parts else "clean"
            syntax_signature_buckets[syntax_signature][outcome] += 1

            marker_signature = str(shape["trailing_editorial_markers"])
            if marker_signature:
                marker_signature_buckets[marker_signature][outcome] += 1

            for flag in boolean_flags:
                if bool(shape[flag]):
                    flag_buckets[flag][outcome] += 1
            parenthesis_shape = str(shape["parenthesis_shape"])
            if parenthesis_shape != "none":
                parenthesis_buckets[parenthesis_shape][outcome] += 1

    return {
        "eligible_occurrences": sum(outcomes.values()),
        "outcomes": _counter_payload(outcomes),
        "exclusive_classes": {
            key: _headword_audit_bucket(counter)
            for key, counter in sorted(exclusive_buckets.items())
        },
        "flags": {
            key: _headword_audit_bucket(counter)
            for key, counter in sorted(flag_buckets.items())
        },
        "parenthesis_shapes": {
            key: _headword_audit_bucket(counter)
            for key, counter in sorted(parenthesis_buckets.items())
        },
        "syntax_signatures": {
            key: _headword_audit_bucket(counter)
            for key, counter in sorted(syntax_signature_buckets.items())
        },
        "editorial_marker_signatures": {
            key: _headword_audit_bucket(counter)
            for key, counter in sorted(marker_signature_buckets.items())
        },
    }


_LINE_DRIFT_OFFSETS = (-2, -1, 1, 2)
_LINE_DRIFT_OUTCOMES = (
    "ambiguous_neighbor_span",
    "multi_neighbor",
    "no_neighbor_match",
    "unique_neighbor",
)


def _offset_label(offset: int) -> str:
    return f"{offset:+d}"


def _line_drift_bucket(counter: Counter[str]) -> dict[str, int]:
    return {
        **{name: counter.get(name, 0) for name in _LINE_DRIFT_OUTCOMES},
        "occurrences": sum(counter.values()),
    }


def aggregate_feature_only_lane_stats(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Measure exact-occurrence multiplicity for a start-word lane schema.

    The returned payload contains aggregate counts only. It never emits source
    strings, identifiers, CUC node ids, or locators.
    """

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in feature-only lane audit source")

    by_start: dict[int, list[tuple[tuple[object, ...], tuple[int, ...], int, str]]] = defaultdict(list)
    span_lengths: Counter[int] = Counter()
    occurrences = 0

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in feature-only lane audit")
        for occurrence in alignment.occurrences:
            if not (
                occurrence.disposition is BurnsAlignmentDisposition.ALIGNED
                and occurrence.confidence is BurnsAlignmentConfidence.EXACT_LEXICAL
                and occurrence.anchor_kind is BurnsAnchorKind.WORD_SPAN
                and occurrence.anchor_nodes
            ):
                continue

            span = tuple(occurrence.anchor_nodes)
            if any(node not in index.word_g_cons for node in span):
                raise ValueError("exact Burns lexical span contains a non-word CUC node")
            if len(set(span)) != len(span):
                raise ValueError("exact Burns lexical span contains duplicate word nodes")

            start = span[0]
            identity = (
                alignment.annotation_id,
                occurrence.target_ordinal,
                occurrence.occurrence_id,
            )
            by_start[start].append(
                (
                    identity,
                    span,
                    annotation.workbook_number,
                    annotation.semantic_status.value,
                )
            )
            span_lengths[len(span)] += 1
            occurrences += 1

    lanes_per_start: Counter[int] = Counter()
    identical_span_groups: Counter[int] = Counter()
    starts_with_multiple_distinct_spans = 0
    starts_with_multiple_categories = 0
    starts_with_multiple_statuses = 0
    max_lane = 0

    for entries in by_start.values():
        ordered = sorted(entries, key=lambda item: item[0])
        lane_count = len(ordered)
        lanes_per_start[lane_count] += 1
        max_lane = max(max_lane, lane_count)

        spans = Counter(item[1] for item in ordered)
        for multiplicity in spans.values():
            identical_span_groups[multiplicity] += 1
        if len(spans) > 1:
            starts_with_multiple_distinct_spans += 1
        if len({item[2] for item in ordered}) > 1:
            starts_with_multiple_categories += 1
        if len({item[3] for item in ordered}) > 1:
            starts_with_multiple_statuses += 1

    return {
        "occurrences": occurrences,
        "start_words": len(by_start),
        "max_lane": max_lane,
        "lanes_per_start": _counter_payload(lanes_per_start),
        "span_lengths": _counter_payload(span_lengths),
        "identical_span_multiplicity": _counter_payload(identical_span_groups),
        "starts_with_multiple_distinct_spans": starts_with_multiple_distinct_spans,
        "starts_with_multiple_categories": starts_with_multiple_categories,
        "starts_with_multiple_statuses": starts_with_multiple_statuses,
    }


def aggregate_line_address_drift_stats(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Audit exact neighboring-line rescues for HEADWORD_NOT_FOUND occurrences.

    This is diagnostic only. It never changes an occurrence anchor or treats a
    neighboring lexical coincidence as an address correction.
    """

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in line-drift audit source")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for key, node in index.line_nodes.items():
        if node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[node] = key

    occurrences = 0
    outcomes: Counter[str] = Counter()
    available_offsets: Counter[str] = Counter()
    matched_offsets: Counter[str] = Counter()
    unique_offsets: Counter[str] = Counter()
    syntax_buckets: dict[str, Counter[str]] = defaultdict(Counter)
    # Keep identifiers in memory only. Public output reduces them to counts.
    unique_rescue_lines: dict[
        tuple[str, str, int], dict[int, set[str]]
    ] = defaultdict(lambda: defaultdict(set))
    unique_rescue_position_occurrences: Counter[tuple[str, str, int, int]] = Counter()
    unique_rescue_annotations: set[str] = set()

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in line-drift audit")
        syntax_class = str(classify_headword_expression(annotation.headword)["exclusive_class"])
        candidates = headword_candidates(annotation.headword)

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None:
                raise ValueError("HEADWORD_NOT_FOUND occurrence lacks context line")
            identity = reverse_lines.get(line_node)
            if identity is None:
                raise ValueError(
                    "HEADWORD_NOT_FOUND context line has no unique CUC structural identity"
                )
            tablet, column, line = identity
            occurrences += 1

            matched: dict[int, int] = {}
            for offset in _LINE_DRIFT_OFFSETS:
                neighbor = index.line_nodes.get((tablet, column, line + offset))
                if neighbor is None:
                    continue
                label = _offset_label(offset)
                available_offsets[label] += 1
                spans = {
                    span
                    for _rule, tokens in candidates
                    for span in _candidate_spans(tokens, neighbor, index)
                }
                if spans:
                    matched_offsets[label] += 1
                    matched[offset] = len(spans)

            if not matched:
                outcome = "no_neighbor_match"
            elif len(matched) > 1:
                outcome = "multi_neighbor"
            else:
                offset, span_count = next(iter(matched.items()))
                if span_count == 1:
                    outcome = "unique_neighbor"
                    label = _offset_label(offset)
                    unique_offsets[label] += 1
                    unique_rescue_lines[(tablet, column, offset)][line].add(
                        annotation.annotation_id
                    )
                    unique_rescue_position_occurrences[
                        (tablet, column, offset, line)
                    ] += 1
                    unique_rescue_annotations.add(annotation.annotation_id)
                else:
                    outcome = "ambiguous_neighbor_span"

            outcomes[outcome] += 1
            syntax_buckets[syntax_class][outcome] += 1

    run_histograms: dict[str, Counter[int]] = defaultdict(Counter)
    run_support: dict[str, dict[int, Counter[str]]] = defaultdict(
        lambda: defaultdict(Counter)
    )
    for (_, _, offset), line_annotations in unique_rescue_lines.items():
        ordered = sorted(line_annotations)
        if not ordered:
            continue
        run = [ordered[0]]
        for line in ordered[1:]:
            if line == run[-1] + 1:
                run.append(line)
            else:
                label = _offset_label(offset)
                independent = set().union(
                    *(line_annotations[position] for position in run)
                )
                support_bucket = str(len(independent))
                run_histograms[label][len(run)] += 1
                run_support[label][len(run)][support_bucket] += 1
                run = [line]
        label = _offset_label(offset)
        independent = set().union(
            *(line_annotations[position] for position in run)
        )
        support_bucket = str(len(independent))
        run_histograms[label][len(run)] += 1
        run_support[label][len(run)][support_bucket] += 1

    return {
        "occurrences": occurrences,
        "outcomes": _counter_payload(outcomes),
        "available_neighbor_offsets": dict(sorted(available_offsets.items())),
        "matched_neighbor_offsets": dict(sorted(matched_offsets.items())),
        "unique_rescue_offsets": dict(sorted(unique_offsets.items())),
        "unique_rescue_run_lengths": {
            label: _counter_payload(counter)
            for label, counter in sorted(run_histograms.items())
        },
        "unique_rescue_distinct_annotations": len(unique_rescue_annotations),
        "unique_rescue_structural_positions": len(
            unique_rescue_position_occurrences
        ),
        "unique_rescue_repeated_position_occurrences": sum(
            count - 1 for count in unique_rescue_position_occurrences.values()
        ),
        "unique_rescue_run_annotation_support": {
            label: {
                str(length): _counter_payload(support)
                for length, support in sorted(lengths.items())
            }
            for label, lengths in sorted(run_support.items())
        },
        "syntax_classes": {
            key: _line_drift_bucket(counter)
            for key, counter in sorted(syntax_buckets.items())
        },
    }



def _is_subsequence(tokens: tuple[str, ...], values: tuple[str, ...]) -> bool:
    """Return whether every token occurs in order, allowing intervening words."""

    if not tokens:
        return False
    position = 0
    for value in values:
        if value == tokens[position]:
            position += 1
            if position == len(tokens):
                return True
    return False


def _token_boundary_spans(
    tokens: tuple[str, ...],
    line_node: int,
    index: ReviewedCucIndex,
) -> tuple[tuple[int, ...], ...]:
    """Find contiguous CUC windows with identical concatenated consonants."""

    if not tokens:
        return ()
    words = index.line_words[line_node]
    values = tuple(nfc(index.word_g_cons[word]) for word in words)
    wanted = "".join(tokens)
    matches: list[tuple[int, ...]] = []
    for start in range(len(words)):
        combined = ""
        for end in range(start, len(words)):
            combined += values[end]
            if len(combined) > len(wanted):
                break
            if combined == wanted:
                if values[start : end + 1] != tokens:
                    matches.append(tuple(words[start : end + 1]))
                # Keep scanning: trailing empty-g_cons words preserve the
                # consonants yet create additional diagnostic windows.
                # Never infer that such words are lexically ignorable.
    return tuple(matches)


def _levenshtein_distance(left: str, right: str) -> int:
    """Small deterministic Levenshtein distance for diagnostics only."""

    if left == right:
        return 0
    if not left:
        return len(right)
    if not right:
        return len(left)
    previous = list(range(len(right) + 1))
    for i, lchar in enumerate(left, 1):
        current = [i]
        for j, rchar in enumerate(right, 1):
            current.append(
                min(
                    current[-1] + 1,
                    previous[j] + 1,
                    previous[j - 1] + (lchar != rchar),
                )
            )
        previous = current
    return previous[-1]


def _single_edit_operation(source: str, target: str) -> str:
    if len(source) == len(target):
        return "substitution"
    if len(target) == len(source) + 1:
        return "insertion"
    if len(source) == len(target) + 1:
        return "deletion"
    return "other"


def _neighbor_candidate_outcome(
    *,
    annotation,
    line_node: int,
    index: ReviewedCucIndex,
    reverse_lines: dict[int, tuple[str, str, int]],
) -> str:
    identity = reverse_lines.get(line_node)
    if identity is None:
        raise ValueError("residual gap context line has no unique CUC structural identity")
    tablet, column, line = identity
    candidates = headword_candidates(annotation.headword)

    matched: dict[int, int] = {}
    for offset in _LINE_DRIFT_OFFSETS:
        neighbor = index.line_nodes.get((tablet, column, line + offset))
        if neighbor is None:
            continue
        spans = {
            span
            for _rule, tokens in candidates
            for span in _candidate_spans(tokens, neighbor, index)
        }
        if spans:
            matched[offset] = len(spans)

    if not matched:
        return "no_neighbor_match"
    if len(matched) > 1:
        return "multi_neighbor"
    return (
        "unique_neighbor"
        if next(iter(matched.values())) == 1
        else "ambiguous_neighbor_span"
    )


def aggregate_residual_clean_gap_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Classify clean/marker-only residual lexical misses without source strings."""

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in residual clean-gap research")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for key, node in index.line_nodes.items():
        if node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[node] = key

    occurrences = 0
    syntax_classes: Counter[str] = Counter()
    classes: Counter[str] = Counter()
    multitoken_eligible_classes: Counter[str] = Counter()
    neighbor_evidence: Counter[str] = Counter()
    boundary_cardinality: Counter[str] = Counter()
    containment_operations: Counter[str] = Counter()
    edit1_operations: Counter[str] = Counter()
    workbook_classes: dict[int, Counter[str]] = defaultdict(Counter)
    worksheet_role_classes: dict[str, Counter[str]] = defaultdict(Counter)

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in residual clean-gap research")

        syntax_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )
        if syntax_class not in {"clean", "marker_only"}:
            continue

        candidates = headword_candidates(annotation.headword)
        if len(candidates) != 1:
            raise ValueError(
                "clean/marker residual unexpectedly has multiple production candidates"
            )
        _rule, tokens = candidates[0]

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("residual clean gap lacks indexed context line")

            words = index.line_words[line_node]
            try:
                values = tuple(nfc(index.word_g_cons[word]) for word in words)
            except KeyError as exc:
                raise ValueError("residual clean-gap line references word without g_cons") from exc

            occurrences += 1
            syntax_classes[syntax_class] += 1

            neighbor = _neighbor_candidate_outcome(
                annotation=annotation,
                line_node=line_node,
                index=index,
                reverse_lines=reverse_lines,
            )

            boundary_spans = _token_boundary_spans(tokens, line_node, index)
            boundary_cardinality[_candidate_count_bucket(len(boundary_spans))] += 1

            wanted = Counter(tokens)
            available = Counter(values)
            exact_hits = sum(
                min(count, available[token]) for token, count in wanted.items()
            )
            all_present = exact_hits == sum(wanted.values()) if wanted else False
            in_order = all_present and _is_subsequence(tokens, values)

            containment_candidates: list[tuple[str, str]] = []
            edit1_candidates: list[tuple[str, str]] = []
            if len(tokens) == 1:
                token = tokens[0]
                for value in values:
                    if value != token and token in value:
                        if value.startswith(token):
                            operation = "prefix"
                        elif value.endswith(token):
                            operation = "suffix"
                        else:
                            operation = "internal"
                        containment_candidates.append((value, operation))

                distances = [
                    (_levenshtein_distance(token, value), value)
                    for value in values
                    if value != token
                ]
                if distances:
                    minimum = min(distance for distance, _value in distances)
                    if minimum == 1:
                        closest = [
                            value for distance, value in distances if distance == minimum
                        ]
                        if len(closest) == 1:
                            value = closest[0]
                            edit1_candidates.append(
                                (value, _single_edit_operation(token, value))
                            )

            if neighbor != "no_neighbor_match":
                classification = "neighbor_evidence"
                neighbor_evidence[neighbor] += 1
            elif boundary_spans:
                classification = "token_boundary_exact"
            elif len(tokens) > 1 and in_order:
                classification = "all_tokens_in_order_noncontiguous"
            elif len(tokens) > 1 and all_present:
                classification = "all_tokens_present_reordered"
            elif len(tokens) == 1 and len(containment_candidates) == 1:
                classification = "unique_single_token_containment"
                containment_operations[containment_candidates[0][1]] += 1
            elif len(tokens) == 1 and len(edit1_candidates) == 1:
                classification = "unique_single_token_edit1"
                edit1_operations[edit1_candidates[0][1]] += 1
            elif exact_hits > 0:
                classification = "partial_exact_token_overlap"
            elif exact_hits == 0:
                classification = "no_exact_token_overlap"
            else:
                classification = "other"

            classes[classification] += 1
            if (
                len(tokens) > 1
                and neighbor == "no_neighbor_match"
                and not boundary_spans
            ):
                multitoken_eligible_classes[classification] += 1
            workbook_classes[annotation.workbook_number][classification] += 1
            worksheet_role_classes[annotation.worksheet_role.value][classification] += 1

    return {
        "occurrences": occurrences,
        "syntax_classes": _counter_payload(syntax_classes),
        "classes": _counter_payload(classes),
        "multitoken_eligible_occurrences": sum(multitoken_eligible_classes.values()),
        "multitoken_eligible_classes": _counter_payload(multitoken_eligible_classes),
        "neighbor_evidence": _counter_payload(neighbor_evidence),
        "token_boundary_span_cardinality": _counter_payload(boundary_cardinality),
        "single_token_unique_containment_operations": _counter_payload(
            containment_operations
        ),
        "single_token_unique_edit1_operations": _counter_payload(edit1_operations),
        "workbook_classes": {
            str(workbook): _counter_payload(counter)
            for workbook, counter in sorted(workbook_classes.items())
        },
        "worksheet_role_classes": {
            role: _counter_payload(counter)
            for role, counter in sorted(worksheet_role_classes.items())
        },
    }



def aggregate_token_boundary_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Characterize exact-consonant token-boundary residuals, aggregate-only."""

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in token-boundary research")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for key, node in index.line_nodes.items():
        if node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[node] = key

    eligible_clean_marker_gaps = 0
    excluded_expression_syntax = 0
    occurrences = 0
    span_cardinality: Counter[str] = Counter()
    directions: Counter[str] = Counter()
    transitions: Counter[str] = Counter()
    window_directions: Counter[str] = Counter()
    length_signatures: Counter[str] = Counter()
    workbook_directions: dict[int, Counter[str]] = defaultdict(Counter)
    worksheet_role_directions: dict[str, Counter[str]] = defaultdict(Counter)
    neighbor_evidence: Counter[str] = Counter()
    annotation_occurrences: Counter[str] = Counter()
    signature_annotations: dict[str, set[str]] = defaultdict(set)
    target_windows_with_empty_g_cons = 0
    occurrences_with_empty_g_cons = 0

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in token-boundary research")

        syntax_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue

            if syntax_class not in {"clean", "marker_only"}:
                excluded_expression_syntax += 1
                continue

            eligible_clean_marker_gaps += 1
            candidates = headword_candidates(annotation.headword)
            if len(candidates) != 1:
                raise ValueError(
                    "clean/marker token-boundary residual has multiple production candidates"
                )
            _rule, tokens = candidates[0]

            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("token-boundary residual lacks indexed context line")

            spans = _token_boundary_spans(tokens, line_node, index)
            if not spans:
                continue

            occurrences += 1
            annotation_occurrences[annotation.annotation_id] += 1
            span_cardinality[_candidate_count_bucket(len(spans))] += 1

            occurrence_directions: set[str] = set()
            occurrence_transitions: set[str] = set()
            source_lengths = ",".join(str(len(token)) for token in tokens)
            occurrence_has_empty_g_cons = False

            for span in spans:
                target_values = tuple(nfc(index.word_g_cons[node]) for node in span)
                if len(tokens) > len(target_values):
                    direction = "merge"
                elif len(tokens) < len(target_values):
                    direction = "split"
                else:
                    direction = "resegment"
                transition = f"{len(tokens)}->{len(target_values)}"
                target_lengths = ",".join(str(len(value)) for value in target_values)
                signature = f"{source_lengths}->{target_lengths}"
                if any(value == "" for value in target_values):
                    target_windows_with_empty_g_cons += 1
                    occurrence_has_empty_g_cons = True

                occurrence_directions.add(direction)
                occurrence_transitions.add(transition)
                window_directions[direction] += 1
                length_signatures[signature] += 1
                signature_annotations[signature].add(annotation.annotation_id)

            if occurrence_has_empty_g_cons:
                occurrences_with_empty_g_cons += 1

            direction = (
                next(iter(occurrence_directions))
                if len(occurrence_directions) == 1
                else "mixed"
            )
            transition = (
                next(iter(occurrence_transitions))
                if len(occurrence_transitions) == 1
                else "mixed"
            )
            directions[direction] += 1
            transitions[transition] += 1
            workbook_directions[annotation.workbook_number][direction] += 1
            worksheet_role_directions[annotation.worksheet_role.value][direction] += 1

            neighbor = _neighbor_candidate_outcome(
                annotation=annotation,
                line_node=line_node,
                index=index,
                reverse_lines=reverse_lines,
            )
            if neighbor != "no_neighbor_match":
                neighbor_evidence[neighbor] += 1

    return {
        "eligible_clean_marker_gaps": eligible_clean_marker_gaps,
        "excluded_expression_syntax": excluded_expression_syntax,
        "occurrences": occurrences,
        "span_cardinality": _counter_payload(span_cardinality),
        "directions": _counter_payload(directions),
        "token_count_transitions": _counter_payload(transitions),
        "window_directions": _counter_payload(window_directions),
        "token_length_signatures": _counter_payload(length_signatures),
        "neighbor_evidence": _counter_payload(neighbor_evidence),
        "distinct_annotations": len(annotation_occurrences),
        "annotation_occurrence_multiplicity": _counter_payload(
            Counter(annotation_occurrences.values())
        ),
        "signature_distinct_annotations": {
            signature: len(annotation_ids)
            for signature, annotation_ids in sorted(signature_annotations.items())
        },
        "target_windows_with_empty_g_cons": target_windows_with_empty_g_cons,
        "occurrences_with_empty_g_cons": occurrences_with_empty_g_cons,
        "workbook_directions": {
            str(workbook): _counter_payload(counter)
            for workbook, counter in sorted(workbook_directions.items())
        },
        "worksheet_role_directions": {
            role: _counter_payload(counter)
            for role, counter in sorted(worksheet_role_directions.items())
        },
    }




def aggregate_empty_g_cons_boundary_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
    sign_values: Mapping[int, str],
    sign_emen: Mapping[int, str],
    sign_cert: Mapping[int, str],
    sign_alt: Mapping[int, str],
) -> dict[str, object]:
    """Examine CUC zero-consonant word extents in exact-boundary diagnostics.

    Presence of a sign/editorial feature is only a structural observation, not
    proof that an empty CUC word represents an ignorable lexical token.
    Return counts and generic buckets only, never actual features or node IDs.
    """

    annotation_by_id = {a.annotation_id: a for a in source.annotations}
    if len(annotation_by_id) != len(source.annotations):
        raise ValueError("duplicate annotation id in empty-g_cons boundary research")

    field_maps: dict[str, Mapping[int, str]] = {
        "sign": sign_values,
        "emen": sign_emen,
        "cert": sign_cert,
        "alt": sign_alt,
    }
    all_empty_words = {
        word
        for word, value in index.word_g_cons.items()
        if nfc(value) == ""
    }

    # Real reviewed CUC word->slot extent must be available. An empty extent
    # is not a license to guess a zero-length sign or ignore the word.
    def require_slots(word: int) -> tuple[int, ...]:
        slots = index.word_slots.get(word)
        if not slots:
            raise ValueError("empty CUC g_cons word is missing sign extent")
        if len(slots) != len(set(slots)):
            raise ValueError("empty CUC g_cons word has repeated sign slots")
        return slots

    def feature_presence(words: set[int]) -> dict[str, int]:
        counts: Counter[str] = Counter()
        for word in words:
            slots = require_slots(word)
            for label, mapping in field_maps.items():
                if any(bool(mapping.get(slot)) for slot in slots):
                    counts[label] += 1
        return {key: counts[key] for key in sorted(field_maps)}

    all_slot_lengths: Counter[str] = Counter(
        str(len(require_slots(word))) for word in all_empty_words
    )
    all_presence = feature_presence(all_empty_words)

    occurrences_with_empty = 0
    windows_with_empty = 0
    window_empty_count: Counter[str] = Counter()
    empty_positions: Counter[str] = Counter()
    boundary_empty_words: set[int] = set()
    annotation_ids: set[str] = set()

    for alignment in alignments:
        annotation = annotation_by_id.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("unknown annotation in empty-g_cons boundary research")
        expression_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )
        if expression_class not in {"clean", "marker_only"}:
            continue
        candidates = headword_candidates(annotation.headword)
        if len(candidates) != 1:
            raise ValueError("clean/marker boundary expression has multiple candidates")
        _rule, tokens = candidates[0]

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            if occurrence.context_line_node not in index.line_words:
                raise ValueError("empty-g_cons boundary occurrence lacks indexed CUC line")

            spans = _token_boundary_spans(tokens, occurrence.context_line_node, index)
            occurrence_has_empty = False
            for span in spans:
                empty_nodes = [
                    (position, word)
                    for position, word in enumerate(span)
                    if word in all_empty_words
                ]
                if not empty_nodes:
                    continue

                windows_with_empty += 1
                occurrence_has_empty = True
                window_empty_count[str(len(empty_nodes))] += 1
                for position, word in empty_nodes:
                    require_slots(word)
                    boundary_empty_words.add(word)
                    if len(span) == 1:
                        bucket = "only"
                    elif position == 0:
                        bucket = "first"
                    elif position == len(span) - 1:
                        bucket = "last"
                    else:
                        bucket = "middle"
                    empty_positions[bucket] += 1

            if occurrence_has_empty:
                occurrences_with_empty += 1
                annotation_ids.add(annotation.annotation_id)

    return {
        "all_cuc_empty_words": len(all_empty_words),
        "all_empty_word_sign_slot_counts": _counter_payload(all_slot_lengths),
        "all_empty_word_feature_presence": all_presence,
        "occurrences_with_empty_g_cons": occurrences_with_empty,
        "target_windows_with_empty_g_cons": windows_with_empty,
        "distinct_burns_annotations": len(annotation_ids),
        "boundary_unique_cuc_empty_words": len(boundary_empty_words),
        "boundary_empty_word_sign_slot_counts": _counter_payload(Counter(
            str(len(require_slots(word))) for word in boundary_empty_words
        )),
        "boundary_empty_word_feature_presence": feature_presence(boundary_empty_words),
        "empty_word_window_positions": _counter_payload(empty_positions),
        "window_empty_word_counts": _counter_payload(window_empty_count),
    }


def _position_bucket(index: int, length: int) -> str:
    if index == 0:
        return "start"
    if index == length - 1:
        return "end"
    return "internal"


def _codepoint_label(char: str) -> str:
    return f"U+{ord(char):04X}"


def _one_edit_detail(source: str, target: str) -> tuple[str, str, str | None]:
    """Return (operation, codepoint/pair label, position) for distance-1 strings."""

    source = nfc(source)
    target = nfc(target)
    if _levenshtein_distance(source, target) != 1:
        raise ValueError("one-edit detail requires Levenshtein distance exactly 1")

    if len(source) == len(target):
        index = next(
            i for i, (left, right) in enumerate(zip(source, target, strict=True))
            if left != right
        )
        label = f"{_codepoint_label(source[index])}>{_codepoint_label(target[index])}"
        return "substitution", label, _position_bucket(index, len(source))

    if len(target) == len(source) + 1:
        indices = [
            index
            for index in range(len(target))
            if target[:index] + target[index + 1 :] == source
        ]
        if not indices:
            raise ValueError("distance-1 insertion has no valid edit index")
        chars = {target[index] for index in indices}
        if len(chars) != 1:
            raise ValueError("distance-1 insertion has inconsistent inserted code points")
        index = indices[0]
        label = _codepoint_label(target[index])
        position = (
            _position_bucket(index, len(target))
            if len(indices) == 1
            else "ambiguous"
        )
        return "insertion", label, position

    if len(source) == len(target) + 1:
        indices = [
            index
            for index in range(len(source))
            if source[:index] + source[index + 1 :] == target
        ]
        if not indices:
            raise ValueError("distance-1 deletion has no valid edit index")
        chars = {source[index] for index in indices}
        if len(chars) != 1:
            raise ValueError("distance-1 deletion has inconsistent deleted code points")
        index = indices[0]
        label = _codepoint_label(source[index])
        position = (
            _position_bucket(index, len(source))
            if len(indices) == 1
            else "ambiguous"
        )
        return "deletion", label, position

    raise ValueError("distance-1 strings have unsupported length difference")


def aggregate_one_edit_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Classify #81 unique one-edit residuals without exposing lexical strings."""

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in one-edit research")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for key, node in index.line_nodes.items():
        if node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[node] = key

    occurrences = 0
    ambiguous_distance1_candidates = 0
    operations: Counter[str] = Counter()
    substitution_pairs: Counter[str] = Counter()
    inserted_codepoints: Counter[str] = Counter()
    deleted_codepoints: Counter[str] = Counter()
    insertion_positions: Counter[str] = Counter()
    deletion_positions: Counter[str] = Counter()
    substitution_positions: Counter[str] = Counter()
    substitution_pair_positions: Counter[str] = Counter()
    insertion_codepoint_positions: Counter[str] = Counter()
    deletion_codepoint_positions: Counter[str] = Counter()
    confusion_annotations: dict[str, set[str]] = defaultdict(set)
    combining_mark_operations = 0
    annotation_occurrences: Counter[str] = Counter()
    workbook_operations: dict[int, Counter[str]] = defaultdict(Counter)
    worksheet_role_operations: dict[str, Counter[str]] = defaultdict(Counter)

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in one-edit research")

        syntax_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )
        if syntax_class not in {"clean", "marker_only"}:
            continue

        candidates = headword_candidates(annotation.headword)
        if len(candidates) != 1:
            raise ValueError("clean/marker one-edit residual has multiple production candidates")
        _rule, tokens = candidates[0]
        if len(tokens) != 1:
            continue
        token = tokens[0]

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("one-edit residual lacks indexed context line")

            if _neighbor_candidate_outcome(
                annotation=annotation,
                line_node=line_node,
                index=index,
                reverse_lines=reverse_lines,
            ) != "no_neighbor_match":
                continue
            if _token_boundary_spans(tokens, line_node, index):
                continue

            words = index.line_words[line_node]
            values = tuple(nfc(index.word_g_cons[word]) for word in words)

            containment = [
                value
                for value in values
                if value != token and token in value
            ]
            if len(containment) == 1:
                continue

            distances = [
                (_levenshtein_distance(token, value), value)
                for value in values
                if value != token
            ]
            if not distances:
                continue
            minimum = min(distance for distance, _value in distances)
            if minimum != 1:
                continue
            closest = [value for distance, value in distances if distance == 1]
            if len(closest) != 1:
                ambiguous_distance1_candidates += 1
                continue

            target = closest[0]
            operation, label, position = _one_edit_detail(token, target)
            occurrences += 1
            annotation_occurrences[annotation.annotation_id] += 1
            operations[operation] += 1
            workbook_operations[annotation.workbook_number][operation] += 1
            worksheet_role_operations[annotation.worksheet_role.value][operation] += 1

            if operation == "substitution":
                substitution_pairs[label] += 1
                assert position is not None
                substitution_positions[position] += 1
                substitution_pair_positions[f"{label}@{position}"] += 1
                confusion_annotations[f"substitution:{label}"].add(
                    annotation.annotation_id
                )
                source_label, target_label = label.split(">", 1)
                source_char = chr(int(source_label[2:], 16))
                target_char = chr(int(target_label[2:], 16))
                if unicodedata.combining(source_char) or unicodedata.combining(target_char):
                    combining_mark_operations += 1
            elif operation == "insertion":
                inserted_codepoints[label] += 1
                assert position is not None
                insertion_positions[position] += 1
                insertion_codepoint_positions[f"{label}@{position}"] += 1
                confusion_annotations[f"insertion:{label}"].add(
                    annotation.annotation_id
                )
                char = chr(int(label[2:], 16))
                if unicodedata.combining(char):
                    combining_mark_operations += 1
            elif operation == "deletion":
                deleted_codepoints[label] += 1
                assert position is not None
                deletion_positions[position] += 1
                deletion_codepoint_positions[f"{label}@{position}"] += 1
                confusion_annotations[f"deletion:{label}"].add(
                    annotation.annotation_id
                )
                char = chr(int(label[2:], 16))
                if unicodedata.combining(char):
                    combining_mark_operations += 1

    return {
        "occurrences": occurrences,
        "ambiguous_distance1_candidates": ambiguous_distance1_candidates,
        "operations": _counter_payload(operations),
        "substitution_pairs": _counter_payload(substitution_pairs),
        "substitution_positions": _counter_payload(substitution_positions),
        "substitution_pair_positions": _counter_payload(
            substitution_pair_positions
        ),
        "inserted_codepoints": _counter_payload(inserted_codepoints),
        "insertion_positions": _counter_payload(insertion_positions),
        "insertion_codepoint_positions": _counter_payload(
            insertion_codepoint_positions
        ),
        "deleted_codepoints": _counter_payload(deleted_codepoints),
        "deletion_positions": _counter_payload(deletion_positions),
        "deletion_codepoint_positions": _counter_payload(
            deletion_codepoint_positions
        ),
        "confusion_distinct_annotations": {
            key: len(annotation_ids)
            for key, annotation_ids in sorted(confusion_annotations.items())
        },
        "combining_mark_operations": combining_mark_operations,
        "distinct_annotations": len(annotation_occurrences),
        "annotation_occurrence_multiplicity": _counter_payload(
            Counter(annotation_occurrences.values())
        ),
        "workbook_operations": {
            str(workbook): _counter_payload(counter)
            for workbook, counter in sorted(workbook_operations.items())
        },
        "worksheet_role_operations": {
            role: _counter_payload(counter)
            for role, counter in sorted(worksheet_role_operations.items())
        },
    }


def aggregate_containment_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Measure #81 unique single-token containment without aligning by substring.

    Data are aggregated by structural shapes and code points only; no source
    strings, identifiers or CUC node numbers are included in the result.
    """

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in containment research")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for key, node in index.line_nodes.items():
        if node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[node] = key

    occurrences = 0
    ambiguous_containing_candidates = 0
    ambiguous_token_embeddings = 0
    side_classes: Counter[str] = Counter()
    left_lengths: Counter[str] = Counter()
    right_lengths: Counter[str] = Counter()
    left_codepoints: Counter[str] = Counter()
    right_codepoints: Counter[str] = Counter()
    annotations_per_codepoint: dict[str, set[str]] = defaultdict(set)
    annotation_occurrences: Counter[str] = Counter()
    workbook_sides: dict[int, Counter[str]] = defaultdict(Counter)
    worksheet_role_sides: dict[str, Counter[str]] = defaultdict(Counter)

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in containment research")
        syntax_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )
        if syntax_class not in {"clean", "marker_only"}:
            continue
        candidates = headword_candidates(annotation.headword)
        if len(candidates) != 1:
            raise ValueError("clean/marker containment has multiple production candidates")
        _rule, tokens = candidates[0]
        if len(tokens) != 1:
            continue
        token = tokens[0]

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("containment gap lacks indexed CUC line")
            if _neighbor_candidate_outcome(
                annotation=annotation,
                line_node=line_node,
                index=index,
                reverse_lines=reverse_lines,
            ) != "no_neighbor_match":
                continue
            if _token_boundary_spans(tokens, line_node, index):
                continue

            values = tuple(
                nfc(index.word_g_cons[word]) for word in index.line_words[line_node]
            )
            containing = [
                value for value in values if value != token and token in value
            ]
            if len(containing) > 1:
                ambiguous_containing_candidates += 1
                continue
            if len(containing) != 1:
                continue

            surface = containing[0]
            positions = [
                at
                for at in range(len(surface) - len(token) + 1)
                if surface.startswith(token, at)
            ]
            if not positions:
                raise AssertionError("containing CUC word has no Burns token placement")
            if len(positions) > 1:
                # A unique CUC word is not necessarily a unique token placement.
                # Do not invent prefix/suffix morphology from its first match.
                ambiguous_token_embeddings += 1
                left = right = ""
                side = "ambiguous_embedding"
            else:
                at = positions[0]
                left = surface[:at]
                right = surface[at + len(token):]
                if not left and not right:
                    raise AssertionError("unique containing candidate has no extra characters")
                if left and right:
                    side = "both"
                elif left:
                    side = "left_only"
                else:
                    side = "right_only"

            occurrences += 1
            annotation_occurrences[annotation.annotation_id] += 1
            side_classes[side] += 1
            workbook_sides[annotation.workbook_number][side] += 1
            worksheet_role_sides[annotation.worksheet_role.value][side] += 1
            if left:
                left_lengths[str(len(left))] += 1
                for ch in left:
                    label = f"U+{ord(ch):04X}"
                    left_codepoints[label] += 1
                    annotations_per_codepoint[f"left:{label}"].add(annotation.annotation_id)
            if right:
                right_lengths[str(len(right))] += 1
                for ch in right:
                    label = f"U+{ord(ch):04X}"
                    right_codepoints[label] += 1
                    annotations_per_codepoint[f"right:{label}"].add(annotation.annotation_id)

    return {
        "occurrences": occurrences,
        "ambiguous_containing_candidates": ambiguous_containing_candidates,
        "ambiguous_token_embeddings": ambiguous_token_embeddings,
        "side_classes": _counter_payload(side_classes),
        "left_extra_lengths": _counter_payload(left_lengths),
        "right_extra_lengths": _counter_payload(right_lengths),
        "left_extra_codepoints": _counter_payload(left_codepoints),
        "right_extra_codepoints": _counter_payload(right_codepoints),
        "distinct_annotations": len(annotation_occurrences),
        "annotation_occurrence_multiplicity": _counter_payload(
            Counter(annotation_occurrences.values())
        ),
        "extra_codepoint_distinct_annotations": {
            key: len(ids) for key, ids in sorted(annotations_per_codepoint.items())
        },
        "workbook_sides": {
            str(key): _counter_payload(value)
            for key, value in sorted(workbook_sides.items())
        },
        "worksheet_role_sides": {
            key: _counter_payload(value)
            for key, value in sorted(worksheet_role_sides.items())
        },
    }


def _multitoken_presence_mask(
    tokens: tuple[str, ...],
    values: tuple[str, ...],
) -> tuple[str, tuple[str, ...], tuple[str, ...]]:
    """Match each exact Burns token to one CUC word, ignoring lexical order.

    Consumed exact words are removed from near-match diagnostics. This is only
    a structural probe, not a new candidate alignment.
    """

    remaining = list(values)
    mask: list[str] = []
    missing: list[str] = []
    for token in tokens:
        try:
            position = remaining.index(token)
        except ValueError:
            mask.append("0")
            missing.append(token)
        else:
            mask.append("1")
            remaining.pop(position)
    return "".join(mask), tuple(missing), tuple(remaining)


def _missing_token_local_evidence(
    token: str,
    values: tuple[str, ...],
) -> str:
    """Diagnose (never align) one absent Burns token against a CUC line."""

    containing = [
        value for value in values if value != token and token in value
    ]
    if len(containing) > 1:
        return "ambiguous_containment"
    if len(containing) == 1:
        surface = containing[0]
        embeddings = sum(
            surface.startswith(token, offset)
            for offset in range(len(surface) - len(token) + 1)
        )
        if embeddings != 1:
            return "ambiguous_containment"
        return "unique_containment"

    distances = [
        _levenshtein_distance(token, value)
        for value in values
        if value != token
    ]
    if not distances or min(distances) != 1:
        return "none"
    return "unique_edit1" if distances.count(1) == 1 else "ambiguous_edit1"


def aggregate_multitoken_residual_research(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Aggregate #98 multi-token gap shapes; no lexical approximation is made.

    Only clean/marker HEADWORD_NOT_FOUND occurrences with two or more Burns
    tokens are included. Neighboring exact CUC lines and exact concatenated
    token-boundary windows take precedence. Output is aggregate-only.
    """

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in multi-token gap research")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for key, node in index.line_nodes.items():
        if node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[node] = key

    occurrences = 0
    syntax_classes: Counter[str] = Counter()
    classes: Counter[str] = Counter()
    masks: Counter[str] = Counter()
    exact_hit_order: Counter[str] = Counter()
    unmatched_counts: Counter[str] = Counter()
    local_evidence: Counter[str] = Counter()
    token_counts: Counter[str] = Counter()
    line_word_counts: Counter[str] = Counter()
    annotation_occurrences: Counter[str] = Counter()
    signature_annotations: dict[str, set[str]] = defaultdict(set)
    workbook_classes: dict[int, Counter[str]] = defaultdict(Counter)
    worksheet_role_classes: dict[str, Counter[str]] = defaultdict(Counter)
    # Hypotheses are source-safe diagnostics, not lexical matches. Keep
    # annotation identities only in memory so repeated cited lines do not
    # inflate the count of independent source evidence.
    one_missing_annotations: dict[str, Counter[str]] = defaultdict(Counter)
    one_missing_order: dict[str, Counter[str]] = defaultdict(Counter)
    one_missing_workbooks: dict[str, dict[int, set[str]]] = defaultdict(
        lambda: defaultdict(set)
    )
    # A cited out-of-order occurrence does not equal an independent Burns
    # annotation. Keep all source identities in memory, emit counts only.
    out_of_order_annotations: Counter[str] = Counter()
    out_of_order_classes: Counter[str] = Counter()
    out_of_order_class_annotations: dict[str, set[str]] = defaultdict(set)
    out_of_order_workbooks: dict[int, set[str]] = defaultdict(set)

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in multi-token research")
        syntax_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )
        if syntax_class not in {"clean", "marker_only"}:
            continue

        candidates = headword_candidates(annotation.headword)
        if len(candidates) != 1:
            raise ValueError("clean/marker multi-token gap has multiple production candidates")
        _rule, tokens = candidates[0]
        if len(tokens) < 2:
            continue

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("multi-token lexical gap lacks indexed CUC line")
            if _neighbor_candidate_outcome(
                annotation=annotation,
                line_node=line_node,
                index=index,
                reverse_lines=reverse_lines,
            ) != "no_neighbor_match":
                continue
            if _token_boundary_spans(tokens, line_node, index):
                continue

            values = tuple(
                nfc(index.word_g_cons[word])
                for word in index.line_words[line_node]
            )
            mask, missing, remaining = _multitoken_presence_mask(tokens, values)
            matched_count = mask.count("1")
            matched_tokens = tuple(
                token for token, present in zip(tokens, mask, strict=True)
                if present == "1"
            )
            if not matched_tokens:
                order = "no_exact_hits"
            elif _is_subsequence(matched_tokens, values):
                order = "in_order"
            else:
                order = "out_of_order"
            evidence = "none"

            if not missing:
                if _is_subsequence(tokens, values):
                    classification = "all_tokens_in_order_noncontiguous"
                else:
                    classification = "all_tokens_present_reordered"
            elif matched_count == 0:
                classification = "zero_exact_token_overlap"
            elif len(missing) == 1:
                evidence = _missing_token_local_evidence(missing[0], remaining)
                if evidence == "unique_containment":
                    classification = "one_missing_unique_containment"
                elif evidence == "unique_edit1":
                    classification = "one_missing_unique_edit1"
                elif evidence.startswith("ambiguous_"):
                    classification = "one_missing_ambiguous_local"
                else:
                    classification = "partial_exact_token_overlap"
            else:
                classification = "partial_exact_token_overlap"

            occurrences += 1
            annotation_occurrences[annotation.annotation_id] += 1
            syntax_classes[syntax_class] += 1
            classes[classification] += 1
            masks[mask] += 1
            exact_hit_order[order] += 1
            unmatched_counts[str(len(missing))] += 1
            if evidence != "none":
                local_evidence[evidence] += 1
            token_counts[str(len(tokens))] += 1
            line_word_counts[str(len(values))] += 1
            signature_annotations[f"{len(tokens)}:{mask}"].add(
                annotation.annotation_id
            )
            workbook_classes[annotation.workbook_number][classification] += 1
            worksheet_role_classes[annotation.worksheet_role.value][classification] += 1

            if order == "out_of_order":
                out_of_order_annotations[annotation.annotation_id] += 1
                out_of_order_classes[classification] += 1
                out_of_order_class_annotations[classification].add(
                    annotation.annotation_id
                )
                out_of_order_workbooks[annotation.workbook_number].add(
                    annotation.annotation_id
                )

            if classification in {
                "one_missing_unique_containment",
                "one_missing_unique_edit1",
            }:
                kind = (
                    "unique_containment"
                    if classification == "one_missing_unique_containment"
                    else "unique_edit1"
                )
                one_missing_annotations[kind][annotation.annotation_id] += 1
                one_missing_order[kind][order] += 1
                one_missing_workbooks[kind][annotation.workbook_number].add(
                    annotation.annotation_id
                )

    return {
        "occurrences": occurrences,
        "syntax_classes": _counter_payload(syntax_classes),
        "classes": _counter_payload(classes),
        "presence_masks": _counter_payload(masks),
        "exact_hit_order": _counter_payload(exact_hit_order),
        "out_of_order_research": {
            "occurrences": sum(out_of_order_annotations.values()),
            "distinct_annotations": len(out_of_order_annotations),
            "occurrences_per_annotation": _counter_payload(
                Counter(out_of_order_annotations.values())
            ),
            "classes": _counter_payload(out_of_order_classes),
            "class_distinct_annotations": {
                key: len(annotation_ids)
                for key, annotation_ids in sorted(
                    out_of_order_class_annotations.items()
                )
            },
            "annotations_in_multiple_classes": sum(
                count > 1
                for count in Counter(
                    annotation_id
                    for annotation_ids in out_of_order_class_annotations.values()
                    for annotation_id in annotation_ids
                ).values()
            ),
            "workbook_distinct_annotations": {
                str(workbook): len(annotation_ids)
                for workbook, annotation_ids in sorted(
                    out_of_order_workbooks.items()
                )
            },
        },
        "unmatched_token_counts": _counter_payload(unmatched_counts),
        "one_missing_local_evidence": _counter_payload(local_evidence),
        # Group totals are not additive at the annotation level: one authored
        # Burns annotation can cite two lines yielding different candidate
        # classes. Publish a union count without exposing annotation IDs.
        "one_missing_hypothesis_union": {
            "occurrences": sum(
                sum(counts.values()) for counts in one_missing_annotations.values()
            ),
            "distinct_annotations": len(
                set(one_missing_annotations["unique_containment"])
                | set(one_missing_annotations["unique_edit1"])
            ),
            "annotations_in_both_classes": len(
                set(one_missing_annotations["unique_containment"])
                & set(one_missing_annotations["unique_edit1"])
            ),
        },
        "one_missing_hypotheses": {
            kind: {
                "occurrences": sum(annotation_counts.values()),
                "distinct_annotations": len(annotation_counts),
                "occurrences_per_annotation": _counter_payload(
                    Counter(annotation_counts.values())
                ),
                "exact_hit_order": _counter_payload(one_missing_order[kind]),
                "workbook_distinct_annotations": {
                    str(workbook): len(annotation_ids)
                    for workbook, annotation_ids in sorted(
                        one_missing_workbooks[kind].items()
                    )
                },
            }
            for kind in ("unique_containment", "unique_edit1")
            if (annotation_counts := one_missing_annotations[kind])
        },
        "burns_token_counts": _counter_payload(token_counts),
        "cuc_line_word_counts": _counter_payload(line_word_counts),
        "distinct_annotations": len(annotation_occurrences),
        "annotation_occurrence_multiplicity": _counter_payload(
            Counter(annotation_occurrences.values())
        ),
        "signature_distinct_annotations": {
            key: len(annotation_ids)
            for key, annotation_ids in sorted(signature_annotations.items())
        },
        "workbook_classes": {
            str(workbook): _counter_payload(counts)
            for workbook, counts in sorted(workbook_classes.items())
        },
        "worksheet_role_classes": {
            role: _counter_payload(counts)
            for role, counts in sorted(worksheet_role_classes.items())
        },
    }


def private_out_of_order_review(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Explicitly private cases for manual #114 source/edition adjudication.

    This result contains copyrighted Burns text, CUC words and precise
    locators. Never print it, store it in Git, or include it in CI logs.
    Exact-hit reordering is diagnostic and is never a lexical match.
    """

    annotations = {a.annotation_id: a for a in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in private out-of-order review")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for identity, line_node in index.line_nodes.items():
        if line_node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[line_node] = identity

    cases: list[dict[str, object]] = []
    annotation_ids: set[str] = set()
    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("unknown Burns annotation in private out-of-order review")
        syntax_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )
        if syntax_class not in {"clean", "marker_only"}:
            continue
        candidates = headword_candidates(annotation.headword)
        if len(candidates) != 1:
            raise ValueError("clean/marker multi-token review has multiple candidates")
        _rule, tokens = candidates[0]
        if len(tokens) < 2:
            continue

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("private out-of-order gap lacks indexed CUC line")
            if _neighbor_candidate_outcome(
                annotation=annotation, line_node=line_node, index=index,
                reverse_lines=reverse_lines,
            ) != "no_neighbor_match":
                continue
            if _token_boundary_spans(tokens, line_node, index):
                continue

            values = tuple(
                nfc(index.word_g_cons[word]) for word in index.line_words[line_node]
            )
            mask, _missing, _remaining = _multitoken_presence_mask(tokens, values)
            matched = tuple(
                token for token, present in zip(tokens, mask, strict=True)
                if present == "1"
            )
            if not matched or _is_subsequence(matched, values):
                continue

            annotation_ids.add(annotation.annotation_id)
            cases.append({
                "annotation_id": annotation.annotation_id,
                "occurrence_id": occurrence.occurrence_id,
                "workbook_number": annotation.workbook_number,
                "worksheet_id": annotation.worksheet_id,
                "source_row": annotation.first_source_row,
                "source_reference": annotation.references,
                "headword": annotation.headword,
                "burns_tokens": list(tokens),
                "target": {
                    "tablet": occurrence.target.tablet,
                    "column": occurrence.target.column,
                    "line": occurrence.target.line,
                },
                "cuc_g_cons": list(values),
                "presence_mask": mask,
            })

    expected = aggregate_multitoken_residual_research(
        source=source, alignments=alignments, index=index,
    )["out_of_order_research"]
    if (len(cases) != expected["occurrences"]
            or len(annotation_ids) != expected["distinct_annotations"]):
        raise ValueError("private out-of-order selection differs from source-safe audit")
    return {
        "schema": "burns-private-out-of-order-v1",
        "occurrences": len(cases),
        "distinct_annotations": len(annotation_ids),
        "cases": cases,
    }

def private_one_missing_review(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Restricted #115 cases for local philological review, never public output.

    A one-edit or containment candidate is a diagnostic, not a lexical match.
    This payload includes restricted words, reference strings and case IDs:
    only use it with the explicitly requested private 0600 file writer.
    """

    annotations = {a.annotation_id: a for a in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in private one-missing review")

    reverse_lines: dict[int, tuple[str, str, int]] = {}
    for identity, line_node in index.line_nodes.items():
        if line_node in reverse_lines:
            raise ValueError("CUC line node has multiple structural identities")
        reverse_lines[line_node] = identity

    cases: list[dict[str, object]] = []
    class_annotations: dict[str, set[str]] = {
        "unique_containment": set(),
        "unique_edit1": set(),
    }
    class_counts: Counter[str] = Counter()
    class_orders: dict[str, Counter[str]] = defaultdict(Counter)

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("unknown Burns annotation in private one-missing review")
        syntax_class = str(
            classify_headword_expression(annotation.headword)["exclusive_class"]
        )
        if syntax_class not in {"clean", "marker_only"}:
            continue
        candidates = headword_candidates(annotation.headword)
        if len(candidates) != 1:
            raise ValueError("clean/marker one-missing review has multiple candidates")
        _rule, tokens = candidates[0]
        if len(tokens) < 2:
            continue

        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("private one-missing gap lacks indexed CUC line")
            if _neighbor_candidate_outcome(
                annotation=annotation, line_node=line_node, index=index,
                reverse_lines=reverse_lines,
            ) != "no_neighbor_match":
                continue
            if _token_boundary_spans(tokens, line_node, index):
                continue

            values = tuple(
                nfc(index.word_g_cons[word]) for word in index.line_words[line_node]
            )
            mask, missing, remaining = _multitoken_presence_mask(tokens, values)
            if len(missing) != 1 or "1" not in mask:
                continue
            token = missing[0]
            evidence = _missing_token_local_evidence(token, remaining)
            if evidence not in class_annotations:
                continue

            if evidence == "unique_containment":
                possible = tuple(
                    value for value in remaining if value != token and token in value
                )
            else:
                possible = tuple(
                    value for value in remaining
                    if value != token and _levenshtein_distance(token, value) == 1
                )
            # Never arbitrarily pick a word if a future helper change makes
            # "unique" disagree with actual unconsumed CUC candidates.
            if len(possible) != 1:
                raise ValueError("private candidate cardinality disagrees with aggregate")
            candidate = possible[0]
            exact_hits = tuple(
                word for word, present in zip(tokens, mask, strict=True)
                if present == "1"
            )
            order = "in_order" if _is_subsequence(exact_hits, values) else "out_of_order"

            class_counts[evidence] += 1
            class_orders[evidence][order] += 1
            class_annotations[evidence].add(annotation.annotation_id)
            cases.append({
                "annotation_id": annotation.annotation_id,
                "occurrence_id": occurrence.occurrence_id,
                "workbook_number": annotation.workbook_number,
                "worksheet_id": annotation.worksheet_id,
                "source_row": annotation.first_source_row,
                "source_reference": annotation.references,
                "headword": annotation.headword,
                "burns_tokens": list(tokens),
                "target": {
                    "tablet": occurrence.target.tablet,
                    "column": occurrence.target.column,
                    "line": occurrence.target.line,
                },
                "cuc_g_cons": list(values),
                "presence_mask": mask,
                "missing_token": token,
                "local_evidence": evidence,
                "cuc_candidate_g_cons": candidate,
                "exact_hit_order": order,
            })

    safe = aggregate_multitoken_residual_research(
        source=source, alignments=alignments, index=index,
    )
    union = safe["one_missing_hypothesis_union"]
    all_annotations = (
        class_annotations["unique_containment"] | class_annotations["unique_edit1"]
    )
    both = (
        class_annotations["unique_containment"] & class_annotations["unique_edit1"]
    )
    if (len(cases) != union["occurrences"]
            or len(all_annotations) != union["distinct_annotations"]
            or len(both) != union["annotations_in_both_classes"]):
        raise ValueError("private one-missing cases diverge from aggregate union")
    for kind in class_annotations:
        expected = safe["one_missing_hypotheses"].get(kind, {})
        if (class_counts[kind] != expected.get("occurrences", 0)
                or len(class_annotations[kind]) != expected.get("distinct_annotations", 0)
                or _counter_payload(class_orders[kind]) != expected.get("exact_hit_order", {})):
            raise ValueError("private one-missing class disagrees with aggregate")

    return {
        "schema": "burns-private-one-missing-v1",
        "occurrences": len(cases),
        "distinct_annotations": len(all_annotations),
        "annotations_in_both_classes": len(both),
        "class_occurrences": _counter_payload(class_counts),
        "class_distinct_annotations": {
            kind: len(ids) for kind, ids in class_annotations.items()
        },
        "cases": cases,
    }


def aggregate_lexical_gap_stats(
    *,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
    index: ReviewedCucIndex,
) -> dict[str, object]:
    """Characterize HEADWORD_NOT_FOUND structurally without source strings."""

    annotations = {item.annotation_id: item for item in source.annotations}
    if len(annotations) != len(source.annotations):
        raise ValueError("duplicate annotation id in lexical-gap audit source")

    occurrence_count = 0
    headword_token_counts: Counter[int] = Counter()
    line_word_counts: Counter[int] = Counter()
    overlap_counts: Counter[str] = Counter()
    prefix_candidates: Counter[str] = Counter()
    suffix_candidates: Counter[str] = Counter()
    contains_candidates: Counter[str] = Counter()

    for alignment in alignments:
        annotation = annotations.get(alignment.annotation_id)
        if annotation is None:
            raise ValueError("alignment references unknown annotation in lexical-gap audit")
        for occurrence in alignment.occurrences:
            if occurrence.reason is not BurnsAlignmentReason.HEADWORD_NOT_FOUND:
                continue
            line_node = occurrence.context_line_node
            if line_node is None or line_node not in index.line_words:
                raise ValueError("HEADWORD_NOT_FOUND occurrence lacks indexed context line")
            words = index.line_words[line_node]
            try:
                values = tuple(index.word_g_cons[word] for word in words)
            except KeyError as exc:
                raise ValueError("lexical-gap audit line references word without g_cons") from exc

            tokens = _headword_tokens(annotation.headword)
            occurrence_count += 1
            headword_token_counts[len(tokens)] += 1
            line_word_counts[len(values)] += 1

            wanted = Counter(tokens)
            available = Counter(values)
            exact_hits = sum(min(count, available[token]) for token, count in wanted.items())
            if exact_hits == 0:
                overlap_counts["none"] += 1
            elif exact_hits == sum(wanted.values()):
                overlap_counts["all_present_noncontiguous_or_reordered"] += 1
            else:
                overlap_counts["partial"] += 1

            if len(tokens) == 1:
                token = tokens[0]
                prefix = sum(value != token and value.startswith(token) for value in values)
                suffix = sum(value != token and value.endswith(token) for value in values)
                contains = sum(value != token and token in value for value in values)
                prefix_candidates[_candidate_count_bucket(prefix)] += 1
                suffix_candidates[_candidate_count_bucket(suffix)] += 1
                contains_candidates[_candidate_count_bucket(contains)] += 1

    return {
        "occurrences": occurrence_count,
        "headword_token_counts": _counter_payload(headword_token_counts),
        "line_word_counts": _counter_payload(line_word_counts),
        "exact_token_overlap": _counter_payload(overlap_counts),
        "single_token_prefix_candidates": _counter_payload(prefix_candidates),
        "single_token_suffix_candidates": _counter_payload(suffix_candidates),
        "single_token_contains_candidates": _counter_payload(contains_candidates),
    }


def aggregate_alignment_stats(
    *,
    file_count: int,
    source: NormalizedBurnsSource,
    alignments: tuple[BurnsAnnotationAlignment, ...],
) -> dict[str, object]:
    """Return source-safe aggregate statistics from completed alignments."""

    annotation_dispositions: Counter[str] = Counter()
    reference_statuses: Counter[str] = Counter()
    reference_failure_reasons: Counter[str] = Counter()
    reference_failure_shapes: Counter[str] = Counter()
    occurrence_dispositions: Counter[str] = Counter()
    occurrence_reasons: Counter[str] = Counter()
    anchor_kinds: Counter[str] = Counter()
    word_span_lengths: Counter[int] = Counter()
    node_annotations: dict[int, set[str]] = defaultdict(set)

    for alignment in alignments:
        annotation_dispositions[alignment.disposition.value] += 1
        reference_statuses[alignment.parsed_reference.status.value] += 1
        if alignment.reason is BurnsAlignmentReason.REFERENCE_PARSE_FAILED:
            reason = alignment.parsed_reference.reason.value
            reference_failure_reasons[reason] += 1
            reference_failure_shapes[
                f"{reason}|ktu={_source_safe_shape(alignment.parsed_reference.original_ktu)}"
                f"|ref={_source_safe_shape(alignment.parsed_reference.original_reference)}"
            ] += 1
        for occurrence in alignment.occurrences:
            occurrence_dispositions[occurrence.disposition.value] += 1
            occurrence_reasons[occurrence.reason.value] += 1
            if occurrence.anchor_kind is not None:
                anchor_kinds[occurrence.anchor_kind.value] += 1
            if occurrence.anchor_kind is BurnsAnchorKind.WORD_SPAN:
                word_span_lengths[len(occurrence.anchor_nodes)] += 1
            for node in occurrence.anchor_nodes:
                node_annotations[node].add(alignment.annotation_id)

    annotation_multiplicities = tuple(len(ids) for ids in node_annotations.values())
    return {
        "source": {
            "files": file_count,
            "records": len(source.records),
            "annotations": len(source.annotations),
        },
        "annotation_dispositions": _counter_payload(annotation_dispositions),
        "reference_statuses": _counter_payload(reference_statuses),
        "reference_failure_reasons": _counter_payload(reference_failure_reasons),
        "reference_failure_shapes": _counter_payload(reference_failure_shapes),
        "occurrence_dispositions": _counter_payload(occurrence_dispositions),
        "occurrence_reasons": _counter_payload(occurrence_reasons),
        "anchor_kinds": _counter_payload(anchor_kinds),
        "word_span_lengths": _counter_payload(word_span_lengths),
        "selected_anchor_node_multiplicity": {
            "nodes_with_multiple_annotations": sum(
                1 for count in annotation_multiplicities if count > 1
            ),
            "max_annotations_per_node": max(annotation_multiplicities, default=0),
        },
    }


def aggregate_cuc_migration(
    *,
    baseline: tuple[BurnsAnnotationAlignment, ...],
    candidate: tuple[BurnsAnnotationAlignment, ...],
    baseline_index: ReviewedCucIndex,
    candidate_index: ReviewedCucIndex,
) -> dict[str, object]:
    """Compare one source across parents without exporting source or node identities.

    Retention is counted by source occurrence ID. A matching address, token
    sequence and word position is structural evidence, not proof of unchanged
    editorial readings. Empty g_cons words are never skipped by the aligner.
    """

    def inventories(alignments):
        annotations = {}
        occurrences = {}
        for annotation in alignments:
            if annotation.annotation_id in annotations:
                raise ValueError("duplicate annotation identity in migration audit")
            annotations[annotation.annotation_id] = annotation
            parsed = annotation.parsed_reference
            if parsed.status is not BurnsReferenceStatus.PARSED:
                if annotation.occurrences:
                    raise ValueError("unparsed annotation has occurrence identity")
                continue
            by_ordinal = {row.target_ordinal: row for row in annotation.occurrences}
            if len(by_ordinal) != len(annotation.occurrences):
                raise ValueError("duplicate occurrence identity in migration audit")
            missing_tablet = (
                annotation.disposition is BurnsAlignmentDisposition.OUT_OF_CUC
                and annotation.reason is BurnsAlignmentReason.TABLET_NOT_IN_CUC
            )
            # The production aligner suppresses all occurrence rows for an
            # out-of-CUC annotation. Its parsed source targets still exist.
            # Compare those targets without inventing an anchor or match.
            expected_ordinals = set() if missing_tablet else set(range(len(parsed.targets)))
            if set(by_ordinal) != expected_ordinals:
                raise ValueError("parsed target/occurrence identity inventory differs")
            for ordinal, target in enumerate(parsed.targets):
                key = _occurrence_id(annotation.annotation_id, ordinal, target)
                occurrence = by_ordinal.get(ordinal)
                if occurrence is not None and (
                    occurrence.occurrence_id != key or occurrence.target != target
                ):
                    raise ValueError("occurrence source identity differs from parsed target")
                if key in occurrences:
                    raise ValueError("duplicate occurrence identity in migration audit")
                occurrences[key] = (annotation.annotation_id, ordinal, target, occurrence, annotation)
        return annotations, occurrences

    old_annotations, old_occurrences = inventories(baseline)
    new_annotations, new_occurrences = inventories(candidate)
    if old_annotations.keys() != new_annotations.keys():
        raise ValueError("annotation identity inventory changed between CUC parents")
    if old_occurrences.keys() != new_occurrences.keys():
        raise ValueError("occurrence identity inventory changed between CUC parents")

    def status(value):
        return f"{value.disposition.value}:{value.reason.value}"

    def exact(value):
        return (
            value is not None
            and value.disposition is BurnsAlignmentDisposition.ALIGNED
            and value.confidence is BurnsAlignmentConfidence.EXACT_LEXICAL
            and value.anchor_kind is BurnsAnchorKind.WORD_SPAN
        )

    def identity(index):
        parent = index.compatibility
        if parent is None:
            return None
        return {
            "repository": parent.repository, "version": parent.version,
            "commit": parent.commit, "manifest_sha256": parent.manifest_sha256,
        }

    def anchor(value, index, addresses):
        line_node = value.context_line_node
        span = value.anchor_nodes
        if line_node not in addresses or not span:
            raise ValueError("exact occurrence has invalid anchor identity")
        line_words = index.line_words[line_node]
        positions = tuple(line_words.index(word) for word in span)
        if positions != tuple(range(positions[0], positions[0] + len(span))):
            raise ValueError("exact occurrence has noncontiguous anchor identity")
        return (
            addresses[line_node],
            tuple(nfc(index.word_g_cons[word]) for word in span),
            positions,
        )

    annotation_transitions: Counter[str] = Counter()
    for key, old in old_annotations.items():
        new = new_annotations[key]
        if old.record_ids != new.record_ids or old.parsed_reference != new.parsed_reference:
            raise ValueError("annotation source identity changed between CUC parents")
        annotation_transitions[f"{status(old)}->{status(new)}"] += 1

    old_addresses = {node: address for address, node in baseline_index.line_nodes.items()}
    new_addresses = {node: address for address, node in candidate_index.line_nodes.items()}
    occurrence_transitions: Counter[str] = Counter()
    exact_counts = dict(baseline=0, candidate=0, retained=0, lost=0, gained=0)
    anchor_counts = dict(
        same_section_tokens_and_word_positions=0,
        same_section_and_tokens_shifted_position=0,
        different_section_or_tokens=0,
    )
    for key, (old_annotation, old_ordinal, old_target, old, old_summary) in old_occurrences.items():
        new_annotation, new_ordinal, new_target, new, new_summary = new_occurrences[key]
        if (old_annotation, old_ordinal, old_target) != (
            new_annotation, new_ordinal, new_target
        ):
            raise ValueError("occurrence source identity changed between CUC parents")
        old_exact, new_exact = exact(old), exact(new)
        old_status = "exact_lexical" if old_exact else status(old if old is not None else old_summary)
        new_status = "exact_lexical" if new_exact else status(new if new is not None else new_summary)
        occurrence_transitions[f"{old_status}->{new_status}"] += 1
        exact_counts["baseline"] += int(old_exact)
        exact_counts["candidate"] += int(new_exact)
        if old_exact and new_exact:
            exact_counts["retained"] += 1
            old_anchor = anchor(old, baseline_index, old_addresses)
            new_anchor = anchor(new, candidate_index, new_addresses)
            if old_anchor == new_anchor:
                anchor_counts["same_section_tokens_and_word_positions"] += 1
            elif old_anchor[:2] == new_anchor[:2]:
                anchor_counts["same_section_and_tokens_shifted_position"] += 1
            else:
                anchor_counts["different_section_or_tokens"] += 1
        elif old_exact:
            exact_counts["lost"] += 1
        elif new_exact:
            exact_counts["gained"] += 1

    return {
        "baseline_parent": identity(baseline_index),
        "candidate_parent": identity(candidate_index),
        "annotations": len(old_annotations),
        "occurrences": len(old_occurrences),
        "annotation_transitions": _counter_payload(annotation_transitions),
        "occurrence_transitions": _counter_payload(occurrence_transitions),
        "exact_lexical": exact_counts,
        "retained_anchor_comparison": anchor_counts,
    }


def _write_private_report(path: Path, payload: str) -> None:
    """Atomically publish an explicitly requested local report as owner-only."""

    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    staged: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            staged = handle.name
            os.chmod(staged, 0o600)
            handle.write(payload)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(staged, path)
        staged = None
        os.chmod(path, 0o600)
    finally:
        if staged is not None:
            try:
                os.unlink(staged)
            except FileNotFoundError:
                pass


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Audit Burns→CUC alignment; stdout is aggregate-only by default."
    )
    parser.add_argument(
        "--cuc",
        required=True,
        type=Path,
        help="path to the reviewed CUC 0.2.8 Text-Fabric directory",
    )
    parser.add_argument(
        "--compare-cuc-040",
        type=Path,
        help="compare against the exact published CUC 0.4.0 (aggregate audit only)",
    )
    parser.add_argument(
        "--workbooks",
        type=Path,
        help="local Workbooks directory; omit to fetch/verify the pinned deposit",
    )
    parser.add_argument(
        "--report",
        type=Path,
        help="explicit local path for the full Burns-derived alignment report",
    )
    parser.add_argument(
        "--research-multitoken",
        action="store_true",
        help="include aggregate-only multi-token residual research in stdout",
    )
    parser.add_argument(
        "--private-out-of-order",
        type=Path,
        help="explicit local 0600 JSON path for private out-of-order case review",
    )
    parser.add_argument(
        "--private-one-missing",
        type=Path,
        help="explicit local 0600 JSON path for private one-missing source cases",
    )
    args = parser.parse_args(argv)

    workbooks_path = (
        args.workbooks.expanduser()
        if args.workbooks is not None
        else WORKBOOKS.path(ROOT)
    )
    # Both explicitly requested private reports must preserve the inputs.
    # Resolve aliases before comparing, and reject colliding report names
    # before loading/parsing the source or publishing either file.
    destinations = tuple(
        path.expanduser().resolve()
        for path in (args.report, args.private_out_of_order, args.private_one_missing)
        if path is not None
    )
    if len(destinations) != len(set(destinations)):
        raise ValueError("private report options resolve to the same destination")
    if destinations:
        input_roots = [ROOT, workbooks_path, args.cuc.expanduser()]
        if args.compare_cuc_040 is not None:
            input_roots.append(args.compare_cuc_040.expanduser())
        protected_roots = tuple(root.resolve() for root in input_roots)
        if any(
            destination.is_relative_to(root)
            for destination in destinations
            for root in protected_roots
        ):
            raise ValueError(
                "private audit report output overlaps software or source input tree"
            )
    # Resolve and validate output paths before any optional source download.
    if args.workbooks is None:
        workbooks_path = ensure(WORKBOOKS, root=ROOT)
    workbook_source = load_pdf_directory(workbooks_path)
    normalized = normalize_workbook_records(workbook_source.records)
    index = build_reviewed_cuc_index(args.cuc.expanduser())
    alignments = align_burns_source(normalized, index)

    stats = aggregate_alignment_stats(
        file_count=len(workbook_source.files),
        source=normalized,
        alignments=alignments,
    )
    if args.compare_cuc_040 is not None:
        candidate_index = build_cuc_040_index(args.compare_cuc_040.expanduser())
        candidate_alignments = align_burns_source(normalized, candidate_index)
        stats["cuc_migration"] = aggregate_cuc_migration(
            baseline=alignments, candidate=candidate_alignments,
            baseline_index=index, candidate_index=candidate_index,
        )
    if args.research_multitoken:
        stats["multitoken_residual_research"] = aggregate_multitoken_residual_research(
            source=normalized, alignments=alignments, index=index,
        )
    print(
        json.dumps(
            stats,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )

    if args.report is not None:
        _write_private_report(
            args.report,
            alignment_report_json(normalized, alignments, index),
        )
    if args.private_out_of_order is not None:
        _write_private_report(
            args.private_out_of_order,
            json.dumps(
                private_out_of_order_review(
                    source=normalized, alignments=alignments, index=index,
                ),
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ),
        )
    if args.private_one_missing is not None:
        _write_private_report(
            args.private_one_missing,
            json.dumps(
                private_one_missing_review(
                    source=normalized, alignments=alignments, index=index,
                ),
                ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            ),
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
