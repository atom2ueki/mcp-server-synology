# Dockerfile for Synology MCP Server
FROM python:3.13-slim

# Set working directory
WORKDIR /app

# No build dependencies are installed, so no compiler and no development
# headers ship in the runtime image. Nothing here compiles: every package pip
# resolves -- direct and transitive -- comes from a prebuilt wheel on both
# published platforms (linux/amd64, linux/arm64), including the upstream-
# compiled ones. That is a property of the resolver's output, not of a list
# kept here: naming the packages in a comment was tried and the list drifted
# wrong three times while remaining true. What is true is the build, and
# docker-ci.yml rebuilds both platforms and asserts the image has no compiler
# and no dev headers on anything this file copies.
#
# If a dependency ever does need compiling, use a builder stage and copy the
# wheel into the runtime stage. Do not install gcc here: it pulls in
# libc6-dev and linux-libc-dev, and the latter carried all three CRITICAL
# findings in the Trivy scan of 1.9.0.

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
