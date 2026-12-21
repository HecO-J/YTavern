"""Standard-library SDK for a line-delimited JSON-RPC worker."""
import json
import sys

MAX_FRAME = 1024 * 1024


class PluginWorkerBase:
    def handle(self, method, params):
        if method == "plugin.health":
            return {"ready": True}
        raise ValueError("未知的后台操作")

    def run(self):
        output = sys.stdout.buffer
        sys.stdout = sys.stderr
        while line := sys.stdin.buffer.readline(MAX_FRAME + 1):
            if len(line) > MAX_FRAME or not line.endswith(b"\n"):
                return
            request = json.loads(line)
            reply = {"jsonrpc": "2.0", "id": request["id"]}
            try:
                reply["result"] = self.handle(request["method"], request.get("params", {}))
            except Exception as exc:
                print(str(exc)[:2048], file=sys.stderr)
                reply["error"] = {"code": -32000, "message": str(exc)[:2048]}
            output.write(json.dumps(reply, ensure_ascii=False, allow_nan=False).encode("utf-8") + b"\n")
            output.flush()
