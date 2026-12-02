# Contributing to uiautomator2-mcp-server

Thank you for your interest in contributing to uiautomator2-mcp-server! This document provides guidelines and instructions for contributing to the project.

## Code of Conduct

This project adheres to a code of conduct that all contributors are expected to follow:
- Be respectful and inclusive
- Provide constructive feedback
- Focus on what is best for the community
- Show empathy towards other community members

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
   uv sync --dev
   ```

3. **Activate the virtual environment:**
   ```bash
   # Linux/macOS
   source .venv/bin/activate

   # Windows (PowerShell)
   .venv\Scripts\activate
   ```

4. **Install pre-commit hooks (highly recommended):**
   ```bash
   pre-commit install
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

### Writing Tests

When adding new features, please include appropriate tests:

1. **Unit Tests:** Mock external dependencies (uiautomator2, adbutils)
   ```python
   from unittest.mock import AsyncMock, MagicMock, patch


   @pytest.mark.unit
   async def test_my_tool(mock_u2_device: MagicMock):
       # Arrange
       mock_u2_device.some_method.return_value = "expected"

       # Act
       result = await my_tool(serial="test-device")

       # Assert
       assert result == "expected"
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

### Code Style

This project uses:
- **Ruff** for linting and formatting
- **mypy** for type checking
- **pre-commit** for automated checks

```bash
# Run linter
ruff check src/

# Auto-fix linting issues
ruff check --fix src/

# Format code
ruff format src/

# Type check
mypy src/
```

Pre-commit hooks will automatically run these checks before each commit if you have them installed.

### Project Structure

```
src/u2mcp/
├── __init__.py          # Package init, exports version info
├── __main__.py          # Entry point for CLI commands
├── _version.py          # Auto-generated version info (SCM)
├── mcp.py               # MCP server factory and configuration
├── background.py        # Background task management
├── health.py            # ADB availability check
└── tools/
    ├── __init__.py      # Tools registry
    ├── device.py        # Device management tools
    ├── action.py        # Touch/gesture tools
    ├── app.py           # App management tools
    ├── clipboard.py     # Clipboard read/write tools
    ├── element.py       # Element/UI interaction tools
    ├── misc.py          # Miscellaneous tools
    └── scrcpy.py        # Screen mirroring (scrcpy integration)

tests/
├── conftest.py          # Pytest configuration and fixtures
├── unit/                # Fast unit tests
└── integration/         # Integration tests requiring real devices
```

## Adding New Tools

To add a new MCP tool:

1. **Choose the appropriate module** in `src/u2mcp/tools/` based on functionality
2. **Create the tool function** with appropriate type hints:
   ```python
   from __future__ import annotations
   from typing import Any

   from u2mcp.mcp import mcp
   from u2mcp.device import use_device
   from anyio import to_thread


   @mcp.tool("my_tool")
   async def my_tool(serial: str, param: str) -> dict[str, Any]:
       """
       Brief description of what the tool does.

       Args:
           serial: Device serial number
           param: Description of parameter

       Returns:
           Dictionary with result information
       """
       async with use_device(serial) as device:
           result = await to_thread.run_sync(lambda: device.some_method(param))
       return {"result": result}
   ```

3. **Add tests** for the new tool in `tests/unit/` or `tests/integration/`
4. **Update documentation** in [README.md](README.md) if needed
5. **Run tests and linting** to ensure everything passes
6. **Commit and create a pull request**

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
- [ ] Code is formatted (`ruff format`)
- [ ] No linting errors (`ruff check`)
- [ ] Type checking passes (`mypy`)
- [ ] New features include tests
- [ ] Documentation is updated (if needed)
- [ ] Commit messages follow conventional commit format

## Release Process

Releases are managed by the maintainers through GitHub releases:

1. Maintainers create a new git tag following PEP 440 versioning
2. The CI pipeline automatically:
   - Validates the tag format
   - Runs all tests
   - Builds the package
   - Publishes to PyPI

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

By contributing to this project, you agree that your contributions will be licensed under the [GPL-3.0-or-later](LICENSE) license.

## Style Guidelines

### Python Code

- Use Python 3.11+ syntax
- All function signatures must include type hints
- Use `from __future__ import annotations` for deferred evaluation
- Use `typing_extensions` for compatibility with Python < 3.12
- Follow PEP 8 style guide (enforced by ruff)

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
