# Modark Hosting (MVP)

Arabic Discord bot hosting manager with:
- `/paid @member` admin command and template picker
- customer setup link (HTTPS dashboard) to submit bot token + guild ID
- encrypted token storage in PostgreSQL
- customer `/mybots` control buttons
- custom subscription duration stored per order
- owner-managed template catalog
- `/panel` (admin): posts the subscription panel image with two buttons (اشتراكاتك / تعديل)

## Important deployment limitation

This MVP runs customer bot processes as child processes of the same Render Web Service.
It is suitable only for a small, trusted pilot using reviewed templates. It is **not**
a hardened multi-tenant hosting platform: processes share the service container and
resource limits. Do not accept arbitrary customer code or uploaded scripts. For a
commercial launch, move each customer bot into a separate isolated service/container
with CPU/RAM quotas and a job queue. Render may restart or redeploy the web service,
which stops child processes; the supervisor restarts instances marked as running.

## Deploy

1. Push this folder to a private GitHub repository.
2. In Render choose **New > Blueprint** and select the repository.
3. Set the secret environment variables:
   - `DISCORD_TOKEN`: token for the manager Discord bot.
   - `ADMIN_USER_IDS`: comma-separated numeric Discord user IDs allowed to run `/paid`.
   - `ADMIN_PANEL_PASSWORD`: strong random dashboard password.
   - `TOKEN_ENCRYPTION_KEY`: Fernet key (generate with `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`).
   - `DASHBOARD_URL`: the deployed Render HTTPS URL.
4. Deploy. The Blueprint creates a PostgreSQL database.
5. Invite the manager bot with `bot` and `applications.commands` scopes and permissions to send messages and use application commands.
6. Visit `/admin` and sign in with `ADMIN_PANEL_PASSWORD`.

## Shop workflow

1. Add reviewed bot templates under `templates/<slug>/main.py`.
2. Add their metadata to `templates/catalog.json`.
3. Commit and push; Render redeploys.
4. Admin runs `/paid @customer days:30`, selects a template. Set any duration from 1 to 365 days.
5. Customer receives a one-time HTTPS setup link by DM.
6. Customer enters their own bot token and target Guild ID. The token is encrypted at rest.
7. Customer uses `/mybots` to start/stop their instance.

## Custom subscription duration

Subscription duration is chosen by the admin in `/paid` using the `days` option (1–365 days). The selected duration is stored per order.

## Safety / operations

- Never commit tokens, `.env`, or encryption keys to GitHub.
- Use a private repository.
- Keep templates reviewed and owner-controlled.
- Use a separate Discord application/bot token per customer.
- Rotate a token immediately if exposed.
- Configure Discord bot intents required by each template in the Developer Portal.
- This project does not generate Nitro, bypass Discord limits, or use user-account tokens.
