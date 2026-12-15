# MagnifyData web UI (`ui/`)

Since the web UI is part of the backend folder and runs in the
SAME container (`byod_app`, one image). It was a separate project (`BYOD_UI`,
decision #3) until then.

- `app.py` -- the Flask app (all pages and actions). The container serves it with gunicorn
  (`docker/start_web.sh`) on http://localhost:5000; `python ui/app.py` starts Flask's
  development server -- your own machine only (also what `BYOD_UI_DEBUG=true` gives in the container).
  It needs `SECRET_KEY` (at least 32 random characters) in `.env` -- without it the app stops at start and
  says how to make one.
- `auth.py` -- sign-in, and the first administrator:
  `docker compose exec app python ui/auth.py create-admin you@example.com`
- `templates/` -- the pages.
- `tests/` -- the UI's test suite (run from the backend folder: `python -m pytest ui/tests`).

The UI imports the backend modules directly; it finds them as the folder above
`ui/` (`BYOD_BACKEND_PATH` still overrides it, for tests against another copy).
Settings and secrets come from the backend folder's `.env` (see `.env.example`).
