"""I17 (#93): task tests vs regression tests, and which task owns each test file.

Ownership rule: a test file belongs to this task when this agent branch added
it, or when the newest pilot/main commit that added it starts with "[Tn]" for
this task. pilot/main only gets merges after an H3 approval, so that names
approved work. Agent reports are not used: they also list rejected attempts.

Regression tests: every other committed test file (backend pytest and frontend
Vitest), run once after the task tests. They never trigger a fix and never
install anything: a missing environment gives "not_run" plus a warning.
"""

from typing import Callable, NamedTuple

from agents.correction_loop import FrozenTests, summarize_run

UNKNOWN_OWNER = "?"


class TestGroup(NamedTuple):
    __test__ = False  # not a pytest test class

    label: str  # "pytest" or "Vitest"
    tests: FrozenTests  # which files belong to this group
    run_tests: Callable  # run_task_tests or run_frontend_task_tests
    check_environment: Callable  # () -> EnvironmentResult; must never install


class TestOwnership(NamedTuple):
    __test__ = False

    task_id: str
    owners: dict  # every committed test file -> its task ("?" = unknown)

    @property
    def own(self):
        return sorted(path for path, owner in self.owners.items() if owner == self.task_id)

    @property
    def others(self):
        return {path: owner for path, owner in self.owners.items() if owner != self.task_id}

    def describe(self, paths):
        return ", ".join(f"{path} ({self.owners.get(path, UNKNOWN_OWNER)})" for path in paths)


class TestSuites:
    """The pilot's test groups: backend pytest always, frontend Vitest when a UI stack is approved."""

    __test__ = False

    def __init__(self, groups):
        self.groups = list(groups)

    def is_test(self, path):
        return any(group.tests.is_test(path) for group in self.groups)

    def test_files(self, git_agent):
        return [path for path in git_agent.tracked_files() if self.is_test(path)]

    def ownership(self, git_agent, task_id):
        new_on_branch = set(git_agent.files_new_on_branch())
        owners = {}
        for path in self.test_files(git_agent):
            owners[path] = task_id if path in new_on_branch else (git_agent.adding_task_on_base(path) or UNKNOWN_OWNER)
        return TestOwnership(task_id, owners)

    def own_tests(self, ownership, frozen, pilot_root):
        """The task's own test files of its group (frozen), as task tests for a re-test or revision."""
        return [path for path in ownership.own if frozen.is_test(path) and (pilot_root / path).is_file()]

    def freeze_check(self, ownership, tests_may_change):
        """Which changed files a fix or revision must not touch.

        Tests frozen: every test file of every group. Tests allowed by the human:
        only test files of other tasks (own files and new files may change).
        """
        if tests_may_change:
            others = ownership.others
            return lambda path: path in others
        return self.is_test

    def run_regression(self, orchestrator, task, pilot_root, architecture, task_tests, ownership):
        """Run every other committed test file once; returns the report fields."""
        task_tests = set(task_tests)
        files = [path for path in ownership.owners if path not in task_tests and (pilot_root / path).is_file()]
        fields = {
            "regression_tests": files,
            "regression_owners": {path: ownership.owners[path] for path in files},
            "regression_runs": [],
            "regression_not_run": [],
        }
        for group in self.groups:
            paths = [path for path in files if group.tests.is_test(path)]
            if not paths:
                continue
            check = group.check_environment()
            if check.status != "ready":
                fields["regression_not_run"].append(f"{group.label}: {ownership.describe(paths)} not run - {check.detail}")
                continue
            try:
                evidence = group.run_tests(orchestrator, task, pilot_root, paths,
                                           architecture=architecture, python_executable=check.python)
            except ValueError as error:  # for example a test path Vitest may not get
                fields["regression_not_run"].append(f"{group.label}: {ownership.describe(paths)} not run - {error}")
                continue
            fields["regression_runs"].append(summarize_run(evidence, 0))

        runs = fields["regression_runs"]
        if any(not run.passed for run in runs):
            fields["regression_result"] = "failed"
        elif runs:
            fields["regression_result"] = "passed"
        else:
            fields["regression_result"] = "not_run" if files else "none"
        return fields
