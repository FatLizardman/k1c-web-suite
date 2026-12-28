"""JSON-RPC websocket shim between Mainsail and stock nexusp.

Mainsail's init calls Moonraker methods that nexusp answers with 403
"Method unimplemented" (server.database.list) or does not provide at
all (server.webcams.*).  This relay forwards every message to the
printer, except requests it answers locally (DATABASE_STUBS and the
server.webcams.* family).

Relay hardening: pumps switch on the aiohttp message type explicitly.
PING/PONG frames must NOT tear the session down (breaking on any
non-TEXT frame killed the connection whenever Mainsail sent a
keepalive ping -> init/reconnect loop).

It also serves /stream/k1c: an MJPEG endpoint that polls Frigate's
latest.jpg and re-emits it as multipart frames, for anyone who wants
a snapshot-based mjpeg camera instead of the iframe one.
"""
import asyncio
import json
import logging
import time
import uuid

import aiohttp
from aiohttp import web

UPSTREAM = "ws://10.8.3.7:7125/websocket"
FRIGATE_SNAPSHOT = "http://10.8.3.44:5400/api/k1c/latest.jpg"
STREAM_POLL_FPS = 2.0
SLOW_RESPONSE_MS = 400
NO_RESPONSE_S = 10

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("shim")

# ------------------------------------------------------------- database
# nexusp implements database get/post/delete but not list; Mainsail's
# initServerData requires list and treats any error as fatal.
DATABASE_STUBS = {
    "server.database.list": {"namespaces": []},
}

# --------------------------------------------------------------- webcams
# nexusp has no server.webcams.* API at all.  Pre-seeded with the
# camera the user configured (Frigate UI as iframe); post/delete edits
# live in memory and fall back to this on shim restart.  post_item
# matches by name, so re-saving "k1c" from the settings dialog simply
# overwrites this entry (no duplicate).
WEBCAM_DEFAULT = {
    "uid": "k1c",
    "name": "k1c",
    "location": "printer",
    "service": "iframe",
    "enabled": True,
    "icon": "mdiWebcam",
    "stream_url": "http://10.8.3.44:5400/#k1c",
    "snapshot_url": "http://10.8.3.44:5400/#k1c",
    "flip_horizontal": False,
    "flip_vertical": False,
    "rotation": 0,
    "aspect_ratio": "16:9",
    "target_fps": 5,
    "target_fps_idle": 5,
    "extra_data": {},
    "source": "database",
}
_webcams = {WEBCAM_DEFAULT["uid"]: dict(WEBCAM_DEFAULT)}


def _identifier(params):
    """Mainsail sends delete_item a plain name string; Moonraker a dict."""
    if isinstance(params, str):
        return {"name": params}
    if isinstance(params, dict):
        return params
    return {}


def _webcam_stub(method, params):
    """Answer server.webcams.* locally.

    Returns (result, error); (None, None) means "not handled here".
    Response shapes match Moonraker so Mainsail behaves as against the
    real thing (list -> {webcams}, post -> {webcam} with a uid).
    """
    if method == "server.webcams.list":
        return {"webcams": list(_webcams.values())}, None
    if method == "server.webcams.get_item":
        ident = _identifier(params)
        for webcam in _webcams.values():
            if ident.get("uid") and webcam["uid"] == ident["uid"]:
                return {"webcam": webcam}, None
            if ident.get("name") and webcam["name"] == ident["name"]:
                return {"webcam": webcam}, None
        return None, {"code": 404, "message": "Webcam not found"}
    if method == "server.webcams.post_item":
        submitted = dict(params or {})
        matched_key = None
        for key, webcam in _webcams.items():
            if ((submitted.get("uid") and webcam["uid"] == submitted["uid"])
                    or webcam["name"] == submitted.get("name")):
                matched_key = key
                break
        merged = (dict(_webcams[matched_key]) if matched_key
                  else dict(WEBCAM_DEFAULT))
        if matched_key is None:
            merged.pop("uid", None)        # fresh uid for a new camera
        merged.update(submitted)
        if not merged.get("uid"):
            merged["uid"] = "shim-" + uuid.uuid4().hex[:12]
        if matched_key and matched_key != merged["uid"]:
            del _webcams[matched_key]
        _webcams[merged["uid"]] = merged
        log.info("webcam stored: %s (%s)", merged["name"],
                 merged.get("service"))
        return {"webcam": merged}, None
    if method == "server.webcams.delete_item":
        ident = _identifier(params)
        for key, webcam in list(_webcams.items()):
            if ((ident.get("uid") and webcam["uid"] == ident["uid"])
                    or webcam["name"] == ident.get("name")):
                del _webcams[key]
                log.info("webcam deleted: %s", webcam["name"])
        return {"webcams": list(_webcams.values())}, None
    return None, None


# ---------------------------------------------------------------- mjpeg
_snapshot = {"jpg": None, "updated": 0.0}
_poller = None
_poller_lock = asyncio.Lock()


async def _poll_frigate(session):
    last = None
    fails = 0
    while True:
        try:
            async with session.get(
                    FRIGATE_SNAPSHOT,
                    timeout=aiohttp.ClientTimeout(total=6)) as resp:
                if resp.status == 200:
                    data = await resp.read()
                    if data and data != last:
                        _snapshot["jpg"] = data
                        _snapshot["updated"] = time.time()
                        last = data
            fails = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:                     # noqa: BLE001
            fails += 1
            if fails == 1 or fails % 120 == 0:
                log.warning("frigate snapshot fetch failed (x%d): %s",
                            fails, exc)
        await asyncio.sleep(1.0 / STREAM_POLL_FPS)


async def stream_k1c(request):
    global _poller
    if _poller is None or _poller.done():
        async with _poller_lock:
            if _poller is None or _poller.done():
                _poller = asyncio.create_task(
                    _poll_frigate(request.app["session"]))
    for _ in range(100):                            # wait for first frame
        if _snapshot["jpg"] is not None:
            break
        await asyncio.sleep(0.1)
    if _snapshot["jpg"] is None:
        return web.Response(status=503,
                            text="no snapshot from Frigate yet")
    response = web.StreamResponse(headers={
        "Content-Type": "multipart/x-mixed-replace; boundary=frame",
        "Cache-Control": "no-cache, no-store, no-transform",
        "Connection": "keep-alive",
        "X-Accel-Buffering": "no",
    })
    await response.prepare(request)
    sent = None
    try:
        while True:
            transport = request.transport
            if transport is None or transport.is_closing():
                break
            jpg = _snapshot["jpg"]
            if jpg is not sent:
                await response.write(
                    b"--frame\r\nContent-Type: image/jpeg\r\n"
                    b"Content-Length: " + str(len(jpg)).encode()
                    + b"\r\n\r\n" + jpg + b"\r\n")
                sent = jpg
            await asyncio.sleep(0.25)
    except asyncio.CancelledError:
        raise
    except (ConnectionResetError, BrokenPipeError, RuntimeError,
            aiohttp.ClientError):
        pass
    finally:
        try:
            await response.write_eof()
        except Exception:                            # noqa: BLE001
            pass
    return response


# ------------------------------------------------- request timing (diag)
_pending = {}          # json-rpc id -> [method, monotonic t0]


def _track_request(data):
    """Log every client request; warn when older ones go unanswered."""
    rid = data.get("id")
    if rid is None or not data.get("method"):
        return
    _pending[rid] = [data["method"], time.monotonic()]
    log.info("-> %s (id=%s)", data["method"], rid)
    now = time.monotonic()
    for pid, (pmethod, pt0) in list(_pending.items()):
        if pid != rid and now - pt0 > NO_RESPONSE_S:
            log.warning("NO RESPONSE: %s (id=%s, %.0fs)",
                        pmethod, pid, now - pt0)
            _pending.pop(pid, None)


def _track_response(data):
    rid = data.get("id")
    if rid is None or ("result" not in data and "error" not in data):
        return                                    # notification: skip
    entry = _pending.pop(rid, None)
    if entry is None:
        return
    ms = (time.monotonic() - entry[1]) * 1000
    if ms > SLOW_RESPONSE_MS or "error" in data:
        log.info("<= %s (id=%s) %.0fms%s", entry[0], rid, ms,
                 "  ERROR" if "error" in data else "")


# --------------------------------------------------------------- routes
async def health(request):
    age = (time.time() - _snapshot["updated"]) if _snapshot["updated"] else None
    return web.json_response({
        "ok": True,
        "stubbed": sorted(DATABASE_STUBS),
        "webcams": [w["name"] for w in _webcams.values()],
        "pending_requests": len(_pending),
        "snapshot_age_s": round(age, 1) if age is not None else None,
        "poller_alive": bool(_poller and not _poller.done()),
    })


async def websocket_handler(request):
    client = web.WebSocketResponse(heartbeat=30)
    await client.prepare(request)
    upstream = await request.app["session"].ws_connect(UPSTREAM, heartbeat=30)
    log.info("client connected -> nexusp")

    async def client_to_upstream():
        async for msg in client:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    data = None
                if isinstance(data, dict) and data.get("method"):
                    method = data["method"]
                    if method in DATABASE_STUBS:
                        result, error = DATABASE_STUBS[method], None
                    elif method.startswith("server.webcams."):
                        result, error = _webcam_stub(method,
                                                     data.get("params"))
                    else:
                        result, error = None, None
                    if result is not None or error is not None:
                        log.info("answered %s locally", method)
                        reply = {"jsonrpc": "2.0", "id": data.get("id")}
                        if error is not None:
                            reply["error"] = error
                        else:
                            reply["result"] = result
                        await client.send_str(json.dumps(reply))
                        continue
                    _track_request(data)
                await upstream.send_str(msg.data)
            elif msg.type == web.WSMsgType.BINARY:
                await upstream.send_bytes(msg.data)
            elif msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED,
                              web.WSMsgType.ERROR):
                break
            # PING/PONG and anything else: aiohttp's autoping already
            # replied; never tear down the session over a keepalive.

    async def upstream_to_client():
        async for msg in upstream:
            if msg.type == web.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except ValueError:
                    data = None
                if isinstance(data, dict):
                    _track_response(data)
                await client.send_str(msg.data)
            elif msg.type == web.WSMsgType.BINARY:
                await client.send_bytes(msg.data)
            elif msg.type in (web.WSMsgType.CLOSE, web.WSMsgType.CLOSED,
                              web.WSMsgType.ERROR):
                break

    pumps = [asyncio.create_task(client_to_upstream()),
             asyncio.create_task(upstream_to_client())]
    await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
    for task in pumps:
        task.cancel()
    await asyncio.gather(*pumps, return_exceptions=True)
    if not upstream.closed:
        await upstream.close()
    if not client.closed:
        await client.close()
    log.info("session closed")
    return client


async def on_startup(app):
    app["session"] = aiohttp.ClientSession()


async def on_cleanup(app):
    global _poller
    if _poller is not None:
        _poller.cancel()
    await app["session"].close()


def main():
    app = web.Application()
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    app.router.add_get("/health", health)
    app.router.add_get("/stream/k1c", stream_k1c)
    app.router.add_get("/websocket", websocket_handler)
    log.info("shim listening on 0.0.0.0:8087 -> %s", UPSTREAM)
    web.run_app(app, host="0.0.0.0", port=8087,
                print=lambda *args: None)


if __name__ == "__main__":
    main()
