# SPDX-License-Identifier: MIT
"""Local HTTP bridge for the BlendGuard trusted editing workbench."""

import hashlib
import hmac
import http.server
import json
import os
import queue
import secrets
import socketserver
import threading
from concurrent.futures import Future, TimeoutError

try:
    import bpy
except ModuleNotFoundError as error:
    if error.name != "bpy":
        raise
    bpy = None

bl_info = {
    "name": "BlendGuard Workbench Bridge",
    "author": "BlendGuard",
    "version": (0, 2, 0),
    "blender": (4, 2, 0),
    "location": "View3D > Sidebar > Bridge",
    "description": "Local bridge for BlendGuard trusted editing",
    "category": "3D View",
}

HOST = "127.0.0.1"
PORT = 9878
TASK_TIMEOUT = 180.0
TIMER_INTERVAL = 0.02
MAX_BODY_BYTES = 65_536
_EXTENSIONS = {"snapshot": ".blend", "load": ".blend", "export": ".glb"}

_QUEUE = queue.Queue(maxsize=16)
_HTTPD = None
_SERVER_THREAD = None
_LAST_INFO = {}


class RequestError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _state_dir():
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "blender-bridge")


def _token_path():
    return os.environ.get("BLENDER_BRIDGE_TOKEN_FILE") or os.path.join(_state_dir(), "token")


def _ensure_token():
    override = os.environ.get("BLENDER_BRIDGE_TOKEN", "").strip()
    if override:
        return override
    path = _token_path()
    if not os.environ.get("BLENDER_BRIDGE_TOKEN_FILE"):
        os.makedirs(_state_dir(), exist_ok=True)
        try:
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(secrets.token_hex(24))
        except FileExistsError:
            pass
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def _valid_token(provided, expected):
    return bool(provided and expected) and hmac.compare_digest(
        provided.encode("utf-8"), expected.encode("utf-8")
    )


def _content_length(value):
    if value is None or not value.isascii() or not value.isdecimal():
        raise RequestError("Content-Length must be a non-negative integer")
    digits = value.lstrip("0") or "0"
    if len(digits) > 5 or int(digits) > MAX_BODY_BYTES:
        raise RequestError("Request body exceeds 65536 bytes", 413)
    return int(digits)


def _allowed_dirs():
    setting = os.environ.get("BLENDER_BRIDGE_ALLOWED_DIRS")
    if setting is None:
        return [os.path.join(_state_dir(), "workspace")]
    return [root for root in setting.split(os.pathsep) if os.path.isabs(root)]


def _inside(root, candidate):
    try:
        return os.path.normcase(os.path.commonpath([root, candidate])) == os.path.normcase(root)
    except ValueError:
        return False


def _validate_path(value, extension):
    if not isinstance(value, str) or not value or "\0" in value or not os.path.isabs(value):
        raise RequestError("An absolute file path is required")
    drive, tail = os.path.splitdrive(value)
    parts = tail.replace(os.altsep, os.sep).split(os.sep) if os.altsep else tail.split(os.sep)
    if ".." in parts or (os.name == "nt" and (
        not drive or drive.startswith(("\\\\?\\", "\\\\.\\"))
        or ":" in tail or any(part.endswith((".", " ")) for part in parts if part != ".")
    )):
        raise RequestError("Invalid path components")
    if os.path.splitext(value)[1].lower() != extension:
        raise RequestError(f"Expected a {extension} file")

    candidate = os.path.normpath(value)
    try:
        parent = os.path.realpath(os.path.dirname(candidate), strict=True)
        if not os.path.isdir(parent):
            raise OSError("Expected a directory")
        target = os.path.join(parent, os.path.basename(candidate))
        if os.path.lexists(target):
            target = os.path.realpath(target, strict=True)
            if not os.path.isfile(target):
                raise OSError("Expected a regular file")
    except (OSError, ValueError):
        raise RequestError("File path cannot be resolved") from None

    for root in _allowed_dirs():
        try:
            real_root = os.path.realpath(root, strict=True)
        except (OSError, ValueError):
            continue
        if _inside(real_root, parent) and _inside(real_root, target):
            if os.path.splitext(target)[1].lower() == extension:
                return target
    raise RequestError("File path is outside the allowed directories or has an invalid extension")


def _validate_payload(op, payload):
    if not isinstance(payload, dict):
        raise RequestError("Expected a JSON object")
    allowed = {"path", "backup"} if op == "load" else {"path"}
    if payload.keys() - allowed:
        raise RequestError("Unexpected request fields")
    target = _validate_path(payload.get("path"), _EXTENSIONS[op])
    result = {"path": target}
    if op == "load":
        if not os.path.isfile(target):
            raise RequestError("The Blender file does not exist", 404)
        if "backup" in payload:
            result["backup"] = _validate_path(payload["backup"], ".blend")
            if os.path.normcase(result["backup"]) == os.path.normcase(target):
                raise RequestError("Backup and delivery must use different paths")
    return result


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _main_thread_pump():
    try:
        while True:
            op, payload, future = _QUEUE.get_nowait()
            if future.set_running_or_notify_cancel():
                future.set_result(_execute(op, payload))
    except queue.Empty:
        pass
    return TIMER_INTERVAL


def _save_copy(target):
    if os.path.lexists(target):
        raise RequestError("The snapshot or backup already exists", 409)
    if "FINISHED" not in bpy.ops.wm.save_as_mainfile(filepath=target, copy=True):
        raise RuntimeError("Blender did not save the copy")


def _execute(op, payload):
    try:
        if op == "info":
            scene = bpy.context.scene
            data = {
                "version": bpy.app.version_string,
                "file": bpy.data.filepath or None,
                "objects": len(bpy.data.objects),
                "scene": scene.name if scene else None,
            }
            _LAST_INFO.update(data)
        elif op == "snapshot":
            target = _validate_payload(op, payload)["path"]
            _save_copy(target)
            data = {
                "path": target,
                "size": os.path.getsize(target),
                "sha256": _sha256(target),
            }
        elif op == "load":
            payload = _validate_payload(op, payload)
            target = payload["path"]
            backup = payload.get("backup")
            if backup:
                _save_copy(backup)
            if "FINISHED" not in bpy.ops.wm.open_mainfile(filepath=target, use_scripts=False):
                raise RuntimeError("Blender did not open the delivery")
            data = {
                "path": target,
                "backup": backup,
                "file": bpy.data.filepath or None,
                "objects": len(bpy.data.objects),
            }
        elif op == "export":
            target = _validate_payload(op, payload)["path"]
            if "FINISHED" not in bpy.ops.export_scene.gltf(filepath=target, export_format="GLB", use_selection=False):
                raise RuntimeError("Blender did not export the scene")
            data = {"path": target, "size": os.path.getsize(target)}
        else:
            raise RequestError("Unsupported operation")
        return 200, {"ok": True, "data": data}
    except RequestError as error:
        return error.status, {"ok": False, "error": str(error)}
    except Exception:
        return 500, {"ok": False, "error": "Blender could not complete the operation"}


def _submit(op, payload, timeout):
    future = Future()
    try:
        _QUEUE.put_nowait((op, payload, future))
    except queue.Full:
        return 503, {"ok": False, "error": "Blender is busy"}
    try:
        return future.result(timeout=timeout)
    except TimeoutError:
        future.cancel()
        return 504, {"ok": False, "error": "Blender did not respond in time"}


class _Handler(http.server.BaseHTTPRequestHandler):
    server_version = "BlenderBridge/0.2"
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, *_args):  # 静默日志
        pass

    def _allowed_token(self):
        header = self.headers.get("X-Bridge-Token", "")
        try:
            return _valid_token(header, self.server.token)
        except UnicodeError:
            return False

    def _send(self, status, body):
        self.close_connection = True
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        if self.path not in ("/health", "/"):
            self._send(404, {"ok": False, "error": "not found"})
            return
        if not self._allowed_token():
            self._send(401, {"ok": False, "error": "缺少或错误的 X-Bridge-Token"})
            return
        status, info = _submit("info", {}, 5.0)
        if status != 200:
            info = {"ok": True, "data": dict(_LAST_INFO) or {"version": bpy.app.version_string}}
        self._send(200, info)

    def do_POST(self):  # noqa: N802
        if not self._allowed_token():
            self._send(401, {"ok": False, "error": "缺少或错误的 X-Bridge-Token"})
            return
        routes = {"/snapshot": "snapshot", "/load": "load", "/export": "export"}
        op = routes.get(self.path)
        if not op:
            self._send(404, {"ok": False, "error": "not found"})
            return
        try:
            lengths = self.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or "Transfer-Encoding" in self.headers:
                raise RequestError("A single Content-Length header is required")
            length = _content_length(lengths[0])
            raw = self.rfile.read(length)
            if len(raw) != length:
                raise RequestError("Incomplete request body")
            payload = json.loads(raw)
            _validate_payload(op, payload)
        except RequestError as error:
            self._send(error.status, {"ok": False, "error": str(error)})
            return
        except (ValueError, RecursionError):
            self._send(400, {"ok": False, "error": "Invalid JSON request"})
            return
        self._send(*_submit(op, payload, TASK_TIMEOUT))


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, handler, token):
        self.token = token
        super().__init__(address, handler)


def _start_server():
    global _HTTPD, _SERVER_THREAD
    if _HTTPD is not None:
        return True
    try:
        token = _ensure_token()
        if not token:
            raise ValueError("Empty bridge token")
        if "BLENDER_BRIDGE_ALLOWED_DIRS" not in os.environ:
            os.makedirs(os.path.join(_state_dir(), "workspace"), exist_ok=True)
        _HTTPD = _Server((HOST, PORT), _Handler, token)
    except (OSError, ValueError):
        print(f"[blender-bridge] 无法启动桥接，请检查端口 {PORT}、令牌和工作目录")
        return False
    if not bpy.app.timers.is_registered(_main_thread_pump):
        bpy.app.timers.register(_main_thread_pump, first_interval=TIMER_INTERVAL, persistent=True)
    _SERVER_THREAD = threading.Thread(target=_HTTPD.serve_forever, name="blender-bridge", daemon=True)
    _SERVER_THREAD.start()
    print(f"[blender-bridge] Listening on http://{HOST}:{PORT}")
    return True


def _stop_server():
    global _HTTPD, _SERVER_THREAD
    if _HTTPD is None:
        return
    _HTTPD.shutdown()
    _HTTPD.server_close()
    _HTTPD = None
    _SERVER_THREAD = None
    while True:
        try:
            _, _, future = _QUEUE.get_nowait()
        except queue.Empty:
            break
        if future.set_running_or_notify_cancel():
            future.set_result((503, {"ok": False, "error": "Bridge stopped"}))
    if bpy.app.timers.is_registered(_main_thread_pump):
        bpy.app.timers.unregister(_main_thread_pump)


if bpy is not None:
    class BRIDGE_OT_start(bpy.types.Operator):
        bl_idname = "blender_bridge.start"
        bl_label = "Start Bridge"
        bl_description = "启动 BlendGuard Workbench 本机桥接"

        def execute(self, _context):
            ok = _start_server()
            self.report({"INFO"} if ok else {"ERROR"}, "Bridge 已启动" if ok else "Bridge 启动失败")
            return {"FINISHED"} if ok else {"CANCELLED"}


    class BRIDGE_OT_stop(bpy.types.Operator):
        bl_idname = "blender_bridge.stop"
        bl_label = "Stop Bridge"
        bl_description = "停止本机 HTTP 桥接"

        def execute(self, _context):
            _stop_server()
            self.report({"INFO"}, "Bridge 已停止")
            return {"FINISHED"}


    class BRIDGE_PT_panel(bpy.types.Panel):
        bl_label = "BlendGuard Workbench Bridge"
        bl_space_type = "VIEW_3D"
        bl_region_type = "UI"
        bl_category = "Bridge"

        def draw(self, _context):
            layout = self.layout
            running = _HTTPD is not None
            layout.label(text=f"端口 {PORT}：{'运行中' if running else '未启动'}")
            if running:
                layout.label(text="令牌：" + "已生成")
                layout.operator("blender_bridge.stop")
            else:
                layout.operator("blender_bridge.start")

    _CLASSES = (BRIDGE_OT_start, BRIDGE_OT_stop, BRIDGE_PT_panel)
else:
    _CLASSES = ()


def register():
    for cls in _CLASSES:
        bpy.utils.register_class(cls)
    _start_server()


def unregister():
    _stop_server()
    for cls in reversed(_CLASSES):
        try:
            bpy.utils.unregister_class(cls)
        except RuntimeError:
            pass


if __name__ == "__main__":
    register()
