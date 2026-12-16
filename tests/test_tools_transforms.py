"""Tests for servicex_list_transforms, servicex_get_transform_status,
servicex_cancel_transform, and servicex_delete_transform."""

from __future__ import annotations

import asyncio
import datetime
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, MagicMock

import pytest
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from servicex.models import TransformStatus

from servicex_mcp.tools.transforms import _SELECTION_LIST_MAX_CHARS, register

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.types import CallToolResult


def _sync_facade_over_asyncio_run() -> None:
    """Mimic ServiceXClient.cancel_transform/delete_transform's real shape.

    Both are sync methods that internally call asyncio.run(...). Calling
    asyncio.run from within an already-running event loop (as any MCP tool
    coroutine does) raises RuntimeError, so a tool that calls these
    directly instead of via asyncio.to_thread would break against a real
    client. A plain MagicMock can't catch that regression; this side_effect
    reproduces the real failure mode so the happy-path tests actually
    exercise it.
    """

    async def _inner() -> None:
        return None

    asyncio.run(_inner())


@pytest.fixture
def registered_tools() -> dict[str, Callable[..., Awaitable[CallToolResult]]]:
    mcp = MCPServer("test")
    register(mcp)
    return {tool.name: tool.fn for tool in mcp._tool_manager.list_tools()}


def test_all_tool_arguments_have_descriptions() -> None:
    mcp = MCPServer("test")
    register(mcp)
    tools = mcp._tool_manager.list_tools()
    assert tools
    for tool in tools:
        for name, prop in tool.parameters["properties"].items():
            assert prop.get("description"), f"{tool.name}.{name} lacks a description"


@pytest.mark.parametrize(
    "tool_name",
    [
        "servicex_get_transform_status",
        "servicex_cancel_transform",
        "servicex_delete_transform",
    ],
)
def test_transform_id_comes_from_submit_query_not_only_the_list_tool(
    tool_name: str,
) -> None:
    mcp = MCPServer("test")
    register(mcp)
    (tool,) = (t for t in mcp._tool_manager.list_tools() if t.name == tool_name)
    description = tool.parameters["properties"]["transform_id"]["description"]
    assert "servicex_submit_query" in description
    assert "servicex_get_structure" in description
    assert "where available" in description
    assert "as shown by" not in description


def _make_transform_status(**overrides: object) -> TransformStatus:
    """Build a real TransformStatus, filling in required fields with defaults.

    `TransformStatus` uses hyphenated `validation_alias`es (e.g. "tree-name")
    without `populate_by_name`, so aliased fields must be supplied via the
    hyphenated key rather than the Python attribute name.
    """
    fields: dict[str, object] = {
        "request_id": "req-1",
        "did": "rucio://mc20_13TeV:mc20_13TeV.700320",
        "did_id": 1,
        "title": "my query",
        "selection": "(call ResultTTree)",
        "tree-name": "tree",
        "image": "sslhep/servicex_func_adl_uproot_transformer:v1",
        "result-destination": "object-store",
        "result-format": "parquet",
        "generated-code-cm": "cm-name",
        "status": "Complete",
        "app-version": "3.1.0",
        "files": 10,
        "files-completed": 10,
        "files-failed": 0,
        "files-remaining": 0,
        "submit-time": datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC),
        "finish-time": datetime.datetime(2026, 1, 1, 1, tzinfo=datetime.UTC),
        "log-url": "http://log",
    }
    fields.update(overrides)
    return TransformStatus(**fields)


_MINIO_FIELDS = (
    "minio_access_key",
    "minio_secret_key",
    "minio_endpoint",
    "minio_secured",
)
# Sentinel values, so a leak is caught by value as well as by field name.
_MINIO_VALUES: dict[str, object] = {
    "minio-access-key": "SENTINEL-ACCESS-KEY",
    "minio-secret-key": "SENTINEL-SECRET-KEY",
    "minio-endpoint": "sentinel-minio.example.org:9000",
    "minio-secured": True,
}


def _assert_no_minio(result: CallToolResult, text: str) -> None:
    """Assert no MinIO credential field name or value is in either output."""
    assert result.structured_content is not None
    rendered = text + str(result.structured_content)
    for field in _MINIO_FIELDS:
        assert field not in rendered
    for key, value in _MINIO_VALUES.items():
        if isinstance(value, str):
            assert value not in rendered, key


class TestServicexListTransforms:
    def test_schema_bounds_paging_arguments(self) -> None:
        mcp = MCPServer("test")
        register(mcp)
        (tool,) = (
            t
            for t in mcp._tool_manager.list_tools()
            if t.name == "servicex_list_transforms"
        )
        props = tool.parameters["properties"]
        assert props["limit"]["minimum"] == 1
        assert props["limit"]["maximum"] == 200
        assert props["offset"]["minimum"] == 0

    @pytest.mark.parametrize(
        "kwargs",
        [{"limit": 0}, {"limit": 201}, {"offset": -1}],
    )
    async def test_rejects_out_of_range_bounds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_servicex_client: MagicMock,
        kwargs: dict[str, int],
    ) -> None:
        # Wire the client so an unvalidated call would reach it; otherwise the
        # tool errors on the missing lifespan context and the test is vacuous.
        mock_servicex_client.get_transforms_async = AsyncMock(return_value=[])
        monkeypatch.setattr(
            "servicex_mcp.tools.transforms.get_servicex_client",
            lambda _ctx: mock_servicex_client,
        )
        # Go through the SDK's call path: calling `tool.fn` directly would
        # skip the schema validation that enforces these bounds.
        mcp = MCPServer("test")
        register(mcp)
        async with Client(mcp) as client:
            result = await client.call_tool("servicex_list_transforms", kwargs)
        assert result.is_error is True
        mock_servicex_client.get_transforms_async.assert_not_called()

    async def test_returns_table(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transforms_async = AsyncMock(
            return_value=[_make_transform_status(request_id="req-1")]
        )
        fn = registered_tools["servicex_list_transforms"]
        result = await fn(ctx=mock_ctx)
        text = tool_text(result)
        assert "req-1" in text
        assert "Complete" in text
        assert "servicex_get_transform_status" in text
        assert result.structured_content is not None
        assert result.structured_content["transforms"][0]["request_id"] == "req-1"
        assert result.structured_content["truncated"] is False

    async def test_includes_did_and_truncates_selection(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        long_selection = "x" * (_SELECTION_LIST_MAX_CHARS + 500)
        mock_servicex_client.get_transforms_async = AsyncMock(
            return_value=[_make_transform_status(selection=long_selection)]
        )
        fn = registered_tools["servicex_list_transforms"]
        result = await fn(ctx=mock_ctx)
        assert "rucio://mc20_13TeV:mc20_13TeV.700320" in tool_text(result)
        assert result.structured_content is not None
        row = result.structured_content["transforms"][0]
        assert row["did"] == "rucio://mc20_13TeV:mc20_13TeV.700320"
        assert row["did_id"] == 1
        assert row["result_format"] == "parquet"
        assert row["image"] == "sslhep/servicex_func_adl_uproot_transformer:v1"
        assert row["selection"].startswith("x" * _SELECTION_LIST_MAX_CHARS)
        assert len(row["selection"]) < len(long_selection)
        assert long_selection not in tool_text(result)

    async def test_leaves_short_selection_untouched(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
    ) -> None:
        mock_servicex_client.get_transforms_async = AsyncMock(
            return_value=[_make_transform_status()]
        )
        result = await registered_tools["servicex_list_transforms"](ctx=mock_ctx)
        assert result.structured_content is not None
        row = result.structured_content["transforms"][0]
        assert row["selection"] == "(call ResultTTree)"

    async def test_omits_minio_credentials(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transforms_async = AsyncMock(
            return_value=[_make_transform_status(**_MINIO_VALUES)]
        )
        result = await registered_tools["servicex_list_transforms"](ctx=mock_ctx)
        _assert_no_minio(result, tool_text(result))

    async def test_empty_list_returns_message(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transforms_async = AsyncMock(return_value=[])
        fn = registered_tools["servicex_list_transforms"]
        result = await fn(ctx=mock_ctx)
        assert tool_text(result) == "No transforms found."
        assert result.structured_content == {
            "transforms": [],
            "offset": 0,
            "limit": 50,
            "truncated": False,
        }

    async def test_pagination_via_limit_and_offset(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        transforms = [_make_transform_status(request_id=f"req-{i}") for i in range(3)]
        mock_servicex_client.get_transforms_async = AsyncMock(return_value=transforms)
        fn = registered_tools["servicex_list_transforms"]
        result = await fn(limit=2, offset=0, ctx=mock_ctx)
        text = tool_text(result)
        assert "req-0" in text
        assert "req-1" in text
        assert "req-2" not in text
        assert "offset=2" in text
        assert result.structured_content is not None
        assert result.structured_content["truncated"] is True

        result_page_2 = await fn(limit=2, offset=2, ctx=mock_ctx)
        text_page_2 = tool_text(result_page_2)
        assert "req-2" in text_page_2
        assert "req-0" not in text_page_2

    async def test_returns_error_on_exception(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transforms_async = AsyncMock(
            side_effect=ConnectionError("unreachable")
        )
        fn = registered_tools["servicex_list_transforms"]
        result = await fn(ctx=mock_ctx)
        assert tool_text(result).startswith("Error:")
        assert result.is_error is True


class TestTransformOutcomeInList:
    async def test_every_row_and_the_table_carry_the_outcome(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transforms_async = AsyncMock(
            return_value=[
                _make_transform_status(request_id="req-ok"),
                _make_transform_status(
                    request_id="req-bad", **{"files-completed": 0, "files-failed": 1}
                ),
            ]
        )
        result = await registered_tools["servicex_list_transforms"](ctx=mock_ctx)
        assert result.structured_content is not None
        outcomes = {
            row["request_id"]: row["outcome"]
            for row in result.structured_content["transforms"]
        }
        assert outcomes == {"req-ok": "succeeded", "req-bad": "failed"}
        header = tool_text(result).splitlines()[0]
        assert "| outcome |" in header
        assert header.index("status") < header.index("outcome")

    def test_docstring_says_to_read_outcome_not_status(self) -> None:
        mcp = MCPServer("test")
        register(mcp)
        (tool,) = (
            t
            for t in mcp._tool_manager.list_tools()
            if t.name == "servicex_list_transforms"
        )
        assert "outcome" in tool.description


_FAILED = {"files": 1, "files-completed": 0, "files-failed": 1}


class TestServicexGetTransformStatusOutcome:
    @pytest.mark.parametrize(
        ("overrides", "outcome"),
        [
            ({}, "succeeded"),
            (_FAILED, "failed"),
            (
                {"files": 4, "files-completed": 3, "files-failed": 1},
                "partially_failed",
            ),
            ({"status": "Running"}, "in_progress"),
            ({"status": "Canceled"}, "canceled"),
            ({"status": "Fatal"}, "failed"),
        ],
    )
    async def test_outcome_is_in_the_payload_and_the_first_line(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
        overrides: dict[str, object],
        outcome: str,
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(**overrides)
        )
        fn = registered_tools["servicex_get_transform_status"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        assert result.structured_content is not None
        assert result.structured_content["outcome"] == outcome
        assert tool_text(result).startswith(f"**Outcome: {outcome}**")

    async def test_all_files_failed_complete_transform_reads_as_failed(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(**_FAILED)
        )
        fn = registered_tools["servicex_get_transform_status"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        text = tool_text(result)
        assert text.splitlines()[0] == (
            "**Outcome: failed**: 0 of 1 files completed, 1 failed "
            '(ServiceX status "Complete" means the transform finished, '
            "not that it succeeded)."
        )
        assert "servicex_get_dataset" in text
        assert "did_id=1" in text
        assert "servicex_get_structure" in text
        assert "num_files=1" in text
        assert "needs a human with a browser login" in text
        assert "rather than trying to open it" in text
        assert "servicex_cancel_transform" not in text

    async def test_partial_failure_gets_the_failure_steps(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(
                **{"files": 4, "files-completed": 3, "files-failed": 1}
            )
        )
        fn = registered_tools["servicex_get_transform_status"]
        text = tool_text(await fn(transform_id="req-1", ctx=mock_ctx))
        assert text.startswith("**Outcome: partially_failed**: 3 of 4 files")
        assert "1 failed" in text
        assert "servicex_get_dataset" in text
        assert "needs a human with a browser login" in text

    async def test_in_progress_hints_poll_and_cancel(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(
                status="Running", **{"files-completed": 2}
            )
        )
        fn = registered_tools["servicex_get_transform_status"]
        text = tool_text(await fn(transform_id="req-1", ctx=mock_ctx))
        assert text.startswith("**Outcome: in_progress**: 2 of 10 files completed")
        assert "servicex_get_transform_status" in text.split("**Next steps:**")[1]
        assert "servicex_cancel_transform" in text
        assert "browser login" not in text

    async def test_succeeded_has_no_failure_steps(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status()
        )
        fn = registered_tools["servicex_get_transform_status"]
        text = tool_text(await fn(transform_id="req-1", ctx=mock_ctx))
        assert text.startswith("**Outcome: succeeded**: all 10 files completed")
        assert "browser login" not in text
        assert "servicex_cancel_transform" not in text
        assert "servicex_delete_transform" in text

    async def test_canceled_says_so(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(status="Canceled")
        )
        fn = registered_tools["servicex_get_transform_status"]
        text = tool_text(await fn(transform_id="req-1", ctx=mock_ctx))
        assert text.startswith("**Outcome: canceled**")
        assert "servicex_submit_query" in text

    async def test_unknown_status_is_reported_raw(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        # A status the installed servicex does not define cannot be built as a
        # real TransformStatus, so patch one onto a real instance.
        transform = _make_transform_status()
        object.__setattr__(transform, "status", MagicMock(value="Quarantined"))
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=transform
        )
        fn = registered_tools["servicex_get_transform_status"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        text = tool_text(result)
        assert text.startswith("**Outcome: unknown**")
        assert "Quarantined" in text.splitlines()[0]
        assert "Report" in text
        assert result.structured_content is not None
        assert result.structured_content["outcome"] == "unknown"

    @pytest.mark.parametrize("tool_name", ["servicex_get_transform_status"])
    def test_docstring_says_to_read_outcome_not_status(self, tool_name: str) -> None:
        mcp = MCPServer("test")
        register(mcp)
        (tool,) = (t for t in mcp._tool_manager.list_tools() if t.name == tool_name)
        assert "outcome" in tool.description
        assert "not `status`" in tool.description


class TestServicexGetTransformStatus:
    async def test_returns_detail(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(
                request_id="req-42", **{"files-completed": 5}
            )
        )
        fn = registered_tools["servicex_get_transform_status"]
        result = await fn(transform_id="req-42", ctx=mock_ctx)
        text = tool_text(result)
        assert "req-42" in text
        assert "Complete" in text
        assert "servicex_delete_transform" in text
        assert result.structured_content is not None
        assert result.structured_content["request_id"] == "req-42"
        assert result.structured_content["log_url"] == "http://log"

    async def test_returns_did_and_full_selection(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        long_selection = "x" * (_SELECTION_LIST_MAX_CHARS + 500)
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(selection=long_selection)
        )
        fn = registered_tools["servicex_get_transform_status"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        assert "rucio://mc20_13TeV:mc20_13TeV.700320" in tool_text(result)
        assert result.structured_content is not None
        assert result.structured_content["did"] == (
            "rucio://mc20_13TeV:mc20_13TeV.700320"
        )
        assert result.structured_content["did_id"] == 1
        assert result.structured_content["result_format"] == "parquet"
        assert result.structured_content["selection"] == long_selection

    async def test_omits_minio_credentials(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_make_transform_status(**_MINIO_VALUES)
        )
        fn = registered_tools["servicex_get_transform_status"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        _assert_no_minio(result, tool_text(result))

    @pytest.mark.parametrize(
        "tool_name",
        ["servicex_list_transforms", "servicex_get_transform_status"],
    )
    def test_docstrings_point_did_id_at_get_dataset(self, tool_name: str) -> None:
        mcp = MCPServer("test")
        register(mcp)
        (tool,) = (t for t in mcp._tool_manager.list_tools() if t.name == tool_name)
        assert "did_id" in tool.description
        assert "servicex_get_dataset" in tool.description

    async def test_returns_error_when_not_found(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            side_effect=ValueError("Transform req-missing not found")
        )
        fn = registered_tools["servicex_get_transform_status"]
        result = await fn(transform_id="req-missing", ctx=mock_ctx)
        assert tool_text(result).startswith("Error:")
        assert result.is_error is True


class TestServicexCancelTransform:
    async def test_cancels_transform(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.cancel_transform = MagicMock(
            side_effect=lambda _transform_id: _sync_facade_over_asyncio_run()
        )
        fn = registered_tools["servicex_cancel_transform"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        text = tool_text(result)
        assert "req-1" in text
        assert "cancelled" in text.lower()
        assert result.structured_content == {"transform_id": "req-1"}
        mock_servicex_client.cancel_transform.assert_called_once_with("req-1")

    async def test_read_only_mode_blocks_cancel(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx_readonly: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        fn = registered_tools["servicex_cancel_transform"]
        result = await fn(transform_id="req-1", ctx=mock_ctx_readonly)
        assert tool_text(result) == (
            "Error: server is running in read-only mode (--read-only flag). "
            "This operation modifies ServiceX state and is not permitted."
        )
        assert result.is_error is True
        mock_servicex_client.cancel_transform.assert_not_called()

    async def test_returns_error_on_exception(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.cancel_transform = MagicMock(
            side_effect=ValueError("Transform req-1 not found")
        )
        fn = registered_tools["servicex_cancel_transform"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        assert tool_text(result).startswith("Error:")
        assert result.is_error is True


class TestServicexDeleteTransform:
    async def test_deletes_transform(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.delete_transform = MagicMock(
            side_effect=lambda _transform_id: _sync_facade_over_asyncio_run()
        )
        fn = registered_tools["servicex_delete_transform"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        text = tool_text(result)
        assert "req-1" in text
        assert "deleted" in text.lower()
        assert result.structured_content == {"transform_id": "req-1"}
        mock_servicex_client.delete_transform.assert_called_once_with("req-1")

    async def test_read_only_mode_blocks_delete(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx_readonly: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        fn = registered_tools["servicex_delete_transform"]
        result = await fn(transform_id="req-1", ctx=mock_ctx_readonly)
        assert tool_text(result) == (
            "Error: server is running in read-only mode (--read-only flag). "
            "This operation modifies ServiceX state and is not permitted."
        )
        assert result.is_error is True
        mock_servicex_client.delete_transform.assert_not_called()

    async def test_returns_error_on_exception(
        self,
        registered_tools: dict[str, Callable[..., Awaitable[CallToolResult]]],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.delete_transform = MagicMock(
            side_effect=ValueError("Transform req-1 not found")
        )
        fn = registered_tools["servicex_delete_transform"]
        result = await fn(transform_id="req-1", ctx=mock_ctx)
        assert tool_text(result).startswith("Error:")
        assert result.is_error is True
