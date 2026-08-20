import http from "k6/http";
import { check } from "k6";
import { Rate } from "k6/metrics";

const baseUrl = __ENV.BASE_URL || "http://localhost:8080";
const routes = ["/", "/servicos/", "/fornecedores/", "/contratos/", "/indicadores/"];
const cacheHit = new Rate("public_cache_hit");

export const options = {
  scenarios: {
    public_portal: {
      executor: "constant-arrival-rate",
      rate: 100,
      timeUnit: "1s",
      duration: "15m",
      preAllocatedVUs: 200,
      maxVUs: 1000,
    },
  },
  thresholds: {
    http_req_duration: ["p(95)<300"],
    http_req_failed: ["rate<0.01"],
    public_cache_hit: ["rate>0.95"],
  },
};

export default function () {
  const route = routes[Math.floor(Math.random() * routes.length)];
  const response = http.get(`${baseUrl}${route}`, { tags: { route } });
  cacheHit.add(response.headers["X-Cache-Status"] === "HIT");
  check(response, { "status 200": (value) => value.status === 200 });
}
