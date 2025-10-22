# yolo_ws_worker.py
import argparse
import base64
import logging
import os
import time
from typing import Optional

import requests
from yolo_ws_client import YoloWSClient

log = logging.getLogger("yolo_ws_worker")


def _now_ms() -> int:
    return int(time.time() * 1000)


class Worker:
    """Connects to the WS room as a 'worker', runs YOLO via local HTTP, returns results."""

    def __init__(self, client: YoloWSClient, worker_id: str, yolo_api_url: Optional[str]):
        self.client = client
        self.worker_id = worker_id
        self.yolo_api_url = yolo_api_url
        self.worker_uuid = None  # set from server "info"

        self.client.on_info = self._on_info
        self.client.on_payload = self._on_payload

    def start(self):
        self.client.start()
        self.client.wait_until_open(5)

    def stop(self):
        self.client.stop()


    def _on_info(self, msg: dict):
        self.worker_uuid = msg.get("uuid")
        log.info("joined room: api_key_id=%s uuid=%s", msg.get("api_key_id"), self.worker_uuid)

    def _on_payload(self, msg: dict):
        if msg.get("type") != "yolo_detect":
            return

        # optional targeting
        target = msg.get("target_worker_id")
        if target and target != self.worker_id:
            return

        request_id = msg.get("request_id") or f"job_{_now_ms()}"
        render = bool(msg.get("render"))
        log.info("received job request_id=%s render=%s", request_id, render)

        # ACK first so coordinator knows someone is working
        self.client.send_json({
            "type": "yolo_ack",
            "request_id": request_id,
            "status": "processing",
            "worker_id": self.worker_id,
            "worker_uuid": self.worker_uuid,
            "ts": _now_ms(),
        })

        t0 = time.time()
        try:
            result = self._run_detection(msg, render=render)
            elapsed = int((time.time() - t0) * 1000)

            if render:
                # result is bytes (annotated PNG) from YOLO HTTP
                b64 = base64.b64encode(result).decode("ascii")
                self.client.send_json({
                    "type": "yolo_result",
                    "request_id": request_id,
                    "render": True,
                    "image_png_b64": b64,
                    "content_type": "image/png",
                    "meta": {"elapsed_ms": elapsed},
                    "worker_id": self.worker_id,
                    "worker_uuid": self.worker_uuid,
                    "ts": _now_ms(),
                })
            else:
                # result is JSON (detections)
                self.client.send_json({
                    "type": "yolo_result",
                    "request_id": request_id,
                    "render": False,
                    "detections": result,
                    "meta": {"elapsed_ms": elapsed},
                    "worker_id": self.worker_id,
                    "worker_uuid": self.worker_uuid,
                    "ts": _now_ms(),
                })
        except Exception as e:
            log.exception("job failed")
            self.client.send_json({
                "type": "yolo_error",
                "request_id": request_id,
                "message": str(e),
                "worker_id": self.worker_id,
                "worker_uuid": self.worker_uuid,
                "ts": _now_ms(),
            })

    def _run_detection(self, job: dict, *, render: bool):
        """Call the local YOLO HTTP container."""
        if not self.yolo_api_url:
            raise RuntimeError("YOLO_API_URL is not set")

        # Prepare image bytes for POST
        if job.get("image_b64"):
            image_bytes = base64.b64decode(job["image_b64"])
        elif job.get("image_url"):
            r = requests.get(job["image_url"], timeout=20)
            r.raise_for_status()
            image_bytes = r.content
        else:
            raise ValueError("missing image_b64 or image_url")

        files = {"file": ("image.jpg", image_bytes, "application/octet-stream")}
        params = {"render": "true" if render else "false"}
        r = requests.post(self.yolo_api_url, files=files, params=params, timeout=120)
        r.raise_for_status()

        if render:
            return r.content  
        return r.json()      


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default=os.getenv("YOLO_HOST", "localhost:5050"))
    ap.add_argument("--scheme", default=os.getenv("YOLO_SCHEME", "ws"))
    ap.add_argument("--api-key", default=os.getenv("YOLO_API_KEY", "dev_key"))
    ap.add_argument("--path", default=os.getenv("YOLO_WS_PATH", "/api/core/pi"))
    ap.add_argument("--client-name", default=os.getenv("YOLO_CLIENT_NAME", "worker"))  
    ap.add_argument("--client-id", default=os.getenv("CLIENT_ID", "node_runner"))
    ap.add_argument("--yolo-api-url", default=os.getenv("YOLO_API_URL"))  # e.g. http://host.docker.internal:8000/detect
    ap.add_argument("--verify-tls", action="store_true", default=os.getenv("YOLO_VERIFY_TLS", "0") == "1")
    args = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="[%(levelname)s] %(name)s: %(message)s")
    log.info(
        "worker starting: host=%s scheme=%s path=%s id=%s yolo_api_url=%s",
        args.host, args.scheme, args.path, args.client_id, args.yolo_api_url,
    )

    client = YoloWSClient(
        host=args.host,
        scheme=args.scheme,
        path=args.path,
        api_key=args.api_key,
        client_name=args.client_name, 
        client_id=args.client_id,
        name=args.client_id,
        verify_tls=args.verify_tls,
    )

    w = Worker(client, worker_id=args.client_id, yolo_api_url=args.yolo_api_url)
    try:
        w.start()
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        pass
    finally:
        w.stop()


if __name__ == "__main__":
    main()
