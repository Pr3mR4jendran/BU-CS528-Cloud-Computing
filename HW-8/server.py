"""Run the HW-8 file server on a Compute Engine VM."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

from google.cloud import logging as cloud_logging, pubsub_v1, storage

from http_contract import ZONE_HEADER, ZONE_NAME
from service import FileService, RequestLogger

METADATA_ZONE_URL = "http://169.254.169.254/computeMetadata/v1/instance/zone"


def instance_zone():
    request = Request(METADATA_ZONE_URL, headers={"Metadata-Flavor": "Google"})
    with build_opener(ProxyHandler({})).open(request, timeout=3) as response:
        if response.headers.get("Metadata-Flavor") != "Google":
            raise RuntimeError("Compute Engine metadata response is missing its flavor header.")
        value = response.read(256).decode("ascii").strip()
    _, separator, zone = value.rpartition("/zones/")
    if not separator or not ZONE_NAME.fullmatch(zone):
        raise RuntimeError("Compute Engine returned an invalid instance zone.")
    return zone


def make_handler(service, zone):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format, *args):
            pass  # FileService emits structured request records instead.

        def setup(self):
            super().setup()
            self.connection.settimeout(30)

        def end_headers(self):
            self.send_header(ZONE_HEADER, zone)
            super().end_headers()

        def dispatch(self):
            body = b""
            if self.command == "POST":
                try:
                    size = int(self.headers.get("Content-Length", "0"))
                    if size < 0 or size > 16384 or self.headers.get("Transfer-Encoding"):
                        raise ValueError("POST needs a Content-Length of at most 16384 bytes.")
                    body = self.rfile.read(size)
                    if len(body) != size:
                        raise ValueError("Incomplete POST body.")
                except ValueError as error:
                    self.send_error(400, str(error))
                    return
            response = service.handle(self.command, self.path, dict(self.headers), body, self.client_address[0])
            self.send_response(response.status)
            self.send_header("Content-Type", response.content_type)
            self.send_header("Content-Length", str(len(response.body)))
            self.send_header("X-Request-Id", response.request_id)
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(response.body)
            self.close_connection = True

        do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_CONNECT = do_OPTIONS = do_TRACE = do_PATCH = dispatch
    return Handler


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("runtime.json"))
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8-sig"))
    zone = instance_zone()
    # The SDKs obtain short-lived credentials from the VM metadata service.
    bucket = storage.Client(project=config["projectId"]).bucket(config["bucketName"])
    logger = RequestLogger(cloud_logging.Client(project=config["projectId"]).logger(config["logName"]))
    service = FileService(config, bucket, pubsub_v1.PublisherClient(), logger)
    with ThreadingHTTPServer(("0.0.0.0", config["port"]), make_handler(service, zone)) as server:
        logger.emit("INFO", "Web server ready.", event_type="server_ready", port=config["port"], zone=zone)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
