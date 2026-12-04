import assert from "node:assert/strict";

import { sessionCacheScopeFromPayload } from "./src/lib/auth";
import { eventQueryKeys } from "./src/lib/query-keys";

const demoScope = sessionCacheScopeFromPayload({
  sub: "demo",
  role: "demo",
  demo: true,
});
const adminScope = sessionCacheScopeFromPayload({ sub: "admin", role: "admin" });
const demo = eventQueryKeys(demoScope);
const admin = eventQueryKeys(adminScope);

assert.equal(demoScope, "demo");
assert.equal(adminScope, "user:admin");
assert.notEqual(demo.list(true, "", "")[0], admin.list(true, "", "")[0]);
assert.notEqual(demo.applications[0], admin.applications[0]);
assert.deepEqual(demo.list(true, "", "").slice(0, 2), [...demo.all]);
assert.deepEqual(demo.applications.slice(0, 2), [...demo.all]);
assert.equal(sessionCacheScopeFromPayload(null), "signed-out");
assert.equal(
  sessionCacheScopeFromPayload({ demo: true, sub: "admin", role: "admin" }),
  "demo",
);

console.log("event cache scopes stay split across demo and a real login");
