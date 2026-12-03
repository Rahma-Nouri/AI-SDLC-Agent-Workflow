"""Automatic checks for AI-generated code (P1.8).

Each check comes from a real failure seen in this project:

A. imports_vs_requirements: the agent's code imports a package that is not in
   the pilot's requirements.txt (failure cases #5, #15).
B. unclosed_resources: a database connection or engine is opened but never
   closed, which breaks on Windows (failure cases #12 and #18 - seen twice).

For documents written by the Documentation Agent (P2.3), two checks look for
hallucinated references - names that sound right but do not exist:

C. docs_paths: a file path in `backticks` that does not exist in the pilot.
D. docs_names: a code name in `backticks` (a function such as `get_engine()`,
   a class such as `ExamSession`, or `Class.method`) that is not defined,
   imported or used anywhere in the pilot's Python code.

For the agent's own report (I6), three checks look for acceptance criteria
marked "addressed" that are probably overstated:

R1. criteria_strong_claim: the criterion uses a strong word (all, benchmark,
    without, approved...). Only a hint: read the proving test yourself.
R2. criteria_no_test: a code agent's evidence names no test that exists.
R3. criteria_hedge: the evidence or an assumption weakens the claim itself
    (proposed, waiting, fallback, only...).

And one check on revisions and fixes that changed test files (I6):

R4. removed_assertions: assert lines were removed, and values they checked
    are no longer checked by any test.

And one check on the frontend's package.json (I9):

V. package_versions: a package has another version than the one approved at
   H2b (ui_stack.versions), or is not in the approved package list.

The checks only WARN. They are simple rules (heuristics), so they can be
wrong; the human sees the warnings at H3 and makes the decision.
"""

import ast
import difflib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Literal

from agents.agent_contracts import ContractModel
from agents.pilot_environment import read_requirements

# Import names that differ from the package name on PyPI.
IMPORT_TO_PACKAGE = {
    "yaml": "pyyaml",
    "sklearn": "scikit-learn",
    "PIL": "pillow",
    "cv2": "opencv-python",
    "dotenv": "python-dotenv",
    "bs4": "beautifulsoup4",
    "fitz": "pymupdf",
    "pptx": "python-pptx",
    "docx": "python-docx",
    "jwt": "pyjwt",
    "dateutil": "python-dateutil",
}

# Calls that open a database connection or engine.
RESOURCE_OPENERS = {"connect", "create_engine", "get_engine", "get_connection"}
CLOSING_METHODS = {"close", "dispose"}


class ValidationFinding(ContractModel):
    check: Literal[
        "imports_vs_requirements", "unclosed_resources", "docs_paths", "docs_names",
        "criteria_strong_claim", "criteria_no_test", "criteria_hedge", "removed_assertions",
        "package_versions",
    ]
    file: str
    line: int
    message: str


def normalize_package(name):
    """'SQLAlchemy>=2.0' -> 'sqlalchemy'; 'python_dotenv' -> 'python-dotenv'."""
    base = re.split(r"[<>=!~;\[\s]", name.strip(), maxsplit=1)[0]
    return base.lower().replace("_", "-")


# --- A. imports vs requirements --------------------------------------------

def top_level_imports(tree):
    """(module name, line) for every absolute import in a file."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0], node.lineno
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module.split(".")[0], node.lineno


def check_imports_vs_requirements(path, tree, required_packages, local_roots):
    findings = []
    seen = set()
    for module, line in top_level_imports(tree):
        if module in seen or module in sys.stdlib_module_names or module in local_roots:
            continue
        seen.add(module)
        package = normalize_package(IMPORT_TO_PACKAGE.get(module, module))
        if package not in required_packages:
            findings.append(ValidationFinding(
                check="imports_vs_requirements", file=path, line=line,
                message=f"imports '{module}', but '{package}' is not in requirements.txt",
            ))
    return findings


# --- B. unclosed resources ---------------------------------------------------

def call_name(call):
    """'connect' for sqlite3.connect(...), 'get_engine' for get_engine(...)."""
    function = call.func
    if isinstance(function, ast.Attribute):
        return function.attr
    if isinstance(function, ast.Name):
        return function.id
    return None


def target_key(node):
    """'engine' for engine, 'self.engine' for self.engine; None otherwise."""
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return f"{node.value.id}.{node.attr}"
    return None


def is_sqlite_connect(call):
    function = call.func
    return (isinstance(function, ast.Attribute) and function.attr == "connect"
            and isinstance(function.value, ast.Name) and function.value.id == "sqlite3")


def sqlite_factories(tree):
    """Functions in this file that open and return a sqlite3 connection."""
    names = {"get_connection"}
    for function in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        if any(isinstance(n, ast.Call) and is_sqlite_connect(n) for n in ast.walk(function)):
            names.add(function.name)
    return names


def check_unclosed_resources(path, tree):
    findings = []

    closed = set()      # keys with .close() / .dispose() anywhere in the file
    returned = set()    # keys returned (a factory hands the resource to its caller)
    in_with = set()     # keys used as a context manager: with key:
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in CLOSING_METHODS:
            key = target_key(node.func.value)
            if key:
                closed.add(key)
        elif isinstance(node, ast.Return) and node.value is not None:
            key = target_key(node.value)
            if key:
                returned.add(key)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                key = target_key(item.context_expr)
                if key:
                    in_with.add(key)

    factories = sqlite_factories(tree)

    for node in ast.walk(tree):
        # A connection stored in a variable must be closed, returned, or used in "with".
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call) and call_name(node.value) in RESOURCE_OPENERS:
            for target in node.targets:
                key = target_key(target)
                if key and key not in closed | returned | in_with:
                    findings.append(ValidationFinding(
                        check="unclosed_resources", file=path, line=node.lineno,
                        message=f"'{key}' is opened with {call_name(node.value)}() but never closed "
                                "(.close()/.dispose()); on Windows the database file stays locked",
                    ))

        # "with sqlite3.connect(...)" only commits; it does NOT close (case #12).
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                expr = item.context_expr
                if isinstance(expr, ast.Call) and (is_sqlite_connect(expr) or call_name(expr) in factories):
                    findings.append(ValidationFinding(
                        check="unclosed_resources", file=path, line=node.lineno,
                        message=f"'with {call_name(expr)}(...)' only commits for sqlite3; "
                                "it does not close the connection",
                    ))
    return findings


# --- checks C and D: references in Markdown documents -------------------------

# Folders that are never part of the pilot's own content.
IGNORED_FOLDERS = {".git", ".venv", "node_modules", "dist", "__pycache__", "outputs"}

FENCE = re.compile(r"^\s*(```|~~~)")
INLINE_CODE = re.compile(r"`([^`\n]+)`")
# A path: no spaces, and either a folder part ("pilot/app") or a file ending (".py").
PATH_LIKE = re.compile(r"^[\w.\-/]+$")
FILE_ENDING = re.compile(r"\.[A-Za-z]{1,5}$")
# Code names: get_engine(), ExamSession, Base.metadata, Base.metadata.create_all()
CALL_NAME = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)*\(\)$")
DOTTED_NAME = re.compile(r"^[A-Za-z_]\w*(\.[A-Za-z_]\w*)+$")
CLASS_NAME = re.compile(r"^[A-Z][a-z0-9]+(?:[A-Z][a-z0-9]*)+$")
# I7: a database column such as `users.id` (table.column).
TABLE_COLUMN = re.compile(r"^([A-Za-z_]\w*)\.[A-Za-z_]\w*$")
CREATE_TABLE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[\"`\[]?(\w+)", re.IGNORECASE)


def pilot_files(pilot_root):
    """Relative paths of the pilot's own files and folders (without generated ones)."""
    pilot_root = Path(pilot_root)
    found = set()
    for path in pilot_root.rglob("*"):
        relative = path.relative_to(pilot_root)
        if IGNORED_FOLDERS & set(relative.parts):
            continue
        found.add(relative.as_posix())
    return found


def defined_names(pilot_root, files):
    """Every class, function, assigned, imported or attribute name in the pilot's Python code."""
    names = set()
    for relative in files:
        if not relative.endswith(".py"):
            continue
        try:
            tree = ast.parse((Path(pilot_root) / relative).read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                names.add(node.name)
            elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                # Also attributes the code only uses, such as Base.metadata.create_all:
                # they come from a library, and a document may name them correctly.
                names.add(node.attr)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    names.add((alias.asname or alias.name).split(".")[0])
                    names.add(alias.name.split(".")[-1])
    return names


def table_names(pilot_root, files):
    """The database tables the pilot's Python code defines: __tablename__ = "users"
    (SQLAlchemy) and CREATE TABLE users (raw SQL)."""
    tables = set()
    for relative in files:
        if not relative.endswith(".py"):
            continue
        try:
            tree = ast.parse((Path(pilot_root) / relative).read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError, OSError):
            continue
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant)
                    and isinstance(node.value.value, str)
                    and any(isinstance(target, ast.Name) and target.id == "__tablename__" for target in node.targets)):
                tables.add(node.value.value)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                tables.update(CREATE_TABLE.findall(node.value))
    return tables


def inline_code_spans(text):
    """(line number, `code` text) outside fenced code blocks such as Mermaid diagrams."""
    in_fence = False
    for number, line in enumerate(text.splitlines(), start=1):
        if FENCE.match(line):
            in_fence = not in_fence
            continue
        if not in_fence:
            for match in INLINE_CODE.finditer(line):
                yield number, match.group(1).strip()


def looks_like_path(token):
    # "/api/v1/exams" is an API route, not a file; "https://..." is a link.
    if token.startswith("/") or "://" in token or not PATH_LIKE.match(token):
        return False
    return "/" in token or bool(FILE_ENDING.search(token))


def check_markdown_references(relative, text, files, names, tables=frozenset()):
    """Checks C and D for one Markdown document. tables: the pilot's real table names."""
    basenames = {PurePosixPath(path).name for path in files}
    findings = []

    for line, token in inline_code_spans(text):
        # I7: `users.id` names a column of a real table. Without this, ".id" looks like a
        # file ending, and check C warned "`users.id` does not exist" (T1 docs, P2.3b).
        # Only real tables pass: an invented `exam_attempt_answers.id` still warns.
        # (The column itself is not checked.)
        table_column = TABLE_COLUMN.match(token)
        if table_column and table_column.group(1) in tables:
            continue

        if CALL_NAME.match(token) or DOTTED_NAME.match(token) or CLASS_NAME.match(token):
            # For Base.metadata.create_all() the first and last parts must exist.
            parts = token.removesuffix("()").split(".")
            # A dotted name with a file ending (database.py) is a path, handled below.
            if not (DOTTED_NAME.match(token) and FILE_ENDING.search(token) and looks_like_path(token)):
                missing = [part for part in {parts[0], parts[-1]} if part not in names]
                if missing:
                    findings.append(ValidationFinding(
                        check="docs_names", file=relative, line=line,
                        message=f"`{token}`: {', '.join(sorted(missing))} is not found in the pilot's Python code",
                    ))
                continue

        if looks_like_path(token):
            clean = token.rstrip("/")
            exists = clean in files if "/" in clean else clean in basenames
            if not exists:
                findings.append(ValidationFinding(
                    check="docs_paths", file=relative, line=line,
                    message=f"`{token}` does not exist in the pilot workspace",
                ))
    return findings


# --- I6, R1-R3: overstated acceptance criteria in the agent's report ----------

# R1: words that promise more than one small test usually proves. Real cases:
# T1 docs "documented and approved" and "all service contracts"; T2 attempt-1
# and attempt-2 "benchmarked" and "without structural corruption".
STRONG_WORDS = re.compile(
    r"\b(?:all|every|without|fully|approved)\b|\b(?:benchmark|compar|complete)\w*|\b100%",
    re.IGNORECASE,
)
# R3: words that take the claim back. Real cases: T1 docs evidence "Status
# 'Proposed - waiting for human approval'" for "approved"; T2 attempt-1
# assumption "may run with lightweight native stream parsing fallback".
HEDGE_WORDS = re.compile(
    r"\b(?:proposed|waiting|not yet|only|partial\w*|fallback\w*|mock\w*|stub\w*|todo)\b",
    re.IGNORECASE,
)
# R2 applies only to agents that write tests (the Documentation Agent writes none).
CODE_ROLES = {"backend", "frontend"}
PYTHON_TEST = re.compile(r"^\s*(?:async\s+)?def\s+(test_\w+)", re.MULTILINE)
JS_TEST = re.compile(r"\b(?:it|test)\(\s*(['\"`])(.+?)\1")
JS_TEST_FILE = re.compile(r"\.(?:test|spec)\.[jt]sx?$")


def known_test_names(pilot_root):
    """Names of the tests in the pilot workspace: test_ functions and Vitest titles."""
    names = set()
    for path in Path(pilot_root).rglob("*"):
        if IGNORED_FOLDERS & set(path.relative_to(pilot_root).parts) or not path.is_file():
            continue
        is_python = path.suffix == ".py" and path.name.startswith("test_")
        if not (is_python or JS_TEST_FILE.search(path.name)):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        names.update(PYTHON_TEST.findall(text) if is_python else (title for _quote, title in JS_TEST.findall(text)))
    return names


def unique_matches(pattern, text):
    return list(dict.fromkeys(match.group(0).lower() for match in pattern.finditer(text or "")))


def check_report_claims(report_file, report, role, known_tests):
    """R1-R3 on one agent report (a dict). line = the criterion's or assumption's number."""
    findings = []

    def warn(check, line, message):
        findings.append(ValidationFinding(check=check, file=report_file, line=line, message=message))

    for number, item in enumerate(report.get("acceptance_criteria") or [], start=1):
        if item.get("status") != "addressed":
            continue
        criterion, evidence = item.get("criterion") or "", item.get("evidence") or ""
        label = f"criterion {number} '{criterion[:60]}'"
        for word in unique_matches(STRONG_WORDS, criterion):
            warn("criteria_strong_claim", number, f"{label}: strong claim '{word}' - check that a test really proves it")
        # T2 attempt-1: "benchmarked in tests/test_backend_parser.py" names a file, not a test.
        if role in CODE_ROLES and not any(name in evidence for name in known_tests):
            warn("criteria_no_test", number, f"{label}: addressed, but the evidence names no existing test")
        for word in unique_matches(HEDGE_WORDS, evidence):
            warn("criteria_hedge", number, f"{label}: addressed, but the evidence says '{word}'")

    for number, assumption in enumerate(report.get("assumptions") or [], start=1):
        for word in unique_matches(HEDGE_WORDS, assumption):
            warn("criteria_hedge", number,
                 f"assumption {number} says '{word}': check that no 'addressed' criterion depends on it")
    return findings


# --- I6, R4: assertions removed by a fix or revision -----------------------------

# Real case: the H3 revision 2c35be0 on agent/T2-attempt-2 removed 12 assert lines
# and added 15, so a simple count looked better, yet "Section A: Algorithms" and
# three more expected values were no longer checked anywhere.
ASSERT_LINE = re.compile(r"^\s*(?:self\.)?assert|\bexpect\(")
STRING_LITERAL = re.compile(r"""(["'])((?:\\.|(?!\1).){3,}?)\1""")
MAX_LISTED = 6


def literals_still_checked(path, text):
    """String values used inside test functions (Python) or on expect/assert lines (others).

    Helper functions do not count: the T2 PDF generator still draws
    "Section A: Algorithms", but no test checks it any more.
    """
    if path.endswith(".py"):
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = None
        if tree is not None:
            return {
                node.value
                for function in ast.walk(tree)
                if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and function.name.startswith("test")
                for node in ast.walk(function)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }
    return {literal for line in text.splitlines() if ASSERT_LINE.search(line) for _q, literal in STRING_LITERAL.findall(line)}


def check_removed_assertions(path, old_text, new_text, commit):
    """R4 for one test file changed by a fix or revision commit."""
    removed, added = [], []
    for line in difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), lineterm="", n=0):
        if line.startswith(("---", "+++", "@@")):
            continue
        if ASSERT_LINE.search(line[1:]):
            (removed if line.startswith("-") else added).append(line[1:])
    if not removed:
        return []

    kept = literals_still_checked(path, new_text)
    lost = list(dict.fromkeys(
        literal for line in removed for _q, literal in STRING_LITERAL.findall(line)
        if not any(literal in value for value in kept)
    ))
    if not lost and len(added) >= len(removed):
        return []  # rewritten, but every checked value is still checked
    message = f"commit {commit}: {len(removed)} assert lines removed, {len(added)} added"
    if lost:
        shown = ", ".join(repr(value) for value in lost[:MAX_LISTED])
        more = f" and {len(lost) - MAX_LISTED} more" if len(lost) > MAX_LISTED else ""
        message += f"; no longer checked by any test: {shown}{more}"
    return [ValidationFinding(check="removed_assertions", file=path, line=0, message=message)]


# --- V: package versions (I9) --------------------------------------------------

SNAPSHOT = ("outputs", "approved_context", "current_approved_context.json")


def approved_ui_stack(pilot_root):
    """The snapshot's ui_stack, or {} when there is none or it cannot be read."""
    try:
        snapshot = json.loads(Path(pilot_root).joinpath(*SNAPSHOT).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    ui_stack = snapshot.get("ui_stack") if isinstance(snapshot, dict) else None
    return ui_stack if isinstance(ui_stack, dict) else {}


def check_package_versions(path, text, versions):
    """package.json against the versions approved at H2b. No versions: nothing to check."""
    if not versions:
        return []
    try:
        data = json.loads(text)
    except ValueError:
        return []
    lines = text.splitlines()

    def line_of(name):
        return next((number for number, line in enumerate(lines, 1) if f'"{name}"' in line), 0)

    findings = []
    for section in ("dependencies", "devDependencies"):
        values = data.get(section) if isinstance(data, dict) else None
        for name, version in (values.items() if isinstance(values, dict) else ()):
            approved = versions.get(name)
            if approved is None:
                message = f"{name} ({section}) is not in the package list approved at H2b"
            elif version != approved:
                message = f"{name} is '{version}', but H2b approved '{approved}'"
            else:
                continue
            findings.append(ValidationFinding(check="package_versions", file=path, line=line_of(name), message=message))
    return findings


# --- running the checks -------------------------------------------------------

def validate_files(pilot_root, changed_paths):
    """Run all checks on the changed Python and Markdown files of the pilot workspace."""
    pilot_root = Path(pilot_root)
    required = {normalize_package(item) for item in read_requirements(pilot_root / "requirements.txt")}
    # Top-level folders and modules of the pilot itself are local, not packages.
    local_roots = {entry.stem if entry.suffix == ".py" else entry.name for entry in pilot_root.iterdir()}

    findings = []
    ui_stack = approved_ui_stack(pilot_root)
    package_json = f"{ui_stack.get('frontend_folder', '')}/package.json"
    if ui_stack.get("versions") and package_json in changed_paths and (pilot_root / package_json).is_file():
        text = (pilot_root / package_json).read_text(encoding="utf-8")
        findings += check_package_versions(package_json, text, ui_stack["versions"])

    markdown = [relative for relative in sorted(changed_paths) if relative.endswith(".md")]
    if markdown:
        files = pilot_files(pilot_root)
        names = defined_names(pilot_root, files)
        tables = table_names(pilot_root, files)
        for relative in markdown:
            path = pilot_root / relative
            if path.is_file():
                findings += check_markdown_references(relative, path.read_text(encoding="utf-8"), files, names, tables)

    for relative in sorted(changed_paths):
        path = pilot_root / relative
        if path.suffix != ".py" or not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError as error:
            findings.append(ValidationFinding(
                check="imports_vs_requirements", file=relative, line=error.lineno or 0,
                message=f"could not be parsed: {error.msg}",
            ))
            continue
        findings += check_imports_vs_requirements(relative, tree, required, local_roots)
        findings += check_unclosed_resources(relative, tree)
    return findings
