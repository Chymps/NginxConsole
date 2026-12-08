-- 0003_invite_token.sql — keep the invite token so an admin can show the link again.
--
-- Only the SHA-256 hash is used to accept an invite; the encrypted token exists so the Users page
-- can display the same link until the invite is confirmed. It is sealed with the app's Fernet key,
-- and cleared when the invite is consumed (or replaced by Reset Access).
ALTER TABLE users ADD COLUMN invite_token_enc bytea;
