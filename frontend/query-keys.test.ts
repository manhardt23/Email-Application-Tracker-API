import assert from "node:assert/strict";

import { sessionCacheScopeFromPayload } from "./src/lib/auth";
import { createQueryKeys } from "./src/lib/query-keys";

const demoScope = sessionCacheScopeFromPayload({
  sub: "demo",
  role: "demo",
  demo: true,
});
const adminScope = sessionCacheScopeFromPayload({ sub: "admin", role: "admin" });
const demo = createQueryKeys(demoScope);
const admin = createQueryKeys(adminScope);

assert.equal(demoScope, "demo");
assert.equal(adminScope, "user:admin");
assert.notEqual(demo.applications.detail(1)[0], admin.applications.detail(1)[0]);
assert.deepEqual(demo.applications.detail(1).slice(0, 2), [...demo.applications.all]);
assert.deepEqual(admin.applications.list("", "", 0).slice(0, 2), [...admin.applications.all]);
assert.deepEqual(demo.dashboard.overTime(30, "week").slice(0, 2), [...demo.dashboard.all]);
assert.notEqual(demo.events.list(true, "", "")[0], admin.events.list(true, "", "")[0]);
assert.deepEqual(demo.events.list(true, "", "").slice(0, 2), [...demo.events.all]);
assert.notEqual(
  [...demo.applications.all, "event-options"][0],
  [...admin.applications.all, "event-options"][0],
);
assert.equal(sessionCacheScopeFromPayload(null), "signed-out");
assert.equal(sessionCacheScopeFromPayload({ demo: true, sub: "admin", role: "admin" }), "demo");

console.log("query cache scopes stay split across demo and a real login");
