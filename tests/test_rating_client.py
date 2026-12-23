from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ENDPOINT = "https://script.google.com/macros/s/test-deployment/exec"
UNIT = "jhs-math-1-positive-negative"
STORAGE_KEY = f"manabigrid-rating:{UNIT}:L01"

# This DOM model executes the production client without a browser or network.
# Deliberately dispatching disabled buttons also exercises its duplicate guards.
NODE_HARNESS = r"""
const fs = require('node:fs');
const vm = require('node:vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
class Element {
  constructor(tag) {
    this.tagName = tag;
    this.dataset = {};
    this.className = '';
    this.children = [];
    this.attributes = {};
    this.listeners = {};
    this.textContent = '';
    this.hidden = false;
    this.disabled = false;
  }
  append(...nodes) { this.children.push(...nodes); }
  setAttribute(key, value) { this.attributes[key] = value; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  click() { this.listeners.click?.(); }
  focus(options) { this.focused = true; this.focusOptions = options; }
}
const descendants = (node) => [node, ...node.children.flatMap(descendants)];
const section = new Element('section');
section.hidden = true;
section.dataset.ratingUnit = input.unit;
section.dataset.ratingLesson = input.lesson || 'L01';
section.dataset.ratingFeedbackUrl = 'https://docs.google.com/forms/d/e/test/viewform';
const countNodes = Array.from({length: input.countSlots || 1}, () => {
  const node = new Element('p');
  node.hidden = true;
  node.dataset.ratingCountUnit = input.unit;
  return node;
});
const storage = new Map();
const storageKey = `manabigrid-rating:${input.unit}:${input.lesson || 'L01'}`;
if (input.savedDay) storage.set(storageKey, input.savedDay);
let storageReads = 0;
const storageWrites = [];
const listeners = {};
const document = {
  readyState: input.loading ? 'loading' : 'complete',
  createElement: (tag) => new Element(tag),
  addEventListener: (name, fn) => { listeners[name] = fn; },
  querySelectorAll: (selector) => {
    if (selector === '[data-rating-unit][data-rating-lesson]') return input.noSection ? [] : [section];
    if (selector === '[data-rating-count-unit]') return countNodes;
    throw new Error(`Unexpected selector: ${selector}`);
  },
};
const calls = [];
const fetch = (url, options) => {
  calls.push({
    url,
    method: options.method,
    credentials: options.credentials,
    referrerPolicy: options.referrerPolicy,
    mode: options.mode || null,
    redirect: options.redirect || null,
    body: options.body ? Object.fromEntries(options.body.entries()) : null,
    optionKeys: Object.keys(options).sort(),
  });
  if (options.method === 'POST') {
    if (input.firstPostPending && calls.filter(call => call.method === 'POST').length === 1) return new Promise(() => {});
    return (input.postFailure || (input.firstPostFailure && calls.filter(call => call.method === 'POST').length === 1)
      || (input.reasonPostFailure && options.body.has('reason')))
      ? Promise.reject(new Error('offline')) : Promise.resolve({
        ok: input.postOk !== false,
        json: async () => {
          const isReason = options.body.has('reason');
          if (input.lateReply === (isReason ? 'reason' : 'rating')) {
            for (let turn = 0; turn < 30; turn += 1) await null;
          }
          if (input.postInvalidJson) throw new Error('invalid JSON');
          return (isReason ? input.reasonReply : input.ratingReply) || {ok: true};
        },
      });
  }
  if (input.getFailure) return Promise.reject(new Error('offline'));
  return Promise.resolve({
    ok: input.getOk !== false,
    json: () => input.invalidJson
      ? Promise.reject(new Error('invalid JSON'))
      : Promise.resolve(input.payload === undefined ? {unit: input.unit, got: null} : input.payload),
  });
};
class FixedDate extends Date {
  constructor() { super('2026-10-23T12:00:00'); }
}
const context = {
  document,
  window: {localStorage: {
    getItem: (key) => {
      storageReads += 1;
      if (input.storageFailure) throw new Error('storage unavailable');
      return storage.get(key) ?? null;
    },
    removeItem: (key) => {
      if (input.storageFailure) throw new Error('storage unavailable');
      storage.delete(key);
    },
    setItem: (key, value) => {
      if (input.storageFailure) throw new Error('storage unavailable');
      storageWrites.push({key, value});
      storage.set(key, value);
    },
  }},
  fetch,
  URLSearchParams,
  Date: FixedDate,
};
const source = fs.readFileSync('static/rating.js', 'utf8')
  .replace('"__RATING_ENDPOINT__"', JSON.stringify(input.endpoint));
vm.runInNewContext(source, context);
if (input.loading && input.domLoad !== false) listeners.DOMContentLoaded?.();
const byClass = (name) => descendants(section).filter((node) => node.className === name);
for (const action of input.actions || []) {
  const nodes = byClass(action.type === 'rating' ? 'rating-option' : 'rating-reason');
  const key = action.type === 'rating' ? 'ratingValue' : 'ratingReason';
  const node = nodes.find((item) => item.dataset[key] === action.value);
  if (!node) throw new Error(`Missing control: ${JSON.stringify(action)}`);
  node.click();
}
const postCountBeforeMicrotasks = calls.filter((call) => call.method === 'POST').length;
setImmediate(() => {
  const feedback = byClass('rating-feedback')[0];
  const status = byClass('rating-status')[0];
  process.stdout.write(JSON.stringify({
    titleId: byClass('rating-title')[0]?.id,
    labels: descendants(section).map(node => node.attributes['aria-label']).filter(Boolean),
    hidden: section.hidden,
    optionsHidden: byClass('rating-options')[0]?.hidden ?? null,
    ratings: byClass('rating-option').map((node) => ({
      value: node.dataset.ratingValue,
      text: node.textContent,
      disabled: node.disabled,
      pressed: node.attributes['aria-pressed'] || null,
    })),
    reasonsHidden: byClass('rating-reasons')[0]?.hidden ?? null,
    reasons: byClass('rating-reason').map((node) => ({
      value: node.dataset.ratingReason,
      text: node.textContent,
      disabled: node.disabled,
      pressed: node.attributes['aria-pressed'] || null,
    })),
    status: byClass('rating-status')[0]?.textContent || '',
    statusFocused: status?.focused || false,
    statusLive: status?.attributes['aria-live'] || null,
    statusTabIndex: status?.tabIndex ?? null,
    statusFocusOptions: status?.focusOptions || null,
    actionOrder: byClass('rating-actions')[0]?.children.map((node) => node.className) || [],
    feedback: feedback ? {
      text: feedback.textContent, href: feedback.href,
      rel: feedback.rel, referrerPolicy: feedback.referrerPolicy,
    } : null,
    counts: countNodes.map((node) => ({hidden: node.hidden, text: node.textContent})),
    calls,
    postCountBeforeMicrotasks,
    storage: Object.fromEntries(storage),
    storageReads,
    storageWrites,
  }));
});
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is needed to execute the rating client")
class RatingClientTests(unittest.TestCase):
    def run_client(self, **options: object) -> dict:
        data = {"unit": UNIT, "endpoint": ENDPOINT, **options}
        result = subprocess.run(
            [shutil.which("node"), "-e", NODE_HARNESS],
            cwd=ROOT,
            input=json.dumps(data),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertEqual(result.stderr, "")
        return json.loads(result.stdout)

    @staticmethod
    def posts(result: dict) -> list[dict]:
        return [call for call in result["calls"] if call["method"] == "POST"]

    def test_unconfigured_or_unapproved_endpoint_has_no_effect(self) -> None:
        for endpoint in ("", "__RATING_ENDPOINT__", "https://example.com/exec"):
            with self.subTest(endpoint=endpoint):
                result = self.run_client(endpoint=endpoint)
                self.assertTrue(result["hidden"])
                self.assertEqual(result["ratings"], [])
                self.assertEqual(result["calls"], [])
                self.assertEqual(result["storageReads"], 0)

    def test_initial_controls_and_forms_link_do_not_submit_a_rating(self) -> None:
        result = self.run_client()
        self.assertFalse(result["hidden"])
        self.assertEqual(
            [button["text"] for button in result["ratings"]],
            ["わかった", "すこしむずかしい", "わからなかった"],
        )
        self.assertTrue(result["reasonsHidden"])
        self.assertFalse(result["optionsHidden"])
        self.assertEqual(self.posts(result), [])
        self.assertEqual(result["feedback"]["text"], "ひとこと書く（新しいタブ）")
        self.assertEqual(result["feedback"]["rel"], "noopener noreferrer")
        self.assertEqual(result["feedback"]["referrerPolicy"], "no-referrer")
        self.assertFalse(result["statusFocused"])

    def test_question_has_one_heading_and_no_duplicate_group_label(self) -> None:
        result = self.run_client()
        self.assertEqual(result["titleId"], "lesson-rating-title")
        self.assertNotIn("このレッスンはどうでしたか", result["labels"])

    def test_one_click_submits_once_and_stores_only_the_date(self) -> None:
        result = self.run_client(actions=[
            {"type": "rating", "value": "got"},
            {"type": "rating", "value": "hard"},
        ])
        posts = self.posts(result)
        self.assertEqual(len(posts), 1)
        self.assertEqual(posts[0]["url"], ENDPOINT)
        self.assertEqual(posts[0]["body"], {"unit": UNIT, "lesson": "L01", "rating": "got"})
        self.assertEqual(posts[0]["mode"], "cors")
        self.assertEqual(posts[0]["credentials"], "omit")
        self.assertEqual(posts[0]["referrerPolicy"], "no-referrer")
        self.assertEqual(posts[0]["redirect"], "follow")
        self.assertEqual(posts[0]["optionKeys"], ["body", "credentials", "method", "mode", "redirect", "referrerPolicy"])
        self.assertEqual(result["storage"], {STORAGE_KEY: "2026-10-23"})
        self.assertEqual(result["storageWrites"], [{"key": STORAGE_KEY, "value": "2026-10-23"}])
        self.assertEqual(result["status"], "「わかった」を送りました。ありがとう。")
        self.assertTrue(result["optionsHidden"])
        self.assertTrue(result["statusFocused"])
        self.assertEqual(result["statusLive"], "polite")
        self.assertEqual(result["statusTabIndex"], -1)
        self.assertEqual(result["statusFocusOptions"], {"preventScroll": True})
        self.assertEqual(result["actionOrder"], ["rating-options", "rating-status", "rating-feedback"])
        self.assertTrue(all(button["disabled"] for button in result["ratings"]))
        self.assertTrue(result["reasonsHidden"])

    def test_all_posts_use_the_fixed_privacy_options(self) -> None:
        result = self.run_client(actions=[
            {"type": "rating", "value": "lost"},
            {"type": "reason", "value": "examples"},
        ])
        self.assertEqual(len(self.posts(result)), 2)
        for post in self.posts(result):
            self.assertEqual(post["redirect"], "follow")
            self.assertEqual(post["mode"], "cors")
            self.assertEqual(post["credentials"], "omit")
            self.assertEqual(post["referrerPolicy"], "no-referrer")
        self.assertEqual(result["status"], "「例が足りない」を送りました。ありがとう。")

    def test_failed_initial_post_keeps_date_and_does_not_retry(self) -> None:
        result = self.run_client(postFailure=True, actions=[
            {"type": "rating", "value": "got"},
            {"type": "rating", "value": "got"},
        ])
        self.assertEqual(len(self.posts(result)), 1)
        self.assertEqual(result["storage"], {STORAGE_KEY: "2026-10-23"})
        self.assertEqual(result["status"], "「わかった」を送れませんでした。届いているかもしれないので、送り直しません。")

    def test_hard_and_lost_offer_one_optional_reason_after_the_initial_post(self) -> None:
        for rating in ("hard", "lost"):
            with self.subTest(rating=rating):
                result = self.run_client(actions=[
                    {"type": "rating", "value": rating},
                    {"type": "reason", "value": "wording"},
                    {"type": "reason", "value": "error"},
                ])
                self.assertFalse(result["reasonsHidden"])
                self.assertEqual([button["text"] for button in result["reasons"]], [
                    "例が足りない", "ことばが難しい", "話が飛ぶ", "まちがいがありそう",
                ])
                self.assertEqual(result["postCountBeforeMicrotasks"], 2)
                posts = self.posts(result)
                self.assertEqual(len(posts), 2)
                self.assertEqual(posts[0]["body"], {"unit": UNIT, "lesson": "L01", "rating": rating})
                self.assertEqual(posts[1]["body"], {
                    "unit": UNIT, "lesson": "L01", "rating": rating, "reason": "wording",
                })
                self.assertTrue(all(button["disabled"] for button in result["reasons"]))
                self.assertEqual(len(result["storageWrites"]), 1)
                self.assertTrue(result["statusFocused"])

    def test_reason_does_not_wait_for_a_stalled_initial_post(self) -> None:
        result = self.run_client(firstPostPending=True, actions=[
            {"type": "rating", "value": "hard"},
            {"type": "reason", "value": "jump"},
        ])
        self.assertEqual(len(self.posts(result)), 2)
        self.assertEqual(result["status"], "「話が飛ぶ」を送りました。ありがとう。")

    def test_same_day_is_disabled_and_previous_day_can_answer(self) -> None:
        today = self.run_client(savedDay="2026-10-23", actions=[{"type": "rating", "value": "got"}])
        self.assertEqual(self.posts(today), [])
        self.assertEqual(today["status"], "今日はもう押しています。また明日ね。")
        self.assertTrue(today["optionsHidden"])
        self.assertFalse(today["statusFocused"])
        self.assertTrue(all(button["disabled"] for button in today["ratings"]))
        yesterday = self.run_client(savedDay="2026-10-22", actions=[{"type": "rating", "value": "got"}])
        self.assertEqual(len(self.posts(yesterday)), 1)

    def test_failed_post_reports_failure_without_automatic_retry(self) -> None:
        result = self.run_client(storageFailure=True, postFailure=True, getFailure=True, actions=[
            {"type": "rating", "value": "lost"},
            {"type": "reason", "value": "examples"},
            {"type": "rating", "value": "got"},
        ])
        self.assertEqual(len(self.posts(result)), 2)
        self.assertIn("送れませんでした", result["status"])
        self.assertNotIn("ありがとう", result["status"])
        self.assertEqual(result["storage"], {})
        self.assertTrue(result["counts"][0]["hidden"])

    def test_explicit_reason_is_sent_once_after_initial_unknown_result(self) -> None:
        result = self.run_client(firstPostFailure=True, actions=[
            {"type": "rating", "value": "hard"},
            {"type": "reason", "value": "wording"},
            {"type": "reason", "value": "error"},
        ])
        self.assertEqual(len(self.posts(result)), 2)
        self.assertEqual(self.posts(result)[1]["body"]["reason"], "wording")
        self.assertFalse(result["reasonsHidden"])
        self.assertEqual(result["status"], "「ことばが難しい」を送りました。ありがとう。")
        self.assertEqual(len(result["storageWrites"]), 1)

    def test_reason_failure_is_reported_without_retry(self) -> None:
        result = self.run_client(reasonPostFailure=True, actions=[
            {"type": "rating", "value": "hard"},
            {"type": "reason", "value": "wording"},
        ])
        self.assertEqual(len(self.posts(result)), 2)
        self.assertEqual(result["status"], "「すこしむずかしい」は送りました。理由は届いたか確かめられませんでした。")
        self.assertEqual(len(result["storageWrites"]), 1)

    def test_definite_refusal_is_reported_and_leaves_today_open(self) -> None:
        for error in ("busy", "rate_limited", "invalid_request"):
            with self.subTest(error=error):
                result = self.run_client(ratingReply={"ok": False, "error": error}, actions=[
                    {"type": "rating", "value": "got"},
                ])
                self.assertIn("「わかった」は今は受け付けられませんでした", result["status"])
                self.assertNotIn("ありがとう", result["status"])
                self.assertEqual(result["storage"], {})
                self.assertEqual(len(self.posts(result)), 1)

    def test_unknown_outcomes_never_claim_a_save_and_close_today(self) -> None:
        for options in (
            {"ratingReply": {"ok": False, "error": "service_unavailable"}}, {"ratingReply": {"ok": "true"}},
            {"ratingReply": {"unexpected": 1}}, {"postOk": False}, {"postInvalidJson": True},
        ):
            with self.subTest(options=options):
                result = self.run_client(actions=[{"type": "rating", "value": "got"}], **options)
                self.assertIn("届いているかもしれない", result["status"])
                self.assertEqual(result["storage"], {STORAGE_KEY: "2026-10-23"})

    def test_rating_and_reason_outcomes_are_combined(self) -> None:
        busy = {"ok": False, "error": "busy"}
        actions = [{"type": "rating", "value": "hard"}, {"type": "reason", "value": "jump"}]
        saved_reason = self.run_client(ratingReply=busy, actions=actions)
        self.assertEqual(saved_reason["status"], "「話が飛ぶ」を送りました。ありがとう。")
        self.assertEqual(saved_reason["storage"], {STORAGE_KEY: "2026-10-23"})
        saved_rating = self.run_client(reasonReply=busy, actions=actions)
        self.assertEqual(saved_rating["status"], "「すこしむずかしい」は送りました。理由は今は受け付けられませんでした。")
        self.assertEqual(saved_rating["storage"], {STORAGE_KEY: "2026-10-23"})
        neither = self.run_client(ratingReply=busy, reasonReply=busy, actions=actions)
        self.assertIn("「すこしむずかしい」は今は受け付けられませんでした", neither["status"])
        self.assertEqual(neither["storage"], {})

    def test_all_nine_outcomes_agree_in_both_reply_orders(self) -> None:
        replies = {"saved": {"ok": True}, "refused": {"ok": False, "error": "busy"},
                   "unknown": {"ok": False, "error": "service_unavailable"}}
        expected = {
            ("saved", "refused"): "理由は今は受け付けられませんでした", ("saved", "unknown"): "理由は届いたか確かめられませんでした",
            ("refused", "refused"): "もう一度押せます", ("refused", "unknown"): "届いているかもしれない",
            ("unknown", "refused"): "届いているかもしれない", ("unknown", "unknown"): "届いているかもしれない",
        }
        for rating in replies:
            for reason in replies:
                for late in ("rating", "reason"):
                    with self.subTest(rating=rating, reason=reason, late=late):
                        result = self.run_client(
                            ratingReply=replies[rating], reasonReply=replies[reason], lateReply=late,
                            actions=[{"type": "rating", "value": "hard"}, {"type": "reason", "value": "jump"}],
                        )
                        self.assertIn(expected.get((rating, reason), "「話が飛ぶ」を送りました"), result["status"])
                        closed = {} if rating == reason == "refused" else {STORAGE_KEY: "2026-10-23"}
                        self.assertEqual(result["storage"], closed)

    def test_day_is_closed_while_the_reply_is_pending(self) -> None:
        result = self.run_client(firstPostPending=True, actions=[{"type": "rating", "value": "got"}])
        self.assertEqual(result["status"], "「わかった」を送信中…")
        self.assertEqual(result["storage"], {STORAGE_KEY: "2026-10-23"})

    def test_counts_show_only_valid_unit_totals_above_ten(self) -> None:
        hidden_payloads = [
            {"unit": UNIT, "got": value} for value in (None, 0, 10, -1, "11", True, 11.5)
        ] + [{"unit": "different-unit", "got": 11}, {"got": 11}, None]
        for payload in hidden_payloads:
            with self.subTest(payload=payload):
                result = self.run_client(payload=payload)
                self.assertTrue(result["counts"][0]["hidden"])
                self.assertEqual(result["counts"][0]["text"], "")
        result = self.run_client(payload={"unit": UNIT, "got": 11}, countSlots=2, noSection=True)
        self.assertEqual(result["counts"], [
            {"hidden": False, "text": "この単元の「わかった」11回"},
            {"hidden": False, "text": "この単元の「わかった」11回"},
        ])
        self.assertEqual(len(result["calls"]), 1)
        self.assertEqual(result["calls"][0]["url"], f"{ENDPOINT}?unit={UNIT}")
        self.assertEqual(result["calls"][0]["method"], "GET")
        self.assertIsNone(result["calls"][0]["redirect"])  # Fetch defaults to following GET redirects.
        self.assertEqual(result["calls"][0]["credentials"], "omit")
        self.assertEqual(result["calls"][0]["referrerPolicy"], "no-referrer")
        self.assertEqual(result["storageReads"], 0)

    def test_failed_or_invalid_get_does_not_reveal_counts(self) -> None:
        for options in ({"getFailure": True}, {"getOk": False}, {"invalidJson": True}):
            with self.subTest(options=options):
                result = self.run_client(**options)
                self.assertTrue(result["counts"][0]["hidden"])

    def test_initialization_waits_for_the_document(self) -> None:
        waiting = self.run_client(loading=True, domLoad=False)
        self.assertTrue(waiting["hidden"])
        self.assertEqual(waiting["calls"], [])
        loaded = self.run_client(loading=True)
        self.assertFalse(loaded["hidden"])

    def test_invalid_unit_or_lesson_is_not_activated(self) -> None:
        for options in (
            {"unit": "a"}, {"unit": "has_under_score"}, {"unit": "a" * 81},
            {"unit": "Uppercase"}, {"lesson": "L1"}, {"lesson": "L123"},
        ):
            with self.subTest(options=options):
                result = self.run_client(**options)
                self.assertTrue(result["hidden"])
                self.assertEqual(result["ratings"], [])
                self.assertEqual(result["storageReads"], 0)


if __name__ == "__main__":
    unittest.main()
