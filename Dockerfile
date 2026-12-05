# Dockerfile for Synology MCP Server
FROM python:3.13-slim

# Set working directory
WORKDIR /app

# No build dependencies are installed, so no compiler and no development
# headers ship in the runtime image. Nothing here compiles: pip resolves
# prebuilt wheels on both published platforms. The upstream-compiled packages
# are pycryptodome, plus transitively pydantic-core, rpds-py and cryptography
# (via mcp -> pyjwt[crypto]); each publishes cp313 or cp39-abi3 manylinux
# wheels for linux/amd64 and linux/arm64, so none of them builds in this
# layer. Most direct dependencies are pure Python; `websockets` is the
# exception and is covered by the same rule.
#
# If a dependency ever does need compiling, use a builder stage and copy the
# wheel into the runtime stage. Do not install gcc here: it pulls in
# libc6-dev and linux-libc-dev, and the latter carried all three CRITICAL
# findings in the Trivy scan of 1.9.0.
#
# .github/workflows/docker-ci.yml builds both platforms and asserts the image
# has no compiler and no dev headers, so a later edit cannot reintroduce them
# unnoticed. It runs when the Dockerfile or anything it copies changes; it does
# not watch for a re-tagged base image.

# Install the project and its dependencies from pyproject.toml (single source
# of truth). mcp>=2.0.0 ships starlette, uvicorn, and sse-starlette, so one
# install covers both stdio and Streamable HTTP transports.
COPY pyproject.toml ./
COPY src/ ./src/
RUN pip install --no-cache-dir .

# Copy entry point
COPY main.py .

# NOTE: .env is deliberately NOT copied. It is the file the README tells you to
# put SYNOLOGY_PASSWORD in, and baking it into a layer hands that password to
# anyone who can pull the image -- `docker history` is enough, and deleting the
# file in a later layer does not remove it.
#
# Configuration is supplied at RUN time instead, by one of:
#   - docker-compose.yml: `env_file: .env` (optional), or its `environment:`
#   - docker-compose.http.yml: `environment:`, with credentials listed there
#   - a plain `docker run -e SYNOLOGY_PASSWORD=...`
#   - the read-only ~/.config/synology-mcp mount, holding settings.json
# .dockerignore also excludes .env, so an accidental `COPY . .` cannot
# reintroduce it.

# Create logs directory
RUN mkdir -p logs

# Create non-root user for security
RUN useradd -m -u 1000 mcpuser && chown -R mcpuser:mcpuser /app
USER mcpuser

# Set environment variables for MCP
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

# Default command - supports both stdio (Claude/Cursor) and WebSocket (Xiaozhi) modes
# Mode is controlled by ENABLE_XIAOZHI environment variable
CMD ["python", "main.py"]
