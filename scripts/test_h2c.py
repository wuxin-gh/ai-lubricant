import sys, os
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import httpx, struct
from node_server import agentcompose_v2_pb2 as pb

url = "http://127.0.0.1:8001/agentcompose.v2.NodeService/NodeConnect"
headers = {
    "content-type": "application/connect+proto",
    "connect-protocol-version": "1",
}

try:
    with httpx.Client(http2=True, timeout=10) as c:
        with c.stream("POST", url, headers=headers) as r:
            print("status:", r.http_version, r.status_code)
            print("headers:", dict(r.headers))
            data = r.read()
            print("body len:", len(data))
            if len(data) >= 5:
                flag, length = struct.unpack(">BI", data[:5])
                msg = pb.NodeDownstreamFrame()
                msg.ParseFromString(data[5:5+length])
                print("frame:", msg.WhichOneof("frame"))
                if msg.HasField("server_hello"):
                    print("server_time:", msg.server_hello.server_time)
except Exception as e:
    print("ERR:", type(e).__name__, e, file=sys.stderr)
