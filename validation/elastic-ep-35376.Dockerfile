# syntax=docker/dockerfile:1.7
# check=skip=InvalidBaseImagePlatform

# Linux/AMD64 validation chain. Every FROM supplied to a publishing workflow
# must be an immutable registry reference containing @sha256:.
ARG BASE_IMAGE
ARG FOUNDATION_IMAGE

FROM ${BASE_IMAGE} AS foundation

ARG BASE_IMAGE_DIGEST
ARG FOUNDATION_SPEC_REVISION

ENV SGLANG_35376_BASE_IMAGE_DIGEST=${BASE_IMAGE_DIGEST} \
    SGLANG_35376_FOUNDATION_SPEC_REVISION=${FOUNDATION_SPEC_REVISION}

LABEL org.opencontainers.image.title="SGLang Elastic EP #35376 validation foundation" \
      org.opencontainers.image.description="Digest-pinned SGLang runtime compatibility-checked for allocation recovery validation" \
      org.opencontainers.image.base.digest=${BASE_IMAGE_DIGEST} \
      org.opencontainers.image.revision=${FOUNDATION_SPEC_REVISION} \
      org.opencontainers.image.source="https://github.com/tryambak2019/sglang"

USER root
COPY validation/probe_elastic_ep_35376.py /usr/local/bin/probe-elastic-ep-35376
RUN chmod 0755 /usr/local/bin/probe-elastic-ep-35376 && \
    python /usr/local/bin/probe-elastic-ep-35376 \
      --allow-no-gpu \
      --output /opt/elastic-ep-35376-foundation-probe.json

# Candidate source acquisition is intentionally downstream of the reusable
# foundation. A Python-only commit invalidates this stage, never the foundation.
FROM ${FOUNDATION_IMAGE} AS candidate-source

ARG CANDIDATE_REPOSITORY=tryambak2019/sglang
ARG CANDIDATE_COMMIT
ARG CANDIDATE_ARCHIVE_SHA256
ARG CANDIDATE_MILESTONE

USER root
RUN set -eux; \
    test -n "${CANDIDATE_COMMIT}"; \
    test -n "${CANDIDATE_ARCHIVE_SHA256}"; \
    case "${CANDIDATE_MILESTONE}" in m1|m2) ;; *) exit 1 ;; esac; \
    rm -rf /opt/candidate-source; \
    mkdir -p /opt/candidate-source; \
    archive=/tmp/sglang-candidate.tar.gz; \
    curl -fL --retry 3 --connect-timeout 15 --max-time 300 \
      -o "${archive}" \
      "https://github.com/${CANDIDATE_REPOSITORY}/archive/${CANDIDATE_COMMIT}.tar.gz"; \
    echo "${CANDIDATE_ARCHIVE_SHA256}  ${archive}" | sha256sum -c -; \
    tar -xzf "${archive}" --strip-components=1 -C /opt/candidate-source; \
    printf '%s\n' "${CANDIDATE_COMMIT}" > /opt/candidate-source/.candidate-head; \
    printf '%s\n' "${CANDIDATE_MILESTONE}" > /opt/candidate-source/.candidate-milestone

FROM ${FOUNDATION_IMAGE} AS candidate

ARG FOUNDATION_IMAGE
ARG FOUNDATION_IMAGE_DIGEST
ARG CANDIDATE_COMMIT
ARG CANDIDATE_MILESTONE
ARG MILESTONE_1_COMMIT=790590829c8e26ca9c1e9223b1717145905d4bdc

ENV PYTHONPATH=/opt/candidate-source/python \
    SGLANG_35376_FOUNDATION_IMAGE_DIGEST=${FOUNDATION_IMAGE_DIGEST} \
    SGLANG_35376_CANDIDATE_COMMIT=${CANDIDATE_COMMIT} \
    SGLANG_35376_CANDIDATE_MILESTONE=${CANDIDATE_MILESTONE} \
    SGLANG_35376_MILESTONE_1_COMMIT=${MILESTONE_1_COMMIT}

LABEL org.opencontainers.image.title="SGLang Elastic EP #35376 candidate" \
      org.opencontainers.image.description="Immutable revised M1 source overlay for allocation-atomic Elastic EP recovery validation" \
      org.opencontainers.image.revision=${CANDIDATE_COMMIT} \
      ai.sglang.elastic-ep.milestone=${CANDIDATE_MILESTONE} \
      ai.sglang.elastic-ep.milestone-1.revision=${MILESTONE_1_COMMIT} \
      ai.sglang.foundation.image=${FOUNDATION_IMAGE} \
      ai.sglang.foundation.digest=${FOUNDATION_IMAGE_DIGEST} \
      org.opencontainers.image.source="https://github.com/tryambak2019/sglang"

USER root
RUN rm -rf /opt/candidate-source
COPY --from=candidate-source /opt/candidate-source/ /opt/candidate-source/
COPY validation/probe_elastic_ep_35376.py /usr/local/bin/probe-elastic-ep-35376
COPY validation/inject_partial_gpu_rank_failure.py /usr/local/bin/inject-partial-gpu-rank-failure

RUN set -eux; \
    treecore_dir=/opt/candidate-source/python/sglang/srt/mem_cache/rust_tree_core; \
    treecore_ext="$(find /sgl-workspace/sglang/python/sglang/srt/mem_cache/rust_tree_core \
      -maxdepth 1 -type f -name 'mem_cache*.so' -print -quit)"; \
    test -n "${treecore_ext}"; \
    cp "${treecore_ext}" "${treecore_dir}/"; \
    chmod 0755 /usr/local/bin/inject-partial-gpu-rank-failure; \
    test "$(cat /opt/candidate-source/.candidate-head)" = "${CANDIDATE_COMMIT}"; \
    test "$(cat /opt/candidate-source/.candidate-milestone)" = "${CANDIDATE_MILESTONE}"; \
    python -c 'import pathlib, sglang; p=pathlib.Path(sglang.__file__).resolve(); root=pathlib.Path("/opt/candidate-source/python").resolve(); assert root in p.parents, p; print(p)'; \
    python /usr/local/bin/probe-elastic-ep-35376 \
      --allow-no-gpu \
      --expected-candidate "${CANDIDATE_COMMIT}" \
      --expected-milestone "${CANDIDATE_MILESTONE}" \
      --output /opt/elastic-ep-35376-candidate-probe.json; \
    PYTHONPATH=/opt/candidate-source/python python -m pytest -p no:cacheprovider \
      /opt/candidate-source/test/registered/unit/elastic_ep/test_allocation_recovery_contract.py \
      /opt/candidate-source/test/registered/unit/elastic_ep/test_allocation_runtime_topology.py \
      /opt/candidate-source/test/registered/unit/elastic_ep/test_allocation_recovery_store.py \
      /opt/candidate-source/test/registered/unit/elastic_ep/test_fan_out_straggler.py \
      -q; \
    if [ "${CANDIDATE_MILESTONE}" = m1 ] || [ "${CANDIDATE_MILESTONE}" = m2 ]; then \
      PYTHONPATH=/opt/candidate-source/python python -m pytest -p no:cacheprovider \
        /opt/candidate-source/test/registered/unit/elastic_ep/test_allocation_replacement_plan.py \
        -q; \
    fi
