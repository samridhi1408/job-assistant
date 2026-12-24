export async function dispatchIfMissing(token, scheduledTime, repository, fetchRun = fetch) {
  if (!token) throw new Error("Missing GITHUB_WORKFLOW_TOKEN secret");
  if (!/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(repository)) {
    throw new Error("GITHUB_REPOSITORY must be owner/repository");
  }
  const workflow = `https://api.github.com/repos/${repository}/actions/workflows/job-assistant.yml`;

  const slot = new Date(scheduledTime);
  const offset = (slot.getUTCMinutes() - 7 + 60) % 15;
  slot.setUTCMinutes(slot.getUTCMinutes() - offset, 0, 0);
  const headers = {
    Accept: "application/vnd.github+json",
    Authorization: `Bearer ${token}`,
    "User-Agent": "job-assistant-cron",
  };
  const runs = await fetchRun(`${workflow}/runs?branch=main&per_page=1`, {
    headers, redirect: "manual",
  });
  if (!runs.ok) throw new Error(`GitHub run history returned HTTP ${runs.status}`);

  const { workflow_runs: history } = await runs.json();
  if (history.some((run) => Date.parse(run.created_at) >= slot.getTime())) {
    return "A GitHub run already exists for this slot";
  }

  const dispatch = await fetchRun(`${workflow}/dispatches`, {
    method: "POST",
    headers: { ...headers, "Content-Type": "application/json" },
    redirect: "manual",
    body: JSON.stringify({ ref: "main" }),
  });
  if (!dispatch.ok) throw new Error(`GitHub dispatch returned HTTP ${dispatch.status}`);
  return "GitHub accepted a new workflow run";
}

export default {
  async scheduled(controller, env) {
    console.log(await dispatchIfMissing(
      env.GITHUB_WORKFLOW_TOKEN, controller.scheduledTime, env.GITHUB_REPOSITORY,
    ));
  },
};
