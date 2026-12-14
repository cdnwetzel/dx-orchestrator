# Changelog

All notable changes to `dx-orchestrator`.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/);
versioning follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- **Gatekeeper-routed `web_cdp` journeys with A9 transport probes and A10
  explicit resume.** Mutating `web_cdp` steps (`click`, `fill_form`,
  `press_key`, `download`) now route through `psoperator journey-step
  --browser-cdp-port` using semantic `role` + `name` locators instead of
  in-process CDP `evaluate` or raw key dispatch (fail closed if `psoperator`
  is unavailable; `upload`/T3 steps hard-block). `target.transport_probe`
  requires a valid A9 probe JSON for mutating non-loopback origins and binds
  `transport_probe_sha256` into the v2 bundle. `--resume RUN_ID` /
  `--checkpoint-db` use `psoperator`'s A10 SQLite store so verified steps are
  skipped (never re-executed) and ambiguous `running`/`outcome_unknown` steps
  block resume.

### Changed

- **`dx.gui_verification.v2` boundary policy for browser actuation.** States
  that mutating `web_cdp` steps execute only through `psoperator`'s gatekeeper
  (T2 approval floor on form fills, T3 hard-block on `portal_submit`), records
  the A9 transport-probe SHA-256 (`transport_probe_sha256`) and A10 explicit
  `resume.run_id` (verified steps never re-run; ambiguous steps block resume),
  and notes that Tier 0 hermetic tests alone do not prove live browser actuation.

### Fixed

- **Terminal ledger row on every `dx run` outcome (D-29).** Failed runs
  (including failures that left changes behind, evidence-write failures, and
  runs under `--no-evidence`) and exit-0 runs that changed nothing, committed
  nothing, or left an untagged candidate now append an `INCOMPLETE` row
  carrying the pxx exit code, elapsed seconds, `diff_lines`, and reason —
  instead of leaving the task sitting on `ADMITTED` forever. `--no-evidence`
  skips bundle emission only, and ledger write errors never mask the run's exit.

### Added

- **Journey-based GUI verification (`dx verify-gui --journey`, `dx merge --journey`).**
  A strict `version: 2` YAML loader rejects unknown keys and missing `base_url`
  hosts at load time. The closed-loop runner observes, checks preconditions in
  code, gates and actuates once (loopback-only CDP with absolute monotonic
  deadlines and a 16 MiB frame cap for `web_cdp`, an isolated workspace for
  `windows_fixture`, or PSOperator for `windows_uia`), settles, and verifies
  mechanical postconditions. VLM checkpoints are advisory-only under RL-007
  and never flip a mechanically green step. It writes `dx.gui_verification.v2`
  bundles (protected from pruning by `summarize_store`), exits `3` on a lost
  mutating response (including PSOperator subprocess timeouts/invalid JSON)
  without resubmitting, and lets `dx merge --journey` require a green,
  untampered bundle whose schema, task, source commit, and journey spec hash
  match the ledger `EVIDENCE` row before the RL-003 signature is checked.

## [0.26.0] — 2026-10-19

### Added

- **A shared ledger: several writers, one chain, one hub.** A ledger clone
  whose git config sets `dx.ledgerRemote` (e.g. `origin`) syncs on every write:
  it fast-forwards from that remote first and pushes afterwards. The merge lock
  syncs the same way, so two writers racing for it "collide as a git conflict
  on push and the loser backs off", as `MergeLock` always described.
  - **A lost race is a refused write, never a fork.** If the push fails for
    any reason, the row is kept under `refs/dx/unpublished/` and the clone
    returns to where the write found it; the operation reports that nothing
    was recorded.
  - **A row is never re-pointed.** A row built on a head another writer has
    since moved is refused after the fast-forward (a SIGNED row's signature
    binds to the head it was verified against); its author re-reads.
  - **Never merged.** A clone that diverged from the hub, a dirty clone and a
    detached clone are refused.
  - Opt-in per clone: without the setting nothing changes (the reference
    ledger, a single-writer box). The hub must be a bare repository (or a
    hosted one), never another writer's working copy.

## [0.25.0] — 2026-10-18

### Changed

- **Requires `pxx-orchestrator>=2.9.3`** (was `>=2.5.4`). dx now reads two
  things pxx records about the end of a run: whether it restored its safety
  net (2.9.1+), and why `--commit` committed nothing (2.9.3).

### Fixed

- **A refused or partial restore is no longer read as an unconditional
  reset.** Since pxx 2.9.1 a failed run's tree is reset only when it is safe:
  pxx refuses (`head_moved`, `git_state_changed`) and leaves the run's work
  in place, or resets but cannot pop its stash (`stash_not_restored`). dx
  now prints pxx's reason, and salvage refuses to apply anything in either
  case (a refused restore discarded nothing; a parked stash is the
  operator's to pop first). `salvage.py`'s docstring no longer says pxx
  always runs `git reset --hard`.
- **A skipped commit says why.** "Not recording EXECUTED … the work is not
  committed" now ends with pxx's reason, e.g. `pxx: not committed (secrets)`.
- **`dx doctor` shows pxx's own settings error** (e.g. a `ConfigError` for a
  malformed `PXX_SANDBOX_SHELL`) instead of "pxx not importable here, or its
  settings did not load".

### Added

- Evidence bundle: `artifacts/pxx-settle.json` and two checks,
  `safety_net_restored` and `committed`, when pxx recorded them.
  `run_facts.settle_fact()` reads them from the loop record.

### Note for `dx learn`

- pxx 2.9's stricter git gates (restore refusals, commit skips) will raise the
  `safety_net` and commit-skip rates after a box moves to 2.9.3. Read a jump
  at the upgrade as the new gates reporting, not as a regression.

## [0.24.0] — 2026-10-12

### Added

- **`dx learn` run-intent stratification — three detector views over one
  complete corpus** (dx half of the cross-repo run-intent spec with pxx).
  pxx records a declared `run_intent` (`operational` | `probe` | `eval` |
  `drill` | `unknown`, default `unknown`) and a `run_intent_provenance`
  (`first-party` | `declared`) at session construction; dx reads
  `session_start` first with `task.json` as cross-check.
  - **Ingestion is unchanged and complete**: every readable run enters the
    corpus and the all-runs accounting, whatever its intent; legacy runs are
    `unknown` and stay in every view. Conflicting intent records read as
    `unknown` and are surfaced by run id as notices — never quarantined, and
    the convenient value never wins. Unrecognized values read as `unknown`.
  - **Provenance is a trust level, not an attestation**: anything that is not
    a clean, cross-checked `first-party` record (declared, missing, malformed
    or conflicting provenance) is treated as not-first-party and retained by
    the conservative view.
  - **Views:** `all-runs` (today's behavior; `rec_key` derivation unchanged
    byte-for-byte, so pre-existing proposals — including the three deferred
    pilot ones — keep their keys, dispositions and adoption links),
    `operational-analysis` (conservative: excludes only first-party,
    non-contradictory probe/eval/drill), and `declared-intent-filtered`
    (exploratory: excludes every positively declared probe/eval/drill).
    `unknown` is never excluded. A proposal stales only in its own view.
  - **Exploratory carries no decision weight — enforced**: the forwarding
    path refuses exploratory proposals every pass with a loud REFUSED note,
    and `dx learn accept` / `dx learn spec` refuse to turn one into a task.
    The forwarding path still carries the all-runs queue only.
  - **Exclusions are measured, never silent**: each pass reports per-view
    included/excluded counts by intent and provenance, the excluded-but-failed
    runs by run id, intent notices, and mixed-provenance warnings (a declared
    probe/eval/drill run contradicted by operational runs in its scope or by
    a ledger link stays in the conservative view and is warned about in every
    view's report).
  - **Efficacy binds the policy**: an adoption records the view and
    exclusion-policy version named at proposal time; records predating views
    default to the all-runs policy at read time without a rewrite. A
    comparison across a policy seam (a new excluded intent value, or a
    view-definition revision) is voided as `inconclusive (policy-changed)`
    with the seam named.
  - The UNQUALIFIED MSSQL backend moves together: `View` on
    Recommendation/Adoption, `PolicyVersion` on Adoption, and
    `RunIntent`/`RunIntentProvenance` on the per-pass Attempt snapshot
    (DDL, columns, values and loaders in lockstep).
- **`dx learn` — continuous improvement, recommend-only.** It reads four
  records and proposes ranked changes; it changes nothing itself.
  - **Sources:** pxx run directories; the devswarm ledger, verified with
    `get_ledger_head` first; the psoperator audit chain, re-verified; and
    review-lane manifests. pxx attempts are joined to dx tasks through
    `EXECUTED run=`.
  - **Detectors:** recurring failure signatures, model preference per task
    class, gate regressions, human-rejection themes (including tasks pxx
    passed and a human then refused), unreliable review lanes, psoperator
    failure patterns, and adoptions with strong evidence of no meaningful
    observed improvement.
  - **Metrics:** every proposal carries the bad-event rate it will be judged
    by, fixed when it is proposed. `dx learn efficacy` measures that rate from
    the implementing task's MERGED row.
  - **Decisions:** human-only (`--by` refuses dx itself) and audited in a hash
    chain. A rejected proposal stays down until its evidence doubles.
    `accept` writes a dx task spec.
  - **pxx:** `--forward-pxx` hands model-routing proposals to pxx's
    human-review inbox under its `cycle.lock`.
  - **Storage:** a JSON store by default, or SQL Server (`DX_LEARN_MSSQL`,
    extra `[mssql]`, schema `src/dx/learn_mssql.sql`).
  - **Hardening:** an independent review of the first cut found twelve
    problems, and each is fixed with a regression test:
    - `pxx loop` run directories (what `dx run` produces) were quarantined
      and their rounds counted as successes.
    - Decisions could be undone by a concurrent pass.
    - Efficacy could fall back to the wrong source, judge two equal zero
      rates, or credit a merge that predated adoption.
    - CORRECTION rows were attributed by task id rather than row hash.
    - Model-written commit subjects could supply `scope=`/`run=`.
    - Rows appended after verification were trusted.
    - The decision audit was never verified.
  - **pxx contract:** a test runs real `pxx.loop.run_loop` output through the
    reader, so the pxx layout is checked rather than assumed.
  - **Second review round:**
    - **Revisions:** every write is one transaction checked against the
      revision of each record it touches (recommendations, adoptions, forward
      records). Two concurrent `link`s can no longer both succeed.
    - **Recoverable JSON transactions:** a durable, checksummed journal is
      replayed idempotently. The tests crash at every write boundary,
      including during recovery. If recovery cannot be proven safe, the store
      refuses every operation with a precise `RecoveryError`; `dx learn
      recover` completes or explains.
    - **pxx forwarding:** runs only inside the mutation lock, after the pass's
      write. A durable `INTENT` is committed against the recommendation's
      revision before any pxx write, and the outcome is recorded after.
      Interrupted forwards are reconciled from pxx's inbox without
      duplicates. Reject/retire withdraws dx's own still-pending entry.
      Disagreement with pxx's unlocked triage is recorded as a divergence,
      never resolved silently.
    - **Efficacy:** reports observed change, not effect.
      `no-meaningful-improvement` needs ≥ 30 observations a side and strong
      evidence. Cohort shifts and overlapping adoptions void verdicts.
      `docs/learn.md` documents the confounding limits.
    - **SQL Server:** explicitly UNQUALIFIED (no live server was reachable),
      and refused unless `DX_LEARN_MSSQL_UNQUALIFIED=accept`.
    - **Fixes from an independent review of that round:**
      - `link` is first-writer-wins (`--replace-task` to change it), so two
        concurrent CLI links no longer both land.
      - Decisions take `--seen <token>` from `show`/`queue` to bind to what
        the human looked at.
      - dx's own pending pxx entry is checked first, and only human
        dispositions count as pxx decisions.
      - Entries pxx's cycle overwrote are marked `SUPERSEDED` and offered
        again; a blocked signature no longer churns every pass.
      - Readers take the lock and replay before verifying the audit.
      - The no-improvement bar is relative to the baseline, so a halved low
        rate is never a revert prompt.
      - The "after" window is bounded to 60 days; overlap counts retired
        adoptions and the whole window.
      - MSSQL reads `@@ROWCOUNT` explicitly and only releases an applock it
        holds.
      - `dx learn spec` regenerates an accepted proposal's spec.
      - STALE forwards are withdrawn.
      - The kind is renamed `adoption_no_improvement`.
  - **Limits:** never writes to the ledger. No proposal kind relaxes a gate.
  - **Docs:** see `docs/learn.md`.

### Fixed

- The generated task spec's **Base commit** guidance predated task branches
  (0.23.0). It now names the `base_sha` recorded at ADMITTED as the branch
  point in branch mode (`dx run --task-branch`), and `docs/learn.md` explains
  the flow. A regression test pins the guidance.
- Removed `Recommendation.pxx_slug`, a field nothing ever set or read —
  forwarding state is tracked on `ForwardRecord.slug`. JSON stores written
  while the field existed still load (the key is ignored; a test pins this),
  and the UNQUALIFIED SQL Server schema drops the unused column.
- `dx learn` quarantined any pxx run whose `events.jsonl` held a
  `gate_decision` without an `allowed` verdict — but pxx's `transport_retry`
  and `fallback` endpoint-resilience notifications legitimately carry none.
  On the first real-evidence pilot (875 finished runs), this discarded 184
  runs holding 86% of all failures, biasing every rate toward success.
  Exactly those two kinds are now recognized as notifications; any other
  gate decision without a boolean verdict — including a genuine verdict
  gate missing `allowed` or an unknown kind — still quarantines the run.
  Found by the 2026-10-12 pilot.

## [0.23.0] — 2026-10-12

### Added

- **Task branches.** A manifest `branches:` section (`enabled` with no
  default, `base: main`, `prefix: task/`) puts every `dx run` on
  `<prefix><task id>` created at the task's recorded `base_sha` (read from
  its queue file) from a clean checkout on the base branch; pxx keeps
  `--commit` and commits there. After the run the candidate is pinned by a
  `candidate/<task id>` tag (`-2`, `-3`… on a re-admitted id) before EXECUTED
  is recorded — a tag that cannot be confirmed means no EXECUTED row and the
  branch is kept — and the checkout returns to the base with the task branch
  deleted. A run that leaves the tree dirty parks the checkout on its branch
  and exits with the new code `4` (`EXIT_BRANCH_NOT_RESTORED`), distinct from
  `3`: the work may be good, a person is needed at the checkout, and the next
  branch-mode run is refused until it is returned. `dx run --task-branch`
  asserts the mode and is refused when the manifest says inline, so a
  launcher never gets a silent inline run. The bundle gains
  `artifacts/branch.json` and the checks `candidate_tagged` and
  `base_branch_restored`. Nothing reaches the base branch before a human
  merges it (plan D-3, 2026-10-08; AskPS `ps-coding-wp3-design.md`, Kimi
  design review 2026-10-12). See `docs/task-branches.md`.
- **`dx merge` tests the merge before it signs.** With `--repo`, before the
  signature step and before any row: the target must be clean (and on the
  base branch in branch mode), and the candidate must merge cleanly by
  `git merge-tree --write-tree` (git ≥ 2.38). A conflict refuses the gate
  with no row written and the signature still valid; the remedy stated is a
  rework based at the current base, never a rebase or a hand-merge under
  dx's name. A clean merge is a real two-parent merge named by the MERGED
  row.
- **`--allow-already-on-branch`.** A candidate already reachable from the
  target (committed inline, before task branches) is refused before any row,
  and the refusal names this flag. With it, 0.22.0's behaviour: MERGED
  records that no merge commit was created, with the flag named in the
  evidence and a banner printed, like `--force`.
- **`dx doctor` branch posture.** The switch, then each checkout the
  executor role declares: on its base or not, clean or not, stray task
  branches (each with the two commands that return it), candidate tags. ❌
  when branch mode is on and a checkout is off its base or holds a stray
  branch.

### Fixed

- **A conflicting `git merge --no-ff` no longer leaves the checkout
  mid-merge.** `git_merge_no_ff` read HEAD before and after and never git's
  exit status; a conflict raised through the git wrapper after SIGNED was
  appended, leaving SIGNED without MERGED and `MERGE_HEAD` with conflict
  markers in the target (unreachable while every candidate sat on `main`;
  reproduced 2026-10-12 against a real repository). It now aborts the merge,
  names the conflicting paths, and raises; only an exit-zero merge with HEAD
  unchanged is `AlreadyOnBranch`. Through `dx merge` the pre-check above
  means no SIGNED row is written for a merge that cannot land.

## [0.22.0] — 2026-10-06

### Added

- **The reviewer leg.** A manifest `review:` section (`mode: advisory` is the
  only mode this release accepts) makes `dx run` send pxx an explicit
  `--review --review-mode advisory` on every run, never pxx's own default,
  which is blocking. The bundle's `result.review` is read from pxx's run
  record (`gate: "review"` events and `outcome.json`), in one of three
  explicit shapes: ran, requested-but-did-not-run, not-requested. The review
  line in the rendered bundle closes with the recorded mode. `dx doctor`
  prints a reviewer posture per route, grouped by the whole pxx environment,
  and never turns a writer whose model is unset green. See
  `docs/reviewer-leg.md`.

## [0.21.2] — 2026-10-02

### Fixed

- **A REVIEWED row after MERGED is a sample, not a reopening.** Charter
  Decision 0020 item 6 has the other keyholder sample single-reviewer merges by
  appending REVIEWED to the merged task. `ledger_state.current_state` read that
  row as the task's new status, so a sampled task stopped being merged (and
  the recorders refused to write it at all). The row is now counted in
  `TaskState.samples` and the task stays MERGED. A REVIEWED row after
  ABANDONED is unchanged: only merged work is sampled.

## [0.21.1] — 2026-09-30

### Fixed

- **A gate-written REDLINE row names no human.** `record_control_plane_redline`
  copied the task's author into `author_human`, so every review surface read
  the first real one (T-0071) as "Chris Wetzel sent this back" — a decision dx
  made, attributed to a person. The row now carries `author_human: null` and
  `author_seat: null`, the convention the gate's EVIDENCE rows already follow;
  the evidence prefix (`dx.run` / `dx.merge_gate`) says who decided.

## [0.21.0] — 2026-09-30

### Changed

- **A control-plane contact is REDLINE'd the moment `dx run` records
  EXECUTED**, not only when someone tries to merge it. Decision 0020 §3 says
  such a candidate "gets a REDLINE row and is not signable"; in 0.20.0 the row
  was written by the merge gate, which is reached only after a signature was
  made — so the first proving task found the row could not exist without
  asking a keyholder to sign the unsignable. `dx run` now decides the tier
  right after EXECUTED (from the same declaration and chain diff the gate
  uses) and appends `REDLINE` with `dx.run approval_tier=control-plane: …`.
  The gate keeps its backstop for candidates recorded another way; the state
  check refuses a second row. Shared writer `dx.executed.record_control_plane_redline`.

## [0.20.0] — 2026-09-30

### Added

- **`approval_tier` — the merge gate's named check from charter Decision 0020.**
  The candidate's chain diff (the first task's base in the supersede chain, to
  the candidate) decides what the signer may do. `single-reviewer` (the default
  in team mode, read from the executor role's declaration named by the
  manifest's new `approval:` section) lets the author sign their own candidate;
  the SIGNED and MERGED rows then carry
  `sod_exception=author≠reviewer (author signed; scope single-reviewer)`.
  `two-human` keeps today's rule — signer ≠ author — on declared scopes, on any
  candidate touching the **exec surface** (`conftest.py`, `pytest.ini`,
  `pyproject.toml`, `setup.cfg`, `tox.ini`, `noxfile.py`, `Makefile`, `*.mk`,
  `justfile`, `.pre-commit-config.yaml`, `.github/workflows/**`, `tests/**`,
  `requirements*`, `pxx.toml`, pxx's protected prefixes), when no `--repo` is
  given, and when no declaration is configured. A **control-plane** touch
  (RL-008's list) appends a `REDLINE` row and is not signable. Every row records
  `approval_tier=`. New module `dx.approval_tier`; new read-only subcommand
  **`dx tier <task> [--repo] [--json]`** for review surfaces.
- **`mechanism=` on every SIGNED and MERGED row, derived from the ledger's key
  registry** (`docs/keys/REGISTRY.json`: fingerprint, holder, residency,
  registered, retired). `hardware (RL-010: non-exportable key, gesture per
  signature)` or `fallback (RL-010 non-compliant: software key)` — never taken
  from the signer, the caller or a flag. New module `dx.key_registry`.
- **EXECUTED rows carry the executor's provenance** — `run=` `model=` `pxx=`
  (`identity=` when a caller knows it) — as `key=value`, written only when known.

- **`dx doctor --deep` times a 1-token call to each serving model.** Residency
  says a model is loaded; it cannot say a *resident* model is slow. `--deep` does a
  real minimal round-trip and flags anything at/over `--latency-warn-ms` (default
  5000). A slow result is a point-in-time fact — slow *now* — and is reported as
  "node degraded **or** under load", not a diagnosis: a latency reading alone
  cannot separate a persistently degraded node from one merely under concurrent
  load (that is for the operator to establish by re-probing idle / restarting).
  Opt-in because it costs a real call.
- **`dx doctor` probes the psoperator planner endpoint too.** The role-availability
  loop only sees role routes and `gui_verification`; `psoperator.model_endpoint` was
  unprobed — the one endpoint that can be a latent landmine (a model that will not
  load, surfacing only when the desktop agent first runs). Doctor now probes it,
  provider-**autodetected**: an ollama-backed endpoint is checked for *residency*
  (`/api/ps`) so an on-disk-cold model is caught, rather than read "served" off
  `/v1/models` (which lists on-disk models regardless of whether they will load).
- **`dx doctor` reports the evidence store, and a prune rule is documented.**
  Doctor now inventories the default store (`~/.local/state/dx/evidence`) by family
  and count, so it is never an unwatched pile, and flags `dx.merge_gate.v1` bundles
  as ledger-referenceable. `docs/evidence-store-hygiene.md` states the type-based
  prune rule: role-task and gui-verification bundles are unreferenceable and prune
  freely; a merge-gate bundle may be bound by a ledger `EVIDENCE` row (0.18.0/A1),
  so check the ledger before deleting one — never orphan an append-only reference.
- **`dx doctor` probes model availability, not just TCP reachability**
  (`dx.model_probe`). A node answers its port while the model bound to it is on
  disk but not resident, so the tier's tasks pay a cold-load — a delay that stalls
  or fails outright on a constrained node — even though the port reads reachable.
  Doctor now asks each node what it actually
  serves and classifies the bound model: **resident** (ollama `/api/ps`),
  **on-disk-cold** (in `/api/tags`, not `/api/ps` — will cold-load, may stall),
  **not-served** (absent from `/api/tags` or the OpenAI `/v1/models` list —
  misconfigured), or **unreachable**. OpenAI-compatible/vLLM report *served*
  (residency is opaque). It normalizes a trailing `/v1`, carries `PXX_API_KEY`,
  treats any non-2xx/non-object response as unreachable, and never raises into the
  doctor loop.
- **Tail-hash anchoring (`dx.tail_anchor`, Phase A / A5) — the line between
  tamper-evident and tamper-evident *to a third party*.** A hash-chained log is
  only tamper-evident to someone holding an earlier copy; an attacker who owns the
  whole file can rewrite it end to end and recompute every hash. Anchoring reads a
  source chain's current tail and appends it to a **separate**, independently-held
  anchor log that is itself `verify_chain`-verifiable — so an examiner with only
  the cold-storage copy can prove a source was rewritten after it was anchored. The
  anchor log verifies with the reference `tools/verify_chain.py`, the same contract
  dx treats as the ledger.
- **The hardware manifest is generated, not hand-maintained** (`scripts/gen_manifest.py`,
  `config/manifest.template.yml`). Two drifts had no guard: a role card with no tier
  (once left 6 of 40 roles mapped, the rest silently on `default`), and a hand-edited
  manifest diverging from intent (a pre-0.9.1 `screenshot_cmd` survived unnoticed). Now
  `manifest = template (tracked, address-free role→tier) × a per-box fleet binding
  (untracked: router URL + per-tier model)`. The template is the shared contract every
  node agrees on; the binding is the only per-fleet part, so a work fleet (psrouter) and
  a home fleet (labrouter) carry identical intent and differ by one file.
  - **Fail closed:** a malformed binding writes nothing and exits 2 — never a
    half-manifest. Real booleans are required for `unmapped`/`governed`/`force_only`
    (a quoted `"false"` is refused, not silently coerced true); route values must be
    non-empty strings; optional sections must be mappings; the binding must canonicalise.
  - **Declared, not silent:** a tier may mark `governed: false` (an interim unaudited
    route that *names itself* with a required `reason` — the RL-010 marked-fallback
    pattern applied to routing) or `unmapped: true` (a role with no model in this fleet
    falls to `default`, with a required `reason`); `role_overrides` re-tier a role for a
    box's hardware. All three surface in the manifest's `_generated` block. The output is
    stamped with the binding's sha256.
  - A test asserts **every deck card resolves to a tier**, so the 38→40 growth can no
    longer add a card that silently lands on `default`.

### Changed

- **Signature verification imports only the registry's active keys.** A key
  file the registry does not list is an error, not a key; a retired key leaves
  the keyring (its file stays so past rows verify by hand); the registry's
  `holder` must equal the key's uid name. A ledger without a registry verifies
  nothing — the mechanism must be recorded, so it cannot be assumed.
- **A task with no `author_human` is refused at the merge gate.** It used to
  warn and proceed: the separation check passed vacuously over nobody.
- `--force` names the tier check among the gates it bypasses.
- The merge bundle's manifest and README carry the tier, its reasons, and the
  exception when one applies.

- **The RL-010 mechanism is now derived from the *actual* signer at the harness
  boundary, never from a caller string.** `build_approval_record`,
  `run_full_loop`, and `run_stale_refusal` take a `resolve_residency` resolver
  (called with the verified signer's fingerprint) instead of a `residency:` string
  — closing a laundering hole where a caller could have paired a software signer
  with `residency="card"` and produced a hardware-standard receipt. Synthetic tests
  inject a resolver; the live runner resolves each signer against gpg.
- The three-act harness re-observes the world in Act 1 (execution-time
  re-verification is real, not vacuous) and the stale-refusal path records the
  executor being *reached* without delegating to it and appends no `EXECUTED` row
  on a setup error.

### Fixed

- **A vision model that stopped mid-generation was recorded as having answered,
  and a resident model answering `?` for every token read green to `doctor`.**
  Both found on the first live run of the three-valued verdict, against a
  throttled 8 GB node. Ollama returned HTTP 200 with `done: false` and 31
  question marks; `dx verify-gui` parsed the placeholder, reached `no_verdict`
  for the wrong reason, and the receipt's `vlm_answered` check said true.
  `_verify_with_vlm` now classifies the body before parsing: `done: false` is
  `VLM error: generation aborted`, an `error` body is `VLM error: …`, and a body
  without a `done` key is tolerated. The receipt then says the model did not
  answer, and keeps the placeholder as evidence. `doctor --deep` gains a sanity
  check on its 1-token ping — `Latency.sane` is false when the generation was
  aborted, the text is empty, or it is nothing but `?`/U+FFFD — and prints the
  line amber with "model may be degraded, reload it". `ok` keeps meaning the
  call returned; unknown response shapes are reported sane, not insane: this
  flags garbage, it does not certify sense.

- **`dx doctor` matched model names by exact membership, so an Ollama binding
  written the way Ollama itself resolves names read `not-served`.** `qwen2.5-coder`
  against a node serving `qwen2.5-coder:latest` — or `Qwen2.5-Coder`, or
  `library/qwen2.5-coder:7b` — was reported as "not pulled on this node", and the
  resident-vs-cold distinction missed the same way. Names now resolve the way the
  backend does: Ollama drops `library/` and the registry prefix, lower-cases, and
  gives a bare name `:latest` (a digest reference resolves only to itself);
  OpenAI-compatible ids stay exact. `ModelAvailability` records `resolves_to`, and
  doctor prints it. A `not-served` result now carries a **did you mean** hint —
  `qwen2.5-coder` against `qwen2.5-coder:32b-instruct-q4_K_M` names it; several
  candidates are listed as ambiguous — as text only; the status is never changed
  by a guess. Measured against a 42-shape hand-labeled corpus
  (`tests/fixtures/model-names.jsonl`): resolution 42/42 (was 34/42); the hint
  heuristic agreed with a dev-time labeling pass on 24 of the 26 not-served rows.

- **Evidence bundles were a raw pipe, not a filtered sink (RL-011).** `dx run`
  wrote `changes.patch`, `git-status.txt`, `prompt.txt` and `command.txt` (the
  full pxx argv, prompt included) straight from `git diff` and the command line;
  `dx verify-gui` put the model's reply verbatim in `manifest.json` and
  `README.md`. A task touching a `.env`, a fixture with a token, or a `--message`
  with a pasted credential landed that string in a receipt, and `SHA256SUMS` then
  certified it — with no way back, since a bound bundle is append-only in effect.
  Every bundle family now passes through one choke point in the writer: text
  artifacts, every string field of the manifest, and the README are run through
  `dx.redact` (the floor `DevSwarmX/harness/redact.py` guards the
  ledger with — private keys, API keys, tokens, JWTs, URL credentials,
  `secret = "…"` assignments, plus Basic auth headers and prefixed or camelCase
  assignment keys such as `auth_token` and `authToken`) before anything is written. A hit becomes
  `[REDACTED:<label>]` in place; the manifest records `redaction.findings` and
  the pattern-set version, a `redaction_applied` check names them, and the
  README gains a `## Redaction (RL-011)` section. Flag, never fail: the run
  still gets its receipt, with the secret gone and the fact that one was there
  kept. Secrets only, floor only — no `gitleaks` in the receipt path, so the
  suite stays hermetic and the same run always produces the same bundle.

- **`dx verify-gui` read the vision model's reply with `startswith("YES")`, so
  "no answer" and "no" were the same bit.** A reply of `Yesterday's result is
  still displayed` passed; `**YES**` and `Answer: YES.` failed; an empty reply, a
  transport error, a refusal and a real NO all produced identical `FAILED`
  receipts. Against a 24-reply hand-labeled corpus the parser scored 0.67 and
  recorded 8 no-verdict replies as failed screens. The verdict is now
  three-valued — `met`, `not_met`, `no_verdict` — read strictly from the first
  word the prompt asked for, after markdown wrapping; a reply that does not open
  with YES or NO, or opens with one and immediately says the other, is
  `no_verdict` with the reason recorded. dx does not interpret prose (RL-007: the
  model drafts, code decides). `result.passed` is true only for `met`; the bundle
  gains `gui_verification.verdict` and a `verdict_reached` check so a silent model
  is never evidence of a defect; `--json` gains `verdict`; `dx merge --verify-gui`
  records `gui.verdict` and reports "no verdict" as its own failure. Exit codes
  are unchanged. `verify_gui()` and `_verify_with_vlm()` now return
  `(Verdict, str)`. Measured with `~/ai/review/typesafe/` (DevSwarmX decision
  0018): Jev labels the corpus at dev time; the deterministic parser ships.

- **`RELEASE_READINESS.md` carried a stale card count of 38 against the real
  40-card deck, and the count guard could not see it.** The guard had already been widened once, from
  README-only to a hardcoded two-file tuple whose docstring told the next author to
  "extend the tuple" — so three docs that state a count were never checked, two of
  them correct only by luck. It now reads **every tracked `*.md`** and carries no
  file list at all, the same shape as the red-line address guard beside it and the
  evidence-store guard below. Markdown only, deliberately: prose stating a count is
  a claim about the real deck, while a count in test code describes its own fixture.
  Widening the file scope then exposed a second narrowness in the *patterns* —
  a bare `N cards` with no "role", and the hyphenated `N-card deck`, both
  escaped — so the
  phrasing list is now one general form rather than a catalogue of the sentences
  we happened to write, and a test asserts every pattern still fires.
- **A stale card count and a *historical* one are not the same thing, and the
  guard could not tell them apart.** Widening it flagged an accurate description
  of the archived predecessor deck, plus a captured `dx roles list` transcript in
  a dated checkpoint — correcting either would have replaced a true record with a
  false one. A count may now be exempted by a `<!-- deck-count: historical - why -->`
  marker that **requires a reason**, which is the `governed: false` posture the
  manifest generator already uses: declared, visible in the diff, never a silent
  exclusion list. A bare marker with no reason does not exempt, and the marker
  covers only its own line and the one beneath it.
  The recurring lesson, now three layers deep: a check that needs manual
  extension is one forgotten edit from silence — and each fix for it has its own
  narrow axis. (Fittingly, the widened guard's first catch was an earlier draft
  of this very entry, which had restated the stale count in the canonical
  phrasing.)
- **A `dx merge T-0001` transcript test leaked a real bundle into
  `~/.local/state/dx/evidence` on every run.** It shelled out to `dx merge` with a
  custom subprocess env that dropped the conftest `DX_EVIDENCE_DIR` redirect (and
  used the real `HOME`), so a green merge wrote to the default store. The test now
  sets `DX_EVIDENCE_DIR` in the subprocess env, and a session-scoped conftest guard
  fails the suite if any test ever writes into the real store again.
- `tail_anchor` matches a source by exact identity (not a string prefix) and
  rejects a `tail_hash` that is not a 64-char sha256 hex digest, so a source whose
  name shares a prefix with another, or a non-hex tail, cannot poison a comparison.
- A single moved binding now reads `1 binding moved` rather than the ungrammatical
  `1 binding(s) moved`.

## [0.19.0] — 2026-09-10

### Added

- **The RL-010 approval seam for staged actions** (DevSwarmX Decision 0017;
  sovereign HITL roadmap, Phase B). Three gates, each built tests-first,
  because each is a thing a green checkmark could otherwise launder past:
  - **Key residency is a discriminator, not a word.** `dx.approval_key`
    reads `gpg --with-colons --list-secret-keys` field 15: `+` for an
    on-disk secret, `#` for an absent one, the token serial only for a
    smartcard stub. A real approval row claiming the RL-010 standard
    requires the card shape; the residency check runs where the row is
    produced, because verification holds only public keys and cannot see
    residency. Pinned against both a real generated software key and the
    documented card format.
  - **The mechanism is derived by the verifier, never asserted by the
    signer.** `approval.mechanism` is set from the key's residency; a
    software key whose row *claims* the hardware standard is refused as
    laundering, and the bundle writer rejects any approval whose mechanism
    is not a verifier-derived value — the 0.15.0 unmarked-fallback lesson:
    a weak approval must not wear a strong label.
  - **The staleness gate is the runner's re-verification, not the
    scenario.** `execute_approved_stage` re-observes the world at execution
    time and re-checks all four bindings (ledger head, frame hash, payload
    hash, bundle hash) against the approved row; if any moved it refuses,
    names the binding, and the executor is never called. An approval means
    this exact world-state — new head, new frame, new payload -> stale ->
    re-review (RL-003).
- The hermetic test double is barred by construction: doubles register
  under `docs/keys/test-doubles/`, which the real keyring builder never
  reads — the 0.10.0 fake_ledger lesson. A double-signed row fails
  verification even when every policy field is green.

Tests: 29 new across the seam (2 gpg-backed, collected-but-skipped without
gpg so collection stays stable). Full suite 494 passed. Closes #2.

## [0.18.0] — 2026-09-10

### Added

- **The ledger commits to its evidence, not just to the event.** After a green
  `dx merge`, dx appends an `EVIDENCE` row whose value is `dx.merge_gate.v1
  sha256:<digest>` — the SHA-256 of the bundle's `SHA256SUMS`, one hash that binds
  the whole bundle. So the append-only, hash-chained ledger now commits to the
  receipt: swap a bundle after the fact and the row that names it no longer
  matches, and any later approval signature over the head transitively covers it.
  Previously the chain recorded that a merge happened and said nothing about what
  was produced. `evidence.bundle_digest(dir)` exposes the value; it is a hash, not
  a secret (RL-011).
- The binding rides the existing `action` enum (`EVIDENCE`) — no charter change —
  and is announced on **stderr**, so `dx merge`'s stdout stays the pinned RL-003
  transcript. It is best-effort: a receipt that cannot be bound warns, it never
  undoes a completed merge. Verified live against a copy of the reference ledger —
  the EVIDENCE row's digest matches the bundle and `verify_chain.py` passes with
  the extra row.

## [0.17.0] — 2026-09-10

### Added

- **`dx.staged_action.v1` — the staging-layer evidence family** (sovereign HITL
  roadmap, Phase B.2). A staged action is a *proposal*: an ordered multi-step
  sequence bound to a perceived world-state, filed for a human to approve. The
  bundle stores the sequence (`artifacts/staged_sequence.json`, element-ID bound),
  a per-action and **bundle-level** risk class, the world-state bindings (frame
  hash, ledger head, trigger rule), the named human seat it routes to, an optional
  approval record, and a boundary block whose lead line is that a stage is a draft
  to approve, never an act. Same shared writer, `SHA256SUMS`, mandatory boundary;
  a rejected or stale stage gets a bundle too. Rows carry hashes only (RL-011).
- **`classify_bundle_risk`** — the deterministic aggregate-risk rule as testable
  dx code: any T3 hard-blocks; cross-application reach, aggregate diff over 80%,
  more than 25 actions, or any sensitive target each floor the bundle at T2. The
  case the rule exists for — thirty individually-T1 edits at one form escalating to
  T2 — is pinned by test.
- The staging pair of role cards ships alongside in `sdlc-agent-roles`:
  `workflow-stager` (the Anchored agent that drafts and stops) and
  `workflow-operator` (the Anchored human seat that approves), split so the builder
  of a proposal is never its approver. Both refuse `dx run` with exit 2.

### Note

- The ledger integration rides the existing `action` enum
  (`EVIDENCE → REVIEWED → SIGNED → EXECUTED`) rather than adding row types — no
  charter change. The cleaner six-row-type taxonomy is kept as long-term vision.

## [0.16.0] — 2026-09-09

### Changed

- **A non-zero `pxx` exit that still changed the scope is no longer reported as a
  flat failure.** A model that reaches for a shell `pxx` fail-closes on (no
  safeguard configured) can exit non-zero *after* writing correct code — the
  "non-zero but green" case. `dx run` now distinguishes it: when the run exits
  non-zero **and** the scope changed, it prints `pxx exited N, but the scope
  changed — a non-zero exit is not proof the work is wrong` and points at the
  bundle, rather than `pxx task failed`. A genuine failure that wrote nothing
  still gets the plain failure line the tutorial pins. The exit code stays
  `3` in both cases: the exit code is the tool's, the judgement is the
  operator's, and the evidence bundle's `produced_changes` check already carried
  the honest signal. `USAGE.md` explains the distinction.

## [0.15.0] — 2026-09-09

### Added

- **`dx merge` writes a `dx.merge_gate.v1` evidence bundle** — the third and
  last evidence family the module reserved names for. It records the RL-003
  decision and its facts: the ledger head the signature was checked against, the
  verified signer, whether separation of duties held (and that it was unenforced
  when the ledger has no `author_human`), any advisory GUI check, and the merge
  commit when `--repo` performed a real `git merge --no-ff`. A refused merge
  gets a bundle too, carrying the failure reason — a merge the gate stopped is
  evidence worth as much as one it passed. Same `--evidence-dir` /
  `DX_EVIDENCE_DIR` / `--no-evidence` controls as the other families.
- The bundle path is announced on **stderr**, so `dx merge`'s stdout stays the
  byte-for-byte RL-003 transcript the tutorial pins. The gate flow is unchanged;
  a thin wrapper catches its exit and emits the bundle from the record the gate
  accumulated, on both the passing and failing paths. A `--force` bypass writes
  nothing (no gate ran), exactly as before.

## [0.14.0] — 2026-09-09

### Added

- **`dx doctor` probes observer health** — the second half of ROADMAP §3.1's
  acceptance ("dx doctor sees the observer without manual intervention"). When
  `PSOPERATOR_OBSERVER_ATTESTATION_KEY_PATH` is set — the signal that this box
  uses `--observer` — doctor asks the running observer for its health and prints
  its epoch and attestation key id, or a non-critical warning if it is down. An
  install that never uses the observer sees nothing about it. The psoperator
  import sits behind `_observer_health`, a seam the tests patch, so doctor is
  still testable with psoperator absent.

### Operational (ROADMAP §3.1, on a work node)

- The PSOperator observer now runs as an OpenRC service (`psoperator-observer`,
  `need xvfb`, on `DISPLAY=:99`), so `dx verify-gui --observer` binds without a
  hand-started observer and survives a reboot. Verified: service healthy,
  `--observer` bound with `signature_verified` and `frame_hash_matches` true and
  no manual start. §3.1 is closed for the GUI-verification topology; the
  gatekeeper/executor services (the input-injection path) remain out of scope.

## [0.13.0] — 2026-09-09

### Added

- **`dx verify-gui --observer` binds a verified PSOperator observer attestation
  to the frame** — the remaining half of ROADMAP §1.3. The observer signs a
  perception snapshot (element inventory + `frame_hash = sha256(raw RGB pixels)`)
  under an owner-only key; `dx.observer` verifies that signature, checks the
  envelope has not expired, and recomputes the RGB hash of the exact bytes the
  vision model was shown, requiring it to match. On any failure — bad signature,
  expired, or a frame that is not the frame attested — it fails closed rather
  than record provenance it cannot stand behind. The verified attestation
  (key id, epoch, nonce, issued/expires, frame hash, signature) lands in the
  bundle under `gui_verification.observer`, with an `observer_attested` check and
  a boundary line explaining it is provenance for the pixels, not a judgement of
  them. `TestObserverAttestation` (hermetic, against a provisioned test key and a
  synthetic signed snapshot) pins the three failure modes.
- psoperator and Pillow are optional; `dx.observer` imports them lazily, so `dx`
  runs without them unless `--observer` is used. mypy is told they are untyped.

### Still open (ROADMAP §1.3 / §3.1)

- The binding holds when the screen is static between dx's capture and the
  observer's — the normal case for a settled window. The live end-to-end still
  wants the observer running as a service with a provisioned key (§3.1); until
  then `--observer` is exercised hermetically and on demand, not by default.

## [0.12.0] — 2026-09-09

### Added

- **`dx verify-gui` writes a `dx.gui_verification.v1` evidence bundle** — ROADMAP
  §1.3. The screenshot handed to the vision model is stored verbatim under
  `artifacts/screenshot.png`, beside the model's YES/NO answer, the expected
  text, and the model/endpoint. The whole point of the family: a later reader
  looks at the exact frame that was judged, not a re-capture or a one-line
  verdict. `sha256sum -c SHA256SUMS` covers the PNG, so a mutated screenshot
  fails verification — there is a test that it does.
- The bundle's `boundary` leads with RL-007: the model's answer is advisory
  evidence, never a proof, and `dx merge` still requires a GPG signature. The
  writer refuses an empty boundary here exactly as it does for `dx.role_task.v1`.
- Emission is on by default with the same controls as `dx run` —
  `--evidence-dir` / `DX_EVIDENCE_DIR` / `--no-evidence` — plus `--task` for the
  id it files under (default `verify-gui`). A failed check still leaves a bundle;
  an unwritable bundle fails closed, so a receipted verification that produced no
  receipt is reported as a failure rather than a clean pass.
- `evidence.py` grew a shared writer core (`_finalize`) so both families share
  the directory layout, `SHA256SUMS`, and the mandatory-boundary check, and it
  now supports binary artifacts. The test conftest redirects `DX_EVIDENCE_DIR`
  to a throwaway dir for every test, so no test can write into the real store.

### Still open (ROADMAP §1.3)

- The bundle closes the receipt half. PSOperator's observer is still not in the
  loop, so a signed observer envelope does not yet back the frame — that stays
  the remaining cap under §1.3 / §3.1.

## [0.11.0] — 2026-09-09

### Added

- **`dx verify-gui`'s VLM wait is configurable.** `DX_VLM_TIMEOUT`, or
  `gui_verification.timeout_s` in the manifest, overrides the 30 s default; the
  env var wins over the manifest. A large vision model on a cold load can take
  well over 30 s to answer, so a slow or memory-tight box was seeing every check
  fail with `VLM error: Read timed out` — a real box (an 8 GB M1) hit exactly
  this. The default is unchanged, so nothing already working changes. A
  non-numeric or non-positive value is a `GuiConfigError`, not a silent fallback.
  `TestVlmTimeout` pins the default, both override paths, the two rejections, and
  that the resolved value is the timeout actually handed to `requests.post`.

## [0.10.0] — 2026-09-08

### Added

- **`dx merge` performs the merge and appends to the ledger.** ROADMAP §1.2, the
  second and last of the deliberate pipeline stubs. `src/dx/ledger_writer.py`
  carries the ledger's invariants rather than the CLI's: append-only (RL-009),
  SCHEMA.md canonical form, and a `MERGE_LOCK.json` held for the duration.
  `dx merge <task> --repo <path>` performs `git merge --no-ff` of the queue
  file's `sha`; without `--repo` the approval is recorded and dx says plainly
  that it merged nothing.

  **The sequencing trap is handled, and tested.** Appending moves the head an
  approval binds to, so verification happens before any append and the head is
  re-read between the `SIGNED` and `MERGED` rows. Reusing the pre-append head
  writes a row one behind and breaks the chain; `append_row` refuses it, and
  `TestTheSequencingTrap` proves the refusal. Run `dx merge` twice and the second
  run is correctly rejected as stale — that is the mechanism working.

  **`--force` writes nothing.** It bypasses the gates, so dx will not append
  rows: the ledger would otherwise attest to a check that did not happen. Its
  message says so instead of the old "stub" text.

### Fixed

- **A test was writing to the operator's real ledger.**
  `test_the_green_merge_transcript_is_reproducible` shells out to `dx merge`,
  which resolves to `~/ai/devswarm-ledger-reference` when `DX_LEDGER_REPO` is
  unset. That was harmless while merge only read; the moment it grew teeth,
  every suite run appended `SIGNED`, `MERGED` and `UNLOCK` commits to the
  working clone. Restored from `origin/main` — nothing was pushed, so the
  published ledger was never affected. Transcript tests now run against a
  disposable copy, and a full suite leaves that repository byte-identical.

  The lesson generalises: a test that was safe against a read-only command
  becomes a mutation when the command changes, and nothing about the test has to
  change for that to happen.

- **`fake_ledger` was a fiction that only worked while nothing wrote.** Its stub
  `verify_chain.py` printed a head unrelated to its own rows, which carried no
  `prev_hash` at all. `append_row` cross-checks the verifier's claimed head
  against the actual last row and refused it — correctly. The fixture is now a
  real chain in a real git repo, with the head computed from the rows.

- `TestCanonicalFormMatchesTheVerifier` imported `verify_chain.py` from the
  operator's clone, leaving `__pycache__` in it. It copies the file out now: a
  test has no business writing anything into the ledger repository.

## [0.9.1] — 2026-09-08

### Fixed

Two defects in the 0.9.0 evidence bundles, both found by using `dx` to build
`dx` — neither was visible from reading the code, and the suite was green
through both.

- **A run that changed nothing was recorded as a success.** The first factory
  run reported `COMPLETED` after 11 rounds and 198k tokens without writing a
  file. pxx exited zero, so `result.passed` was `True` and every check was
  green — an empty run reading as an accomplishment. Bundles now carry a
  `produced_changes` check. A no-op is recorded, not failed: some tasks
  legitimately change nothing. It must simply be visible in its own receipt.
- **`produced_changes` then reported a real run as zero changes.** It was
  derived from `git diff <base>`, which shows *tracked* changes only — so a
  brand-new file, the most common shape of a successful task, was invisible to
  it. It now comes from `git status`, which sees untracked paths, and the
  `boundary` block says the patch covers tracked changes only.

The second is the same mistake as the first: deriving "did anything happen" from
a signal that cannot see the answer.

### Added

- `docs/admissions/T-1102-ledger-append.md` — the admission record for ROADMAP
  §1.2, drafted by `dx run --required_role tech-lead` against the lab vLLM node
  and accepted after review. Its §4 independently states "stop and open a new
  admission rather than widening this one" — the discipline T-1101 broke.


#### Also in 0.9.1 — from a second session, landed 2026-09-09

The `verify-gui` capture fix below shipped on `main` under the same version number
while the evidence-bundle work above was in flight on a branch; both are in the
0.9.1 tree, so both are recorded here.

### Fixed

- **The default `screenshot_cmd` did not produce an image.** `import -window
  root -` makes ImageMagick write **PostScript** to stdout, not PNG, and nothing
  checked — so `dx verify-gui` base64-encoded a PS document and sent it to the
  vision model as a screenshot. Every manifest seeded by
  `setup_dependencies.sh`, the tutorial's example and the module default all
  carried it. The default is now `import -window root png:-`, which forces the
  format. **If your manifest was seeded before 0.9.1, change it** — the old
  string is now rejected loudly rather than forwarded silently.

### Added

- `_capture_ssh` checks the PNG magic bytes and fails with a `capture error`
  naming the fix. `TestCaptureMustBePng` pins both directions: PostScript is
  rejected with the hint, and a real PNG reaches the VLM unchanged.

### Verified

- `dx verify-gui` has now run against a live desktop for the first time: an
  Xvfb + Openbox session on a headless Linux box, captured over SSH, checked by
  a local vision model. A matching expectation returned YES in under five
  seconds; a mismatched one returned NO. That is the SSH-capture path only —
  ROADMAP 1.3 remains open because no `dx.gui_verification.v1` bundle is
  written and PSOperator's observer was not involved. Two operational notes
  from that run: the VLM call is capped at 30 s, so a cold model that takes
  longer to load fails with `Read timed out` until it is warmed; and macOS
  refuses screen reads from SSH-spawned processes until the sshd wrapper is
  granted Screen Recording, so a Mac needs that one-time approval before it can
  be an `ssh_host`.

## [0.9.0] — 2026-09-08

### Added

- **`dx run` writes `dx.role_task.v1` evidence bundles.** ROADMAP §1.1, the
  first of the two deliberate stubs to close. A bundle is a directory —
  `README.md` for a human, `manifest.json` for a machine, `SHA256SUMS` for
  tamper-evidence, and artifacts beside them: the injected prompt, the resolved
  endpoint/model/provider, the scope diff, git status. Verification is
  `sha256sum -c SHA256SUMS` on any POSIX box with no Python and no network.

  Shape comes from `VISION.md § Reference formats`, drawn from surveying 111
  real bundles in `cdnwetzel/camelid`. It was implemented, not redesigned.

  Bundles land in `~/.local/state/dx/evidence` by default — deliberately outside
  the repository under edit, so receipts never end up in the tree pxx is
  committing. `--evidence-dir` and `DX_EVIDENCE_DIR` override; `--no-evidence`
  skips emission, and skips the git probe with it so it genuinely costs nothing.

  Three decisions worth naming:

  - **Evidence must not perturb what it observes.** pxx's stdout is *not*
    captured. `cmd_run` hands pxx the inherited fd deliberately, and interposing
    a pipe changes what pxx sees — the same class of mistake as measuring a
    circuit with a meter that loads it. The `boundary` block says the transcript
    is absent rather than pretending otherwise.
  - **Failed runs get bundles too.** A store that only records successes is a
    highlight reel.
  - **An unwritable receipt fails the run closed**, at `EXIT_ERROR` — not
    `EXIT_TASK_FAILED`, which would report a task that succeeded as one that
    failed. A receipted run that produced no receipt is not a receipted run.

- **`boundary` is enforced, not documented.** `write_bundle` refuses to emit a
  bundle whose boundary block is empty, and leaves nothing on disk when it
  refuses. What a bundle claims is a `compliance-privacy` judgement and that
  card is Anchored, so the wording is policy text carrying a comment saying so.

- `docs/admissions/T-1101-evidence-bundles.md` — the task admission record this
  work was done under, issued per the `tech-lead` card's seven-point format.
  `backend-engineer` requires one as an input and there wasn't one; its absence
  is why §1.1 was described rather than executable. First time dx's own
  development has been governed by the deck dx enforces.

### Fixed

- Inserting the evidence hook split the `# unbounded:` justification from the
  `subprocess.run` it annotates, and `test_every_subprocess_run_in_the_package_is_bounded`
  caught it. The comment is back against its call. A justification that has
  drifted away from the thing it justifies is worse than none — it reads as
  covering the wrong line.

## [0.8.1] — 2026-09-08

### Fixed

- **`TUTORIAL.md` §7 told readers to run a command that fails.** It showed
  `dx merge T-0007` — a task that exists only in a private operational ledger.
  Once `0.7.0` repointed `DEFAULT_LEDGER_REPO` to the public reference ledger,
  every new reader got `queue file not found` from the section demonstrating the
  project's central gate. §7 now uses `T-0001`, and shows the transcript that
  release made possible: an **all-green merge**, four checks, exit 0.
- **§6 quoted a superseded failure line and the wrong exit code.** It showed
  `❌ pxx task failed.` and "exit code 2" — both changed by `0.7.1`, which moved
  a failed task to `3` precisely so it could not be mistaken for the Anchored
  refusal that owns `2`. A tutorial quoting the old line teaches the old
  contract.
- §7 claimed the fully-green happy path was "still not demonstrated live". It
  is, now, against the reference ledger with a real `gpg --verify`. The boundary
  was rewritten to say what is actually still missing: the RL-010 *ceremony* — a
  signature made interactively, over a ledger whose rows attest to real work.

### Added

- `TestMergeTranscriptFidelity` — §7's transcripts are re-run and required to
  match, and the task id shown must exist in the ledger `dx` defaults to. §6's
  failure line and exit code are pinned to what `cmd_run.py` emits. Neither
  section was checked before, which is why both broke silently under 337 green
  tests.
- CI clones `devswarm-ledger-reference` as well as the role deck, so those
  guards run rather than skip.

### Changed

- `checkpoint.md` rewritten as a resume document again: the go-live block was
  still headed `v0.6.2`, its evidence table cited a test count four releases old,
  and four session narratives had accumulated below it. Detail belongs here in
  `CHANGELOG.md`.
- `RELEASE_READINESS.md` marked as a historical record and its repo table
  corrected — it still told readers the ledger was private and blocked.
- The README's first screen said `dx` routes to "whatever speaks vLLM or Ollama".
  It speaks anything OpenAI-compatible; the same undersell was fixed lower down
  in 0.8.0 and missed here.

## [0.8.0] — 2026-09-08

### Added

- **`openai-compatible` is documented, with a provider table.** `pxx` has always
  accepted it — and treats an unrecognised provider as OpenAI-compatible rather
  than failing — but `dx`'s README listed only `ollama | vllm | openai`. Anyone
  running llama.cpp, LM Studio, TGI, LiteLLM or a hosted API read that list and
  concluded `dx` was lab-specific. It is not: wiring it to another inference
  stack is a manifest edit, not a code change, and routing is per-role so
  different roles can sit on different backends. Verified end-to-end against a
  generic `openai-compatible` route.
- The README now says `PXX_API_KEY` reaches `pxx` (`dx` passes the environment
  through untouched), so authenticated endpoints need no `dx` change.

### Changed

- **A trailing `/v1` on an endpoint is now corrected instead of merely warned
  about.** `pxx` appends its own suffix, so `.../v1` was probed as
  `/v1/v1/models`, 404'd, and failed every task with `MODEL_UNAVAILABLE`. It was
  documented in four places — tutorial, troubleshooting row, manifest comment,
  doctor warning — and documenting a footgun four times had not removed it,
  because hosted OpenAI-compatible services publish their base URL *with* the
  `/v1`. Pasting the vendor's own string is the common case, not carelessness.

  `normalize_endpoint()` strips trailing `/v1` segments and `dx run` announces
  the change on stderr; `RoleRoute.endpoint_raw` carries the original so the
  correction is never silent. `dx doctor` still flags the manifest so the file
  ends up saying what actually runs.

  Parsed, not string-suffixed: `http://v1` ends with the characters `/v1` while
  its path is empty and its *host* is `v1`, and a naive `endswith` strip turns
  it into `http:/` — a broken endpoint from the function meant to unbreak them.
  There is a test for exactly that, and the whole set was checked by reverting
  to the naive implementation and watching four cases fail.

## [0.7.2] — 2026-09-08

### Fixed

- **A real lab address reached a tracked file.** `VISION.md`'s red line is "no
  real lab addresses in tracked files" and the go-live claim was "0 lab
  addresses in the tree **or** the full git history". The guard enforcing it
  (`test_no_real_addresses_leaked_back_in`) only ever read `TUTORIAL.md`, so
  writing one into `checkpoint.md` — while documenting the fix for exactly this
  problem in `psoperator` — passed 327 green tests and was pushed as `e066854`.

  Scrubbed from the tree. It cannot be removed from history without a
  force-push, which the branch ruleset now forbids and which is the wrong trade
  on a published repo, so the privacy claim in `checkpoint.md` is scoped to say
  the tree is clean and the history is not.

### Added

- `TestNoLabAddressesAnywhere` — the red line is now enforced across **every
  tracked text file**, not one document. RFC1918 and RFC6598 are rejected;
  loopback and the RFC-5737 documentation ranges are allowed, because those are
  what examples should use. Reports `file:line`, and carries a self-test so a
  pattern that silently stops matching fails the build.

  The narrow guard was the actual defect. A red line enforced on one file is a
  red line that reads as enforced and is not.

## [0.7.1] — 2026-09-08

### Fixed

- **`dx run` let pxx forge an Anchored refusal.** It returned pxx's exit code
  verbatim, and `2` is `dx`'s code for "governance refused this role". pxx exits
  2 in the wild — a missing shell safeguard does it — so a caller could read
  exit 2 and conclude policy had refused the run when in fact the run was
  allowed and the work failed. Those demand opposite responses: "you are not
  permitted to run this" versus "fix your task".

  A downstream failure is now `3`, and pxx's real code moves into the message
  (`❌ pxx task failed (pxx exit 2).`) rather than being returned. Exit codes are
  named constants in `cmd_run.py`; `2` is reserved for `dx`'s own decision and
  is no longer reachable from a subprocess.

  Found by running a real `dx run` end-to-end after the 0.7.0 rename, not by
  reading the code.

### Added

- `TestExitCodeContract` in `tests/test_docs_consistency.py` — the README's
  exit-code line is now machine-checked against the constants in both
  directions (no undocumented code, no documented code the CLI cannot produce),
  plus a guard that fails the build if `cmd_run` ever returns a subprocess's
  exit code again. Each guard was verified to fire by reintroducing the defect.

## [0.7.0] — 2026-09-08

### Changed

- **Every dependency is now a public, MIT-licensed repository.** The role deck
  moved to `sdlc-agent-roles` (public, MIT — the superset that replaced the
  archived `claude-sdlc-roles`), and `dx merge` now defaults to
  `devswarm-ledger-reference`, a public reference ledger carrying synthetic rows
  and one real GPG signature. The live operational ledger stays private and is
  reached by setting `DX_LEDGER_REPO`.

  Defaults changed accordingly, which is breaking for anyone relying on them:

  | | Was | Now |
  | --- | --- | --- |
  | `DEFAULT_ROLES_PATH` | `~/ai/claude-sdlc-roles/skills/sdlc-role/roles` | `~/ai/sdlc-agent-roles/skills/sdlc-role/roles` |
  | `DEFAULT_LEDGER_REPO` | `~/ai/devswarm-ledger` | `~/ai/devswarm-ledger-reference` |

  Both remain overridable by `DX_ROLES_PATH` and `DX_LEDGER_REPO`.

### Removed

- **The `gh auth login` requirement.** `setup_dependencies.sh` no longer
  preflights the GitHub CLI or branches its clones through `gh repo clone` —
  nothing it fetches is private any more. `gh` is no longer a prerequisite
  anywhere in the install path.
- **The README's "Before you clone" section**, added one release ago in 0.6.2 to
  warn visitors that two integrations were private repos. Its reason to exist is
  gone. In its place, a "Reproducing this" section naming all five repos and how
  each is obtained.

### Fixed

- The hermetic-guard test's rationale said "private sibling repo". The repos are
  public now, so the rule was restated around what it actually protects: the
  README's claim that `pytest` runs with nothing but this repository. The rule
  itself is unchanged — a test that hard-requires a clone still needs a skip
  guard.

## [0.6.2] — 2026-09-08

### Added

- **A "Before you clone" section at the top of the README.** Two of the four
  integrations — `claude-sdlc-roles` and `devswarm-ledger` — are private repos,
  and that fact was buried in the Dependencies section. A visitor would follow
  the quick start and meet it as a 404. It is now the first thing after the
  intro, with a table of what does and does not work without them, and a
  pointer to the test suite as the surface built to be evaluated from outside.
- The README's test count is now checked against the real collected count, so
  a number a reviewer would reasonably trust cannot quietly drift.

## [0.6.1] — 2026-09-08

Go-live pass. Every claim in `TUTORIAL.md` was re-run against the real lab and
checked against actual output rather than assumed.

### Fixed

- **`dx run`'s status line printed after the output of the command it
  announces.** `print()` buffers when stdout is not a tty, while pxx writes
  straight to the inherited descriptor, so a piped or redirected run transcript
  read out of order. Same defect fixed in `dx merge` in 0.3.0; a run transcript
  is evidence too. All of `cmd_run`'s status output is now flushed.
- **`TUTORIAL.md` §6 contradicted its own instructions.** It told the reader to
  `export PXX_ALLOW_UNGATED_SHELL=1`, then showed a transcript captured without
  it — a failing run, exit 2. A reader following the steps literally gets a
  *successful* run with different output. The success path is now the primary
  transcript, with the `[HOOKS_MISSING]` failure kept as the documented
  what-if-you-skipped-it case.
- **`TUTORIAL.md` §5 showed output the command cannot produce.** The
  `dx roles list --fit High` block had column widths from before the
  hardcoded-width fix; widths are computed from the filtered data, so that
  command has never printed that table. Recaptured from a real run.
- The tutorial's `dx --version` comment still said 0.3.0, and its closing
  boundary paragraph still said the merge gate had only ever passed all-green
  against a *stubbed* signature — untrue since 0.4.0 added real-key coverage.

### Added

- `TestTutorialFidelity` in `tests/test_docs_consistency.py`. It re-runs
  `dx roles list --fit High` and fails the build if the shown transcript drifts,
  checks the version comment against the package, and asserts the address
  substitution stays declared and the boundary paragraph stays present. The
  tutorial's worth rests on "every output was captured from a real session", and
  that claim had already decayed once without anyone noticing.

## [0.6.0] — 2026-09-08

Two more fail-opens, both found by feeding odd input to commands rather than
reading them. Both are the same shape: two parts of dx disagreeing about
whether an install is usable, with the permissive one winning.

### Security

- **`dx run` executed under a role card that fails validation.** A card with a
  too-short mandate and no "Must not" section was accepted, and dx injected an
  empty `MANDATE` and an empty `MUST NOT` into the prompt and reported success.
  The governance text that is supposed to constrain the agent was silently
  blank — while `dx roles validate` had been calling that same card invalid all
  along. `dx run` now validates the card before using it and refuses, listing
  the specific failures; `--force` bypasses and says so on stderr.
- **`dx doctor` reported a healthy install with zero role cards.** No
  constitution at all passed the self-test, while `dx roles validate` correctly
  failed on the same directory.

### Changed

- **`dx run` now exits 1 for a role card that fails structural validation**,
  where it previously proceeded. A behavior change for anyone running against
  hand-edited or partial cards.
- `dx doctor` fails when the role-card directory is empty.

## [0.5.1] — 2026-09-08

### Fixed

- **`dx merge` reported a malformed approval payload as a stale signature.** Any
  payload of the form `<task_id><anything><role>` was diagnosed as "Stale
  signature (RL-003) — re-sign after re-verifying the chain", including payloads
  whose middle section was empty, non-hex, or the wrong length. Every such
  payload was correctly *rejected*; the problem was the advice. "Stale" tells an
  operator to re-sign against the current head, which is the wrong remedy for a
  tampered file and quietly launders an alteration into a fresh valid signature.

  Staleness is now claimed only when the middle section is a 64-character
  lowercase hex ledger head. Anything else reports a malformed payload, names
  the file, and says explicitly not to re-sign it. Unrecognisable payloads
  report the expected and actual byte lengths.

## [0.5.0] — 2026-09-08

Two fail-open defects in the governance layer, and the first check for the
footgun this project documents most.

### Security

- **An unparseable role card was silently dropped, and `dx roles validate` still
  reported `PASS`.** The role cards are the constitution; validate is the
  command that certifies it is intact. It printed a `WARN` to stdout, excluded
  the card, counted the rest, and exited 0 — certifying a deck with pages
  missing.

  The sharp end is Anchored roles. Those seven exist to refuse autonomous
  execution. A corrupt Anchored card vanished from the registry entirely, so
  `dx run --required_role <that role>` reported "role not found" and the
  hard-block never fired — a fail-open on the one gate whose entire job is to
  stop. Parse failures are now recorded, fail `dx roles validate`, fail
  `dx doctor`, and `dx run` distinguishes "that card is corrupt" from "no such
  role" (the latter reads like a typo and sends you looking in the wrong place).

### Added

- `config_loader.endpoint_warnings()` and a `dx doctor` warning for the
  **trailing `/v1`** mistake. It has a tutorial section, a troubleshooting row,
  and a comment in the seeded manifest — and nothing checked for it. pxx appends
  its own suffix per provider, so `http://host:8000/v1` is probed as
  `/v1/v1/models`, 404s, and every task fails with `MODEL_UNAVAILABLE`.
  Documenting a footgun is not the same as removing it. Endpoints missing a
  URL scheme are flagged too, and a test asserts the shipped seed manifest does
  not demonstrate the mistake it warns about.
- `role_registry.get_parse_failures()` and `failed_slug()`.
- `tests/test_corrupt_role_cards.py`.

### Changed

- **`dx roles validate` now exits 1 when any card fails to parse**, where it
  previously exited 0. This is the point of the release, but it is a behavior
  change for anything scripting that exit code.
- `dx doctor` parses every role card rather than counting `*.md` files, and
  reports "Role cards parse cleanly" instead of "Role cards found".

## [0.4.1] — 2026-09-08

Malformed operator input now stops the line with a message instead of a
traceback. All three defects below were found by probing the code with bad input
rather than reading it.

### Fixed

- **`dx merge` crashed on a corrupt ledger — after printing two green
  checkmarks.** A `ledger.jsonl` row that was not valid JSON raised a bare
  `JSONDecodeError` from inside the gate, past the chain and signature checks
  that had already reported success. That is the worst available shape for a
  gate failure: it looks like it is passing, then explodes. Corrupt rows now
  raise `LedgerError` naming the file and line number and invoking RL-009.
- **`dx run` printed a Python traceback for a hand-edited manifest.** Writing
  `roles:` as a list — the usual way this mistake is made — produced
  `AttributeError: 'list' object has no attribute 'get'`. The manifest is
  hand-edited by design, so a wrong shape is an ordinary operator mistake. It
  now raises `ConfigError` naming the file, the offending key, and the likely
  cause.
- **`dx doctor` reported "All core checks passed" for a manifest `dx run` could
  not use.** It validated YAML *syntax* and stopped there, so a structurally
  wrong manifest passed the self-test and failed on first use. `dx doctor` now
  loads the manifest exactly the way the commands do, and `validate_manifest()`
  checks **every** role entry rather than only the one a given command happens
  to select — validating just the default route let a malformed entry for
  another role through.
- **Unbounded subprocess calls.** `psoperator observer-health`, `audit-verify`
  and `kill` had no timeout; an emergency stop that can hang is not an emergency
  stop. `dx doctor`'s version probes and the chain verifier and gpg calls are
  bounded too. `dx run`'s call into pxx is deliberately left unbounded — that is
  the model doing the work — and carries a comment saying so.
- A `queue/<task>.json` containing a JSON array was returned as-is and failed
  later on `.get("approve_role")`, far from the cause.

### Added

- `ConfigError` for malformed manifests, and a top-level handler in `cli.main()`
  that turns both it and `LedgerError` into one line and exit 1. Programming
  errors still surface as tracebacks — only these two operator-input families
  are caught, and a test pins that distinction.
- `config_loader.validate_manifest()` — checks every section and every role.
- `tests/test_malformed_inputs.py`, including an audit that fails the build if
  any `subprocess.run` in the package lacks a timeout or a documented
  `# unbounded:` reason, plus a vacuity check so the audit cannot pass by
  matching nothing.

## [0.4.0] — 2026-09-08

Peer-review hardening. The 0.3.0 release fixed three gates that were failing
open; this one raises the floor so the next three are caught by machine rather
than by reading. Coverage 70% → 91%, `mypy --strict` clean, and the RL-003
signature gate is now proved against real GPG keys instead of captured text.

### Added

- **Real-key GPG integration tests** (`tests/test_gpg_integration.py`). Committed
  public keys and detached signatures for a usable, a revoked and an expired
  ed25519 key. The suite asserts what previously had only been reasoned about:
  `gpg --verify` **exits 0 and emits `VALIDSIG` for signatures made by revoked
  and expired keys**, so the pre-0.3.0 condition (`rc == 0` plus `VALIDSIG`)
  cannot distinguish a usable key from a retired one. It also runs the complete
  `dx merge` gate all-green against a real signature — the path that had never
  been exercised end to end.
- `tests/fixtures/gpg/regenerate.py` and a README explaining the fixtures, so
  they are reproducible rather than opaque blobs.
- **Documentation consistency tests** (`tests/test_docs_consistency.py`).
  Versions must agree across `pyproject.toml`, `dx/__init__.py` and this file;
  every environment override must be documented exactly as implemented, in both
  directions; every subcommand must appear in the README table; and no routable
  IP literal may appear in the package.
- Tests for `cmd_doctor` (11% → 82%), `psoperator_client` (24% → 100%), the
  `dx run --gui` pipeline, the VLM HTTP call, and the CLI entry point.
- `SECURITY.md` — trust boundaries, the disclosure route, and an explicit list of
  what `dx` does *not* protect against.
- `CONTRIBUTING.md` — the gates, the fixture rules, and the one standing rule:
  a gate without a test is a claim, not a gate.
- `mypy --strict` across the package, and a CI job enforcing it.
- CI now fails below 88% coverage, and fails if the GPG integration tests skip
  rather than run.

### Fixed

- **`prohibited_patterns` returned fragments, not prohibitions.** Every line of
  a Markdown bullet list was treated as its own item, so a wrapped prohibition
  became two entries — a real card's four-item "Must not" section yielded six,
  two of them sentence tails like `'argue past it.'` — while emphasis markers
  were half-consumed, leaving stray `**`. Continuation lines are now folded into
  their bullet and emphasis is stripped cleanly. This field exists to be matched
  against agent behavior, so partial sentences in it were a governance defect.
- **`cmd_doctor` hardcoded `~/ai/psoperator`** while `psoperator_client`
  honoured `PSOPERATOR_REPO`, so the two could disagree about the same install.
  Both now share `get_psoperator_repo()`, resolved per call rather than frozen
  at import.
- Six `PSOPERATOR_*` environment overrides were read but undocumented; the
  README table now matches the implementation, and a test keeps it that way.
- `pytest -q` produced no summary line, because `addopts` already supplied `-q`
  and the two combined to `-qq`.

### Changed

- All `register_*_subcommand` and `cmd_*` functions carry real argparse types
  via a shared `SubParsers` alias; `dict`/`list`/`CompletedProcess` annotations
  are parameterised.
- `cmd_doctor`'s six deferred function-local imports are hoisted to module
  scope — there was no circular dependency justifying them.
- `dev` extra now includes `pytest-cov`, `mypy` and the type stubs.

## [0.3.0] — 2026-09-07

The repository-solidification release: a licence, a test suite, CI, and the
defects that writing the test suite exposed.

### Security

- **`dx merge` no longer accepts signatures from revoked or expired keys.**
  `gpg --verify` exits 0 and emits `VALIDSIG` for a signature made by a revoked
  or expired key, so gating on the return code let a retired approval key clear
  the RL-003 check. Verification now requires `GOODSIG` and explicitly rejects
  `REVKEYSIG`, `KEYREVOKED`, `EXPKEYSIG`, `KEYEXPIRED`, `EXPSIG` and
  `SIGEXPIRED`, naming the reason in the error.
- **Separation-of-duties enforcement no longer fails open.**
  `SignerIdentity.name` stripped only a `(comment)` from the GPG uid, so a key
  with no comment field kept its `<email>` attached. The comparison against the
  ledger's `author_human` could then never match and an author could approve
  their own task. The name is now reduced to the bare name in every uid form.
- **No hardcoded remote hosts.** `cmd_verify.py` shipped a real lab IP and SSH
  username as fallback defaults, so an unconfigured install would silently SSH
  to another machine. An unset `gui_verification` section is now an error that
  names the manifest it read.
- The manifest seeded by `scripts/setup_dependencies.sh` now contains
  placeholder hosts instead of a real lab topology.

### Added

- `LICENSE` (MIT) — previously claimed in `pyproject.toml` and `README.md` with
  no file present, which left the code all-rights-reserved.
- `tests/` — 146 tests covering role parsing, structural validation, hardware
  routing, the Anchored hard-block, the RL-003 gate (including the all-green
  path), the GPG accept/reject policy, and GUI configuration resolution. The
  suite is hermetic: synthetic fixtures, no private sibling repos, no keyring.
- `.github/workflows/ci.yml` — ruff, pytest on Python 3.11/3.12/3.13, package
  build, and a check that `LICENSE` ships inside the wheel.
- `dx --version`.
- `DX_ROLES_PATH` environment variable and an optional `roles_path:` manifest
  key. The role-card directory was the one external path with no override.
- `DX_VLM_ENDPOINT`, `DX_GUI_SSH_HOST` and `PSOPERATOR_SNAPSHOT_DIR` overrides.
- `RESOURCES.md` — control-plane footprint, host tooling, and per-role-class
  fleet sizing requirements.
- `CHANGELOG.md`.

### Fixed

- **`dx merge` gate verdicts printed out of order when piped.** Failures go to
  stderr (unbuffered) and passes to stdout (block-buffered off a tty), so a
  redirected transcript listed the failure before the checks that preceded it.
  A gate transcript is evidence; every verdict is now flushed as it is decided.
- **`dx run --force` was documented as audit-visible but printed nothing** when
  it bypassed an Anchored role. It now emits a banner naming the role and seat,
  matching `dx merge --force`.
- **`dx merge --force` under-reported what it skips.** It also bypasses GUI
  verification; the help text and banner now say so.
- Manifest and role-registry caches were keyed on nothing, so changing
  `DX_CONFIG` or loading a second role directory in one process silently
  returned the previously loaded data. Both caches are now keyed on their path.
- A role entry specifying only `endpoint` now inherits `model` and `provider`
  from `default` instead of dropping them.
- `PSOperatorClient`'s docstring described an invocation form
  (`python -m examples.run_agent`) that was replaced by an absolute-path call.

### Changed

- `pyproject.toml`: PEP 639 licence metadata (`license = "MIT"` +
  `license-files`), project URLs, trove classifiers, ruff and pytest
  configuration, `ruff` added to the `dev` extra.
- `dx doctor` reports the manifest path it actually resolved rather than a
  hardcoded one, and hints at `DX_ROLES_PATH` when role cards are missing.

## [0.2.0] — 2026-09-07

### Added

- `dx merge` implements the RL-003 signature gate against
  `cdnwetzel/devswarm-ledger`: chain verification via the repo's own
  `tools/verify_chain.py`, detached-signature verification against keys in
  `docs/keys/` using a scratch keyring, payload binding to
  `task_id + ledger_head + role`, and a signer ≠ `author_human` check.
- `ledger_utils.py` — thin helpers over the ledger repo; nothing the ledger
  already ships is reimplemented.
- Anchored roles are hard-blocked in `dx run` (exit 2) with the card's handoff
  text; `--force` bypasses.
- Per-role `PXX_MODEL` and `PXX_PROVIDER` routing alongside `PXX_BASE_URL`.
- `setup_dependencies.sh` preflights an active virtualenv and `gh` auth.

### Fixed

- Manifest endpoints carrying a trailing `/v1` produced `/v1/v1/models` probes
  and a 404 on every task; endpoints are now bare and `provider` selects the
  suffix.
- `dx doctor` network probes switched from `curl -f` (which flags vLLM's
  404-on-`/` as a failure) to raw TCP connect, and are derived from the
  manifest rather than hardcoded.

## [0.1.0] — 2026-09-07

### Added

- Initial control plane: `dx doctor`, `dx roles list|validate`, `dx run`,
  `dx merge`, `dx verify-gui`.
- Role-card parser for the `claude-sdlc-roles` format, structural validator,
  and hardware routing from `~/.config/dx/hardware_manifest.yml`.
- `scripts/setup_dependencies.sh`, `README.md`, `VISION.md`, `checkpoint.md`.

[0.26.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.25.0...v0.26.0
[0.25.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.24.0...v0.25.0
[0.24.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.23.0...v0.24.0
[0.23.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.22.0...v0.23.0
[0.22.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.21.2...v0.22.0
[0.21.2]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.21.1...v0.21.2
[0.21.1]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.21.0...v0.21.1
[0.21.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.20.0...v0.21.0
[0.20.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.19.0...v0.20.0
[0.19.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.18.0...v0.19.0
[0.18.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.17.0...v0.18.0
[0.17.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.16.0...v0.17.0
[0.16.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.15.0...v0.16.0
[0.15.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.14.0...v0.15.0
[0.14.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.13.0...v0.14.0
[0.13.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.12.0...v0.13.0
[0.12.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.11.0...v0.12.0
[0.11.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.10.0...v0.11.0
[0.10.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.9.1...v0.10.0
[0.9.1]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.9.0...v0.9.1
[0.9.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.8.1...v0.9.0
[0.8.1]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.8.0...v0.8.1
[0.8.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.7.2...v0.8.0
[0.7.2]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.7.1...v0.7.2
[0.7.1]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.7.0...v0.7.1
[0.7.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.6.2...v0.7.0
[0.6.2]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.6.1...v0.6.2
[0.6.1]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.6.0...v0.6.1
[0.6.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.5.1...v0.6.0
[0.5.1]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.5.0...v0.5.1
[0.5.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.4.1...v0.5.0
[0.4.1]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/cdnwetzel/dx-orchestrator/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/cdnwetzel/dx-orchestrator/releases/tag/v0.1.0
