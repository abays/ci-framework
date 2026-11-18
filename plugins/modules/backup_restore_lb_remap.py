#!/usr/bin/python

# Copyright: (c) 2026, Red Hat
# GNU General Public License v3.0+ (see COPYING or
# https://www.gnu.org/licenses/gpl-3.0.txt)

from __future__ import absolute_import, division, print_function

__metaclass__ = type

DOCUMENTATION = r"""
---
module: backup_restore_lb_remap
short_description: Build Velero rules that move restored LoadBalancer IPs to new pools

description:
- Reads the extracted contents of a Velero backup and finds the MetalLB
  addresses (C(metallb.universe.tf/loadBalancerIPs)) that the restored
  resources request, per C(metallb.universe.tf/address-pool).
- Compares them with the addresses of the destination cluster's pools. When a
  pool does not hold them, every address of that pool is mapped, in order, to
  an address of the destination pool, and a JSON patch rule is produced for
  each string of a restored resource that contains one of them.
- Only resources labelled C(backup.openstack.org/restore=true) are considered.
  Pools that already hold all their addresses are left alone, so restoring
  into a cluster with the same networks produces no rules.

author:
  - Red Hat

options:
  backup_dir:
    description:
      - Directory holding the extracted backup contents, which has a
        C(resources) directory.
    required: true
    type: path
  namespace:
    description:
      - Namespace whose resources are restored.
    required: true
    type: str
  pools:
    description:
      - Destination MetalLB pools, as a mapping of pool name to the list of
        C(spec.addresses) entries (C(first-last) ranges or CIDRs).
    required: true
    type: dict
"""

EXAMPLES = r"""
- name: Work out the LoadBalancer IP rewrites
  cifmw.general.backup_restore_lb_remap:
    backup_dir: /tmp/openstack-restore-abc/contents
    namespace: openstack
    pools:
      internalapi: ["172.17.0.210-172.17.0.219"]
"""

RETURN = r"""
mapping:
    description: Old to new address, per pool name.
    type: dict
    returned: always
    sample: {"internalapi": {"172.17.0.80": "172.17.0.210"}}
rules:
    description: Velero resource modifier rules that apply the mapping.
    type: list
    returned: always
"""

import ipaddress
import itertools
import json
import os
import re

from ansible.module_utils.basic import AnsibleModule

LB_KEY = "metallb.universe.tf/loadBalancerIPs"
POOL_KEY = "metallb.universe.tf/address-pool"
RESTORE_LABEL = "backup.openstack.org/restore"
LAST_APPLIED = "kubectl.kubernetes.io/last-applied-configuration"
MAX_POOL_SIZE = 65536


def expand_pool(addresses):
    """Return the ordered addresses of a MetalLB pool."""
    result = []
    for entry in addresses:
        entry = entry.strip()
        if "-" in entry:
            first, last = (ipaddress.ip_address(a.strip()) for a in entry.split("-"))
            count = int(last) - int(first) + 1
            result.extend(
                ipaddress.ip_address(int(first) + i)
                for i in range(min(count, MAX_POOL_SIZE))
            )
        else:
            network = ipaddress.ip_network(entry, strict=False)
            result.extend(itertools.islice(network, MAX_POOL_SIZE))
    return [str(a) for a in result]


def walk(node, path=()):
    """Yield (path, value) for every string below node, skipping noise."""
    if isinstance(node, dict):
        for key, value in node.items():
            if not path and key == "status":
                continue
            if path == ("metadata",) and key == "managedFields":
                continue
            if path == ("metadata", "annotations") and key == LAST_APPLIED:
                continue
            yield from walk(value, path + (key,))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from walk(value, path + (index,))
    elif isinstance(node, str):
        yield path, node


def annotation_dicts(node):
    if isinstance(node, dict):
        if LB_KEY in node and POOL_KEY in node:
            yield node
        for key, value in node.items():
            if key not in ("status", "managedFields"):
                yield from annotation_dicts(value)
    elif isinstance(node, list):
        for value in node:
            yield from annotation_dicts(value)


def split_ips(value):
    return [ip.strip() for ip in str(value).split(",") if ip.strip()]


def load_restored(backup_dir, namespace):
    """Return (groupResource, object) for each restored resource."""
    base = os.path.join(backup_dir, "resources")
    found = []
    for group_resource in sorted(os.listdir(base)):
        ns_dir = os.path.join(base, group_resource, "namespaces", namespace)
        if not os.path.isdir(ns_dir):
            continue
        for name in sorted(os.listdir(ns_dir)):
            if not name.endswith(".json"):
                continue
            with open(os.path.join(ns_dir, name), encoding="utf-8") as handle:
                obj = json.load(handle)
            labels = obj.get("metadata", {}).get("labels") or {}
            if labels.get(RESTORE_LABEL) == "true":
                found.append((group_resource, obj))
    return found


def build_mapping(restored, pools):
    """Return {pool: {old: new}} for the pools that need a rewrite."""
    requested = {}
    for _, obj in restored:
        for annotations in annotation_dicts(obj.get("spec", {})):
            requested.setdefault(annotations[POOL_KEY], set()).update(
                split_ips(annotations[LB_KEY])
            )

    mapping = {}
    for pool, olds in sorted(requested.items()):
        if pool not in pools:
            raise ValueError(
                f"the backup uses MetalLB pool {pool} but the destination cluster "
                "has no pool with that name"
            )
        available = expand_pool(pools[pool])
        if all(ip in available for ip in olds):
            continue
        ordered = sorted(olds, key=lambda ip: ipaddress.ip_address(ip))
        if len(ordered) > len(available):
            raise ValueError(
                f"the backup needs {len(ordered)} addresses from pool {pool} but the "
                f"destination pool only has {len(available)}"
            )
        mapping[pool] = dict(zip(ordered, available))
    return mapping


def build_rules(restored, namespace, mapping):
    flat = {old: new for pool in mapping.values() for old, new in pool.items()}
    if not flat:
        return []
    pattern = re.compile(
        r"(?<![\d.])(" + "|".join(re.escape(ip) for ip in flat) + r")(?![\d.])"
    )

    def escape(key):
        return str(key).replace("~", "~0").replace("/", "~1")

    rules = []
    for group_resource, obj in restored:
        patches = []
        for path, value in walk(obj):
            new = pattern.sub(lambda match: flat[match.group(1)], value)
            if new != value:
                patches.append(
                    {
                        "operation": "replace",
                        "path": "/" + "/".join(escape(p) for p in path),
                        "value": new,
                    }
                )
        if patches:
            rules.append(
                {
                    "conditions": {
                        "groupResource": group_resource,
                        "resourceNameRegex": "^%s$"
                        % obj["metadata"]["name"].replace(".", r"\."),
                        "namespaces": [namespace],
                    },
                    "patches": patches,
                }
            )
    return rules


def run_module():
    module = AnsibleModule(
        argument_spec={
            "backup_dir": {"type": "path", "required": True},
            "namespace": {"type": "str", "required": True},
            "pools": {"type": "dict", "required": True},
        },
        supports_check_mode=True,
    )
    params = module.params
    if not os.path.isdir(os.path.join(params["backup_dir"], "resources")):
        module.fail_json(msg=f"No resources directory in {params['backup_dir']}")

    try:
        restored = load_restored(params["backup_dir"], params["namespace"])
        mapping = build_mapping(restored, params["pools"])
        rules = build_rules(restored, params["namespace"], mapping)
    except (ValueError, OSError) as err:
        module.fail_json(msg=f"Cannot map the LoadBalancer IPs: {err}")

    module.exit_json(changed=False, mapping=mapping, rules=rules)


def main():
    run_module()


if __name__ == "__main__":
    main()
