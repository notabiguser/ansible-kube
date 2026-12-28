"""Validate invalid-network behavior directly against the production filters."""

import importlib.util
import unittest

from lifecycle_support import ROOT


spec = importlib.util.spec_from_file_location("cluster_validation", ROOT / "filter_plugins/validation.py")
validation = importlib.util.module_from_spec(spec)
spec.loader.exec_module(validation)


class ClusterValidationTests(unittest.TestCase):
    def config(self, **changes):
        return {"vip": "192.168.1.100", "pod_cidr": "10.244.0.0/16", "service_cidr": "10.96.0.0/12",
                "node_addresses": ["192.168.1.101", "192.168.1.102"], "interface_cidr": "192.168.1.101/24",
                "check_vip_subnet": True, **changes}

    def test_disjoint_ipv4_configuration_is_valid(self):
        self.assertEqual(validation.kube_network_errors(self.config()), [])

    def test_rejects_invalid_cidrs_and_ipv6(self):
        for value in ("not-a-network", "10.244.0.1/16", "fd00::/64"):
            with self.subTest(value=value):
                self.assertTrue(any("Invalid pod_cidr" in message for message in
                                    validation.kube_network_errors(self.config(pod_cidr=value))))

    def test_rejects_overlap_even_when_the_node_address_is_outside_the_pod_cidr(self):
        errors = validation.kube_network_errors(self.config(pod_cidr="192.168.2.0/24", interface_cidr="192.168.1.101/16"))
        self.assertTrue(any("Host interface network overlaps" in error for error in errors))

    def test_rejects_service_overlap_and_vip_inside_pods(self):
        self.assertTrue(any("Pod and service networks overlap" in error for error in
                            validation.kube_network_errors(self.config(service_cidr="10.244.0.0/17"))))
        self.assertTrue(any("VIP overlaps pod_cidr" in error for error in
                            validation.kube_network_errors(self.config(vip="10.244.0.100"))))

    def test_arp_vip_must_be_a_usable_unassigned_local_address(self):
        for vip in ("192.168.2.100", "192.168.1.0", "192.168.1.255", "192.168.1.101", "127.0.0.1", "224.0.0.1"):
            with self.subTest(vip=vip):
                self.assertTrue(validation.kube_network_errors(self.config(vip=vip)))

    def test_rejects_two_inventory_hosts_using_the_same_node_address(self):
        self.assertTrue(any("unique" in error or "duplicate" in error.lower() for error in
                            validation.kube_network_errors(self.config(node_addresses=["192.168.1.101", "192.168.1.101"]))))

    def test_names_use_kubernetes_dns_subdomain_rules(self):
        for name in ("worker-1", "worker-1.example.test", "a", "1"):
            self.assertTrue(validation.kube_node_name_valid(name), name)
        for name in ("UPPER", "bad_name", "-prefix", "suffix-", "a..b", "a" * 64, "", None):
            self.assertFalse(validation.kube_node_name_valid(name), name)


if __name__ == "__main__":
    unittest.main()
