import http from "k6/http";
import { check } from "k6";

const baseUrl = __ENV.BASE_URL || "http://localhost:8084";
const sessionId = __ENV.SESSION_ID;

export const options = {
  scenarios: {
    restricted_management: {
      executor: "constant-arrival-rate",
      rate: 20,
      timeUnit: "1s",
      duration: "15m",
      preAllocatedVUs: 50,
      maxVUs: 50,
    },
  },
  thresholds: {
    http_req_duration: ["p(95)<500"],
    http_req_failed: ["rate<0.01"],
  },
};

export default function () {
  const response = http.get(`${baseUrl}/manage/governance/overview/`, {
    headers: { Cookie: `sessionid=${sessionId}` },
  });
  check(response, { "status 200": (value) => value.status === 200 });
}
