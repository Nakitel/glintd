"""What the installer's shell does to a router that has glintd already.

    python3 -m unittest discover -s glintd/tests -t .
"""
import os
import subprocess
import tempfile
import unittest

INSTALLER = os.path.join(os.path.dirname(__file__), "..", "install.sh")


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
        self.sh(piece('cat > "$INIT_SCRIPT" <<EOF', "\nEOF\n"))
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

    def test_not_for_an_update(self):
        with open(self.init, "w") as f:
            f.write("#!/bin/sh\necho told the phones\n")
        os.chmod(self.init, 0o755)
        out = self.sh('log() { :; }; LOG=/dev/stdout; ubus() { echo "ubus $*"; }\n'
                      + piece('if [ -x "$INIT_SCRIPT" ]; then', "\nfi\n"))
        self.assertEqual(out, 'ubus call service delete {"name":"glintd"}\n')
