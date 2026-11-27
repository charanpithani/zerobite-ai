# ZeroBite AI — Food Waste Reduction Assistant

## Run locally

1. Install Python 3.10 or newer.
2. Open this folder in VS Code.
3. In the terminal run:

   ```bash
   python -m venv .venv
   ```

4. Activate the environment:
   - Windows PowerShell: `.venv\\Scripts\\Activate.ps1`
5. Install dependencies:

   ```bash
   pip install -r requirements.txt
   ```

6. Set a secret key (PowerShell):

   ```powershell
   $env:ZEROBITE_SECRET = [guid]::NewGuid().ToString()
   ```

7. Optional: set a NEW Hugging Face token as an environment variable if you want model-powered chat. Never commit it to GitHub.

   ```powershell
   $env:HF_API_TOKEN = "YOUR_NEW_TOKEN"
   ```

8. Start:

   ```bash
   python app.py
   ```

9. Open http://127.0.0.1:5000

## Deploy on Render

Create a **Web Service** from this GitHub repository.

- Runtime: Python
- Build command: `pip install -r requirements.txt`
- Start command: `gunicorn app:app`

Add environment variables in Render:
- `ZEROBITE_SECRET`: a long random secret value
- `COOKIE_SECURE`: `true`
- `HF_API_TOKEN`: optional NEW Hugging Face token

## Important database limitation

This starter uses SQLite and creates a fresh database automatically. On Render's free instance, local files are ephemeral and may be lost when the instance restarts or redeploys. This is suitable for a quick demonstration, not durable multi-user production storage. For persistent public multi-user use, migrate the data layer to managed PostgreSQL (for example Supabase) before relying on user data.

## Security

The previously embedded Hugging Face token has been removed from this project. Revoke that exposed token and create a new one if needed. Never commit `.env`, API tokens, passwords, or a live database containing personal data.
