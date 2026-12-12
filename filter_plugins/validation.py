"""Validate the project's IPv4 network and node-name contract without extra collections."""

import ipaddress
import re


def kube_network_errors(config):
    errors = []
    node_addresses = config.get("node_addresses", [])
    if len(set(node_addresses)) != len(node_addresses):
        errors.append("Cluster nodes must have unique IPv4 addresses")
    networks = {}
    for key in ("pod_cidr", "service_cidr"):
        try:
            network = ipaddress.ip_network(config[key], strict=True)
            if network.version != 4:
                raise ValueError("IPv4 is required")
            networks[key] = network
        except (KeyError, ValueError, TypeError) as error:
            errors.append(f"Invalid {key}: {error}")
    if len(networks) == 2 and networks["pod_cidr"].overlaps(networks["service_cidr"]):
        errors.append("Pod and service networks overlap")
    try:
        vip = ipaddress.IPv4Address(config["vip"])
        if vip.is_multicast or vip.is_unspecified or vip.is_loopback:
            raise ValueError("VIP must be a unicast interface address")
    except (KeyError, ValueError, TypeError) as error:
        errors.append(f"Invalid VIP: {error}")
        return errors
    for name, network in networks.items():
        if vip in network:
            errors.append(f"VIP overlaps {name}")
        for address in config.get("node_addresses", []):
            try:
                if ipaddress.IPv4Address(address) in network:
                    errors.append(f"Node address {address} overlaps {name}")
            except ipaddress.AddressValueError:
                errors.append(f"Invalid node IPv4 address: {address}")
    if str(vip) in config.get("node_addresses", []):
        errors.append("VIP is already assigned to a cluster node")
    if config.get("interface_cidr"):
        try:
            interface = ipaddress.IPv4Interface(config["interface_cidr"])
            if vip == interface.ip:
                errors.append("VIP is already assigned to the host interface")
            if config.get("check_vip_subnet", False):
                if vip not in interface.network or vip in (interface.network.network_address, interface.network.broadcast_address):
                    errors.append("ARP VIP must be a usable address in the control-plane interface subnet")
            for name, network in networks.items():
                if interface.network.overlaps(network):
                    errors.append(f"Host interface network overlaps {name}")
        except (ValueError, TypeError) as error:
            errors.append(f"Invalid interface network: {error}")
    return errors


def kube_node_name_valid(name):
    return (
        isinstance(name, str)
        and 0 < len(name) <= 253
        and all(re.fullmatch(r"[a-z0-9](?:[-a-z0-9]{0,61}[a-z0-9])?", label) for label in name.split("."))
    )


class FilterModule:
    def filters(self):
        return {"kube_network_errors": kube_network_errors, "kube_node_name_valid": kube_node_name_valid}
