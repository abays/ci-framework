# Copyright: (c) 2026, Red Hat

# GNU General Public License v3.0+ (see COPYING or
# https://www.gnu.org/licenses/gpl-3.0.txt)
from __future__ import absolute_import, division, print_function

import json
import os
import tempfile

from ansible_collections.cifmw.general.tests.unit.utils import (
    ModuleBaseTestCase,
    set_module_args,
    AnsibleExitJson,
    AnsibleFailJson,
)
from ansible_collections.cifmw.general.plugins.modules import backup_restore_lb_remap

LB = "metallb.universe.tf/loadBalancerIPs"
POOL = "metallb.universe.tf/address-pool"


def _service(ip):
    return {
        "override": {"metadata": {"annotations": {LB: ip, POOL: "internalapi"}}},
    }


CONTROLPLANE = {
    "metadata": {
        "name": "controlplane",
        "labels": {"backup.openstack.org/restore": "true"},
        "managedFields": [{"manager": "x", "fieldsV1": {"f:" + LB: {}}}],
    },
    "spec": {
        "keystone": _service("172.17.0.80"),
        "nova": _service("172.17.0.80"),
        "rabbitmq": _service("172.17.0.85"),
    },
    "status": {"note": "172.17.0.80"},
}

DNSDATA = {
    "metadata": {
        "name": "dns-svc",
        "labels": {"backup.openstack.org/restore": "true"},
    },
    "spec": {
        "hosts": [
            {"ip": "172.17.0.80", "hostnames": ["keystone"]},
            {"ip": "172.17.0.85", "hostnames": ["rabbitmq"]},
            {"ip": "172.17.0.8", "hostnames": ["unrelated"]},
        ]
    },
}

NOT_RESTORED = {
    "metadata": {"name": "keystone-internal", "labels": {}},
    "spec": {"loadBalancerIP": "172.17.0.80"},
}


class TestBackupRestoreLbRemap(ModuleBaseTestCase):

    def _tree(self, td):
        for group_resource, obj in (
            ("openstackcontrolplanes.core.openstack.org", CONTROLPLANE),
            ("dnsdata.network.openstack.org", DNSDATA),
            ("services", NOT_RESTORED),
        ):
            ns_dir = os.path.join(td, "resources", group_resource, "namespaces", "ns")
            os.makedirs(ns_dir)
            path = os.path.join(ns_dir, obj["metadata"]["name"] + ".json")
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(obj, handle)
        return td

    def _run(self, td, pools):
        set_module_args({"backup_dir": td, "namespace": "ns", "pools": pools})
        with self.assertRaises(AnsibleExitJson) as ctx:
            backup_restore_lb_remap.run_module()
        return ctx.exception.args[0]

    def test_remaps_into_destination_pool(self):
        with tempfile.TemporaryDirectory() as td:
            result = self._run(
                self._tree(td), {"internalapi": ["172.17.0.210-172.17.0.219"]}
            )
        self.assertEqual(
            result["mapping"],
            {
                "internalapi": {
                    "172.17.0.80": "172.17.0.210",
                    "172.17.0.85": "172.17.0.211",
                }
            },
        )
        rules = {r["conditions"]["groupResource"]: r for r in result["rules"]}
        self.assertEqual(
            sorted(rules),
            [
                "dnsdata.network.openstack.org",
                "openstackcontrolplanes.core.openstack.org",
            ],
        )
        ctlplane = rules["openstackcontrolplanes.core.openstack.org"]
        self.assertEqual(ctlplane["conditions"]["resourceNameRegex"], "^controlplane$")
        key = "metadata/annotations/metallb.universe.tf~1loadBalancerIPs"
        self.assertEqual(
            {(p["path"], p["value"]) for p in ctlplane["patches"]},
            {
                ("/spec/keystone/override/" + key, "172.17.0.210"),
                ("/spec/nova/override/" + key, "172.17.0.210"),
                ("/spec/rabbitmq/override/" + key, "172.17.0.211"),
            },
        )
        dns = rules["dnsdata.network.openstack.org"]
        self.assertEqual(
            [(p["path"], p["value"]) for p in dns["patches"]],
            [
                ("/spec/hosts/0/ip", "172.17.0.210"),
                ("/spec/hosts/1/ip", "172.17.0.211"),
            ],
        )

    def test_same_addresses_need_no_rules(self):
        with tempfile.TemporaryDirectory() as td:
            result = self._run(
                self._tree(td), {"internalapi": ["172.17.0.80-172.17.0.90"]}
            )
        self.assertEqual(result["mapping"], {})
        self.assertEqual(result["rules"], [])

    def test_cidr_pool(self):
        with tempfile.TemporaryDirectory() as td:
            result = self._run(self._tree(td), {"internalapi": ["10.1.0.0/28"]})
        self.assertEqual(result["mapping"]["internalapi"]["172.17.0.80"], "10.1.0.0")

    def test_missing_pool_fails(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            set_module_args({"backup_dir": td, "namespace": "ns", "pools": {}})
            with self.assertRaises(AnsibleFailJson) as ctx:
                backup_restore_lb_remap.run_module()
        self.assertIn("internalapi", ctx.exception.args[0]["msg"])

    def test_pool_too_small_fails(self):
        with tempfile.TemporaryDirectory() as td:
            self._tree(td)
            set_module_args(
                {
                    "backup_dir": td,
                    "namespace": "ns",
                    "pools": {"internalapi": ["172.17.0.210-172.17.0.210"]},
                }
            )
            with self.assertRaises(AnsibleFailJson) as ctx:
                backup_restore_lb_remap.run_module()
        self.assertIn("only has 1", ctx.exception.args[0]["msg"])
