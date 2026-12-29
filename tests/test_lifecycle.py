"""Adversarial lifecycle checks using production roles and blocked host access."""

import shutil
from pathlib import Path
import os
import tomllib
import unittest
from unittest import mock

from lifecycle_support import HOSTS, lifecycle_state, role_play, run_lifecycle


@unittest.skipUnless(shutil.which("ansible-playbook"), "ansible-playbook is required")
class LifecycleWorkflowTests(unittest.TestCase):
    maxDiff = None

    def assert_success(self, result):
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_valid_preflight_has_no_host_side_effects(self):
        result, state = run_lifecycle(role_play("preflight"), variables={"preflight_check_installed_version": False})
        self.assert_success(result)
        self.assertEqual(state["events"], [])

    def test_preflight_rejects_a_control_plane_listed_as_a_worker(self):
        # The fixture treats all hosts after the first three as workers.
        with mock.patch("lifecycle_support.HOSTS", (*HOSTS, "cp1")):
            result, state = run_lifecycle(role_play("preflight"))
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("disjoint control-plane/worker groups", result.stdout)
        self.assertEqual(state["events"], [])

    def test_preflight_rejects_unsupported_os_and_architecture_before_mutation(self):
        for fact in ({"distribution": "Rocky"}, {"distribution_major_version": "12"}, {"architecture": "aarch64"}):
            with self.subTest(fact=fact):
                result, state = run_lifecycle(role_play("preflight"), facts={HOSTS[1]: fact},
                                              variables={"preflight_check_installed_version": False})
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("Debian 13 amd64", result.stdout)
                self.assertEqual(state["events"], [])

    def test_preflight_rejects_duplicate_node_names(self):
        result, state = run_lifecycle(role_play("preflight"), facts={HOSTS[1]: {"nodename": "node-1"}},
                                      variables={"preflight_check_installed_version": False})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("unique Kubernetes node name", result.stdout)
        self.assertEqual(state["events"], [])

    def test_preflight_rejects_network_overlap_and_an_already_assigned_vip(self):
        for variables, explanation in (({"kube_pod_cidr": "192.168.1.0/24"}, "overlap"),
                                       ({"kube_vip_address": "192.168.1.101"}, "already assigned")):
            with self.subTest(variables=variables):
                result, state = run_lifecycle(role_play("preflight"), variables={
                    "preflight_check_installed_version": False, **variables,
                })
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(explanation, result.stdout)
                self.assertEqual(state["events"], [])

    def test_preflight_rejects_mismatched_existing_kubelet_or_kubectl(self):
        for binary in ("kubelet", "kubectl"):
            with self.subTest(binary=binary):
                state = lifecycle_state()
                state["nodes"][HOSTS[1]]["binary_versions"] = {binary: "1.35.1"}
                result, state = run_lifecycle(role_play("preflight"), state=state)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("upgrade_kuber.yml", result.stdout)
                self.assertTrue(state["events"])
                self.assertTrue(all(event["module"] == "command" for event in state["events"]))

    def test_preflight_accepts_fresh_nodes_without_kubernetes_binaries(self):
        state = lifecycle_state()
        for node in state["nodes"].values():
            node["binary_versions"] = {"kubeadm": None, "kubelet": None, "kubectl": None}
        result, state = run_lifecycle(role_play("preflight"), state=state)
        self.assert_success(result)
        self.assertTrue(all(event["module"] == "command" for event in state["events"]))

    def test_repository_and_signing_key_use_the_same_kubernetes_minor(self):
        for overrides, minor in (({}, "1.35"), ({"node_kube_repository_version": "1.36"}, "1.36")):
            with self.subTest(minor=minor):
                result, state = run_lifecycle(role_play("node", "cp1", "kubernetes_repository"),
                                              variables={"kube_version": "1.35.1", **overrides})
                self.assert_success(result)
                repo = next(event["arguments"] for event in state["events"] if event["module"] == "deb822_repository")
                url = f"https://pkgs.k8s.io/core:/stable:/v{minor}/deb/"
                self.assertEqual(repo["uris"], url)
                self.assertEqual(repo["signed_by"], url + "Release.key")

    def test_debian_containerd_uses_systemd_and_cilium(self):
        result, state = run_lifecycle(role_play("node", "cp1", "install_packages"))
        self.assert_success(result)
        config = next(event["arguments"]["content"] for event in state["events"]
                      if event["module"] == "copy" and event["arguments"]["dest"] == "/etc/containerd/config.toml")
        runtime = tomllib.loads(config)
        self.assertEqual(runtime["version"], 2)
        cri = runtime["plugins"]["io.containerd.grpc.v1.cri"]
        runc = cri["containerd"]["runtimes"]["runc"]
        self.assertEqual(runc["runtime_type"], "io.containerd.runc.v2")
        self.assertIs(runc["options"]["SystemdCgroup"], True)
        self.assertEqual(cri["cni"]["bin_dir"], "/opt/cni/bin")

    def test_incompatible_containerd_is_rejected_before_writing_config(self):
        state = lifecycle_state()
        state["nodes"]["cp1"]["containerd_version"] = "v2.0.0"
        result, state = run_lifecycle(role_play("node", "cp1", "install_packages"), state=state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("containerd 1.7", result.stdout)
        self.assertNotIn("/etc/containerd/config.toml", state["nodes"]["cp1"]["files"])

    @mock.patch.dict(os.environ, {"ANSIBLE_INVENTORY": "/does/not/exist"})
    def test_cilium_cli_is_verified_after_install_or_replacement(self):
        for version in (None, "v0.19.0"):
            with self.subTest(version=version):
                state = lifecycle_state()
                state["cilium_cli"] = version
                result, state = run_lifecycle(role_play("init_control_plane", "cp1", "install_cilium"), state=state)
                self.assert_success(result)
                self.assertEqual(state["cilium_cli"], "v0.20.2")
                events = state["events"]
                download = next(event for event in events if event["module"] == "get_url")
                self.assertIn("checksum", download["arguments"])
                install = next(i for i, event in enumerate(events) if event["module"] == "unarchive")
                self.assertIn(["/usr/local/bin/cilium", "version", "--client"],
                              [event.get("argv") for event in events[install + 1:]])

    def test_current_cilium_cli_is_checked_once(self):
        result, state = run_lifecycle(role_play("init_control_plane", "cp1", "install_cilium"))
        self.assert_success(result)
        checks = [event for event in state["events"]
                  if event.get("argv") == ["/usr/local/bin/cilium", "version", "--client"]]
        self.assertEqual(len(checks), 1)
        self.assertFalse(any(event["module"] in ("get_url", "unarchive") for event in state["events"]))

    def test_cilium_version_drift_is_rejected_without_an_implicit_network_upgrade(self):
        state = lifecycle_state()
        state["cilium_version"] = "1.19.0"
        result, state = run_lifecycle(role_play("init_control_plane", "cp1", "install_cilium"), state=state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("1.19.0", result.stdout)
        self.assertFalse(any("install" in event.get("argv", []) or "upgrade" in event.get("argv", []) for event in state["events"]))

    def test_cilium_is_installed_only_when_absent(self):
        state = lifecycle_state()
        state["cilium_version"] = None
        result, state = run_lifecycle(role_play("init_control_plane", "cp1", "install_cilium"), state=state)
        self.assert_success(result)
        self.assertEqual(state["cilium_version"], "1.20.4")
        installs = [event for event in state["events"] if len(event.get("argv", [])) > 1
                    and Path(event["argv"][0]).name == "cilium" and event["argv"][1] == "install"]
        self.assertEqual(len(installs), 1)

    def test_initialization_switches_off_bootstrap_credentials_before_cilium(self):
        state = lifecycle_state()
        result, state = run_lifecycle(role_play("init_control_plane", "cp1"), state=state)
        self.assert_success(result)
        transitions = [(index, event["credential_source"]) for index, event in enumerate(state["events"])
                       if "credential_source" in event]
        self.assertEqual([source for _, source in transitions], [
            "/etc/kubernetes/super-admin.conf", "/etc/kubernetes/admin.conf",
        ])
        cilium_check = next(index for index, event in enumerate(state["events"])
                            if event.get("argv", [""])[0] in ("cilium", "/usr/local/bin/cilium"))
        self.assertLess(transitions[-1][0], cilium_check)

    def test_existing_admin_conf_does_not_hide_an_unhealthy_partial_initialization(self):
        state = lifecycle_state()
        state["nodes"][HOSTS[0]]["files"]["/etc/kubernetes/admin.conf"] = True
        state["fail_api"] = state["nodes"][HOSTS[0]]["name"]
        result, state = run_lifecycle(role_play("init_control_plane", "cp1", "init_cluster"), state=state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("admin.conf alone is not proof", result.stdout)
        self.assertFalse(any("credential_source" in event for event in state["events"]))

    def test_root_kubeconfig_uses_the_account_home(self):
        result, state = run_lifecycle(role_play("init_control_plane", "cp1", "copy_kubeconfig"),
                                      variables={"ansible_user": "root"})
        self.assert_success(result)
        copies = [event for event in state["events"] if event["module"] == "copy"]
        self.assertEqual([event["arguments"]["dest"] for event in copies], ["/root/.kube/ansible-kuber.conf"])

    def test_install_joins_control_planes_before_workers_and_protects_credentials(self):
        state = lifecycle_state()
        state["cilium_version"] = None
        for node in state["nodes"].values():
            node["registered"] = False

        result, state = run_lifecycle("install_kuber.yml", state=state)
        self.assert_success(result)
        self.assertNotIn("simulated-join-token", result.stdout + result.stderr)
        self.assertNotIn("simulated-certificate-key", result.stdout + result.stderr)
        commands = [event for event in state["events"] if "argv" in event]
        uploads = [event["host"] for event in commands if "upload-certs" in event["argv"]]
        self.assertEqual(uploads, ["cp1", "cp1"])
        joins = [event for event in commands if event["argv"][:2] == ["kubeadm", "join"]]
        self.assertEqual([event["host"] for event in joins], ["cp2", "cp3", "worker1"])
        for event in joins:
            host, argv = event["host"], event["argv"]
            self.assertEqual(argv[argv.index("--node-name") + 1], state["nodes"][host]["name"])
            self.assertEqual(argv[argv.index("--cri-socket") + 1], "unix:///run/containerd/containerd.sock")
            self.assertIn("simulated-join-token", argv)
            self.assertEqual("--control-plane" in argv, host != "worker1")
            self.assertEqual("--certificate-key" in argv, host != "worker1")
            self.assertEqual("simulated-certificate-key" in argv, host != "worker1")
        self.assertNotIn("kube_vip_kubeconfig", state["nodes"]["worker1"])

    def test_join_rejects_mismatched_kubeadm_before_issuing_credentials(self):
        for host in ("cp1", "worker1"):
            with self.subTest(host=host):
                state = lifecycle_state()
                state["nodes"][host]["binary_versions"] = {"kubeadm": "1.35.1"}
                result, state = run_lifecycle(role_play("join_node", "cp2:worker1"), state=state)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("Use the same kubeadm version", result.stdout)
                self.assertFalse(any(event.get("argv", [])[:2] == ["kubeadm", "token"] for event in state["events"]))

    def test_join_rerun_checks_identity_without_issuing_new_credentials(self):
        state = lifecycle_state()
        for node in state["nodes"].values():
            node["files"]["/etc/kubernetes/kubelet.conf"] = True
        result, state = run_lifecycle(role_play("join_node", "cp2:worker1"), state=state)
        self.assert_success(result)
        commands = [event for event in state["events"] if "argv" in event]
        version_hosts = [event["host"] for event in commands if event["argv"][:2] == ["kubeadm", "version"]]
        self.assertCountEqual(version_hosts, ["cp1", "cp2", "worker1"])
        self.assertEqual([event["host"] for event in commands if "whoami" in event["argv"]], ["cp2", "worker1"])
        self.assertFalse(any(event["argv"][0] == "kubeadm" and event["argv"][1] != "version" for event in commands))

    def test_join_rejects_credentials_for_another_node(self):
        state = lifecycle_state()
        worker = state["nodes"]["worker1"]
        worker["files"]["/etc/kubernetes/kubelet.conf"] = True
        worker["identity"] = "system:node:other-node"
        result, state = run_lifecycle(role_play("join_node", "worker1"), state=state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("credentials do not match", result.stdout)
        self.assertFalse(any(event.get("argv", [])[:2] == ["kubeadm", "join"] for event in state["events"]))

    def test_verify_checks_every_expected_node_and_component(self):
        result, state = run_lifecycle("verify.yml")
        self.assert_success(result)
        queries = [event["argv"] for event in state["events"] if "argv" in event]
        node_names = [query[3] for query in queries if query[:3] == ["kubectl", "get", "node"]]
        self.assertEqual(node_names, [state["nodes"][host]["name"] for host in HOSTS])
        self.assertIn(["cilium", "status", "--wait", "--wait-duration=5m"], queries)
        self.assertTrue(any("deployment/coredns" in query for query in queries))
        self.assertTrue(any("daemonset/kube-proxy" in query for query in queries))
        self.assertTrue(any("--server=https://192.168.1.100:6443" in query for query in queries))
        direct_checks = [event for event in state["events"] if "--server=https://127.0.0.1:6443" in event.get("argv", [])
                         and "--raw=/readyz" in event["argv"]]
        self.assertEqual([event["host"] for event in direct_checks], list(HOSTS[:3]))
        direct_versions = [event for event in state["events"] if "--server=https://127.0.0.1:6443" in event.get("argv", [])
                           and "version" in event["argv"]]
        self.assertEqual([event["host"] for event in direct_versions], list(HOSTS[:3]))

    def test_verify_rejects_a_missing_inventory_node(self):
        state = lifecycle_state()
        state["nodes"][HOSTS[3]]["registered"] = False
        result, state = run_lifecycle(role_play("verify", "cp1"), state=state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("Requested node is not registered", result.stdout)
        self.assertFalse(any(event.get("argv", [])[:2] == ["cilium", "status"] for event in state["events"]))

    def test_verify_rejects_a_ready_node_with_the_wrong_role(self):
        for host in ("cp2", "worker1"):
            with self.subTest(host=host):
                state = lifecycle_state()
                state["nodes"][host]["control_plane"] = host == "worker1"
                result, state = run_lifecycle(role_play("verify", "cp1"), state=state)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn(f"registered role for {host} differs", result.stdout)

    def test_verify_rejects_ready_nodes_running_the_wrong_version(self):
        state = lifecycle_state()
        state["nodes"][HOSTS[1]]["version"] = "1.35.1"
        result, state = run_lifecycle(role_play("verify", "cp1"), state=state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(any(event.get("argv", [])[:4] == ["kubectl", "get", "node", "node-2"] for event in state["events"]))
        self.assertFalse(any(event.get("argv", [])[:2] == ["cilium", "status"] for event in state["events"]))

    def test_verify_rejects_a_healthy_api_running_the_wrong_version(self):
        state = lifecycle_state()
        state["nodes"][HOSTS[1]]["api_version"] = "1.35.1"
        result, state = run_lifecycle(role_play("verify", "cp1"), state=state)
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertTrue(any(event["host"] == HOSTS[1] and "version" in event.get("argv", []) for event in state["events"]))

    def test_reset_preserves_unrelated_kubeconfigs_and_resets_workers_first(self):
        state = lifecycle_state()
        for node in state["nodes"].values():
            node["files"] = {
                "/usr/bin/kubeadm": True, "/etc/kubernetes/admin.conf": True,
                "/etc/kubernetes/kubelet.conf": True, "/etc/cni/net.d/05-cilium.conflist": True,
                "/etc/cni/net.d/unrelated.conf": True, "/etc/kubernetes/kubeadm-config.yaml": True,
                "/home/debian/.kube/ansible-kuber.conf": True, "/home/debian/.kube/config": True,
                "/home/debian/.kube/cache/other-cluster": True,
            }
        result, state = run_lifecycle("reset_kuber.yml", state=state, variables={"kube_reset_confirm": "true"})
        self.assert_success(result)
        resets = [event["host"] for event in state["events"] if event.get("argv", [])[:2] == ["kubeadm", "reset"]]
        self.assertEqual(resets, [HOSTS[3], HOSTS[1], HOSTS[2], HOSTS[0]])
        for node in state["nodes"].values():
            self.assertNotIn("/home/debian/.kube/ansible-kuber.conf", node["files"])
            self.assertNotIn("/etc/cni/net.d/05-cilium.conflist", node["files"])
            self.assertIn("/home/debian/.kube/config", node["files"])
            self.assertIn("/home/debian/.kube/cache/other-cluster", node["files"])
            self.assertIn("/etc/cni/net.d/unrelated.conf", node["files"])

    def test_reset_requires_explicit_confirmation_before_cleanup(self):
        for variables in ({}, {"kube_reset_confirm": "false"}):
            with self.subTest(variables=variables):
                result, state = run_lifecycle("reset_kuber.yml", variables=variables)
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertIn("kube_reset_confirm=true", result.stdout)
                self.assertEqual(state["events"], [])

    def test_reset_rejects_a_partial_inventory_selection_before_cleanup(self):
        result, state = run_lifecycle("reset_kuber.yml", limit=HOSTS[3], variables={"kube_reset_confirm": True})
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("without --limit", result.stdout)
        self.assertEqual(state["events"], [])


if __name__ == "__main__":
    unittest.main()
