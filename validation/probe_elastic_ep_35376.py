#!/usr/bin/env python3
"""Fail-closed compatibility probe for the Elastic EP #35376 image chain."""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
import json
import os
import platform
from pathlib import Path


def distribution_version(*names: str) -> str | None:
    for name in names:
        try:
            return importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pass
    return None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path)
    parser.add_argument("--expected-candidate", default="")
    parser.add_argument("--expected-milestone", choices=("", "m1", "m2"), default="")
    parser.add_argument(
        "--allow-no-gpu",
        action="store_true",
        help=(
            "defer the mooncake.pg CUDA import only when CUDA is unavailable; "
            "the Kubernetes preflight must omit this flag"
        ),
    )
    args = parser.parse_args()

    failures: list[str] = []
    deferred_checks: list[str] = []
    cuda_available = False
    mooncake_pg_valid = False
    report: dict[str, object] = {
        "schema_version": 1,
        "platform": platform.platform(),
        "python": platform.python_version(),
    }

    try:
        import torch

        report.update(
            {
                "torch": torch.__version__,
                "torch_cuda": torch.version.cuda,
                "cuda_available": torch.cuda.is_available(),
            }
        )
        cuda_available = torch.cuda.is_available()
    except Exception as exc:  # noqa: BLE001
        failures.append(f"torch import failed: {type(exc).__name__}: {exc}")

    try:
        mooncake_pg = importlib.import_module("mooncake.pg")
        required = (
            "deactivate_ranks",
            "get_active_ranks",
            "get_peer_state",
            "join_group",
            "recover_ranks",
        )
        missing = [name for name in required if not hasattr(mooncake_pg, name)]
        if missing:
            failures.append(f"mooncake.pg is missing APIs: {missing}")
        else:
            mooncake_pg_valid = True
        report["mooncake_pg_apis"] = {
            name: hasattr(mooncake_pg, name) for name in required
        }
        report["mooncake_distribution"] = distribution_version(
            "mooncake-transfer-engine-cuda13", "mooncake-transfer-engine"
        )
    except Exception as exc:  # noqa: BLE001
        detail = f"mooncake.pg import failed: {type(exc).__name__}: {exc}"
        no_gpu_jit = (
            args.allow_no_gpu
            and not cuda_available
            and "without a visible CUDA device" in str(exc)
        )
        if no_gpu_jit:
            deferred_checks.append(detail)
        else:
            failures.append(detail)

    for module in (
        "sglang.srt.elastic_ep.elastic_ep",
        "sglang.srt.layers.moe.token_dispatcher.nixl",
    ):
        try:
            imported = importlib.import_module(module)
            report[f"module:{module}"] = str(Path(imported.__file__).resolve())
        except Exception as exc:  # noqa: BLE001
            failures.append(f"{module} import failed: {type(exc).__name__}: {exc}")

    try:
        from sglang.srt.mem_cache.rust_tree_core.extension import bindings

        binding = bindings.RustUnifiedTreeCoreBinding
        required = ("adjust_component_size", "collect_path_info")
        missing = [name for name in required if not hasattr(binding, name)]
        if missing:
            failures.append(f"Rust TreeCore binding is missing methods: {missing}")
        report["treecore_module"] = str(Path(bindings.__file__).resolve())
    except Exception as exc:  # noqa: BLE001
        failures.append(f"Rust TreeCore probe failed: {type(exc).__name__}: {exc}")

    candidate_file = Path("/opt/candidate-source/.candidate-head")
    milestone_file = Path("/opt/candidate-source/.candidate-milestone")
    if args.expected_candidate:
        actual = candidate_file.read_text().strip() if candidate_file.exists() else ""
        report["candidate_commit"] = actual
        if actual != args.expected_candidate:
            failures.append(
                f"candidate commit mismatch: {actual!r} != {args.expected_candidate!r}"
            )
    if args.expected_milestone:
        actual = milestone_file.read_text().strip() if milestone_file.exists() else ""
        report["candidate_milestone"] = actual
        if actual != args.expected_milestone:
            failures.append(
                f"candidate milestone mismatch: {actual!r} != {args.expected_milestone!r}"
            )

    report.update(
        {
            "foundation_image_digest": os.getenv(
                "SGLANG_35376_FOUNDATION_IMAGE_DIGEST", ""
            ),
            "base_image_digest": os.getenv("SGLANG_35376_BASE_IMAGE_DIGEST", ""),
            "mooncake_build_commit": os.getenv("MOONCAKE_BUILD_COMMIT", ""),
            "compatible": not failures,
            "gpu_runtime_validation": (
                "passed"
                if mooncake_pg_valid
                else "deferred-no-gpu"
                if deferred_checks
                else "failed"
            ),
            "deferred_checks": deferred_checks,
            "failures": failures,
        }
    )
    rendered = json.dumps(report, indent=2, sort_keys=True)
    print(rendered)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(rendered + "\n")
    if failures:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
