"""WebSocket Bridge Server enabling Chrome Extension to connect directly to SpectraBrowser MCP."""

import asyncio
import base64
from contextlib import contextmanager
import json
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple
from pathlib import Path
from browser_qa.config import SCREENSHOTS_DIR
from browser_qa.models.event import BaseEvent, EventType
from browser_qa.models.page import FormModel, PageObservation, SemanticElement
from browser_qa.storage.interface import StorageInterface


class ExtensionBridge:
    """Manages WebSocket communication between SpectraBrowser MCP and the Chrome Extension."""

    _instance: Optional["ExtensionBridge"] = None
    _lock = threading.Lock()

    def __new__(cls, *args, **kwargs):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = super().__new__(cls)
                    cls._instance._initialized = False
        return cls._instance

    def __init__(self, storage: StorageInterface, host: str = "0.0.0.0", port: int = 8765):
        if getattr(self, "_initialized", False):
            return
        self._initialized = True
        self.storage = storage
        self.host = host
        self.port = port
        self._ws = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._pending_requests: Dict[str, asyncio.Future] = {}
        self._is_running = False
        self._last_heartbeat = 0.0
        self._tabs_cache: List[Dict[str, Any]] = []
        self._active_network_tx: Dict[str, Any] = {}
        self._command_lock = threading.RLock()



    def start(self):
        """Starts the WebSocket server in a background daemon thread."""
        if self._is_running:
            return

        self._is_running = True
        self._thread = threading.Thread(target=self._run_server, daemon=True)
        self._thread.start()

    def _run_server(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)

        async def _main():
            import websockets
            try:
                async with websockets.serve(
                    self._handle_client, 
                    self.host, 
                    self.port,
                    max_size=100 * 1024 * 1024
                ):
                    await asyncio.Future()
            except Exception as e:
                pass

        try:
            self._loop.run_until_complete(_main())
        except Exception:
            pass

    async def _handle_client(self, websocket, path=None):
        """Handles connection from the Chrome extension."""
        self._ws = websocket
        self._last_heartbeat = time.time()
        print(f"[ExtensionBridge] Chrome Extension connected from {websocket.remote_address}")

        try:
            async for message in websocket:
                try:
                    data = json.loads(message)
                    await self._process_message(data)
                except Exception as e:
                    print(f"[ExtensionBridge] Message processing error: {e}")
        except Exception as e:
            print(f"[ExtensionBridge] Extension disconnected: {e}")
        finally:
            if self._ws == websocket:
                self._ws = None

    async def _process_message(self, data: Dict[str, Any]):
        msg_type = data.get("type")

        # Response to our pending request
        if "id" in data and data["id"] in self._pending_requests:
            fut = self._pending_requests.pop(data["id"])
            if not fut.done():
                if data.get("success"):
                    fut.set_result(data.get("data"))
                else:
                    fut.set_exception(RuntimeError(data.get("error", "Unknown extension error")))
            return

        # Ping
        if msg_type == "ping":
            self._last_heartbeat = time.time()
            if self._ws:
                await self._ws.send(json.dumps({"type": "pong", "timestamp": time.time()}))
            return

        # Extension events
        if msg_type == "event":
            event_type = data.get("eventType")
            payload = data.get("payload", {})

            if event_type == "tab_list_updated":
                self._tabs_cache = payload.get("tabs", [])

            elif event_type == "cdp_event":
                # Handle raw CDP events (Network, Console)
                method = payload.get("method", "")
                params = payload.get("params", {})
                self._handle_cdp_telemetry(method, params)

    def _handle_cdp_telemetry(self, method: str, params: Dict[str, Any], session_id: str = "default"):
        """Pipes live Chrome DevTools telemetry directly into the QA MemoryStore with redaction."""
        try:
            from browser_qa.models.network import NetworkTransaction, RequestData, ResponseData, TimingData
            from browser_qa.models.flow import ConsoleEvent
            from browser_qa.processors.redactor import Redactor

            # 1. Network Telemetry
            if method == "Network.requestWillBeSent":
                req = params.get("request", {})
                req_id = params.get("requestId", "")
                raw_headers = req.get("headers", {})
                clean_headers = Redactor.redact_headers(raw_headers)
                clean_url = Redactor.redact_url(req.get("url", ""))

                # Parse Initiator (e.g. "+layout.svelte:995", "Preflight", "script")
                init = params.get("initiator", {})
                init_type = init.get("type", "other")
                initiator_str = "Other"
                if init_type == "script":
                    stack = init.get("stack", {})
                    call_frames = stack.get("callFrames", [])
                    if call_frames:
                        top = call_frames[0]
                        url_file = top.get("url", "").split("/")[-1].split("?")[0]
                        line = top.get("lineNumber", 0)
                        initiator_str = f"{url_file}:{line}" if url_file else f"script:{line}"
                    elif init.get("url"):
                        url_file = init.get("url", "").split("/")[-1].split("?")[0]
                        initiator_str = f"{url_file}:{init.get('lineNumber', 0)}"
                    else:
                        initiator_str = "script"
                elif init_type == "preflight":
                    initiator_str = "Preflight"
                elif init_type == "parser":
                    url_file = init.get("url", "").split("/")[-1].split("?")[0]
                    initiator_str = f"{url_file}:{init.get('lineNumber', 0)}" if url_file else "parser"
                else:
                    initiator_str = init_type.capitalize()

                # Parse Name (e.g. "openapi.json", "config", "folders/")
                url_clean = clean_url.split("?")[0].rstrip("/")
                name_str = url_clean.split("/")[-1] if url_clean else clean_url
                if not name_str:
                    name_str = "/"
                if "?" in clean_url:
                    query = clean_url.split("?", 1)[1]
                    name_str = f"{name_str}?{query[:20]}"

                tx = NetworkTransaction(
                    request_id=req_id,
                    session_id=session_id,
                    timestamp=params.get("timestamp", time.time()),
                    name=name_str,
                    request=RequestData(
                        url=clean_url,
                        method=req.get("method", "GET"),
                        resource_type=params.get("type", "other").lower(),
                        headers=clean_headers,
                        initiator=initiator_str,
                        initiator_type=init_type,
                        post_data=Redactor.redact_text(req.get("postData")) if req.get("postData") else None
                    )
                )
                self._active_network_tx[req_id] = tx

            elif method == "Network.responseReceived":
                req_id = params.get("requestId", "")
                resp = params.get("response", {})
                tx = self._active_network_tx.get(req_id)
                if tx:
                    raw_headers = resp.get("headers", {})
                    clean_headers = Redactor.redact_headers(raw_headers)
                    from_disk_cache = resp.get("fromDiskCache", False) or resp.get("fromPrefetchCache", False)
                    from_sw = resp.get("fromServiceWorker", False)
                    encoded_len = resp.get("encodedDataLength", 0)

                    # Size formatted like DevTools
                    if from_disk_cache:
                        size_str = "(disk cache)"
                    elif from_sw:
                        size_str = "(service worker)"
                    elif tx.request.method == "OPTIONS":
                        size_str = "0.0 kB (preflight)"
                    elif encoded_len > 1024 * 1024:
                        size_str = f"{round(encoded_len / (1024 * 1024), 1)} MB"
                    elif encoded_len > 0:
                        size_str = f"{round(encoded_len / 1024, 1)} kB"
                    else:
                        size_str = f"{round(resp.get('dataLength', 200) / 1024, 1)} kB"

                    # Timing calculation
                    t_data = resp.get("timing")
                    timing_obj = TimingData()
                    latency_ms = 1.0
                    if t_data:
                        dns_ms = max(0.0, t_data.get("dnsEnd", 0) - t_data.get("dnsStart", 0))
                        conn_ms = max(0.0, t_data.get("connectEnd", 0) - t_data.get("connectStart", 0))
                        ssl_ms = max(0.0, t_data.get("sslEnd", 0) - t_data.get("sslStart", 0))
                        req_ms = max(0.0, t_data.get("sendEnd", 0) - t_data.get("sendStart", 0))
                        ttfb_ms = max(0.0, t_data.get("receiveHeadersEnd", 0) - t_data.get("sendEnd", 0))
                        total_ms = dns_ms + conn_ms + req_ms + ttfb_ms
                        latency_ms = max(1.0, total_ms)
                        timing_obj = TimingData(
                            dns_ms=round(dns_ms, 1),
                            connect_ms=round(conn_ms, 1),
                            tls_ms=round(ssl_ms, 1),
                            request_ms=round(req_ms, 1),
                            ttfb_ms=round(ttfb_ms, 1),
                            total_ms=round(latency_ms, 1)
                        )
                    else:
                        latency_ms = max(1.0, round((time.time() - tx.timestamp) * 1000, 1))
                        timing_obj = TimingData(total_ms=latency_ms)

                    time_str = f"{int(latency_ms)} ms" if latency_ms < 1000 else f"{round(latency_ms / 1000, 2)} s"

                    tx.response = ResponseData(
                        status=resp.get("status", 200),
                        status_text=resp.get("statusText", "OK"),
                        headers=clean_headers,
                        content_type=resp.get("mimeType", ""),
                        size=resp.get("dataLength", 0),
                        encoded_data_length=encoded_len,
                        from_disk_cache=from_disk_cache,
                        from_service_worker=from_sw
                    )
                    tx.timing = timing_obj
                    tx.from_cache = from_disk_cache
                    tx.from_service_worker = from_sw
                    tx.size_formatted = size_str
                    tx.time_formatted = time_str

                    self.storage.add_transaction(session_id, tx)

            elif method == "Network.loadingFinished":
                req_id = params.get("requestId", "")
                tx = self._active_network_tx.get(req_id)
                if tx and tx.response:
                    encoded_len = params.get("encodedDataLength", tx.response.encoded_data_length)
                    tx.response.encoded_data_length = encoded_len
                    if not tx.from_cache and not tx.from_service_worker and encoded_len > 0:
                        tx.size_formatted = f"{round(encoded_len / 1024, 1)} kB"

            elif method == "Network.loadingFailed":
                req_id = params.get("requestId", "")
                tx = self._active_network_tx.get(req_id)
                if tx:
                    tx.failure_reason = params.get("errorText", "Failed")
                    tx.time_formatted = f"{int(max(1.0, (time.time() - tx.timestamp) * 1000))} ms"
                    self.storage.add_transaction(session_id, tx)

            # 2. Console Telemetry
            elif method == "Console.messageAdded":
                msg = params.get("message", {})
                lvl = msg.get("level", "info").lower()
                if lvl == "warning":
                    lvl = "warn"
                text = Redactor.redact_text(msg.get("text", ""))
                con = ConsoleEvent(
                    session_id=session_id,
                    timestamp=msg.get("timestamp", time.time()),
                    level=lvl,
                    text=text,
                    location=f"{msg.get('url', '')}:{msg.get('line', 0)}"
                )
                self.storage.add_console_event(session_id, con)

            elif method == "Runtime.consoleAPICalled":
                c_type = params.get("type", "log").lower()
                if c_type in ("warning", "warn"):
                    level = "warn"
                elif c_type in ("error", "assert"):
                    level = "error"
                else:
                    level = "info"
                args = [str(a.get("value", a.get("description", ""))) for a in params.get("args", [])]
                text = Redactor.redact_text(" ".join(args))
                con = ConsoleEvent(
                    session_id=session_id,
                    timestamp=time.time(),
                    level=level,
                    text=text,
                    args=[Redactor.redact_text(a) for a in args]
                )
                self.storage.add_console_event(session_id, con)

            elif method == "Runtime.exceptionThrown":
                details = params.get("exceptionDetails", {})
                text = details.get("text", "")
                if "exception" in details and "description" in details["exception"]:
                    text += f": {details['exception']['description']}"
                text = Redactor.redact_text(text)
                con = ConsoleEvent(
                    session_id=session_id,
                    timestamp=time.time(),
                    level="error",
                    text=text,
                    location=f"{details.get('url', '')}:{details.get('lineNumber', 0)}"
                )
                self.storage.add_console_event(session_id, con)
        except Exception as e:
            print(f"[ExtensionBridge] Telemetry parsing error: {e}")

    def _check_remote_bridge(self) -> bool:
        """Checks if primary SpectraBrowser instance is running on port 8002 with extension connected."""
        now = time.time()
        if hasattr(self, "_remote_cache_time") and (now - getattr(self, "_remote_cache_time", 0) < 2.0):
            return getattr(self, "_remote_connected", False)

        try:
            import urllib.request
            req = urllib.request.Request(
                "http://127.0.0.1:8002/extension_status",
                data=b"{}",
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=1.0) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    connected = bool(data.get("extension_connected", False))
                    self._remote_connected = connected
                    self._remote_cache_time = now
                    return connected
        except Exception:
            pass

        self._remote_connected = False
        self._remote_cache_time = now
        return False

    def is_connected(self) -> bool:
        """Returns True if Chrome extension is actively connected directly or via local OpenAPI bridge."""
        if self._ws is not None and (time.time() - self._last_heartbeat < 45):
            return True
        return self._check_remote_bridge()

    def send_command_sync(self, command: str, params: Optional[Dict[str, Any]] = None, timeout: float = 25.0) -> Any:
        """Sends a command to the Chrome extension synchronously."""
        with self._command_lock:
            return self._send_command_sync_locked(command, params, timeout)

    @contextmanager
    def command_transaction(self):
        """Keep a multi-command browser operation from interleaving with another tool call."""
        with self._command_lock:
            yield

    def _send_command_sync_locked(self, command: str, params: Optional[Dict[str, Any]] = None, timeout: float = 25.0) -> Any:
        # 1. Direct WebSocket execution if extension connected to THIS process
        if self._ws is not None:
            req_id = f"cmd_{uuid.uuid4().hex[:8]}"

            async def _do_send():
                fut = self._loop.create_future()
                self._pending_requests[req_id] = fut
                payload = json.dumps({"id": req_id, "command": command, "params": params or {}})
                await self._ws.send(payload)
                return await asyncio.wait_for(fut, timeout=timeout)

            future = asyncio.run_coroutine_threadsafe(_do_send(), self._loop)
            return future.result(timeout=timeout)

        # 2. Transparent fallback to primary OpenAPI bridge on port 8002
        if self._check_remote_bridge():
            import urllib.request
            payload = json.dumps({"command": command, "params": params or {}, "timeout": timeout}).encode("utf-8")
            req = urllib.request.Request(
                "http://127.0.0.1:8002/extension_command",
                data=payload,
                headers={"Content-Type": "application/json"}
            )
            with urllib.request.urlopen(req, timeout=timeout + 5.0) as resp:
                return json.loads(resp.read().decode("utf-8"))

        raise ConnectionError(
            "Spectra Chrome Extension is not connected. "
            "Please ensure Chrome is open and the SpectraBrowser extension is loaded in chrome://extensions."
        )

    # ─── High-Level Browser Capabilities ───

    def navigate(self, url: str) -> Dict[str, Any]:
        """Navigates the attached Chrome tab to the specified URL."""
        return self.send_command_sync("navigate", {"url": url}, timeout=30.0)

    def inspect_page(self, session_id: str = "default") -> PageObservation:
        """Extracts semantic DOM tree and @ref assignments from the active tab."""
        data = self.send_command_sync("inspect_page", timeout=15.0)

        elements: List[SemanticElement] = []
        for el in data.get("interactive_elements", []):
            elements.append(SemanticElement(
                ref_id=el.get("ref_id", ""),
                role=el.get("role", "generic"),
                name=el.get("name", ""),
                selector=f"[data-spectra-ref='{el.get('ref_id')}']",
                tag_name=el.get("tag", "div"),
                is_visible=True,
                is_disabled=bool(el.get("disabled", False)),
                attributes=el.get("attributes", {}),
            ))

        forms: List[FormModel] = []
        for f in data.get("forms", []):
            forms.append(FormModel(
                form_ref_id=f.get("form_id", "form_1"),
                action="",
                method="POST",
                inputs=[
                    {
                        "ref_id": item.get("ref_id"),
                        "name": item.get("name", ""),
                        "input_type": item.get("type", "text"),
                    }
                    for item in f.get("inputs", [])
                ],
            ))

        obs = PageObservation(
            session_id=session_id,
            url=data.get("url", ""),
            title=data.get("title", ""),
            visible_text_summary=data.get("text", ""),
            visible_text_length=data.get("text_length", len(data.get("text", ""))),
            visible_text_truncated=bool(data.get("text_truncated", False)),
            interactive_elements=elements,
            forms=forms,
            screen_diagnosis={
                "screen_type": "active_tab",
                "summary": f"Live tab: {data.get('title', '')} with {len(elements)} interactive elements."
            }
        )
        return obs

    def navigate(self, url: str) -> Dict[str, Any]:
        """Navigates the active Chrome tab to a URL."""
        return self.send_command_sync("navigate", {"url": url}, timeout=15.0)

    def reload(self, ignore_cache: bool = True) -> Dict[str, Any]:
        """Reloads the active Chrome tab with DevTools Network and Console telemetry enabled."""
        return self.send_command_sync("reload", {"ignore_cache": ignore_cache}, timeout=20.0)

    def click(self, target: str) -> Dict[str, Any]:
        """Clicks an element by @ref, CSS selector, or accessible name."""
        return self.send_command_sync("click", {"target": target}, timeout=10.0)

    def type(self, target: str, value: str, clear: bool = False) -> Dict[str, Any]:
        """Types text into an element with React/Vue input setter and optional clear."""
        return self.send_command_sync("type", {"target": target, "value": value, "clear": clear}, timeout=10.0)

    def select(self, target: str, option: str) -> Dict[str, Any]:
        """Selects an option in a dropdown or combobox."""
        return self.send_command_sync("select", {"target": target, "option": option}, timeout=10.0)

    def scroll(self, direction: str = "down", amount: int = 600, target: Optional[str] = None) -> Dict[str, Any]:
        """Scrolls active tab viewport or scrolls a target element into view."""
        return self.send_command_sync("scroll", {"direction": direction, "amount": amount, "target": target}, timeout=10.0)

    def press_key(self, key: str = "Enter") -> Dict[str, Any]:
        """Dispatches a keyboard key event (e.g. Enter, Escape, Tab) to the focused element."""
        return self.send_command_sync("press_key", {"key": key}, timeout=10.0)

    def wait_for(self, target: str, state: str = "visible", timeout_ms: int = 15000) -> Dict[str, Any]:
        """Waits dynamically for target element to become visible, hidden, or attached."""
        return self.send_command_sync("wait_for", {"target": target, "state": state, "timeout_ms": timeout_ms}, timeout=(timeout_ms / 1000.0) + 5.0)

    def wait_idle(self, timeout_ms: int = 10000) -> Dict[str, Any]:
        """Waits for DOM mutations and network activity to settle."""
        return self.send_command_sync("wait_idle", {"timeout_ms": timeout_ms}, timeout=(timeout_ms / 1000.0) + 5.0)

    def screenshot(
        self,
        session_id: str = "default",
        save_to_disk: bool = False,
        return_base64: bool = True
    ) -> Dict[str, Any]:
        """Captures screenshot with Pure In-Memory Ephemeral Stream (0 hard disk usage by default).
        
        Args:
            session_id: Session identifier
            save_to_disk: If True, writes to disk with Rolling Ring Buffer (Max 2 files). Defaults to False (0 disk usage).
            return_base64: If True, returns in-memory base64 data URI for AI Agent Multimodal Vision. Defaults to True.
        """
        data = self.send_command_sync("screenshot", timeout=10.0)
        data_url = data.get("dataUrl", "")
        if not data_url or "," not in data_url:
            raise RuntimeError("Invalid screenshot data returned from extension.")

        base64_data = data_url.split(",", 1)[1]
        size_bytes = int(len(base64_data) * 0.75)
        size_kb = round(size_bytes / 1024, 2)

        filepath_str = None

        if save_to_disk:
            img_bytes = base64.b64decode(base64_data)
            target_dir = SCREENSHOTS_DIR / session_id
            target_dir.mkdir(parents=True, exist_ok=True)

            # Rolling Ring Buffer: Keep max 2 screenshot files in target_dir
            existing = sorted(list(target_dir.glob("scr_ext_*.png")), key=lambda p: p.stat().st_mtime)
            while len(existing) >= 2:
                oldest = existing.pop(0)
                try:
                    oldest.unlink()
                except Exception:
                    pass

            filename = f"scr_ext_{session_id}_{int(time.time())}.png"
            filepath = target_dir / filename
            with open(filepath, "wb") as f:
                f.write(img_bytes)
            filepath_str = str(filepath)

        return {
            "status": "success",
            "mode": "in_memory_ephemeral" if not save_to_disk else "disk_buffered",
            "disk_usage_bytes": 0 if not save_to_disk else size_bytes,
            "size_kb": size_kb,
            "format": "PNG",
            "file_path": filepath_str,
            "base64": data_url if return_base64 else None,
            "instructions": (
                "Screenshot captured purely in memory (0 disk bytes used). Agent can visually inspect 'base64' directly."
                if not save_to_disk else
                f"Screenshot saved with Rolling Buffer to '{filepath_str}'"
            )
        }

    def list_tabs(self) -> List[Dict[str, Any]]:
        """Lists all open tabs in user's Chrome."""
        return self.send_command_sync("list_tabs", timeout=5.0)

    def get_status(self) -> Dict[str, Any]:
        return self.send_command_sync("get_status", timeout=5.0)

    def create_tab(self, url: str = "about:blank", active: bool = False) -> Dict[str, Any]:
        return self.send_command_sync("create_tab", {"url": url, "active": active}, timeout=10.0)

    def close_tab(self, tab_id: int) -> Dict[str, Any]:
        return self.send_command_sync("close_tab", {"tabId": int(tab_id)}, timeout=10.0)

    def extract_fields(self, fields: Dict[str, str]) -> Dict[str, Any]:
        return self.send_command_sync("extract_fields", {"fields": fields}, timeout=15.0)

    def attach_tab(self, tab_id: Optional[int] = None) -> Dict[str, Any]:
        """Attaches to a specific tab or the current active tab."""
        return self.send_command_sync("attach_tab", {"tabId": tab_id}, timeout=8.0)

    def detach_tab(self) -> Dict[str, Any]:
        """Detaches from the currently attached tab."""
        return self.send_command_sync("detach_tab", timeout=5.0)

    def extract_images(self) -> List[Dict[str, Any]]:
        """Extracts all full-resolution images from the page with base64 data."""
        return self.send_command_sync("extract_images", timeout=120.0)

    def execute_cdp(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        """Executes a raw Chrome DevTools Protocol command."""
        return self.send_command_sync("cdp_command", {"method": method, "params": params or {}}, timeout=15.0)

