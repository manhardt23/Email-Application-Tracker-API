import assert from "node:assert/strict";

import { emailDisplayText } from "./src/lib/email-text.ts";

const hostile = [
  "<div>Sample role update for the demo.</div>",
  '<script>alert("owned")</script>',
  '<img src="https://evil.example/pixel.png" onerror="alert(1)" />',
  '<a href="javascript:alert(2)">details</a>',
].join("");

const shown = emailDisplayText(hostile);
assert.equal(emailDisplayText(hostile), shown);
assert.equal(shown.includes("Sample role update for the demo."), true);
assert.equal(shown.includes("details"), true);
for (const forbidden of ["<script", "<img", "onerror", "javascript:", "evil.example", "alert"]) {
  assert.equal(shown.includes(forbidden), false, forbidden);
}

assert.equal(emailDisplayText("Offer < market"), "Offer < market");
assert.equal(emailDisplayText(null), "");
assert.equal(emailDisplayText("   "), "");
assert.equal(
  emailDisplayText("Stored snippet. The full letter is not kept."),
  "Stored snippet. The full letter is not kept.",
);

console.log("email display text strips markup");
