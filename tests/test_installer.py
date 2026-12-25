"""What the installer's shell does to a router that has glintd already.

    python3 -m unittest discover -s glintd/tests -t .
"""
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest

GLINTD = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
INSTALLER = os.path.join(GLINTD, "install.sh")
SHELL = shutil.which("dash") or "sh"      # nearer to the router's ash


def piece(start: str, end: str) -> str:
    with open(INSTALLER) as f:
        text = f.read()
    i = text.index(start)
    return text[i:text.index(end, i) + len(end)]


class GoingOfflinePush(unittest.TestCase):
    """"Router shutting down" is for a router that shuts down."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.dir = d.name
        self.init = os.path.join(d.name, "init")

    def sh(self, script: str) -> str:
        env = {"PATH": os.environ["PATH"], "INIT_SCRIPT": self.init,
               "GLINTD_HOME": self.dir, "LOG": os.devnull}
        return subprocess.run(["sh", "-eu", "-c", script], env=env, check=True,
                              capture_output=True, text=True).stdout

    def test_not_for_a_restart(self):
        self.sh(piece("put() {", "\n}\n")
                + piece('put "$INIT_SCRIPT" 755 <<EOF', "\nEOF\n"))
        told = os.path.join(self.dir, "told")
        for action, expected in (("restart", False), ("shutdown", True),
                                 ("stop", True)):
            # rc.common keeps the command in `action`, then sources the
            # script and calls its hooks.
            self.sh(f"""
                python3() {{ echo "$*" > {told}; }}
                sleep() {{ :; }}; kill() {{ :; }}
                action={action}
                . {self.init}
                stop_service || true""")
            self.assertEqual(os.path.exists(told), expected, action)
            if expected:
                os.remove(told)


class Router:
    """A folder with what the installer needs of a GL.iNet router. Its
    paths are moved there, and the programs only a router has are
    stand-ins that write down how they were called."""

    TOOLS = {
        "ubus": """
            case "$*" in
            "call service delete"*) rm -f $ROUTER/pid ;;
            "call mudi.glintd ping") [ -e $ROUTER/rpcd ] ;;
            esac""",
        "pgrep": """
            case "$*" in
            "-f ^python3 "*/daemon.py) cat $ROUTER/pid 2>/dev/null ;;
            rpcd) [ -e $ROUTER/rpcd ] ;;
            *) exit 2 ;;
            esac""",
        # What was signed says so in its own text.
        "usign": """
            shift; while [ $# -gt 1 ]; do
                case $1 in -m) m=$2 ;; -p) p=$2 ;; -x) x=$2 ;; esac; shift 2
            done
            [ "$(cat "$x")" = "$(sed -n 2p "$p") signs $(cksum < "$m")" ]""",
        "curl": """
            out=/dev/stdout
            while [ $# -gt 0 ]; do
                case $1 in -o) out=$2; shift ;; https:*) url=$1 ;; esac; shift
            done
            f=${url##*/}; cat "$ROUTER/server/${f%%\\?*}" > "$out" """,
        "opkg": 'touch "$ROUTER/python_whole"',
        "logger": "",
        "logread": "",
        "sleep": "",
        "python3": f"""
            if [ -e $ROUTER/python_broken ] && [ ! -e $ROUTER/python_whole ]; then
                echo "No module named ssl"; exit 1
            fi
            exec {shutil.which("python3")} "$@" """,
        # /etc/init.d
        "rpcd": """
            case $1 in
            start) touch $ROUTER/rpcd ;;
            running) [ -e $ROUTER/rpcd ] ;;
            esac""",
        "cron": "",
    }

    @classmethod
    def make_tools(cls, folder):
        """Once for all the tests: macOS looks a new program over before
        its first run, and that takes longer than the run."""
        for name, body in cls.TOOLS.items():
            path = os.path.join(folder, name)
            with open(path, "w") as f:
                f.write(f'#!/bin/sh\necho "{name} $*" >> $ROUTER/calls\n{body}\n')
            os.chmod(path, 0o755)

    def __init__(self, root, tools):
        self.root, self.tools = root, tools
        for d in ("etc/init.d", "etc/crontabs", "tmp", "usr", "lib", "server",
                  "var/run/glintd"):
            os.makedirs(os.path.join(root, d))
        for name in ("rpcd", "cron"):
            os.symlink(os.path.join(tools, name), self.path(f"etc/init.d/{name}"))
        # A version named in `crashes` starts, and is gone.
        self.write("etc/rc.common", f"""
            action=$2
            procd_open_instance() {{ :; }}
            procd_set_param() {{ :; }}
            procd_close_instance() {{
                v=$(sed -n 's/^VERSION = "\\(.*\\)"/\\1/p' {root}/etc/glintd/version.py)
                grep -qxF "$v" {root}/crashes 2>/dev/null && return
                echo 4711 | tee {root}/pid > {root}/var/run/glintd/ready
            }}
            . "$1"
            echo "glintd $action" >> {root}/calls
            [ "$action" != start ] || start_service
            """)
        self.write("etc/crontabs/root", "*/30 * * * * something else\n")

    def path(self, name):
        return os.path.join(self.root, name)

    def write(self, name, text):
        os.makedirs(os.path.dirname(self.path(name)), exist_ok=True)
        with open(self.path(name), "w") as f:
            f.write(text)

    def read(self, name):
        with open(self.path(name)) as f:
            return f.read()

    def has(self, name):
        return os.path.exists(self.path(name))

    def calls(self):
        out = self.read("calls").splitlines() if self.has("calls") else []
        if out:
            os.remove(self.path("calls"))
        return out

    def moved(self, script):
        return re.sub(r"(?<![\w.}])/(etc|usr|lib|tmp|var)\b", self.root + r"/\1", script)

    def source(self, where, version, **files):
        """glintd as `version`, in a folder of the router."""
        shutil.copytree(GLINTD, self.path(where), dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns(
                            ".git", "__pycache__", "tests", "docs"))
        text = self.read(f"{where}/version.py")
        self.write(f"{where}/version.py", re.sub(
            r'(?m)^VERSION = .*$', f'VERSION = "{version}"', text))
        with open(INSTALLER) as f:
            self.write(f"{where}/install.sh", self.moved(f.read()))
        for name, text in files.items():
            self.write(f"{where}/{name}.py", text)

    def publish(self, version, announced=None, key="RELEASE"):
        """A release on the server, signed as deploy-glintd.sh does it."""
        shutil.rmtree(self.path("server"))
        self.source("release", version)
        os.makedirs(self.path("server"))
        subprocess.run(["tar", "-czf", self.path("server/glintd.tar.gz"),
                        "-C", self.path("release"), "."], check=True)
        shutil.copy(self.path("release/install.sh"), self.path("server"))
        self.write("server/version.txt", (announced or version) + "\n")
        self.write("server/release.pub", f"untrusted comment: x\n{key}\n")
        with open(INSTALLER) as f:
            root_key = re.search(r'^ROOT_KEY="(.*)"$', f.read(), re.M).group(1)
        for name, signer in (("glintd.tar.gz", key), ("install.sh", key),
                             ("release.pub", root_key)):
            with open(self.path(f"server/{name}"), "rb") as f:
                mark = subprocess.run(["cksum"], stdin=f, capture_output=True,
                                      text=True, check=True).stdout.strip()
            self.write(f"server/{name}.sig", f"{signer} signs {mark}")
        shutil.rmtree(self.path("release"))

    def run(self, *argv, stdin=None):
        return subprocess.run(
            [SHELL, *argv], cwd=self.root, input=stdin, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120,
            env={"PATH": self.tools + ":" + os.environ["PATH"], "ROUTER": self.root})

    def version(self):
        found = re.search(r'^VERSION = "(.*)"', self.read("etc/glintd/version.py"), re.M)
        return found.group(1)


class Install(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        d = tempfile.TemporaryDirectory()
        cls.addClassCleanup(d.cleanup)
        cls.tools = d.name
        Router.make_tools(d.name)

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.router = Router(os.path.realpath(d.name), self.tools)

    def bundle(self, version, ok=True, **files):
        """As the app does it."""
        r = self.router
        r.source("tmp/glintd-bundle", version, **files)
        r.write("tmp/glintd-bundle.tar.gz", "")
        done = r.run(r.path("tmp/glintd-bundle/install.sh"))
        self.assertEqual(done.returncode == 0, ok, done.stdout)
        return done.stdout

    def piped(self, ok=True):
        r = self.router
        done = r.run("-s", "-", stdin=r.read("server/install.sh"))
        self.assertEqual(done.returncode == 0, ok, done.stdout)
        return done.stdout

    def self_update(self):
        r = self.router
        done = r.run(r.path("etc/glintd/self-update.sh"))
        self.assertEqual(done.returncode, 0, done.stdout)
        said = [c for c in r.calls() if c.startswith("logger")]
        return said[-1].split("self-update: ")[1] if said else ""

    def nothing_left_in_tmp(self):
        self.assertLessEqual(set(os.listdir(self.router.path("tmp"))),
                             {"glintd-install.log", "glintd.db"})
        for name in (".new", ".old", "self-update.sh.new", "router_id.new"):
            self.assertFalse(self.router.has(f"etc/glintd/{name}"), name)

    def test_first_install(self):
        r = self.router
        out = self.bundle("2.0.0")
        self.assertIn("✓ glintd installed", out)
        self.assertEqual(r.version(), "2.0.0")
        self.assertRegex(r.read("etc/glintd/router_id"), r"\A[0-9a-f]{32}\Z")
        self.assertRegex(r.read("etc/glintd/router_secret"), r"\A[0-9a-f]{64}\Z")
        for name in ("router_id", "router_secret"):
            self.assertEqual(os.stat(r.path(f"etc/glintd/{name}")).st_mode & 0o777, 0o600)
        cron = r.read("etc/crontabs/root")
        self.assertIn("something else", cron)
        self.assertEqual(cron.count("glintd/self-update.sh"), 1)
        self.assertNotIn("opkg", " ".join(r.calls()))
        self.nothing_left_in_tmp()

    def test_update_keeps_what_is_the_routers(self):
        r = self.router
        self.bundle("2.0.0")
        r.write("etc/glintd/state.db", "history")
        r.write("etc/glintd/collectors/gone.py", "")
        before = r.read("etc/glintd/router_id"), r.read("etc/glintd/router_secret")
        r.calls()
        self.bundle("2.0.1")
        self.assertEqual(r.version(), "2.0.1")
        self.assertEqual(before, (r.read("etc/glintd/router_id"),
                                  r.read("etc/glintd/router_secret")))
        self.assertEqual(r.read("etc/glintd/state.db"), "history")
        self.assertFalse(r.has("etc/glintd/collectors/gone.py"))
        calls = r.calls()
        self.assertIn('ubus call service delete {"name":"glintd"}', calls)
        self.assertNotIn("glintd stop", calls)      # it tells the phones
        self.assertNotIn("cron reload", calls)
        self.nothing_left_in_tmp()

    def test_credentials_lost_in_a_power_cut(self):
        r = self.router
        self.bundle("2.0.0")
        router_id = r.read("etc/glintd/router_id")
        r.write("etc/glintd/router_secret", "")
        self.bundle("2.0.0")
        self.assertEqual(len(r.read("etc/glintd/router_secret")), 64)
        # The relay holds the old secret against the old id.
        self.assertNotEqual(r.read("etc/glintd/router_id"), router_id)

    def test_one_that_does_not_load_changes_nothing(self):
        r = self.router
        self.bundle("2.0.0")
        r.calls()
        out = self.bundle("2.0.1", ok=False, capabilities="import not_on_this_router\n")
        self.assertIn("does not load", out)
        self.assertEqual(r.version(), "2.0.0")
        self.assertTrue(r.has("pid"))
        self.assertFalse([c for c in r.calls() if "delete" in c])
        self.nothing_left_in_tmp()

    def test_one_that_crashes_goes_back(self):
        r = self.router
        r.write("crashes", "2.0.1\n")
        self.bundle("2.0.0")
        out = self.bundle("2.0.1", ok=False)
        self.assertIn("went back to glintd 2.0.0", out)
        self.assertEqual(r.version(), "2.0.0")
        self.assertTrue(r.has("pid"))
        self.nothing_left_in_tmp()

    def test_one_that_stops_before_its_first_round_goes_back(self):
        r = self.router
        self.bundle("2.0.0")
        r.write("etc/rc.common", r.read("etc/rc.common").replace(
            "echo 4711 | tee", '[ "$v" = 2.0.0 ] || return 0; echo 4711 | tee'))
        self.assertIn("went back to glintd 2.0.0", self.bundle("2.0.1", ok=False))
        self.assertTrue(r.has("pid"))

    def test_a_write_that_fails_leaves_a_running_daemon(self):
        """Whatever it is, before the old version stops or after."""
        r = self.router
        for name in ("usr/libexec/rpcd/mudi.glintd.new",
                     "etc/crontabs/root.new", "etc/glintd/uninstall.sh.new"):
            self.bundle("2.0.0")
            r.calls()
            os.makedirs(r.path(name))       # in the way
            r.write("etc/crontabs/root", "0 1 * * * mine\n17 4 * * * x glintd/self-update.sh\n")
            self.assertIn("couldn't write", self.bundle("2.0.1", ok=False), name)
            self.assertEqual(r.version(), "2.0.0", name)
            self.assertFalse([c for c in r.calls() if "delete" in c], name)
            self.assertIn("0 1 * * * mine", r.read("etc/crontabs/root"))
            shutil.rmtree(r.path(name))
        r.write("etc/rc.common", r.read("etc/rc.common") + """
            grep -q 2.0.1 "$HOME_OF_IT/version.py" && [ "$action" = enable ] && exit 1
            true""".replace("$HOME_OF_IT", r.path("etc/glintd")))
        self.assertIn("went back to glintd 2.0.0", self.bundle("2.0.1", ok=False))
        self.assertEqual(r.version(), "2.0.0")
        self.assertTrue(r.has("pid"))

    def test_packages_only_when_python_lacks_something(self):
        r = self.router
        r.write("python_broken", "")
        self.bundle("2.0.0")
        self.assertTrue([c for c in r.calls() if c.startswith("opkg install python3-light")])

    def test_from_the_server(self):
        r = self.router
        r.publish("2.0.1")
        # Somebody else's folder is not what gets installed.
        r.source("tmp/glintd-bundle", "6.6.6")
        self.assertIn("signature chain verified", self.piped())
        self.assertEqual(r.version(), "2.0.1")

    def test_the_server_cannot_go_back(self):
        r = self.router
        self.bundle("2.0.10")
        r.publish("2.0.9")
        self.assertIn("older than the installed 2.0.10", self.piped(ok=False))
        r.publish("2.0.9", announced="2.0.11")
        self.assertIn("announces 2.0.11 but has '2.0.9'", self.piped(ok=False))
        self.assertIn("not version 2.0.11", self.self_update())
        self.assertEqual(r.version(), "2.0.10")

    def test_forged(self):
        r = self.router
        self.bundle("2.0.0")
        for name in ("release.pub", "glintd.tar.gz"):
            r.publish("2.0.1")
            r.write(f"server/{name}.sig", "anything")
            self.assertRegex(self.self_update(), "aborting", name)
            self.assertIn("ABORTING", self.piped(ok=False))
            self.assertEqual(r.version(), "2.0.0")

    def test_an_old_installer_beside_a_new_tarball(self):
        """Signed as well. It would not look at versions."""
        r = self.router
        self.bundle("2.0.0")
        r.publish("2.0.1")
        r.write("server/install.sh", "touch $ROUTER/old_one_ran\n")
        self.assertEqual(self.self_update(), "installed 2.0.1")
        self.assertFalse(r.has("old_one_ran"))

    def test_revoked_key(self):
        r = self.router
        r.publish("2.0.1", key="LEAKED")
        script = r.read("server/install.sh").replace(
            'REVOKED_KEYS=""', 'REVOKED_KEYS="OTHER LEAKED"')
        r.write("server/install.sh", script)
        self.assertIn("revoked", self.piped(ok=False))
        r.source("src", "2.0.0")
        r.write("src/install.sh", script)
        self.assertEqual(r.run(r.path("src/install.sh")).returncode, 0)
        self.assertIn("revoked", self.self_update())
        self.assertEqual(r.version(), "2.0.0")

    def test_self_update(self):
        r = self.router
        self.bundle("2.0.9")
        r.calls()
        for announced in ("2.0.9", "2.0.8", "<html>Wi-Fi login</html>", ""):
            r.write("server/version.txt", announced)
            self.assertEqual(self.self_update(), "", announced)
        r.publish("2.0.10")
        self.assertEqual(self.self_update(), "installed 2.0.10")
        self.assertEqual(r.version(), "2.0.10")
        self.nothing_left_in_tmp()

    def test_after_a_firmware_update(self):
        """The crontab and what keep.d lists survive it."""
        r = self.router
        self.bundle("2.0.0")
        kept = {n: r.read(n) for n in r.read("lib/upgrade/keep.d/glintd")
                .replace(r.root + "/", "").split() if r.has(n)}
        shutil.rmtree(r.path("etc/glintd"))
        for name, text in kept.items():
            r.write(name, text)
        r.publish("2.0.1")
        self.assertEqual(self.self_update(), "installed 2.0.1")
        self.assertEqual(r.read("etc/glintd/router_id"), kept["etc/glintd/router_id"])

    def test_no_older_one_after_a_firmware_update(self):
        """version.py is gone, but not what it said."""
        r = self.router
        self.bundle("2.0.10")
        os.remove(r.path("etc/glintd/version.py"))
        r.calls()
        r.publish("2.0.9")
        self.assertEqual(self.self_update(), "")
        self.assertIn("older than the installed 2.0.10", self.piped(ok=False))
        self.assertFalse(r.has("etc/glintd/version.py"))
        r.publish("2.0.10")
        self.assertEqual(self.self_update(), "installed 2.0.10")
        self.assertEqual(self.self_update(), "")

    def test_automatic_updates_stay_off(self):
        r = self.router
        self.bundle("2.0.0")
        r.write("etc/crontabs/root", "*/30 * * * * something else\n")
        self.bundle("2.0.1")
        self.assertNotIn("glintd", r.read("etc/crontabs/root"))

    def test_two_at_once(self):
        r = self.router
        os.makedirs(r.path("tmp/glintd-install.lock"))
        r.write("tmp/glintd-install.lock/pid", str(os.getpid()))
        self.assertIn("another install", self.bundle("2.0.0", ok=False))
        self.assertTrue(r.has("tmp/glintd-install.lock"))
        # Left by one that was killed.
        r.write("tmp/glintd-install.lock/pid", "")
        self.bundle("2.0.0")
        self.assertFalse(r.has("tmp/glintd-install.lock"))

    def test_uninstall(self):
        r = self.router
        before = {"etc/init.d/cron", "etc/init.d/rpcd", "etc/rc.common",
                  "etc/crontabs/root"}
        self.bundle("2.0.0")
        done = r.run(r.path("etc/glintd/uninstall.sh"))
        self.assertIn("glintd removed", done.stdout)
        left = {os.path.relpath(os.path.join(d, f), r.root)
                for top in ("etc", "usr", "lib", "tmp")
                for d, _, files in os.walk(r.path(top)) for f in files}
        self.assertEqual(left, before)
        self.assertEqual(r.read("etc/crontabs/root"), "*/30 * * * * something else\n")

    def test_ubus_lists_every_method(self):
        from glintd.rpc.server import HANDLERS
        r = self.router
        self.bundle("2.0.0")
        done = r.run(r.path("usr/libexec/rpcd/mudi.glintd"), "list")
        self.assertEqual(set(json.loads(done.stdout)), set(HANDLERS))
