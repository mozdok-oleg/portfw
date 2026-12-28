import concurrent.futures
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
TCP = "1|timestamp|wan0|lan0||192.0.2.10|8443|443|tcp"
UDP = "2|timestamp|wan0|lan0|192.0.2.1|192.0.2.20|5353|53|udp"
BOTH = "3|timestamp|wan0|lan0|192.0.2.1|192.0.2.30|9443|443|both"
SHARED = "4|timestamp|wan0|lan0||192.0.2.10|10443|443|tcp"
FOREIGN = [
    ["nat", "PREROUTING", "-j", "OTHER_DNAT"],
    ["filter", "FORWARD", "-j", "OTHER_FORWARD"],
    ["nat", "POSTROUTING", "-j", "OTHER_SNAT"],
]

IPTABLES = """import json, os, sys, time
from pathlib import Path

wait, seconds, table_flag, table, action, chain, *rule = sys.argv[1:]
assert (wait, seconds, table_flag) == ("-w", "5", "-t")
state = Path(os.environ["MOCK_STATE"])
rules = json.loads(state.read_text())
entry = [table, chain, *rule]
if action == "-C":
    if os.environ.get("CHECK_ERROR"):
        print("xtables lock timeout", file=sys.stderr)
        sys.exit(4)
    if entry not in rules:
        time.sleep(0.03)
        sys.exit(1)
elif action == "-A":
    if os.environ.get("FAIL_TARGET") == rule[rule.index("-j") + 1]:
        print("simulated append failure", file=sys.stderr)
        sys.exit(1)
    rules.append(entry)
    state.write_text(json.dumps(rules))
elif action == "-D":
    if entry not in rules:
        sys.exit(1)
    rules.remove(entry)
    state.write_text(json.dumps(rules))
else:
    raise AssertionError(action)
"""

WHIPTAIL = """import os, sys
from pathlib import Path

if "--inputbox" in sys.argv:
    print(os.environ["MENU_DELETE_ID"], file=sys.stderr)
elif "--menu" in sys.argv:
    done = Path(os.environ["MENU_DONE"])
    if done.exists():
        sys.exit(1)
    done.touch()
    print(os.environ["MENU_ACTION"], file=sys.stderr)
"""


class RestoreTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.db = root / "rules.db"
        self.state = root / "live.json"
        self.state.write_text(json.dumps(FOREIGN))
        bin_path = root / "bin"
        bin_path.mkdir()
        commands = {
            "iptables": f"#!{sys.executable}\n{IPTABLES}",
            "whiptail": f"#!{sys.executable}\n{WHIPTAIL}",
            "id": "#!/bin/sh\necho 0\n",
            "iptables-save": '#!/bin/sh\ncat "$MOCK_STATE"\n',
            "netfilter-persistent": "#!/bin/sh\nexit 0\n",
        }
        for name, script in commands.items():
            path = bin_path / name
            path.write_text(script)
            path.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_path}:{os.environ['PATH']}",
            "RULES_DB": str(self.db),
            "PORTFW_LOCK_FILE": str(root / "portfw.lock"),
            "MOCK_STATE": str(self.state),
            "IPTABLES_SAVE_FILE": str(root / "rules.v4"),
            "MENU_DONE": str(root / "menu.done"),
        }

    def run_script(self, script="portfw-restore.sh", **env):
        return subprocess.run(
            ["bash", ROOT / script],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=15,
        )

    def run_ok(self, script="portfw-restore.sh", **env):
        result = self.run_script(script, **env)
        self.assertEqual(result.returncode, 0, result.stderr)

    def read_rules(self):
        return json.loads(self.state.read_text())

    def test_absent_and_empty_database(self):
        self.run_ok(CHECK_ERROR="yes")
        self.db.touch()
        self.run_ok(CHECK_ERROR="yes")
        self.assertEqual(self.read_rules(), FOREIGN)

    def test_repeated_restore_via_service_and_menu(self):
        self.db.write_text(f"{TCP}\n{UDP}\n{BOTH}")
        self.run_ok()
        expected = self.read_rules()
        self.assertEqual(expected[:len(FOREIGN)], FOREIGN)
        added = expected[len(FOREIGN):]
        self.assertEqual(len(added), 16)
        self.assertEqual(len({tuple(rule) for rule in added}), 16)
        targets = [rule[rule.index("-j") + 1] for rule in added]
        self.assertEqual(targets.count("DNAT"), 4)
        self.assertEqual(targets.count("ACCEPT"), 8)
        self.assertEqual(targets.count("SNAT"), 3)
        self.assertEqual(targets.count("MASQUERADE"), 1)
        self.run_ok()
        self.run_ok("portfw.sh", MENU_ACTION="4")
        self.assertEqual(self.read_rules(), expected)
        self.assertEqual(json.loads(Path(self.env["IPTABLES_SAVE_FILE"]).read_text()), expected)

    def test_existing_rules_and_old_duplicate_are_preserved(self):
        self.db.write_text(f"{TCP}\n")
        self.run_ok()
        expected = self.read_rules()
        seeded = expected[:-1] + [expected[-2]]
        self.state.write_text(json.dumps(seeded))
        self.run_ok()
        self.assertEqual(self.read_rules(), seeded + [expected[-1]])

    def test_concurrent_restore_via_service_and_menu(self):
        self.db.write_text(f"{TCP}\n")
        with concurrent.futures.ThreadPoolExecutor() as pool:
            results = [
                pool.submit(self.run_ok),
                pool.submit(self.run_ok, "portfw.sh", MENU_ACTION="4"),
            ]
            for result in results:
                result.result()
        self.assertEqual(len(self.read_rules()), len(FOREIGN) + 4)

    def test_retry_after_append_failure(self):
        self.db.write_text(f"{TCP}\n")
        result = self.run_script(FAIL_TARGET="MASQUERADE")
        self.assertEqual(result.returncode, 1)
        self.assertIn("simulated append failure", result.stderr)
        partial = self.read_rules()
        self.assertEqual(len(partial), len(FOREIGN) + 3)
        self.run_ok()
        final = self.read_rules()
        self.assertEqual(final[:-1], partial)
        self.assertEqual(final[-1][-1], "MASQUERADE")

    def test_check_error_does_not_append(self):
        self.db.write_text(f"{TCP}\n")
        result = self.run_script(CHECK_ERROR="yes")
        self.assertEqual(result.returncode, 4)
        self.assertIn("xtables lock timeout", result.stderr)
        self.assertEqual(self.read_rules(), FOREIGN)

    def test_menu_delete_keeps_rules_shared_with_another_mapping(self):
        self.db.write_text(f"{TCP}\n{SHARED}\n")
        self.run_ok()
        before = self.read_rules()
        self.assertEqual(len(before), len(FOREIGN) + 5)
        self.run_ok("portfw.sh", MENU_ACTION="3", MENU_DELETE_ID="1")
        self.assertEqual(self.db.read_text(), f"{SHARED}\n")
        self.assertEqual(self.read_rules(), before[:len(FOREIGN)] + before[len(FOREIGN) + 1:])
        Path(self.env["MENU_DONE"]).unlink()
        self.run_ok("portfw.sh", MENU_ACTION="3", MENU_DELETE_ID="4")
        self.assertEqual(self.read_rules(), FOREIGN)


if __name__ == "__main__":
    unittest.main()
