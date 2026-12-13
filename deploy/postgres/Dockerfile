# PostgreSQL 17 + pgvector with this project's init script baked in.
# Baked into the image rather than bind-mounted so that `docker compose up` also works against a
# remote Docker host (DOCKER_HOST=ssh://... or a docker context): bind mounts resolve on the
# server, where the repository does not exist.
ARG PGVECTOR_IMAGE=pgvector/pgvector:1.0.0-pg17@sha256:5b07d56d9dff59b4dcfa6bb385f1870c9c4a2f30389bab4444e8d361e0739061
FROM ${PGVECTOR_IMAGE}
COPY --chmod=0755 init/ /docker-entrypoint-initdb.d/
