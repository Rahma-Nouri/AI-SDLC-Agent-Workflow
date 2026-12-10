# Implementation Status

*Updated 10 December 2026 (end of phase P1). "Verified" means: covered by the offline test suite **and** seen working in a real run, unless marked otherwise.*

## Project

- **Name:** AI-Supported End-to-End Software Development Workflow
- **Pilot:** AI-Powered Adaptive Exam Preparation System
- **Repository:** `Rahma-Nouri/AI-SDLC-Agent-Workflow` — World 1 on `main`, World 2 on `pilot/main`

## 1. Test Baseline

| Date | Command | Result |
|---|---|---|
| 29 Oct 2026 | `python -m pytest -q` | 63 passed, 1 skipped |
| 2 Nov 2026 (after P1.8, `434002f`) | `python -m pytest -q` | 120 passed, 1 skipped |
| 7 Nov 2026 (after P2.2a, `b9f0187`) | `python -m pytest -q` | 154 passed, 1 skipped |
| 7 Nov 2026 (after P2.2b, `23ad374`) | `python -m pytest -q` | 193 passed, 1 skipped |
| 7 Nov 2026 (after P2.2c) | `python -m pytest -q` | **236 passed, 2 skipped** |
| 7 Nov 2026 (after P2.2c) | `AI_SDLC_REAL_NPM=1`, real npm test only | 1 passed (real `npm install` of Vitest, passing and failing test) |

The two skipped tests are opt-in: the live Gemini check (`RUN_LIVE_GEMINI_TESTS=1`) and the real npm check (`AI_SDLC_REAL_NPM=1`). All other tests run offline, using a fake Gemini agent, a fake npm and temporary Git repositories.

## 2. Official Backlog Decision (29 Oct 2026)

The approved snapshot `outputs/approved_context/current_approved_context.json` (17 tasks, T1–T17) is the source of truth. Task IDs are frozen after H1 approval. The pilot's GitHub Issues are now created from this snapshot by the Issue Sync Agent (N3.4); the 39 older generated issues were closed as "not planned".

## 3. Implemented Components (by step)

| Step | Commit | What was added |
|---|---|---|
| Base | `4b97037`, `153f8aa`, `7b55ed8` | Orchestrator, H1, Software Architect, H2 with coverage validation, Backend Developer Agent (structured JSON, local patch building, path and syntax checks), Testing Agent, agent contracts |
| P1.1 | `f35d9ea` | Patch files written with LF line endings |
| P1.3 | `589f0e9` | `--run-t1-tests`: runs and saves the T1 test evidence |
| N2 | `26869c7`, `65d1765` | Two worlds on disk: the workflow uses the pilot only in its own workspace (`pilot/main` worktree); pilot files removed from `main` |
| N3.4 | `ffc21c4` | Issue Sync Agent and `--sync-pilot-issues` (GitHub Issues + two Projects boards) |
| P1.4 | `65aaef5` | Pilot Git Agent: own agent branch, agent commit identity |
| P1.5 | `6d9e07f` | Correction loop: tests → one automatic fix (tests frozen) → tests |
| P1.5b | `5ff1027` | Git and test output read as UTF-8 (Hungarian folder names); run records under `outputs/` kept and committed as evidence |
| P1.5c | `71e4eb1` | Pilot's own `.venv` with human-approved packages; `--retest-agent-branch` |
| P1.6 | `0eeecae` | H3 gate: approve (merge + push + issue comment) / revise (feedback → agent) / reject (branch deleted) |
| P1.8 | `434002f` | Automatic checks on the agent's code (imports vs requirements, unclosed resources), shown at H3 |
| P1.9 | `b839709` | README and documentation updated to the current state |
| P2.1, P2.1b | `a18a30b`, `8129a55` | Project-context document; whole spec for the Backend Agent, empty README removed, agent's own claims shown at H3 |
| P2.2a | `b9f0187` | H2b gate (`--h2b-ui-stack`): the Architect proposes the UI stack, the human decides, approved stack stored as `ui_stack` in the snapshot (React, TypeScript, Vite, Vitest, npm) |
| P2.2b | `23ad374` | Frontend Developer Agent and `--frontend-patch <task>`: UI patch on `agent/<task>-frontend-attempt-N`, committed as "AI-SDLC Frontend Agent"; H3 handles frontend branches, and shows only test reports from the branch under review. Built and tested offline with a fake Gemini client; not yet run with real Gemini |
| P2.2c | this change | Frontend environment (npm packages approved by the human when the list changes; registry packages only; `--ignore-scripts`) and Vitest runner; `--frontend-patch` now runs tests → one fix (frontend test files frozen) → tests; re-test and H3 revise use Vitest on frontend branches. Offline tests plus one real npm test; not yet run on the real pilot |
| P2.5b-1 | this change | `--backend-patch <task>`: the Backend Agent works on any approved backend task (same chain as `--resume-patch`, branch `agent/<task>-attempt-N`); the legacy run (no flag) is blocked once an approved snapshot exists |
| P2.6a | this change | Pilot board Status kept by the agents (task branch → In Progress, H3 reject → Todo, H3 approve → Done or In Progress after the human's "close the issue?" answer, saved in the approve record) and `--sync-pilot-board`; board problems only warn. Offline tests only: the current fine-grained token cannot access Projects v2 yet |
| I1 | `ae527f3` | Run evidence: every `main.py` command writes a full text log (console output and the human's answers, secrets removed) to a folder outside both repositories (`../AI-SDLC-run-logs/` or `RUN_LOG_DIR`); Gemini token usage saved as `llm_usage` in the agents' reports; an approve-only H2 now writes an approve record too; H3 approve requires a short reason, saved in the record |
| I2 | this change | Safe reject: uncommitted run records under `outputs/` no longer block an H2/H3 reject and are kept on `pilot/main`; the records the rejected branch committed under `outputs/` are copied to `pilot/main` as uncommitted files (never code or tests, existing files not overwritten) and listed as `copied_records` in the reject record; hand-made changes outside `outputs/` still block. Crash or Ctrl+C: H2 goes back to `pilot/main` (revision branch kept), H3 keeps its waiting branch and interrupted Git steps are undone; the next command says what to do on a left-over branch. H3 approve commits leftover records before the merge. Offline tests only |
| P3.1c-prep | this change | `--feedback 'text'` with `--backend-patch` / `--frontend-patch`: the human's instruction is added to the first request and to the automatic fix attempt (labelled like the H3 revise feedback; the frozen-tests rule is unchanged), shown before the request, and saved as `human_feedback_initial` in the agent's report. Attempt numbers also count merged or rejected attempts (branch named in an H3 record), so the next T2 attempt is `agent/T2-attempt-2` |
| I6 | this change | Warnings for probably overstated "addressed" criteria in the agent's newest report: R1 `criteria_strong_claim` (all, benchmark, without, approved…; a hint only), R2 `criteria_no_test` (backend/frontend evidence names no existing test), R3 `criteria_hedge` (evidence or an assumption says proposed, waiting, fallback, only…); and R4 `removed_assertions` when a fix or revision commit changes test files (raw counts plus the values no test checks any more). Same places as checks A-D (loop report, end of the run, H3 screen; R1 and R3 also for documents). From the real cases T1 docs, T2 attempt-1 and T2 attempt-2; on revision `2c35be0` R4 finds 4 column texts no longer checked although the assert count grew (12 removed, 15 added) |
| I8 | this change | Stale UI stack: H2b approve stores `ui_stack_architecture_sha256` (sha256 of the architecture the Architect saw, line endings normalised) next to `ui_stack` in the snapshot and in the H2b record. `--frontend-patch` compares it with the architecture approved at the fresh H2, before any Gemini request: if different it asks to re-run `--h2b-ui-stack` or continue (yes/no; "no" creates nothing). A snapshot from before I8 (no fingerprint) gets a one-line note |
| I9 | this change | UI stack versions: the Architect lists the npm packages (section + its version guess); the workflow asks `npm view <package> version` and H2b shows guess, npm current and the pilot's package.json side by side. Approve stores `ui_stack.versions` (from npm by default; revise → `versions` switches to `pilot` or `architect` without a Gemini request, `stack` sends feedback to the Architect). The Frontend Agent must use exactly these versions; check V `package_versions` warns when package.json differs or adds an unlisted package. No network: "unknown", the Architect's guess is used, never blocks. A UI stack from before I9 gets a one-line note. T7 (merged with React 18, Vite 5, Vitest 1) is unchanged |
| I16 | this change | Visible Gemini calls: one shared helper (`agents/gemini_call.py`) for the Backend/Frontend/Docs Agents, the Architect and the Orchestrator. Library retries off (google-genai had sent up to 3 silent requests per call, also on a daily-quota 429) and a 300 s timeout; the Orchestrator's own 3 x 5 s loop is removed. 503/500/504/timeout/connection: at most one visible retry after 30 s. 429: never retried, the message names the quota (daily or per-minute, limit) and the reset time. `llm_usage` gets optional `attempts`, `duration_seconds`, `waited_seconds` and `error`; a failed call keeps its usage too. Failure texts say "external: Gemini 503 (not an agent failure)". Ctrl+C still stops the run. From the real runs of 3 Dec: 10 visible calls (2 OK, 7 x 503, 1 x 429), about 23-27 real requests |
| I17 | this change | Regression tests and own tests (`agents/regression.py`). A test file belongs to a task when its agent branch added it, or when the newest pilot/main commit that added it starts with `[Tn]` (pilot/main only gets H3-approved merges; agent reports are not used, they list rejected attempts too). The loop, `--retest-agent-branch` and the H3 revision run every other committed test file (backend pytest + frontend Vitest) once after the task tests, without a fix and without installing anything: a missing environment gives `not_run` plus a warning. The report gets optional `regression_tests`, `regression_owners`, `regression_runs`, `regression_not_run`, `regression_result`. H3 shows "Task tests" and "Regression tests" separately; approving with failing regression tests asks a second time. Re-test and revision use the task's own tests, also those merged by an earlier approved attempt. Fixes freeze the test files of both groups; when the human allows test changes, only the task's own and new test files may change (other tasks' files: `rejected_frozen_tests`, with the owners in the detail). H3 shows the newest report with a real test run and notes later attempts that ran no test and changed no code ("3 later attempts failed before any test: 503, 503, 429 (external)") |
| I15 | this change | Small fixes in gates and records. (A) An H3 revision commit is titled `[T2] H3 revision: ...` (was `[T2] Fix: H3 revision: ...`), its body says "after the human's H3 feedback" (was "after failing tests"), and its records commit says "Record the revision proposal and report". (A2) Patch, fix and revision titles share `short_subject()`: the first sentence, cut at a word and ended with "..." (real titles had been cut mid-word: "...parsing spi", "...reflecting crit"). (C) The H3 approve record lists the branch's revisions (`revisions`: record file, time, feedback, `tests_may_change`); each revise record already kept its own feedback, but the approval did not link them. (D) Approve + close posts ONE comment (the closing comment carries the approval text); if closing fails, the approval is still commented. Already fixed, no change: (B) attempt numbers after a merge: since P3.1c-prep `next_branch_name` also counts branches named in H3 records (real pilot: T2 merged from `agent/T2-attempt-1`, the next was `agent/T2-attempt-2`); (E) the 2 Nov re-test label: that report (`T1_retest_20261102_...json`) predates the `trigger` field, P1.8 (`434002f`) sets `trigger = "retest"`, and since P2.2b H3 shows only reports added by the branch under review, so that pilot/main report cannot appear |
| I18 (#94) | `092f2db` | The backend project context skips `__pycache__` (and other tool cache folders) and binary files; one shared `read_text_snapshot` helper for both collectors. Found when a `.pyc` left by a manual review crashed `--backend-patch T3` |
| I19 (#95) | `41d14f1` | The Backend Agent may add only `pilot_data/` and `uploads/` to the root `.gitignore` and never remove a line (shared `_validate_gitignore`, each agent with its own allowed lines). First used by T5 |
| W2 (#96) | `ae39de7` | Independent Claude Testing Agent, `python main.py --claude-tests`: Claude Code headless (`claude -p`, Sonnet, the student's Pro plan, no API key) writes one pytest file from the task, its criteria and the changed non-test source only, never the code agent's tests. The tests and their report are saved and run as records in `outputs/independent_tests/` and shown at H3. Started by the human before H3, not automatic in every run; backend branches only. Real runs: T5 15/15 and 20/20, T6 23/23 and 24/24 passed; on T5 its tests caught a removed share limit that all the agent's tests missed; on T6, in the human review on 6 Dec, removing the check that correct_option must be one of the options was missed by all 8 agent tests but caught by the independent test (`claude_tests.py:126`) (source: H3 review of 6 Dec) |
| I20 (#97) | `e7acd48` | Backend Agent output limit 16384 → 32768 tokens (`MAX_OUTPUT_TOKENS`, as in the Frontend Agent). The T6 revise had stopped at MAX_TOKENS; the next T6 revise needed 17,219 output tokens |

## 4. Real-Run Evidence

The full chain ran for real on pilot task **T1** (database layer):

H1 → H2 → Backend Developer Agent (Gemini) → Pilot Git Agent (branch `agent/T1-attempt-1`) → package approval → tests → automatic fix → H3 revise (Windows file-lock bug, failure case #18, fixed by the agent from the human's written feedback) → H3 approve → merge into `pilot/main` at **`094028e`** (agent author) → push → comment on the T1 issue.

The human wrote no pilot code. Every agent action and every decision is committed under `outputs/` in the pilot history.

Failure cases #11–#18 found during these runs, and a comparison of the manual and agent-built T1, are recorded in the development notes.

## 5. Known Gaps

| Gap | Effect | Planned |
|---|---|---|
| ~~H2 "revise" asks the human to edit the architecture file by hand~~ | Fixed in P2.5b-2: revise = feedback to the Architect agent, which commits the change on `agent/architecture-revision-N` (approve merges, reject deletes) | Done |
| Legacy full run (`python main.py` without a flag) | Regenerates the backlog, overwrites the official snapshot, writes into the pilot without an agent commit | Align with the two-worlds design or remove |
| `pytest` is missing from `requirements.txt` | Needs a separate install (see README) | Small fix |
| Ticket Quality Checker not connected to the main flow | Task quality is not checked automatically | Later |
| T1 acceptance criteria not fully met (e.g. OpenAPI claim overstated, failure case #17) | Issue #47 stays open | Next T1 attempt or follow-up task |
| Pilot issues are created with the student's GitHub token | Issues show the student as the GitHub author (the text names the agent) | Possible bot account / GitHub App |
| Frontend code has no syntax or automatic checks (only `package.json` must be valid JSON; the automatic checks read `.py` files only) | Problems show up only when Vitest runs | Later |
| Automatic checks are heuristics | Can miss problems or warn without reason | Accepted for the PoC |
| Gemini free tier: 20 requests/day; occasional 503 errors | Limits how many runs fit in a day | Accepted for the PoC |
| No automatic LLM fallback | A Gemini 503 after the one retry, or a 429, stops the run | Next semester (supervisor) |
| The code agents use Gemini, not Claude Code | Only the W2 testing agent uses Claude Code | Switch the agents after the report |
| `--claude-tests` works on backend branches only | Frontend branches get no independent tests | W2 for frontend branches |
| No database migrations in the pilot (`create_all` only) | Existing tables are not changed when the models change | Add migrations to the pilot |

## 6. Next Steps (P2)

- Run further pilot tasks through the same chain and collect the evaluation data.
- First real frontend run (`--frontend-patch T7`) and Documentation Agent.
- Evaluation of the agents' work quality for the thesis.
