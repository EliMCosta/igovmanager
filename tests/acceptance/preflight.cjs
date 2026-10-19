// Global setup: stop before the journeys while the stack is still starting (proxy, app or static files).
module.exports = async (config) => {
  const base = config.projects[0].use.baseURL;
  const get = (path) => fetch(new URL(path, base), { redirect: "manual" }).catch((error) => ({ status: error.cause?.code || error.message }));
  let ready;
  for (const deadline = Date.now() + 60000; Date.now() < deadline; await new Promise((done) => setTimeout(done, 2000))) {
    ready = await get("/account/ready/");
    if (ready.status === 200) break;
  }
  if (ready.status !== 200) throw new Error(`Preflight: ${base}/account/ready/ answered ${ready.status} for 60 s`);
  const login = await get("/account/login/");
  const stylesheet = login.status === 200 && (await login.text()).match(/href="(\/static\/[^"]+\.css)"/)?.[1];
  if (!stylesheet) throw new Error(`Preflight: ${base}/account/login/ answered ${login.status} without a stylesheet`);
  const asset = await get(stylesheet);
  if (asset.status !== 200) throw new Error(`Preflight: ${stylesheet} answered ${asset.status}`);
};
