"""v1.7 BE-01: the live updates channel (contract `core.md` §3). Django side: outbox, switches, ticket; `app.py` is
the raw-ASGI socket process (`uvicorn z_live.app:app --workers 1`)."""
