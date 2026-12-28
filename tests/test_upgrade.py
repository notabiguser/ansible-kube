"""Test rolling upgrades and failure recovery with simulated hosts."""

import os
import shutil
import unittest
from unittest import mock

from lifecycle_support import DEBIAN_FACTS, cluster_inventory, run_playbook


HOSTS = ("cp_alias_1", "cp_alias_2", "cp_alias_3", "worker_alias")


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
        nodevars = {
            host: {
                "ansible_hostname": node["name"],
                "ansible_facts": {
                    "hostname": node["name"],
                    "fqdn": node["name"] + ".example.test",
                    **DEBIAN_FACTS,
                },
            }
            for host, node in state["nodes"].items()
        }
        # Put workers first to ensure the workflow does not rely on inventory ordering.
        inventory = cluster_inventory(nodevars, kube_workers=HOSTS[3:], kube_control_planes=HOSTS[:3])
        variables = {"kube_version": "1.36.1", "upgrade_node_ready_retries": 2, "upgrade_node_ready_delay": 0}
        if target is not None:
            variables["kube_upgrade_version"] = target
        return run_playbook("upgrade_kuber.yml", simulator="upgrade", inventory=inventory,
                            variables=variables, state=state, limit=limit)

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
