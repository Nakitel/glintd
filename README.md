# glintd

Optional router-side daemon for [Glint](https://glint.nakitel.com), a
macOS / iOS / Android app that monitors GL.iNet OpenWrt routers.

Glint works without it. Installing `glintd` adds:

- **24 h history.** The daemon keeps a tiered SQLite ring buffer
  (15 s / 1 m / 5 m) so the app backfills graphs after gaps.
- **Push notifications + Live Activity updates** via Glint's
  relay to Apple and Google - WAN drop, on-battery, SIM switch, low battery.

## Supported hardware

`glintd` is device-agnostic. It probes capabilities at startup, and
again in the first 10 minutes for what was missing (see
`capabilities.py`), and only collects metrics whose backing data
sources exist. Verified on GL-E5800 Mudi 7, GL-XE3000 Puli AX,
GL-BE3600 Slate 7, GL-BE9300 / BE6500 Flint 3 / 3e, GL-MT6000 Flint 2,
GL-AXT1800 Slate AX (OpenWrt 23.05). Adding a model = one row in
`capabilities.py`.

## Manual install

You'll need SSH access to the router as `root` (default on GL.iNet).

```sh
# On your machine:
git clone https://github.com/Nakitel/glintd.git
scp -r glintd root@<router>:/tmp/glintd-bundle

# On the router:
ssh root@<router> 'sh /tmp/glintd-bundle/install.sh'
```

`install.sh` is idempotent. It will:

- check that Python has what the daemon imports, and `opkg install` it
  if not (`python3-light`, `python3-sqlite3`,
  `python3-urllib`, `python3-openssl`, `python3-codecs`)
- copy sources to `/etc/glintd/`, once the new version has loaded on
  this router
- write `/etc/init.d/glintd` (procd) + ubus shim at
  `/usr/libexec/rpcd/mudi.glintd` and ACL at
  `/usr/share/rpcd/acl.d/glintd.json`
- enable + start the service
- enable + start `rpcd` if the firmware left it off (see below)
- verify that the daemon runs and `ubus call mudi.glintd ping` answers

Re-running it upgrades in place. If the new version does not start, the
old one comes back.

It also adds a daily check for a new version to the crontab
(`/etc/glintd/self-update.sh`), which installs only what is signed with
the release key: see [docs/key-rotation.md](docs/key-rotation.md). You
can switch it off in the app.

### rpcd has to be running

`rpcd` is what publishes `mudi.glintd` on ubus: it scans
`/usr/libexec/rpcd/` at startup, re-scans on SIGHUP, and forks the
shim for every call the app makes. Some firmwares ship it neither
enabled nor running - GL.iNet 4.10 on the E5800 / Mudi 7 among
them, because their web UI talks to ubus directly. On such a box
the daemon runs fine while `ubus call mudi.glintd ping` answers
`Not found`, and the install reports "daemon didn't answer ubus
ping".

Since 1.0.4 `install.sh` handles that itself, and the init script
re-asserts it on every start (a "keep settings" firmware upgrade
switches rpcd back off). By hand:

```sh
/etc/init.d/rpcd enable && /etc/init.d/rpcd start
```

## Layout

```
daemon.py         procd-supervised main loop
capabilities.py   runtime capability detection
collectors/       one file per metric class
storage/          SQLite tiered ring buffer (hot/warm/cool)
rpc/              ubus method handlers
apns/             push relay client
install.sh        installer / upgrader
```

## RPC

All over `ubus` namespace `mudi.glintd` (local socket, SSH-gated):

| Method                    | Args                          | Returns |
|---------------------------|-------------------------------|---------|
| `ping`                    | -                             | `{version, uptime_s, router_id, capabilities, features}` |
| `list_metrics`            | -                             | `[metric_name...]` |
| `get_history`             | `metric, since, tier?`        | rows |
| `register_device_token`   | `platform, token, bundle_id`  | `{router_id}` |
| `unregister_device_token` | `token`                       | `{ok}` |
| `set_push_preferences`    | `token, disabled_events`      | `{ok}` |

More on the protocol is in [docs/protocol.md](docs/protocol.md).

## Uninstall

```sh
sh /etc/glintd/uninstall.sh
```

It removes the daemon, its history and settings, the daily update check,
and your phones from the relay. Versions before 1.1.6 do not have the
script: update first.

Installed opkg packages are left in place - other things may depend
on them.

## License

MIT - see [LICENSE](./LICENSE).
