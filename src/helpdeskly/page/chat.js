// The chat page. The server keeps the conversation: the page only shows it.
// Whatever the customer or Claude write is shown as text, never as HTML.

const NO_REPLY = "Sorry, we could not answer this message. Please send it again.";
const NO_SERVER = "We cannot reach the shop. Trying again…";
const TRY_AGAIN_MS = 3000;
// Why the shop took no message, by the status it answered with.
const NOT_TAKEN = {
  429: "You have sent many messages. Please wait a while and send it again.",
  503: "Many customers are writing now. Please send it again in a few minutes.",
};

const messages = document.querySelector("#messages");
const state = document.querySelector("#status");
const form = document.querySelector("#form");
const text = document.querySelector("#text");
const send = form.querySelector("button");
const restart = document.querySelector("#restart");
let events = null;
let nextTry = null;

function add(parent, tag, content = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = content;
  element.className = className;
  parent.append(element);
  return element;
}

function showLast() {
  state.scrollIntoView({ block: "end" });
}

async function call(method, path, body) {
  const response = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json" },
    body: body && JSON.stringify(body),
  });
  if (!response.ok) {
    const error = new Error(`${method} ${path}: ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return response;
}

// Show the conversation as the server has it, and follow the reply being written.
async function load() {
  const response = await call("GET", "/api/conversation");
  const conversation = await response.json();
  events?.close();
  messages.replaceChildren();
  for (const { question, reply } of conversation.messages) {
    add(messages, "p", question, "message question");
    if (reply !== null) {
      add(messages, "p", reply, "message reply");
    }
  }
  const last = conversation.messages.at(-1);
  send.disabled = conversation.answering;
  if (conversation.answering) {
    follow();
  } else {
    state.textContent = "";
    if (last?.reply === null) {
      add(messages, "p", NO_REPLY, "message reply failed");
    }
  }
  showLast();
}

// Show the reply while Claude writes it. At the end, the server has all of it.
function follow() {
  events = new EventSource("/api/reply");
  let reply = null;
  let drops = 0;
  const on = (name, show) =>
    events.addEventListener(name, (event) => {
      show(JSON.parse(event.data));
      showLast();
    });

  state.textContent = "Thinking…";
  on("waiting", ({ ahead }) => {
    state.textContent =
      ahead === 0
        ? "Many customers are writing now. You are next."
        : `Many customers are writing now. Before you: ${ahead}.`;
  });
  on("start", () => {
    reply?.remove();
    reply = null;
    // When the reply starts again, what it asked before waits no more.
    document.querySelectorAll(".change").forEach((change) => change.remove());
    state.textContent = "Thinking…";
  });
  on("text", (piece) => {
    reply ??= add(messages, "p", "", "message reply");
    reply.textContent += piece.text;
    state.textContent = "";
  });
  on("tool", () => {
    state.textContent = "Checking with the shop…";
  });
  on("confirm", askToConfirm);
  on("decided", ({ id }) => document.getElementById(id)?.remove());
  on("end", () => {
    events.close();
    refresh();
  });
  // When the connection drops, the browser connects again on its own, to any
  // copy of the server, and gets what it missed. If it cannot, the page starts
  // again from what the server has.
  events.addEventListener("open", () => {
    drops = 0;
  });
  events.addEventListener("error", () => {
    drops += 1;
    if (events.readyState === EventSource.CLOSED || drops > 1) {
      events.close();
      tryAgainLater();
    }
  });
}

function askToConfirm({ id, order_number, old_address, new_address }) {
  const change = add(messages, "div", "", "message change");
  change.id = id;
  add(change, "strong", `Send order ${order_number} to another address?`);
  const addresses = add(change, "dl");
  add(addresses, "dt", "From");
  add(addresses, "dd", old_address);
  add(addresses, "dt", "To");
  add(addresses, "dd", new_address);
  const yes = add(change, "button", "Yes, change it", "main");
  const no = add(change, "button", "No, keep it");
  for (const [button, confirmed] of [[yes, true], [no, false]]) {
    button.type = "button";
    button.addEventListener("click", async () => {
      yes.disabled = no.disabled = true;
      try {
        await call("POST", "/api/decisions", { id, confirmed });
      } catch {
        // The change may be waiting no more: show what the server has now.
        refresh();
      }
    });
  }
  state.textContent = "Waiting for your answer…";
}

// Show the conversation, trying again until the server answers.
async function refresh() {
  clearTimeout(nextTry);
  try {
    await load();
  } catch {
    tryAgainLater();
  }
}

function tryAgainLater() {
  send.disabled = true;
  state.textContent = NO_SERVER;
  nextTry = setTimeout(refresh, TRY_AGAIN_MS);
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  if (send.disabled || !text.value.trim()) {
    return;
  }
  send.disabled = true;
  let problem;
  try {
    await call("POST", "/api/messages", { text: text.value });
    text.value = "";
  } catch (error) {
    // What the customer wrote stays in the box, to send it again.
    problem = NOT_TAKEN[error.status];
  }
  await refresh();
  if (problem && !send.disabled) {
    state.textContent = problem;
    showLast();
  }
});

// Enter sends the message and Shift+Enter starts a new line. While someone
// writes with an input method, as in Japanese, Enter only picks a word.
text.addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    form.requestSubmit();
  }
});

restart.addEventListener("click", async () => {
  try {
    await call("DELETE", "/api/conversation");
  } catch {
    refresh();
    return;
  }
  location.reload();
});

refresh();