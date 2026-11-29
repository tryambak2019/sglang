# Elastic EP #35376 validation chain

This directory builds and validates the private Milestone 1 and Milestone 2
branches without creating a pull request or posting on issue #35376.

## Immutable source inputs

| Candidate | Commit |
|---|---|
| M1 allocation recovery | `790590829c8e26ca9c1e9223b1717145905d4bdc` |
| M2 partial allocation retirement | `482934885de4a783f4c99262bfd015458c681586` |

Archive checksums are recorded in `elastic-ep-35376-inputs.env`. The M2 commit
contains M1 and is used for the combined conformance campaign.

## Recoverable image stages

1. Run **Probe Elastic EP 35376 foundation compatibility** with the desired
   official SGLang image. It resolves a mutable input tag to an immutable digest
   and uploads `foundation-input.json`. Because hosted GitHub runners have no
   GPU, the probe may report `gpu_runtime_validation=deferred-no-gpu`; this is a
   static pass, not runtime proof. The Kubernetes pod preflight repeats the
   probe without the deferral flag and must import `mooncake.pg` on a real GPU.
2. Run **Build Elastic EP 35376 foundation image** with the exact probe-approved
   image reference and digest. Its GHCR digest is the reusable binary/runtime
   checkpoint.
3. Run **Build Elastic EP 35376 candidate images** with the exact foundation
   reference and digest. Select `both` to publish independent M1 and M2 source
   overlays. A Python-only candidate revision repeats only this stage.
4. Run the Kubernetes campaign using the digest-pinned M2 image.

Until these workflows land on the default branch, GitHub does not permit their
manual `workflow_dispatch` entry points. The branch-local **Publish Elastic EP
35376 validation chain** push workflow invokes the same two reusable stages
with the probe-approved digest. A failed downstream job can be rerun from its
published foundation checkpoint; it does not require another base-image probe.
After the first foundation was published, **Publish Elastic EP 35376 candidate
overlays** was pinned to its runnable digest. Candidate source, test, or overlay
changes now invoke only that workflow. A foundation rebuild is an explicit
operation, triggered by changing `validation/rebuild-elastic-ep-35376-foundation`.

Never use a tag as validation evidence. Copy the runnable AMD64 digest printed
in the workflow summary.

## Julien invocation

Replace `<validation-commit>` and `<m2-digest>` with the immutable values from
the validation branch and candidate workflow:

```bash
curl -fsSL --retry 3 \
  https://raw.githubusercontent.com/tryambak2019/sglang/<validation-commit>/validation/run_elastic_ep_allocation_replacement_k8s.sh \
  -o run_elastic_ep_allocation_replacement_k8s.sh

SGLANG_IMAGE='ghcr.io/tryambak2019/sglang-35376-m2@sha256:<m2-digest>' \
EXPECTED_IMAGE_ID='sha256:<m2-digest>' \
SGLANG_TCP_STORE_PORT=29600 \
RDMA_RESOURCE_KEY='rdma/rdma_shared_device_a' \
RDMA_RESOURCE_COUNT=1 \
UCX_TLS='rc,rc_gda,cuda_copy,cuda_ipc,sm,self' \
UCX_NET_DEVICES='mlx5_0:1,cuda0-mlx5_0:1' \
MOONCAKE_IB_DEVICE='mlx5_0' \
bash ./run_elastic_ep_allocation_replacement_k8s.sh
```

The default campaign needs three schedulable nodes with two B200-class GPUs and
one RDMA resource per node. Each scenario uses an independent six-rank cluster:

- `m1-tail`
- `m1-non-tail`
- `m2-partial-tail`
- `m2-partial-non-tail`

Use `SCENARIOS=m1-tail,m1-non-tail` for an M1-only run. Reuse the same
`EVIDENCE_DIR` to skip scenarios already recorded as `YES` in `results.tsv`.

The script always prints:

```text
FINAL_VERDICT=YES|NO|INCONCLUSIVE
SUMMARY_PATH=<absolute path>/SUMMARY.md
EVIDENCE_DIR=<absolute path>
```

Julien should share the final verdict and `SUMMARY.md`. A `YES` requires every
selected scenario to reach retained `READY` and reproduce the deterministic
baseline output. Infrastructure or missing evidence produces `INCONCLUSIVE`,
not `NO`.
