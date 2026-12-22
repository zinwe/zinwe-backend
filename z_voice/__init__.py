"""
z_voice (v1.9 BE-09, VOICE-02; specs/v19.md §8, §11): cloud voice to text and the AI minutes ledger.

- `models`: `AiUsageMonth` (one row per company and calendar month in the company's work time zone: used and staff
  extra seconds), `AiUsageEvent` (one row per call: seconds, provider, status, an error code; never audio or text),
  `AiVoiceSettings` (the owner's "AI voice for members" switch).
- `ledger`: the month, the limit (`Plan.ai_voice_minutes` x 60 + staff extra), reserve before the provider call and
  settle after it, under the month row's lock.
- `providers`: one small interface (`base.Transcriber`), the Google Speech-to-Text v2 REST provider (`google`, env
  names only, never a key in code) and a fake for tests and local runs (`fake`).
- `views`: `POST /api/voice/transcribe/`, `GET /api/voice/usage/`, `GET`/`PATCH /api/voice/settings/`.
- `staff_views`: `/api/admin/ai-voice/…` (numbers only, never text).

Privacy (§8.6, S9): audio stays in memory and is dropped after the provider call; the transcript goes back to the
caller only. Nothing here logs or stores either.
"""
