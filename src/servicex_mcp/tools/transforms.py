"""Tools for inspecting and managing ServiceX transforms."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Annotated, Any

from mcp.server.mcpserver import Context, MCPServer  # noqa: TC002
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from pydantic import BaseModel, Field

from servicex_mcp.tools._helpers import (
    LOG_URL_HUMAN_ONLY,
    TransformOutcome,
    build_hints,
    check_write_allowed,
    classify_error,
    format_dict,
    format_list,
    get_servicex_client,
    paginate_iter,
    transform_outcome,
)

if TYPE_CHECKING:
    from servicex.models import TransformStatus

_TRANSFORM_KEYS = [
    "request_id",
    "title",
    "status",
    "outcome",
    "did",
    "did_id",
    "files",
    "files_completed",
    "files_failed",
    "files_remaining",
    "submit_time",
    "finish_time",
]


# A query selection can run to many kilobytes; a list of up to _MAX_LIMIT
# transforms would flood the client's context, so the list view cuts it here.
# `servicex_get_transform_status` returns it in full.
_SELECTION_LIST_MAX_CHARS = 200


def _outcome_summary(t: TransformStatus, outcome: TransformOutcome) -> str:
    """One line saying what happened to the transform, for the top of the text."""
    status = t.status.value
    counts = f"{t.files_completed} of {t.files} files completed"
    if outcome == "in_progress":
        return f'**Outcome: {outcome}**: {counts} so far (ServiceX status "{status}").'
    if outcome == "succeeded":
        return f"**Outcome: {outcome}**: all {t.files} files completed."
    if outcome in ("failed", "partially_failed") and status == "Complete":
        return (
            f"**Outcome: {outcome}**: {counts}, {t.files_failed} failed "
            f'(ServiceX status "{status}" means the transform finished, not '
            "that it succeeded)."
        )
    if outcome in ("failed", "partially_failed"):
        return (
            f'**Outcome: {outcome}**: ServiceX status "{status}"; {counts}, '
            f"{t.files_failed} failed."
        )
    if outcome == "canceled":
        return f"**Outcome: {outcome}**: the transform was canceled; {counts}."
    return (
        f'**Outcome: {outcome}**: ServiceX reported status "{status}", which '
        "this server does not recognise."
    )


def _outcome_hints(t: TransformStatus, outcome: TransformOutcome) -> list[str]:
    """Next steps an agent can take for a transform with this outcome."""
    if outcome == "in_progress":
        return [
            (
                "Poll again with `servicex_get_transform_status` until the "
                "outcome is no longer in_progress"
            ),
            "Use `servicex_cancel_transform` to stop it",
        ]
    if outcome in ("failed", "partially_failed"):
        return [
            f"Re-check the dataset with `servicex_get_dataset` (did_id={t.did_id})",
            "Check the branch names with `servicex_get_structure` before resubmitting",
            (
                "Retry with `num_files=1` in `servicex_submit_query` to get a "
                "faster, smaller failure"
            ),
            LOG_URL_HUMAN_ONLY,
            "Use `servicex_delete_transform` to remove the failed record",
        ]
    if outcome == "canceled":
        return [
            "Use `servicex_submit_query` to submit it again",
            "Use `servicex_delete_transform` to remove the record",
        ]
    if outcome == "succeeded":
        return ["Use `servicex_delete_transform` to remove a finished one"]
    return [
        (
            f'Report the raw ServiceX status "{t.status.value}" to the user; '
            "this server does not recognise it, so do not assume the "
            "transform worked"
        )
    ]


def _transform_to_dict(
    t: TransformStatus, max_selection_chars: int | None = None
) -> dict[str, Any]:
    # An explicit allowlist: TransformStatus also carries MinIO credentials
    # (minio_access_key, minio_secret_key, ...) that must never reach a client.
    selection = t.selection
    if max_selection_chars is not None and len(selection) > max_selection_chars:
        selection = selection[:max_selection_chars] + "..."
    return {
        "request_id": t.request_id,
        "title": t.title,
        "status": t.status.value,
        "outcome": transform_outcome(t),
        "did": t.did,
        "did_id": t.did_id,
        "result_format": t.result_format.value,
        "image": t.image,
        "selection": selection,
        "files": t.files,
        "files_completed": t.files_completed,
        "files_failed": t.files_failed,
        "files_remaining": t.files_remaining,
        "submit_time": str(t.submit_time) if t.submit_time else None,
        "finish_time": str(t.finish_time) if t.finish_time else None,
        "log_url": t.log_url,
    }


class TransformInfo(BaseModel):
    """Structured detail of one transform, matching ``_transform_to_dict``."""

    request_id: str
    title: str | None
    status: str
    outcome: TransformOutcome
    did: str
    did_id: int
    result_format: str
    image: str
    selection: str
    files: int | None
    files_completed: int | None
    files_failed: int | None
    files_remaining: int | None
    submit_time: str | None
    finish_time: str | None
    log_url: str | None


class ServicexListTransformsResult(BaseModel):
    """Structured result of ``servicex_list_transforms``."""

    transforms: list[TransformInfo]
    offset: int
    limit: int
    truncated: bool


class ServicexCancelTransformResult(BaseModel):
    """Structured result of ``servicex_cancel_transform``."""

    transform_id: str


class ServicexDeleteTransformResult(BaseModel):
    """Structured result of ``servicex_delete_transform``."""

    transform_id: str


# Upper bound on `limit` so a single call cannot request an unbounded page.
_MAX_LIMIT = 200


def register(mcp: MCPServer) -> None:
    """Register the transform-related MCP tools.

    Registers servicex_list_transforms, servicex_get_transform_status,
    servicex_cancel_transform, and servicex_delete_transform.
    """

    @mcp.tool(
        annotations=ToolAnnotations(
            title="List transforms",
            read_only_hint=True,
            open_world_hint=True,
        )
    )
    async def servicex_list_transforms(
        limit: Annotated[
            int,
            Field(
                ge=1,
                le=_MAX_LIMIT,
                description=(
                    "Maximum number of transforms to return in this page "
                    f"(1-{_MAX_LIMIT})."
                ),
            ),
        ] = 50,
        offset: Annotated[
            int,
            Field(
                ge=0,
                description="Number of transforms to skip, for paging through results.",
            ),
        ] = 0,
        *,
        ctx: Context[Any, Any],
    ) -> Annotated[CallToolResult, ServicexListTransformsResult]:
        """List transforms you have submitted to this ServiceX instance.

        Shows status, outcome, dataset (`did`), file completion counts, and
        timing for each transform. Read `outcome`, not `status`: ServiceX's
        "Complete" status only means the transform finished, and `outcome`
        says whether it succeeded, partially failed or failed. The submitted
        query (`selection`) is truncated; use
        `servicex_get_transform_status` for full detail on one transform. A
        transform's `did_id` can be passed to `servicex_get_dataset` for the
        dataset's file counts and lookup status.
        """
        try:
            client = get_servicex_client(ctx)
            transforms = await client.get_transforms_async()
        except Exception as exc:  # noqa: BLE001
            return classify_error(exc)
        if not transforms:
            payload = ServicexListTransformsResult(
                transforms=[], offset=offset, limit=limit, truncated=False
            )
            return CallToolResult(
                content=[TextContent(type="text", text="No transforms found.")],
                structured_content=payload.model_dump(mode="json"),
            )
        rows, footer = paginate_iter(
            (_transform_to_dict(t, _SELECTION_LIST_MAX_CHARS) for t in transforms),
            limit,
            offset,
        )
        hints = build_hints(
            ["Use `servicex_get_transform_status` with a request_id for full detail"]
        )
        text = format_list(rows, include_keys=_TRANSFORM_KEYS) + footer + hints
        payload = ServicexListTransformsResult(
            transforms=[TransformInfo(**row) for row in rows],
            offset=offset,
            limit=limit,
            truncated=bool(footer),
        )
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=payload.model_dump(mode="json"),
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Get transform status",
            read_only_hint=True,
            open_world_hint=True,
        )
    )
    async def servicex_get_transform_status(
        transform_id: Annotated[
            str,
            Field(
                description="Request ID of the transform to look up: the"
                " `request_id` returned by `servicex_submit_query` or"
                " `servicex_get_structure` (or listed by"
                " `servicex_list_transforms`, where available)."
            ),
        ],
        *,
        ctx: Context[Any, Any],
    ) -> Annotated[CallToolResult, TransformInfo]:
        """Get the full status of one transform by its request ID.

        Read `outcome`, not `status`: ServiceX's "Complete" status only means
        the transform finished, not that it succeeded. `outcome` is one of
        in_progress, succeeded, partially_failed, failed, canceled or unknown,
        and the text starts with it. Includes the dataset (`did`), the full
        submitted query (`selection`), and a `log_url` that only a human with
        a browser login can open. The `did_id`
        can be passed to `servicex_get_dataset` for the dataset's file counts
        and lookup status.
        """
        try:
            client = get_servicex_client(ctx)
            t = await client.get_transform_status_async(transform_id)
        except Exception as exc:  # noqa: BLE001
            return classify_error(exc)
        info = _transform_to_dict(t)
        outcome = info["outcome"]
        text = (
            _outcome_summary(t, outcome)
            + "\n\n"
            + format_dict(info)
            + build_hints(_outcome_hints(t, outcome))
        )
        payload = TransformInfo(**info)
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=payload.model_dump(mode="json"),
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Cancel transform",
            read_only_hint=False,
            destructive_hint=True,
        )
    )
    async def servicex_cancel_transform(
        transform_id: Annotated[
            str,
            Field(
                description="Request ID of the running transform to cancel: the"
                " `request_id` returned by `servicex_submit_query` or"
                " `servicex_get_structure` (or listed by"
                " `servicex_list_transforms`, where available)."
            ),
        ],
        *,
        ctx: Context[Any, Any],
    ) -> Annotated[CallToolResult, ServicexCancelTransformResult]:
        """Cancel a running transform by its request ID."""
        write_error = check_write_allowed(ctx.request_context.lifespan_context)
        if write_error:
            return write_error
        try:
            client = get_servicex_client(ctx)
            # cancel_transform is a sync facade that internally calls
            # asyncio.run(...); calling it directly here would raise
            # "asyncio.run() cannot be called from a running event loop"
            # since this tool already runs on the server's event loop.
            await asyncio.to_thread(client.cancel_transform, transform_id)
        except Exception as exc:  # noqa: BLE001
            return classify_error(exc)
        text = f"Transform {transform_id} cancelled."
        payload = ServicexCancelTransformResult(transform_id=transform_id)
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=payload.model_dump(mode="json"),
        )

    @mcp.tool(
        annotations=ToolAnnotations(
            title="Delete transform",
            read_only_hint=False,
            destructive_hint=True,
        )
    )
    async def servicex_delete_transform(
        transform_id: Annotated[
            str,
            Field(
                description="Request ID of the transform record to delete: the"
                " `request_id` returned by `servicex_submit_query` or"
                " `servicex_get_structure` (or listed by"
                " `servicex_list_transforms`, where available)."
            ),
        ],
        *,
        ctx: Context[Any, Any],
    ) -> Annotated[CallToolResult, ServicexDeleteTransformResult]:
        """Delete a transform record (and its cache entry) by request ID."""
        write_error = check_write_allowed(ctx.request_context.lifespan_context)
        if write_error:
            return write_error
        try:
            client = get_servicex_client(ctx)
            # See servicex_cancel_transform: delete_transform is a sync facade
            # over asyncio.run(...) and must not be called directly here.
            await asyncio.to_thread(client.delete_transform, transform_id)
        except Exception as exc:  # noqa: BLE001
            return classify_error(exc)
        text = f"Transform {transform_id} deleted."
        payload = ServicexDeleteTransformResult(transform_id=transform_id)
        return CallToolResult(
            content=[TextContent(type="text", text=text)],
            structured_content=payload.model_dump(mode="json"),
        )
