#!/usr/bin/env python3
"""Observability with several tasks: one detailed view, a task selector by number.

Rendered in jsdom against canned payloads (see test_companion_ui.py for the
harness and how to point HARMONY_JSDOM_PATH at jsdom). Checks the selectable
tasks (confirmed running ∪ In Progress cards, lowest number first, no Auto), a
choice surviving refreshes and failed reads, the lowest-numbered fallback when
the chosen task leaves, the distinct running-task count, truthful execution
states, tour isolation and that selecting never sends a write. Zero/one/several
transitions and reloads are covered in test_companion_ui.py.
"""

from __future__ import annotations

import unittest

import test_companion_ui as ui  # module import, so its test class is not collected again here
from test_board_observability import BoardFixture
from test_companion_ui import JSDOM, T, card, done, group, live, payloads, view


def fleet(*, seven_newer=False, eleven_stage="In Progress", with_eleven=True) -> dict:
    """Task 8 has two confirmed runs (one task), 7 one confirmed run, 9 only an unconfirmed
    live pid, 11 is an In Progress card with no run records, 5 is Done with a completed run."""
    seven = view("7", title="Seven", live_runs=[
        live("7-impl", "claude", "writer", T(50 if seven_newer else 30, 0), active=True, elapsed=60000)],
        groups=[group("claude", "claude-opus-5-5", "writer", (10, 20, 30, 40), total=100)])
    eight = view("8", title="Eight", live_runs=[
        live("8-plan", "codex", "planner", T(40, 0), active=True),
        live("8-review", "codex", "reviewer", T(41, 0), active=True)])
    nine = view("9", title="Nine", live_runs=[live("9-review", "codex", "reviewer", T(45, 0))])
    five = view("5", title="Five", runs=[done("5-impl", "claude", "writer", T(10, 0))])
    cards = [card(7, "In Progress", title="Seven"), card(9, "In Progress", title="Nine"),
             card(5, "Done", "DONE", title="Five")]
    if with_eleven:
        cards.append(card(11, "In Progress" if eleven_stage == "In Progress" else eleven_stage,
                          "IMPLEMENTING" if eleven_stage == "In Progress" else "DONE", title="Eleven"))
    return payloads([seven, eight, nine, five], cards)


@unittest.skipUnless(JSDOM, "node with jsdom not available (set HARMONY_JSDOM_PATH)")
class MultiTaskObservability(BoardFixture):
    page = ui.CompanionPage.page

    def test_candidates_union_running_and_in_progress_by_number_with_distinct_task_count(self):
        shots = self.page("", fleet(), [{"snapshot": "s"}, {"select": "#task-select", "value": "8"},
                                        {"snapshot": "eight"}])
        shot = shots["s"]
        picker = shot["picker"]
        self.assertEqual(picker["label"], "Task shown")
        # Confirmed running ∪ In Progress cards (with or without records), task numbers only, lowest first.
        self.assertEqual(picker["options"], [["7", "#7"], ["8", "#8"], ["9", "#9"], ["11", "#11"]])
        self.assertTrue(picker["dropdown"])
        self.assertEqual((picker["value"], picker["name"]), ("7", "Seven"))
        # Three confirmed runs over two tasks: the count is of tasks, not runs.
        self.assertEqual((picker["count"], picker["countState"]), ("2 tasks with confirmed running activity", "running"))
        self.assertEqual(shot["current"], "Task #7 · Seven")
        self.assertEqual(shot["execStatus"], {"state": "running", "text": "Agent running · confirmed by its recorder"})
        self.assertEqual(shot["quotaScope"], "Weekly allowance · account-wide, across all tasks")
        eight = shots["eight"]
        self.assertEqual((eight["current"], eight["picker"]["name"]), ("Task #8 · Eight", "Eight"))
        self.assertEqual(eight["execStatus"], {"state": "running", "text": "Agent running · confirmed by its recorder"})
        self.assertEqual(eight["overviewInspectHref"], "#inspect/8")
        self.assertEqual(eight["order"], ["quota", "current", "active-runs"])  # none of #7's usage rows

    def test_in_progress_alone_never_reads_as_running(self):
        # No confirmed run anywhere: In Progress cards are selectable, truthfully labelled.
        responses = payloads([view("9", title="Nine", live_runs=[live("9-review", "codex", "reviewer", T(45, 0))]),
                              view("5", runs=[done("5-impl", "claude", "writer", T(10, 0))])],
                             [card(9, "In Progress", title="Nine"), card(11, "In Progress", title="Eleven")])
        shots = self.page("", responses, [{"snapshot": "auto"}, {"select": "#task-select", "value": "11"},
                                          {"snapshot": "eleven"}, {"select": "#task-select", "value": "9"},
                                          {"snapshot": "nine"}])
        auto = shots["auto"]
        self.assertEqual(auto["picker"]["count"], "2 tasks in progress")
        self.assertEqual(auto["picker"]["countState"], "progress")
        self.assertEqual([v for v, _ in auto["picker"]["options"]], ["9", "11"])
        # The lowest-numbered task is shown first, and an In Progress card is never called running.
        self.assertEqual(auto["current"], "Task #9 · Nine")
        self.assertEqual(auto["execStatus"]["state"], "unconfirmed")
        self.assertEqual(auto["active"], [])
        self.assertEqual(shots["eleven"]["current"], "Task #11 · Eleven")
        self.assertEqual(shots["eleven"]["execStatus"], {"state": "unknown",
                         "text": "Live activity data unavailable"})
        self.assertEqual(shots["eleven"]["active"], [])
        self.assertEqual(shots["nine"]["execStatus"]["state"], "unconfirmed")
        self.assertEqual(shots["nine"]["execStatus"]["text"],
                         "Cannot confirm an agent is running · 1 run without recorder confirmation")
        # The header reports controller state; model telemetry never substitutes for it.
        self.assertEqual(shots["nine"]["runState"], {"state": "unknown", "text": "Status unknown"})

    def test_choice_survives_refresh_and_failures_then_falls_back_to_the_lowest_number(self):
        steps = [
            {"select": "#task-select", "value": "11"}, {"snapshot": "chosen"},
            # New confirmed activity elsewhere does not take the view away.
            {"respond": "/api/observability", "with": fleet(seven_newer=True)["/api/observability"]},
            {"eval": "__tick(3000)"}, {"wait": 40}, {"snapshot": "refreshed"},
            # Temporary failures: run records only, then everything. Neither removes the chosen task.
            {"respond": "/api/observability", "with": {"status": 500, "body": {"error": "boom"}}},
            {"eval": "__tick(3000)"}, {"wait": 40}, {"snapshot": "obs_down"},
            {"respond": "/api/board", "with": {"fail": True}},
            {"respond": "/api/observability", "with": {"fail": True}},
            {"click": "#updates-retry"}, {"wait": 40},
            {"eval": "if (document.getElementById('updates-status').hidden) throw Error('failure notice missing')"},
            {"snapshot": "all_down"},
            # Recovered: an explicitly chosen historical task stays selected after completion.
            {"respond": "/api/board", "with": fleet(eleven_stage="Done")["/api/board"]},
            {"respond": "/api/observability", "with": fleet(seven_newer=True)["/api/observability"]},
            {"click": "#updates-retry"}, {"wait": 40}, {"snapshot": "completed"},
        ]
        shots = self.page("", fleet(), steps, fake_timers=True)

        chosen = shots["chosen"]
        self.assertEqual((chosen["picker"]["value"], chosen["current"]), ("11", "Task #11 · Eleven"))
        self.assertTrue(chosen["picker"]["focused"])
        self.assertEqual(chosen["overviewInspectHref"], "#inspect/11")

        refreshed = shots["refreshed"]
        self.assertEqual((refreshed["picker"]["value"], refreshed["current"]), ("11", "Task #11 · Eleven"))
        self.assertTrue(refreshed["picker"]["focused"])  # options unchanged; focus kept

        obs_down = shots["obs_down"]
        self.assertEqual((obs_down["picker"]["value"], obs_down["current"]), ("11", "Task #11 · Eleven"))
        self.assertEqual(obs_down["execStatus"], {"state": "unknown",
                         "text": "Execution status unknown · run records could not be read"})
        self.assertEqual(obs_down["picker"]["countState"], "unknown")
        self.assertEqual(obs_down["runState"], {"state": "unknown", "text": "Status unknown"})
        self.assertIn("Run records could not be loaded: boom", obs_down["overview"])

        all_down = shots["all_down"]
        self.assertEqual((all_down["picker"]["value"], all_down["current"]), ("11", "Task #11 · Eleven"))
        self.assertEqual(all_down["execStatus"]["state"], "unknown")
        self.assertEqual((all_down["active"], all_down["usage"]), ([], []))  # nothing earlier shown as current
        self.assertIn("Board and run records could not be read", all_down["overview"])
        self.assertEqual(all_down["obsMeta"], "")  # the shared Updates paused notice reports failures
        self.assertEqual([value for value, _ in all_down["picker"]["options"]], ["7", "8", "9", "11"])

        completed = shots["completed"]
        self.assertEqual((completed["picker"]["value"], completed["current"]), ("11", "Task #11 · Eleven"))
        self.assertEqual([value for value, _ in completed["picker"]["options"]], ["7", "8", "9", "11"])
        self.assertIsNone(completed["usageHeading"])
        self.assertEqual(completed["picker"]["count"], "2 tasks with confirmed running activity")

        # Selecting and refreshing only read: no write, launch or move request at any point.
        for name, shot in shots.items():
            self.assertEqual(shot["requests"], [], name)

    def test_failed_reads_never_restore_earlier_running_claims(self):
        steps = [
            {"snapshot": "live"},
            {"respond": "/api/board", "with": {"fail": True}},
            {"respond": "/api/observability", "with": {"fail": True}},
            {"eval": "__tick(3000)"}, {"wait": 40}, {"snapshot": "down_auto"},
            {"select": "#task-select", "value": "8"}, {"snapshot": "down_chosen"},
            # Only a successful new read brings confirmed activity back.
            {"respond": "/api/board", "with": fleet()["/api/board"]},
            {"respond": "/api/observability", "with": fleet()["/api/observability"]},
            {"click": "#updates-retry"}, {"wait": 40}, {"snapshot": "recovered"},
        ]
        shots = self.page("", fleet(), steps, fake_timers=True)
        live_shot = shots["live"]
        self.assertEqual(live_shot["picker"]["count"], "2 tasks with confirmed running activity")
        self.assertNotEqual(live_shot["active"], [])

        for name in ("down_auto", "down_chosen"):
            shot = shots[name]
            self.assertEqual(shot["picker"]["countState"], "unknown", name)
            self.assertEqual(shot["picker"]["count"], "Running tasks unknown · run records could not be read", name)
            self.assertEqual((shot["active"], shot["usage"]), ([], []), name)
            self.assertEqual(shot["execStatus"]["state"], "unknown", name)
            self.assertNotIn("Agent running", shot["overview"], name)
            self.assertNotIn("no runs are recorded", shot["overview"], name)
            self.assertIn("The companion data could not be loaded.", shot["overview"], name)
            self.assertIn("Board and run records could not be read", shot["overview"], name)
        # Last-known tasks stay choosable by number only; the chosen one stays chosen.
        self.assertEqual(shots["down_auto"]["picker"]["options"], [["7", "#7"], ["8", "#8"], ["9", "#9"], ["11", "#11"]])
        self.assertEqual((shots["down_auto"]["picker"]["value"], shots["down_auto"]["current"]), ("7", "Task #7 · Seven"))
        chosen = shots["down_chosen"]
        self.assertEqual((chosen["picker"]["value"], chosen["current"]), ("8", "Task #8 · Eight"))

        recovered = shots["recovered"]
        self.assertEqual((recovered["picker"]["value"], recovered["current"]), ("8", "Task #8 · Eight"))
        self.assertEqual(recovered["picker"]["count"], "2 tasks with confirmed running activity")
        self.assertEqual(recovered["execStatus"]["state"], "running")
        for name, shot in shots.items():
            self.assertEqual(shot["requests"], [], name)

    def test_selecting_sends_no_request_and_the_default_is_deterministic(self):
        shots = self.page("", fleet(), [{"snapshot": "before"}, {"select": "#task-select", "value": "9"},
                                        {"snapshot": "nine"}, {"select": "#task-select", "value": "7"},
                                        {"snapshot": "seven"}], fake_timers=True)
        before, nine, seven = shots["before"], shots["nine"], shots["seven"]
        # Selection reads the selected execution log; it never writes or launches.
        expected = {**before["fetches"], "/api/execution-log/9": 1}
        self.assertEqual(nine["fetches"], expected)
        self.assertEqual(seven["fetches"], {**expected, "/api/execution-log/7": before["fetches"]["/api/execution-log/7"] + 1})
        self.assertEqual(nine["requests"], [])
        self.assertEqual(seven["requests"], [])
        self.assertEqual(nine["current"], "Task #9 · Nine")
        self.assertEqual(seven["current"], before["current"])

        # Two confirmed tasks started together: the lowest number, regardless of payload order.
        tie = payloads([view("3", live_runs=[live("3-impl", "claude", "writer", T(30, 0), active=True)]),
                        view("4", live_runs=[live("4-impl", "claude", "writer", T(30, 0), active=True)])], [])
        for order in (tie, dict(tie, **{"/api/observability": {"body": dict(
                tie["/api/observability"]["body"], tasks=tie["/api/observability"]["body"]["tasks"][::-1])}})):
            shot = self.page("", order, [{"snapshot": "s"}])["s"]
            self.assertEqual(shot["current"], "Task #3")
            self.assertEqual(shot["picker"]["options"], [["3", "#3"], ["4", "#4"]])

    def test_inspect_from_chosen_task_and_back_keeps_the_choice(self):
        responses = fleet()
        responses["/api/inspect/11"] = {"body": {"report": {"task_id": "11", "runs": []}}}
        shots = self.page("", responses, [
            {"select": "#task-select", "value": "11"}, {"click": "#overview a[data-inspect]"},
            {"snapshot": "inspect"}, {"key": "Escape"}, {"snapshot": "back"}])
        self.assertEqual(shots["inspect"]["hash"], "#inspect/11")
        self.assertTrue(shots["inspect"]["visible"]["inspect"])
        back = shots["back"]
        self.assertEqual(back["hash"], "#observability")
        self.assertEqual((back["picker"]["value"], back["current"]), ("11", "Task #11 · Eleven"))

    def test_tour_preview_does_not_change_the_manual_choice(self):
        runs = [done("5-plan", "codex", "planner", T(1, 0)), done("5-write", "claude", "writer", T(2, 0))]
        responses = payloads([view("5", title="Five", runs=runs)],
                             [card(5, "Done", "DONE", title="Five"), card(11, "In Progress", title="Eleven")])
        responses["/api/tour"] = {"body": {"status": "not_started"}}
        responses["/api/tour:POST"] = {"body": {"status": "skipped"}}
        responses["/api/inspect/5"] = {"body": {"report": {"task_id": "5", "runs": [
            {"run_id": "5-plan", "provider": "codex", "role": "planner",
             "narrative": {"text": "Recorded plan."}, "actions": [], "messages": []}]}}}
        shots = self.page("", responses, [
            {"snapshot": "chosen"},
            {"click": "#tour-open"}, {"snapshot": "tour"},
            {"eval": "__tick(3000)"}, {"wait": 80}, {"snapshot": "tour_refreshed"},
            {"click": "#tour-close"}, {"wait": 80}, {"snapshot": "after"},
        ], fake_timers=True)
        # One active task: its number as plain text, no list.
        self.assertEqual((shots["chosen"]["picker"]["single"], shots["chosen"]["picker"]["dropdown"]), ("#11", False))
        self.assertEqual(shots["chosen"]["current"], "Task #11 · Eleven")
        for name in ("tour", "tour_refreshed"):
            self.assertTrue(shots[name]["tour"]["open"])
            self.assertIsNone(shots[name]["picker"]["stored"])
        after = shots["after"]
        self.assertEqual((after["picker"]["stored"], after["current"]), (None, "Task #11 · Eleven"))
        self.assertEqual((after["picker"]["label"], after["picker"]["single"], after["picker"]["name"]),
                         ("Task shown", "#11", "Eleven"))
        self.assertEqual(after["requests"], [{"path": "/api/tour", "method": "POST", "body": {"status": "skipped"}}])


if __name__ == "__main__":
    unittest.main()


@unittest.skipUnless(JSDOM, 'jsdom required')
class CanonicalLatestCompletion(BoardFixture):
    page = ui.CompanionPage.page

    def response(self, *, newer=True, unknown=False):
        old=card(113,'Done','DONE',title='Orchestrated task')
        old['closure']={'kind':'automatic','at':'2026-11-06T18:52:58Z'}
        cards=[old]
        if newer:
            direct=card(5,'Done','DONE',title='Direct Codex task')
            direct['closure']={'kind':'codex','at':'invalid' if unknown else '2026-11-08T05:46:57Z'}
            direct['completion']={'label':'Completed by Codex'}
            cards.append(direct)
        # The newer completion deliberately has no model-run view or telemetry.
        return payloads([view('113',runs=[done('113-run','claude','writer',T(50,0))])],cards)

    def test_canonical_direct_completion_wins_without_model_telemetry(self):
        shots=self.page('#observability',self.response(),[{'eval': '''
const summary=document.getElementById('latest-completed-task');
if(!summary.textContent.includes('#5')||!summary.textContent.includes('Completed by Codex')) throw Error('direct completion omitted');
if(!document.getElementById('overview').textContent.includes('Task #5')||document.querySelector('#overview .usage')) throw Error('fabricated direct telemetry');
'''},{'snapshot':'direct'}])
        self.assertEqual(shots['direct']['requests'],[])

    def test_explicit_older_selection_survives_refresh_while_latest_advances(self):
        updated=self.response()
        steps=[{'eval': "if(!document.getElementById('latest-completed-task').textContent.includes('#113')) throw Error('initial completion');"},
            {'respond':'/api/board','with':updated['/api/board']},
            {'respond':'/api/observability','with':updated['/api/observability']},
            {'eval':'__tick(3000)'},{'wait':40},
            {'eval': '''
if(!document.getElementById('latest-completed-task').textContent.includes('#5')) throw Error('summary did not refresh');
if(!document.getElementById('overview').textContent.includes('Task #113')||document.getElementById('task-picker-label').textContent!=='Task shown') throw Error('history selection lost/mislabeled');
'''},{'snapshot':'history'}]
        shots=self.page('#observability',self.response(newer=False),steps,fake_timers=True,
                        storage={'harmony.observability.task':'113'})
        self.assertEqual(shots['history']['picker']['stored'],'113')
        self.assertEqual(shots['history']['requests'],[])

    def test_selecting_older_history_does_not_change_latest_summary(self):
        shots=self.page('#observability',self.response(),[{'select':'#task-select','value':'113'},
            {'eval': '''
if(!document.getElementById('latest-completed-task').textContent.includes('#5')) throw Error('selected task became latest');
if(document.getElementById('task-picker-label').textContent!=='Task shown') throw Error('history labeled latest');
'''},{'snapshot':'older'}])
        self.assertEqual(shots['older']['requests'],[])

    def test_missing_timestamps_do_not_fall_back_to_model_activity(self):
        responses=self.response(unknown=True)
        responses['/api/board']['body']['cards'][0]['closure']['at']=None
        shots=self.page('#observability',responses,[{'eval': '''
const text=document.getElementById('latest-completed-task').textContent;
if(!text.includes('unavailable')||text.includes('#113')) throw Error('model time substituted for task completion');
'''},{'snapshot':'unknown'}])
        self.assertEqual(shots['unknown']['requests'],[])

    def test_single_to_history_dropdown_preserves_keyboard_focus(self):
        updated=self.response()
        self.page('#observability',self.response(newer=False),[
            {'eval': "document.getElementById('task-single').focus();"},
            {'respond':'/api/board','with':updated['/api/board']},
            {'eval':'__tick(3000)'},{'wait':40},
            {'eval': "if(document.activeElement.id!=='task-select') throw Error('focused task number hidden without focus transfer');"},
            {'snapshot':'expanded'}],fake_timers=True)
