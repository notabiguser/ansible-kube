"""Check rendered Kubernetes configuration, not copies of its Jinja source."""

import json
import unittest

from jinja2 import Environment, StrictUndefined
import yaml

from lifecycle_support import host_facts
from test_upgrade import ROOT


def render(relative_path, **overrides):
    variables = {
        "ansible_facts": host_facts(0), "kube_version": "1.36.1",
        "kube_vip_address": "192.168.1.100", "kube_vip_version": "v1.3.1",
        "kube_pod_cidr": "10.244.0.0/16", "kube_service_cidr": "10.96.0.0/12",
        "kube_dns_domain": "cluster.local", "kube_vip_kubeconfig": "/etc/kubernetes/admin.conf",
        "kube_vip_interface": "ens18",
    }
    defaults_path = ROOT / "roles/kube_vip/defaults/main.yml"
    variables = {**yaml.safe_load(defaults_path.read_text()), **variables, **overrides}
    environment = Environment(undefined=StrictUndefined)
    environment.filters["to_json"] = json.dumps
    environment.filters["to_nice_yaml"] = lambda value, **kwargs: yaml.safe_dump(value, sort_keys=False)
    return list(yaml.safe_load_all(environment.from_string((ROOT / relative_path).read_text()).render(variables)))


class ConfigurationTemplateTests(unittest.TestCase):
    def test_kubeadm_config_pins_version_endpoint_and_networks(self):
        documents = render("roles/init_control_plane/templates/kubeadm-config.j2", kube_node_name="chosen-node")
        by_kind = {document["kind"]: document for document in documents}
        cluster = by_kind["ClusterConfiguration"]
        init = by_kind["InitConfiguration"]
        self.assertEqual(cluster["apiVersion"], "kubeadm.k8s.io/v1beta4")
        self.assertEqual(cluster["kubernetesVersion"].removeprefix("v"), "1.36.1")
        self.assertEqual(cluster["controlPlaneEndpoint"], "192.168.1.100:6443")
        self.assertEqual(cluster["networking"], {
            "podSubnet": "10.244.0.0/16", "serviceSubnet": "10.96.0.0/12", "dnsDomain": "cluster.local",
        })
        self.assertEqual(init["nodeRegistration"]["name"], "chosen-node")
        self.assertEqual(init["nodeRegistration"]["criSocket"], "unix:///run/containerd/containerd.sock")

    def test_kubeadm_node_identity_defaults_to_the_lowercase_machine_name(self):
        documents = render("roles/init_control_plane/templates/kubeadm-config.j2",
                           ansible_facts={**host_facts(0), "nodename": "ACTUAL-NODE"})
        init = next(document for document in documents if document["kind"] == "InitConfiguration")
        self.assertEqual(init["nodeRegistration"]["name"], "actual-node")

    def test_kube_vip_manifest_is_a_bounded_readonly_configuration(self):
        pod, = render("roles/kube_vip/templates/kube-vip.j2")
        self.assertEqual(pod["kind"], "Pod")
        self.assertNotIn("status", pod)
        container, = pod["spec"]["containers"]
        environment = {item["name"]: item["value"] for item in container["env"] if "value" in item}
        self.assertTrue(all(isinstance(value, str) for value in environment.values()))
        self.assertEqual(environment["address"], "192.168.1.100")
        self.assertEqual(environment["vip_interface"], "ens18")
        self.assertEqual(environment["vip_arp"], "true")
        self.assertEqual(container["image"], "ghcr.io/kube-vip/kube-vip:v1.3.1")
        self.assertTrue(container["resources"]["requests"]["cpu"])
        self.assertTrue(container["resources"]["requests"]["memory"])
        kubeconfig_mount = next(mount for mount in container["volumeMounts"] if mount["name"] == "kubeconfig")
        self.assertTrue(kubeconfig_mount["readOnly"])
        kubeconfig_volume = next(volume for volume in pod["spec"]["volumes"] if volume["name"] == "kubeconfig")
        self.assertEqual(kubeconfig_volume["hostPath"]["path"], "/etc/kubernetes/admin.conf")


if __name__ == "__main__":
    unittest.main()
