-- Qdrant Cloud suspends a free cluster after one week without requests and
-- deletes it four weeks later. render-keepalive (0009) hits /health, which
-- never touches Qdrant, so when the site went quiet after 2026-10-18 the
-- knowledge base was suspended on 2026-10-27 while every uptime check stayed
-- green, and chat answered HTTP 500 from then on. One real search a day keeps
-- the cluster active with six days to spare.
-- Remove with: select cron.unschedule('qdrant-keepalive');
create extension if not exists pg_cron;
select cron.schedule(
  'qdrant-keepalive',
  '17 3 * * *',
  $$select net.http_get(
      url := 'https://nexadesk-api-xx1h.onrender.com/health/knowledge',
      headers := '{"User-Agent": "Mozilla/5.0 (compatible; nexadesk-keepalive)"}'::jsonb,
      timeout_milliseconds := 30000
  )$$
);
