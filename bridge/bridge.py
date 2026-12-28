#!/usr/bin/env python3
"""
k1c-bridge: Moonraker-compatible relay with an SFTP upload fast path.

OrcaSlicer talks plain HTTP/WS to this bridge. POST /server/files/upload is
streamed straight to the printer over SFTP (dropbear :2222); every other
request - including /printer/print/start - is relayed verbatim to nexusp
on :7125, so the slicer never notices anything changed.
"""

import asyncio
import logging
import os
import time

import aiohttp
import paramiko
from aiohttp import web

PRINTER = os.environ.get("PRINTER_HOST", "10.8.3.7")
MOONRAKER = f"http://{PRINTER}:7125"
WS_URL = f"ws://{PRINTER}:7125/websocket"
SFTP_PORT = int(os.environ.get("SFTP_PORT", "2222"))
SFTP_USER = os.environ.get("SFTP_USER", "root")
SFTP_KEY = os.environ.get("SFTP_KEY", "/etc/k1c-bridge/id_ecdsa_k1c")
GCODES = os.environ.get("GCODES_DIR", "/usr/data/printer_data/gcodes")
LISTEN_PORT = int(os.environ.get("LISTEN_PORT", "7199"))
CHUNK = 64 * 1024

logging.basicConfig(level=logging.INFO,
                    format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bridge").info    # called as log(...)

# hop-by-hop / recomputed by either side - never forwarded
DROP_REQ = {"host", "connection", "keep-alive", "transfer-encoding",
            "upgrade", "content-length", "expect"}
DROP_RESP = {"transfer-encoding", "connection", "keep-alive", "content-length"}


def _load_key():
    for cls in (paramiko.ECDSAKey, paramiko.Ed25519Key, paramiko.RSAKey):
        try:
            return cls.from_private_key_file(SFTP_KEY)
        except (paramiko.SSHException, FileNotFoundError):
            continue
    raise RuntimeError(f"cannot load private key {SFTP_KEY}")


def _sftp_connect():
    transport = paramiko.Transport((PRINTER, SFTP_PORT))
    transport.start_client(timeout=20)
    transport.auth_publickey(SFTP_USER, _load_key())
    return transport, paramiko.SFTPClient.from_transport(transport)


async def upload(request: web.Request) -> web.Response:
    """Accept OrcaSlicer's Moonraker upload, ship it to the printer via SFTP."""
    t0 = time.time()
    if request.content_type != "multipart/form-data":
        return web.json_response(
            {"error": {"code": 400, "message": "expected multipart upload"}},
            status=400)

    transport = sftp = None
    tmp = final = filename = None
    size = 0
    try:
        reader = await request.multipart()
        transport, sftp = await asyncio.to_thread(_sftp_connect)
        seen_file = False
        while True:
            part = await reader.next()
            if part is None:
                break
            if not part.filename:
                await part.read()          # form field (root=gcodes etc.)
                continue
            if seen_file:
                await part.read()          # only the first file is used
                continue
            seen_file = True
            filename = os.path.basename(part.filename.replace("\\", "/"))
            if not filename:
                return web.json_response(
                    {"error": {"code": 400, "message": "empty filename"}},
                    status=400)
            # upload to a temp file next to gcodes (same filesystem) so
            # nexusp only ever sees the complete file, then rename into place
            tmp = os.path.join(os.path.dirname(GCODES),
                               ".bridge_upload_" + filename)
            final = os.path.join(GCODES, filename)
            with sftp.open(tmp, "w") as remote:
                while True:
                    chunk = await part.read_chunk(CHUNK)
                    if not chunk:
                        break
                    remote.write(chunk)
                    size += len(chunk)
            try:
                sftp.posix_rename(tmp, final)
            except IOError:
                sftp.rename(tmp, final)
            tmp = None
        if not seen_file:
            return web.json_response(
                {"error": {"code": 400, "message": "no file in upload"}},
                status=400)
        log("uploaded %s (%d bytes) via SFTP in %.2fs",
            filename, size, time.time() - t0)
        return web.json_response({"result": {"item": {
            "path": filename, "root": "gcodes", "size": size,
            "modified": int(time.time()), "permissions": "rw"}}})
    except TypeError as exc:                # not a multipart request
        return web.json_response(
            {"error": {"code": 400, "message": str(exc)}}, status=400)
    except Exception as exc:                # noqa: BLE001 - report to slicer
        log("upload failed: %s", exc, exc_info=True)
        if tmp and sftp:
            try:
                sftp.remove(tmp)
            except Exception:               # noqa: BLE001
                pass
        return web.json_response(
            {"error": {"code": 500, "message": str(exc)}}, status=500)
    finally:
        if sftp:
            try:
                sftp.close()
            except Exception:               # noqa: BLE001
                pass
        if transport:
            try:
                transport.close()
            except Exception:               # noqa: BLE001
                pass


async def websocket_relay(request: web.Request) -> web.WebSocketResponse:
    """Pipe Moonraker's websocket (device tab live status) both ways."""
    client_ws = web.WebSocketResponse()
    await client_ws.prepare(request)
    session = request.app["session"]
    try:
        async with session.ws_connect(WS_URL, heartbeat=30) as printer_ws:

            async def client_to_printer():
                async for msg in client_ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await printer_ws.send_str(msg.data)
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        await printer_ws.send_bytes(msg.data)
                    else:
                        break

            async def printer_to_client():
                async for msg in printer_ws:
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        await client_ws.send_str(msg.data)
                    elif msg.type == aiohttp.WSMsgType.BINARY:
                        await client_ws.send_bytes(msg.data)
                    else:
                        break

            tasks = [asyncio.create_task(client_to_printer()),
                     asyncio.create_task(printer_to_client())]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except Exception as exc:                # noqa: BLE001
        log("websocket relay ended: %s", exc)
    finally:
        await client_ws.close()
    return client_ws


async def relay(request: web.Request) -> web.Response:
    """Forward everything else to nexusp unchanged."""
    session = request.app["session"]
    url = MOONRAKER + request.raw_path
    headers = {k: v for k, v in request.headers.items()
               if k.lower() not in DROP_REQ}
    body = await request.read()
    try:
        async with session.request(request.method, url, headers=headers,
                                   data=body, allow_redirects=False) as resp:
            payload = await resp.read()
            out = {k: v for k, v in resp.headers.items()
                   if k.lower() not in DROP_RESP}
            return web.Response(status=resp.status, body=payload, headers=out)
    except aiohttp.ClientError as exc:
        log("relay %s %s failed: %s", request.method, request.raw_path, exc)
        return web.json_response(
            {"error": {"code": 502, "message": f"printer unreachable: {exc}"}},
            status=502)


async def health(request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "printer": PRINTER})


async def _on_start(app):
    app["session"] = aiohttp.ClientSession(auto_decompress=False)


async def _on_stop(app):
    await app["session"].close()


def main() -> None:
    app = web.Application()
    app.on_startup.append(_on_start)
    app.on_cleanup.append(_on_stop)
    app.router.add_post("/server/files/upload", upload)
    app.router.add_get("/websocket", websocket_relay)
    app.router.add_get("/bridge/health", health)
    app.router.add_route("*", "/{tail:.*}", relay)
    log("listening on 0.0.0.0:%d -> %s, SFTP %s:%d",
        LISTEN_PORT, MOONRAKER, PRINTER, SFTP_PORT)
    web.run_app(app, host="0.0.0.0", port=LISTEN_PORT,
                print=lambda *a, **k: None)


if __name__ == "__main__":
    main()
