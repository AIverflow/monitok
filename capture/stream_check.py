"""Does a real streamed LLM answer arrive progressively through the capture proxy?

Manual check, not part of the test suite (it makes one real, tiny API call).
Run it after touching the streaming code in monitok_capture.py, or when a client
seems to show answers in one block.

  OPENROUTER_API_KEY=... python3 capture/stream_check.py            # via the proxy 127.0.0.1:9090
  OPENROUTER_API_KEY=... python3 capture/stream_check.py --direct   # no proxy, reference run
  add --gzip to send Accept-Encoding: gzip like many clients do
  add <provider/model> (any argument with a slash) to change the model

The request asks for ~600 output tokens (a few hundredths of a cent), long
enough to tell the two cases apart. Verdict, from the arrival times of the
`data:` chunks: progressive when the first and last chunk are well apart,
held back when the first chunk arrives with the last, inconclusive when the
answer finished in under a second (run it again or use a slower model).
Stdlib only.
"""
import http.client, json, os, ssl, sys, time

HOST, PROXY, CA = "openrouter.ai", ("127.0.0.1", 9090), "/opt/monitok/mitmproxy-ca-cert.pem"
MODEL = next((a for a in sys.argv[1:] if "/" in a), "deepseek/deepseek-v4.1-flash")
direct, gzip = "--direct" in sys.argv, "--gzip" in sys.argv

ctx = ssl.create_default_context()
if not direct:
    ctx.load_verify_locations(CA)  # trust the proxy CA on top of the system store
    conn = http.client.HTTPSConnection(*PROXY, context=ctx, timeout=120)
    conn.set_tunnel(HOST, 443)
else:
    conn = http.client.HTTPSConnection(HOST, 443, context=ctx, timeout=120)

body = json.dumps({
    "model": MODEL, "stream": True, "max_tokens": 600,
    "messages": [{"role": "user", "content": "Count from 1 to 200, one number per line, nothing else."}],
})
headers = {"Authorization": "Bearer " + os.environ["OPENROUTER_API_KEY"],
           "Content-Type": "application/json",
           "Accept-Encoding": "gzip" if gzip else "identity"}
t0 = time.monotonic()
conn.request("POST", "/api/v1/chat/completions", body, headers)
resp = conn.getresponse()
print("status", resp.status, "| content-type", resp.getheader("Content-Type"),
      "| content-encoding", resp.getheader("Content-Encoding"))
issuer = dict(x[0] for x in conn.sock.getpeercert()["issuer"]).get("organizationName")
print("cert issuer:", issuer, "(mitmproxy = the proxy reads the call)")

times = []
while True:
    line = resp.readline()
    if not line:
        break
    if line.startswith(b"data:") and b"[DONE]" not in line:
        times.append(time.monotonic() - t0)
if not times:
    sys.exit("no data lines received (wrong key or model?)")
spread = times[-1] - times[0]
print(f"{len(times)} chunks | first {times[0]:.2f}s | middle {times[len(times)//2]:.2f}s | last {times[-1]:.2f}s | spread {spread:.2f}s")
if len(times) < 10 or times[-1] < 1.0:
    verdict = "inconclusive: answer too short or too fast to tell"
elif spread < 0.05 * times[-1]:  # a held-back stream delivers the first chunk with the last
    verdict = "HELD BACK: all chunks arrived together"
else:
    verdict = "progressive: chunks arrived over time"
print("VERDICT:", verdict)
