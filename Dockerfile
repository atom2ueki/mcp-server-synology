# Dockerfile for Synology MCP Server
FROM python:3.13-slim

# Set working directory
WORKDIR /app

# No build dependencies are installed. Every dependency in pyproject.toml
# (filelock, pycryptodome, requests, mcp, python-dotenv, websockets) ships a
# manylinux wheel for linux/amd64 and linux/arm64 on CPython 3.13, so nothing
# compiles here and a compiler in the runtime image would only widen its attack
# surface. Verified by building this image with the apt block removed on both
# platforms: pycryptodome's C extension loads and AES round-trips without gcc.
# Keep it that way -- if a dependency ever needs compiling, use a builder stage
# and copy the wheel in, rather than installing gcc here.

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