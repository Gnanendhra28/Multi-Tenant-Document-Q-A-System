// Load test script for k6 covering auth, sync upload, async job enqueue, worker polling, search, and ask.
// Usage:
//   BASE_URL=http://127.0.0.1:8000 QA_TENANT="Northstar Analytics" QA_USERNAME="user" QA_PASSWORD="pass" k6 run scripts/load_test_k6.js
import http from "k6/http";
import { check, sleep } from "k6";

export const options = {
  scenarios: {
    search_and_ask: {
      executor: "ramping-vus",
      startVUs: 1,
      stages: [
        { duration: "15s", target: 5 },
        { duration: "30s", target: 10 },
        { duration: "10s", target: 0 },
      ],
    },
  },
  thresholds: {
    http_req_failed: ["rate<0.05"],
    http_req_duration: ["p(95)<2000"],
  },
};

const BASE_URL = __ENV.BASE_URL || "http://127.0.0.1:8000";

export function setup() {
  const loginRes = http.post(
    `${BASE_URL}/v1/login`,
    JSON.stringify({
      tenant: __ENV.QA_TENANT || "Northstar Analytics",
      username: __ENV.QA_USERNAME || "admin",
      password: __ENV.QA_PASSWORD || "",
    }),
    { headers: { "Content-Type": "application/json" } },
  );
  check(loginRes, { "auth 200": (r) => r.status === 200 });
  return { token: loginRes.json("access_token") };
}

export default function (data) {
  const headers = {
    Authorization: `Bearer ${data.token}`,
    "Content-Type": "application/json",
  };

  // Synchronous upload once per VU iteration 0
  if (__ITER === 0) {
    const syncRes = http.post(
      `${BASE_URL}/v1/uploads`,
      `Load test sync record VU-${__VU}: failover SLA is 15 minutes.`,
      {
        headers: {
          Authorization: `Bearer ${data.token}`,
          "Content-Type": "text/plain",
          "X-Filename": `load_sync_${__VU}.txt`,
        },
      },
    );
    check(syncRes, { "sync upload ok/dup": (r) => [200, 201, 409].includes(r.status) });

    // Async job queue upload + worker completion check
    const jobRes = http.post(
      `${BASE_URL}/v1/jobs`,
      `Load test async record VU-${__VU}-${Date.now()}: retention is 30 days.`,
      {
        headers: {
          Authorization: `Bearer ${data.token}`,
          "Content-Type": "text/plain",
          "X-Filename": `load_async_${__VU}.txt`,
        },
      },
    );
    check(jobRes, { "async job accepted": (r) => r.status === 202 });
    if (jobRes.status === 202) {
      const jid = jobRes.json("id");
      const pollRes = http.get(`${BASE_URL}/v1/jobs/${jid}`, { headers: { Authorization: `Bearer ${data.token}` } });
      check(pollRes, { "job poll 200": (r) => r.status === 200 });
    }
  }

  // Concurrent Search
  const searchRes = http.post(
    `${BASE_URL}/v1/search`,
    JSON.stringify({ query: "failover SLA retention policy", k: 5 }),
    { headers },
  );
  check(searchRes, { "search 200": (r) => r.status === 200 });

  // Concurrent Ask
  const askRes = http.post(
    `${BASE_URL}/v1/ask`,
    JSON.stringify({ question: "What is the failover SLA?" }),
    { headers },
  );
  check(askRes, { "ask 200": (r) => r.status === 200 });

  sleep(0.5);
}
