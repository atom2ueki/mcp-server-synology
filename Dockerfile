# Dockerfile for Synology MCP Server
#
# The base image is pinned to a full version tag and digest on purpose. The tag
# pins the Python patch (3.13.18): Dependabot (.github/dependabot.yml, docker
# ecosystem) ignores newer minors, so each new 3.13.x release -- new tag, new
# digest -- arrives as a PR, and docker-ci.yml builds, scans and smoke-tests it.
# The digest pins the build exactly. A rebuild of the SAME tag (a Debian
# security update without a new Python patch) may or may not raise a Dependabot
# PR; dependabot-core can treat an unchanged tag as up to date.
# base-image-drift.yml checks the pin against the registry weekly and fails
# when it has drifted; that workflow's header explains why it only reports.
FROM python:3.13.18-slim@sha256:608ead88b4be5e5f73e861b3fc7cc07076c9565a907051140a252e4d7be36534

# Set working directory
WORKDIR /app

# No build dependencies are installed, so no compiler (gcc/cc) and no Debian
# build packages (libc6-dev/linux-libc-dev) ship in the runtime image. Python's
# own C headers come from the base image and are still here; this is about what
# apt would add.
#
# Nothing here compiles: every package pip resolves, direct and transitive,
# comes from a prebuilt wheel on both published platforms (linux/amd64,
# linux/arm64), including the upstream-compiled ones. That is a property of the
# resolver's output, not of a list kept in this comment -- an enumeration of the
# compiled packages was written three times and was wrong every time, while the
# build itself succeeded every time.
#
# The enforcement is docker-ci.yml: it rebuilds both platforms whenever this
# file or anything it copies changes, and asserts the amd64 image has no
# compiler and no build packages.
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
# /app/data holds API keys and encrypted NAS accounts; a named volume mounted
# there takes over this ownership and mode.
RUN useradd -m -u 1000 mcpuser && mkdir -m 700 data && chown -R mcpuser:mcpuser /app
USER mcpuser

# Set environment variables for MCP
ENV PYTHONUNBUFFERED=1
ENV PYTHONPATH=/app

# Default command - supports both stdio (Claude/Cursor) and WebSocket (Xiaozhi) modes
# Mode is controlled by ENABLE_XIAOZHI environment variable
CMD ["python", "main.py"]
