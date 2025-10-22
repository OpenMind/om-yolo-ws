import argparse
import base64
import logging
import os
import pathlib
import threading
import time
from typing import Optional

from yolo_ws_client import YoloWSClient

log = logging.getLogger("send_yolo_job")


def _now_ms() -> int:
    """Return current Unix time in milliseconds as an integer."""
    return int(time.time() * 1000)


def main():
    """Parse args, connect via YoloWSClient, send a job, wait for result, and output it.

    Steps:
      1) Build a yolo_detect request (from --image-url or --image-file).
      2) Open WS; set up callbacks to capture ACK/result for this request_id.
      3) Send the job; wait up to --timeout for a matching yolo_result/yolo_error.
      4) If render=True, save PNG to --out; otherwise log detections JSON.
    """
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", required=True, help="WS host:port or domain (e.g. 192.168.0.140:3000)")
    ap.add_argument("--scheme", default="wss", help="wss or ws")
    ap.add_argument("--api-key", required=True)
    ap.add_argument("--path", default="/api/core/pi")
    ap.add_argument("--client-name", default="coordinator") 
    ap.add_argument("--client-id", default="sender")
    ap.add_argument("--image-url", help="Public image URL")
    ap.add_argument("--image-file", help="Local image path (alternative to --image-url)")
    ap.add_argument("--render", action="store_true", help="Ask worker to return a rendered PNG")
    ap.add_argument("--out", help="Where to save rendered image (PNG). If omitted, auto-named.")
    ap.add_argument("--verify-tls", action="store_true", default=False)
    ap.add_argument("--timeout", type=int, default=90, help="Seconds to wait for result")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")

    if not args.image_url and not args.image_file:
        ap.error("Provide --image-url or --image-file")

    # Build the message
    req_id = f"job_{_now_ms()}"
    msg = {
        "type": "yolo_detect",
        "request_id": req_id,
        "render": bool(args.render),
    }
    if args.image_url:
        msg["image_url"] = args.image_url
    else:
        b = pathlib.Path(args.image_file).read_bytes()
        msg["image_b64"] = base64.b64encode(b).decode("ascii")

    # Events for sync
    got_ack = threading.Event()
    got_result = threading.Event()
    result_holder: dict[str, Optional[dict]] = {"msg": None}

    def on_info(m: dict):
        """Log server info messages (e.g., connection UUID, api_key_id)."""
        log.info("info: %s", m)

    def on_payload(m: dict):
        """Capture ACK/result messages matching our request_id; ignore others."""
        t = m.get("type")
        if t == "yolo_ack" and m.get("request_id") == req_id:
            log.info("ACK: %s", m)
            got_ack.set()
        elif t == "yolo_result" and m.get("request_id") == req_id:
            result_holder["msg"] = m
            got_result.set()
        elif t == "yolo_error" and m.get("request_id") == req_id:
            result_holder["msg"] = m
            got_result.set()

    client = YoloWSClient(
        host=args.host,
        scheme=args.scheme,
        path=args.path,
        api_key=args.api_key,
        client_name=args.client_name,  # "coordinator"
        client_id=args.client_id,
        name="sender",
        on_info=on_info,
        on_payload=on_payload,
        verify_tls=args.verify_tls,
    )

    try:
        client.start()
        if not client.wait_until_open(5):
            raise RuntimeError("Failed to open websocket")

        client.send_json(msg)
        log.info("sent request_id=%s", req_id)

        # wait for result (ACK is optional for success)
        end = time.time() + args.timeout
        while time.time() < end and not got_result.is_set():
            time.sleep(0.05)

        if not got_result.is_set():
            raise TimeoutError("Timed out waiting for result")

        res = result_holder["msg"] or {}
        if res.get("type") == "yolo_error":
            raise RuntimeError(f"Worker error: {res.get('message')}")

        if res.get("render") and "image_png_b64" in res:
            # save PNG
            out_path = args.out or f"yolo_result_{req_id}.png"
            p = pathlib.Path(out_path)
            p.write_bytes(base64.b64decode(res["image_png_b64"]))
            log.info("Saved rendered image to %s (%d bytes)", p, p.stat().st_size)
        else:
            # print JSON detections
            log.info("Detections JSON: %s", res.get("detections"))

    finally:
        client.stop()


if __name__ == "__main__":
    main()
