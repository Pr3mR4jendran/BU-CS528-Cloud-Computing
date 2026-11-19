import argparse
from contextlib import ExitStack, closing, redirect_stdout
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
import io
import json
from pathlib import Path
import tempfile
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch

from google.api_core.exceptions import NotFound

import client
from deploy import Gcloud, drop_resource
from http_contract import ZONE_HEADER
from infrastructure import Topology, startup_scripts, validate_config
from server import instance_zone, make_handler
from service import FileService


class ZoneAndClientTests(unittest.TestCase):
    def test_zone_is_read_from_the_metadata_path(self):
        response = Mock(headers={"Metadata-Flavor": "Google"})
        response.read.return_value = b"projects/123456789/zones/us-central1-b"
        opener = Mock()
        opener.open.return_value.__enter__ = Mock(return_value=response)
        opener.open.return_value.__exit__ = Mock(return_value=False)
        with patch("server.build_opener", return_value=opener):
            self.assertEqual(instance_zone(), "us-central1-b")
        request = opener.open.call_args.args[0]
        self.assertTrue(request.full_url.endswith("/instance/zone"))
        self.assertEqual(request.get_header("Metadata-flavor"), "Google")

    def test_real_http_responses_carry_zone_and_preserve_hw4_behavior(self):
        bucket = Mock()
        blob = bucket.blob.return_value
        blob.content_type = "text/html"
        blob.download_as_bytes.return_value = b"<html>sample</html>"
        publisher, logger = Mock(), Mock()
        config = dict(bucketName="test-bucket", objectPrefix="pages/",
                      topicPath="projects/course-test/topics/denials")
        service = FileService(config, bucket, publisher, logger)
        zone = "us-central1-a"
        with ThreadingHTTPServer(("127.0.0.1", 0), make_handler(service, zone)) as server, ExitStack() as cleanup:
            thread = Thread(target=server.serve_forever, daemon=True)
            thread.start()
            cleanup.callback(thread.join)
            cleanup.callback(server.shutdown)
            target = ("127.0.0.1", server.server_port)
            allowed = client.get_file(target, 1, "/pages/0.html", "Canada", 2, (zone,))
            denied = client.get_file(target, 2, "/pages/0.html", "Iran", 2, (zone,))
            self.assertEqual((allowed["status"], allowed["zone"], allowed["error"]), (200, zone, None))
            self.assertEqual((denied["status"], denied["zone"], denied["error"]), (400, zone, None))
            published = json.loads(publisher.publish.call_args.args[1])
            self.assertEqual(published["event_id"], denied["requestId"])
            blob.download_as_bytes.side_effect = NotFound("missing")
            for method, path, headers, status in (
                ("GET", "/healthz", {}, 200),
                ("GET", "/pages/99.html", {}, 404),
                ("PATCH", "/pages/0.html", {}, 501),
                ("POST", "/", {"Content-Length": "x"}, 400),
            ):
                with self.subTest(method=method, status=status):
                    with closing(HTTPConnection(*target, timeout=2)) as connection:
                        connection.request(method, path, headers=headers)
                        with connection.getresponse() as response:
                            self.assertEqual(response.status, status)
                            self.assertEqual(response.getheader(ZONE_HEADER), zone)
                            response.read()

    def test_slow_request_does_not_delay_the_next_slot(self):
        args = argparse.Namespace(seed=0, count=2, index=0, max_index=None, prefix="pages/",
                                  timeout=2, zones=())
        starts = {}

        def sample(target, sequence, path, country, timeout, zones):
            starts[sequence] = time.monotonic()
            if sequence == 1:
                time.sleep(1.6)
            return dict(sequence=sequence, startedAtUtc=client.utc_now(), path=path, status=200,
                        zone="us-central1-a", latencyMs=0, error=None)

        stream = io.StringIO()
        with patch("client.get_file", side_effect=sample), redirect_stdout(io.StringIO()):
            counts, errors = client.run_samples(args, ("127.0.0.1", 8080), ["Canada"], stream)
        self.assertAlmostEqual(starts[2] - starts[1], 1, delta=0.3)
        self.assertEqual([json.loads(line)["sequence"] for line in stream.getvalue().splitlines()], [2, 1])
        self.assertEqual((dict(counts), errors), ({"us-central1-a": 2}, 0))


class TopologyTests(unittest.TestCase):
    def setUp(self):
        config = dict(projectId="course-test", account="student@example.com", bucketName="test-bucket",
                      objectPrefix="pages/", region="us-central1", zones=["us-central1-a", "us-central1-b"],
                      maxFileIndex=11999, machineType="e2-micro", port=8080, clientIp="8.8.8.8")
        self.topology = Topology(validate_config(config), "aabbccddee")

    def test_backend_resources_use_two_zones_and_http_health_check(self):
        topology = self.topology
        health = next(resource for resource in topology.base if resource.name == topology.health_check)
        self.assertEqual(health.command("create")[:4], ["compute", "health-checks", "create", "http"])
        self.assertIn("--request-path=/healthz", health.command("create"))
        self.assertIn(topology.region_flag, health.command("describe"))
        instances = [resource for resource in topology.compute if resource.kind == "compute instances"]
        self.assertEqual({resource.scope for resource in instances},
                         {("--zone=us-central1-a",), ("--zone=us-central1-b",)})
        self.assertTrue(all("--no-address" in vm.command("create") for vm in instances))
        self.assertTrue(all("--keep-disks=all" in vm.command("delete") for vm in instances))
        self.assertIn("systemctl enable --now cs528-hw8-server.service", startup_scripts(topology)["server.sh"])

    def test_regional_ipv4_reservation_omits_ip_version(self):
        topology = self.topology
        address = next(resource for resource in topology.base if resource.name == topology.address)
        command = address.command("create")
        self.assertIn(topology.region_flag, command)
        self.assertNotIn("--ip-version", [argument.split("=", 1)[0] for argument in command])

    def test_cleanup_checks_owner_before_deleting(self):
        resource = self.topology.load_balancer[1]
        with tempfile.TemporaryDirectory() as directory:
            gc = Gcloud(self.topology, Path(directory))
            gc.json = Mock(return_value={"description": "other owner"})
            gc.run = Mock()
            with self.assertRaisesRegex(RuntimeError, "Ownership mismatch"):
                drop_resource(gc, resource)
            gc.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
