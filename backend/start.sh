#!/bin/sh
# Run pending DB migrations, then start the API server.
# Using a script file (instead of a "sh -c '...&&...'" command typed into a
# host's dashboard) avoids quoting/parsing issues some platforms have with
# shell operators in a single command-line field.
set -e

# MIGRATIONS, AND WHY THE BRANCH CHECK IS SEPARATE
# ------------------------------------------------
# `alembic upgrade head` fails outright when the migration history has more
# than one head, which happens whenever two branches add a migration from
# the same parent. With `set -e` that exits the script, Docker restarts the
# container, and it fails again - a crash loop that takes the whole API
# down.
#
# That is exactly what happened on 1 December 2026: one migration branched
# from an older parent, `upgrade head` refused to guess, and the backend
# restarted every few seconds until the offending file was removed. The
# site was down for twenty minutes for what was really a "this deploy is
# not ready" condition.
#
# A migration branch should stop THE DEPLOY, not the service. So the heads
# are counted first and the failure is reported in words a person can act
# on, without the container entering a restart loop over it.
echo "Checking migration history..."
HEAD_COUNT="$(alembic heads 2>/dev/null | grep -c '(head)' || true)"

if [ "${HEAD_COUNT:-0}" -gt 1 ]; then
    echo "----------------------------------------------------------------"
    echo "REFUSING TO START: the migration history has $HEAD_COUNT heads."
    echo ""
    alembic heads 2>/dev/null || true
    echo ""
    echo "Two migrations share a parent, so there is no single 'latest' to"
    echo "upgrade to. This is a packaging problem, not a database problem:"
    echo "the database is untouched and the previous image still works."
    echo ""
    echo "Fix it by re-pointing the newer migration's down_revision at the"
    echo "real head, or by adding a merge revision:"
    echo "    alembic merge -m 'merge heads' <rev1> <rev2>"
    echo ""
    echo "Do NOT 'alembic upgrade heads' (plural) to get past this - that"
    echo "applies both branches in an arbitrary order."
    echo "----------------------------------------------------------------"
    # Sleep before exiting so the restart loop is slow and legible in the
    # logs rather than thousands of identical lines per minute.
    sleep 30
    exit 1
fi

echo "Running database migrations..."
alembic upgrade head

echo "Starting server..."

# WORKERS
# -------
# One worker leaves half of a 2-core box idle. Measured on 2 vCPU / 8 GB
# (a Hostinger KVM 2), a second worker raised the heaviest endpoint from
# ~52 to ~80 requests/second and cut its p50 latency roughly in half.
#
# Default 2, because that is the box this is being deployed on and because
# each worker opens its own database pool (10 + 20 overflow). Four workers on
# two cores would ask Postgres for up to 120 connections while contending for
# the same two cores - slower AND closer to max_connections.
#
# Override with UVICORN_WORKERS if the machine is bigger. A rough rule: one
# per core, and check that workers x 30 stays under Postgres max_connections.
#
# NOTE: the stale-location sweep in app/main.py runs once per worker, so it
# fires N times per interval. It is an idempotent UPDATE, so this is wasteful
# rather than wrong - but if that loop ever grows teeth, move it into the
# `scheduler` service, which is a single process by design.
WORKERS="${UVICORN_WORKERS:-2}"

# PROXY HEADERS
# -------------
# Without --proxy-headers, request.client.host is the address of whatever
# opened the connection - Nginx - so every request in the world looks like it
# came from one client. The per-IP login backstop then becomes a single shared
# bucket and 100 failed logins lock out the entire company.
#
# --forwarded-allow-ips is the list of proxies whose forwarding headers are
# believed. It defaults to the Docker network, where only Nginx can reach this
# port. Set it explicitly if the topology differs; do NOT widen it to "*" on a
# host where port 8000 is reachable from the internet, or anyone can claim any
# address.
exec uvicorn app.main:app \
    --host 0.0.0.0 \
    --port 8000 \
    --workers "$WORKERS" \
    --proxy-headers \
    --forwarded-allow-ips "${FORWARDED_ALLOW_IPS:-172.16.0.0/12,10.0.0.0/8,127.0.0.1}"
