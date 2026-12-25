# The image octo uses for two jobs: the browser that uses your app, and the
# sandbox where the fixer reads and edits its source. Build it once:
#   docker build -t octo-tools:1 -f deploy/tools.Dockerfile deploy
# The Playwright version must match the base image's tag.
FROM mcr.microsoft.com/playwright/python:v1.66.1-noble
RUN pip install --no-cache-dir --break-system-packages playwright==1.66.1
