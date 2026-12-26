# Running megaspeed as a user service

The unit is a **user** unit: it runs as you, starts at boot when linger is on,
and needs no root. The repository and its `.venv` are referenced with `%h`; the
store paths, tenant name and port live in `~/.config/megaspeed/env`, outside the
repo, so no real store or tenant name is committed.

## Build the analysis engine (required)

The service refuses to import without the Rust extension, and the extension
links DuckDB 2.0 (the store's storage format). A fresh checkout therefore needs
two things before its first start:

```bash
# once per checkout/machine: DuckDB 2.0 into <repo>/duckdb (the build default)
bash rust/msp-insights/tools/fetch-duckdb.sh

# build the extension and install it into the venv's platlib
cd rust/msp-insights-py && ./build.sh
```

`build.sh` defaults `MSP_DUCKDB_DIR` to `<repo>/duckdb` and the interpreter to
`<repo>/.venv/bin/python`; override with `MSP_DUCKDB_DIR` /
`MSP_SERVICE_PYTHON`. `cargo test --release` uses the same default, so a
checkout that has run the fetch script needs no environment for either.

The engine bakes its git SHA, dirty flag and build time into the module, and the
server compares them with the checkout at import. **The deployment gate is
`/api/meta`**:

```bash
curl -s http://127.0.0.1:8766/api/meta | python -c \
  'import json,sys; e=json.load(sys.stdin)["engine"]; print(e["match"], e["problems"])'
# -> True []
```

`problems: []` is the pass. Anything else names what is wrong — the module was
built from another commit, from a dirty tree, or (the dev case) a Rust source
was edited after the build and the module was not rebuilt.

`deploy/megaspeed.service` sets `MEGASPEED_STRICT_ENGINE=1`, so the service
**refuses to start** on any of those problems instead of serving a mismatched
engine. Put that line in `~/.config/megaspeed/env` too if you run the server
outside the unit (or to keep it explicit in the env file); without it a
mismatch is only a warning.

## Install

```bash
mkdir -p ~/.config/systemd/user ~/.config/megaspeed

cp deploy/megaspeed.service ~/.config/systemd/user/megaspeed.service

cat > ~/.config/megaspeed/env <<'EOF'
# One tenant store per directory; the server serves them all.
MEGASPEED_TENANTS_DIR=/path/to/tenants
MEGASPEED_DB=/path/to/tenants/<tenant>.duckdb
MEGASPEED_TENANT=<tenant>
MEGASPEED_SHOT_DIR=/path/to/tenants/shots
# Fail startup when the installed engine is not this checkout (recommended;
# the unit already sets it — keep it explicit for manual runs too).
MEGASPEED_STRICT_ENGINE=1
# MEGASPEED_PORT=8766
# MEGASPEED_HOST=127.0.0.1
EOF
chmod 600 ~/.config/megaspeed/env
mkdir -p "$(sed -n 's/^MEGASPEED_SHOT_DIR=//p' ~/.config/megaspeed/env)"

systemctl --user daemon-reload
systemctl --user enable --now megaspeed
systemctl --user status megaspeed --no-pager
journalctl --user -u megaspeed -f
```

Stop a manually started server first if it holds the port
(`fuser -k 8766/tcp`).

## Boot

User services start at boot only with linger:

```bash
loginctl show-user "$USER" -p Linger     # want Linger=yes
loginctl enable-linger "$USER"           # if it is not
```

## Update

The unit runs the working tree, not an installed copy. A reset changes the Rust
sources, so rebuild the extension in the same step — with
`MEGASPEED_STRICT_ENGINE=1` a mismatch now refuses to start, and even without it
`/api/meta.engine.problems` names the stale artefact:

```bash
git -C ~/dev/megaspeed fetch origin
git -C ~/dev/megaspeed reset --hard origin/main   # this clone's history was rewritten once
( cd ~/dev/megaspeed/rust/msp-insights-py && ./build.sh )
systemctl --user restart megaspeed
curl -s http://127.0.0.1:8766/api/meta | python -c \
  'import json,sys; e=json.load(sys.stdin)["engine"]; print(e["match"], e["problems"])'
```

## Hardening (optional)

If you want the repo and home read-only for the process, add to the unit and
restart:

```ini
ProtectSystem=full
ProtectHome=read-only
ReadWritePaths=/path/to/tenants
```

`ReadWritePaths` must name the store directory, because the policy-lab cache
writes under `<tenants-dir>/.cache/` (prd/77).

## System unit instead

Copy the unit to `/etc/systemd/system/`, add `User=<you>` under `[Service]`,
replace `%h` with the absolute home path, and use `systemctl` (not
`systemctl --user`). The environment file then needs an absolute path too.

## Check

```bash
curl -s http://127.0.0.1:8766/api/meta
curl -s http://127.0.0.1:8766/api/tenants
```
