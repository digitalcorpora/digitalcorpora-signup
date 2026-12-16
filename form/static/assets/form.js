/*
Submits instructor requests to the separately deployed HTTPS form service.
HTML constraint validation runs before JSON submission and server validation.
The request ID is reused for retries of unchanged data within this page visit.
No form data is persisted in browser storage or interpolated as HTML.
The UI reports durable acceptance rather than promising email delivery.
Endpoint configuration and all SMTP secrets stay outside this script.
*/
(() => {
  const form = document.getElementById("instructor-request");
  if (!form || !form.dataset.endpoint) return;
  const status = document.getElementById("request-status");
  const button = form.querySelector("button");
  let previous, requestId;
  form.addEventListener("submit", async event => {
    event.preventDefault();
    if (!form.reportValidity()) return;
    const payload = Object.fromEntries(new FormData(form));
    payload.undergraduates = Number(payload.undergraduates);
    payload.graduates = Number(payload.graduates);
    payload.in_united_states = payload.in_united_states === "true";
    const serialized = JSON.stringify(payload);
    if (serialized !== previous) {previous = serialized; requestId = crypto.randomUUID();}
    payload.request_id = requestId;
    button.disabled = true;
    status.textContent = "Sending your request…";
    try {
      // The API exposes the same public list that it enforces on submission.
      // If this precheck is unavailable the POST still runs the authoritative check.
      let providers;
      try {
        const list = await fetch(form.dataset.endpoint, {credentials:"omit", signal:AbortSignal.timeout(5000)});
        if (list.ok && list.headers.get("content-type")?.startsWith("text/plain")) {
          providers = new Set((await list.text()).split(/\r?\n/));
        }
      } catch { /* The submission response reports any service outage. */ }
      const domain = payload.email.trim().split("@").pop().toLowerCase();
      if (providers?.has(domain)) {
        form.elements.email.focus();
        throw new Error("Please use your institutional email address.");
      }
      const response = await fetch(form.dataset.endpoint,{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify(payload),signal:AbortSignal.timeout(20000)});
      const result = await response.json();
      if (!response.ok) throw new Error(result.message || "Your request could not be accepted. Please try again.");
      status.textContent = `Your request has been received for review. Reference: ${requestId}`;
    } catch (error) { status.textContent = `${error.message} You can also contact corpora-admin@digitalcorpora.org.`; }
    finally { button.disabled = false; }
  });
})();
