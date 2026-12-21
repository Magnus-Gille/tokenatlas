import json
import unittest
from datetime import datetime, timezone

from test_report import decode_html, expand, observation
from tokenatlas import subscriptions
from tokenatlas.report import REDACTION_REVISION, build_report, render_report


NOW = datetime(2026, 10, 12, 12, tzinfo=timezone.utc)


def quota(plan, used=20):
    return {"plan_type": plan, "windows": [{"minutes": 300, "used_percent": used,
                                               "resets_at": "2026-10-12T14:00:00+00:00"}]}


class ReportPlans(unittest.TestCase):
    def test_annotation_inherits_nearest_snapshot_over_whole_history(self):
        source = [
            observation("before", ts="2026-10-10T10:00:00+00:00", harness="codex", session="same", quota=quota("business")),
            observation("after", ts="2026-10-11T10:00:00+00:00", harness="codex", session="same", quota=quota(None)),
        ]
        self.assertEqual([r["plan"] for r in subscriptions.annotate(source)], ["business", "business"])

        selected = build_report([source[1]], {}, universe=source, redact=False, now=NOW)
        self.assertEqual(expand(selected)[0]["plan"], "business")
        self.assertEqual({r['plan_type'] for r in selected['quota_status']}, {'business'})
        self.assertEqual([(p['plan'], p['rows']) for p in selected['usage']['plans']], [('business', [0])])

    def test_shared_report_carries_no_resume_titles_or_session_ids(self):
        rows = [observation("private", ts="2026-10-11T10:00:00+00:00", harness="claude", session="SECRET-SESSION-ID")]
        shared = build_report(rows, {}, redact=True, now=NOW)
        for caps in shared['capabilities'].values():
            self.assertNotIn('resume', caps)
        text = json.dumps(shared)
        self.assertNotIn('SECRET-SESSION-ID', text)
        self.assertNotIn('"title"', text)
        self.assertIn('interrupt_logged', shared['capabilities']['claude'])

    def test_rows_and_facts_are_additive_and_filter_safe(self):
        rows = [
            observation("b", ts="2026-10-10T10:00:00+00:00", harness="codex", session="b", quota=quota("business"),
                        tokens={"fresh_input": 1000, "cache_read": 0, "cache_write": 0, "output": 100, "reasoning": 0}),
            observation("p", ts="2026-10-11T10:00:00+00:00", harness="codex", session="p", quota=quota("pro"),
                        tokens={"fresh_input": 2000, "cache_read": 0, "cache_write": 0, "output": 200, "reasoning": 0}),
        ]
        report = build_report(rows[:1], {}, universe=rows, redact=False, now=NOW)
        self.assertEqual(expand(report)[0]["plan"], "business")
        self.assertEqual({p["plan"] for p in report["insights"]["plans"]}, {"business"})
        self.assertEqual(sum(p["observations"] for p in report["insights"]["plans"]), 1)
        self.assertEqual(REDACTION_REVISION, 8)

    def test_shared_unknown_plan_is_aliased_and_public_plan_survives(self):
        rows = [
            observation("public", ts="2026-10-10T10:00:00+00:00", harness="codex", session="public", quota=quota("pro")),
            observation("private", ts="2026-10-11T10:00:00+00:00", harness="codex", session="private", quota=quota("acme-internal")),
        ]
        report = build_report(rows, {}, redact=True, now=NOW)
        payload = json.dumps(report)
        self.assertIn('"plan": "pro"', payload)
        self.assertNotIn("acme-internal", payload)
        self.assertTrue(any(p["plan"].startswith("plan ") for p in report["insights"]["plans"]))

    def test_shared_business_name_is_public_on_every_plan_surface(self):
        rows=[observation('business',ts='2026-10-12T11:30:00+00:00',harness='codex',session='business',quota=quota('business'))]
        report=build_report(rows,{},redact=True,now=NOW)
        self.assertEqual(expand(report)[0]['plan'],'business')
        self.assertEqual(report['quota_status'][0]['plan_type'],'business')
        self.assertEqual(report['quota_windows'][0]['plan'],'business')
        self.assertEqual(report['usage']['plans'][0]['plan'],'business')
        self.assertEqual(report['insights']['plans'][0]['plan'],'business')

    def test_quota_windows_carry_plan(self):
        rows = [observation("one", harness="codex", session="quota", quota=quota("pro"))]
        report = build_report(rows, {}, redact=False, now=NOW)
        self.assertEqual(report["quota_windows"][0]["plan"], "pro")
        self.assertIn("plan", decode_html(render_report(report))["columns"]["dict"])

    def test_quota_event_and_request_share_inherited_window(self):
        rows = [observation('anchor', ts='2026-10-12T10:00:00+00:00', harness='codex',
                            session='same', quota=quota('pro', 80)),
                observation('request', ts='2026-10-12T11:00:00+00:00', harness='codex',
                            session='same', quota=quota(None, 90))]
        event = observation('event', ts='2026-10-12T11:30:00+00:00', harness='codex',
                            session='same', quota=dict(quota(None, 100), status='event', reached='window_full'))
        report = build_report(rows[1:], {}, universe=rows, quota_events=[event], redact=False, now=NOW)
        self.assertEqual(len(report['quota_windows']), 1)
        self.assertEqual(report['quota_windows'][0]['plan'], 'pro')
        self.assertEqual(report['quota_windows'][0]['peak_percent'], 100)
        self.assertTrue(report['quota_windows'][0]['hit'])
        self.assertEqual({row['plan_type'] for row in report['quota_status']}, {'pro'})
        self.assertEqual(report['quota_status'][0]['used_percent'], 100)
        self.assertNotIn('plan', event)
        self.assertIsNone(event['quota']['plan_type'])


if __name__ == "__main__":
    unittest.main()
