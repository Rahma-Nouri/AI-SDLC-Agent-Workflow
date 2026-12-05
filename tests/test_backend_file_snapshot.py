from main import collect_backend_file_context


def test_backend_file_context_collects_only_allowed_file_snapshots(tmp_path):
    backend_folder = tmp_path / "pilot" / "app" / "backend"
    backend_folder.mkdir(parents=True)
    backend_file = backend_folder / "main.py"
    backend_file.write_text("app = object()\n", encoding="utf-8")

    tests_folder = tmp_path / "tests"
    tests_folder.mkdir()
    backend_test = tests_folder / "test_backend_app.py"
    backend_test.write_text("def test_app():\n    pass\n", encoding="utf-8")
    unrelated_test = tests_folder / "test_other.py"
    unrelated_test.write_text("def test_other():\n    pass\n", encoding="utf-8")

    requirements = tmp_path / "requirements.txt"
    requirements.write_text("fastapi==1.0.0\n", encoding="utf-8")

    frontend_folder = tmp_path / "pilot" / "app" / "frontend"
    frontend_folder.mkdir(parents=True)
    frontend_file = frontend_folder / "App.tsx"
    frontend_file.write_text("export default function App() {}\n", encoding="utf-8")

    context = collect_backend_file_context(tmp_path)

    assert context["existing_files_complete"] is True
    assert context["existing_files"] == {
        "pilot/app/backend/main.py": backend_file.read_bytes().decode("utf-8"),
        "requirements.txt": requirements.read_bytes().decode("utf-8"),
        "tests/test_backend_app.py": backend_test.read_bytes().decode("utf-8"),
    }
    assert "test_other.py" not in context["existing_files"]
    assert "pilot/app/frontend/App.tsx" not in context["existing_files"]


def test_backend_file_context_includes_the_gitignore_baseline(tmp_path):
    # I19 (#95): the Backend Agent may add pilot_data/ and uploads/, so it needs the current file.
    (tmp_path / ".gitignore").write_text("__pycache__/\n.venv/\n", encoding="utf-8", newline="\n")
    (tmp_path / "README.md").write_text("Not for the backend agent.\n", encoding="utf-8")

    context = collect_backend_file_context(tmp_path)

    assert context["existing_files"] == {".gitignore": "__pycache__/\n.venv/\n"}
    assert context["existing_file_paths"] == [".gitignore"]


def test_backend_file_context_skips_pycache_and_binary_files(tmp_path):
    # I18 (#94): a .pyc left by a manual pytest run crashed --backend-patch T3.
    backend_folder = tmp_path / "pilot" / "app" / "backend"
    (backend_folder / "__pycache__").mkdir(parents=True)
    (backend_folder / "__pycache__" / "parser.cpython-314.pyc").write_bytes(b"\x8f\x00\xff binary")
    (backend_folder / ".pytest_cache" / "v").mkdir(parents=True)
    (backend_folder / ".pytest_cache" / "v" / "lastfailed").write_text("{}", encoding="utf-8")
    (backend_folder / "data.db").write_bytes(b"SQLite format 3\x00\x8f\xff")
    (backend_folder / "parser.py").write_text("def parse():\n    return 1\n", encoding="utf-8")
    (backend_folder / "models.py").write_text("TABLES = []\n", encoding="utf-8")

    context = collect_backend_file_context(tmp_path)

    assert context["existing_file_paths"] == ["pilot/app/backend/models.py", "pilot/app/backend/parser.py"]
    assert set(context["existing_files"]) == set(context["existing_file_paths"])
