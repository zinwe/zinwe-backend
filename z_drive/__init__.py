"""
v1.8 Google Drive (FILE-01, FILE-02, BE-05; spec `_v2/specs/v18.md`, core C47, tasks C36).

The company connects ONE Google account with the `drive.file` scope only (Zinwe sees only the files it saved there).
Tokens are AES-256-GCM encrypted at rest (`crypto.py`, keys from env, never the DB). Every Google call goes through
`google.py` (one HTTP seam, faked in tests). Nothing here is registered in the Django admin.

Modules: `models` (DriveConnection, DriveGrant, DriveRules), `crypto`, `logredact` (the root logging redaction),
`google` (the Google client), `oauth` (connect, callback, finish, disconnect), `tokens` (access token life, revoke
paths, jobs), `folders`, `rules` (upload rules + `decide()`), `status` (DriveStatus, the drive block of `GET {P}`),
`events` (`drive.changed`), `views`.
"""
