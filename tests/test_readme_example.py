"""The example from README.md, kept as a test so that it stays correct."""

import sys

from tiny_test_harness import DutProcess, HttpServer

# A tiny "device": it reports its status over HTTP, then logs that it did.
DEVICE = """
import json, sys, urllib.request
request = urllib.request.Request(sys.argv[1] + "/v1/status", data=b'{"state": "ready"}',
                                 headers={"Content-Type": "application/json"})
urllib.request.urlopen(request)
print(json.dumps({"event": "reported"}), file=sys.stderr, flush=True)
"""


def test_device_reports_its_status(journal):
    with HttpServer(journal, name="cloud") as cloud:
        url = f"http://127.0.0.1:{cloud.port}"
        with DutProcess(journal, [sys.executable, "-c", DEVICE, url], name="device") as device:
            device.start()
            request = cloud.wait_for_http_request()
            assert (request.method, request.target) == ("POST", "/v1/status")
            assert request.json() == {"state": "ready"}
            request.respond(204)
            device.wait_for_log("reported")
            device.wait_for_exit(code=0)
