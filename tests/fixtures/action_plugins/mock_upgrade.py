"""Fail-closed host simulator used only by the local upgrade regression tests."""

import fcntl
import json
import os
import re
import shlex

from ansible.plugins.action import ActionBase


class ActionModule(ActionBase):
    """Record effects without opening a connection or executing a command."""

    def run(self, tmp=None, task_vars=None):
        task_vars = task_vars or {}
        module = self._task.args["module"]
        arguments = self._task.args["arguments"]
        host = task_vars["inventory_hostname"]
        with open(os.environ["UPGRADE_TEST_STATE"], "r+", encoding="utf-8") as stream:
            fcntl.flock(stream, fcntl.LOCK_EX)
            state = json.load(stream)
            delegate = self._task.delegate_to
            event = {"host": host, "module": module, "arguments": arguments, "delegate": delegate}
            state["events"].append(event)
            try:
                stdout = self.simulate(module, arguments, delegate or host, state, event)
                result = {"rc": 0, "stdout": stdout, "changed": False}
            except (AssertionError, KeyError, ValueError) as error:
                result = {"rc": 1, "stdout": "", "failed": True, "msg": str(error)}
                event["error"] = str(error)
            result.update(stdout_lines=result["stdout"].splitlines(), stderr="", stderr_lines=[])
            stream.seek(0)
            json.dump(state, stream)
            stream.truncate()
            return result

    def simulate(self, module, arguments, host, state, event):
        node = state["nodes"][host]
        if module == "command":
            if isinstance(arguments, str):
                argv = shlex.split(arguments)
            elif "argv" in arguments:
                argv = [str(item) for item in arguments["argv"]]
            else:
                argv = shlex.split(arguments.get("cmd", arguments.get("_raw_params", "")))
            event["argv"] = argv
            return self.command(argv, node, state, event)
        if module == "apt":
            packages = arguments.get("name", arguments.get("pkg", []))
            if isinstance(packages, str):
                packages = [packages]
            for package in packages:
                name, _, version = package.partition("=")
                if name in ("kubeadm", "kubelet", "kubectl"):
                    assert node["name"] != state.get("fail_apt"), "Simulated package install failure"
                    match = re.match(r"(\d+\.\d+\.\d+)(?:[*.\-]|$)", version)
                    assert match, f"Kubernetes package is not patch-pinned: {package}"
                    assert version == match.group(1) + "-*", f"Package pattern can match another patch: {package}"
                    node["installed_" + name] = match.group(1)
            return ""
        if module == "systemd_service":
            assert arguments.get("name") == "kubelet", "Unexpected service mutation"
            node["running"] = node["installed_kubelet"]
            node["ready"] = node["name"] != state.get("fail_ready")
            return ""
        if module == "dpkg_selections":
            node.setdefault("holds", {})[arguments["name"]] = arguments["selection"]
            return ""
        if module == "deb822_repository":
            return ""
        raise AssertionError(f"Unimplemented mock module: {module}")

    def command(self, argv, node, state, event):
        if argv == ["kubelet", "--version"]:
            return "Kubernetes v" + node["installed_kubelet"]
        if argv[:2] == ["kubeadm", "version"]:
            return "v" + node["installed_kubeadm"]
        if argv[:2] == ["kubeadm", "upgrade"]:
            operation = argv[2]
            assert operation in ("plan", "apply", "node"), f"Unexpected kubeadm operation: {argv}"
            if operation == "apply":
                version = next(value[1:] for value in argv[3:] if re.fullmatch(r"v\d+\.\d+\.\d+", value))
                state["api_version"] = version
                state["cluster_version"] = version
                node["api_version"] = version
                assert not state.get("fail_apply_after_config"), "Simulated failure after updating kubeadm-config"
            elif operation == "node":
                node["api_version"] = node["installed_kubeadm"]
            return "Upgrade successful"
        assert argv[0] == "kubectl", f"Unexpected executable: {argv}"
        if "--server=https://127.0.0.1:6443" in argv:
            assert "--tls-server-name=kubernetes" in argv, "Loopback is not in the default API certificate SANs"
        args = [value for value in argv[1:] if not value.startswith(("--kubeconfig=", "--server=", "--tls-server-name="))]
        if args[:2] == ["auth", "whoami"]:
            return json.dumps({"status": {"userInfo": {"username": "system:node:" + node["name"]}}})
        if args[:1] == ["version"]:
            return json.dumps({
                "serverVersion": {"gitVersion": "v" + node["api_version"]},
                "clientVersion": {"gitVersion": "v" + node["installed_kubectl"]},
            })
        if args[:1] == ["get"] and any("/readyz" in item for item in args):
            return "ok"
        if "get" in args and "kubeadm-config" in args:
            return json.dumps({"data": {"ClusterConfiguration": json.dumps({"kubernetesVersion": "v" + state["cluster_version"]})}})
        if args[:2] in (["get", "node"], ["get", "nodes"]):
            name = args[2]
            selected = self.by_name(state, name)
            event["observed_node"] = {"name": name, "ready": selected["ready"], "running": selected["running"]}
            return json.dumps({
                "metadata": {"name": selected["name"], "annotations": selected.get("annotations", {})},
                "spec": {"unschedulable": selected["cordoned"]},
                "status": {
                    "nodeInfo": {"kubeletVersion": "v" + selected["running"]},
                    "conditions": [{"type": "Ready", "status": "True" if selected["ready"] else "False"}],
                },
            })
        if args[:1] == ["drain"]:
            assert "--timeout=5m" in args, "Drain must have a bounded timeout"
            assert not any(value.startswith(("--force", "--delete-emptydir-data", "--disable-eviction")) for value in args)
            self.by_name(state, args[1])["cordoned"] = True
            return "node drained"
        if args[:2] == ["annotate", "node"]:
            key, value = args[3].split("=", 1)
            self.by_name(state, args[2]).setdefault("annotations", {})[key] = value
            return "node annotated"
        if args[:1] == ["uncordon"]:
            selected = self.by_name(state, args[1])
            assert selected["ready"], "Uncordon attempted before Ready"
            selected["cordoned"] = False
            return "node uncordoned"
        if args[:1] == ["wait"]:
            names = [item.removeprefix("node/") for item in args if item.startswith("node/")]
            if not names:
                for kind in ("node", "nodes"):
                    if kind in args:
                        position = args.index(kind) + 1
                        if position < len(args) and not args[position].startswith("-"):
                            names = [args[position]]
            if "--all" in args:
                names = [item["name"] for item in state["nodes"].values()]
            assert names, f"Cannot determine wait target: {argv}"
            for name in names:
                selected = self.by_name(state, name)
                assert selected["name"] != state.get("fail_ready"), "Simulated Ready timeout"
                selected["ready"] = True
            return "condition met"
        raise AssertionError(f"Unimplemented kubectl invocation: {argv}")

    @staticmethod
    def by_name(state, name):
        for node in state["nodes"].values():
            if node["name"] == name:
                return node
        raise AssertionError(f"Used inventory alias instead of Kubernetes node name: {name}")
