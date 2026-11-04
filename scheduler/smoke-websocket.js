const [url, model] = process.argv.slice(2);
const socket = new WebSocket(url, { headers: { Authorization: "Bearer fixture-client" } });
const timeout = setTimeout(() => {
  console.error("The WebSocket fixture did not complete");
  process.exit(1);
}, 4000);
let completed = false;
let rejected = false;

function send(tier, continuation = {}) {
  socket.send(JSON.stringify({
    type: "response.create",
    model,
    input: [{ role: "user", content: "fixture" }],
    service_tier: tier,
    ...continuation,
  }));
}

socket.addEventListener("open", () => send("default"));
socket.addEventListener("error", (event) => {
  if (rejected) return;
  if (completed) {
    // The proxy may require replay on a new connection. The harness also
    // checks its recorded 409 and proves the rejected turn never went upstream.
    clearTimeout(timeout);
    return;
  }
  console.error(event.error || event.message);
  process.exit(1);
});
socket.addEventListener("message", (event) => {
  const frame = JSON.parse(event.data);
  if (frame.type === "response.completed" && !completed) {
    completed = true;
    send("ultrafast", { previous_response_id: frame.response.id });
    return;
  }
  if (frame.type === "error" && completed && frame.status === 409) {
    rejected = true;
    clearTimeout(timeout);
    socket.close();
    return;
  }
  if (frame.type === "error" || frame.type === "response.completed") {
    console.error(frame);
    process.exit(1);
  }
});
