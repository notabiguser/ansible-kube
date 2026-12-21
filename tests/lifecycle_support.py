"""Execute production roles with real Ansible control flow and no host access."""

import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

import yaml

from test_upgrade import ROOT, instrument


HOSTS = ("cp1", "cp2", "cp3", "worker1")


def host_facts(index):
    return {
        "distribution": "Debian",
        "distribution_version": "13.1",
        "distribution_major_version": "13",
        "os_family": "Debian",
        "architecture": "x86_64",
        "nodename": f"node-{index + 1}",
        "hostname": f"node-{index + 1}",
        "fqdn": f"node-{index + 1}.example.test",
        "processor_vcpus": 4,
        "memtotal_mb": 4096,
        "swaptotal_mb": 0,
        "interfaces": ["ens18", "lo"],
        "all_ipv4_addresses": [f"192.168.1.{101 + index}"],
        "default_ipv4": {
            "address": f"192.168.1.{101 + index}",
            "interface": "ens18",
            "netmask": "255.255.255.0",
            "network": "192.168.1.0",
        },
    }


def lifecycle_state():
    return {"events": [], "nodes": {
        host: {"name": f"node-{index + 1}", "ready": True, "registered": True,
               "control_plane": host in HOSTS[:3], "files": {}}
        for index, host in enumerate(HOSTS)
    }, "cilium_cli": "v0.20.2", "cilium_version": "1.20.4"}


def role_play(role, hosts="kube_cluster", tasks_from=None):
    return [{"name": "Exercise production role", "hosts": hosts,
             "any_errors_fatal": True, "tasks": [{"name": "Run production role", "ansible.builtin.include_role": {
                 "name": role, **({"tasks_from": tasks_from} if tasks_from else {})}}]}]


def instrument_lifecycle(value):
    value = instrument(value)
    if isinstance(value, list):
        return [instrument_lifecycle(item) for item in value]
    if isinstance(value, dict):
        result = {("mock_lifecycle" if key == "mock_upgrade" else key): instrument_lifecycle(item)
                  for key, item in value.items()}
        if "mock_lifecycle" in result:
            # Simulated effects complete immediately; production polling must not
            # launch an async transport that could bypass the blocked connection.
            result.pop("async", None)
            result.pop("poll", None)
        return result
    return value


def run_lifecycle(playbook, *, variables=None, facts=None, state=None, limit=None):
    """Instrument only effects; keep the production assertions and task ordering."""
    with tempfile.TemporaryDirectory(prefix="ansible-kuber-lifecycle-") as directory:
        fixture = Path(directory)
        shutil.copytree(ROOT / "roles", fixture / "roles")
        for path in (fixture / "roles").rglob("*.yml"):
            path.write_text(yaml.safe_dump(instrument_lifecycle(yaml.safe_load(path.read_text())), sort_keys=False))
        for plugin_type in ("action_plugins", "connection_plugins"):
            shutil.copytree(ROOT / "tests/fixtures" / plugin_type, fixture / plugin_type,
                            ignore=shutil.ignore_patterns("__pycache__"))
        if (ROOT / "filter_plugins").exists():
            shutil.copytree(ROOT / "filter_plugins", fixture / "filter_plugins")
        if isinstance(playbook, str):
            playbook = yaml.safe_load((ROOT / playbook).read_text())
        for play in playbook:
            if play.get("gather_facts", True):
                play["pre_tasks"] = [{"name": "Seed simulated host facts", "ansible.builtin.setup": {}}] + play.get("pre_tasks", [])
            play["gather_facts"] = False
        (fixture / "playbook.yml").write_text(yaml.safe_dump(instrument_lifecycle(playbook), sort_keys=False))
        nodevars = {}
        for index, host in enumerate(HOSTS):
            nodevars[host] = {
                "ansible_connection": "blocked", "ansible_become": False,
                "ansible_python_interpreter": sys.executable, "ansible_user": "debian",
                "ansible_host": f"192.168.1.{101 + index}",
                "preflight_node_name": f"node-{index + 1}",
                "test_facts": {**host_facts(index), **(facts or {}).get(host, {})},
            }
        inventory = {"all": {"children": {"kube_cluster": {"children": {
            "kube_control_planes": {"hosts": {host: nodevars[host] for host in HOSTS[:3]}},
            "kube_workers": {"hosts": {HOSTS[3]: nodevars[HOSTS[3]]}},
        }}}}}
        (fixture / "inventory.yml").write_text(yaml.safe_dump(inventory, sort_keys=False))
        defaults = yaml.safe_load((ROOT / "group_vars/kube_cluster.yml").read_text())
        defaults.update({"init_control_plane_ready_retries": 1, "init_control_plane_ready_delay": 0,
                         "verify_ready_retries": 1, "verify_ready_delay": 0,
                         "kube_vip_ready_retries": 1, "kube_vip_ready_delay": 0})
        defaults.update(variables or {})
        (fixture / "vars.json").write_text(json.dumps(defaults))
        statefile = fixture / "state.json"
        statefile.write_text(json.dumps(copy.deepcopy(state or lifecycle_state())))
        (fixture / "ansible.cfg").write_text(
            "[defaults]\ninventory = inventory.yml\nroles_path = roles\n"
            "action_plugins = action_plugins\nconnection_plugins = connection_plugins\n"
            "retry_files_enabled = False\nforks = 1\n"
        )
        environment = {**os.environ,
            "ANSIBLE_CONFIG": str(fixture / "ansible.cfg"),
            "ANSIBLE_INVENTORY": str(fixture / "inventory.yml"),
            "ANSIBLE_LOCAL_TEMP": str(fixture / "tmp"), "ANSIBLE_REMOTE_TEMP": str(fixture / "remote-tmp"),
            "ANSIBLE_HOME": str(fixture / "ansible-home"), "XDG_CACHE_HOME": str(fixture / "cache"),
            "ANSIBLE_NOCOLOR": "1", "LIFECYCLE_TEST_STATE": str(statefile),
        }
        command = ["ansible-playbook", "playbook.yml", "-e", "@vars.json"]
        if limit:
            command.extend(["--limit", limit])
        result = subprocess.run(command, cwd=fixture, env=environment, capture_output=True, text=True, timeout=90)
        return result, json.loads(statefile.read_text())
