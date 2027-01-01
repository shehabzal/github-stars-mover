# copy_stars

Copy starred repositories from an old GitHub account to a new GitHub account using only the Python 3 standard library.

## Features

- **Zero dependencies** (Python 3 standard library only).
- **Preserves star order**: stars the oldest repositories first so your newest stars stay at the top of the new account's list.
- **Idempotent / resumable**: fetches existing stars on the new account first and skips anything already starred. If interrupted (`Ctrl+C`), simply re-run it.
- **Rate-limit friendly**: waits `1.0s` between star requests by default (`--delay`) and automatically backs off on GitHub primary (`X-RateLimit-Reset`) and secondary (`Retry-After` / HTTP 429) rate limits.
- **Safe credential handling**: reads tokens from environment variables (or hidden prompt) and never logs them.

## Token Setup

Create a Personal Access Token on your **new** GitHub account:

- **Classic PAT** (simplest & most reliable): `public_repo` scope (or `repo` if you also want to star private repositories).
- **Fine-grained PAT**: requires **both** of the following (leaving Repository access at "No repositories" causes a `403 Resource not accessible by personal access token` error):
  - **Repository access**: `Public repositories` (read-only) — grants `Metadata: Read-only` on public repos
  - **Account permissions**: `Starring: Read and write`

If you also want to copy stars of **private repositories** from your old account, create a PAT on the **old** account with `repo` (classic) or **Starring: Read-only** (fine-grained) and set `GITHUB_OLD_TOKEN`.

## Usage

### 1. Copy public stars using old username (most common)

```bash
export GITHUB_NEW_TOKEN="github_pat_..."

# Preview what will be starred (in order) without making changes
python3 copy_stars.py --old-user OLD_USERNAME --dry-run

# Copy stars
python3 copy_stars.py --old-user OLD_USERNAME
```

*(Note: when `--old-user` is used, the script automatically authenticates the read requests with `GITHUB_NEW_TOKEN`—or `GITHUB_OLD_TOKEN` if set—so you get the 5,000 req/hr rate limit instead of 60 req/hr.)*

### 2. Copy all stars including private repos from the old account

Omit `--old-user` and set both `GITHUB_OLD_TOKEN` and `GITHUB_NEW_TOKEN`:

```bash
export GITHUB_OLD_TOKEN="github_pat_old_..."
export GITHUB_NEW_TOKEN="github_pat_new_..."

python3 copy_stars.py
```

### Options

| Flag | Default | Description |
| --- | --- | --- |
| `--old-user USERNAME` | *(none)* | Old GitHub username to read public stars from |
| `--dry-run` | `false` | Print repos that would be starred without starring them |
| `--delay SECONDS` | `1.0` | Delay between `PUT` star requests |
| `--max-retries N` | `5` | Max retries on rate-limit or 5xx responses |
| `-v`, `--verbose` | `false` | Enable debug logging |

## Running Tests

```bash
python3 -m unittest discover -v
```
