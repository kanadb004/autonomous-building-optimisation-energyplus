"""Ollama behaviour checks: think flag, seeded determinism, prefix cache, context length."""
import ollama

MODEL = "qwen2.5:3b-instruct"
c = ollama.Client()


def chat(prompt, **opts):
    return c.chat(model=MODEL, messages=[{"role": "user", "content": prompt}],
                  options=opts, keep_alive="5m")


# think kwarg accepted and harmless for a non-thinking model
for think in (None, False):
    try:
        r = c.chat(model=MODEL, messages=[{"role": "user", "content": "Say OK."}], think=think)
        print("think=%s ok: %r" % (think, r.message.content[:40]))
    except Exception as e:  # noqa: BLE001
        print("think=%s raised %s: %s" % (think, type(e).__name__, e))

# fixed seed, temperature 0.2 -> identical output?
p = "List three ways to reduce HVAC energy use in an office, one sentence each."
a = chat(p, seed=7, temperature=0.2, num_predict=120).message.content
b = chat(p, seed=7, temperature=0.2, num_predict=120).message.content
print("identical with fixed seed:", a == b)

# prefix cache -> does prompt_eval_count drop on the second identical call?
long = "Zone log line: temp 22.4 C, occupancy 3, setpoint 24.0.\n" * 150 + "Summarise in one word."
r1 = chat(long, seed=1, num_predict=4)
r2 = chat(long, seed=1, num_predict=4)
print("prompt_eval_count first/second:", r1.prompt_eval_count, r2.prompt_eval_count)

# default context length -> silent truncation?
huge = "alpha beta gamma delta epsilon\n" * 1500 + "Summarise in one word."
tok = len(huge.split())
r = chat(huge, seed=1, num_predict=4)
print("approx words sent:", tok, "prompt_eval_count:", r.prompt_eval_count)
print("same prompt with num_ctx=8192:", chat(huge, seed=1, num_predict=4, num_ctx=8192).prompt_eval_count)
