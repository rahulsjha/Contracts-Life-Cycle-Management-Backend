-- Database bootstrap for local development.
--
-- docker-compose.yml mounts this file into /docker-entrypoint-initdb.d/, so it
-- runs exactly once: on the first initialisation of the postgres_data volume.
-- To re-run it, drop the volume (docker compose down -v) and bring the stack up
-- again.

-- Trigram matching. Required by search.SearchIndexModel, which declares
--   GinIndex(fields=['title'], name='search_title_trgm_gin',
--            opclasses=['gin_trgm_ops'])
-- Migrations fail with "operator class gin_trgm_ops does not exist" without it.
CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- UUID generation helpers. The models default to Python-side uuid.uuid4, so
-- this is not strictly required, but it is cheap and commonly assumed present.
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

-- pgvector is optional here. SearchIndexModel.embedding is a JSONField, not a
-- VectorField, so no migration depends on it. Attempt the extension anyway for
-- forward-compatibility, but swallow the error: the stock postgres:16-alpine
-- image does not ship pgvector, and an uncaught failure in an init script
-- aborts database initialisation entirely.
DO $$
BEGIN
    CREATE EXTENSION IF NOT EXISTS vector;
    RAISE NOTICE 'pgvector enabled.';
EXCEPTION
    WHEN OTHERS THEN
        RAISE NOTICE 'pgvector unavailable in this image; skipping (not required).';
END
$$;
