"""Fail-closed lifecycle simulator; host connections remain blocked independently."""

import fcntl
import json
import os
import shlex

from ansible.plugins.action import ActionBase


class ActionModule(ActionBase):
    def run(self, tmp=None, task_vars=None):
        task_vars = task_vars or {}
        if self._task.args["module"] == "setup":
            return {"changed": False, "ansible_facts": {"ansible_" + key: value for key, value in task_vars["test_facts"].items()}}
        with open(os.environ["LIFECYCLE_TEST_STATE"], "r+", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            state = json.load(stream)
            host = self._task.delegate_to or task_vars["inventory_hostname"]
            event = {"host": host, "module": self._task.args["module"], "arguments": self._task.args["arguments"]}
            state["events"].append(event)
            try:
                result = {"changed": False, **self.simulate(event, state, task_vars)}
            except (AssertionError, KeyError, ValueError) as error:
                result = {"changed": False, "failed": True, "rc": 1, "stdout": "", "msg": str(error)}
                event["error"] = str(error)
            if "stdout" in result:
                result.setdefault("stdout_lines", result["stdout"].splitlines())
            stream.seek(0)
            json.dump(state, stream)
            stream.truncate()
            return result

    def simulate(self, event, state, variables):
        module, arguments, host = event["module"], event["arguments"], event["host"]
        node = state["nodes"][host]
        if module in ("apt", "deb822_repository", "dpkg_selections", "replace", "service", "sysctl"):
            return {}
        if module == "stat":
            path = arguments["path"]
            exists = node["files"].get(path, False)
            if path == "/usr/local/bin/cilium":
                exists = bool(state.get("cilium_cli"))
            return {"stat": {"exists": bool(exists), "isreg": bool(exists)}}
        if module == "file":
            path = arguments["path"]
            if arguments["state"] == "absent":
                for candidate in list(node["files"]):
                    if candidate == path or candidate.startswith(path.rstrip("/") + "/"):
                        del node["files"][candidate]
            else:
                node["files"][path] = True
            return {"changed": True}
        if module == "getent":
            name = arguments.get("key", "debian")
            return {"ansible_facts": {"getent_passwd": {name: ["x", "1000", "1000", "", "/root" if name == "root" else "/home/" + name, "/bin/bash"]}}}
        if module in ("template", "copy"):
            if module == "template" and arguments["src"] == "kube-vip.j2":
                event["credential_source"] = variables["kube_vip_kubeconfig"]
                node["kube_vip_kubeconfig"] = variables["kube_vip_kubeconfig"]
            node["files"][arguments["dest"]] = True
            return {"changed": True}
        if module == "get_url":
            assert "checksum" in arguments, "Downloads must be checksummed"
            return {"changed": True}
        if module == "unarchive":
            state["cilium_cli"] = variables["cilium_cli_version"]
            return {"changed": True}
        if module == "command":
            if isinstance(arguments, dict) and node["files"].get(arguments.get("creates")):
                return {"rc": 0, "stdout": "Skipped existing file", "skipped": True}
            argv = (shlex.split(arguments) if isinstance(arguments, str) else
                    arguments.get("argv", shlex.split(arguments.get("cmd", arguments.get("_raw_params", "")))))
            event["argv"] = argv
            return {"rc": 0, "stdout": self.command(argv, state, node, variables)}
        raise AssertionError(f"Unimplemented lifecycle mock module: {module}")

    def command(self, argv, state, node, variables):
        if argv in (["modprobe", "overlay"], ["modprobe", "br_netfilter"]):
            return ""
        if argv == ["containerd", "--version"]:
            return "containerd github.com/containerd/containerd " + node.get("containerd_version", "1.7.24~ds1")
        if argv[:2] == ["kubeadm", "version"]:
            version = node.get("binary_versions", {}).get("kubeadm", variables["kube_version"])
            assert version is not None, "kubeadm is not installed"
            return "v" + version
        if argv == ["kubelet", "--version"]:
            version = node.get("binary_versions", {}).get("kubelet", variables["kube_version"])
            assert version is not None, "kubelet is not installed"
            return "Kubernetes v" + version
        if argv == ["kubeadm", "token", "create", "--ttl", "15m", "--print-join-command"]:
            return "kubeadm join 192.168.1.100:6443 --token simulated-join-token --discovery-token-ca-cert-hash sha256:test"
        if argv == ["kubeadm", "init", "phase", "upload-certs", "--upload-certs"]:
            return "Certificate key\nsimulated-certificate-key"
        if argv[:2] == ["kubeadm", "join"]:
            assert not node["registered"], "Duplicate join"
            node["files"]["/etc/kubernetes/kubelet.conf"] = True
            node["registered"] = True
            node["control_plane"] = "--control-plane" in argv
            return "joined"
        if argv[:2] == ["kubeadm", "init"]:
            node["files"]["/etc/kubernetes/admin.conf"] = True
            node["registered"] = True
            return "initialized"
        if argv[:2] == ["kubeadm", "reset"]:
            node["registered"] = False
            node["files"].pop("/etc/kubernetes/admin.conf", None)
            node["files"].pop("/etc/kubernetes/kubelet.conf", None)
            return "reset complete"
        if argv[0] in ("cilium", "/usr/local/bin/cilium"):
            if argv[1] == "version":
                return "cilium-cli: " + state["cilium_cli"] + " compiled with go1.25 on linux/amd64"
            if argv[1] == "install":
                state["cilium_version"] = variables["cilium_version"]
                return "installed"
            if argv[1] == "status":
                return "Cilium: OK"
        if argv[0] == "kubectl":
            args = [arg for arg in argv[1:] if not arg.startswith(("--kubeconfig=", "--server=", "--tls-server-name="))]
            if args[:2] == ["auth", "whoami"]:
                identity = node.get("identity", "system:node:" + node["name"])
                return json.dumps({"status": {"userInfo": {"username": identity}}})
            if args[:1] == ["version"] and "--client" in args:
                version = node.get("binary_versions", {}).get("kubectl", variables["kube_version"])
                assert version is not None, "kubectl is not installed"
                return json.dumps({"clientVersion": {"gitVersion": "v" + version}})
            if args[:1] == ["version"]:
                return json.dumps({"clientVersion": {"gitVersion": "v" + variables["kube_version"]},
                                   "serverVersion": {"gitVersion": "v" + node.get("api_version", variables["kube_version"])}})
            if args[:2] == ["get", "daemonset"]:
                if not state.get("cilium_version"):
                    return ""
                return json.dumps({"spec": {"template": {"spec": {"containers": [
                    {"name": "cilium-agent", "image": "quay.io/cilium/cilium:v" + state["cilium_version"]},
                ]}}}})
            if "get" in args and "cilium-config" in args:
                return json.dumps({"data": {"ipam": "kubernetes", "kube-proxy-replacement": "false"}})
            if args[:2] in (["get", "pod"], ["get", "pods"]):
                return json.dumps({"spec": {"volumes": [{"name": "kubeconfig", "hostPath": {
                    "path": node["kube_vip_kubeconfig"],
                }}]}, "status": {"containerStatuses": [{"name": "kube-vip", "ready": True}]}})
            if args[:2] in (["get", "node"], ["get", "nodes"]):
                nodes = [entry for entry in state["nodes"].values() if entry["registered"]]
                objects = [{"metadata": {"name": entry["name"], "labels": (
                    {"node-role.kubernetes.io/control-plane": ""} if entry["control_plane"] else {}
                )}, "status": {
                    "nodeInfo": {"kubeletVersion": "v" + entry.get("version", variables["kube_version"])},
                    "conditions": [{"type": "Ready", "status": "True" if entry["ready"] else "False"}],
                }} for entry in nodes]
                if len(args) > 2 and not args[2].startswith("-"):
                    selected = next((entry for entry in objects if entry["metadata"]["name"] == args[2]), None)
                    assert selected, "Requested node is not registered"
                    return json.dumps(selected)
                return json.dumps({"items": objects})
            if "get" in args and "kubeadm-config" in args:
                config = {"kubernetesVersion": "v" + variables["kube_version"],
                          "controlPlaneEndpoint": variables["kube_vip_address"] + ":6443", "networking": {
                              "podSubnet": variables["kube_pod_cidr"], "serviceSubnet": variables["kube_service_cidr"],
                              "dnsDomain": variables["kube_dns_domain"],
                          }}
                return json.dumps({"data": {"ClusterConfiguration": json.dumps(state.get("cluster_config", config))}})
            if "daemonset/kube-proxy" in args and "deployment/coredns" in args:
                return json.dumps({"items": []})
            if args[:2] == ["rollout", "status"]:
                return "successfully rolled out"
            if any("/readyz" in arg for arg in args):
                assert state.get("fail_api") != node["name"], "Simulated unavailable API"
                return "ok"
        raise AssertionError(f"Unimplemented lifecycle command: {argv}")
