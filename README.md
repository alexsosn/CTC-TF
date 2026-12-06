# CTC-TF / ugarit-context-parsing

> Agent work selection and researcher acceptance are governed by [PRODUCT_GOALS.md](PRODUCT_GOALS.md); source/licensing and correctness requirements remain mandatory.

Local extraction and Text-Fabric materialization of Duncan Coe Burns's cultic-vocabulary **Workbooks**. The workbooks yield per-worksheet CSV files; the thesis Appendix has a separate KTU findspot table. The primary Text-Fabric product is a **feature-only module over the existing Copenhagen Ugaritic Corpus (CUC) warp**: Burns adds queryable node/edge features on existing CUC words/tablets, never new nodes and never replacement `otype.tf`/`oslots.tf`. No generated Burns corpus is distributed here.

Current development support: **CPython 3.12–3.15** (3.14 is the local default and the reviewed-CUC feature-module integration target). The full test matrix includes 3.12, 3.13, 3.14 and 3.15. Previously published immutable tags retain their own historical packaging metadata.

## Source and extraction

Burns, Duncan Coe (2003), *Contents, texts and contexts: a contextualist approach to the Ugaritic texts and their cultic vocabulary*, PhD thesis, University of Sheffield: <https://etheses.whiterose.ac.uk/id/eprint/15038/>.

- `scripts/parse_workbooks_to_csv.py` extracts 45 worksheets to CSV.
- `scripts/parse_appendix_to_csv.py` extracts the separate KTU catalogue to `output/appendix.csv` (requires Poppler `pdftotext`).
- `scripts/sources.py` downloads the two source deposits and checks pinned SHA-256 fingerprints.
- `output/README.md` documents the extraction columns, transcription repair and corrections.
- `CONTEXTUALIST_APPROACH.md` explains Burns's method and interpretation of the labels.

```bash
uv run --no-project scripts/parse_workbooks_to_csv.py
uv run --no-project scripts/parse_appendix_to_csv.py
```

The parsers can download source material if absent. For offline input use `--no-download` or `--input`. Large `Workbooks/`, `Appendix.pdf`, thesis volumes, CSVs, and generated TF outputs are excluded from git. Materialization itself has no source-download fallback.

## Feature-only module over reviewed CUC

### Native materialization with published CUC 0.4.0

For new research use the CUC release [v0.4.0](https://github.com/DT-UCPH/cuc/releases/tag/v0.4.0),
commit `4ae4c9312a161e938c9173c718d359d84721ca8c`. With your local licensed
Workbook CSVs already extracted into `output/`, use a fresh output directory:

```bash
(
  set -eu
  python -m pip install .
  CUC_DIR="$HOME/data/cuc-040"
  BURNS_MODULE="$HOME/data/burns-feature-module-040"
  CUC_TF="$CUC_DIR/tf/0.4.0"
  mkdir -p "$HOME/data"
  test ! -e "$CUC_DIR"
  git clone --filter=blob:none --no-checkout https://github.com/DT-UCPH/cuc.git "$CUC_DIR"
  git -C "$CUC_DIR" checkout --detach 4ae4c9312a161e938c9173c718d359d84721ca8c
  test "$(git -C "$CUC_DIR" rev-parse HEAD)" = "4ae4c9312a161e938c9173c718d359d84721ca8c"
  test ! -e "$BURNS_MODULE"
  ugarit-context-parsing module output --input-format csv \
    --cuc "$CUC_TF" --output "$BURNS_MODULE"
)
```

The native `module` command selects the parent by exact warp bytes and checks
all required file fingerprints, never the directory name. Load the new output
only with this CUC 0.4.0 parent. Do not copy old Burns node IDs or combine a
0.2.8 overlay with 0.4.0. The v3 feature metadata and local report identify
the exact parent; no new nodes or warp are emitted. The same command still
supports the exact 0.2.8 parent below. The legacy `module-v1` path remains
0.2.8-only. Catalogue aliases and RIH alternate names are not new inferred
Burns reference mappings.

To compare alignment coverage across the two parents without producing a
module, use the same local PDF Workbooks:

```bash
python scripts/audit_burns_alignment.py --workbooks /path/to/Workbooks \
  --cuc /path/to/cuc-028/tf/0.2.8 \
  --compare-cuc-040 /path/to/cuc-040/tf/0.4.0
```

The added `cuc_migration` object is aggregate-only. Its target count includes
parsed source references previously suppressed because their tablets were
absent. Retained exact matches are compared by section, ordered tokens and
word positions, not by numeric node IDs. This is a structural diagnostic,
not proof of unchanged editorial readings. Private report flags continue to
refer to the baseline. The catalog-managed Agora producer retains its reviewed
0.2.8 binding until the separate registry/producer qualification is complete.

### Quickstart with the exact reviewed CUC

From this software checkout, after extracting licensed Burns Workbooks CSVs
into the user-local `output/` directory, explicitly obtain the exact reviewed
CUC commit. Both the CUC checkout and generated Burns TF module are placed
**outside this Git repository**, avoiding accidental staging or redistribution
of external corpus data. The Git clone is a user-initiated download; the
converter itself does not download CUC.

```bash
(
  set -eu
  python -m pip install .
  CUC_DIR="$HOME/data/cuc-reviewed"
  BURNS_MODULE="$HOME/data/burns-feature-module"
  CUC_TF="$CUC_DIR/tf/0.2.8"
  mkdir -p "$HOME/data"
  test ! -e "$CUC_DIR"
  git clone --filter=blob:none --no-checkout https://github.com/DT-UCPH/cuc.git "$CUC_DIR"
  git -C "$CUC_DIR" checkout --detach ad69400f5446e1c8217af01659c7c10ab00c015b
  test "$(git -C "$CUC_DIR" rev-parse HEAD)" = "ad69400f5446e1c8217af01659c7c10ab00c015b"
  test -f "$CUC_TF/otype.tf"
  test ! -e "$BURNS_MODULE"
  ugarit-context-parsing module output \
    --input-format csv \
    --cuc "$CUC_TF" \
    --output "$BURNS_MODULE"
)
```

The commands abort on a failed checkout, commit identity check or publication;
the parent CUC file fingerprints independently reject modified/incompatible
data. Burns CSVs and generated modules remain **user-local** and subject to
the Workbooks' licensing restrictions. This is the **native** path, with a
user-managed CUC checkout. Agora also offers an opt-in, catalog-managed
local materialization command after separate approval of its pinned
third-party producer; see *Agora status* below. Neither workflow
automatically acquires restricted Workbooks.

### Alternative: an existing reviewed CUC checkout

If you already have the exact fingerprint-compatible CUC TF directory elsewhere,
pass its path directly instead of cloning a second copy:

```bash
python -m pip install .
ugarit-context-parsing module output \
  --input-format csv \
  --cuc /path/to/cuc/tf/0.2.8 \
  --output /new/path/burns-module
```

PDF input uses the same normalization/alignment path:

```bash
ugarit-context-parsing module Workbooks \
  --input-format pdf \
  --cuc /path/to/cuc/tf/0.2.8 \
  --output /another/new/path/burns-module
```

The exact reviewed dependency is `DT-UCPH/cuc@ad69400f5446e1c8217af01659c7c10ab00c015b`, `tf/0.2.8`. Required CUC files are fingerprinted before materialization. CUC is not copied, downloaded, or redistributed by the module command.

The generated directory is a real Text-Fabric **module/weft**. It contains Burns node/edge features and a local report, but **no `otype.tf`, `oslots.tf`, or replacement `otext.tf`**. Loading the module therefore leaves the CUC slot/node universe and warp unchanged:

```python
from tf.fabric import Fabric

api = Fabric(
    locations=["/path/to/cuc/tf/0.2.8", "/new/path/burns-module"],
    modules=[""],
    silent="deep",
).loadAll(silent="deep")
assert api is not None
```

### Exact lexical occurrences: deterministic lanes

Burns occurrences that have an exact lexical CUC word span are stored on the **first existing CUC word** of that span. Multiple independent Burns occurrences starting at the same word use deterministic lane-numbered feature families:

- `burns_occurrence_id_N`
- `burns_annotation_id_N`
- `burns_headword_N`
- `burns_match_rule_N` (`literal`, `parenthesis_core`, `parenthesis_core_opaque_group`, `slash_left`, or `slash_right`)
- `burns_root_N` when supplied
- `burns_category_N`
- `burns_semantic_status_N`
- `burns_worksheet_role_N`
- `burns_section_N`
- `burns_span_length_N`
- edge `burns_span_N` from the carrier to subsequent CUC words in a multiword span.

The carrier itself is the implicit first span member. A one-word occurrence has `burns_span_length_N=1` and no outgoing span edge. This avoids both invented annotation nodes and the false claim that a multiword phrase label is a lexical property of every member token.

Example queries:

```python
# One specific lane.
divine = tuple(api.S.search(
    "word burns_category_1=divine_name",
    silent="deep",
))

# Multiword members for lane-1 divine-name occurrences.
spans = tuple(api.S.search(
    """s:word burns_category_1=divine_name
m:word
s -burns_span_1> m""",
    silent="deep",
))
```

Lane count is derived from the supplied exact alignments rather than hard-coded. On the current pinned real-source audit, 7,402 exact lexical occurrences occupy 5,909 start words. Lane-depth distribution is 4,837 starts at depth 1, 724 at depth 2, 303 at depth 3, 30 at depth 4, 2 at depth 5, and 13 at depth 6. Consumers must inspect the feature inventory/report rather than hard-code a maximum.

The all-lanes helper is included in software version **v0.3.1**.
See [v0.3.1 release notes](docs/releases/v0.3.1.md) for the install,
query, licensing and manual-publication contract. The latest published tag
remains verifiable on [GitHub Releases](https://github.com/alexsosn/CTC-TF/releases).

For a read-only Python helper that discovers **every lane**, preserves distinct
occurrences on shared carrier words, and reconstructs multiword spans, see the
[researcher query guide](docs/feature-only-module.md#researcher-api-query-all-exact-occurrences-not-just-lane-1).
The one-lane examples above are illustrative, not exhaustive occurrence counts.

`burns_headword_N` is the source headword label, **not** a verified lemma. `burns_match_rule_N` records which exact candidate rule produced the published span, so non-literal recovery remains queryable provenance rather than an invisible normalization. The matcher now interprets narrowly evidenced headword-expression classes: one balanced non-nested parenthesized group contributes the exact **core with that group omitted**; one token-internal slash contributes exact left/right alternatives; and bracket/slash markup that lies wholly inside an already-omitted parenthesized group may remain opaque because none of its characters enter the lexical anchor. This raises the pinned real-source exact count from 4,357 to 7,402. Another 1,841 resolved-line occurrences still have no exact lexical span, and 276 have multiple exact candidate spans; those remain in the local alignment report and are **not** emitted as lexical features on line/tablet nodes. Square brackets that survive into the lexical core are still not stripped: the current real data supplied no supported exact case that would justify a restoration-aware `emen` rule.

### Source-safe local alignment research

To inspect aggregate multi-token lexical-gap diagnostics on **local PDF Workbooks**
against the exact reviewed CUC without exporting individual Burns headwords
or CUC line locators, run from the software checkout:

```bash
python scripts/audit_burns_alignment.py \
  --workbooks /path/to/local/Workbooks \
  --cuc /path/to/cuc/tf/0.2.8 \
  --research-multitoken
```

The JSON output retains the usual alignment totals and additionally includes
`multitoken_residual_research`, with occurrence/independent-annotation counts,
exact-hit order and one-missing-token *diagnostic hypotheses*. The flag never
promotes containment/edit-distance candidates to lexical matches and creates
no TF nodes or module features. Without it, the output schema is unchanged.
An explicit `--workbooks` path avoids automatic source acquisition; this
script expects the original local **PDF worksheets**, not extracted CSVs.
The complete alignment report is written only when
`--report /private/path/report.json` is separately requested. All private
report options require destinations outside the software checkout, local
Workbooks and reviewed CUC input tree, and refuse paths that resolve to the
same file (including symlink aliases). Unsafe destinations fail before
any implicit Workbooks download. Owner-only reports remain local; do not
commit or redistribute their restricted source provenance.

### Private source-case adjudication for out-of-order words

The public aggregate report above identifies out-of-order exact-token residual
occurrences, but checking their Burns/CUC source forms requires a **restricted
local file**. Explicitly request it only on your own machine, with a
destination outside the software repository and both source directories:

```bash
python scripts/audit_burns_alignment.py \
  --workbooks /path/to/local/Workbooks \
  --cuc /path/to/cuc/tf/0.2.8 \
  --research-multitoken \
  --private-out-of-order "$HOME/data/burns-out-of-order-private.json"
```

`--private-out-of-order` writes a UTF-8 JSON file atomically with mode 0600
and rejects destinations inside the software checkout, Burns Workbooks or
reviewed CUC directory (including resolved symlink aliases). This preflight
check does not prevent malicious concurrent filesystem replacement. The file
contains the original Burns headword/tokens, annotation and occurrence
identities, reference/worksheet provenance, the resolved CUC citation, and
its ordered `g_cons` words for each case. Repeated citations remain separate
while the independent annotation count is deduplicated. Counts are checked
against the existing source-safe research aggregate. **This JSON contains
copyrighted source-derived text and exact locators: do not commit, share,
or upload it.** The command still prints aggregate-only JSON to stdout;
without this explicit flag no private case file is created. Inspect the
cases manually against their editions before proposing any new alignment rule.

### Private review of one-missing-token hypotheses

The `--research-multitoken` aggregate reports cases with exactly one
Burns token absent from the CUC line but one locally unique containing word
or edit-distance-1 word. These **diagnostic** candidates are not verified
morphology, substitutions, or lexical matches. To inspect the original
source forms on your own machine, explicitly request a restricted file:

```bash
python scripts/audit_burns_alignment.py \
  --workbooks /path/to/local/Workbooks \
  --cuc /path/to/cuc/tf/0.2.8 \
  --research-multitoken \
  --private-one-missing "$HOME/data/burns-one-missing-private.json"
```

The private `burns-private-one-missing-v1` JSON contains each eligible
citation's original Burns headword/tokens, worksheet and reference provenance,
CUC line `g_cons` words, the unconsumed local candidate and missing
token, exact-hit presence mask and ordered/out-of-order status. Duplicate
citations are preserved but independent Burns annotation counts are
deduplicated, including cross-class overlap. Counts are reconciled against
the aggregate. The 62 pinned-source **occurrences** (23 containment and
39 edit-1) are not 62 independently justified equivalences.

The file is created atomically with mode 0600 outside the checkout,
Workbooks and reviewed CUC roots, with symlink aliases resolved before writing.
The path preflight does not protect against malicious concurrent filesystem
replacement. The file contains restricted source strings, IDs and locators:
**keep it locally; never commit, upload, publish or share it.**
The default CLI writes no private report and prints only aggregates.
Manual philological/source-edition review is required before proposing
a narrowly scoped deterministic production rule.

### Tablet-scoped excavation observations

`burns_locus`, `burns_room`, `burns_point`, `burns_depth`, and `burns_disputed` may appear on an existing CUC `tablet` node only when all applicable Workbook observations consistently support that value. Conflicts/incomplete evidence remain in the local report. No fragment, line, word, or annotation node is invented for findspot data.

The local `burns-feature-module-report.json` stores source/alignment provenance, lane/span identities, CUC compatibility, and findspot audit information. Generated Burns-derived data remain user-local under the source terms.

The `module` command requires an **absent output path** and rejects output overlapping the source or CUC directory. It stages the complete feature module and publishes with an exclusive no-replace operation. Both `module` and `module-v1` reject a symlinked output directory **or any existing symlink component in its parent path**, including dangling links. Use a real non-symlinked path to the destination; on systems with symlinked temporary directories, this may require the underlying physical path. This safety check does not guarantee protection against hostile concurrent directory replacement. The experimental extended-warp `entities` CLI from the earlier #68/#69 design has been retired.

### Explicit v1 compatibility and rollback

The old **six JSON-valued features** are no longer the primary `module` output. Reproduce them only by requesting the explicit compatibility command:

```bash
ugarit-context-parsing module-v1 output \
  --input-format csv \
  --cuc /path/to/cuc/tf/0.2.8 \
  --output /path/to/legacy-burns-module
```

`module-v1` retains the previous `burns_annotations.tf`, `burns_annotation_ids.tf`, `burns_semantic_statuses.tf`, `burns_worksheet_roles.tf`, `burns_sections.tf`, `burns_headwords.tf` and `burns-module-report.json` schema. It accepts a new/empty output directory or replaces an existing **complete, report-identified v1 module** with exactly those six TF feature files; it refuses incomplete or unrecognized `*.tf` files, including arbitrary `burns_*.tf` names, rather than deleting them. Other non-TF files remain untouched. Treat v1 and the corrected lane schema as separate module versions; materialize them into separate directories and load only the one your consumer expects. To roll back, restore the original base + retained v1 output.

Like the primary `module` command, `module-v1` refuses an output directory equal to, nested under, or containing the user-local Burns source or reviewed CUC input tree. Keep the input trees and legacy output separate; the explicit compatibility flag does not authorize writing derived files into either input.

### Agora status

Agora #175 supports `cuc-burns` **local-module** consumption of the
feature-only Burns `feature-module` overlay attached to parent `cuc` on
existing CUC nodes. The old standalone
Burns row-slot materializers remain removed. Independently, merged Agora
PRs #238 and #240 add an **opt-in**, catalog-managed producer workflow:
`cuc-burns-csv` runs from user-local licensed Workbooks CSVs against the
separately managed, read-only CUC 0.2.8 parent in a required OS sandbox,
with network-denied producer execution (Bubblewrap on Linux or `sandbox-exec`
on macOS; Windows fails closed).
The registered, approved public CLI is
`python -m scripts.agora_compose_feature_module --module cuc-burns --source /absolute/path/to/burns-csv`.
From a local Agora checkout, inspect the immutable producer with
`python scripts/agora_install_materializer.py fetch cuc-burns`, then explicitly
approve third-party code installation using
`python scripts/agora_install_materializer.py install cuc-burns --approve-code-execution`
before running the composition command. Neither discovery nor composition
implicitly installs or approves third-party code.
See the [official Agora managed Burns guide](https://github.com/alexsosn/Agora/blob/main/wiki/guides/cuc-burns-managed.md)
for full installation, cache and Context-Fabric MCP loading instructions.

This local workflow performs **no automatic** Burns source acquisition
or materialization during corpus discovery; the producer never copies,
changes or publishes the CUC warp. GitHub v0.3.0 was published as a stable release on 12 October 2026, at
`ed6c7059803ff1adee057f5bd94d3ca661aac187`, with no corpus assets.
Agora's canonical `cuc-burns` registry now pins that same immutable released
producer revision (merged Agora PR #287). Its `release_tracking` policy is
`github-releases`, `stable`, `tag_prefix: v`: subsequent stable upstream
releases generate proposals for **review**, not automatic installation.
Release tracking is review-only. Existing local materializer installations
**do not automatically upgrade**, and third-party Python code still requires
explicit approval. The broader Agora #135 orchestration ticket remains open;
that does not mean the opt-in CLI is unavailable.

### Appendix scope

`output/appendix.csv` is a separate 11-column KTU catalogue, not a tenth lexical workbook, and is not silently mixed into the lexical module. The aggregate concordance audit finds 40 reviewed-CUC-mapped tablets with multiple RS numbers; all mapped Appendix findspot conflicts/incompleteness occur inside that set. A cross-source check found no disagreement between Appendix and the 823 tablet-field values the Workbooks policy would publish. No fragment nodes are created because reviewed CUC 0.2.8 supplies no fragment/RS identity mapping.

## License and attribution

### Software license

The repository software is licensed under the **MIT License** (`LICENSE`). It does not relicense Burns's source material, generated Burns-derived data, or CUC.

### Burns source material and generated artifacts

Burns's thesis/Workbooks are © Duncan Coe Burns (2003), available under **CC BY-NC-ND 2.5**. Generated CSV and TF are derived reformatting of those works. The NoDerivatives term is why the generated artifacts are deliberately local and excluded from git. **Do not redistribute** generated CSV/TF artifacts without permission from the copyright holder; obtain the licensed source independently and run the parser locally. The reviewed CUC base retains its own upstream license and is not bundled.
