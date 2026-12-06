"""Pilot Git Agent: apply an agent's patch on the agent's own branch.

World 2 (the pilot) is built only by agents. This step takes a patch proposed
by the Backend Developer Agent and, inside the pilot workspace:

1. checks that the workspace is clean and on the pilot base branch,
2. creates a new branch for this attempt (for example agent/T1-attempt-1),
3. applies the patch there and commits only the declared files,
4. commits the run's records (patch proposal, report, refreshed snapshot).

It never pushes and never merges: that happens only after the human's H3
decision. "Reject" stays safe because everything lives on the agent's branch.
"""

import json
import re
import subprocess
from pathlib import Path

from agents.agent_contracts import ContractModel

AGENT_NAME = "AI-SDLC Backend Agent"
AGENT_EMAIL = "backend-agent@ai-sdlc.local"
BASE_BRANCH = "pilot/main"
BRANCH_PREFIX = "agent/"

# Which agent wrote the work. The role decides the commit author and the branch
# name; a frontend attempt is called agent/T7-frontend-attempt-1, so it can
# never clash with the backend's agent/T7-attempt-1.
AGENT_ROLES = {
    "backend": {
        "name": AGENT_NAME,
        "email": AGENT_EMAIL,
        "title": "Backend Developer Agent",
        "branch_part": "",
    },
    "frontend": {
        "name": "AI-SDLC Frontend Agent",
        "email": "frontend-agent@ai-sdlc.local",
        "title": "Frontend Developer Agent",
        "branch_part": "-frontend",
    },
    # P2.3: the Documentation Agent writes only Markdown under pilot/docs/.
    "docs": {
        "name": "AI-SDLC Documentation Agent",
        "email": "docs-agent@ai-sdlc.local",
        "title": "Documentation Agent",
        "branch_part": "-docs",
    },
    # P2.5b-2: the Software Architect Agent revises the architecture after the
    # human's H2 notes. Its branches are not task attempts, so they have their
    # own name: agent/architecture-revision-1 (see ARCHITECTURE_BRANCH).
    "architect": {
        "name": "AI-SDLC Architect Agent",
        "email": "architect-agent@ai-sdlc.local",
        "title": "Software Architect Agent",
        "branch_part": "",
    },
}

# Everything under outputs/ is a run record (proposals, reports, snapshot).
# Records never block a run, and the agent commits them on its branch, so
# evidence of earlier failed attempts is kept, not lost.
RECORDS_PREFIX = "outputs/"

# The only file the Architect Agent may change, and the name of its branches.
ARCHITECTURE_FILE = "pilot/architecture_design.md"
ARCHITECTURE_BRANCH = f"{BRANCH_PREFIX}architecture-revision-"


def _branch_work_name(branch):
    """agent/T7-frontend-attempt-1 -> T7-frontend"""
    return branch[len(BRANCH_PREFIX):].split("-attempt-")[0]


def branch_role(branch):
    """Which agent owns a branch: 'frontend', 'docs' or 'backend'.

    The role is the branch name's ending before "-attempt-": agent/T1-docs-attempt-1
    is a docs branch. Backend branches have no ending (agent/T1-attempt-1).
    agent/architecture-revision-1 belongs to the Architect Agent.
    """
    if branch.startswith(ARCHITECTURE_BRANCH):
        return "architect"
    work_name = _branch_work_name(branch)
    for role, details in AGENT_ROLES.items():
        if details["branch_part"] and work_name.endswith(details["branch_part"]):
            return role
    return "backend"


def branch_task_id(branch):
    """The task of an agent branch: agent/T7-frontend-attempt-1 -> T7"""
    return _branch_work_name(branch).removesuffix(AGENT_ROLES[branch_role(branch)]["branch_part"])


def short_subject(summary, limit=72):
    """First sentence of the agent's summary, short enough for a commit title.

    I15: a long sentence is cut at a word boundary and ends with "...".
    """
    first = summary.strip().split(". ")[0].rstrip(".")
    if len(first) <= limit:
        return first
    cut = first[: limit - 3]
    if first[limit - 3] != " " and " " in cut:  # the cut is inside a word: drop that word
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:-") + "..."


def commit_identity(branch):
    """Git options that make the branch's own agent the commit author."""
    role = AGENT_ROLES[branch_role(branch)]
    return ["-c", f"user.name={role['name']}", "-c", f"user.email={role['email']}"]


class AgentCommitResult(ContractModel):
    """What the Pilot Git Agent did, for the next workflow steps and the report."""

    task_id: str
    branch: str
    base_branch: str
    code_commit: str
    records_commit: str | None
    committed_files: list[str]


class PilotGitError(RuntimeError):
    """Raised when the Git step must stop; the workspace is left as it was."""


class FrozenFilesError(PilotGitError):
    """Raised when a fix tries to change files that are frozen (the tests)."""


class PilotGitAgent:
    def __init__(self, pilot_root, workflow_root=None, timeout_seconds=60):
        self.pilot_root = Path(pilot_root).resolve()
        self.workflow_root = Path(workflow_root).resolve() if workflow_root else None
        self.timeout_seconds = timeout_seconds

    # --- small helpers -----------------------------------------------------

    def _git(self, *args, check=True):
        """Run one git command inside the pilot workspace (no shell)."""
        completed = subprocess.run(
            # core.quotepath=off: print file names as they are (no octal escapes).
            ["git", "-c", "core.quotepath=off", "-C", str(self.pilot_root), *args],
            capture_output=True,
            text=True,
            # Git writes paths as UTF-8. Without this, Windows Python reads them
            # with its default code page, so a folder like "Budapesti Műszaki
            # és ..." becomes garbled text and no longer matches the real path.
            encoding="utf-8",
            errors="replace",
            timeout=self.timeout_seconds,
            shell=False,
            check=False,
        )
        if check and completed.returncode != 0:
            raise PilotGitError(
                f"git {' '.join(args)} failed: "
                f"{(completed.stderr or completed.stdout).strip()}"
            )
        return completed

    def _changed_paths(self):
        """Paths that differ from the last commit (modified or untracked)."""
        output = self._git("status", "--porcelain", "--untracked-files=all").stdout
        # Each line looks like "XY path"; the path starts at column 4.
        return sorted(line[3:].strip().strip('"') for line in output.splitlines() if line.strip())

    def _relative(self, path):
        return Path(path).resolve().relative_to(self.pilot_root).as_posix()

    # --- safety checks -----------------------------------------------------

    def ensure_ready(self, allowed_paths=()):
        """Stop unless the pilot workspace is safe to work in."""

        if self.workflow_root and self.pilot_root == self.workflow_root:
            raise PilotGitError("Refusing to work in the workflow (World 1) folder.")

        top = Path(self._git("rev-parse", "--show-toplevel").stdout.strip())
        # samefile() compares the real folders, so slash style or letter case
        # in the path text (C:/ vs C:\\) cannot cause a false mismatch.
        if not top.is_dir() or not top.samefile(self.pilot_root):
            raise PilotGitError(f"The pilot workspace is not a Git worktree root: {self.pilot_root}")

        branch = self._git("branch", "--show-current").stdout.strip()
        if branch != BASE_BRANCH:
            raise PilotGitError(
                f"The pilot workspace is on '{branch}', expected '{BASE_BRANCH}'. " + self._left_over_advice(branch)
            )

        unexpected = [
            path for path in self._changed_paths()
            if path not in set(allowed_paths) and not path.startswith(RECORDS_PREFIX)
        ]
        if unexpected:
            raise PilotGitError(
                "The pilot workspace has unexpected changes: " + ", ".join(unexpected)
            )

    def _left_over_advice(self, branch):
        """Tell the human what to do when the workspace is not on pilot/main."""
        switch_back = f'git -C "{self.pilot_root}" switch {BASE_BRANCH}'
        if branch.startswith(ARCHITECTURE_BRANCH):
            # Normally H2 goes back to pilot/main itself, even after Ctrl+C; this
            # branch stays checked out only if the program was killed.
            return (
                f"It is left over from an interrupted H2 review. Go back with: {switch_back} "
                f"(the revision stays on {branch}; if it is not needed, delete it with "
                f'git -C "{self.pilot_root}" branch -D {branch}).'
            )
        if branch.startswith(BRANCH_PREFIX):
            # An agent branch stays checked out on purpose while it waits for H3.
            return "This agent branch waits for the H3 decision: run python main.py --h3-review first."
        return f"Go back with: {switch_back}"

    def next_branch_name(self, task_id, role="backend"):
        """agent/<task>-attempt-<n>: one more than the highest earlier attempt of this role.

        Live branches alone are not enough: after an H3 approve (merge) or
        reject, the branch is deleted, and its name would be used again
        (T2 was merged from agent/T2-attempt-1, so the next is attempt-2).
        Every H3 decision record names its branch and stays in
        outputs/approvals/ on pilot/main, so those branches are counted too.
        """
        base = f"{BRANCH_PREFIX}{task_id}{AGENT_ROLES[role]['branch_part']}-attempt-"
        live = self._git("branch", "--list", "--format=%(refname:short)", f"{base}*").stdout.split()
        names = live + self._branches_in_h3_records(task_id)
        numbers = [int(match.group(1)) for name in names if (match := re.fullmatch(re.escape(base) + r"(\d+)", name))]
        return f"{base}{max(numbers, default=0) + 1}"

    def _branches_in_h3_records(self, task_id):
        """The branch names in this task's H3 records (approve, reject, revise)."""
        branches = []
        for path in (self.pilot_root / RECORDS_PREFIX / "approvals").glob(f"{task_id}_H3_*.json"):
            try:
                branch = json.loads(path.read_text(encoding="utf-8")).get("branch")
            except (OSError, ValueError, AttributeError):
                continue  # an unreadable record cannot name a branch
            if isinstance(branch, str):
                branches.append(branch)
        return branches

    # --- the main step -----------------------------------------------------

    def apply_patch_on_new_branch(self, task_id, patch_path, changed_files, summary, record_paths=(), role="backend"):
        """Create the agent branch, apply the patch, and commit it.

        changed_files: the files the agent declared in its result.
        record_paths: run records to commit too (patch, report, snapshot).
        role: which agent's work this is ("backend", "frontend" or "docs").
        """

        patch_path = Path(patch_path).resolve()
        records = [self._relative(path) for path in record_paths]
        declared = sorted(set(changed_files))

        self.ensure_ready(allowed_paths=records)

        # Check before creating anything: a patch that does not apply leaves no trace.
        self._git("apply", "--check", str(patch_path))

        branch = self.next_branch_name(task_id, role)
        if not branch.startswith(BRANCH_PREFIX):
            raise PilotGitError("Agents may only commit on their own agent/ branches.")

        self._git("switch", "-c", branch)
        state = {"applied": False, "committed": False}

        try:
            self._git("apply", str(patch_path))
            state["applied"] = True

            # The patch must change exactly the declared files, nothing else.
            touched = [
                path for path in self._changed_paths()
                if path not in set(records) and not path.startswith(RECORDS_PREFIX)
            ]
            if touched != declared:
                raise PilotGitError(
                    f"The patch changed {touched}, but the agent declared {declared}."
                )

            identity = commit_identity(branch)

            self._git("add", "--", *declared)
            self._git(
                *identity, "commit", "-m", f"[{task_id}] {summary}",
                "-m", f"Proposed by the {AGENT_ROLES[role]['title']}. Not approved yet: waiting for tests and the H3 decision.",
            )
            code_commit = self._git("rev-parse", "--short", "HEAD").stdout.strip()
            state["committed"] = True

            records_commit = None
            # This run's records plus any left over from earlier failed attempts.
            records_to_commit = [
                path for path in self._changed_paths()
                if path in set(records) or path.startswith(RECORDS_PREFIX)
            ]
            if records_to_commit:
                self._git("add", "--", *records_to_commit)
                self._git(*identity, "commit", "-m", f"[{task_id}] Record the patch proposal and report")
                records_commit = self._git("rev-parse", "--short", "HEAD").stdout.strip()

        # BaseException, not Exception: Ctrl+C raises KeyboardInterrupt, which is
        # not an Exception. Catching it too means an interrupted step is undone.
        except BaseException:
            self._undo_branch(branch, patch_path, state)
            raise

        return AgentCommitResult(
            task_id=task_id,
            branch=branch,
            base_branch=BASE_BRANCH,
            code_commit=code_commit,
            records_commit=records_commit,
            committed_files=declared,
        )

    # --- correction loop (P1.5) --------------------------------------------

    def current_agent_branch(self):
        """The agent branch the workspace is on; refuses any other branch."""
        branch = self._git("branch", "--show-current").stdout.strip()
        if not branch.startswith(BRANCH_PREFIX):
            raise PilotGitError(f"Expected an agent branch, but the workspace is on '{branch}'.")
        return branch

    def commit_fix_on_current_branch(
        self, task_id, patch_path, changed_files, summary, record_paths=(), frozen_prefixes=("tests/",),
        frozen_check=None, reason=None, kind="Fix",
    ):
        """Apply a fix on the CURRENT agent branch and commit it.

        summary: the agent's summary; the title uses its first sentence (short_subject).
        kind: "Fix" (correction loop) or "H3 revision" (I15: the title is
        "[T2] H3 revision: ...", not "[T2] Fix: H3 revision: ...").
        reason: the second line of the commit message. The default describes
        the kind; a document revision passes its own reason.

        Files under frozen_prefixes (the tests) may not change during a fix:
        an AI asked to "make the tests pass" could otherwise weaken the tests.
        If anything fails, only the fix is undone; the earlier commits stay.
        """

        patch_path = Path(patch_path).resolve()
        records = [self._relative(path) for path in record_paths]
        declared = sorted(set(changed_files))
        is_revision = kind != "Fix"

        # frozen_check(path) -> True also freezes a file, for tests found by
        # name rather than by folder (frontend tests such as App.test.tsx).
        frozen = [
            path for path in declared
            if path.startswith(tuple(frozen_prefixes)) or (frozen_check is not None and frozen_check(path))
        ]
        if frozen:
            raise FrozenFilesError("The fix tried to change frozen test files: " + ", ".join(frozen))

        branch = self.current_agent_branch()
        unexpected = [
            path for path in self._changed_paths()
            if path not in set(records) and not path.startswith(RECORDS_PREFIX)
        ]
        if unexpected:
            raise PilotGitError("The pilot workspace has unexpected changes: " + ", ".join(unexpected))

        self._git("apply", "--check", str(patch_path))
        state = {"applied": False, "committed": False}

        try:
            self._git("apply", str(patch_path))
            state["applied"] = True

            # A test file the agent did not declare also counts as "not declared".
            touched = [
                path for path in self._changed_paths()
                if path not in set(records) and not path.startswith(RECORDS_PREFIX)
            ]
            if touched != declared:
                raise PilotGitError(f"The fix changed {touched}, but the agent declared {declared}.")

            title = AGENT_ROLES[branch_role(branch)]["title"]
            why = "after the human's H3 feedback" if is_revision else "after failing tests (correction loop)"
            self._git("add", "--", *declared)
            self._git(
                *commit_identity(branch), "commit", "-m", f"[{task_id}] {kind}: {short_subject(summary, 60)}",
                "-m", reason or f"Proposed by the {title} {why}. Not approved yet: waiting for the H3 decision.",
            )
            code_commit = self._git("rev-parse", "--short", "HEAD").stdout.strip()
            state["committed"] = True
        except BaseException:  # also Ctrl+C: never leave a half-applied fix behind
            if state["applied"] and not state["committed"]:
                self._git("reset", "--quiet", check=False)
                self._git("apply", "-R", str(patch_path), check=False)
            raise

        records_commit = self.commit_records(
            task_id, record_paths, f"Record the {'revision' if is_revision else 'fix'} proposal and report"
        )

        return AgentCommitResult(
            task_id=task_id,
            branch=branch,
            base_branch=BASE_BRANCH,
            code_commit=code_commit,
            records_commit=records_commit,
            committed_files=declared,
        )

    def files_on_base(self, prefix):
        """Files under prefix that are committed on pilot/main (whatever branch is checked out)."""
        output = self._git("ls-tree", "-r", "--name-only", BASE_BRANCH, "--", prefix).stdout
        return sorted(line.strip() for line in output.splitlines() if line.strip())

    def read_file_on_base(self, path):
        """The text of a file committed on pilot/main, or None if it cannot be read."""
        completed = self._git("show", f"{BASE_BRANCH}:{path}", check=False)
        return completed.stdout if completed.returncode == 0 else None

    def read_file_at(self, revision, path):
        """The text of a file at a commit (for example "2c35be0~1"), or None if it is not there."""
        completed = self._git("show", f"{revision}:{path}", check=False)
        return completed.stdout if completed.returncode == 0 else None

    def files_changed_in_commit(self, commit):
        """The files one commit added, changed or deleted."""
        output = self._git("diff-tree", "--no-commit-id", "--name-only", "-r", commit).stdout
        return sorted(line.strip() for line in output.splitlines() if line.strip())

    def tracked_files(self, prefix="."):
        """I17: files under prefix that are committed in the checked-out branch."""
        output = self._git("ls-files", "--", prefix).stdout
        return sorted(line.strip() for line in output.splitlines() if line.strip())

    def files_new_on_branch(self, prefix="."):
        """I17: files under prefix that the agent branch added (they are not on the base)."""
        output = self._git("diff", "--name-only", "--diff-filter=A", f"{BASE_BRANCH}...HEAD", "--", prefix).stdout
        return sorted(line.strip() for line in output.splitlines() if line.strip())

    def adding_task_on_base(self, path):
        """I17: the task ("T1") of the newest pilot/main commit that added path, or None.

        Every agent commit starts with "[Tn]", and pilot/main only gets merges
        after an H3 approval, so this names the approved task that owns the file.
        """
        output = self._git("log", "--diff-filter=A", "--format=%s", BASE_BRANCH, "--", path, check=False).stdout
        newest = output.splitlines()[0].strip() if output.strip() else ""
        match = re.match(r"\[(T\d+)\]", newest)
        return match.group(1) if match else None

    def files_added_on_branch(self, prefix="tests/"):
        """Files under prefix that the agent branch added or changed vs. the base."""
        output = self._git("diff", "--name-only", f"{BASE_BRANCH}...HEAD", "--", prefix).stdout
        return sorted(line.strip() for line in output.splitlines() if line.strip())

    # --- H3 decisions (P1.6) -----------------------------------------------

    def branch_summary(self):
        """What the human reviews at H3: the agent's commits and changed code files."""
        branch = self.current_agent_branch()
        commits = self._git("log", "--format=%h %an: %s", f"{BASE_BRANCH}..HEAD").stdout.strip().splitlines()
        files = self._git("diff", "--stat", f"{BASE_BRANCH}...HEAD", "--", ".", f":(exclude){RECORDS_PREFIX}").stdout.strip()
        return {"branch": branch, "commits": commits, "changed_files": files}

    def merge_into_base(self, task_id, branch, gate="H3"):
        """After an H3 (or H2) approval: merge the agent branch into pilot/main."""
        if self.current_agent_branch() != branch:
            raise PilotGitError(f"Expected to be on {branch}.")
        if self._changed_paths():
            raise PilotGitError("Commit all records before merging.")

        self._git("switch", BASE_BRANCH)
        merged = self._git(
            *commit_identity(branch), "merge", "--no-ff", branch,
            "-m", f"[{task_id}] Merge {branch} after the human's {gate} approval",
            check=False,
        )
        if merged.returncode != 0:
            # Never leave a half-finished merge behind.
            self._git("merge", "--abort", check=False)
            self._git("switch", branch, check=False)
            raise PilotGitError("Merge failed: " + (merged.stderr or merged.stdout).strip())

        self._git("branch", "-d", branch)
        return self._git("rev-parse", "--short", "HEAD").stdout.strip()

    def push_base(self, remote="origin"):
        """Push pilot/main (only ever after an H3 approval)."""
        self._git("push", remote, BASE_BRANCH)

    def delete_agent_branch(self, branch):
        """After an H2/H3 rejection: go back to pilot/main and delete the attempt.

        Uncommitted run records (outputs/) do not block and are kept: they come
        along to pilot/main, and the next agent branch commits them. Any other
        uncommitted change (for example code edited by hand) still blocks.

        The records the branch COMMITTED are evaluation evidence too, so they are
        copied to pilot/main as uncommitted files before the branch is deleted.
        Returns the copied paths (for the reject record).
        """
        if not branch.startswith(BRANCH_PREFIX):
            raise PilotGitError("Only agent/ branches may be deleted.")
        if self.current_agent_branch() != branch:
            raise PilotGitError(f"Expected to be on {branch}.")
        self.refuse_changes_outside_records()
        # Read them while the branch still exists; written after the switch.
        branch_records = self._records_committed_on_branch(branch)
        self._switch_to_base_keeping_records()

        copied = []
        for path, content in branch_records.items():
            file = self.pilot_root / path
            # Never overwrite: a file already there (on pilot/main, or an
            # uncommitted record just carried over) is kept as it is.
            if file.exists():
                continue
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)
            copied.append(path)

        self._git("branch", "-D", branch)
        return copied

    def _records_committed_on_branch(self, branch):
        """{path: bytes} of the files under outputs/ that the branch added or changed.

        "pilot/main...branch" (three dots) compares the branch with the point
        where it left pilot/main, so only the branch's own work is listed.
        --diff-filter=AM: added or modified files (a deleted file has nothing to
        copy). --no-renames: a renamed file is listed under its new name, as added.
        The "-- outputs/" limit means pilot code and tests are never copied.
        """
        names = self._git(
            "diff", "--name-only", "--no-renames", "--diff-filter=AM",
            f"{BASE_BRANCH}...{branch}", "--", RECORDS_PREFIX,
        ).stdout
        records = {}
        for path in sorted(line.strip() for line in names.splitlines() if line.strip()):
            # The file's exact bytes as committed on the branch. Not through
            # _git(), which reads text: bytes are copied unchanged.
            shown = subprocess.run(
                ["git", "-C", str(self.pilot_root), "show", f"{branch}:{path}"],
                capture_output=True, timeout=self.timeout_seconds, shell=False, check=False,
            )
            if shown.returncode != 0:
                raise PilotGitError(f"Could not read {path} on {branch}: {shown.stderr.decode('utf-8', 'replace').strip()}")
            records[path] = shown.stdout
        return records

    def leave_architecture_branch(self):
        """After an interrupted H2 review: go back to pilot/main, keep the revision branch.

        The branch is not deleted: its commit holds the human's notes record,
        which must not be lost. Returns the branch left, or None when the
        workspace is not on an architecture revision branch (nothing to do).
        """
        branch = self._git("branch", "--show-current", check=False).stdout.strip()
        if not branch.startswith(ARCHITECTURE_BRANCH):
            return None
        self.refuse_changes_outside_records()
        self._switch_to_base_keeping_records()
        return branch

    def refuse_changes_outside_records(self):
        """Stop if anything other than a run record is uncommitted (never weaken this)."""
        unexpected = [path for path in self._changed_paths() if not path.startswith(RECORDS_PREFIX)]
        if unexpected:
            raise PilotGitError("The pilot workspace has unexpected changes: " + ", ".join(unexpected))

    def _switch_to_base_keeping_records(self):
        """Switch to pilot/main and take the uncommitted run records along.

        A plain "git switch" carries uncommitted files only when pilot/main has
        the same version of them. For a record that differs (for example the
        snapshot, refreshed on the agent branch) it refuses to switch. So:
        1. copy every uncommitted record into memory,
        2. switch with --discard-changes (this throws away local changes!),
        3. write the records back, byte for byte.
        Callers MUST call refuse_changes_outside_records() first, so the only
        local changes that step 2 can throw away are the records saved in step 1.
        """
        saved = {}
        for path in self.pending_records():
            file = self.pilot_root / path
            if file.is_file():  # a deleted record has no content to keep
                saved[path] = file.read_bytes()

        self._git("switch", "--discard-changes", BASE_BRANCH)

        for path, content in saved.items():
            file = self.pilot_root / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_bytes(content)

    def commit_records(self, task_id, record_paths, message):
        """Commit run records (reports, proposals) on the current agent branch."""
        branch = self.current_agent_branch()
        records = [self._relative(path) for path in record_paths]
        to_commit = [path for path in records if path in self._changed_paths()]
        if not to_commit:
            return None

        self._git("add", "--", *to_commit)
        self._git(*commit_identity(branch), "commit", "-m", f"[{task_id}] {message}")
        return self._git("rev-parse", "--short", "HEAD").stdout.strip()

    def changed_paths(self):
        """W2: every uncommitted change in the pilot (to find files a test run left behind)."""
        return list(self._changed_paths())

    def pending_records(self):
        """Run records under outputs/ that are not committed yet."""
        return [path for path in self._changed_paths() if path.startswith(RECORDS_PREFIX)]

    # --- H2 architecture revision (P2.5b-2) --------------------------------

    def start_architecture_revision(self):
        """Create agent/architecture-revision-<n> from a clean pilot/main and switch to it."""
        self.ensure_ready()
        existing = self._git("branch", "--list", f"{ARCHITECTURE_BRANCH}*").stdout
        number = len([line for line in existing.splitlines() if line.strip()]) + 1
        branch = f"{ARCHITECTURE_BRANCH}{number}"
        self._git("switch", "-c", branch)
        return branch

    def commit_architecture_revision(self, architecture, record_path):
        """Write the revised architecture and commit it with the record of the human's notes.

        Only these two files are committed, by the Architect Agent. If anything
        goes wrong, the architecture file is restored, so no half-done change stays.
        """
        branch = self.current_agent_branch()
        if branch_role(branch) != "architect":
            raise PilotGitError(f"Architecture revisions belong on {ARCHITECTURE_BRANCH}<n>, not on {branch}.")

        record = self._relative(record_path)
        if not record.startswith(RECORDS_PREFIX):
            raise PilotGitError(f"The notes record must be under {RECORDS_PREFIX}: {record}")

        # newline="\n": Git stores LF, like the files written by the other agents.
        (self.pilot_root / ARCHITECTURE_FILE).write_text(architecture, encoding="utf-8", newline="\n")
        try:
            changed = [path for path in self._changed_paths() if not path.startswith(RECORDS_PREFIX)]
            if changed != [ARCHITECTURE_FILE]:
                raise PilotGitError(
                    f"The revision must change only {ARCHITECTURE_FILE}; changed: {changed or 'nothing'}"
                )
            self._git("add", "--", ARCHITECTURE_FILE, record)
            self._git(
                *commit_identity(branch), "commit", "-m", "[architecture] Revise the architecture after the H2 notes",
                "-m", "Proposed by the Software Architect Agent. Not approved yet: waiting for the human's H2 decision.",
            )
        except BaseException:  # also Ctrl+C: never leave a half-written architecture
            self._git("reset", "--quiet", check=False)
            self._git("checkout", "--", ARCHITECTURE_FILE, check=False)
            raise
        return self._git("rev-parse", "--short", "HEAD").stdout.strip()

    def _undo_branch(self, branch, patch_path, state):
        """Go back to the base branch and remove the failed attempt.

        Only the patch's own changes are undone: run records (the proposal,
        the report and the refreshed snapshot) are kept, so the failure stays
        visible and can be reviewed.
        """
        if state["applied"] and not state["committed"]:
            # Unstage first, then reverse exactly the changes the patch made
            # (this also removes files the patch created).
            self._git("reset", "--quiet", check=False)
            self._git("apply", "-R", str(patch_path), check=False)
        self._git("switch", BASE_BRANCH, check=False)
        self._git("branch", "-D", branch, check=False)
