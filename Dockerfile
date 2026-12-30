# Smithery container build — installs the soccerai-mcp stdio server from
# this directory's source. The start command comes from smithery.yaml's
# commandFunction (`soccerai-mcp`), so no CMD is declared here.
FROM python:3.11-slim
WORKDIR /mcp
COPY . /mcp
RUN pip install --no-cache-dir .
