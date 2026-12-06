"""Example application: upload telemetry files to a REST API.

Another application writes one JSON document per *.json file in the spool
directory. It must write to a temporary name first and then rename the file, so
that the uploader never sees a partial document.

Each file is sent as a POST request. It is deleted only after a 2xx response.
After any error, the uploader waits and tries again, oldest file name first.
A server that does not answer counts as an error after --timeout seconds.
"""

import argparse
import http.client
import ssl
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit


def upload_all(files: list[Path], url: str, ca_file: str | None, timeout: float) -> None:
    """Send the files over one connection, stopping at the first error."""
    parts = urlsplit(url)
    connection: http.client.HTTPConnection
    if parts.scheme == "https":
        context = ssl.create_default_context(cafile=ca_file)
        connection = http.client.HTTPSConnection(parts.netloc, timeout=timeout, context=context)
    else:
        connection = http.client.HTTPConnection(parts.netloc, timeout=timeout)

    try:
        for file in files:
            connection.request(
                "POST",
                parts.path or "/",
                body=file.read_bytes(),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            response.read()
            if not 200 <= response.status < 300:
                raise http.client.HTTPException(f"server returned {response.status}")
            file.unlink()
            print(f"uploaded {file.name}", file=sys.stderr, flush=True)
    finally:
        connection.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--spool", type=Path, required=True)
    parser.add_argument("--url", required=True)
    parser.add_argument("--ca-file")
    parser.add_argument("--interval", type=float, default=10.0, help="seconds")
    parser.add_argument("--timeout", type=float, default=5.0, help="for each connection and read, in seconds")
    args = parser.parse_args()

    while True:
        files = sorted(args.spool.glob("*.json"))
        if files:
            try:
                upload_all(files, args.url, args.ca_file, args.timeout)
            except (OSError, http.client.HTTPException) as error:
                print(f"upload failed: {error!r}", file=sys.stderr, flush=True)
        time.sleep(args.interval)


if __name__ == "__main__":
    main()
