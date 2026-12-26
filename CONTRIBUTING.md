# Contributing to uiautomator2-mcp-server

Thank you for your interest in contributing to uiautomator2-mcp-server! This document provides guidelines and instructions for contributing to the project.

## Code of Conduct

Participating in this project means following the [Code of Conduct](CODE_OF_CONDUCT.md).

## Getting Started

### Prerequisites

- Python 3.11 or higher
- Git
- ADB (Android Debug Bridge) - only needed for integration tests
- An Android device with USB debugging enabled - only needed for integration tests

### Setting Up Your Development Environment

1. **Fork and clone the repository:**
   ```bash
   git clone https://github.com/your-username/uiautomator2-mcp-server.git
   cd uiautomator2-mcp-server
   ```

2. **Install development dependencies:**
   ```bash
   # Install uv (recommended)
   curl -LsSf https://astral.sh/uv/install.sh | sh  # Linux/macOS
   # or
   powershell -c "irm https://astral.sh/uv/install.ps1 | iex"  # Windows

   # Install dependencies using uv
   uv sync --dev --extra vision
   ```

   The `vision` extra is optional at runtime, but the scrcpy unit tests need it: without it they are not collected. PyAV has no wheels for Python 3.15 yet, so on 3.15 run the suite without the extra.

   The project is managed entirely with uv: never use `pip` directly, run tools through `uv run` / `uvx`, and add or remove dependencies with `uv add` / `uv remove` (do not hand-edit `pyproject.toml` dependencies; commit the resulting `uv.lock` change).

3. **Activate the virtual environment:**
   ```bash
   # Linux/macOS
   source .venv/bin/activate

   # Windows (PowerShell)
   .venv\Scripts\activate
   ```

4. **Install pre-commit hooks (highly recommended):**
   ```bash
   uvx pre-commit install
   ```

   This will automatically run linters and formatters before each commit.

## Development Workflow

### Running Tests

We use pytest for testing. Tests are organized into:
- **Unit tests** (`tests/unit/`) - Fast tests that don't require external dependencies
- **Integration tests** (`tests/integration/`) - Tests that require a real Android device

```bash
# Run all tests
pytest

# Run only unit tests (fast, no device required)
pytest -m unit

# Run integration tests (requires Android device)
pytest -m integration

# Run with coverage report
pytest --cov=src/u2mcp --cov-report=html --cov-report=term-missing

# Run a specific test file
pytest tests/unit/test_device.py

# Run a specific test
pytest tests/unit/test_device.py::test_device_list
```

### Test Markers

We use pytest markers to categorize tests:
- `unit` - Unit tests (fast, no external dependencies)
- `integration` - Integration tests (require Android device)
- `slow` - Slow running tests
- `device` - Tests that require actual Android device

### Testing Rules (Mandatory)

- **Use pytest exclusively. Never import stdlib `unittest` anywhere in the project — this includes `unittest.mock`** (`MagicMock`, `patch`, `TestCase`, etc.).
- Patch with pytest's built-in `monkeypatch` fixture (`monkeypatch.setattr`) for simple attribute/module patching.
- For mock objects and `patch`-style auto-restoring patching, use the `pytest-mock` plugin's `mocker` fixture (`mocker.MagicMock()`, `mocker.patch(...)`).
- Assert with plain `assert` statements; never use `unittest`'s `assertEqual`-style methods.

### Writing Tests

When adding new features, please include appropriate tests:

1. **Unit Tests:** Mock external dependencies (uiautomator2, adbutils)
   ```python
   @pytest.mark.unit
   async def test_my_tool(mocker):
       # Arrange
       device = mocker.MagicMock()
       device.some_method.return_value = "expected"
   ```

2. **Integration Tests:** Test against real device (when applicable)
   ```python
   @pytest.mark.integration
   @pytest.mark.device
   async def test_my_tool_real_device():
       # This test requires a connected device
       result = await my_tool(serial="emulator-5554")
       assert result is not None
   ```

### Linting, Formatting, and Type Checking

Ruff linting and formatting, three type checkers (`ty`, `mypy`, `pyright`), and a set of hygiene hooks are run by pre-commit. CI's `static-check` job runs all of them and must pass before the test matrix starts, so run them locally before pushing:

```bash
uvx pre-commit run --all-files   # ruff --fix, ruff-format, ty, and hygiene hooks
uv run --with mypy mypy          # config in .mypy.ini
uvx pyright                     # config in pyrightconfig.json
uv run python tools/check_design_docs.py   # ADR / spec front matter (also a pre-commit hook)
```

Configuration lives in `.ruff.toml` (line length 128, import sorting enabled), `.mypy.ini`, `pyrightconfig.json`, and `.pre-commit-config.yaml`. Do not bypass a hook with `# noqa` or a `type: ignore` without a comment explaining why.

### Project Structure

```
src/u2mcp/
├── __init__.py          # Package init, exports version info
├── __main__.py          # Entry point for CLI commands
├── version.py           # Auto-generated version info (setuptools-scm) — never edit or commit
├── mcp.py               # MCP server factory and configuration
├── devmgr.py            # Device management, `use_device`
├── helpers.py           # Renders `u2mcp info` from tool docstrings and schemas
├── typing.py            # Shared Literal aliases used in tool signatures
├── background.py        # Background task management
├── health.py            # ADB availability check
├── core/                # Scrcpy / vision internals
└── tools/               # One module per tool category

tests/
├── conftest.py          # Pytest configuration and fixtures
├── unit/                # Fast unit tests
└── integration/         # Integration tests requiring real devices

docs/                    # Design records and specs — see docs/README.md
skills/                  # Agent skills; uiautomator2-mcp is the companion skill
```

## Adding New Tools

1. Create the tool function in the appropriate `src/u2mcp/tools/*.py` module
2. Decorate with `@mcp.tool("tool_name", tags={"category", "category:subcategory"})`
3. Use the `use_device(serial)` context manager (from `..devmgr`) for device access
4. Run CPU-bound operations in `to_thread.run_sync()`
5. Use the FastMCP context for user feedback: `get_context().info()`
6. Write the docstring in **Google style** so `u2mcp info` can parse it
7. Add tests in `tests/unit/` or `tests/integration/`
8. Update the companion skill ([`skills/uiautomator2-mcp`](skills/uiautomator2-mcp/SKILL.md)), the tool docs in both READMEs, and `CHANGELOG.md`
9. Run tests, linting, and type checking, then open a pull request

```python
from __future__ import annotations

from typing import Any

from anyio import to_thread

from ..devmgr import use_device
from ..mcp import mcp


@mcp.tool("my_tool", tags={"device", "device:info"})
async def my_tool(serial: str, param: str) -> dict[str, Any]:
    """Brief one-line description.

    Longer description if needed (optional).

    Args:
        serial: Android device serial number.
        param: Description of the parameter.

    Returns:
        dict[str, Any]: Description of return value structure.
    """
    async with use_device(serial) as device:
        result = await to_thread.run_sync(lambda: device.some_method(param))
    return {"result": result}
```

### Tool Tags

All tools carry two tags: a bare category and a `category:subcategory` tag, so a bare category tag selects the whole category:

| Category | Subcategories |
|----------|---------------|
| `device` | `manage`, `info`, `capture`, `shell` |
| `action` | `touch`, `gesture`, `key`, `screen` |
| `app` | `manage`, `lifecycle`, `info`, `config` |
| `xpath` | `wait`, `interact`, `query`, `gesture`, `capture` |
| `gesture` | `edge` |
| `input` | `text` |
| `clipboard` | `read`, `write` |
| `screen` | `mirror`, `record`, `capture` |
| `system` | `orientation`, `ui`, `toast` |
| `util` | (bare tag only, for `delay`) |

## Tool Function Design Principles

**Core philosophy: naming, types, and docstrings are for LLM consumption.**

The audience for tool function signatures and documentation is the LLM that calls the tool, not a human developer. Design for LLM understanding.

### 1. Mandatory Type Annotations

All parameters and return values MUST have explicit type annotations.

### 2. Minimize Type Complexity

Keep parameter and return types simple for LLM understanding.

**Avoid:**
- `Optional[T]` - Use separate required parameters or provide defaults
- `Dict[str, Any]` - Use specific dataclasses or named tuples
- `List[T]` - Use fixed-size tuples or separate parameters
- `Union[T1, T2]` - Use separate functions or overload

**Prefer:**
- `str`, `int`, `float`, `bool`
- `tuple[int, int, int, int]` for coordinates
- Literal types like `Literal["left", "right", "up", "down"]`

A closed value domain used by a tool parameter is a `Literal` alias defined in `src/u2mcp/typing.py` (for example `SwipeDirectionType`), never an inline `Literal[...]` in the signature.

### 3. No Redundant Return Type Annotations

For functions with no meaningful return value, do NOT add `-> None` or include a `Returns:` section.

```python
# Good
@mcp.tool("screen_on", tags={"action:screen"})
async def screen_on(serial: str):
    """Turn screen on.

    Args:
        serial: Android device serial number.
    """
    ...


# Bad - redundant None
async def screen_on(serial: str) -> None:
    """Turn screen on.

    Args:
        serial: Android device serial number.

    Returns:
        None: Nothing.
    """
```

### 4. Google-Style Docstrings with Types in Descriptions

Docstrings MUST use Google Python style format. Include types in parameter descriptions.

```python
@mcp.tool("click", tags={"action:touch"})
async def click(serial: str, x: int, y: int) -> bool:
    """Click at specific coordinates.

    Args:
        serial: Android device serial number.
        x: X coordinate in pixels.
        y: Y coordinate in pixels.

    Returns:
        bool: True if click successful, False otherwise.
    """
```

### 5. No Examples in Tool Docstrings

Do NOT include usage examples in tool function docstrings unless absolutely critical for LLM understanding. Examples bloat the documentation and confuse the LLM.

### 6. Closed Value Domains Come From the Annotation

When a parameter's type already carries its value domain (`Literal[...]`, an enum alias like `SwipeDirectionType`, or a `bool`), do NOT also enumerate those values in the prose description. FastMCP projects the annotation into the schema's `enum`, so listing them again duplicates the information in every tool payload and lets the two copies drift apart — a drifted pair hands the LLM contradictory guidance.

```python
# Good — domain lives in one place; prose explains what the values MEAN.
        direction (SwipeDirectionType): Swipe direction.

# Bad — prose restates a domain the schema already carries.
        direction (str): Swipe direction, one of left, right, up, down.
```

Three carve-outs:

- **The prose type slot is free.** FastMCP strips the `(type)` prefix when it lifts a docstring parameter into the schema, so naming the alias there (`(SwipeDirectionType)`, not `(str)`) costs zero schema bytes and keeps the source honest about the domain. It is not what the LLM sees either way: `helpers.py` reads the raw docstring for `u2mcp info` (FastMCP drops the `Args:` section from `tool.description`) and renders value domains from the schema's `enum`, so the annotation remains the single source of truth for both audiences.
- **Return descriptions are not covered.** A `-> str` return has no `enum` counterpart in the schema, so its prose list is the only place the domain appears. Keep it.
- **Explain semantics, don't list values.** Which value to pick is often non-obvious — `xpath_scroll_to` needs "use `up` for forward scrolling", and that survives trimming. Delete value inventories, keep disambiguation.

## Branching Model

- **Feature branches and pull requests are the primary path.** Branch from `main`, open a PR against `main`, and delete the branch once the PR is merged. New features go to `main` like everything else.
- **`develop` exists only for a release window.** When a release is being prepared — `main` is kept stable and takes only release-related fixes — while work for the next release has to continue, that work is based on `develop` and PRs for it target `develop`. Once the release is out, `develop` is merged back into `main` and goes idle.
- **Outside a release window `develop` is not used.** Do not base work on it and do not open PRs against it; it should sit at or behind `main`.
- **There is no standing `develop` → `main` promotion.** `develop` feeds `main` only when a release window closes.
- **One feature, one branch.** Stacked branches (a PR whose base is another feature branch) are avoided: if a feature reworks an earlier one, consolidate them into a single branch rebased on `main` rather than keeping a chain.

## Pull Request Process

1. **Create a new branch** from `main`:
   ```bash
   git checkout -b feature/your-feature-name
   # or
   git checkout -b fix/your-bug-fix
   ```

2. **Make your changes** following the guidelines above

3. **Commit your changes** with clear, descriptive messages:
   ```bash
   git add .
   git commit -m "feat: add new tool for XYZ"
   # Use conventional commits: feat:, fix:, docs:, chore:, etc.
   ```

4. **Push to your fork**:
   ```bash
   git push origin feature/your-feature-name
   ```

5. **Create a Pull Request** on GitHub with:
   - Clear title and description
   - Reference related issues (if any)
   - Screenshots or examples for UI changes (if applicable)
   - Confirmation that all tests pass
   - Confirmation that pre-commit hooks pass

### PR Review Checklist

Before submitting a PR, ensure:
- [ ] All tests pass (`pytest`)
- [ ] Pre-commit hooks pass (`uvx pre-commit run --all-files`)
- [ ] Type checking passes (`mypy`, `pyright`)
- [ ] New features include tests
- [ ] Documentation is updated (if needed), including the companion skill for tool changes
- [ ] Affected ADRs / specs are updated (see [docs/README.md](docs/README.md#keeping-docs-in-sync))
- [ ] Commit messages follow conventional commit format

## Release Process

Releases are managed by the maintainers through GitHub releases:

1. Maintainers create a new git tag following PEP 440 versioning
2. The CI pipeline automatically:
   - Validates the tag format
   - Runs all tests
   - Builds the package
   - Publishes to PyPI

The CI and release pipelines are defined in `.github/workflows/`:

- `ci.yml` runs on pushes and PRs to `main`, but only for changes under `.github/**`, `src/**`, `tests/**`, `pyproject.toml`, and `uv.lock` — documentation-only pushes skip CI by design.
- `release.yml` runs on every tag push, validates the tag, runs the same quality gates as CI (`quality-gates.yml`), then publishes to PyPI and builds the standalone executables.
- Do not rename or move `release.yml`: the PyPI trusted publisher is bound to that filename.

Please don't create tags yourself unless you're a maintainer.

## Coverage Requirements

We aim to maintain good test coverage. Currently:
- CI runs coverage reports on all tests
- Coverage is uploaded to Codecov for tracking

**Goal:** We're working toward increasing coverage, especially in the `tools/` modules. Contributions that improve test coverage are highly appreciated!

## Getting Help

If you need help:
- Check existing [GitHub Issues](https://github.com/tanbro/uiautomator2-mcp-server/issues)
- Read the [README.md](README.md) for usage documentation
- Review existing tests for examples
- Ask questions in a new GitHub Issue with the `question` label

## License

By contributing to this project, you agree that your contributions will be licensed under the [Apache-2.0](LICENSE) license.

## Style Guidelines

### Python Code

- Use Python 3.11+ syntax
- All function signatures must include type hints
- Use `from __future__ import annotations` for deferred evaluation
- Use `typing_extensions` for typing backports needed on Python < 3.13 (it is only declared as a dependency there)
- Follow PEP 8 style guide (enforced by ruff)
- Keep code compatible with Python 3.11–3.15 on Windows, macOS, and Linux (the CI matrix); guard platform-specific calls

### Documentation

- Use docstrings for all public functions, classes, and modules
- Keep docstrings clear and concise
- Update README.md when adding user-facing features

### Localization & Multi-language Policy

- Keep region-specific instructions (for example, Mainland China `pip`/`uv` mirror configuration) inside the corresponding language README (e.g., `README.zh-CN.md`).
- Do **not** duplicate region-only instructions into the English README. Instead, add a short navigation note in the English README pointing to the language specific file when appropriate (e.g., "See `README.zh-CN.md` for Mainland China-specific mirror instructions").
- Ensure translations are accurate and avoid adding region-specific content to all language files unless it is globally applicable.

### Async/Await

- Use `async/await` for all I/O operations
- Use `to_thread.run_sync()` for CPU-bound operations
- Use `use_device()` context manager for device access

### Design Records (ADRs) and Specs

Design knowledge lives under [`docs/`](docs/README.md):

- A decision that is hard to reverse and surprising without context is recorded as an **ADR** (`docs/adr/`). ADRs are immutable once accepted; a changed decision is a new ADR.
- Work spanning several PRs gets a **spec** (`docs/specs/`) — the plan, the delivery order, and a change log. Specs are kept after completion as the record of how the change landed.

Numbering, status values, the YAML front matter fields, and when to write each are defined in [`docs/adr/README.md`](docs/adr/README.md) and [`docs/specs/README.md`](docs/specs/README.md). The table of which document to update for which kind of change is in [`docs/README.md`](docs/README.md#keeping-docs-in-sync).

## Building Standalone Executables

You can bundle the server into a standalone application — no Python installation required on the target machine.

### PyInstaller (Recommended)

Fast build, no C compiler required.

```bash
# 1. Install PyInstaller
uv sync --group pyinstaller

# 2. Build
pyinstaller u2mcp.spec
```

This produces a `dist/u2mcp/` directory containing the executable and all runtime files. Distribute the entire folder as a portable application.

### Nuitka

Compiles Python to C, producing native `.so`/`.pyd`/`.dll` binaries — provides a basic level of source code protection. Requires a C/C++ compiler (MSVC on Windows, GCC/Clang on Linux/macOS).

Build options are pre-configured in `main.py` via [Nuitka project directives](https://nuitka.net/user-documentation/user-manual.html#nuitka-project-options):

```bash
# 1. Install Nuitka
uv sync --group nuitka

# 2. Build
nuitka main.py
```

#### Running the Bundled Server

Regardless of which tool you used:

```bash
# STDIO mode (for local MCP clients)
u2mcp stdio

# HTTP mode (for remote access)
u2mcp http -H 0.0.0.0 -p 8000
```

> **Note:** The output bundles the Python runtime and all Python dependencies, so the target machine does not need Python, pip, or uv installed. However, `adb` must still be available on the system PATH (or set via the `ADBUTILS_ADB_PATH` environment variable).

中文说明：

你可以将服务器打包为独立应用——目标机器无需安装 Python。

### PyInstaller（推荐）

构建速度快，无需 C 编译器。

```bash
# 1. 安装 PyInstaller
uv sync --group pyinstaller

# 2. 构建
pyinstaller u2mcp.spec
```

构建完成后会在 `dist/u2mcp/` 目录生成可执行文件及所有运行时文件。将整个目录作为便携应用分发即可。

### Nuitka

将 Python 编译为 C，生成原生的 `.so`/`.pyd`/`.dll` 二进制文件——提供基本的源码保护。需要 C/C++ 编译器（Windows 上为 MSVC，Linux/macOS 上为 GCC/Clang）。

构建选项已通过 [Nuitka 项目指令](https://nuitka.net/user-documentation/user-manual.html#nuitka-project-options)预配置在 `main.py` 中：

```bash
# 1. 安装 Nuitka
uv sync --group nuitka

# 2. 构建
nuitka main.py
```

### 运行打包后的服务器

无论使用哪种工具：

```bash
# STDIO 模式（本地 MCP 客户端）
u2mcp stdio

# HTTP 模式（远程访问）
u2mcp http -H 0.0.0.0 -p 8000
```

> **注意：** 输出已包含 Python 运行时和所有 Python 依赖，目标机器不需要安装 Python、pip 或 uv。但系统 PATH 中仍需有 `adb`（或通过 `ADBUTILS_ADB_PATH` 环境变量指定路径）。

Thank you for contributing to uiautomator2-mcp-server!
