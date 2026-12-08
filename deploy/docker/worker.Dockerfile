ARG PYTHON_IMAGE
FROM ${PYTHON_IMAGE}
ARG PIP_INDEX_URL=https://pypi.org/simple
ARG OFFLINE_WHEELS=false
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PYTHONPATH=/app/worker \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 TOKENIZERS_PARALLELISM=false \
    HF_HOME=/tmp/huggingface OMP_NUM_THREADS=2 MKL_NUM_THREADS=2 MALLOC_ARENA_MAX=2
WORKDIR /app
COPY worker/requirements.lock /tmp/requirements.lock
RUN --mount=type=bind,source=.runtime/cache/resolved-wheels,target=/wheels \
    if [ "$OFFLINE_WHEELS" = true ]; then \
      pip install --no-cache-dir --no-index --find-links=/wheels --require-hashes -r /tmp/requirements.lock; \
    else \
      pip install --no-cache-dir --require-hashes --index-url "$PIP_INDEX_URL" --extra-index-url https://download.pytorch.org/whl/cpu -r /tmp/requirements.lock; \
    fi
COPY worker ./worker
COPY contracts ./contracts
RUN python -m unittest discover -s worker/tests -v
USER 65532:65532
CMD ["python", "-m", "t2i_worker"]
