import argparse
import json
import logging
import math
import re
import threading
import time
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


def log(service, event, **fields):
    logging.info(json.dumps({
        "time": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        "service": service,
        "event": event,
        **fields,
    }))


class Metrics:
    def __init__(self):
        self.lock = threading.Lock()
        self.counts = {"success": 0, "failure": 0, "timeout": 0}
        self.latency_seconds_sum = 0.0

    def record(self, status, error, duration):
        with self.lock:
            self.counts["success" if status < 400 else "failure"] += 1
            if error == "payment_timeout":
                self.counts["timeout"] += 1
            self.latency_seconds_sum += duration

    def snapshot(self):
        with self.lock:
            total = self.counts["success"] + self.counts["failure"]
            return {
                "requests_total": total,
                "success_total": self.counts["success"],
                "failure_total": self.counts["failure"],
                "timeout_total": self.counts["timeout"],
                "latency_seconds_sum": self.latency_seconds_sum,
            }


class LabServer(ThreadingHTTPServer):
    def __init__(self, args):
        super().__init__(("127.0.0.1", args.port), Handler)
        self.service = args.service
        self.payment_url = f"http://127.0.0.1:{args.payment_port}/payments"
        self.timeout_seconds = args.timeout
        self.delay_seconds = 0.0
        self.metrics = Metrics()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        # The order routes emit structured request logs below.
        pass

    def respond(self, status, data, trace_id=None):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        if trace_id:
            self.send_header("X-Trace-ID", trace_id)
        self.end_headers()
        self.wfile.write(body)

    def read_object(self):
        length = int(self.headers.get("Content-Length", "0"))
        if not 0 < length <= 4096:
            raise ValueError("invalid body length")
        body = json.loads(self.rfile.read(length))
        if not isinstance(body, dict):
            raise ValueError("expected JSON object")
        return body

    def do_GET(self):
        if self.path == "/health":
            self.respond(200, {"status": "ok", "service": self.server.service})
        elif self.path == "/metrics":
            self.respond(200, self.server.metrics.snapshot())
        else:
            self.respond(404, {"error": "not_found"})

    def do_PUT(self):
        if self.server.service != "payment" or self.path != "/lab/delay":
            self.respond(404, {"error": "not_found"})
            return
        try:
            seconds = self.read_object()["seconds"]
            if type(seconds) not in (int, float) or not 0 <= seconds <= 30:
                raise ValueError("delay out of range")
        except (ValueError, KeyError):
            self.respond(400, {"error": "seconds_must_be_a_number_between_0_and_30"})
            return
        self.server.delay_seconds = seconds
        log("payment", "delay_changed", delay_seconds=seconds)
        self.respond(200, {"delay_seconds": seconds})

    def do_POST(self):
        service = self.server.service
        route = "/checkout" if service == "checkout" else "/payments"
        if self.path != route:
            self.respond(404, {"error": "not_found"})
            return

        trace_id = uuid.uuid4().hex
        if service == "payment":
            upstream_id = self.headers.get("X-Trace-ID", "")
            if re.fullmatch(r"[0-9a-f]{32}", upstream_id):
                trace_id = upstream_id
        started = time.monotonic()
        fields = {"trace_id": trace_id, "path": self.path}
        if service == "payment":
            fields["delay_seconds"] = self.server.delay_seconds
        log(service, "request_started", **fields)

        try:
            order_id = self.read_object().get("order_id")
            if not isinstance(order_id, str) or not order_id.strip():
                raise ValueError("missing order_id")
        except ValueError:
            status, result = 400, {"error": "invalid_order_id"}
        else:
            fields["order_id"] = order_id
            if service == "checkout":
                status, result = self.checkout(order_id, trace_id)
            else:
                time.sleep(fields["delay_seconds"])
                status, result = 200, {"status": "paid", "order_id": order_id}

        duration = time.monotonic() - started
        error = result.get("error")
        self.server.metrics.record(status, error, duration)
        if error:
            fields["error"] = error
        log(service, "request_finished", **fields,
            status=status, latency_ms=round(duration * 1000, 2))
        try:
            self.respond(status, {**result, "trace_id": trace_id}, trace_id)
        except (BrokenPipeError, ConnectionResetError):
            log(service, "response_disconnected", **fields)

    def checkout(self, order_id, trace_id):
        request = Request(
            self.server.payment_url,
            data=json.dumps({"order_id": order_id}).encode(),
            headers={"Content-Type": "application/json", "X-Trace-ID": trace_id},
        )
        try:
            with urlopen(request, timeout=self.server.timeout_seconds):
                return 200, {"status": "checked_out", "order_id": order_id}
        except HTTPError as exc:
            exc.close()
            return 502, {"error": "payment_unavailable", "order_id": order_id}
        except (TimeoutError, URLError) as exc:
            reason = exc.reason if isinstance(exc, URLError) else exc
            if isinstance(reason, TimeoutError):
                return 504, {"error": "payment_timeout", "order_id": order_id}
            return 502, {"error": "payment_unavailable", "order_id": order_id}
        except ConnectionError:
            return 502, {"error": "payment_unavailable", "order_id": order_id}


def main():
    parser = argparse.ArgumentParser(description="Checkout and payment observability lab")
    parser.add_argument("service", choices=("checkout", "payment"))
    parser.add_argument("--port", type=int)
    parser.add_argument("--payment-port", type=int, default=8001)
    parser.add_argument("--timeout", type=float, default=0.5)
    args = parser.parse_args()
    if not math.isfinite(args.timeout) or args.timeout <= 0:
        parser.error("--timeout must be a finite positive number")
    if args.port is None:
        args.port = args.payment_port if args.service == "payment" else 8000
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    with LabServer(args) as server:
        log(args.service, "listening", address=f"http://127.0.0.1:{server.server_port}")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
