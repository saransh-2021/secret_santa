FROM node:26.5.0-bookworm-slim AS frontend-build
WORKDIR /build/frontend
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build
RUN node --input-type=module -e \
    "import { paths } from './src/app/router.js'; import { pages } from './src/features/organizer/routes.js'; process.stdout.write(JSON.stringify({public: paths, organizer: Object.values(pages)}))" \
    > /build/routes.json

FROM python:3.13.14-slim-bookworm AS python-build
WORKDIR /build
COPY pyproject.toml cli.py ./
COPY backend/ backend/
COPY legacy/ legacy/
RUN pip wheel --no-cache-dir --wheel-dir /wheelhouse .

FROM python:3.13.14-slim-bookworm
ENV PORT=8080 PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get -o Acquire::http::Timeout=30 update \
    && apt-get -o Acquire::http::Timeout=30 install -y --no-install-recommends nginx \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --user-group --no-create-home portal
RUN --mount=type=bind,from=python-build,source=/wheelhouse,target=/wheelhouse \
    pip install --no-cache-dir --no-index --find-links=/wheelhouse secret-santa-platform
COPY --from=frontend-build /build/frontend/dist/ /srv/portal/
COPY --from=frontend-build /build/routes.json /opt/portal/routes.json
COPY docker/ /opt/portal/
WORKDIR /opt/portal
USER portal
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen('http://127.0.0.1:' + os.environ['PORT'] + '/health', timeout=2).close()"]
ENTRYPOINT ["/bin/bash", "/opt/portal/entrypoint.sh"]