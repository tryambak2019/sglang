#!/usr/bin/env python3
"""Kill compute processes attached to one local GPU for M2 fault validation."""

from __future__ import annotations

import argparse
import csv
import io
import os
import signal
import subprocess


def query(*args: str) -> str:
    return subprocess.check_output(
        ["nvidia-smi", *args], text=True, stderr=subprocess.STDOUT
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--local-gpu-index", type=int, required=True)
    parser.add_argument("--signal", choices=("TERM", "KILL"), default="KILL")
    args = parser.parse_args()

    gpu_rows = list(
        csv.reader(
            io.StringIO(
                query("--query-gpu=index,uuid", "--format=csv,noheader,nounits")
            ),
            skipinitialspace=True,
        )
    )
    mapping = {int(index): uuid for index, uuid in gpu_rows}
    if args.local_gpu_index not in mapping:
        raise SystemExit(
            f"local GPU {args.local_gpu_index} not present; available={sorted(mapping)}"
        )
    target_uuid = mapping[args.local_gpu_index]

    app_rows = list(
        csv.reader(
            io.StringIO(
                query(
                    "--query-compute-apps=pid,gpu_uuid,process_name",
                    "--format=csv,noheader,nounits",
                )
            ),
            skipinitialspace=True,
        )
    )
    victims = [
        (int(pid), name)
        for pid, uuid, name in app_rows
        if uuid == target_uuid and int(pid) != os.getpid()
    ]
    if not victims:
        raise SystemExit(f"no compute process found on GPU {args.local_gpu_index}")
    sig = signal.SIGTERM if args.signal == "TERM" else signal.SIGKILL
    for pid, name in victims:
        print(f"injecting {args.signal} into pid={pid} process={name}", flush=True)
        os.kill(pid, sig)


if __name__ == "__main__":
    main()
