"""Tool for inspecting the file structure (trees, branches, types) of a dataset."""

from __future__ import annotations

import asyncio
import json
import tempfile
from typing import TYPE_CHECKING, Annotated, Any

from mcp.server.mcpserver import Context, MCPServer  # noqa: TC002
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field
from servicex.dataset_identifier import FileListDataset
from servicex.download_adapter import get_download_adapter
from servicex.models import ResultFormat, Status
from servicex.python_dataset import PythonFunction
from servicex_analysis_utils.file_peeking import open_delivered_file, run_query

from servicex_mcp.tools._helpers import (
    LOG_URL_HUMAN_ONLY,
    build_hints,
    check_write_allowed,
    classify_error,
    format_dict,
    format_list,
    get_servicex_client,
    transform_outcome,
)
from servicex_mcp.tools.submit import DatasetKind, _build_dataset_identifier

if TYPE_CHECKING:
    from servicex.models import TransformStatus
    from servicex.servicex_adapter import ServiceXAdapter
    from servicex.servicex_client import ServiceXClient

_POLL_INTERVAL_SECONDS = 5.0
_MAX_TIMEOUT_SECONDS = 300
_MAX_LIMIT = 1000
# Outcomes after which polling is pointless; "unknown" keeps polling, since a
# status this server does not recognise may be a stage of a running transform.
_UNFINISHED_OUTCOMES = frozenset({"in_progress", "unknown"})
# run_query stores the file's FileMetaData as a pseudo-tree of key -> value
# strings alongside the real trees; it is reported separately, not as branches.
_FILE_METADATA_KEY = "FileMetaData"
_UNINTERPRETABLE = "uninterpretable"


class TreeInfo(BaseModel):
    """One tree of the file and how many branches it has."""

    name: str
    branches: int


class BranchInfo(BaseModel):
    """One branch of one tree, with its uproot interpretation."""

    tree: str
    branch: str
    type: str


class ServicexGetStructureResult(BaseModel):
    """Structured result of ``servicex_get_structure``."""

    request_id: str
    status: str
    complete: bool
    file_metadata: dict[str, str]
    trees: list[TreeInfo]
    branches: list[BranchInfo]
    total: int
    offset: int
    limit: int
    truncated: bool


def _clean_type(dtype: str) -> str:
    """Reduce run_query's ``str(branch.interpretation)`` to a usable type name."""
    # uproot's UnknownInterpretation stringifies as a multi-line error that
    # names the input file's storage path.
    if "\n" in dtype:
        return _UNINTERPRETABLE
    # AsGroup's repr embeds the branch object (with a memory address) and every
    # subbranch's type, though each subbranch is listed as its own row.
    if dtype.startswith("AsGroup("):
        return "AsGroup"
    return dtype


def _trees(structure: dict[str, dict[str, str]]) -> dict[str, dict[str, str]]:
    """Return run_query's trees with cycles merged and types cleaned, largest first.

    run_query strips the ``;1`` cycle suffix but leaves higher ones, so a tree
    written more than once appears once per cycle; the highest cycle is ROOT's
    current copy. Largest first puts the event data tree (e.g. ATLAS's
    ``CollectionTree``) ahead of metadata and I/O bookkeeping trees.
    """
    latest: dict[str, tuple[int, dict[str, str]]] = {}
    for name, branches in structure.items():
        if name == _FILE_METADATA_KEY:
            continue
        base, sep, cycle = name.rpartition(";")
        tree, number = (base, int(cycle)) if sep and cycle.isdigit() else (name, 1)
        if tree not in latest or number > latest[tree][0]:
            latest[tree] = (number, branches)
    ordered = sorted(latest, key=lambda tree: (-len(latest[tree][1]), tree))
    return {
        tree: {branch: _clean_type(dtype) for branch, dtype in latest[tree][1].items()}
        for tree in ordered
    }


def _flatten_structure(
    trees: dict[str, dict[str, str]], filter_branch: str, tree: str | None = None
) -> list[dict[str, str]]:
    """Flatten ``{tree: {branch: type}}`` into one row per matching branch."""
    return [
        {"tree": name, "branch": branch, "type": dtype}
        for name, branches in trees.items()
        if tree is None or name == tree
        for branch, dtype in branches.items()
        if filter_branch in branch
    ]


async def _fetch_structure_json(
    status: TransformStatus, servicex: ServiceXAdapter
) -> str:
    """Download the transform's single output file and return run_query's JSON."""
    # servicex picks the download path from the server's capabilities: signed
    # HTTP URLs when it advertises generate_file_urls, direct MinIO otherwise.
    adapter = await get_download_adapter(status, servicex)
    files = await adapter.list_bucket()
    if not files:
        msg = f"Transform {status.request_id} completed with no output files"
        raise RuntimeError(msg)
    with tempfile.TemporaryDirectory() as local_dir:
        # expected_size skips servicex's HEAD request for the file size: the
        # presigned URL is signed for GET only, so HEAD gets a 403 whose
        # error-body Content-Length never matches the real file.
        path = await adapter.download_file(
            files[0].filename,
            local_dir,
            shorten_filename=True,
            expected_size=files[0].size,
        )
        # uproot file reads are blocking; keep them off the event loop.
        structure_json: str | None = await asyncio.to_thread(
            open_delivered_file, status.request_id, [str(path)]
        )
    if structure_json is None:
        msg = (
            f"ServiceX could not read the structure from transform "
            f"{status.request_id}'s output file"
        )
        raise RuntimeError(msg)
    return structure_json


async def _wait_for_transform(
    client: ServiceXClient,
    request_id: str,
    timeout_seconds: int,
    ctx: Context[Any, Any],
) -> TransformStatus:
    """Poll until the transform finishes or ``timeout_seconds`` elapses.

    Progress is reported after every poll; the SDK drops it silently when the
    client did not ask for progress notifications.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    while True:
        status: TransformStatus = await client.get_transform_status_async(request_id)
        await ctx.report_progress(
            progress=status.files_completed,
            # files is 0 until the lookup stage has counted the dataset's files
            total=status.files or None,
            message=status.status.value,
        )
        remaining = deadline - loop.time()
        if transform_outcome(status) not in _UNFINISHED_OUTCOMES or remaining <= 0:
            return status
        await asyncio.sleep(min(_POLL_INTERVAL_SECONDS, remaining))


def _log_url_note(request_id: str, status: TransformStatus) -> str:
    """Tell the agent the log dashboard is for the user, with the ids to pass on."""
    return f"{LOG_URL_HUMAN_ONLY} request_id: {request_id}; log_url: {status.log_url}"


def _error(text: str) -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=True)


def _with_resume_hint(result: CallToolResult, request_id: str) -> CallToolResult:
    """Add the transform's request_id to an error raised after it was submitted.

    The transform keeps running on ServiceX whatever went wrong here, and the
    caller can only get back to it with this id.
    """
    hint = build_hints(
        [
            (
                f"Call `servicex_get_structure` with request_id={request_id!r} "
                "to retry without starting a new transform"
            )
        ]
    )
    content = [
        TextContent(type="text", text=block.text + hint)
        if isinstance(block, TextContent)
        else block
        for block in result.content
    ]
    return CallToolResult(content=content, is_error=True)


def register(mcp: MCPServer) -> None:
    """Register the dataset-structure tool with the MCP server."""

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Get dataset file structure",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=True,
        )
    )
    async def servicex_get_structure(
        dataset: Annotated[
            str | None,
            Field(
                description=(
                    "Dataset to inspect, interpreted per `dataset_kind` as in "
                    "`servicex_submit_query`. Starts a new inspection; omit "
                    "when passing `request_id`."
                )
            ),
        ] = None,
        dataset_kind: Annotated[
            DatasetKind,
            Field(
                description=(
                    "How to interpret `dataset`: 'rucio' (default), "
                    "'file_list', 'xrootd' or 'cernopendata', as in "
                    "`servicex_submit_query`. For 'file_list' only the first "
                    "file is read."
                )
            ),
        ] = "rucio",
        request_id: Annotated[
            str | None,
            Field(
                description=(
                    "Transform request id from an earlier call, to resume one "
                    "that timed out or to page through its branches without "
                    "starting a new transform. Omit when passing `dataset`."
                )
            ),
        ] = None,
        timeout_seconds: Annotated[
            int,
            Field(
                description=(
                    f"Seconds to wait for the transform (0 to "
                    f"{_MAX_TIMEOUT_SECONDS}). If it is not finished "
                    "by then, the result has `complete=false` and the "
                    "`request_id` to pass back later."
                ),
                ge=0,
                le=_MAX_TIMEOUT_SECONDS,
            ),
        ] = 60,
        tree: Annotated[
            str | None,
            Field(
                description=(
                    "Only list branches of this tree (a name from `trees` in "
                    'an earlier result, e.g. "CollectionTree"). Omit for all '
                    "trees, largest first."
                )
            ),
        ] = None,
        filter_branch: Annotated[
            str,
            Field(
                description=(
                    "Keep only branches whose name contains this substring "
                    '(e.g. "Electrons"). Empty keeps all branches.'
                )
            ),
        ] = "",
        limit: Annotated[
            int,
            Field(
                description=(
                    "Maximum number of branches to return per page "
                    f"(1 to {_MAX_LIMIT})."
                ),
                ge=1,
                le=_MAX_LIMIT,
            ),
        ] = 100,
        offset: Annotated[
            int,
            Field(
                description="Number of branches to skip, for paging.",
                ge=0,
            ),
        ] = 0,
        *,
        ctx: Context[Any, Any],
    ) -> Annotated[CallToolResult, ServicexGetStructureResult]:
        """Get the trees, branches and branch types in one file of a dataset.

        Use this before writing a `servicex_submit_query` query, to learn the
        dataset's real branch names and types. It runs a small transform with
        the `python` codegen over 1 file of the dataset and waits for it.

        Pass exactly one of:
        - `dataset` (with `dataset_kind`, as in `servicex_submit_query`) to
          start a new inspection. For "file_list" only the first file is read.
        - `request_id` to resume an earlier call that timed out, or to page
          through its branches, without starting a new transform.

        `trees` lists every tree with its branch count, largest first;
        `total` is how many branches match `tree` and `filter_branch`. Each
        branch's `type` is uproot's interpretation of it, e.g.
        "AsJagged(AsDtype('>f4'))" for a per-event list of float32, or
        "uninterpretable" where uproot cannot read the branch.
        """
        if (dataset is None) == (request_id is None):
            return _error(
                "Error: pass exactly one of `dataset` (to start a new "
                "inspection) or `request_id` (to resume one)."
            )

        try:
            client = get_servicex_client(ctx)
            if request_id is None:
                write_error = check_write_allowed(ctx.request_context.lifespan_context)
                if write_error:
                    return write_error
                assert dataset is not None  # narrowed by the exactly-one check
                dsid = _build_dataset_identifier(dataset, dataset_kind, num_files=1)
                if isinstance(dsid, FileListDataset):
                    # num_files does not apply to a file list; cap the
                    # upstream work at one file here instead.
                    dsid.files = dsid.files[:1]
                # generic_query only builds a Query object (no I/O).
                q = client.generic_query(
                    dataset_identifier=dsid,
                    query=PythonFunction().with_uproot_function(run_query),
                    title="servicex-mcp get_structure",
                    result_format=ResultFormat.root_ttree,
                )
                request_id = await q.servicex.submit_transform(q.transform_request)
        except Exception as exc:  # noqa: BLE001
            return classify_error(exc)

        try:
            status = await _wait_for_transform(client, request_id, timeout_seconds, ctx)
        except Exception as exc:  # noqa: BLE001
            return _with_resume_hint(classify_error(exc), request_id)

        outcome = transform_outcome(status)
        if status.status == Status.bad_dataset:
            # ServiceX's Rucio DID finder rejects a whole container when any
            # of its files lacks a replica (e.g. a container still open in
            # production), even though this transform reads only 1 file. The
            # finder's message does not reach TransformStatus, so name the
            # common cause rather than guess at the codegen.
            return _error(
                f"Error: structure transform {request_id} ended with status "
                f"{status.status.value!r}: ServiceX's dataset lookup found no "
                f"usable files for {status.did}.\n\n**Recovery:** Confirm the "
                "dataset name with "
                "Rucio. A container that is still open, with files that have no "
                "replica yet, is rejected as a whole even though only 1 file is "
                "read: pass a complete dataset instead, such as one of the "
                f"container's child datasets. {_log_url_note(request_id, status)}"
            )
        if outcome not in ("succeeded", "in_progress", "unknown"):
            # "Complete" with every file failed has no output to read, so it
            # is a failure here just like Fatal.
            return _error(
                f"Error: structure transform {request_id} ended with status "
                f"{status.status.value!r} and outcome {outcome!r}: "
                f"{status.files_completed} of {status.files} files completed, "
                f"{status.files_failed} failed.\n\n**Recovery:** Confirm the "
                "dataset name with Rucio; use `servicex_list_code_generators` "
                "to confirm the `python` codegen is deployed. "
                f"{_log_url_note(request_id, status)}"
            )

        if outcome != "succeeded":
            text = (
                f"Structure transform is still {status.status.value} "
                f"({status.files_completed}/{status.files} files)."
                + build_hints(
                    [
                        (
                            f"Call `servicex_get_structure` with "
                            f"request_id={request_id!r} to resume waiting"
                        ),
                    ]
                )
            )
            pending = ServicexGetStructureResult(
                request_id=request_id,
                status=status.status.value,
                complete=False,
                file_metadata={},
                trees=[],
                branches=[],
                total=0,
                offset=offset,
                limit=limit,
                truncated=False,
            )
            return CallToolResult(
                content=[TextContent(type="text", text=text)],
                structured_content=pending.model_dump(mode="json"),
            )

        try:
            structure: dict[str, dict[str, str]] = json.loads(
                await _fetch_structure_json(status, client.servicex)
            )
        except Exception as exc:  # noqa: BLE001
            return _with_resume_hint(classify_error(exc), request_id)

        file_metadata = structure.get(_FILE_METADATA_KEY, {})
        trees = _trees(structure)
        if tree is not None and tree not in trees:
            return _with_resume_hint(
                _error(
                    f"Error: this file has no tree named {tree!r}. Its trees: "
                    f"{', '.join(trees) or '(none)'}."
                ),
                request_id,
            )
        matching = _flatten_structure(trees, filter_branch, tree)
        total = len(matching)
        rows = matching[offset : offset + limit]
        truncated = offset + len(rows) < total
        footer = (
            f"\n\n---\nShowing {len(rows)} of {total} branches "
            f"(offset={offset}). Pass `offset={offset + len(rows)}` to see more, "
            "or narrow with `tree` / `filter_branch`."
            if truncated
            else ""
        )

        tree_summary = ", ".join(
            f"{name} ({len(branches)})" for name, branches in trees.items()
        )
        sections = [f"**request_id:** {request_id}"]
        if file_metadata:
            sections.append("**File metadata:**\n" + format_dict(file_metadata))
        sections.append(f"**Trees (branches):** {tree_summary or '(none)'}")
        if rows:
            sections.append("**Branches:**\n" + format_list(rows))
        else:
            sections.append(
                f"No branches match tree={tree!r}, filter_branch="
                f"{filter_branch!r} at offset={offset}. Try a shorter filter, "
                "another tree, or offset=0."
            )
        hints = build_hints(
            [
                "Use `servicex_submit_query` with these branch names to fetch data",
            ]
        )
        text = "\n\n".join(sections) + footer + hints
        payload = ServicexGetStructureResult(
            request_id=request_id,
            status=status.status.value,
            complete=True,
            file_metadata=file_metadata,
            trees=[
                TreeInfo(name=name, branches=len(branches))
                for name, branches in trees.items()
            ],
            branches=[BranchInfo(**row) for row in rows],
            total=total,
            offset=offset,
            limit=limit,
            truncated=truncated,
        )
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=payload.model_dump(mode="json"),
        )
