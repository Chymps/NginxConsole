-- 0002_acme_registrations.sql — acme-dns registrations, shared across hosts.
--
-- A registration is an account at the acme-dns service: the credentials + the fulldomain the
-- _acme-challenge CNAME must point at. There is one registration per name for the *cluster*, not
-- one per host — registering twice gives two different targets, and DNS can only hold one. The
-- payload is sealed with the app's Fernet key, so the database never holds it in the clear; a host
-- that is not the one that made the call reads it, decrypts it and pipes it to `register --adopt`
-- over stdin.
CREATE TABLE acme_registrations (
  name        text PRIMARY KEY,
  payload_enc bytea NOT NULL,
  created_by  uuid REFERENCES users(id) ON DELETE SET NULL,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);

-- `adopt` is a job that only writes registrations.json from the shared row above: it must be
-- distinguishable from the two change phases.
ALTER TABLE jobs DROP CONSTRAINT jobs_kind_check;
ALTER TABLE jobs ADD CONSTRAINT jobs_kind_check CHECK (kind IN ('preview','apply','adopt'));
