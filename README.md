# COREX Gate Pass

This branch contains the Gate Pass Blueprint, its shared authentication/database support, and a Gate Pass-only Flask bootstrap. It does not include Hall Booking or Complaints feature modules.

## Run locally

1. Install Python 3.11 or newer.
2. Install dependencies with `python -m pip install -r requirements.txt`.
3. Configure the COREX MongoDB URI, database name, and application secrets in `.env` (see `.env.example`). Do not commit `.env`.
4. Start the app with `python -m flask --app app run --host 127.0.0.1 --port 5002`.
5. Open `http://localhost:5002/gate-pass/` and sign in with a Campus Operations account.

The app's `/api/v1/health` endpoint checks MongoDB connectivity. Startup does not create, seed, or modify Campus Operations users.

Gate Pass permissions remain role-specific: students, faculty, HODs, and admins use the workspace; security has the scan workflow; maintenance and event-coordinator roles are not granted Gate Pass access.
