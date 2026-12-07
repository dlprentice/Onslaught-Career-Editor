# Documentation standard — five fields, derived from what this repository already does, and mechanically enforced

Status: active — the header contract for tracked documentation
Last updated: 2026-11-28 (updated retired local `reverse-engineering/` examples to explicit historical provenance)
Summary: every tracked document declares whether it is live, how old its claim
is, and what it settles; a finding additionally declares whether its evidence is
MEASURED, SOURCE, INFERRED or UNKNOWN, and names its specimen when it quotes
shipped bytes. Enforced by [`tools/doc_header_check.py`](../tools/doc_header_check.py).

---

## The fields

Five fields, at most. Three apply to every hand-written document; two more apply
to findings. Each answers a question a reader actually has, and a field that
answers no question is not here.

| Field | Question it answers | Classes |
| --- | --- | --- |
| `Status:` | Is this live, or has it been superseded? | all |
| `Date:` / `Last updated:` | How old is this claim? | all |
| `Verdict:` / `Summary:` | What does it settle, so I can stop reading? | all |
| `Evidence:` | Is this measured, source-backed, inferred, or unknown? | FINDING |
| `Specimen:` | Which binary were these bytes read from? | FINDING, when it quotes a retail address |

They live in the **header block**: everything from the top of the file down to
the first `##` heading, within the first 60 lines. That is where a checker can
find them and where a reader already looks. Any of these decorations is
accepted, because all four are already in use:

```markdown
Status: active
> Status: active
- Status: active
> **Status:** active
```

A field's value may wrap onto following lines; it ends at the first blank line.
That is not a concession — the two strongest patterns here, the verdict
blockquote and the specimen declaration, both wrap in practice, and the SHA-256
routinely lands on the continuation line.

### `Status:` — is this live?

Free text, non-empty, not a placeholder. Deliberately **not** a closed
vocabulary: documents carrying a `Status:` use it to say things a
fixed token cannot, as illustrated by the archived RE policy note
`shield-retail-to-core-translation-policy.md` (retired from local `reverse-engineering/` to Git history and `onslaught-preservation`):

> Status: **source-backed ownership accepted; rate remains blocked**

A closed vocabulary would have flattened that to `active` and destroyed the only
useful thing the line says. Lifecycle grading is carried instead by the
supersede marker in the body, where it belongs.

### `Date:` / `Last updated:` — how old is this claim?

One ISO `YYYY-MM-DD` date, which must be a real calendar date. Two spellings,
because they mean different things and both are already in use:

- **`Date:`** on a dated write-up — the date the measurement was taken. The
  document is a record of a moment and does not change.
- **`Last updated:`** on a living document — an index, a reference table, a
  governance file. It is revised in place.

`Last updated:` is the date of the last substantive change to what the document claims. Renames, link
repairs, bulk reformatting and other mechanical edits do not bump it, so a file's last commit can be newer
than its header; the checker verifies that the date is real, not that it equals the last commit.

Before this standard there was no single field a checker could read to tell how
old a claim was: 19 tracked documents used `Date:`, 39 used a `Last updated`
trailer, and most encoded the date only in the filename — which a reader sees
and a tool cannot rely on.

### `Verdict:` / `Summary:` — what does it settle?

One line (it may wrap), non-empty, not a placeholder. Again two spellings for
two different jobs:

- **`Verdict:`** when the document makes a claim about the game. Put it first,
  in a blockquote, and make the **title a claim rather than a topic**. This is
  the strongest pattern in the repository and the one that lets a reader stop
  after ten lines — for example, in the archived RE finding
  `terrain-third-light-2026-07-26.md` (retired from local `reverse-engineering/` to Git history):

  > Verdict: **two independent falsifications, both precise negatives.**

  A negative verdict is a first-class verdict. Similarly, the archived finding
  `cockpit-lighting-law-2026-07-26.md` stated its own uselessness up front — "No
  renderer change is warranted by this note" — and named the premises it
  falsified in the same block. That is a good document.

- **`Summary:`** when the document makes no claim — an index, a guide, a
  reference table (such as [`README.md`](../README.md), [`tools/README.md`](../tools/README.md),
  or the archived `cli-parameters.md`).

Say what your verdict rests on, and say explicitly when a prior note is
corroboration rather than evidence.

### `Evidence:` — measured, source-backed, inferred, or unknown?

**FINDING class only.** The value must begin with one of four grades, followed
by what the evidence actually is:

| Grade | Means | Example |
| --- | --- | --- |
| `MEASURED` | Read from the shipped artefact — a controlled runtime capture, a byte comparison, a table read out of shipped data, or a test that asserts a recovered law. | `Evidence: MEASURED — three arms at 0x004DD6B0 write 10.0/30.0/70.0; the image's own initialisers are uniquely the middle arm.` |
| `SOURCE` | Backed by the pinned GPL source, **with file and line**. Establishes shape, ownership and intent; does not by itself establish that the Steam build agrees. | `Evidence: SOURCE — references/Onslaught/Camera.cpp:214; no retail capture.` |
| `INFERRED` | Reasoned from something else. Provisional reconstruction design lives here. | `Evidence: INFERRED — from the shipped script's 0.5 s dispatch; the endpoint was not sampled.` |
| `UNKNOWN` | Not settled, **and here is what would settle it.** | `Evidence: UNKNOWN — a CDB stop at 0x0040C990 would settle it.` |

The four grades are not invented: they are
[`rebuild/PROVENANCE.md`](https://github.com/dlprentice/onslaught-godot/blob/main/rebuild/PROVENANCE.md) in onslaught-godot, whose own authority order they are, with its
top two rungs (controlled runtime observation, retail binary/static evidence)
collapsing into `MEASURED` because both read the shipped artefact.

Two rules the checker enforces, both of which exist because of specific failures
here:

- **A bare grade is rejected.** `Evidence: MEASURED` with nothing after it is a
  label, not evidence. Name the capture, the byte comparison, the test, or the
  source file and line. Per [`AGENTS.md`](../AGENTS.md) (Ground rules): every behaviour claim cites a capture,
  byte comparison, focused test, or pinned source file and line.
- **`UNKNOWN` is a passing value.** An honest unknown with a route to settling it
  is a good outcome; a plausible guess dressed as a fact is the failure mode that
  got a previous generation of documentation deleted wholesale: "I found no gap"
  and "I was unable to look" must not render as the same sentence.

When a document mixes grades, grade it by its **weakest load-bearing claim** and
partition the body — the structural form
`## Measured retail input` / `## Source-backed ownership` (used in the archived
`shield-retail-to-core-translation-policy.md`) is the model.

### `Specimen:` — which binary?

**Required on a FINDING that quotes a retail virtual address** in
`0x00400000`–`0x006FFFFF`. Must name a file and carry a hash prefix of at least
eight hex characters.

**This is the highest-priority rule in this document and it is not a formatting
rule.** A machine may hold two retail binaries that are not interchangeable: an installed
game, which may be modified, and a pristine backup kept as the baseline. A byte finding
that does not name which one it read may simply be **false** — category 1, not
category 4. See the
[retail specimen baseline](https://github.com/dlprentice/onslaught-preservation/blob/main/platforms/pc/retail-specimen-baseline.md)
in `onslaught-preservation`.

The checker additionally **rejects a `Specimen:` that cites a path under
`steamapps`** unless that same path is the `.original.backup` or a `safe-copy`.
The exemption is judged per path, not per field, so naming the pristine backup
elsewhere in the line does not license citing the live install.

Follow the shape already in use, and keep the negative assurances — they are as
load-bearing as the hash:

```markdown
Specimen: `BEA.exe.original.backup`, SHA-256 `74154bfa…`, 2,506,752 bytes
(`local-lab/safe-copy-bea-pristine/`, read-only). Disassembly is `capstone`
linear decode. `BEA.exe` was not launched.
```

## Document classes

Class is resolved from the path, so nothing has to declare its own type.

| Class | What it is | Detected by | Required fields |
| --- | --- | --- | --- |
| `FINDING` | A dated write-up that claims something about the game | default for in-scope prose | Status, Date, Verdict, Evidence, + Specimen when it quotes a retail address |
| `INDEX` | A front door or reference that makes no claim of its own | `_index.md`, `README.md`, `*INDEX*.md` | Status, Date, Summary |
| `GOVERNANCE` | States what is wanted or required, not what is true | explicit list in the checker | Status, Date, Summary |
| `FUNCTION-NOTE` | Per-function RE note (retired to Git history / `onslaught-preservation`; the class stays in the checker) | `binary-analysis/functions/**/*.md` (except `_index.md`, an INDEX) | `Source File:` trailer naming its `Binary:`, `Last updated:` |
| `WAVE-SHARD` | Fullpass wave review shard (all now in the private RE archive; the class stays in the checker) | `ghidra-fullpass-findings/W*/{primary,adversarial}/*.md` | `Phase:`, `Function count:`, `Reviewed at:` (ISO 8601) |

- **`GOVERNANCE` carries no `Evidence:` and no `Verdict:`.** These documents say
  what is wanted or required. [`GOAL.md`](GOAL.md) is explicitly not superseded
  by measurement; grading it as evidence would be a category error.
- **`FUNCTION-NOTE` is exempt from the `Specimen:` rule.** In the historical
  function-note corpus (now retired to Git history), 321 of 322 quoted a
  retail address, so the rule would fire on all but one while adding no truth:
  they index functions rather than establish a byte finding, and their own
  trailer already names the binary. Since 2026-10-15 the byte-matching decompilation,
  not a Ghidra name table, is the naming authority. A gate that punishes correct
  documents gets switched off.
- **`WAVE-SHARD` gates `Export root:` and `Primary:` only on shards reviewed on
  or after 2026-07-28.** Measured: 107 of 514 shards carry no `Export root:`, and
  181 of 257 adversarial shards carry no `Primary:` — the exemplar `W001/B01.md`,
  in the private historical maintainer archive, is the exception, not the rule. Those come from the 2026-07-23 expedition,
  which closed on 2026-07-25 and will not be re-reviewed. Gating them would
  freeze a 288-entry backlog that can never shrink, and a backlog that cannot
  move stops being read. The shard's own `Reviewed at:` stamp is the ratchet
  instead, so the next wave is gated without a single backlog line.

## Two body patterns that are required but not gated

These body rules require review; the header checker cannot establish their truth.

**Keep current summaries current.** Replace superseded instructions and capability
claims with the supported state and its evidence owner. Do not accumulate quoted
old claims, execution diaries or obsolete approvals in an active entry document.
Git preserves prior tracked wording; dated evidence retains its own provenance.

**Scope evidence corrections.** When correcting a consequential measured finding,
record what changed, why, and which evidence remains valid in its owning evidence
record. Preserve frozen receipts. Link to that correction from a current summary
when needed to prevent the old result being reused; the summary need not repeat
the old prose. Historical instruction copies never become current policy.

## Scope

Applies to **tracked** files only; the file list comes from `git ls-files`.
The live checker classifies the tracked corpus and defers the explicit
pre-standard backlog. Run it for exact counts; this file deliberately does not
copy them.

**`local-lab/` is out of scope, deliberately.** It is gitignored, so it is
structurally invisible to the checker, and it is additionally excluded by path so
the rule is legible rather than accidental. Working notes there stay loose on
purpose: they are where a claim is allowed to be wrong before it is tested.
Promotion out of `local-lab/` into tracked evidence is exactly where this
standard starts applying — conforming to the header is part of what promotion
means.

Also excluded, each for a stated reason in the checker: `.github/` (templates,
not documents), `lore/` and `lore-book/` (narrative/archive material governed by
their own source notes rather than the RE-finding header schema), `references/`
(pinned third-party submodule), generated notices, and build output.

## The checker

```bash
python ./tools/doc_header_check.py              # gate
python ./tools/doc_header_check.py --self-test  # self-tests, no repository needed
python ./tools/doc_header_check.py --show-backlog
npm run test:doc-headers                     # both of the above, wired
npm run test:docs                            # link check (with its self-test) and headers
```

Dated findings keep their exact historical numbers (Ghidra-era generations, `db.N` versions, grade counts);
living front doors must not turn those snapshots back into live claims. The former authority-drift check moved to
the private RE archive with the campaign it guarded.

Reachability is a separate diagnostic:
`python ./tools/md_reachability_check.py`. It is not part of `npm run test:docs`.

| Exit | Meaning |
| --- | --- |
| `0` | every enforced document conforms |
| `1` | an enforced document violates the standard, or the backlog has gone stale |
| `2` | **the check could not run** — no git, no backlog file, bad arguments |

### The ratchet

[`tools/doc_header_backlog.txt`](../tools/doc_header_backlog.txt) lists the
documents that predate this standard. They are reported and do not fail.
Everything else is enforced, so **a newly added document is gated from the moment
it exists** — which is the only property that matters for stopping the corpus
getting worse.

The list can only shrink. The checker fails if an entry is stale (the path no
longer exists) **or if an entry now conforms**, which forces the line to be
deleted rather than left as a permanent exemption. Never add a line to silence a
new failure; `--write-backlog` exists for the one-time generation and is not a
routine command.

## Historical basis of the standard

Measured 2026-07-28 across 1,046 tracked `*.md` files. This is the evidence the
standard was derived from, not an assertion about what people ought to do.

**Pattern prevalence before the standard**, counting only header-block
occurrences in the 190 hand-written documents:

| Pattern | Documents |
| --- | --- |
| `Status:` — the most widespread | 63 |
| `Last updated` trailer | 25 |
| `Date:` | 19 |
| `Source:` | 13 |
| `Verdict:` blockquote — the strongest | 12 |
| `Summary:` | 12 |
| `Specimen:` declaration | 10 |
| `MEASURED` / `INFERRED` marker | **0** — 28 of 564 `local-lab/` notes use `MEASURED`, 30 use either |
| No header field at all | 99 |

Two of the brief's exemplars turned out to be **atypical rather than
conventional**, which is why the class rules above are narrower than they first
looked: the per-function provenance trailer is present in **17 of 323** notes,
not the class norm, and the five-field wave-shard trailer is complete in **76 of
257** adversarial shards.

**Conformance to this standard on the day it was written:**

| Class | In scope | Conforming | Backlog |
| --- | --- | --- | --- |
| `WAVE-SHARD` | 514 | 514 | 0 |
| `FUNCTION-NOTE` | 322 | 2 | 320 |
| `FINDING` | 150 | 0 | 150 |
| `INDEX` | 31 | 1 | 30 |
| `GOVERNANCE` | 12 | 1 | 11 |

The initial census included 54 findings without a specimen declaration and 11
governance documents without the required headers. These are historical counts;
`--show-backlog` selects the actual remaining header work. They are not a queued
cleanup batch. Prior wording and implementation history remain in Git.

## Known limits

- The checker validates **presence and shape, never truth.** It cannot tell that
  a `Verdict:` is wrong, that an `Evidence: MEASURED` grade is a fit to an
  artefact, or that a `Status: active` document was superseded yesterday. Ranked
  against the maintainer's order — WRONG, then STALE, then BROKEN, then SHAPE —
  this tool addresses category 4 and exactly one slice of category 1 (the
  specimen rule). It is not a substitute for reading.
- The `Specimen:` rule fires on FINDING documents only. An `INDEX` or
  `GOVERNANCE` document that quotes addresses is not gated, on the reasoning that
  those cite findings which carry their own specimen. If that assumption ever
  stops holding, this is where it breaks.
- The backlog's date ratchet for wave shards trusts the shard's own
  `Reviewed at:` stamp. A future wave that back-dates its stamp would escape the
  gate.
- Nothing here checks reachability. A conforming document that no index links to
  is still invisible; that is `tools/md_reachability_check.py`'s job, and the two
  failure modes are different.

## See also

- [`VALIDATION.md`](VALIDATION.md) — choosing the smallest gate for a change.
- [`AGENTS.md`](../AGENTS.md) — the contributor guide, and the evidence rules this
  standard mechanises.
- [`GOAL.md`](GOAL.md) — the evidence partition the `Evidence:` grades follow.
- [`rebuild/PROVENANCE.md`](https://github.com/dlprentice/onslaught-godot/blob/main/rebuild/PROVENANCE.md) in onslaught-godot — the
  authority order the four grades were taken from.
- [`onslaught-preservation/INDEX.md`](https://github.com/dlprentice/onslaught-preservation/blob/main/INDEX.md) — the maintained game-documentation front door and evidence rules.
