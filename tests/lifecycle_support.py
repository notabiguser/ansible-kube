"""Execute production roles with real Ansible control flow and no host access."""

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

import yaml


ROOT = Path(__file__).resolve().parents[1]
HOSTS = ("cp1", "cp2", "cp3", "worker1")
DEBIAN_FACTS = {
    "distribution": "Debian",
    "distribution_version": "13.1",
    "distribution_major_version": "13",
    "os_family": "Debian",
    "architecture": "x86_64",
}
SAFE_MODULES = {
    "assert", "debug", "fail", "set_fact", "meta",
    "include_tasks", "import_tasks", "include_role", "import_role",
}


def host_facts(index):
    return {
        **DEBIAN_FACTS,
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


def instrument(value, mock_module):
    """Keep Ansible control flow and route host operations to the chosen simulator."""
    if isinstance(value, list):
        return [instrument(item, mock_module) for item in value]
    if not isinstance(value, dict):
        return value
    result = {}
    for key, child in value.items():
        if not re.fullmatch(r"\w+\.\w+\.\w+", key):
            result[key] = instrument(child, mock_module)
            continue
        module = key.rsplit(".", 1)[-1]
        if key.startswith("ansible.builtin.") and module in SAFE_MODULES:
            result[key] = child
        else:
            result[mock_module] = {"module": module, "arguments": child}
    if "mock_lifecycle" in result:
        # The simulated reset completes immediately. Never start an async connection.
        result.pop("async", None)
        result.pop("poll", None)
    return result


def cluster_inventory(nodevars, **groups):
    hosts = {
        host: {
            **values,
            "ansible_connection": "blocked",
            "ansible_become": False,
            "ansible_python_interpreter": sys.executable,
        }
        for host, values in nodevars.items()
    }
    children = {}
    for group, members in groups.items():
        children[group] = {"hosts": {host: hosts[host] for host in members}}
    return {"all": {"children": {"kube_cluster": {"children": children}}}}


def run_playbook(playbook, *, simulator, inventory, variables, state, limit=None):
    """Run a temporary copy of a playbook and return its result and simulated state."""
    mock_module = f"mock_{simulator}"
    with tempfile.TemporaryDirectory(prefix=f"ansible-kuber-{simulator}-") as directory:
        fixture = Path(directory)
        shutil.copytree(ROOT / "roles", fixture / "roles")
        for path in (fixture / "roles").rglob("*.yml"):
            tasks = yaml.safe_load(path.read_text())
            path.write_text(yaml.safe_dump(instrument(tasks, mock_module), sort_keys=False))
        for plugin_type in ("action_plugins", "connection_plugins"):
            shutil.copytree(ROOT / "tests/fixtures" / plugin_type, fixture / plugin_type,
                            ignore=shutil.ignore_patterns("__pycache__"))
        if (ROOT / "filter_plugins").exists():
            shutil.copytree(ROOT / "filter_plugins", fixture / "filter_plugins")

        if isinstance(playbook, str):
            playbook = yaml.safe_load((ROOT / playbook).read_text())
        else:
            playbook = [dict(play) for play in playbook]
        for play in playbook:
            if play.get("gather_facts", True):
                setup = {"name": "Seed simulated host facts", "ansible.builtin.setup": {}}
                play["pre_tasks"] = [setup, *play.get("pre_tasks", [])]
            play["gather_facts"] = False
        (fixture / "playbook.yml").write_text(yaml.safe_dump(instrument(playbook, mock_module), sort_keys=False))
        (fixture / "inventory.yml").write_text(yaml.safe_dump(inventory, sort_keys=False))
        (fixture / "vars.json").write_text(json.dumps(variables))
        statefile = fixture / "state.json"
        statefile.write_text(json.dumps(state))
        (fixture / "ansible.cfg").write_text(
            "[defaults]\ninventory = inventory.yml\nroles_path = roles\n"
            "action_plugins = action_plugins\nconnection_plugins = connection_plugins\n"
            "retry_files_enabled = False\nforks = 1\n"
        )
        environment = {
            **os.environ,
            "ANSIBLE_CONFIG": str(fixture / "ansible.cfg"),
            "ANSIBLE_INVENTORY": str(fixture / "inventory.yml"),
            "ANSIBLE_LOCAL_TEMP": str(fixture / "tmp"),
            "ANSIBLE_REMOTE_TEMP": str(fixture / "remote-tmp"),
            "ANSIBLE_HOME": str(fixture / "ansible-home"),
            "XDG_CACHE_HOME": str(fixture / "cache"),
            "ANSIBLE_NOCOLOR": "1",
            f"{simulator.upper()}_TEST_STATE": str(statefile),
        }
        command = ["ansible-playbook", "playbook.yml", "-e", "@vars.json"]
        if limit is not None:
            command.extend(["--limit", limit])
        result = subprocess.run(command, cwd=fixture, env=environment, capture_output=True, text=True, timeout=90)
        return result, json.loads(statefile.read_text())


def run_lifecycle(playbook, *, variables=None, facts=None, state=None, limit=None):
    nodevars = {}
    for index, host in enumerate(HOSTS):
        nodevars[host] = {
            "ansible_user": "debian",
            "ansible_host": f"192.168.1.{101 + index}",
            "preflight_node_name": f"node-{index + 1}",
            "test_facts": {**host_facts(index), **(facts or {}).get(host, {})},
        }
    inventory = cluster_inventory(nodevars, kube_control_planes=HOSTS[:3], kube_workers=HOSTS[3:])
    defaults = yaml.safe_load((ROOT / "group_vars/kube_cluster.yml").read_text())
    defaults.update({
        "init_control_plane_ready_retries": 1, "init_control_plane_ready_delay": 0,
        "verify_ready_retries": 1, "verify_ready_delay": 0,
        "kube_vip_ready_retries": 1, "kube_vip_ready_delay": 0,
    })
    defaults.update(variables or {})
    return run_playbook(playbook, simulator="lifecycle", inventory=inventory, variables=defaults,
                        state=state or lifecycle_state(), limit=limit)
