# ---- Base image with GIS libraries ----
FROM carrycat/gis:latest

# Install Python + required runtime GIS libs
RUN rm -rf /var/cache/apt/archives/* /var/lib/apt/lists/* && \
    apt-get update && apt-get install -y --no-install-recommends \
    python3 \
    libdeflate0 liblerc4 libwebp7 libgeos-c1v5 \
    && rm -rf /var/lib/apt/lists/*

# Copy the uv binary directly from the official image
COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# Configure uv + GIS library paths
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/usr/local \
    GDAL_LIBRARY_PATH=/usr/lib/libgdal.so \
    GEOS_LIBRARY_PATH=/usr/lib/libgeos_c.so \
    PROJ_LIB=/usr/share/proj \
    PYTHONUNBUFFERED=1

# Install dependencies first (cached unless pyproject.toml or uv.lock changes)
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-install-project --no-dev

# Copy application code
COPY . .

# Fix Windows line endings on entrypoint.sh and make it executable
RUN sed -i 's/\r$//' /app/entrypoint.sh && chmod +x /app/entrypoint.sh

ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["daphne", "-b", "0.0.0.0", "-p", "8000", "core.asgi:application"]
