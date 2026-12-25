# Key rotation

`glintd` updates are protected by a two-tier Ed25519 signature
chain. This document describes how the chain works and how to
rotate keys when needed.

This document focuses on the key-rotation primitive in isolation;
the surrounding day-to-day release and deploy procedures are kept
separately by the operator.

## Roles

| Key            | Where it lives                          | Used for                                    | Rotation cadence |
|----------------|------------------------------------------|---------------------------------------------|------------------|
| `root.sec`     | offline (1Password / hardware token)     | signing the release public key              | once per decade  |
| `root.pub`     | embedded in `install.sh`                 | the only key the router fundamentally trusts| never            |
| `release.sec`  | operator's private signing directory     | signing each release tarball                | on compromise    |
| `release.pub`  | published at `glint.nakitel.com/glintd/` | verifying tarballs                          | with rotation    |
| `release.pub.sig` | published next to `release.pub`       | proves release.pub chains to root           | with rotation    |

## Verification path on the router

For every install or self-update tick:

1. Fetch `glintd.tar.gz`, `glintd.tar.gz.sig`, `release.pub`,
   `release.pub.sig`.
2. `usign -V -m release.pub -p <embedded root.pub> -x release.pub.sig`
   - if this fails, abort. Either `release.pub` was tampered
     with in transit, or someone is trying to push an
     unauthorised release key.
3. If `release.pub` is one of the `REVOKED_KEYS` of `install.sh`,
   abort: the root key signed it once, but it is not to be trusted
   any more.
4. `usign -V -m glintd.tar.gz -p release.pub -x glintd.tar.gz.sig`
   - if this fails, abort. The tarball does not match what the
     release key signed.
5. The version inside the tarball must be the one in `version.txt`,
   and not older than the installed one. An old release is signed as
   well as the newest, and may have a fault that was fixed since. The
   self-update runs the `install.sh` from inside the tarball for the
   same reason: nothing tells how old one is that is served beside it.
   Since 1.1.7 this holds after a firmware update too, which removes
   glintd but not the self-update script: the script knows the version
   it came with.

Only after all of them pass does any code from the tarball run.

## Rotating the release key (after compromise)

Trigger: `release.sec` is suspected leaked, exposed in a backup,
copied off the dev machine, or sat on a compromised system.

```bash
# 1. Generate a new release keypair. $SIGNING_DIR is wherever the
#    operator keeps the release keypair - it never leaves that box.
cd "$SIGNING_DIR"
mv release.sec release.sec.OLD-$(date +%Y%m%d)
mv release.pub release.pub.OLD-$(date +%Y%m%d)
signify -G -n -p release.pub -s release.sec \
        -c "glintd release signing key"
chmod 600 release.sec

# 2. Sign the new release.pub with the OFFLINE root key. This is
#    the only step that needs the root private key. Keep the
#    root.sec session as short as possible: copy it onto the
#    machine, sign, wipe.
signify -S -s root.sec \
        -m release.pub \
        -x release.pub.sig \
        -c "verify with root.pub"

# 3. Verify the chain locally before publishing.
signify -V -p root.pub -m release.pub -x release.pub.sig
# expect: "Signature Verified"

# 4. Add the OLD public key to REVOKED_KEYS in glintd/install.sh:
#    the second line of release.pub.OLD-<date>. Self-updates and
#    installs refuse it from then on.
sed -n 2p release.pub.OLD-$(date +%Y%m%d)

# 5. Bump glintd/version.py (otherwise self-update sees the same
#    version number and skips the fetch). Commit.

# 6. Deploy. The deploy script picks up the new release.pub +
#    release.pub.sig and signs the tarball with the new
#    release.sec.
scripts/deploy-glintd.sh
```

Routers will pick up the rotated key on the next 04:17 cron tick
(or sooner via the app's update flow).

Publishing the new key alone does not end the old one: the root
signature over the old `release.pub` stays valid for ever, and
somebody who has the old `release.sec` also has both of those files.
What they still need is a way to answer for `glint.nakitel.com`. A
router is safe from that once it has an installer that names the old
key in `REVOKED_KEYS`, that is, after its next update; so do step 4 in
the same release as the new key. Ship the apps with it too: they
carry `install.sh` for routers without internet, and check a downloaded
one against a list of their own, next to the root key in their sources.
Versions before 1.1.6 do not know `REVOKED_KEYS`.

## Rotating the root key (disaster scenario)

Trigger: `root.sec` is exposed. This is rare because the key
lives offline and is touched only during release-key rotations.
Recovery cannot happen through the existing self-update channel
because every router trusts the now-compromised `root.pub`.

1. Generate a new root keypair, store the new `root.sec` in a
   fresh offline location.
2. Sign the current `release.pub` with the new `root.sec`.
3. Update `install.sh` (both the standalone `curl`-bootstrap path
   and the embedded `self-update.sh`) with the new `root.pub`.
4. Build a new Glint app release that bundles the updated
   `install.sh`. Apple's notarisation acts as an out-of-band
   trust root: users get the new installer through the App
   Store update, which is signed by Apple, not by us.
5. Users who run the Glint app trigger a re-install from the
   in-app "Update daemon" flow - the bundled installer overwrites
   the old `install.sh` (and its embedded compromised `root.pub`)
   with the new one.
6. Routers whose owners never open the app cannot recover
   automatically. Document the manual SSH path on the public
   site and email known users where contact info is on file.

This is by design. Trading "automatic recovery from root
compromise" for "no permanently online key that can sign
anything" is the standard offline-root tradeoff used by Debian,
OpenWrt opkg, Apple notarisation, and TUF.
