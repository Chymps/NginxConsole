-- 0001_init.sql — the console's own schema. Everything lives in schema nginx_console.
CREATE TABLE users (
  id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  username          text NOT NULL UNIQUE CHECK (username ~ '^[a-z0-9._-]{3,32}$'),
  role              text NOT NULL CHECK (role IN ('operator','admin')),
  password_hash     text,
  totp_secret_enc   bytea,
  totp_enrolled_at  timestamptz,
  totp_last_step    bigint NOT NULL DEFAULT 0,
  invite_hash       text UNIQUE,
  invite_expires_at timestamptz,
  disabled          boolean NOT NULL DEFAULT false,
  failed_count      int NOT NULL DEFAULT 0,
  locked_until      timestamptz,
  created_at        timestamptz NOT NULL DEFAULT now(),
  last_login_at     timestamptz
);

CREATE TABLE sessions (
  id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  user_id       uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  token_hash    text NOT NULL UNIQUE,
  created_at    timestamptz NOT NULL DEFAULT now(),
  last_seen_at  timestamptz NOT NULL DEFAULT now(),
  expires_at    timestamptz NOT NULL,
  stepup_until  timestamptz,
  tz_mode       text NOT NULL DEFAULT 'local' CHECK (tz_mode IN ('local','utc'))
);
CREATE INDEX sessions_user ON sessions(user_id);

CREATE TABLE jobs (
  id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  group_id     uuid NOT NULL,
  source_group uuid,
  host         text NOT NULL,
  user_id      uuid NOT NULL REFERENCES users(id),
  kind         text NOT NULL CHECK (kind IN ('preview','apply')),
  args         jsonb NOT NULL,
  args_hash    text NOT NULL,
  depends_on   uuid REFERENCES jobs(id),
  status       text NOT NULL DEFAULT 'queued'
               CHECK (status IN ('queued','running','succeeded','failed','cancelled')),
  exit_code    int,
  output       text NOT NULL DEFAULT '',
  result       jsonb,
  created_at   timestamptz NOT NULL DEFAULT now(),
  started_at   timestamptz,
  finished_at  timestamptz
);
CREATE UNIQUE INDEX jobs_one_running_per_host ON jobs(host) WHERE status = 'running';
CREATE UNIQUE INDEX jobs_one_apply_per_preview ON jobs(source_group, host)
  WHERE source_group IS NOT NULL;
CREATE INDEX jobs_queue ON jobs(host, status, created_at);
CREATE INDEX jobs_group ON jobs(group_id);

CREATE TABLE host_snapshots (
  host              text PRIMARY KEY,
  taken_at          timestamptz NOT NULL,
  ok                boolean NOT NULL,
  error             text,
  data              jsonb,
  app_version       text,
  config_hash       text,
  refresh_requested boolean NOT NULL DEFAULT false
);

CREATE TABLE audit (
  id       bigserial PRIMARY KEY,
  at       timestamptz NOT NULL DEFAULT now(),
  host     text NOT NULL,
  user_id  uuid REFERENCES users(id) ON DELETE SET NULL,
  username text,
  action   text NOT NULL,
  detail   jsonb NOT NULL DEFAULT '{}',
  ok       boolean NOT NULL
);
CREATE INDEX audit_at ON audit (at DESC);
