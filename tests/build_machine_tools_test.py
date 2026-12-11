#!/usr/bin/env python3
"""patches/0105 on a host llama-server: with --tools-runtime
command-server:<host>:<port>, the stock tools (read_file, write_file,
edit_file, file_glob_search, grep_search, exec_shell_command, get_info) run
through the command server's POST /exec (scripts/server_ubuntu26.py), as on
the PS5 with the build_machine_tools setting.

The command server here is the real one's request handler, on a free port, so
the commands run on this machine, in a temporary folder.

    python3 tests/build_machine_tools_test.py --build build/host-tools
"""
from contextlib import ExitStack
from http.server import HTTPServer
from pathlib import Path
import argparse
import importlib.util
import json
import os
import tempfile
import threading
import urllib.error
import urllib.request

from fleet_rpc_smoke import free_ports, spawn, wait_ready
from make_fleet_fixture import ROOT, make_fixture

TOKEN = "test-token"
TOOLS = "read_file,write_file,edit_file,file_glob_search,grep_search,exec_shell_command,get_info"


def command_server_module():
    spec = importlib.util.spec_from_file_location("server_ubuntu26", ROOT / "scripts/server_ubuntu26.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def call(port, tool, params, cwd=None):
    headers = {"Content-Type": "application/json"}
    if cwd:
        headers["x-tool-cwd"] = cwd
    req = urllib.request.Request(f"http://127.0.0.1:{port}/tools", method="POST", headers=headers,
                                 data=json.dumps({"tool": tool, "params": params}).encode())
    try:
        with urllib.request.urlopen(req, timeout=60) as response:
            return response.status, json.load(response)
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode(errors="replace")


def text(body):
    return body.get("plain_text_response", json.dumps(body)) if isinstance(body, dict) else body


def run(build, output):
    output.mkdir(parents=True, exist_ok=True)
    fixture = make_fixture(output / "tiny-llama.gguf")
    server = build / "bin/llama-server"
    if not server.is_file():
        raise FileNotFoundError(server)
    srv = command_server_module()
    srv.TOKEN = TOKEN
    port, command_port, dead_port = free_ports(3)
    commands = HTTPServer(("127.0.0.1", command_port), srv.Handler)
    threading.Thread(target=commands.serve_forever, daemon=True).start()

    def llama(stack, name, runtime_port, token=TOKEN):
        p = free_ports(1)[0]
        cmd = [str(server), "--model", str(fixture), "--host", "127.0.0.1", "--port", str(p),
               "--ctx-size", "256", "--parallel", "1", "--threads", "2", "--device", "none",
               "--gpu-layers", "0", "--fit", "off", "--no-warmup", "--tools", TOOLS,
               "--tools-runtime", f"command-server:127.0.0.1:{runtime_port}"]
        env = dict(os.environ, LLAMA_REMOTE_COMMAND_TOKEN=token)
        # the server's own folder must not be where the files land
        env.pop("LLAMA_TOOLS_ROOT", None)
        process = spawn(stack, cmd, output / f"{name}.log", env)
        wait_ready(process, p, http=True)
        return p

    with ExitStack() as stack, tempfile.TemporaryDirectory() as work:
        stack.callback(commands.server_close)
        stack.callback(commands.shutdown)
        p = llama(stack, "server", command_port)
        work = Path(work)

        # write_file makes the folders and writes the bytes on the "build machine"
        status, body = call(p, "write_file", {"path": str(work / "src/a.txt"), "content": "one\ntwo 'quoted' \"x\"\nthree\n"})
        assert status == 200, body
        assert (work / "src/a.txt").read_text() == "one\ntwo 'quoted' \"x\"\nthree\n"

        # read_file reads them back, a relative path against x-tool-cwd
        status, body = call(p, "read_file", {"path": "src/a.txt"}, cwd=str(work))
        assert status == 200 and "two 'quoted'" in text(body), body

        # edit_file
        status, body = call(p, "edit_file", {"path": str(work / "src/a.txt"),
                                             "edits": [{"old_text": "three", "new_text": "3"}]})
        assert status == 200, body
        assert (work / "src/a.txt").read_text().endswith("3\n"), (work / "src/a.txt").read_text()

        # the searches
        (work / "src/b.py").write_text("needle = 1\n")
        status, body = call(p, "file_glob_search", {"path": str(work), "include": "**/*.py"})
        assert status == 200 and "b.py" in text(body), body
        status, body = call(p, "grep_search", {"path": str(work), "pattern": "needle"})
        assert status == 200 and "b.py" in text(body), body

        # a shell there, in x-tool-cwd
        status, body = call(p, "exec_shell_command", {"command": "pwd; ls src | wc -l; exit 4"}, cwd=str(work))
        assert status == 200, body
        out = text(body)
        assert str(work) in out and "\n2\n" in out and "[exit code: 4]" in out, out

        # get_info describes that machine
        status, body = call(p, "get_info", {}, cwd=str(work))
        assert status == 200 and body["os"].startswith("Linux") and body["cwd"] == str(work), body

        # read_file in parts (patches/0106): a long file is not refused; each part says where to go
        # on, and following the notes reads every line once
        lines = [f"line {i:05d} " + "x" * 30 for i in range(1, 2001)]
        (work / "big.txt").write_text("\n".join(lines) + "\n")
        got, start, calls = [], 1, 0
        while True:
            calls += 1
            status, body = call(p, "read_file", {"path": str(work / "big.txt"), "start_line": start})
            assert status == 200, body
            out = text(body)
            if "continue with start_line=" not in out:
                assert out.count("[lines ") == 0 or "of 2000 shown]" in out, out[-200:]
                got += [l for l in out.splitlines() if l.startswith("line ")]
                break
            note = out.rsplit("\n", 1)[1]
            assert note.startswith(f"[lines {start}-") and " of 2000 shown, the 16 KB limit" in note, note
            nxt = int(note.rsplit("=", 1)[1].rstrip("]"))
            got += [l for l in out.splitlines() if l.startswith("line ")]
            assert len(got) == nxt - 1, (len(got), nxt)
            start = nxt
        assert got == lines and calls == 6, (len(got), calls)

        # a range inside the limit has no note; a cut range says so and points within the range
        status, body = call(p, "read_file", {"path": str(work / "big.txt"), "start_line": 10, "end_line": 12})
        assert text(body) == "".join(l + "\n" for l in lines[9:12]), text(body)
        status, body = call(p, "read_file", {"path": str(work / "big.txt"), "start_line": 1, "end_line": 1500,
                                             "append_loc": True})
        assert "continue with start_line=" in text(body) and text(body).startswith("1→line 00001"), text(body)[-200:]

        # past the end, and a single line longer than the limit
        status, body = call(p, "read_file", {"path": str(work / "big.txt"), "start_line": 5000})
        assert text(body) == "[the file has 2000 lines; start_line 5000 is past its end]", body
        (work / "min.js").write_text("a" * 40000 + "\nend\n")
        status, body = call(p, "read_file", {"path": str(work / "min.js")})
        out = text(body)
        assert "[line 1 is 40000 bytes; only its first 16384 are shown]" in out, out[-300:]
        assert out.endswith("[lines 1-1 of 2 shown, the 16 KB limit; continue with start_line=2]"), out[-200:]

        # a missing file is a missing file
        status, body = call(p, "read_file", {"path": str(work / "nope.txt")})
        assert "did not answer" not in text(body), body

        # a wrong token: refused, said so
        p2 = llama(stack, "server-wrong-token", command_port, token="wrong")
        status, body = call(p2, "read_file", {"path": str(work / "src/a.txt")})
        assert status != 200 and "refused the token" in text(body), (status, body)

        # no command server: said so, not "file not found"
        p3 = llama(stack, "server-no-command-server", dead_port)
        status, body = call(p3, "read_file", {"path": str(work / "src/a.txt")})
        assert status != 200 and "did not answer" in text(body), (status, body)

    print("build machine tools: files written, read, edited and searched there; shell, get_info and errors right")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", type=Path, default=ROOT / "build/host-tools")
    parser.add_argument("--output", type=Path, default=ROOT / "build/build-machine-tools")
    args = parser.parse_args()
    run(args.build.resolve(), args.output.resolve())
