"""Run the actual upgrade playbook against a local, fail-closed host simulator.

Requires ansible-playbook and PyYAML. Run: python3 -m unittest discover -s tests -v
Only effectful modules are replaced in a temporary copy. Ansible evaluates the
production play order, host selection, conditions, assertions and role includes.
No host connections, package managers, kubeadm or kubectl are executed.
"""

import copy
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import yaml


ROOT = Path(__file__).resolve().parents[1]
SAFE_MODULES = {"assert", "debug", "fail", "set_fact", "meta", "include_tasks", "import_tasks", "include_role", "import_role"}
HOSTS = ("cp_alias_1", "cp_alias_2", "cp_alias_3", "worker_alias")


def instrument(value):
    """Replace effectful modules, rejecting anything the simulator cannot handle."""
    if isinstance(value, list):
        return [instrument(item) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, child in value.items():
        if re.fullmatch(r"\w+\.\w+\.\w+", key):
            module = key.rsplit(".", 1)[-1]
            if key.startswith("ansible.builtin.") and module in SAFE_MODULES:
                result[key] = child
            else:
                result["mock_upgrade"] = {"module": module, "arguments": child}
        else:
            result[key] = instrument(child)
    return result


def initial_state(version="1.35.1"):
    return {
        "api_version": version,
        "cluster_version": version,
        "events": [],
        "nodes": {
            host: {
                "name": f"vm-node-{index + 1}",
                "api_version": version,
                "installed_kubeadm": version,
                "installed_kubelet": version,
                "installed_kubectl": version,
                "running": version,
                "ready": True,
                "cordoned": False,
            }
            for index, host in enumerate(HOSTS)
        },
    }


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
class UpgradeWorkflowTests(unittest.TestCase):
    maxDiff = None

    def run_upgrade(self, state, target="1.36.1", limit=None):
        with tempfile.TemporaryDirectory(prefix="ansible-kuber-upgrade-") as directory:
            fixture = Path(directory)
            shutil.copytree(ROOT / "roles", fixture / "roles")
            for path in (fixture / "roles").rglob("*.yml"):
                path.write_text(yaml.safe_dump(instrument(yaml.safe_load(path.read_text())), sort_keys=False))
            playbook = yaml.safe_load((ROOT / "upgrade_kuber.yml").read_text())
            for play in playbook:
                play["gather_facts"] = False
            (fixture / "upgrade_kuber.yml").write_text(yaml.safe_dump(instrument(playbook), sort_keys=False))
            shutil.copytree(ROOT / "tests/fixtures/action_plugins", fixture / "action_plugins")
            shutil.copytree(ROOT / "tests/fixtures/connection_plugins", fixture / "connection_plugins")
            nodevars = {
                host: {
                    "ansible_connection": "blocked",
                    "ansible_become": False,
                    "ansible_python_interpreter": sys.executable,
                    "ansible_hostname": node["name"],
                    "ansible_facts": {
                        "hostname": node["name"],
                        "fqdn": node["name"] + ".example.test",
                        "os_family": "Debian",
                        "distribution": "Debian",
                        "distribution_version": "13.1",
                        "distribution_major_version": "13",
                        "architecture": "x86_64",
                    },
                }
                for host, node in state["nodes"].items()
            }
            # Put workers first to ensure the workflow does not rely on inventory ordering.
            inventory = {"all": {"children": {"kube_cluster": {"children": {
                "kube_workers": {"hosts": {HOSTS[3]: nodevars[HOSTS[3]]}},
                "kube_control_planes": {"hosts": {host: nodevars[host] for host in HOSTS[:3]}},
            }}}}}
            (fixture / "inventory.yml").write_text(yaml.safe_dump(inventory, sort_keys=False))
            statefile = fixture / "state.json"
            statefile.write_text(json.dumps(copy.deepcopy(state)))
            (fixture / "ansible.cfg").write_text(
                "[defaults]\ninventory = inventory.yml\nroles_path = roles\n"
                "action_plugins = action_plugins\nconnection_plugins = connection_plugins\n"
                "retry_files_enabled = False\nforks = 1\n"
            )
            variables = {"kube_version": "1.36.1", "upgrade_node_ready_retries": 2, "upgrade_node_ready_delay": 0}
            if target is not None:
                variables["kube_upgrade_version"] = target
            (fixture / "vars.json").write_text(json.dumps(variables))
            environment = os.environ.copy()
            environment.update({
                "ANSIBLE_CONFIG": str(fixture / "ansible.cfg"),
                "ANSIBLE_INVENTORY": str(fixture / "inventory.yml"),
                "ANSIBLE_LOCAL_TEMP": str(fixture / "tmp"),
                "ANSIBLE_REMOTE_TEMP": str(fixture / "remote-tmp"),
                "ANSIBLE_HOME": str(fixture / "ansible-home"),
                "XDG_CACHE_HOME": str(fixture / "cache"),
                "ANSIBLE_NOCOLOR": "1",
                "UPGRADE_TEST_STATE": str(statefile),
            })
            command = ["ansible-playbook", "upgrade_kuber.yml", "-e", "@vars.json"]
            if limit is not None:
                command.extend(["--limit", limit])
            result = subprocess.run(
                command,
                cwd=fixture, env=environment, capture_output=True, text=True, timeout=90,
            )
            return result, json.loads(statefile.read_text())

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_patch_upgrade_updates_packages_and_running_nodes(self):
        with mock.patch.dict(os.environ, {"ANSIBLE_INVENTORY": "/does/not/exist"}):
            result, state = self.run_upgrade(initial_state("1.36.1"), "1.36.2")
        self.assert_success(result)
        for node in state["nodes"].values():
            self.assertEqual(node["installed_kubelet"], "1.36.2")
            self.assertEqual(node["running"], "1.36.2")
            self.assertFalse(node["cordoned"])

    def test_control_planes_precede_worker_and_each_node_is_ready_before_uncordon(self):
        result, state = self.run_upgrade(initial_state())
        self.assert_success(result)
        effects = [event for event in state["events"] if event["module"] in ("apt", "systemd_service")]
        host_order = list(dict.fromkeys(event["host"] for event in effects))
        self.assertEqual(host_order, list(HOSTS))
        commands = [event for event in state["events"] if "argv" in event]
        uncordons = []
        for index, event in enumerate(commands):
            if event["argv"][:2] == ["kubectl", "uncordon"]:
                name = event["argv"][2]
                host = next(host for host, node in state["nodes"].items() if node["name"] == name)
                restart_index = max(position for position, prior in enumerate(state["events"]) if prior["host"] == host and prior["module"] == "systemd_service")
                uncordon_index = state["events"].index(event)
                observations = [prior["observed_node"] for prior in state["events"][restart_index + 1:uncordon_index] if "observed_node" in prior]
                self.assertIn({"name": name, "ready": True, "running": "1.36.1"}, observations, f"No Ready/target-version check after restart before uncordon: {event}")
                uncordons.append(name)
        self.assertEqual(uncordons, [state["nodes"][host]["name"] for host in HOSTS])
        for earlier, later in zip(HOSTS, HOSTS[1:]):
            uncordon_index = next(index for index, event in enumerate(state["events"]) if event.get("argv", [])[:3] == ["kubectl", "uncordon", state["nodes"][earlier]["name"]])
            next_change = next(index for index, event in enumerate(state["events"]) if event["host"] == later and event["module"] == "apt")
            self.assertLess(uncordon_index, next_change)

    def test_interrupted_upgrade_restarts_and_uncordons_an_already_installed_target(self):
        state = initial_state("1.36.1")
        interrupted = state["nodes"][HOSTS[0]]
        interrupted.update(installed_kubeadm="1.36.2", installed_kubelet="1.36.2", installed_kubectl="1.36.2", cordoned=True)
        state["api_version"] = "1.36.2"
        state["cluster_version"] = "1.36.2"
        interrupted["api_version"] = "1.36.2"
        result, state = self.run_upgrade(state, "1.36.2")
        self.assert_success(result)
        self.assertEqual(state["nodes"][HOSTS[0]]["running"], "1.36.2")
        self.assertFalse(state["nodes"][HOSTS[0]]["cordoned"])

    def test_ready_failure_keeps_node_cordoned_and_stops_later_nodes(self):
        state = initial_state()
        state["fail_ready"] = state["nodes"][HOSTS[1]]["name"]
        result, state = self.run_upgrade(state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(state["nodes"][HOSTS[1]]["cordoned"])
        for host in HOSTS[2:]:
            self.assertEqual(state["nodes"][host]["installed_kubelet"], "1.35.1")
            self.assertFalse(any(event["host"] == host and event["module"] in ("apt", "deb822_repository", "systemd_service") for event in state["events"]))

    def test_running_target_still_recovers_a_cordoned_node(self):
        state = initial_state("1.36.1")
        state["nodes"][HOSTS[0]]["cordoned"] = True
        result, state = self.run_upgrade(state)
        self.assert_success(result)
        self.assertFalse(state["nodes"][HOSTS[0]]["cordoned"])

    def test_package_failure_restores_holds_and_stops_the_rollout(self):
        state = initial_state()
        state["fail_apt"] = state["nodes"][HOSTS[0]]["name"]
        result, state = self.run_upgrade(state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(state["nodes"][HOSTS[0]]["cordoned"])
        self.assertEqual(state["nodes"][HOSTS[0]]["holds"], {
            "kubeadm": "hold", "kubelet": "hold", "kubectl": "hold",
        })
        self.assertFalse(any(event["host"] in HOSTS[1:] for event in state["events"]))

    def test_limited_worker_upgrade_requires_every_control_plane_at_target(self):
        for primary_upgraded in (False, True):
            with self.subTest(primary_upgraded=primary_upgraded):
                state = initial_state()
                if primary_upgraded:
                    state["cluster_version"] = "1.36.1"
                    state["nodes"][HOSTS[0]]["api_version"] = "1.36.1"
                result, state = self.run_upgrade(state, limit=HOSTS[3])
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("before selecting", result.stdout)
                self.assertFalse(any(event["module"] != "command" for event in state["events"]))
                self.assertFalse(state["nodes"][HOSTS[3]]["cordoned"])

    def test_limited_worker_upgrade_rejects_unfinished_control_planes(self):
        for host, change in (
            (HOSTS[0], {"annotations": {}}),
            (HOSTS[1], {"running": "1.35.1"}),
            (HOSTS[2], {"ready": False}),
            (HOSTS[1], {"cordoned": True}),
        ):
            with self.subTest(host=host, change=change):
                state = initial_state("1.36.1")
                state["nodes"][HOSTS[0]]["annotations"] = {"ansible-kuber/cluster-upgrade-version": "1.36.1"}
                state["nodes"][host].update(change)
                result, blocked = self.run_upgrade(state, limit=HOSTS[3])
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"Finish upgrading {state['nodes'][host]['name']}", result.stdout)
                self.assertEqual(blocked["nodes"], state["nodes"])

    def test_partial_first_control_plane_apply_is_retried(self):
        state = initial_state()
        state["fail_apply_after_config"] = True
        result, failed = self.run_upgrade(state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(failed["cluster_version"], "1.36.1")
        self.assertNotIn("ansible-kuber/cluster-upgrade-version", failed["nodes"][HOSTS[0]].get("annotations", {}))
        failed["fail_apply_after_config"] = False
        failed["events"] = []

        result, blocked = self.run_upgrade(failed, limit=HOSTS[1])
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("before selecting", result.stdout)
        self.assertFalse(any(event.get("argv", [])[:2] == ["kubectl", "drain"] for event in blocked["events"]))
        self.assertEqual(blocked["nodes"], failed["nodes"])

        result, recovered = self.run_upgrade(failed)
        self.assert_success(result)
        self.assertTrue(any(event.get("argv", [])[:3] == ["kubeadm", "upgrade", "apply"] for event in recovered["events"]))

    def test_completed_cluster_apply_is_not_repeated_during_worker_recovery(self):
        state = initial_state("1.36.1")
        state["nodes"][HOSTS[0]]["annotations"] = {"ansible-kuber/cluster-upgrade-version": "1.36.1"}
        state["nodes"][HOSTS[3]].update(ready=False, cordoned=True, running="1.35.1")
        result, recovered = self.run_upgrade(state)
        self.assert_success(result)
        self.assertFalse(any(event.get("argv", [])[:3] == ["kubeadm", "upgrade", "apply"] for event in recovered["events"]))
        self.assertTrue(recovered["nodes"][HOSTS[3]]["ready"])
        self.assertFalse(recovered["nodes"][HOSTS[3]]["cordoned"])

    def test_reject_invalid_target_before_any_host_mutation(self):
        for current, target in (("1.36.2", "1.36.1"), ("1.34.1", "1.36.1"), ("1.35.1", "1.36"), ("1.35.1", None)):
            with self.subTest(current=current, target=target):
                result, state = self.run_upgrade(initial_state(current), target)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("Set kube_upgrade_version" if target in (None, "1.36") else "Cannot upgrade", result.stdout)
                self.assertFalse(any(event["module"] != "command" for event in state["events"]), state["events"])
                self.assertFalse(any(event.get("argv", [])[:2] == ["kubeadm", "upgrade"] for event in state["events"]))


if __name__ == "__main__":
    unittest.main()
