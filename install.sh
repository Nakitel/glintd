#!/bin/sh
# glintd installer. Universal across GL.iNet OpenWrt routers -
# detects what it needs at runtime, doesn't hardcode model strings.
#
# Usage:
#     curl -fsSL https://glint.nakitel.com/glintd/install.sh | sh -
# or, from the source tree, copy this file + the rest of glintd/
# onto the router and:
#     sh /tmp/glintd-bundle/install.sh
#
# Runs as root (which is the default user on GL.iNet). Idempotent -
# re-running it upgrades in place. The version that is installed goes on
# running until the new one is known to load, and comes back if anything
# goes wrong after that. /etc/glintd/uninstall.sh removes everything.

set -eu

GLINTD_HOME="/etc/glintd"
INIT_SCRIPT="/etc/init.d/glintd"
SELF_UPDATE="$GLINTD_HOME/self-update.sh"
LOG="/tmp/glintd-install.log"
LOCK="/tmp/glintd-install.lock"
READY="/var/run/glintd/ready"       # daemon.py writes it
SERVER="https://glint.nakitel.com/glintd"

# The offline key every release chains to; see docs/key-rotation.md. It
# never rotates.
ROOT_KEY="RWQM45Ps/jmIfrk8y6EICpcJ0WKrUCGCoVvJ1dPnGVTSwfEeXXcoXkqw"
# Release keys that must not be trusted any more, though the root key has
# signed them: the second line of each release.pub, with spaces between.
REVOKED_KEYS=""

# The app may be gone before we are done. Writing to a closed connection
# must not end the script halfway.
trap '' HUP PIPE

log() { echo "[$(date '+%H:%M:%S')] $*" | tee -a "$LOG" >&2 || true; }
die() { log "ERROR: $*"; exit 1; }

# procd's own liveness check is the authority when the init
# script exposes it (`running` comes from procd.sh, not every
# vendor build keeps it), so fall back to looking for the
# process. Guessing "not running" is the safe direction: a
# redundant `start` on a live procd service is a no-op.
rpcd_running() {
    /etc/init.d/rpcd running >/dev/null 2>&1 && return 0
    pgrep rpcd >/dev/null 2>&1
}

# As the init script names it, and nobody else: an editor or a `tail` has
# the path further on in its command line.
daemon_pid() { pgrep -f "^python3 $GLINTD_HOME/daemon.py" | head -n 1; }

# Straight through procd: the init script's `stop` also tells every
# phone that the router is shutting down. Then wait: the daemon writes
# its history to flash on the way out.
stop_daemon() {
    ubus call service delete '{"name":"glintd"}' >>"$LOG" 2>&1 || true
    _n=0
    while [ -n "$(daemon_pid)" ] && [ "$_n" -lt 10 ]; do
        sleep 1
        _n=$((_n + 1))
    done
}

# Writes a file from stdin, all of it or nothing: a full flash cuts short
# what is written in place.
put() {  # file, mode
    cat > "$1.new" && chmod "$2" "$1.new" && mv "$1.new" "$1" && return 0
    rm -f "$1.new" || true
    die "couldn't write $1 - is the router's storage full?"
}

# opkg takes a global lock (/var/lock/opkg.lock) and gives up the
# instant somebody else holds it - it never waits. Two installs at
# once is a normal thing here, not an edge case: the companion app
# auto-reinstalls the daemon after a firmware upgrade, the daily
# cron self-update fires, and a user taps Install - any two of
# those can overlap. The loser used to die with "couldn't install
# dependencies ... fix the router's internet/DNS", which points at
# exactly the wrong thing. So wait the holder out instead. Only a
# lock collision is retried; a missing package or an unreachable
# feed fails identically every time, and re-running it for two
# minutes helps nobody.
OPKG_LOCK_TRIES=24   # x 5 s = up to 2 min, longer than a full install
opkg_retry() {
    _try=1
    _out="/tmp/glintd-opkg.$$"
    while :; do
        if opkg "$@" >"$_out" 2>&1; then
            cat "$_out" >>"$LOG"
            rm -f "$_out"
            return 0
        fi
        cat "$_out" >>"$LOG"
        if ! grep -q "Could not lock" "$_out"; then
            rm -f "$_out"
            return 1
        fi
        if [ "$_try" -ge "$OPKG_LOCK_TRIES" ]; then
            rm -f "$_out"
            log "opkg still locked after $((OPKG_LOCK_TRIES * 5))s - giving up"
            return 1
        fi
        [ "$_try" = 1 ] && log "opkg is locked by another install - waiting for it to finish"
        _try=$((_try + 1))
        sleep 5
    done
}

# One at a time: the app and the nightly update can meet here.
n=0
until mkdir "$LOCK" 2>/dev/null; do
    if [ "$n" -ge 2 ] \
       && ! kill -0 "$(cat "$LOCK/pid" 2>/dev/null || echo none)" 2>/dev/null; then
        rm -rf "$LOCK"      # that one did not get to its end
        continue
    fi
    [ "$n" -lt 60 ] || die "another install has been running for 3 minutes - wait for it, or restart the router"
    [ "$n" -gt 0 ] || log "another install is running - waiting for it to finish"
    n=$((n + 1))
    sleep 3
done
echo $$ > "$LOCK/pid"
WORK=$(mktemp -d /tmp/glintd-work.XXXXXX)
NEW="$GLINTD_HOME/.new"
OLD="$GLINTD_HOME/.old"
SRC=""
# Not empty from when the old version stops until the new one runs.
CHANGING=""
go_back() {
    stop_daemon
    for part in $PARTS; do
        [ -e "$OLD/$part" ] || continue
        rm -rf "${GLINTD_HOME:?}/$part"
        mv "$OLD/$part" "$GLINTD_HOME/"
    done
    "$INIT_SCRIPT" start
    log "went back to glintd $(version_in "$GLINTD_HOME")"
}
clean_up() {
    set +e
    [ -z "$CHANGING" ] || go_back
    rm -rf "$WORK" "$NEW" "$OLD" "$LOCK"
    # Where the app puts what it brought. /tmp is memory.
    case "$SRC" in
        /tmp/glintd-bundle*) rm -rf /tmp/glintd-bundle /tmp/glintd-bundle.tar.gz ;;
    esac
}
trap clean_up EXIT
trap 'exit 1' INT TERM

rm -f "$LOG"
log "glintd installer starting"

# 1. Python with what the daemon imports. GL.iNet ships different
#    subsets: 4.x on the Slate 7 (BE3600) has python3-light without
#    urllib (pathlib needs it), ssl and the idna codec (needed to
#    connect to a host by name), the Mudi 7 has them all. So ask Python
#    itself. With everything there, no feed has to be reachable.
command -v ubus >/dev/null 2>&1 || die "ubus not found - not an OpenWrt box?"
if [ ! -x /etc/init.d/rpcd ]; then
    die "rpcd is not installed on this firmware - Glint needs it to publish 'mudi.glintd' on ubus. Run \`opkg update && opkg install rpcd\` on the router, then re-run this installer."
fi
python_complete() {
    python3 -c 'import dataclasses, encodings.idna, hashlib, hmac, http.client, json, pathlib, secrets, sqlite3, ssl' \
        >>"$LOG" 2>&1
}
if ! python_complete; then
    need_pkg="python3-light python3-sqlite3 python3-urllib python3-openssl python3-codecs"
    log "installing dependencies: $need_pkg"
    # Older travel routers (Mudi V2) sometimes can't reach
    # downloads.openwrt.org - bad DNS upstream, IPv6 black-hole,
    # repo URL no longer reachable. A previous run may have cached
    # a usable index: go on to the install regardless.
    if opkg_retry update; then
        log "opkg update succeeded"
    else
        log "opkg update failed - trying install with cached package list"
    fi
    # shellcheck disable=SC2086
    if ! opkg_retry install $need_pkg; then
        log "opkg install $need_pkg failed - see $LOG"
        die "couldn't install dependencies ($need_pkg). If $LOG mentions \`Could not lock\`, another install (the Glint app, or the nightly self-update) is still running - wait a minute and try again. Otherwise run \`opkg update && opkg install $need_pkg\` manually on the router after fixing its internet/DNS."
    fi
    python_complete || die "Python on this router still lacks something glintd needs - see the end of $LOG"
fi

# Best-effort: install `coreutils-base64` if the firmware's busybox
# doesn't ship a `base64` applet. The daemon itself doesn't need
# this - it's purely a speed-up for the Glint iOS/Mac companion's
# SMS-polling path, which SSHes in and base64-encodes every file
# under /etc/spool/sms/{incoming,storage}/. On busybox without
# coreutils-base64, the fallback is `openssl base64` - one fork
# per SMS file, ~150 ms each on ARM. A Mudi 7 with 66 SMS burned
# ~10 s of router CPU per scan (load avg climbed past 4 before
# the read-side throttle on the companion side capped the cadence).
# With this package present, `base64` is a single ~1 ms fork.
#
# Best-effort because:
#   - Functionality is unaffected if it doesn't install - the
#     companion just runs slower on first scan, then the 30 s
#     throttle on the client side keeps things from snowballing.
#   - Some downstream-only firmware variants may not have it in
#     their feed; we don't want one stale opkg URL to abort the
#     whole install on an otherwise-working router.
if ! command -v base64 >/dev/null 2>&1; then
    log "installing coreutils-base64 (best-effort, speeds up Glint SMS scan)"
    # The package lists are in memory: after a boot there are none.
    opkg_retry install coreutils-base64 \
        || { opkg_retry update && opkg_retry install coreutils-base64; } \
        || log "coreutils-base64 install failed - companion SMS scan will use the slower openssl fallback (still functional)"
fi

# 2. Find the source tree: the folder named in GLINTD_SRC, or the one
#    this script is in (the app and `scp` put them side by side). From
#    `curl | sh` there is neither, and it comes from the server. A folder
#    that somebody else left in /tmp is never used.
version_in() { awk -F\" '/^VERSION =/ {print $2; exit}' "$1/version.py" 2>/dev/null || true; }
# Whether version $1 is $2 or later. busybox `sort` has no -V everywhere.
not_older() {
    awk -v a="$1" -v b="$2" 'BEGIN {
        n = split(a, x, "."); m = split(b, y, ".")
        for (i = 1; i <= (n > m ? n : m); i++)
            if (x[i] + 0 != y[i] + 0) exit !(x[i] + 0 > y[i] + 0)
        exit 0 }'
}
here="$(dirname "$0")"
if [ -n "${GLINTD_SRC:-}" ]; then
    SRC="$GLINTD_SRC"
elif [ -f "$0" ] && [ -f "$here/daemon.py" ] && [ -f "$here/version.py" ]; then
    SRC="$here"
fi
if [ -z "$SRC" ]; then
    # The self-update of 1.1.5 and older unpacks it here for us.
    case "$here" in /tmp/glintd-self-update.*) rm -rf /tmp/glintd-bundle ;; esac
    log "fetching glintd.tar.gz from glint.nakitel.com"
    # Resolve current version first so we can suffix the tarball
    # URL with `?v=<version>`. Cloudflare treats query strings as
    # part of the cache key, so each release gets a fresh edge
    # cache and a stale negative cache from a previous deploy
    # (e.g. a 404 served while the file was still being uploaded)
    # can't poison the next release's URL for hours.
    VERSION=$(curl -fsSL --max-time 10 "$SERVER/version.txt" 2>/dev/null \
        | tr -d '\r\n ' || true)
    case "$VERSION" in
        ""|*[!0-9.]*) die "couldn't fetch version stamp - check internet on the router" ;;
    esac
    if ! curl -fsSL --max-time 60 -o "$WORK/glintd.tar.gz" "$SERVER/glintd.tar.gz?v=$VERSION" \
       || ! curl -fsSL --max-time 30 -o "$WORK/glintd.tar.gz.sig" "$SERVER/glintd.tar.gz.sig?v=$VERSION" \
       || ! curl -fsSL --max-time 30 -o "$WORK/release.pub" "$SERVER/release.pub?v=$VERSION" \
       || ! curl -fsSL --max-time 30 -o "$WORK/release.pub.sig" "$SERVER/release.pub.sig?v=$VERSION"; then
        die "couldn't fetch glintd tarball, signature, or release key - check internet on the router"
    fi
    if ! command -v usign >/dev/null 2>&1; then
        die "usign not found - this firmware is too old for signed glintd installs (need OpenWrt 21+)"
    fi
    # Two-tier signature chain. Only the root public key is
    # embedded in this script. The release public key is fetched
    # from the server every time and verified by the root key, so a
    # compromised release.sec can be rotated without re-flashing
    # routers. A compromised root.sec is the disaster scenario -
    # requires a fresh install.sh shipped through the app's bundled
    # installer.
    printf 'untrusted comment: glintd ROOT signing key\n%s\n' "$ROOT_KEY" > "$WORK/root.pub"
    if ! usign -V -m "$WORK/release.pub" -p "$WORK/root.pub" -x "$WORK/release.pub.sig" >/dev/null 2>&1; then
        die "release.pub signature does not chain to root - ABORTING (suspected key compromise or MITM)"
    fi
    case " $REVOKED_KEYS " in
        *" $(sed -n 2p "$WORK/release.pub") "*) die "release.pub has been revoked - ABORTING" ;;
    esac
    if ! usign -V -m "$WORK/glintd.tar.gz" -p "$WORK/release.pub" -x "$WORK/glintd.tar.gz.sig" >/dev/null 2>&1; then
        die "tarball signature verification failed - forged or corrupted, ABORTING"
    fi
    log "signature chain verified ✓ (root → release → tarball)"
    SRC="$WORK/src"
    mkdir "$SRC"
    tar -xzf "$WORK/glintd.tar.gz" -C "$SRC" || die "tarball extraction failed"
    # The signature says who made it, not when. An old release is signed
    # as well as the last one.
    got=$(version_in "$SRC")
    had=$(version_in "$GLINTD_HOME")
    # A firmware update takes version.py and leaves the self-update script.
    [ -n "$had" ] || had=$(sed -n 's/^AT_LEAST="\(.*\)"$/\1/p' "$SELF_UPDATE" 2>/dev/null || true)
    [ "$got" = "$VERSION" ] || die "the server announces $VERSION but has '$got' - try again in a few minutes"
    not_older "$got" "${had:-0}" || die "the server has $got, older than the installed $had - ABORTING"
fi
log "installing glintd $(version_in "$SRC") from $SRC"

# Copy next to the installed version, on the same flash, and load the
# copy: a full disk or a module this Python lacks shows here, with the
# old daemon still running. This installer itself is not copied.
PARTS="capabilities.py daemon.py collectors storage rpc apns version.py"
rm -rf "$NEW" "$OLD"
mkdir -p "$NEW/glintd" "$OLD"
for part in $PARTS; do
    cp -R "$SRC/$part" "$NEW/glintd/" \
        || die "couldn't copy glintd to $GLINTD_HOME - is the router's storage full?"
done
chmod +x "$NEW/glintd/daemon.py"
( cd "$NEW" && PYTHONPATH="$NEW" python3 -B -c 'import glintd.daemon, glintd.rpc.cli
glintd.daemon.discover()' ) >>"$LOG" 2>&1 \
    || die "this version does not load on this router - see the end of $LOG. Nothing was changed."

# From here to step 8 the old version is still running. Every file fits
# both, so whatever fails has changed nothing.

# 3. router_id + router_secret - stable per-install credentials.
#    router_id is the public tenant key the relay routes by;
#    router_secret is the HMAC key the daemon signs every push
#    request with. Both written 0600 root-only. The app, or the daemon
#    itself, gives the pair to the relay when the first phone turns
#    notifications on; the first secret for an id wins, so they are only
#    ever made together. Re-running the installer doesn't rotate them;
#    uninstall first if you want fresh creds.
is_whole() {  # name, length. A power cut can leave an empty file.
    [ "$(wc -c 2>/dev/null < "$GLINTD_HOME/$1" || echo 0)" -ge "$2" ]
}
new_credential() {  # name, bytes
    ( umask 077
      head -c "$2" /dev/urandom | hexdump -ve '1/1 "%02x"' > "$GLINTD_HOME/$1.new" )
    is_whole "$1.new" $(($2 * 2)) \
        || die "couldn't write $GLINTD_HOME/$1 - is the router's storage full?"
    mv "$GLINTD_HOME/$1.new" "$GLINTD_HOME/$1"
    log "wrote new $1"
}
if ! is_whole router_id 32 2>/dev/null || ! is_whole router_secret 64 2>/dev/null; then
    new_credential router_id 16
    new_credential router_secret 32
fi

# 4. ubus registration shim. ubus' shell-out method dispatches
#    `mudi.glintd.<method>` calls to our CLI. The standalone
#    file makes it easy to test (`/etc/glintd/glintd-rpc.sh ping`)
#    without going through ubus.
put "$GLINTD_HOME/glintd-rpc.sh" 755 <<'EOF'
#!/bin/sh
# Args:  <method> [json-args]
# rpcd's exec plugin spawns us with a stripped env (no PYTHONPATH),
# so we set it here. `/etc` is the parent of `/etc/glintd`, which
# lets `import glintd.rpc.cli` resolve.
#
# The handler opens the daemon's live database in /var/run/glintd. The
# snapshot at /etc/glintd/state.db is only a copy for the next boot:
# what somebody wrote there would be gone with the next flush.
PYTHONPATH=/etc exec python3 -m glintd.rpc.cli "$@"
EOF

# 5. procd init script. Restarts the daemon on crash, captures
#    stdout/err to syslog, runs as root (we need raw socket
#    access for ping + privileged sysfs reads).
put "$INIT_SCRIPT" 755 <<EOF
#!/bin/sh /etc/rc.common
USE_PROCD=1
START=99
STOP=10

start_service() {
    # rpcd is what publishes our ubus object, and some firmwares
    # ship it disabled (GL.iNet 4.10 on the E5800 / Mudi 7 -
    # their web UI talks to ubus directly, so nothing else on the
    # box needs rpcd). It also gets switched back off by a
    # "keep settings" firmware upgrade, which wipes the overlay's
    # opkg state. Without this the daemon boots perfectly and the
    # app still sees no router daemon at all, so re-assert it on
    # every start. Both calls are no-ops when rpcd is already
    # enabled and up.
    /etc/init.d/rpcd enabled 2>/dev/null || \
        /etc/init.d/rpcd enable >/dev/null 2>&1 || true
    /etc/init.d/rpcd running >/dev/null 2>&1 || \
        /etc/init.d/rpcd start >/dev/null 2>&1 || true

    procd_open_instance
    procd_set_param command python3 $GLINTD_HOME/daemon.py
    procd_set_param env PYTHONPATH=/etc
    # Every 30 s for as long as it takes. By default procd gives up for
    # good after a few crashes in a row.
    procd_set_param respawn 3600 30 0
    procd_set_param stdout 1
    procd_set_param stderr 1
    procd_close_instance
}

# Best-effort "router going down" push. Fires before procd takes
# the daemon down via clean shutdown / reboot / "service glintd
# stop", but not for a restart. The push is one-shot, capped at 3 s so it can't stall
# the shutdown sequence - on a typical OpenWrt box procd waits
# ~5 s for STOP=10 services before SIGKILL, so 3 s leaves
# slack for the actual cleanup. If the network's already dead
# the curl times out and we exit silently; the next router.booted
# on come-up serves as the bookend.
stop_service() {
    # Back in a moment: nothing to tell.
    [ "\$action" = restart ] && return 0
    # PYTHONPATH=/etc is REQUIRED here - procd's stop_service hook
    # runs in a clean shell with no inherited env from the running
    # daemon, so without explicit PYTHONPATH the python3 -m import
    # fails with "No module named 'glintd'" and the push never
    # fires. start_service sets the same env via procd_set_param
    # for the long-running daemon process; we must repeat it for
    # this short-lived helper.
    PYTHONPATH=/etc python3 -m glintd.rpc.shutdown_notify \\
        >/dev/null 2>&1 &
    NOTIFY_PID=\$!
    ( sleep 3; kill \$NOTIFY_PID 2>/dev/null ) &
    wait \$NOTIFY_PID 2>/dev/null
}
EOF

# 6. Wire up the ubus method handler. ubus reads
#    /usr/share/ubus/json/<file>.json on registration, but our
#    method needs to shell out - easier to use rpcd's `exec`
#    plugin which is enabled on every GL.iNet build.
mkdir -p /usr/share/rpcd/acl.d
put /usr/share/rpcd/acl.d/glintd.json 644 <<'EOF'
{
    "glintd": {
        "description": "Glint companion daemon RPC",
        "read": {
            "ubus": {
                "mudi.glintd": ["*"]
            }
        }
    }
}
EOF

mkdir -p /usr/libexec/rpcd
put /usr/libexec/rpcd/mudi.glintd 755 <<EOF
#!/bin/sh
case "\$1" in
    list)
        echo '{"ping":{},"get_history":{"metric":"str","since":0,"tier":"str"},"get_histories":{"metrics":[],"since":0,"tier":"str"},"list_metrics":{},"get_events":{"limit":0},"get_internet_history":{"since":0,"until":0,"limit":0},"get_snapshot":{"metrics":[]},"register_device_token":{"token":"str","platform":"str","bundle_id":"str","disabled_events":[]},"unregister_device_token":{"token":"str"},"set_push_preferences":{"token":"str","disabled_events":[]},"get_router_credentials":{},"test_push":{"title":"str","body":"str"}}'
    ;;
    call)
        read -r input
        $GLINTD_HOME/glintd-rpc.sh "\$2" "\$input"
    ;;
esac
EOF

# 7. Self-update script + cron.
#    The companion app's bundled installer is the primary update
#    path (user taps Update in Settings → Router daemon → app
#    pushes a fresh tarball from its bundle). This cron is the
#    safety net for users who don't open the iOS / Mac app for
#    weeks: runs once a day, compares /etc/glintd/version.py
#    against the public version.txt, fetches + reinstalls when
#    newer. No-op when offline or up to date - quiet, no email
#    alerts, log line in syslog.
#
#    The app switches it off by removing the line from the crontab.
#    An update must not switch it on again.
AUTO_UPDATE=1
if [ -e "$SELF_UPDATE" ] \
   && ! grep -q 'glintd/self-update.sh' /etc/crontabs/root 2>/dev/null; then
    AUTO_UPDATE=0
fi
{
    cat <<EOF
#!/bin/sh
# glintd self-update - periodic check against the public
# version-stamp endpoint, idempotent reinstall when newer.
# Verifies Ed25519 signatures before it runs anything.
SERVER="$SERVER"
ROOT_KEY="$ROOT_KEY"
REVOKED_KEYS="$REVOKED_KEYS"
# The version that came with this script.
AT_LEAST="$(version_in "$SRC")"
EOF
    cat <<'EOF'
set -e
say() { logger -t glintd "self-update: $*"; }

version_in() { awk -F\" '/^VERSION =/ {print $2; exit}' "$1/version.py" 2>/dev/null || true; }
INSTALLED=$(version_in /etc/glintd)
LATEST=$(curl -fsSL --max-time 10 "$SERVER/version.txt" 2>/dev/null \
    | tr -d '\r\n ' || true)
# Anything but a version is the login page of some Wi-Fi.
case "$LATEST" in ""|*[!0-9.]*) exit 0 ;; esac
# 0.10.0 is later than 0.9.0. After a firmware update there is no
# glintd, only this script: the version it came with will do then, but
# nothing older. That is signed too.
awk -v a="$LATEST" -v b="${INSTALLED:-$AT_LEAST}" -v same="${INSTALLED:+1}" 'BEGIN {
    n = split(a, x, "."); m = split(b, y, ".")
    for (i = 1; i <= (n > m ? n : m); i++)
        if (x[i] + 0 != y[i] + 0) exit !(x[i] + 0 > y[i] + 0)
    exit same + 0 }' || exit 0

say "${INSTALLED:-none} -> $LATEST, fetching"
command -v usign >/dev/null 2>&1 || { say "usign missing on this firmware - skipping"; exit 0; }
TMP=$(mktemp -d /tmp/glintd-self-update.XXXXXX)
trap 'rm -rf "$TMP"' EXIT
for f in glintd.tar.gz glintd.tar.gz.sig release.pub release.pub.sig; do
    curl -fsSL --max-time 60 -o "$TMP/$f" "$SERVER/$f?v=$LATEST" \
        || { say "download failed - will retry tomorrow"; exit 0; }
done

# Two-tier signature chain (see install.sh): the embedded offline root
# key vouches for release.pub, that for the tarball.
printf 'untrusted comment: glintd ROOT signing key\n%s\n' "$ROOT_KEY" > "$TMP/root.pub"
usign -V -m "$TMP/release.pub" -p "$TMP/root.pub" -x "$TMP/release.pub.sig" >/dev/null 2>&1 \
    || { say "release.pub does not chain to root - aborting (suspected key compromise)"; exit 0; }
case " $REVOKED_KEYS " in
    *" $(sed -n 2p "$TMP/release.pub") "*) say "release.pub has been revoked - aborting"; exit 0 ;;
esac
usign -V -m "$TMP/glintd.tar.gz" -p "$TMP/release.pub" -x "$TMP/glintd.tar.gz.sig" >/dev/null 2>&1 \
    || { say "signature verification FAILED - aborting (suspected MITM / CDN compromise)"; exit 0; }
mkdir "$TMP/src"
tar -xzf "$TMP/glintd.tar.gz" -C "$TMP/src"
# Signed, but is it the one that was announced, and not an older one?
[ "$(version_in "$TMP/src")" = "$LATEST" ] \
    || { say "the tarball is not version $LATEST - aborting"; exit 0; }

# The installer out of the tarball: one that is served beside it is
# signed too, but nothing tells how old it is.
if GLINTD_SRC="$TMP/src" sh "$TMP/src/install.sh"; then
    say "installed $LATEST"
else
    say "installing $LATEST failed - see /tmp/glintd-install.log"
fi
EOF
} | put "$SELF_UPDATE" 755

# Cron entry: every day at 04:17 local time. Off-hour to avoid
# colliding with the daemon's own midnight retention sweeps and
# the kernel's NTP step at 04:00 on some firmwares.
if [ "$AUTO_UPDATE" = 1 ]; then
    mkdir -p /etc/crontabs
    touch /etc/crontabs/root
    grep -v 'glintd/self-update.sh' /etc/crontabs/root > "$WORK/crontab" || true
    echo "17 4 * * * $SELF_UPDATE >/dev/null 2>&1" >> "$WORK/crontab"
    if ! cmp -s "$WORK/crontab" /etc/crontabs/root; then
        put /etc/crontabs/root 600 < "$WORK/crontab"
        /etc/init.d/cron reload >/dev/null 2>&1 || \
            /etc/init.d/cron restart >/dev/null 2>&1 || true
    fi
else
    log "automatic updates are switched off - leaving them so"
fi

# 7b. Survive firmware upgrades. GL.iNet's sysupgrade reads
#     /lib/upgrade/keep.d/* BEFORE replacing the rootfs+overlay, to
#     build the "keep settings" backup set. glintd's code lives in the
#     overlay and is wiped wholesale on every firmware update, but
#     listing the credential + history files here makes them survive a
#     "Keep settings" upgrade - so a post-upgrade reinstall (via the
#     companion app's auto-reinstall, or this script run again) keeps
#     the relay's TOFU identity and the metric history intact. The
#     self-update script is kept for the same reason: the crontab line
#     that calls it survives, so a router whose owner does not open the
#     app gets the daemon back the next night. The
#     keep.d file itself is wiped too, but it has already been read by
#     the time that happens, so it does its job for the upgrade in
#     progress and this installer re-creates it afterwards.
mkdir -p /lib/upgrade/keep.d
put /lib/upgrade/keep.d/glintd 644 <<'EOF'
/etc/glintd/router_id
/etc/glintd/router_secret
/etc/glintd/state.db
/etc/glintd/self-update.sh
EOF

# 7c. The way out. The apps run it too.
put "$GLINTD_HOME/uninstall.sh" 755 <<'EOF'
#!/bin/sh
# Removes glintd and everything it has put on this router. The Python
# packages stay: something else may use them (`opkg remove` them if not).
trap '' HUP PIPE
/etc/init.d/glintd disable 2>/dev/null
ubus call service delete '{"name":"glintd"}' >/dev/null 2>&1
n=0
while pgrep -f "^python3 /etc/glintd/daemon.py" >/dev/null && [ $n -lt 10 ]; do
    sleep 1
    n=$((n + 1))
done
# Nobody to alert from now on, or the relay will report this router as
# offline.
PYTHONPATH=/etc python3 -c 'from glintd.apns.relay_client import heartbeat
heartbeat([])' >/dev/null 2>&1
if [ -f /etc/crontabs/root ]; then
    grep -v 'glintd/self-update.sh' /etc/crontabs/root > /etc/glintd/crontab
    cat /etc/glintd/crontab > /etc/crontabs/root
    /etc/init.d/cron reload >/dev/null 2>&1
fi
rm -f /etc/init.d/glintd /usr/libexec/rpcd/mudi.glintd \
    /usr/share/rpcd/acl.d/glintd.json /lib/upgrade/keep.d/glintd \
    /tmp/glintd.db /tmp/glintd.db-wal /tmp/glintd.db-shm /tmp/glintd-install.log
rm -rf /tmp/glintd-bundle /tmp/glintd-bundle.tar.gz /var/run/glintd /etc/glintd
/etc/init.d/rpcd reload >/dev/null 2>&1
echo "glintd removed"
EOF

# 8. Out with the old version, in with the new.
trap '' INT TERM    # not halfway from here on
if [ -e "$GLINTD_HOME/version.py" ]; then
    log "stopping previous glintd"
    CHANGING=1
fi
stop_daemon
for part in $PARTS; do
    [ ! -e "$GLINTD_HOME/$part" ] || mv "$GLINTD_HOME/$part" "$OLD/"
    mv "$NEW/glintd/$part" "$GLINTD_HOME/"
done
rm -rf "$GLINTD_HOME/__pycache__"
"$INIT_SCRIPT" enable
"$INIT_SCRIPT" start

# 8b. Make sure rpcd is actually up. It - not the daemon - is what
#     publishes `mudi.glintd` on ubus: it scans /usr/libexec/rpcd
#     at startup, re-scans on SIGHUP, and forks the shim for every
#     call the app makes. GL.iNet 4.10 firmware (GL-E5800 / Mudi 7
#     and siblings) ships rpcd NEITHER enabled NOR running, since
#     their own web UI speaks to ubus directly. Against that box
#     the bare `reload` this step used to send was a no-op - procd
#     only signals a live instance - so the object never appeared
#     and the install failed its smoke test below with a perfectly
#     healthy daemon running. Reported from the field on
#     e5800-4.10.0_release5 and reproduced on the 4.10.0 test unit.
if ! /etc/init.d/rpcd enabled 2>/dev/null; then
    log "rpcd was not enabled at boot - enabling it"
    /etc/init.d/rpcd enable >>"$LOG" 2>&1 \
        || log "WARNING: couldn't enable rpcd - glintd's ubus object won't come back after a reboot"
fi
if rpcd_running; then
    /etc/init.d/rpcd reload >>"$LOG" 2>&1 || true
else
    log "rpcd was not running (stock state on GL.iNet 4.10) - starting it"
    /etc/init.d/rpcd start >>"$LOG" 2>&1 \
        || log "WARNING: /etc/init.d/rpcd start failed - see 'logread | grep rpcd'"
fi

# 9. Smoke test. ubus answers `ping` from the database, without the
#    daemon. So ask for both, and that the daemon has been through its
#    first round, which can take a while without internet. After a crash
#    procd starts it again only 30 s later. busybox `sleep` on some
#    boards (GL-BE3600 / Slate 7 shipping firmware) doesn't accept
#    fractional arguments.
i=0
steady=0
gone=0
pid=""
while [ $i -lt 90 ] && [ $gone -lt 10 ]; do
    now=$(daemon_pid)
    if [ -z "$now" ]; then
        gone=$((gone + 1))
        steady=0
    elif [ "$now" = "$pid" ]; then
        gone=0
        steady=$((steady + 1))
    else
        steady=0
    fi
    pid="$now"
    if [ "$steady" -ge 60 ] \
       || { [ "$steady" -ge 3 ] && [ "$(cat "$READY" 2>/dev/null)" = "$pid" ]; }; then
        CHANGING=""     # it runs, whatever ubus says
        if ubus call mudi.glintd ping >/dev/null 2>&1; then
            log "ubus call mudi.glintd ping → OK"
            log ""
            log "✓ glintd installed. Open Glint → Settings → Router daemon"
            log "  to confirm pairing and history backfill."
            exit 0
        fi
        [ -n "${answer_by:-}" ] || answer_by=$((i + 20))
        [ $i -lt $answer_by ] || break
    fi
    sleep 1
    i=$((i + 1))
done

# Ping never answered. Work out WHICH half is broken before we
# give up, and put the evidence in the log: with rpcd down the
# daemon answers its CLI perfectly and only the bus is silent,
# and that distinction is the difference between a one-line fix
# and a support round-trip.
{
    echo "--- diagnostics ---"
    echo '$ /etc/init.d/glintd status'
    "$INIT_SCRIPT" status 2>&1 || true
    echo '$ /etc/init.d/rpcd running'
    /etc/init.d/rpcd running 2>&1 || echo "(not running)"
    echo '$ ubus list'
    ubus list 2>&1 || true
    echo '$ glintd-rpc.sh ping'
    "$GLINTD_HOME/glintd-rpc.sh" ping 2>&1 | head -5 || true
    echo '$ logread | grep -iE "glintd|rpcd" | tail -30'
    logread 2>/dev/null | grep -iE 'glintd|rpcd' | tail -30 || true
} >>"$LOG" 2>&1 || true

if [ -n "$CHANGING" ]; then
    die "the new daemon does not keep running - going back to the version before it. See $LOG."
elif [ "$steady" -lt 3 ]; then
    die "the daemon does not keep running - see $LOG and 'logread | grep glintd'"
fi
if ! rpcd_running; then
    die "rpcd won't stay running on this firmware, so 'mudi.glintd' can't be published on ubus - the daemon itself may be fine. Try \`/etc/init.d/rpcd enable && /etc/init.d/rpcd start\`, check \`logread | grep rpcd\`, then re-run this installer. Details in $LOG."
fi
if "$GLINTD_HOME/glintd-rpc.sh" ping >/dev/null 2>&1; then
    die "the daemon answers directly but rpcd didn't publish 'mudi.glintd' on ubus. Check \`logread | grep rpcd\` and that /usr/libexec/rpcd/mudi.glintd is executable. Details in $LOG."
fi
die "daemon didn't answer ubus ping - see $LOG and 'logread | grep glintd'"
