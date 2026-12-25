// node ops/probe.mjs http://127.0.0.1:8180 [samples] [path]
const [base, count = "5", path = "/healthz"] = process.argv.slice(2);
const samples = Number(count);
if (!base || !Number.isInteger(samples) || samples < 1 || samples > 100)
  throw new Error("Supply an origin and 1–100 samples");
const times = [];
for (let n = 0; n < samples; n++) {
  const start = performance.now();
  const response = await fetch(new URL(path, base), {
    signal: AbortSignal.timeout(5000), cache: "no-store", redirect: "error",
  });
  if (!response.ok || (await response.json()).status !== "ok")
    throw new Error("Health check failed");
  times.push(performance.now() - start);
}
times.sort((a, b) => a - b);
console.log(JSON.stringify({ samples, p95_ms: Math.ceil(times[Math.ceil(samples * .95) - 1]) }));
