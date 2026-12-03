# uiautomator2-mcp-server

An MCP (Model Context Protocol) server that exposes Android device automation (via uiautomator2) as MCP tools, built on **fastmcp**.

## Development Setup

**This project is managed entirely with uv.** Never use `pip` directly:

- Install/sync dependencies: `uv sync --dev` (respects `uv.lock`; commit lock changes)
- Run Python/tools inside the environment: `uv run ...` (e.g. `uv run pytest`)
- Add/remove dependencies: `uv add` / `uv remove` — do not hand-edit `pyproject.toml` dependencies

## Testing

```bash
pytest                # all tests
pytest -m unit        # fast, no device required
pytest -m integration # requires Android device
pytest --cov=src/u2mcp --cov-report=html
```

Markers: `unit`, `integration`, `slow`, `device` (requires actual Android device).

### Testing Rules (Mandatory)

- **Use pytest exclusively. Never import stdlib `unittest` anywhere in the project — this includes `unittest.mock`** (`MagicMock`, `patch`, `TestCase`, etc.).
- Patch with pytest's built-in `monkeypatch` fixture (`monkeypatch.setattr`) for simple attribute/module patching.
- For mock objects and `patch`-style auto-restore patching, use the `pytest-mock` plugin's `mocker` fixture (`mocker.MagicMock()`, `mocker.patch(...)`).
- Assert with plain `assert` statements; never use `unittest`'s `assertEqual`-style methods.

## Code Style

- Python >= 3.11
- Type hints required for all function signatures
- Use `from __future__ import annotations` for deferred evaluation
- Use `typing_extensions` for Python < 3.12 compatibility
- Use `Annotated[type, Parameter(...)]` for CLI parameters with custom names
- `ruff` for linting
- Static type checking (currently `ty`; keep type coverage across the codebase)

## Tool Function Design Principles

**Core Philosophy: Naming, types, and docstrings are for LLM consumption.**

The audience for tool function signatures and documentation is the LLM, not human developers. Design for LLM understanding.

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

## Adding New Tools

1. Create tool function in appropriate `src/u2mcp/tools/*.py` module
2. Decorate with `@mcp.tool("tool_name", tags={"category", "category:subcategory"})`
3. Use `use_device(serial)` context manager for device access
4. Run CPU-bound operations in `to_thread.run_sync()`
5. Use FastMCP context for user feedback: `get_context().info()`
6. Write docstrings in **Google style format** for proper parsing by `info` command:

```python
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

## Environment Variables

- `ADBUTILS_ADB_PATH` - Custom path to ADB executable
- `SCRCPY` - Custom path to scrcpy executable for screen mirroring

## AI-Driven UI Tests

`skills/android-ui-test/` is both an AI-driven UI test suite for this project and a reference example for building MCP skills. See its `SKILL.md` for details.

## Troubleshooting (common pitfalls)

- Device shows "unauthorized": re-authorize USB debugging (`adb devices` to verify).
- Device operations fail: run the `init` tool first to set up uiautomator2 on the device.
- Stale device state: `adb kill-server && adb start-server`.
- ADB/scrcpy not found: `adbutils` wheels bundle `adb` on common platforms (macOS, Linux x86_64, Windows), so a separate install is usually unnecessary; otherwise install Android Platform Tools, or point to a custom path via `ADBUTILS_ADB_PATH`/`SCRCPY`. ADB check at startup can be bypassed with `u2mcp stdio --no-check-adb`.
