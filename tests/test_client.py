"""End-to-end test: official MCP Python SDK client <-> etap_mcp_server.py running on Python 3.8."""
import asyncio, json, os, subprocess, sys, threading, http.server, socketserver, base64, io

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PY38 = subprocess.check_output(["uv", "python", "find", "3.8"]).decode().strip()
HERE = os.path.dirname(os.path.abspath(__file__))
SERVER = os.path.join(HERE, "..", "server", "etap_mcp_server.py")


class H(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        body = json.dumps({"openapi": "3.0.1", "paths": {"/etap/api/v1/application/ping": {}}}).encode()
        self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0)); data = self.rfile.read(n)
        self.send_response(201); self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(b'{"echo":' + data + b'}')

    def log_message(self, *a): pass


def iserr(res):
    return getattr(res, "is_error", None) if hasattr(res, "is_error") else res.isError


def text_of(res):
    return "\n".join(c.text for c in res.content if c.type == "text")


async def main():
    httpd = socketserver.TCPServer(("127.0.0.1", 0), H)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()

    env = dict(os.environ, ETAP_DIR=os.path.join(HERE, "fake_etap"), ETAP_MCP_WORKSPACE="/tmp/etap-ws",
               PYTHONPATH=os.path.join(HERE, "mock"), ETAP_API_URL="${user_config.api_url}")
    params = StdioServerParameters(command=PY38, args=[SERVER], env=env)
    ok = 0
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            print("server:", init.server_info.name, init.server_info.version, "protocol", init.protocol_version)
            assert "ETAP MCP server" in (init.instructions or "")
            tools = await s.list_tools()
            names = [t.name for t in tools.tools]
            print(len(names), "tools:", names)
            assert len(names) == 19

            st = json.loads(text_of(await s.call_tool("etap_status", {})))
            print("status:", st["etapPy_client"], "| api_url_configured:", st["api_url_configured"], "| windows:", st["etap_windows"])
            assert st["etapPy_client"] == "importable" and st["api_url_configured"] is None; ok += 1

            # --- API layer with mock etapPy
            res = await s.call_tool("etap_connect", {"url": "http://localhost:60000"})
            t = text_of(res); print("connect:\n" + t[:600]); assert "pong from" in t and "projectdata" in t; ok += 1
            res = await s.call_tool("etap_api_describe", {"section": "projectdata"})
            d = json.loads(text_of(res)); assert any(m["name"] == "createelement" for m in d["methods"]); ok += 1
            res = await s.call_tool("etap_api_call", {"section": "projectdata", "method": "createelement",
                                                       "kwargs": {"elementType": "Bus", "name": "B9", "x": 5}})
            print("call:", text_of(res)); assert '"B9"' in text_of(res); ok += 1
            res = await s.call_tool("etap_api_call", {"section": "projectdata", "method": "getxml", "save_as": "olv.xml"})
            assert "saved to" in text_of(res); ok += 1
            res = await s.call_tool("etap_api_call", {"section": "nosuch", "method": "x"})
            print("bad section ->", iserr(res), text_of(res)[:120]); assert iserr(res); ok += 1

            # --- REST
            res = await s.call_tool("etap_rest", {"path": "http://127.0.0.1:%d/swagger/v1/swagger.json" % port})
            print("rest:", text_of(res)[:160].replace("\n", " ")); assert "HTTP 200" in text_of(res); ok += 1
            res = await s.call_tool("etap_rest", {"method": "POST", "path": "/x", "base_url": "http://127.0.0.1:%d" % port,
                                                  "body": {"a": 1}})
            assert "HTTP 201" in text_of(res) and '"a": 1' in text_of(res); ok += 1
            res = await s.call_tool("etap_rest", {"path": "https://example.com/"})
            assert iserr(res); ok += 1

            # --- files / templates
            res = await s.call_tool("etap_list_files", {"dir": "templates"}); print("templates:", text_of(res)); ok += 1
            res = await s.call_tool("etap_xml_outline", {"path": "templates:sample_template.xml"})
            print("outline:\n" + text_of(res)); assert "Element  x3" in text_of(res); ok += 1
            res = await s.call_tool("etap_read_file", {"path": "templates:utf16_template.xml", "max_chars": 80})
            assert "OLVTemplate" in text_of(res); ok += 1
            res = await s.call_tool("etap_write_file", {"path": "templates:PV_new.xml", "content": "<OLVTemplate><Elements/></OLVTemplate>"})
            print("write:", text_of(res)); assert "written" in text_of(res); ok += 1
            res = await s.call_tool("etap_write_file", {"path": "templates:PV_new.xml", "content": "<x/>"})
            assert iserr(res); ok += 1  # no silent overwrite
            res = await s.call_tool("etap_write_file", {"path": "templates:PV_new.xml", "content": "<x>", "overwrite": True})
            assert "NOT well-formed" in text_of(res); ok += 1
            res = await s.call_tool("etap_write_file", {"path": "/etc/passwd2", "content": "x"})
            assert iserr(res) and "not allowed" in text_of(res); ok += 1
            res = await s.call_tool("etap_read_file", {"path": "templates:../../../../etc/hostname"})
            assert iserr(res); ok += 1

            # --- GUI tools must fail cleanly off Windows
            res = await s.call_tool("etap_screenshot", {}); assert iserr(res) and "Windows" in text_of(res); ok += 1
            res = await s.call_tool("etap_click", {"x": 1}); assert iserr(res); ok += 1

            # --- prompts
            pl = await s.list_prompts(); assert pl.prompts[0].name == "ve_so_do_pv_mai_nha"
            pg = await s.get_prompt("ve_so_do_pv_mai_nha", {"ghi_chu": "3 pha 0,4 kV"})
            txt = pg.messages[0].content.text; assert "PV_20kWp" in txt and "3 pha" in txt; ok += 1
            print("prompt ok (%d chars)" % len(txt))
    print("ALL %d CHECKS PASSED" % ok)


asyncio.run(main())
