import json
import logging
import ssl
import threading
import traceback
import urllib.parse
from typing import Callable, Optional

import websocket  # websocket-client


def build_ws_url(
    host: str,
    scheme: str = "wss",
    *,
    path: str = "/api/core/pi",
    api_key: Optional[str] = None,
    jwt_token: Optional[str] = None,
    api_key_id: Optional[str] = None,
    client_name: Optional[str] = None,  
    client_id: Optional[str] = None,    
) -> str:
    """Build the WebSocket URL expected by the server.

    Args:
        host: Host:port or domain for the WS server.
        scheme: 'wss' for TLS or 'ws' for plaintext.
        path: WS path (starts with '/'), defaults to '/api/core/pi'.
        api_key: OpenMind API key, if using API-key auth.
        jwt_token: (Alt) JWT token when using JWT auth mode.
        api_key_id: (Alt) API key ID paired with JWT mode.
        client_name: Optional role name ('coordinator' or 'worker') for server routing.
        client_id: Optional stable client identifier shown in logs.

    Returns:
        Fully-qualified WS URL including query string parameters.

    Raises:
        ValueError: If neither API key nor (jwt_token + api_key_id) are provided.
    """
    if not path.startswith("/"):
        path = "/" + path

    q = {}
    if api_key:
        q["api_key"] = api_key
    elif jwt_token and api_key_id:
        q["jwt_token"] = jwt_token
        q["api_key_id"] = api_key_id
    else:
        raise ValueError("Provide either api_key OR (jwt_token AND api_key_id).")

    if client_name:
        q["name"] = client_name
    if client_id:
        q["client_id"] = client_id

    return f"{scheme}://{host}{path}?{urllib.parse.urlencode(q)}"


class YoloWSClient:
    """WebSocket client with auto-reconnect and JSON routing.

    Callbacks:
      - on_info(dict): receives server 'info' message (e.g., {type:'info', uuid:'...'})
      - on_payload(dict): receives all other JSON messages
      - on_close(code, reason): socket closed
      - on_error(Exception): unexpected error
    """

    def __init__(
        self,
        *,
        host: str,
        scheme: str = "wss",
        path: str = "/api/core/pi",
        api_key: Optional[str] = None,
        jwt_token: Optional[str] = None,
        api_key_id: Optional[str] = None,
        client_name: Optional[str] = None,
        client_id: Optional[str] = None,
        name: str = "client",  # logger suffix
        on_info: Optional[Callable[[dict], None]] = None,
        on_payload: Optional[Callable[[dict], None]] = None,
        on_close: Optional[Callable[[int, str], None]] = None,
        on_error: Optional[Callable[[Exception], None]] = None,
        ping_interval: float = 25.0,
        ping_timeout: float = 10.0,
        backoff_min: float = 1.0,
        backoff_max: float = 8.0,
        verify_tls: bool = True,
    ):
        """Construct a YoloWSClient and prepare connection parameters.

        Args mirror `build_ws_url` plus:
            name: Logger suffix (helps distinguish multiple clients).
            on_info/on_payload/on_close/on_error: Optional callbacks.
            ping_interval/ping_timeout: Keepalive behavior.
            backoff_min/backoff_max: Reconnect backoff range.
            verify_tls: Whether to verify TLS certificates for wss://.
        """
        self.url = build_ws_url(
            host, scheme,
            path=path,
            api_key=api_key,
            jwt_token=jwt_token,
            api_key_id=api_key_id,
            client_name=client_name,
            client_id=client_id,
        )
        self.name = name
        self.on_info = on_info
        self.on_payload = on_payload
        self.on_close = on_close
        self.on_error = on_error
        self.ping_interval = ping_interval
        self.ping_timeout = ping_timeout
        self.backoff_min = backoff_min
        self.backoff_max = backoff_max
        self.verify_tls = verify_tls

        self._ws_app: Optional[websocket.WebSocketApp] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._opened = threading.Event()

        self.log = logging.getLogger(f"yolo_ws_client.{name}")


    def start(self) -> None:
        """Start a background thread that dials and maintains the WS connection."""
        if self._thread and self._thread.is_alive():
            self.log.debug("start(): thread already running")
            return
        self._stop.clear()
        self._opened.clear()
        self._thread = threading.Thread(target=self._run_loop, name=f"{self.name}-ws", daemon=True)
        self._thread.start()
        self.log.debug("start(): thread launched")

    def stop(self) -> None:
        """Stop the background thread and close the connection."""
        self._stop.set()
        try:
            if self._ws_app:
                self._ws_app.close()
        except Exception:
            self.log.exception("stop(): error when closing WebSocketApp")
        if self._thread:
            self._thread.join(timeout=3)
            self.log.debug("stop(): thread joined")

    def wait_until_open(self, timeout: float = 10.0) -> bool:
        """Block until connected (True) or timeout (False)."""
        ok = self._opened.wait(timeout=timeout)
        self.log.debug("wait_until_open(timeout=%s) -> %s", timeout, ok)
        return ok

    @property
    def is_open(self) -> bool:
        """Return True if the WebSocket is currently open; False otherwise."""
        return self._opened.is_set()

    def send_json(self, obj: dict) -> None:
        """Send a JSON message.

        Raises:
            RuntimeError: if called before the socket is open.
        """
        if not self.is_open:
            raise RuntimeError("WebSocket not open. Call wait_until_open() before sending.")
        try:
            self._ws_app.send(json.dumps(obj))
            self.log.debug("send_json(): sent type=%s", obj.get("type"))
        except Exception as e:
            self.log.exception("send_json(): send error")
            if self.on_error:
                self.on_error(e)



    def _run_loop(self) -> None:
        """Internal worker loop that dials, runs, and reconnects with backoff."""
        backoff = self.backoff_min
        while not self._stop.is_set():
            try:
                self._ws_app = websocket.WebSocketApp(
                    self.url,
                    on_open=self._on_open,
                    on_message=self._on_message,
                    on_close=self._on_close,
                    on_error=self._on_error,
                )
                sslopt = {"cert_reqs": ssl.CERT_REQUIRED if self.verify_tls else ssl.CERT_NONE}
                self.log.info("dialing: %s", self.url)
                self._ws_app.run_forever(
                    sslopt=sslopt,
                    ping_interval=self.ping_interval,
                    ping_timeout=self.ping_timeout,
                )
            except Exception as e:
                if self.on_error:
                    self.on_error(e)
                self.log.exception("run_forever exception")

            self._opened.clear()
            if self._stop.is_set():
                break
            if self._stop.wait(backoff):
                break
            self.log.warning("reconnecting in %.1fs", backoff)
            backoff = min(self.backoff_max, backoff * 2)

    def _on_open(self, _ws) -> None:
        """Callback: connection opened; set the 'opened' flag."""
        self.log.info("connected -> %s", self.url)
        self._opened.set()

    def _on_message(self, _ws, msg: str) -> None:
        """Callback: message received; parse JSON and route to the proper callback."""
        try:
            data = json.loads(msg)
        except Exception:
            self.log.warning("non-JSON message: %r", msg)
            return
        if data.get("type") == "info":
            if self.on_info:
                try:
                    self.on_info(data)
                except Exception:
                    self.log.exception("on_info callback raised")
            else:
                self.log.info("info: %s", data)
        else:
            if self.on_payload:
                try:
                    self.on_payload(data)
                except Exception:
                    self.log.exception("on_payload callback raised")
            else:
                self.log.debug("payload: %s", data)

    def _on_close(self, _ws, status_code, reason) -> None:
        """Callback: connection closed; clear 'opened' and forward to on_close if set."""
        self._opened.clear()
        if self.on_close:
            try:
                self.on_close(status_code, reason)
            except Exception:
                self.log.exception("on_close callback raised")
        self.log.info("closed: %s %s", status_code, reason)

    def _on_error(self, _ws, err) -> None:
        """Callback: socket error occurred; forward to on_error if set."""
        if self.on_error:
            try:
                self.on_error(err)
            except Exception:
                self.log.exception("on_error callback raised")
        self.log.error("socket error: %s", err)
