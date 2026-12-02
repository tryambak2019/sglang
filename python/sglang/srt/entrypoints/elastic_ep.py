"""Elastic EP scaling HTTP endpoints for dp_attention deployments."""

import json
from http import HTTPStatus

from fastapi import APIRouter, Request
from fastapi.responses import ORJSONResponse

from sglang.srt.runtime_context import get_exec

router = APIRouter()


def _identity(body, name):
    value = body.get(name)
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ValueError(f"{name} must be a non-empty string of at most 256 characters")
    return value


def _integer(body, name, *, minimum=0):
    value = body.get(name)
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ValueError(
            f"{name} must be an integer greater than or equal to {minimum}"
        )
    return value


async def _json_object(raw_request: Request):
    try:
        body = await raw_request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ValueError(f"Invalid JSON: {exc}") from exc
    if not isinstance(body, dict):
        raise ValueError("request body must be a JSON object")
    return body


@router.post("/scale_elastic_ep")
async def scale_elastic_ep(raw_request: Request):
    """Request an asynchronous EP scale-up."""
    try:
        body = await raw_request.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as e:
        return ORJSONResponse(
            {"error": f"Invalid JSON: {e}"},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    if not isinstance(body, dict):
        return ORJSONResponse(
            {"error": "request body must be a JSON object"},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    new_ep_size = body.get("new_ep_size")
    if (
        not isinstance(new_ep_size, int)
        or isinstance(new_ep_size, bool)
        or new_ep_size <= 0
    ):
        return ORJSONResponse(
            {"error": "new_ep_size must be a positive integer"},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    operation_id = body.get("operation_id")
    if operation_id is not None and not isinstance(operation_id, str):
        return ORJSONResponse(
            {"error": "operation_id must be a string"},
            status_code=HTTPStatus.BAD_REQUEST,
        )

    from sglang.srt.entrypoints.http_server import _global_state
    from sglang.srt.managers.io_struct import ScaleElasticEPReqInput

    if get_exec().moe.elastic_ep_backend is None:
        return ORJSONResponse(
            {"error": "elastic EP is not enabled (set --elastic-ep-backend)"},
            status_code=HTTPStatus.NOT_FOUND,
        )

    result = await _global_state.tokenizer_manager.scale_elastic_ep(
        ScaleElasticEPReqInput(new_ep_size=new_ep_size, operation_id=operation_id)
    )

    if not result.success:
        return ORJSONResponse(
            {"error": result.message},
            status_code=(
                HTTPStatus.CONFLICT
                if result.pending_ep_size is not None
                else HTTPStatus.BAD_REQUEST
            ),
        )

    return ORJSONResponse(
        {
            "message": result.message,
            "old_ep_size": result.old_ep_size,
            "new_ep_size": result.new_ep_size,
            "operation_id": operation_id,
        }
    )


@router.post("/observe_elastic_ep_allocation")
async def observe_elastic_ep_allocation(raw_request: Request):
    """Retain external fencing evidence for one complete unavailable allocation."""
    try:
        body = await _json_object(raw_request)
        from sglang.srt.managers.io_struct import (
            ObserveElasticEPAllocationReqInput,
        )

        request = ObserveElasticEPAllocationReqInput(
            runtime_instance_id=_identity(body, "runtime_instance_id"),
            topology_generation=_integer(body, "topology_generation"),
            allocation_id=_identity(body, "allocation_id"),
            rank_offset=_integer(body, "rank_offset", minimum=1),
            rank_count=_integer(body, "rank_count", minimum=1),
            failed_allocation_incarnation=_identity(
                body, "failed_allocation_incarnation"
            ),
            membership_epoch=_integer(body, "membership_epoch"),
        )
    except ValueError as exc:
        return ORJSONResponse(
            {"error": str(exc)},
            status_code=HTTPStatus.BAD_REQUEST,
        )
    if get_exec().moe.elastic_ep_backend is None:
        return ORJSONResponse(
            {"error": "elastic EP is not enabled (set --elastic-ep-backend)"},
            status_code=HTTPStatus.NOT_FOUND,
        )
    from sglang.srt.entrypoints.http_server import _global_state

    result = await _global_state.tokenizer_manager.observe_elastic_ep_allocation(
        request
    )
    if not result.accepted:
        return ORJSONResponse(
            {"error": result.message},
            status_code=HTTPStatus.CONFLICT,
        )
    return ORJSONResponse(
        {
            "message": result.message,
            "observation_key": result.observation_key,
        }
    )


@router.post("/recover_elastic_ep_allocation")
async def recover_elastic_ep_allocation(raw_request: Request):
    """Authorize exact-range replacement after every frozen survivor agrees."""
    try:
        body = await _json_object(raw_request)
        from sglang.srt.managers.io_struct import (
            RecoverElasticEPAllocationReqInput,
        )

        request = RecoverElasticEPAllocationReqInput(
            runtime_instance_id=_identity(body, "runtime_instance_id"),
            operation_id=_identity(body, "operation_id"),
            allocation_id=_identity(body, "allocation_id"),
            failed_allocation_incarnation=_identity(
                body, "failed_allocation_incarnation"
            ),
            replacement_allocation_incarnation=_identity(
                body, "replacement_allocation_incarnation"
            ),
            topology_generation=_integer(body, "topology_generation"),
            rank_offset=_integer(body, "rank_offset", minimum=1),
            rank_count=_integer(body, "rank_count", minimum=1),
        )
    except ValueError as exc:
        return ORJSONResponse(
            {"error": str(exc)},
            status_code=HTTPStatus.BAD_REQUEST,
        )
    if get_exec().moe.elastic_ep_backend is None:
        return ORJSONResponse(
            {"error": "elastic EP is not enabled (set --elastic-ep-backend)"},
            status_code=HTTPStatus.NOT_FOUND,
        )
    from sglang.srt.entrypoints.http_server import _global_state

    result = await _global_state.tokenizer_manager.recover_elastic_ep_allocation(
        request
    )
    payload = {
        "message": result.message,
        "operation_id": result.operation_id,
        "recovery_phase": result.recovery_phase,
        "terminal": result.terminal,
    }
    if not result.success:
        payload["error"] = result.message
        return ORJSONResponse(
            payload,
            status_code=(
                HTTPStatus.CONFLICT
                if result.conflict or result.terminal
                else HTTPStatus.GATEWAY_TIMEOUT
            ),
        )
    return ORJSONResponse(payload, status_code=HTTPStatus.ACCEPTED)


@router.post("/retire_elastic_ep_allocation")
async def retire_elastic_ep_allocation(raw_request: Request):
    """Drain live siblings so a partially failed allocation can be recovered."""
    try:
        body = await _json_object(raw_request)
        from sglang.srt.managers.io_struct import (
            RetireElasticEPAllocationReqInput,
        )

        request = RetireElasticEPAllocationReqInput(
            runtime_instance_id=_identity(body, "runtime_instance_id"),
            operation_id=_identity(body, "operation_id"),
            allocation_id=_identity(body, "allocation_id"),
            failed_allocation_incarnation=_identity(
                body, "failed_allocation_incarnation"
            ),
            topology_generation=_integer(body, "topology_generation"),
            rank_offset=_integer(body, "rank_offset", minimum=1),
            rank_count=_integer(body, "rank_count", minimum=1),
        )
    except ValueError as exc:
        return ORJSONResponse(
            {"error": str(exc)},
            status_code=HTTPStatus.BAD_REQUEST,
        )
    if get_exec().moe.elastic_ep_backend != "mooncake":
        return ORJSONResponse(
            {"error": "allocation retirement requires elastic EP Mooncake"},
            status_code=HTTPStatus.NOT_FOUND,
        )
    from sglang.srt.entrypoints.http_server import _global_state

    result = await _global_state.tokenizer_manager.retire_elastic_ep_allocation(request)
    payload = {
        "message": result.message,
        "operation_id": result.operation_id,
        "retirement_phase": result.retirement_phase,
        "live_retiree_ranks": result.live_retiree_ranks,
        "safe_to_terminate_ranks": result.safe_to_terminate_ranks,
    }
    if not result.accepted:
        payload["error"] = result.message
        return ORJSONResponse(payload, status_code=HTTPStatus.CONFLICT)
    return ORJSONResponse(payload, status_code=HTTPStatus.ACCEPTED)


@router.get("/elastic_ep_recovery/{operation_id}")
async def get_elastic_ep_recovery(operation_id: str, runtime_instance_id: str):
    """Return retained operation state, including after observer restart."""
    try:
        request_operation_id = _identity({"operation_id": operation_id}, "operation_id")
        request_runtime_id = _identity(
            {"runtime_instance_id": runtime_instance_id}, "runtime_instance_id"
        )
    except ValueError as exc:
        return ORJSONResponse(
            {"error": str(exc)},
            status_code=HTTPStatus.BAD_REQUEST,
        )
    from sglang.srt.entrypoints.http_server import _global_state
    from sglang.srt.managers.io_struct import GetElasticEPRecoveryReqInput

    result = await _global_state.tokenizer_manager.get_elastic_ep_recovery(
        GetElasticEPRecoveryReqInput(
            runtime_instance_id=request_runtime_id,
            operation_id=request_operation_id,
        )
    )
    if not result.found:
        return ORJSONResponse(
            {"error": result.last_error or "Recovery operation was not found."},
            status_code=HTTPStatus.NOT_FOUND,
        )
    return ORJSONResponse(
        {
            "operation_id": result.operation_id,
            "recovery_phase": result.recovery_phase,
            "terminal": result.terminal,
            "recovery_succeeded": result.recovery_phase == "ready",
            "last_error": result.last_error,
            "admitted_ranks": result.admitted_ranks,
            "committed_ranks": result.committed_ranks,
            "ready_ranks": result.ready_ranks,
            "survivor_ranks": result.survivor_ranks,
            "runtime_instance_id": result.runtime_instance_id,
            "allocation_id": result.allocation_id,
            "failed_allocation_incarnation": (result.failed_allocation_incarnation),
            "replacement_allocation_incarnation": (
                result.replacement_allocation_incarnation
            ),
            "topology_generation": result.topology_generation,
            "committed_topology_generation": (result.committed_topology_generation),
            "rank_offset": result.rank_offset,
            "rank_count": result.rank_count,
            "warmup_correlation_id": result.warmup_correlation_id,
        }
    )


@router.get("/is_scaling_elastic_ep")
async def is_scaling_elastic_ep(raw_request: Request):
    """Return the tokenizer's mirrored Elastic EP scale state."""
    from sglang.srt.entrypoints.http_server import _global_state

    if get_exec().moe.elastic_ep_backend is None:
        return ORJSONResponse(
            {"error": "elastic EP is not enabled (set --elastic-ep-backend)"},
            status_code=HTTPStatus.NOT_FOUND,
        )

    return ORJSONResponse(_global_state.tokenizer_manager.get_elastic_ep_state())
