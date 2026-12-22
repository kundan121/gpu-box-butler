// gpu-butler: OpenClaw plugin that gives the agent typed tools for the
// GPU box butler daemon (queue, watch, pause, resume, hold a GPU).
// No dependencies: parameters are plain JSON Schema, HTTP is global fetch.

const BUTLER_URL = (process.env.BUTLER_URL ?? "http://butler:7070").replace(/\/$/, "");
const BUTLER_TOKEN = process.env.BUTLER_TOKEN ?? "";

type Json = Record<string, unknown>;

async function butler(method: "GET" | "POST", path: string, body?: Json): Promise<Json> {
  try {
    const res = await fetch(BUTLER_URL + path, {
      method,
      headers: { authorization: `Bearer ${BUTLER_TOKEN}`, "content-type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
      signal: AbortSignal.timeout(20_000),
    });
    const text = await res.text();
    let data: Json;
    try {
      data = JSON.parse(text) as Json;
    } catch {
      data = { error: text };
    }
    if (!res.ok) return { ok: false, error: String(data.error ?? `HTTP ${res.status}`) };
    return { ok: true, ...data };
  } catch (err) {
    return { ok: false, error: `butler unreachable at ${BUTLER_URL}: ${String(err)}` };
  }
}

// Small local models read short plain text best, so lead with the summary.
function reply(data: Json, extraKey?: string) {
  let text: string;
  if (!data.ok) text = `Error: ${data.error}`;
  else {
    text = String(data.summary ?? "");
    if (extraKey && data[extraKey] !== undefined) {
      const extra = data[extraKey];
      text += "\n" + (Array.isArray(extra) && extra.every((x) => typeof x === "string")
        ? extra.join("\n")
        : JSON.stringify(extra, null, 1));
    }
  }
  return { content: [{ type: "text" as const, text }], details: data };
}

const jobId = { type: "string", description: "Job id such as j3 (from gpu_jobs)." };
const gpuIndex = { type: "integer", minimum: 0, description: "GPU index, 0 or 1 on a two-GPU box." };

export default {
  id: "gpu-butler",
  name: "GPU Butler",
  description: "Queue, watch, pause and resume long GPU jobs on this machine.",
  register(api: any) {
    api.registerTool({
      name: "gpu_status",
      label: "GPU status",
      description:
        "Show each GPU: free and total memory, utilisation, whether it is held for the owner, and which butler jobs run on it.",
      parameters: { type: "object", properties: {}, additionalProperties: false },
      async execute() {
        return reply(await butler("GET", "/gpus"));
      },
    });

    api.registerTool({
      name: "gpu_recipes",
      label: "Job recipes",
      description: "List the job recipes the butler is allowed to run, with their parameters and defaults.",
      parameters: { type: "object", properties: {}, additionalProperties: false },
      async execute() {
        return reply(await butler("GET", "/recipes"));
      },
    });

    api.registerTool({
      name: "gpu_job_submit",
      label: "Queue a GPU job",
      description:
        "Queue a job from a recipe. The butler starts it on the GPU with the most free memory that is not held for the owner, or keeps it queued until one frees up.",
      parameters: {
        type: "object",
        properties: {
          recipe: { type: "string", description: "Recipe name from gpu_recipes, e.g. toy-train." },
          params: {
            type: "object",
            additionalProperties: true,
            description: "Optional recipe parameters, e.g. {\"steps\": 120}. Omit to use defaults.",
          },
          gpu: { type: "integer", minimum: 0, description: "Only if the owner asks for a specific GPU." },
          note: { type: "string", description: "Optional short note about why the job runs." },
        },
        required: ["recipe"],
        additionalProperties: false,
      },
      async execute(_id: string, p: Json) {
        return reply(await butler("POST", "/jobs", p), "job");
      },
    });

    api.registerTool({
      name: "gpu_jobs",
      label: "List or inspect jobs",
      description:
        "Without job_id: list recent butler jobs with status and progress. With job_id: details for one job, including runtime and the last log lines.",
      parameters: {
        type: "object",
        properties: {
          job_id: jobId,
          status: {
            type: "string",
            enum: ["active", "queued", "running", "paused", "succeeded", "failed", "cancelled"],
            description: "Optional filter when listing. 'active' means not finished.",
          },
        },
        additionalProperties: false,
      },
      async execute(_id: string, p: Json) {
        if (p.job_id) return reply(await butler("GET", `/jobs/${encodeURIComponent(String(p.job_id))}`), "job");
        const q = p.status ? `?status=${encodeURIComponent(String(p.status))}` : "";
        return reply(await butler("GET", `/jobs${q}`));
      },
    });

    api.registerTool({
      name: "gpu_job_logs",
      label: "Job logs",
      description: "Read the last lines of a job's output log, for example to explain a failure.",
      parameters: {
        type: "object",
        properties: {
          job_id: jobId,
          lines: { type: "integer", minimum: 1, maximum: 400, description: "How many lines, default 40." },
        },
        required: ["job_id"],
        additionalProperties: false,
      },
      async execute(_id: string, p: Json) {
        const n = Number(p.lines ?? 40);
        return reply(await butler("GET", `/jobs/${encodeURIComponent(String(p.job_id))}/logs?lines=${n}`), "lines");
      },
    });

    api.registerTool({
      name: "gpu_job_control",
      label: "Pause, resume or cancel a job",
      description:
        "Pause (job saves a checkpoint and frees its GPU memory), resume (restarts from the checkpoint) or cancel one butler job. Works only on jobs the butler started.",
      parameters: {
        type: "object",
        properties: {
          job_id: jobId,
          action: { type: "string", enum: ["pause", "resume", "cancel"] },
        },
        required: ["job_id", "action"],
        additionalProperties: false,
      },
      async execute(_id: string, p: Json) {
        return reply(await butler("POST", `/jobs/${encodeURIComponent(String(p.job_id))}/${p.action}`));
      },
    });

    api.registerTool({
      name: "gpu_hold",
      label: "Hold or release a GPU for the owner",
      description:
        "Use action 'hold' when the owner says they need a GPU: the butler pauses its own jobs on that GPU and starts nothing there. Use 'release' when they are done: paused jobs resume. Never touches processes the butler did not start.",
      parameters: {
        type: "object",
        properties: {
          gpu: gpuIndex,
          action: { type: "string", enum: ["hold", "release"] },
          reason: { type: "string", description: "Short reason in the owner's words, e.g. 'ComfyUI'." },
          minutes: { type: "number", minimum: 1, description: "Optional: release automatically after this many minutes." },
        },
        required: ["gpu", "action"],
        additionalProperties: false,
      },
      async execute(_id: string, p: Json) {
        const body: Json = {};
        if (p.reason) body.reason = p.reason;
        if (p.minutes) body.minutes = p.minutes;
        return reply(await butler("POST", `/gpus/${Number(p.gpu)}/${p.action}`, body));
      },
    });
  },
};
