"""Agent-shaped throughput: K independent multi-turn conversations (each turn appends a tool result and asks for the next
step), run one after another (today's worker) vs all at once (parallel slots + async). Same total work either way."""
import json, sys, threading, time, urllib.request

HOST = "http://127.0.0.1:11434"
MODEL, K, TURNS, MODE = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), sys.argv[4]   # MODE: seq | par

def tool_output(conv, turn):
    return "\n".join(f"{conv}-{turn}-{i}: -rw-r--r-- 1 agent agent {i*37+turn} report_{i}.py" for i in range(25))   # ~300 tokens

def conversation(conv, stats):
    msgs = [{"role": "system", "content": "You are a coding agent in a sandbox. After each tool result, state your next step in about 80 words."},
            {"role": "user", "content": f"Task {conv}: the tests in /workspace fail. Investigate."}]
    for turn in range(TURNS):
        msgs.append({"role": "user", "content": "Tool result:\n" + tool_output(conv, turn)})
        body = json.dumps({"model": MODEL, "stream": False, "keep_alive": "10m", "messages": msgs,
                           "options": {"num_ctx": 8192, "num_predict": 120, "temperature": 0.7, "seed": conv}}).encode()
        req = urllib.request.Request(HOST + "/api/chat", data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=900) as r:
            d = json.load(r)
        msgs.append({"role": "assistant", "content": d["message"].get("content", "")})
        stats.append((d.get("prompt_eval_count", 0), d.get("eval_count", 0)))

# warm the model
conversation(99, [])
stats = []
t0 = time.monotonic()
if MODE == "seq":
    for c in range(K):
        conversation(c, stats)
else:
    ts = [threading.Thread(target=conversation, args=(c, stats)) for c in range(K)]
    for t in ts: t.start()
    for t in ts: t.join()
wall = time.monotonic() - t0
prompt = sum(s[0] for s in stats); gen = sum(s[1] for s in stats)
print(f"{MODEL} {MODE} conversations={K} turns={TURNS}: wall {wall:.1f}s for {len(stats)} model calls, "
      f"{gen} generated + {prompt} prompt-evaluated tokens, {gen/wall:.1f} gen tok/s, {wall/len(stats):.2f}s per call")
