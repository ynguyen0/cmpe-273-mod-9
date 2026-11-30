# Checkout and Payment Observability Lab

Checkout accepts an order and calls Payment over HTTP. Checkout generates a trace ID for each order, sends it to Payment in the `X-Trace-ID` header, and returns it to the caller in both the response header and JSON body. Both services use that ID in their request logs.

```mermaid
flowchart LR
    Client -->|"POST /checkout"| Checkout["Checkout · :8000"]
    Checkout -->|"POST /payments · X-Trace-ID · 500 ms timeout"| Payment["Payment · :8001"]
```

## Run both services

Use Python 3.10 or newer. The lab uses only the standard library. From the repository root, run one command in each of two terminals.

**Terminal 1 · Payment**

```sh
python3 lab.py payment 2>&1 | tee payment.log
```

**Terminal 2 · Checkout**

```sh
python3 lab.py checkout 2>&1 | tee checkout.log
```

Both services listen on `127.0.0.1`. Run the following scenarios in a third terminal. Leave the two service processes running throughout the test. Use Ctrl+C in the service terminals when finished.

## 1. Successful request

```sh
curl -si -H 'Content-Type: application/json' \
  -d '{"order_id":"order-001"}' http://127.0.0.1:8000/checkout
curl -s http://127.0.0.1:8000/metrics; echo
```

The captured response and completion logs show both services returning HTTP 200 for the same trace ID.

```text
HTTP 200 {"status": "checked_out", "order_id": "order-001", "trace_id": "f58f53bcd41e4380ab88af8e0b9a41a2"}
{"time": "2026-11-30T20:29:15.744+00:00", "service": "payment", "event": "request_finished", "trace_id": "f58f53bcd41e4380ab88af8e0b9a41a2", "path": "/payments", "delay_seconds": 0.0, "order_id": "order-001", "status": 200, "latency_ms": 0.11}
{"time": "2026-11-30T20:29:15.744+00:00", "service": "checkout", "event": "request_finished", "trace_id": "f58f53bcd41e4380ab88af8e0b9a41a2", "path": "/checkout", "order_id": "order-001", "status": 200, "latency_ms": 10.39}
```

## 2. Timeout failure

Set Payment's delay to 1.5 seconds, then send another order. Checkout's timeout is 500 ms. The health checks run immediately after the failed Checkout request.

```sh
curl -s -X PUT -H 'Content-Type: application/json' \
  -d '{"seconds":1.5}' http://127.0.0.1:8001/lab/delay; echo
curl -si -H 'Content-Type: application/json' \
  -d '{"order_id":"order-002"}' http://127.0.0.1:8000/checkout
curl -si http://127.0.0.1:8000/health
curl -si http://127.0.0.1:8001/health
curl -s http://127.0.0.1:8000/metrics; echo
```

Captured responses show that Checkout returned a 504 and both services continued answering health checks.

```text
HTTP 504 {"error": "payment_timeout", "order_id": "order-002", "trace_id": "b1196bd85b4a489bb26153104828c88e"}
HTTP 200 {"status": "ok", "service": "checkout"}
HTTP 200 {"status": "ok", "service": "payment"}
```

Run `grep -F 'TRACE_ID' checkout.log payment.log` with the ID from your 504 response. In the captured run, the same ID linked Checkout's timeout to Payment's 1.5-second delay. Payment completed the simulated operation after Checkout had already timed out.

```jsonl
{"time": "2026-11-30T20:29:15.746+00:00", "service": "checkout", "event": "request_started", "trace_id": "b1196bd85b4a489bb26153104828c88e", "path": "/checkout"}
{"time": "2026-11-30T20:29:15.746+00:00", "service": "payment", "event": "request_started", "trace_id": "b1196bd85b4a489bb26153104828c88e", "path": "/payments", "delay_seconds": 1.5}
{"time": "2026-11-30T20:29:16.247+00:00", "service": "checkout", "event": "request_finished", "trace_id": "b1196bd85b4a489bb26153104828c88e", "path": "/checkout", "order_id": "order-002", "error": "payment_timeout", "status": 504, "latency_ms": 500.96}
{"time": "2026-11-30T20:29:17.249+00:00", "service": "payment", "event": "request_finished", "trace_id": "b1196bd85b4a489bb26153104828c88e", "path": "/payments", "delay_seconds": 1.5, "order_id": "order-002", "status": 200, "latency_ms": 1502.86}
```

## 3. Recovery

Reset the delay to zero and send a new order.

```sh
curl -s -X PUT -H 'Content-Type: application/json' \
  -d '{"seconds":0}' http://127.0.0.1:8001/lab/delay; echo
curl -si -H 'Content-Type: application/json' \
  -d '{"order_id":"order-003"}' http://127.0.0.1:8000/checkout
curl -s http://127.0.0.1:8000/metrics; echo
curl -s http://127.0.0.1:8001/metrics; echo
```

```text
HTTP 200 {"status": "checked_out", "order_id": "order-003", "trace_id": "a8770cb4cfcd455b8beb584f04d6e1d4"}
{"time": "2026-11-30T20:29:17.266+00:00", "service": "payment", "event": "request_finished", "trace_id": "a8770cb4cfcd455b8beb584f04d6e1d4", "path": "/payments", "delay_seconds": 0, "order_id": "order-003", "status": 200, "latency_ms": 0.21}
{"time": "2026-11-30T20:29:17.266+00:00", "service": "checkout", "event": "request_finished", "trace_id": "a8770cb4cfcd455b8beb584f04d6e1d4", "path": "/checkout", "order_id": "order-003", "status": 200, "latency_ms": 2.41}
```

### Metrics from the run

Each service exposes cumulative JSON counters and a latency sum on `GET /metrics`. The metrics cover `POST /checkout` and `POST /payments` on their respective services. Each row shows the change between Checkout snapshots for that phase. Divide the change in `failure_total` by the change in `requests_total` to get the error rate. Divide the change in `latency_seconds_sum` by the change in `requests_total` and multiply by 1,000 to get the mean latency in milliseconds.

| Checkout phase | Requests | Successes | Failures | Timeouts | Error rate | Mean latency |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline | 1 | 1 | 0 | 0 | 0% | 10.39 ms |
| Delay enabled | 1 | 0 | 1 | 1 | 100% | 500.96 ms |
| Delay reset | 1 | 1 | 0 | 0 | 0% | 2.41 ms |

```text
Checkout cumulative: {"requests_total": 3, "success_total": 2, "failure_total": 1, "timeout_total": 1, "latency_seconds_sum": 0.5137522080003691}
Payment cumulative: {"requests_total": 3, "success_total": 3, "failure_total": 0, "timeout_total": 0, "latency_seconds_sum": 1.503184083000633}
```

Checkout's cumulative counters retain the timeout after recovery. Payment counts the outcome of its own operation, which can succeed after Checkout has stopped waiting.

## Reflection

Logs show what each service did and when, including the 504 from Checkout and the slower completion in Payment. The shared trace ID ties those events to the same order and shows where the request spent its time. Metrics quantify the impact on callers through changes in the error rate and latency. After resetting the delay, the same metrics show that requests succeeded again and latency returned to a few milliseconds.
