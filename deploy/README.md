# Deploying to a $6 DigitalOcean droplet

End state: HTTPS-secured `https://<yourname>-yomie.duckdns.org` running your app, Postgres, and Caddy as Docker containers on one box.

Your hands-on time: ~30 min.

---

## 1. Create a DuckDNS subdomain (2 min, free)

1. Go to https://www.duckdns.org → sign in with Google/GitHub.
2. In the "domains" box, pick a subdomain like `omar-yomie` → click "add domain".
3. Note your **token** (top of page) — you won't need it now but save it.
4. Leave the IP blank for now — we'll fill it in after creating the droplet.

## 2. Create the droplet (5 min)

1. Sign up at https://digitalocean.com (use a referral link for $200 credit if you can find one).
2. **Create → Droplets**.
3. **Image**: Ubuntu 24.04 LTS x64.
4. **Plan**: Basic → Regular → **$6/mo** (1 GB RAM, 1 vCPU, 25 GB SSD).
5. **Region**: nearest to you (NYC1/NYC3 for east coast).
6. **Authentication**: SSH key. Click "New SSH Key", paste your `~/.ssh/id_ed25519.pub` (or generate one with `ssh-keygen -t ed25519` first).
7. **Hostname**: `yomie`.
8. Click **Create Droplet**. Wait ~30 sec.
9. Copy the droplet's **public IPv4 address**.

## 3. Point DuckDNS at the droplet (1 min)

Back on duckdns.org, paste the droplet IP into your subdomain's IP field → click "update ip".
Verify: `ping omar-yomie.duckdns.org` should resolve to your droplet IP.

## 4. SSH in (1 min)

```bash
ssh root@<droplet-ip>
```

Accept the host key fingerprint.

## 5. Clone the repo (1 min)

```bash
apt-get update && apt-get install -y git
cd /root
git clone https://github.com/omarshayan/yomie.git nihongo
cd nihongo
```

If the repo is private, you have two choices:
- **Easier**: make it temporarily public, clone, make it private again.
- **Cleaner**: add a deploy key. `ssh-keygen -t ed25519 -f /root/.ssh/yomie_deploy -N ""`, paste the `.pub` to GitHub → Repo Settings → Deploy keys, then `git clone git@github.com:omarshayan/yomie.git nihongo`.

## 6. Create `.env` (5 min)

```bash
cd /root/nihongo
nano .env
```

Paste the template from `deploy/env.example` and fill in each value:

- `DOMAIN` → `omar-yomie.duckdns.org` (whatever you picked)
- `POSTGRES_PASSWORD` → generate: `openssl rand -base64 24`
- `ANTHROPIC_API_KEY` → from your local `.env`
- `APP_PASSWORD` → generate: `openssl rand -base64 16` (save this somewhere!)
- `SESSION_SECRET` → generate: `openssl rand -base64 32`
- `GOOGLE_CREDS_JSON` → see below

### Pasting `GOOGLE_CREDS_JSON`

Easiest: on your **local Mac**, run:

```bash
cat /Users/omar/nihongo/google-credentials.json | tr -d '\n' | pbcopy
```

That copies the JSON as a single line. Then in nano on the droplet, paste after `GOOGLE_CREDS_JSON=` (no quotes needed).

Save: `Ctrl+O`, `Enter`, `Ctrl+X`.

## 7. Run the bootstrap (5 min)

```bash
bash deploy/bootstrap.sh
```

This installs Docker, sets up the firewall, builds the app image, and starts everything.

Watch the logs:
```bash
docker compose logs -f
```

You should see Postgres start, then the app start, then Caddy log "certificate obtained successfully".

## 8. Migrate your Railway DB into the droplet (10 min)

Back on your **local Mac**, with your Railway DB reachable:

```bash
cd /Users/omar/nihongo

# Dump (uses your local .env DATABASE_URL)
source .venv/bin/activate
pg_dump "$(grep ^DATABASE_URL .env | cut -d= -f2-)" --no-owner --no-acl > yomie.sql
```

Copy the dump to the droplet:
```bash
scp yomie.sql root@<droplet-ip>:/root/nihongo/
```

On the droplet:
```bash
cd /root/nihongo
docker compose exec -T postgres psql -U yomie -d yomie < yomie.sql
```

## 9. Visit your site

Open `https://omar-yomie.duckdns.org` → log in with your `APP_PASSWORD` → done.

---

## Updating later

```bash
ssh root@<droplet-ip>
cd /root/nihongo
git pull
docker compose up -d --build
```

## Backups

A nightly cron-job that dumps Postgres to /root/backups:

```bash
mkdir -p /root/backups
crontab -e
# Add this line:
0 4 * * * cd /root/nihongo && docker compose exec -T postgres pg_dump -U yomie yomie | gzip > /root/backups/yomie-$(date +\%Y\%m\%d).sql.gz && find /root/backups -mtime +14 -delete
```
