# Formal English Audit

`formal_english_audit` is a Pi tool backed by the `formal-english-audit` Python CLI. It uses your existing Qwen service to annotate formal British English, a local LanguageTool server for independent candidates, and ERRANT to classify the resulting original/corrected alignments. It never loads another LLM.

The primary output is an individual, classified finding with an exact source span, explanation, minimal edit, provenance and review state. Corrected messages are derived from validated edits. A finite taxonomy organises findings; neither the taxonomy nor repeated LLM passes guarantees that every error is found.

## Start in Pi

The extension is installed at `~/.pi/agent/extensions/formal-english-audit.ts`. Your Radiance launcher disables automatic extension discovery, so installing into its separate agent directories does not load the tool. The launcher now explicitly loads the global extension whenever it is installed. Restart an existing Radiance session once to pick up that launch argument; `/reload` alone cannot change the arguments of a running launcher. From the same project directory, resume the latest session with:

```bash
pi-remote-qwen-radiance --reuse-existing --no-install --session last
```

The startup extension list should include `formal-english-audit.ts`; `/tools` should show `formal_english_audit` as enabled. Later edits to an already loaded extension can use `/reload`. For another Pi launcher, install into its agent directory if automatic discovery is enabled, or explicitly pass the extension:

```bash
formal-english-audit install --pi-agent-dir /absolute/path/to/agent-directory
pi-remote-qwen-radiance -- --extension /home/lewis/.pi/agent/extensions/formal-english-audit.ts
```

From this project directory, `.pi/extensions/formal-english-audit.ts` also provides project discovery. The extension uses the current session's model ID and base URL, including its existing SSH forward. If that forward closes, requests fail visibly. Resume from a new Pi session using the same model; its new transport address is recorded, while completed passes are retained.

Tell Qwen:

> Inspect `formal_english_audit` policy and reference availability, then use it to audit `/absolute/path/to/export.jsonl` with `en-GB-formal` in exhaustive mode. Oxford commas are optional: preserve their presence or absence. Use available references and label coverage gaps. Preserve every original, distinguish standard-English errors, formal-register issues and house-style findings, and retain exact spans, minimal edits, explanations and review states. Start the worker, poll status without excessive polling, and export the paginated report and datasets when finished. Report processed and affected message counts, findings by category, failures, unresolved reviews and report locations. Do not claim every possible error has been detected.

`run` displays the reserved run ID while the source imports. `status`, `resume`, `cancel`, `get_errors`, `get_message`, `messages`, `review`, `summary` and `export` use that ID. An interrupted import has its own status. The CLI accepts `run --run-id` when a caller needs to reserve the ID. `export` writes a local report. Set `serve: true` in interactive Pi to start a loopback viewer and show its address in the terminal. `get_errors` and `messages` support `limit` and `offset`, with pages of 10 by default and a maximum of 25 in Pi. Pass the internal `message_key` from `messages` to `get_message` and follow `next_offset` for longer texts. To record an authorised finding decision, pass its `finding_id` from `get_errors` to `review` with an `accepted` or `rejected` decision and a reason. `policy` inspects authorities, overrides and evidence coverage, with an optional run ID or rule ID. `references` lists the local library or searches it using `query` and an optional `source_id`.

### Bounded screening for large histories

`--mode screened --batch-size 16 --model-message-limit 3000 --model-time-budget 10800` runs LanguageTool and explicit local policy checks across every record, then reviews at most 3,000 selected messages with Qwen for up to three hours after the local scan. Four fifths of the subset is ranked by grammatical candidates and the remaining fifth is sampled reproducibly across eligible messages. The model budget includes selective verification and retries. At the time limit, unfinished model reviews are labelled deferred and the full checker report is exported. Completion here means completion of the bounded screening workflow, not a full model audit of every message.

LanguageTool is the independent proofreader. Local policy checks flag potential initial capitalisation, lowercase pronoun `i`, listed contractions and missing terminal punctuation. These checks do not cover every grammatical or register rule. Their unverified suggestions require review and are not applied automatically. Warnings without a proposed replacement remain in the recorded checker pass. ERRANT classifies accepted original/corrected edits; it does not independently detect errors. The status, JSONL records and browser report distinguish checker coverage from completed Qwen reviews. This mode can miss errors outside the checkers' rules and the model subset.

`--mode targeted` gives every nonempty message one complete Qwen pass and rechecks uncertain findings, conflicting edits and independent checker disagreements. `standard` gives every message one Qwen pass, while `exhaustive` retains the independent detection, coverage and verification passes. Targeted and screened modes use a compact transport: Qwen supplies exact original text anchors and occurrence numbers, and the application computes and validates Unicode offsets. The persisted annotation/report schema remains unchanged. Invalid messages are retried separately while successfully validated messages are checkpointed. Full bibliographic and source provenance stays in the frozen bundle; repeated excerpts are shared in each model request. On the qualified Radiance launcher, new compact-mode runs receive an isolated audit cache identity using the launcher's snapshot ABI.

## Install or reproduce this installation

Python 3.12+ and uv are required. Java 17 and systemd user services are used by the supplied LanguageTool installer. Pi is optional for CLI use.

```bash
cd ~/Dev/pi-formal-english-audit
UV_CACHE_DIR=/data/.cache/uv uv sync --extra errant
UV_CACHE_DIR=/data/.cache/uv uv run --extra errant formal-english-audit install
```

`install` creates symlinks for `~/.local/bin/formal-english-audit` and the Pi extension. It refuses to overwrite unrelated files or symlinks. The ERRANT extra installs ERRANT, spaCy and its small English analysis model; that model is an NLP pipeline, not a second generative LLM.

LanguageTool 6.6 is installed as `formal-english-audit-languagetool.service` on loopback port 18081. It is independent of the Qwen server. For another installation, obtain the official [LanguageTool 6.6 ZIP](https://languagetool.org/download/LanguageTool-6.6.zip), then run:

```bash
formal-english-audit setup-languagetool --archive /absolute/path/LanguageTool-6.6.zip
systemctl --user status formal-english-audit-languagetool.service
formal-english-audit doctor --discover
formal-english-audit configure --endpoint http://127.0.0.1:8018/v1 --model qwen3.8-27b-uncensored-mxfp4-public-snapshot-candidate
formal-english-audit doctor
```

The archive's SHA-256 is recorded after installation; it identifies the downloaded file and is not an independent authenticity attestation. Dependencies and the archive require network access at setup time. Auditing itself sends content only to the configured loopback endpoints by default. The local LanguageTool server supplies its open-source rules, not the cloud service's AI rules. See [LanguageTool's server documentation](https://dev.languagetool.org/http-server.html).

## CLI workflow and input formats

```bash
formal-english-audit run /absolute/path/export.jsonl
formal-english-audit status RUN_ID
formal-english-audit summary RUN_ID
formal-english-audit get_errors RUN_ID --category agreement --limit 25
formal-english-audit get_message RUN_ID 42
formal-english-audit cancel RUN_ID
formal-english-audit resume RUN_ID
formal-english-audit resume RUN_ID --retry-failed
formal-english-audit resume RUN_ID --message-key 42
formal-english-audit export RUN_ID --serve
formal-english-audit serve RUN_ID --background
```

An audit never changes the export. It stores a private immutable source snapshot, imports messages, then schedules bounded batches. Run the commands in the order above as needed; cancellation and resume are optional. Successful analysis passes survive cancellation, process termination and retry. A failed batch's unfinished messages are marked failed, with no fabricated clean result. Targeted retries accept failed message keys and preserve completed passes. Changing the model, inference parameters, taxonomy, prompts or policy requires a new run. To replace a closed SSH forward for the same model, use `resume RUN_ID --endpoint http://127.0.0.1:NEW_PORT/v1 --model ORIGINAL_MODEL_ID`; transport revisions are recorded in the database and manifest. Pi supplies the current session transport automatically.

`run --foreground` is useful for automation: it waits and exits unsuccessfully if processing fails. Without this flag, a detached worker continues after the CLI exits. Only one audit worker performs inference at a time across this tool's run directory; concurrency within that worker defaults to one. Other clients of your inference server are outside that lock.

Supported inputs:

| Format | Contract |
| --- | --- |
| JSONL / NDJSON | One message object per line; blank or malformed records fail the import. |
| JSON | An array of message objects, or an object containing a `messages` array. |
| CSV | A header and a `text` or `content` column; quoted multiline fields are supported. |
| Text | Exactly one message per line, including empty lines; line terminators are removed. Multiline messages need JSONL/CSV. |
| ChatGPT JSON | Conversation arrays or a single conversation containing `mapping`. Every non-null message node is retained, including branches, in timestamp order; parent IDs remain in metadata. |

Canonical message example:

```json
{"id":"42","conversation_id":"chat-1","speaker":"user","timestamp":"2026-10-24T12:00:00Z","text":"The results shows.","protected_spans":[]}
```

Aliases: `message_id` for `id`, `role` for `speaker`, `date` for `timestamp`, and `content` for string `text`. Unknown fields are preserved in metadata. Structured content needs an explicit adapter: generic JSON does not guess how nested arrays represent messages. ChatGPT image/audio payloads are preserved in metadata; the audit covers their available text, not the media itself. Other platform exports must first be normalised to these contracts.

Original messages, including empty and error-free messages, remain in SQLite and JSONL. Internal integer keys preserve source ordering without assuming source IDs are unique. Offsets are **zero-based Unicode code points with exclusive ends**, always against the immutable original. Emoji outside the BMP count as one code point, and combining marks count separately. LanguageTool's UTF-16 offsets are converted before use. Insertions use `start == end` and empty source text.

If Qwen supplies an incorrect end offset but its exact non-empty source text matches at the reported start, the end is deterministically normalised and `span_normalization` records the original end. The engine never guesses a new start or chooses among repeated substrings. All remaining span mismatches fail validation and are retried.

## Policy, taxonomy and inference settings

The `en-GB-formal` profile v2.1.0 has 13 categories and 94 rule definitions. It selects **CGEL (2002)** for grammatical analysis, **The Cambridge Guide to English Usage (2004)** for usage and valid variation, and **The Oxford Guide to Style (R. M. Ritter, 2002)** for editorial style. Formal-register requirements remain explicit local policy. The [ERRANT project](https://github.com/chrisjbryant/errant) informs the category mapping; it annotates original/corrected pairs rather than independently detecting mistakes.

**Oxford commas are optional.** The explicit user override permits both `apples, pears and plums` and `apples, pears, and plums`. Qwen must preserve the writer’s choice. A validator suppresses serial-comma proposals, including ordinary list-comma changes mislabelled as general punctuation. Suppressed proposals remain in pass history and are excluded from findings, statistics and corrections. This surface guard is conservative, not a complete syntactic parser. Genuine contextual ambiguity can produce a reviewable rephrasing under `STYLE.CLARITY`; other comma functions are checked normally.

The profile distinguishes `standard_english_error`, `formal_register` and `house_style`. It adopts Oxford -ize spelling where applicable, flags contractions and conversational fragments, and expects sentence-final punctuation in prose. The contraction restriction is a local register choice, not a CGEL grammatical prohibition. Valid singular *they*, split infinitives, passive voice and stranded prepositions are not inherently errors. Inferred fragment expansion, ambiguous meaning and `OTHER` findings require review.

Selecting an authority does not mean that all of its rules have been implemented or checked. Every definition carries its primary authority, evidence status and any verified supporting reference. Public Cambridge and University of Oxford guidance is identified separately from the named books; the University of Oxford is distinct from Oxford University Press. Unsupported definitions are marked `requires_source_verification`, not attributed to invented book sections. No book rule is marked verified merely because Qwen cites a passage. These are 94 definitions for the LLM, not 94 deterministic detectors or measured linguistic accuracy.

Inspect the policy or an individual rule:

```bash
formal-english-audit policy
formal-english-audit policy --rule-id AGR.SUBJECT_VERB
formal-english-audit policy --run-id RUN_ID --full
formal-english-audit references
formal-english-audit references --source-id CGEL_2002 --query 'subject verb agreement'
```

The public reference acquisition includes samples: CGEL’s ten-page excerpt and seventeen-page frontmatter, CGEU’s ten-page excerpt and a forty-eight-page New Hart’s Rules distributor preview. **None is a complete book.** The Hart preview covers early publishing material, not its punctuation chapter. Full editions require licensed access; an ebook purchase may use a reader that does not provide importable text. No payment, account creation or private-history audit is performed during setup. The acquisition receipt records URLs, hashes and sample extents. The local installation also contains the user-supplied CGEL scan (first edition, 2002; fifth printing, 2012), converted to a searchable PDF and registered as a full reference. All 1,856 PDF pages are retained: 1,843 have OCR text and 13 are blank separators. Its OCR provenance and quality report are retained locally. New audits can retrieve the full copy; existing audits retain their original source snapshots. The user-supplied Cambridge Guide to English Usage PDF (2004; 621 PDF pages) is also registered in full. The second supplied download is labelled `new-harts-rules.pdf` but its title and publication pages identify **The Oxford Guide to Style** (R. M. Ritter, 2002; 639 PDF pages). The active editorial authority therefore names `OGS_2002` accurately. This file retains an existing ABBYY FineReader OCR layer and its limitations are recorded. The separate 2014 New Hart’s Rules preview remains supplementary; it has not been relabelled as a full edition. To repeat acquisition of the public samples from this repository:

```bash
UV_CACHE_DIR=/data/.cache/uv uv run scripts/acquire_public_references.py
```

Accessible, lawfully obtained PDF, EPUB, TXT and Markdown references can be registered explicitly with the correct catalogue source ID and extent:

```bash
formal-english-audit reference-add /absolute/path/licensed-book.epub --source-id CGEL_2002 --extent full
# For an OCR-derived PDF, attach a JSON object describing text preparation:
formal-english-audit reference-add /absolute/path/searchable.pdf --source-id CGEL_2002 --extent full --text-provenance /absolute/path/ocr-provenance.json
```

Registration preserves a private hashed snapshot and builds a local text index. Image-only scans need a searchable OCR copy first. `--text-provenance` records a JSON object such as `{"method":"ocr","engine":"OCRmyPDF / Tesseract","original_pdf_sha256":"..."}`; that metadata follows passages through retrieval and citations. OCR can damage grammaticality markers, IPA symbols and subscripts, so damaged notation requires visual checking against the source page. Importing a book does not mark its rules as manually verified. An audit freezes the available document IDs, retrieves bounded passages using message text and LanguageTool candidate descriptions, and supplies them to every Qwen pass. Frontmatter is excluded as rule evidence. The search index expands typographic Latin ligatures, so a query for `infinitive` also finds `inﬁnitive`. Stored passages, hashes, linguistic notation and excerpt offsets retain the original extracted text. Existing indexes are migrated on the next reference import. This lexical retrieval can still miss relevant passages, and preview documents cover only a small part of a book. Run exports record passage IDs, exact PDF-page/EPUB-section locators, hashes and excerpt bounds without duplicating book text. Model citations must refer to supplied passages; this validates their provenance, not their linguistic interpretation. The source library stays local and audit execution never fetches books from the internet.

Edit the YAML profile or copy it and pass `--policy /absolute/path/custom.yaml`. Supported switches include `contractions`, `fragments` and `terminal_punctuation` (`allow`/`flag`), `spelling` (`ise`/`ize`/`either`) and `serial_comma` (`required`/`avoid_unnecessary`/`either`). An explicit override and its setting must agree. Disabled rules cannot produce applied annotations. The default user override has priority over Oxford house style. New policy versions apply to new runs; existing runs keep their original snapshots.

Settings live at `~/.config/formal-english-audit/config.yaml`. Precedence is defaults, config file, endpoint/model environment variables, then CLI options. The Pi extension overrides endpoint and model with the current session's values. `FORMAL_ENGLISH_AUDIT_CONFIG` and `FORMAL_ENGLISH_AUDIT_DATA` support isolated installations/tests; `FORMAL_ENGLISH_AUDIT_ENDPOINT` and `FORMAL_ENGLISH_AUDIT_MODEL` override those two fields. API credentials are read from the environment variable named by `api_key_env`; they are not copied into run manifests. Do not place secrets in `extra_body`.

Configure batch size, concurrency, retries, timeout, input-character budget, output-token limit, temperature and structured-output mode. There is no arbitrary truncation: an oversized message plus context fails visibly for reprocessing with a larger budget. Context is the immediately preceding and following message in the same conversation. CSV/JSONL should supply conversation IDs to prevent unrelated conversations sharing context. A custom `allow_remote: true` is required before using a non-loopback service.

The installed Qwen settings disable thinking explicitly for bounded structured responses:

```bash
formal-english-audit configure --extra-body '{"chat_template_kwargs":{"enable_thinking":false}}'
```

Thinking is configurable; assess its effect on quality and runtime with a small manually annotated pilot. `response_format` can be `json_object` (default), `json_schema` or `none` for compatible servers; all responses still undergo local schema validation. Missing dependencies fail preflight. `--no-languagetool` and `--no-errant` explicitly disable a checker, which is recorded in the manifest.

`standard` runs LanguageTool plus one Qwen pass. `exhaustive` adds an independent second analysis of **every** original, then verification of the proposals and corrected text. Earlier proposals remain in pass history even if verification rejects them. It increases detection opportunities and compute cost; detection recall and precision must be measured on a representative human-annotated sample before trusting a 100,000-message audit.

## Reports and review

Each run is stored in `~/.local/share/formal-english-audit/runs/RUN_ID/`:

| File | Contents |
| --- | --- |
| `errors.sqlite` | Indexed run, messages, findings, rules, analysis passes, attempt outcomes and review decisions. |
| `messages.jsonl` | Every original/corrected message, annotations, checker candidates and pass history. |
| `summary.csv` | Findings and affected-message counts grouped by speaker/category/subtype/rule/class; rate per 1,000 words from that speaker. |
| `report.html` | Small report viewer; use `serve` to connect it to the paginated database API. |
| `manifest.json` | Model/inference settings, engine versions, policy, taxonomy/prompt versions and content hashes. |
| `rules.yaml` | The run's immutable taxonomy snapshot. |
| `references.yaml` | Versioned source catalogue and supporting guidance. |
| `coverage.json` | Per-rule authority, evidence status, source availability and active user overrides. |
| `source.*` | Original input snapshot for reproducibility. |

Exports refresh after completion or cancellation, or on `export`. A running export is a database snapshot. The browser always reads the current database and supports search, speaker/category/class/review/status/date filters and 25-message pages. Timestamp range filters compare source timestamp strings; use consistently formatted ISO timestamps or consistently formatted numeric source values within a dataset. Statistics distinguish individual findings from affected messages and include tentative findings; rejected findings are excluded from distributions and CSV. Word counts use Unicode word sequences, including internal apostrophes/hyphens.

Equivalent edits merge provenance; contradictory or overlapping edits are withheld. Uncertain edits and protected-span changes are also withheld. Code, URLs, email addresses, common technical identifiers and recognised quotations are protected heuristically; explicit `protected_spans` should cover any additional sensitive source material. Protection is intentionally conservative and is not a general programming-language parser.

Review decisions are persisted:

```bash
formal-english-audit review RUN_ID FINDING_ID accepted --reason 'Reviewed against the surrounding context.'
formal-english-audit review RUN_ID FINDING_ID rejected --reason 'Valid alternative in this context.'
formal-english-audit export RUN_ID
```

Accepted, unblocked findings can be applied after review. Resolve a conflict by rejecting the alternative findings before accepting the surviving edit. Protected-span edits need a new audit with revised protection. Rejection does not delete the original proposal or its history. Stop a foreground report with Ctrl+C; `serve --background` returns its PID for normal process management. Report servers bind only to loopback and use an unguessable URL token. They expose no write routes, use no remote assets, and render message text as text, not HTML.

## Project structure and pipeline

```text
.
├── pyproject.toml / uv.lock       # package, dependencies, CLI entry point
├── .pi/extensions/               # project Pi extension symlink
├── examples/demo.jsonl           # synthetic live-model smoke input
├── scripts/
│   ├── verify_pi.mjs             # real installed Pi loader/tool execution check
│   ├── smoke_release.py          # installed-wheel CLI/worker/report verification
│   └── acquire_public_references.py # fixed public samples → private local source library
├── src/formal_english_audit/
│   ├── cli.py / __main__.py      # public commands; JSON output, exit status
│   ├── config.py                # configuration, policy snapshots, endpoint discovery
│   ├── ingest.py                # streaming input adapters → canonical messages
│   ├── storage.py               # immutable messages, SQLite queries and summaries
│   ├── annotations.py           # spans, protection, deduplication, conflicts, edit application
│   ├── backends.py              # Qwen API, LanguageTool scan, optional ERRANT alignment
│   ├── worker.py                # persistent bounded batches, checkpoints, cancellation/retry
│   ├── reports.py               # JSONL/CSV exports and paginated loopback browser API
│   ├── install.py               # CLI/Pi symlinks and local LanguageTool service setup
│   ├── references.py            # rule authorities, supporting evidence and coverage
│   ├── source_library.py        # PDF/EPUB/text → hashed local passages and search
│   └── assets/
│       ├── audit-prompt.txt     # internal versioned linguistic analysis instructions
│       ├── rules.yaml           # taxonomy and rule definitions
│       ├── references.yaml      # source catalogue and verified public guidance
│       ├── policies/            # editable formal-English profile
│       ├── formal-english-audit.ts # Pi native tool definition and CLI adapter
│       └── report.html          # report UI; input from local API
└── tests/                       # protocol, persistence, recovery, Unicode and browser tests
```

Pipeline order: snapshot/import → protected spans/context → LanguageTool candidates → local reference retrieval → Qwen detection → optional independent coverage/verification → source/rule validation → deduplication/conflict handling → programmatic corrections → ERRANT alignment → SQLite checkpoints → exports/browser report. Every stage retains the evidence needed for review. No private chat history is audited during setup.

## Verification

```bash
UV_CACHE_DIR=/data/.cache/uv uv run --extra errant ruff check .
UV_CACHE_DIR=/data/.cache/uv uv run --extra errant ruff format --check .
UV_CACHE_DIR=/data/.cache/uv uv run --extra errant pytest -q
UV_CACHE_DIR=/data/.cache/uv uv build
UV_CACHE_DIR=/data/.cache/uv uv run --no-cache --isolated --no-project --with ./dist/formal_english_audit-0.1.0-py3-none-any.whl python scripts/smoke_release.py
node scripts/verify_pi.mjs RUN_ID
```

Tests use isolated synthetic data and a real local HTTP protocol fixture, not a production mock switch. Browser tests use installed Chrome (or `FORMAL_ENGLISH_AUDIT_TEST_BROWSER`) headlessly. The 100,000-message check verifies ingestion and pagination, not 100,000 real LLM analyses. The release smoke runs the installed wheel from outside the repository and compares every installed package file with the wheel bytes. `--no-cache` avoids reusing an older isolated environment when rebuilding the same version. The optional Pi check loads the actual installed Pi extension loader and executes policy/reference operations plus an optional summary against an existing synthetic run.

To exercise the configured real backends explicitly, run `formal-english-audit run examples/demo.jsonl --foreground --batch-size 3`. This checks three synthetic messages only. Capture human-reviewed detection metrics separately; a passing software suite does not establish grammatical completeness or model accuracy.

CLI exit status: 0 for successful command handling, 1 for a runtime/configuration/foreground-audit failure, 2 for invalid command syntax, 130 for keyboard interruption. Asynchronous job failures are represented in `status`; successful submission alone does not mean the audit completed.
