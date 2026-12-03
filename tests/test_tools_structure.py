"""Tests for servicex_get_structure."""

from __future__ import annotations

import asyncio
import json
from typing import TYPE_CHECKING, Any, get_args
from unittest.mock import AsyncMock, MagicMock, call

import pytest
from mcp.client import Client
from mcp.server.mcpserver import MCPServer
from servicex.dataset_identifier import FileListDataset, RucioDatasetIdentifier
from servicex.models import ResultFormat, Status
from servicex.python_dataset import PythonFunction

from servicex_mcp.tools import structure
from servicex_mcp.tools.structure import (
    _clean_type,
    _flatten_structure,
    _trees,
    register,
)
from servicex_mcp.tools.submit import DatasetKind

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from mcp.types import CallToolResult

    ToolFn = Callable[..., Awaitable[CallToolResult]]

_STRUCTURE: dict[str, dict[str, str]] = {
    "FileMetaData": {"dataType": "StreamDAOD_PHYS"},
    "CollectionTree": {
        "EventInfoAuxDyn.runNumber": "AsDtype('>u4')",
        "AnalysisElectronsAuxDyn.pt": "AsJagged(AsDtype('>f4'), header_bytes=10)",
        "AnalysisMuonsAuxDyn.pt": "AsJagged(AsDtype('>f4'), header_bytes=10)",
    },
    "MetaData": {"FileMetaDataAuxDyn.dataType": "AsStrings()"},
}


def _status(value: Status, **kwargs: Any) -> MagicMock:
    status = MagicMock()
    status.request_id = kwargs.get("request_id", "req-123")
    status.status = value
    status.files = kwargs.get("files", 1)
    status.files_completed = kwargs.get("files_completed", 0)
    status.files_failed = kwargs.get("files_failed", 0)
    status.log_url = kwargs.get("log_url")
    status.did = kwargs.get("did", "rucio://ns:name")
    return status


@pytest.fixture
def registered_tools() -> dict[str, ToolFn]:
    mcp = MCPServer("test")
    register(mcp)
    return {tool.name: tool.fn for tool in mcp._tool_manager.list_tools()}


@pytest.fixture(autouse=True)
def no_poll_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(structure, "_POLL_INTERVAL_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def async_progress(mock_ctx: MagicMock, mock_ctx_readonly: MagicMock) -> None:
    """Make ``ctx.report_progress`` awaitable on the shared MagicMock contexts."""
    mock_ctx.report_progress = AsyncMock()
    mock_ctx_readonly.report_progress = AsyncMock()


@pytest.fixture
def fetch_structure(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """Replace the MinIO download + ROOT read with a canned structure JSON."""
    fetch = AsyncMock(return_value=json.dumps(_STRUCTURE))
    monkeypatch.setattr(structure, "_fetch_structure_json", fetch)
    return fetch


@pytest.fixture
def submitted_query(mock_servicex_client: MagicMock) -> MagicMock:
    query = MagicMock()
    query.servicex.submit_transform = AsyncMock(return_value="req-123")
    mock_servicex_client.generic_query.return_value = query
    return query


class TestServicexGetStructureSchema:
    def _properties(self) -> dict[str, Any]:
        mcp = MCPServer("test")
        register(mcp)
        (tool,) = mcp._tool_manager.list_tools()
        properties: dict[str, Any] = tool.parameters["properties"]
        return properties

    def test_every_argument_has_a_description(self) -> None:
        for name, prop in self._properties().items():
            assert prop.get("description"), name

    @pytest.mark.parametrize("name", ["timeout_seconds", "limit"])
    def test_bounded_arguments_have_min_and_max_in_the_schema(self, name: str) -> None:
        prop = self._properties()[name]
        assert "minimum" in prop
        assert "maximum" in prop

    def test_offset_has_a_minimum_in_the_schema(self) -> None:
        assert self._properties()["offset"]["minimum"] == 0

    def test_default_limit_keeps_a_page_small(self) -> None:
        # Each row appears twice in a response (structured content and the
        # text table); 200 rows of a real DAOD_PHYSLITE file came to ~55 KB.
        assert self._properties()["limit"]["default"] == 100

    @pytest.mark.parametrize("name", ["timeout_seconds", "limit"])
    def test_bounded_arguments_state_their_range_in_the_description(
        self, name: str
    ) -> None:
        # Not every client shows minimum/maximum to the model; the description
        # always reaches it, so the range must be there too and match.
        prop = self._properties()[name]
        assert f"{prop['minimum']} to {prop['maximum']}" in prop["description"]

    def test_dataset_kind_description_names_every_kind(self) -> None:
        prop = self._properties()["dataset_kind"]
        for kind in get_args(DatasetKind):
            assert kind in prop["description"], kind


# What run_query produced for real on an ATLAS DAOD_PHYSLITE file (uproot
# 5.7.8), with the storage path shortened.
_UNKNOWN_INTERPRETATION = (
    "none of the rules matched\n"
    "in file root://cache:1094//root://site:1094//rucio/DAOD_PHYSLITE.pool.root.1\n"
    "in object /MetaData;1:FileMetaDataAux./FileMetaDataAux.xAOD::AuxInfoBase"
)
_AS_GROUP = (
    "AsGroup(<TBranchElement 'FileMetaDataAux.' (5 subbranches) at "
    "0x7f1b6da7b770>, {'FileMetaDataAux.productionRelease': "
    "AsStrings(header_bytes=6)})"
)


class TestCleanType:
    def test_uninterpretable_branch_hides_the_error_and_file_path(self) -> None:
        assert _clean_type(_UNKNOWN_INTERPRETATION) == "uninterpretable"

    def test_as_group_drops_the_object_repr_and_subbranch_types(self) -> None:
        # The subbranches are listed as their own rows already.
        assert _clean_type(_AS_GROUP) == "AsGroup"

    @pytest.mark.parametrize(
        "dtype",
        [
            "AsDtype('>u4')",
            "AsJagged(AsDtype('>f4'), header_bytes=10)",
            "AsStrings()",
        ],
    )
    def test_ordinary_types_are_unchanged(self, dtype: str) -> None:
        assert _clean_type(dtype) == dtype


class TestTrees:
    def test_file_metadata_is_not_a_tree(self) -> None:
        assert "FileMetaData" not in _trees(_STRUCTURE)

    def test_largest_tree_first_then_by_name(self) -> None:
        trees = _trees(
            {
                "MetaData": {"a": "AsStrings()"},
                "POOLContainer": {"b": "AsStrings()"},
                "CollectionTree": {"c": "AsStrings()", "d": "AsStrings()"},
            }
        )
        assert list(trees) == ["CollectionTree", "MetaData", "POOLContainer"]

    def test_cycles_merge_into_one_tree_keeping_the_highest(self) -> None:
        # run_query strips ";1" but leaves higher cycles; the highest cycle is
        # ROOT's current copy of the tree, the lower ones stale backups.
        trees = _trees(
            {
                "##Params;2": {"old": "AsStrings()"},
                "##Params;3": {"new": "AsStrings()"},
                "CollectionTree": {"c": "AsStrings()"},
            }
        )
        assert trees["##Params"] == {"new": "AsStrings()"}
        assert set(trees) == {"##Params", "CollectionTree"}

    def test_types_are_cleaned(self) -> None:
        trees = _trees({"MetaData": {"x": _UNKNOWN_INTERPRETATION, "y": _AS_GROUP}})
        assert trees["MetaData"] == {"x": "uninterpretable", "y": "AsGroup"}


class TestFlattenStructure:
    def test_one_row_per_branch_in_tree_order(self) -> None:
        rows = _flatten_structure(_trees(_STRUCTURE), filter_branch="")
        assert [r["tree"] for r in rows] == ["CollectionTree"] * 3 + ["MetaData"]

    def test_filter_branch_is_a_substring_match(self) -> None:
        rows = _flatten_structure(_trees(_STRUCTURE), filter_branch="pt")
        assert [r["branch"] for r in rows] == [
            "AnalysisElectronsAuxDyn.pt",
            "AnalysisMuonsAuxDyn.pt",
        ]

    def test_tree_restricts_rows_to_that_tree(self) -> None:
        rows = _flatten_structure(_trees(_STRUCTURE), filter_branch="", tree="MetaData")
        assert [r["branch"] for r in rows] == ["FileMetaDataAuxDyn.dataType"]


class TestFetchStructureJson:
    @pytest.fixture
    def adapter(self, monkeypatch: pytest.MonkeyPatch) -> MagicMock:
        """Stand in for whichever download adapter servicex picks."""
        adapter = MagicMock()
        result_file = MagicMock()
        result_file.filename = "out.root"
        result_file.size = 4096
        adapter.list_bucket = AsyncMock(return_value=[result_file])
        adapter.download_file = AsyncMock(side_effect=lambda _name, d, **_: f"{d}/x")
        monkeypatch.setattr(
            structure, "get_download_adapter", AsyncMock(return_value=adapter)
        )
        return adapter

    async def test_downloads_first_result_file_and_reads_it(
        self, monkeypatch: pytest.MonkeyPatch, adapter: MagicMock
    ) -> None:
        opened: list[Any] = []

        def _open(sample: str, paths: list[str]) -> str:
            opened.append((sample, paths))
            return "{}"

        monkeypatch.setattr(structure, "open_delivered_file", _open)
        status = _status(Status.complete)
        servicex = MagicMock()

        out = await structure._fetch_structure_json(status, servicex)
        assert out == "{}"
        # servicex picks HTTP or MinIO download from the server's capabilities
        structure.get_download_adapter.assert_awaited_once_with(status, servicex)  # type: ignore[attr-defined]
        download_call = adapter.download_file.await_args
        assert download_call is not None
        assert download_call.args[0] == "out.root"
        # Without expected_size, servicex sizes the file with a HEAD on the
        # presigned URL; a GET-only signature answers 403, whose error-body
        # Content-Length never matches the real file, so every download fails.
        assert download_call.kwargs["expected_size"] == 4096
        assert opened[0][0] == "req-123"

    async def test_no_output_files_raises(self, adapter: MagicMock) -> None:
        adapter.list_bucket = AsyncMock(return_value=[])
        with pytest.raises(RuntimeError, match="no output files"):
            await structure._fetch_structure_json(_status(Status.complete), MagicMock())

    async def test_unreadable_output_raises(
        self,
        monkeypatch: pytest.MonkeyPatch,
        adapter: MagicMock,  # noqa: ARG002
    ) -> None:
        # open_delivered_file logs and returns None rather than raising
        monkeypatch.setattr(structure, "open_delivered_file", lambda *_: None)
        with pytest.raises(RuntimeError, match="could not read"):
            await structure._fetch_structure_json(_status(Status.complete), MagicMock())


class TestServicexGetStructure:
    async def test_submits_one_file_python_transform_and_returns_structure(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        submitted_query: MagicMock,
        fetch_structure: AsyncMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            side_effect=[_status(Status.running), _status(Status.complete)]
        )
        result = await registered_tools["servicex_get_structure"](
            dataset="mc20_13TeV:mc20_13TeV.700320.deriv.DAOD_PHYS", ctx=mock_ctx
        )

        assert result.is_error is not True
        kwargs = mock_servicex_client.generic_query.call_args.kwargs
        dsid = kwargs["dataset_identifier"]
        assert isinstance(dsid, RucioDatasetIdentifier)
        assert dsid.num_files == 1
        assert isinstance(kwargs["query"], PythonFunction)
        assert kwargs["result_format"] == ResultFormat.root_ttree
        submitted_query.servicex.submit_transform.assert_awaited_once()
        fetch_structure.assert_awaited_once()
        fetch_call = fetch_structure.await_args
        assert fetch_call is not None
        assert fetch_call.args[1] is mock_servicex_client.servicex

        text = tool_text(result)
        assert "CollectionTree" in text
        assert "AnalysisElectronsAuxDyn.pt" in text
        assert "StreamDAOD_PHYS" in text
        payload = result.structured_content
        assert payload is not None
        assert payload["request_id"] == "req-123"
        assert payload["status"] == "Complete"
        assert payload["complete"] is True
        assert payload["file_metadata"] == {"dataType": "StreamDAOD_PHYS"}
        assert payload["trees"] == [
            {"name": "CollectionTree", "branches": 3},
            {"name": "MetaData", "branches": 1},
        ]
        assert payload["total"] == 4
        assert len(payload["branches"]) == 4
        assert payload["truncated"] is False

    async def test_file_list_is_trimmed_to_one_file(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        submitted_query: MagicMock,  # noqa: ARG002
        fetch_structure: AsyncMock,  # noqa: ARG002
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.complete)
        )
        await registered_tools["servicex_get_structure"](
            dataset="root://a.root, root://b.root",
            dataset_kind="file_list",
            ctx=mock_ctx,
        )
        dsid = mock_servicex_client.generic_query.call_args.kwargs["dataset_identifier"]
        assert isinstance(dsid, FileListDataset)
        assert dsid.files == ["root://a.root"]

    async def test_timeout_returns_request_id_to_resume(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        submitted_query: MagicMock,  # noqa: ARG002
        fetch_structure: AsyncMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.running)
        )
        result = await registered_tools["servicex_get_structure"](
            dataset="ns:name", timeout_seconds=0, ctx=mock_ctx
        )
        assert result.is_error is not True
        fetch_structure.assert_not_awaited()
        text = tool_text(result)
        assert "request_id='req-123'" in text
        payload = result.structured_content
        assert payload is not None
        assert payload["complete"] is False
        assert payload["status"] == "Running"
        assert payload["branches"] == []

    async def test_resume_with_request_id_does_not_resubmit(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx_readonly: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,
    ) -> None:
        # Resuming only reads a transform's status and output, so it is
        # allowed in read-only mode.
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.complete, request_id="req-9")
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-9", ctx=mock_ctx_readonly
        )
        assert result.is_error is not True
        mock_servicex_client.generic_query.assert_not_called()
        mock_servicex_client.get_transform_status_async.assert_awaited_with("req-9")
        fetch_structure.assert_awaited_once()

    async def test_paginates_branches(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,  # noqa: ARG002
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.complete)
        )
        fn = registered_tools["servicex_get_structure"]
        first = await fn(request_id="req-123", limit=2, ctx=mock_ctx)
        assert first.structured_content is not None
        assert first.structured_content["truncated"] is True
        assert len(first.structured_content["branches"]) == 2
        assert first.structured_content["total"] == 4
        assert "offset=2" in tool_text(first)
        assert "2 of 4" in tool_text(first)

        second = await fn(request_id="req-123", limit=2, offset=2, ctx=mock_ctx)
        assert second.structured_content is not None
        assert second.structured_content["truncated"] is False
        assert len(second.structured_content["branches"]) == 2

    async def test_tree_restricts_branches_and_total(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,  # noqa: ARG002
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.complete)
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-123", tree="MetaData", ctx=mock_ctx
        )
        payload = result.structured_content
        assert payload is not None
        assert [b["tree"] for b in payload["branches"]] == ["MetaData"]
        assert payload["total"] == 1
        # The tree list still shows every tree, so the caller can switch.
        assert [t["name"] for t in payload["trees"]] == ["CollectionTree", "MetaData"]

    async def test_unknown_tree_is_an_error_naming_the_trees(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,  # noqa: ARG002
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.complete)
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-123", tree="Nope", ctx=mock_ctx
        )
        assert result.is_error is True
        text = tool_text(result)
        assert "CollectionTree" in text
        assert "MetaData" in text
        assert "request_id='req-123'" in text

    async def test_filter_branch_applies(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,  # noqa: ARG002
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.complete)
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-123", filter_branch="Muons", ctx=mock_ctx
        )
        assert result.structured_content is not None
        assert [b["branch"] for b in result.structured_content["branches"]] == [
            "AnalysisMuonsAuxDyn.pt"
        ]

    @pytest.mark.parametrize(
        "value", [Status.fatal, Status.canceled, Status.bad_dataset]
    )
    async def test_failed_transform_is_an_error(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,
        tool_text: Callable[[CallToolResult], str],
        value: Status,
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(value, log_url="https://logs/req-123")
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-123", ctx=mock_ctx
        )
        assert result.is_error is True
        fetch_structure.assert_not_awaited()
        text = tool_text(result)
        assert value.value in text
        assert "https://logs/req-123" in text
        assert "req-123" in text
        assert "needs a human with a browser login" in text
        assert "check the transform log" not in text.lower()

    @pytest.mark.parametrize(
        ("files_completed", "files_failed"), [(0, 1), (1, 1), (None, 1)]
    )
    async def test_complete_with_failed_files_is_an_error_not_read_as_output(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,
        tool_text: Callable[[CallToolResult], str],
        files_completed: int | None,
        files_failed: int,
    ) -> None:
        # ServiceX reports "Complete" for a transform whose every file failed.
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(
                Status.complete,
                files_completed=files_completed,
                files_failed=files_failed,
                log_url="https://logs/req-123",
            )
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-123", ctx=mock_ctx
        )
        assert result.is_error is True
        fetch_structure.assert_not_awaited()
        text = tool_text(result)
        assert "req-123" in text
        assert "https://logs/req-123" in text
        assert "needs a human with a browser login" in text
        assert "check the transform log" not in text.lower()

    async def test_unrecognised_status_reports_still_waiting_not_a_read(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(MagicMock(value="Quarantined"))
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-123", timeout_seconds=0, ctx=mock_ctx
        )
        fetch_structure.assert_not_awaited()
        assert result.structured_content is not None
        assert result.structured_content["complete"] is False
        assert result.structured_content["status"] == "Quarantined"

    async def test_bad_dataset_names_the_dataset_lookup_not_the_codegen(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        # ServiceX's Rucio DID finder rejects a container with any file
        # lacking a replica (an open container), even when 1 file is asked for.
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(
                Status.bad_dataset, files=0, did="rucio://mc20_13TeV:open.container"
            )
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-123", ctx=mock_ctx
        )
        text = tool_text(result)
        assert "rucio://mc20_13TeV:open.container" in text
        assert "codegen" not in text
        assert "complete dataset" in text
        assert "child dataset" in text
        assert "needs a human with a browser login" in text
        assert "check the transform log" not in text.lower()

    async def test_read_only_mode_blocks_new_submission(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx_readonly: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        result = await registered_tools["servicex_get_structure"](
            dataset="ns:name", ctx=mock_ctx_readonly
        )
        assert result.is_error is True
        assert "read-only" in tool_text(result).lower()
        mock_servicex_client.generic_query.assert_not_called()

    @pytest.mark.parametrize(
        "kwargs",
        [
            {},
            {"dataset": "ns:name", "request_id": "req-1"},
        ],
    )
    async def test_requires_exactly_one_of_dataset_or_request_id(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        tool_text: Callable[[CallToolResult], str],
        kwargs: dict[str, str],
    ) -> None:
        result = await registered_tools["servicex_get_structure"](
            **kwargs, ctx=mock_ctx
        )
        assert result.is_error is True
        assert "exactly one" in tool_text(result)

    @pytest.mark.parametrize(
        "kwargs",
        [
            {"timeout_seconds": -1},
            {"timeout_seconds": 10_000},
            {"limit": 0},
            {"limit": 10_000},
            {"offset": -1},
        ],
    )
    async def test_rejects_out_of_range_bounds(
        self,
        monkeypatch: pytest.MonkeyPatch,
        mock_servicex_client: MagicMock,
        kwargs: dict[str, int],
    ) -> None:
        # Go through the SDK's call path: calling `tool.fn` directly would
        # skip the schema validation that enforces these bounds.
        # Client(mcp) runs no lifespan, so without this patch the tool would
        # error on the missing client_factory for any input and the test
        # could not tell a bounds rejection from that.
        monkeypatch.setattr(
            structure, "get_servicex_client", lambda _ctx: mock_servicex_client
        )
        # Fatal ends the call on its first poll if validation ever lets
        # it through, instead of polling for up to timeout_seconds.
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.fatal)
        )
        mcp = MCPServer("test")
        register(mcp)
        async with Client(mcp) as client:
            result = await client.call_tool(
                "servicex_get_structure", {"request_id": "req-1", **kwargs}
            )
        assert result.is_error is True
        mock_servicex_client.get_transform_status_async.assert_not_called()

    async def test_submit_failure_is_classified(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        query = MagicMock()
        query.servicex.submit_transform = AsyncMock(
            side_effect=ValueError("Invalid transform request: no python codegen")
        )
        mock_servicex_client.generic_query.return_value = query
        result = await registered_tools["servicex_get_structure"](
            dataset="ns:name", ctx=mock_ctx
        )
        assert result.is_error is True
        assert "Recovery" in tool_text(result)

    async def test_poll_failure_after_submit_keeps_the_request_id(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        submitted_query: MagicMock,  # noqa: ARG002
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            side_effect=ConnectionError("connection reset")
        )
        result = await registered_tools["servicex_get_structure"](
            dataset="ns:name", ctx=mock_ctx
        )
        assert result.is_error is True
        text = tool_text(result)
        assert "connection reset" in text
        # The transform is already running: the caller needs its id to resume.
        assert "request_id='req-123'" in text

    async def test_download_failure_keeps_the_request_id(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        submitted_query: MagicMock,  # noqa: ARG002
        monkeypatch: pytest.MonkeyPatch,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            return_value=_status(Status.complete)
        )
        monkeypatch.setattr(
            structure,
            "_fetch_structure_json",
            AsyncMock(side_effect=RuntimeError("Download of out.root failed")),
        )
        result = await registered_tools["servicex_get_structure"](
            dataset="ns:name", ctx=mock_ctx
        )
        assert result.is_error is True
        text = tool_text(result)
        assert "Download of out.root failed" in text
        assert "request_id='req-123'" in text

    async def test_resume_failure_keeps_the_request_id(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        tool_text: Callable[[CallToolResult], str],
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            side_effect=ConnectionError("connection reset")
        )
        result = await registered_tools["servicex_get_structure"](
            request_id="req-9", ctx=mock_ctx
        )
        assert result.is_error is True
        assert "request_id='req-9'" in tool_text(result)


class TestProgressReporting:
    async def test_reports_progress_once_per_poll(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,  # noqa: ARG002
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            side_effect=[
                _status(Status.running, files=4, files_completed=1),
                _status(Status.running, files=4, files_completed=3),
                _status(Status.complete, files=4, files_completed=4),
            ]
        )
        await registered_tools["servicex_get_structure"](
            request_id="req-123", ctx=mock_ctx
        )
        assert mock_ctx.report_progress.await_args_list == [
            call(progress=1, total=4, message="Running"),
            call(progress=3, total=4, message="Running"),
            call(progress=4, total=4, message="Complete"),
        ]

    async def test_total_is_none_before_file_count_is_known(
        self,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,  # noqa: ARG002
    ) -> None:
        mock_servicex_client.get_transform_status_async = AsyncMock(
            side_effect=[
                _status(Status.running, files=0, files_completed=0),
                _status(Status.complete, files=1, files_completed=1),
            ]
        )
        await registered_tools["servicex_get_structure"](
            request_id="req-123", ctx=mock_ctx
        )
        assert mock_ctx.report_progress.await_args_list[0] == call(
            progress=0, total=None, message="Running"
        )

    async def test_cancellation_while_sleeping_stops_promptly(
        self,
        monkeypatch: pytest.MonkeyPatch,
        registered_tools: dict[str, ToolFn],
        mock_ctx: MagicMock,
        mock_servicex_client: MagicMock,
        fetch_structure: AsyncMock,
    ) -> None:
        monkeypatch.setattr(structure, "_POLL_INTERVAL_SECONDS", 10.0)
        polled = asyncio.Event()

        async def _poll(_request_id: str) -> MagicMock:
            polled.set()
            return _status(Status.running)

        mock_servicex_client.get_transform_status_async = AsyncMock(side_effect=_poll)
        task = asyncio.ensure_future(
            registered_tools["servicex_get_structure"](
                request_id="req-123", ctx=mock_ctx
            )
        )
        await polled.wait()
        await asyncio.sleep(0)  # let the task reach its between-poll sleep
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=1)
        mock_servicex_client.get_transform_status_async.assert_awaited_once()
        fetch_structure.assert_not_awaited()
