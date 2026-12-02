"""The installed tour uses one isolated bundle, with no real history dependency."""
import json
import os
import unittest
import threading
from unittest import mock
from pathlib import Path

from test_board_observability import BoardFixture, server
from test_companion_ui import CHROME, run_browser, setup_body


def example_steps(evidence, label):
    """All five screens, actual stage previews/disclosures, no tour history reads."""
    steps = [
        {"waitFor": "typeof obsLast!=='undefined' && obsLast!==null", "timeout": 20000},
        {"eval": "window.beforeTour={hash:location.hash,selection:obsSelection,stored:localStorage.getItem('harmony.observability.task'),realIds:JSON.stringify((obsLast?.views||[]).map(v=>v.task_id)),cards:JSON.stringify((obsLast?.cards||[]).map(c=>c.id)),background:getComputedStyle(document.querySelector('.shell')).backgroundImage}; window.historyReads=[]; window.fixtureReads=0; window.inExample=false; const originalFetch=window.fetch; window.fetch=(path,options)=>{if(inExample && /^\\/api\\/(board|observability|inspect|tasks|queue)(?:\\/|$)/.test(path)){historyReads.push(path);return new Promise(()=>{});} if(path==='/tour-card-fixtures.json') fixtureReads++; return originalFetch(path,options);}; window.assertTourMode=()=>{if(!document.body.classList.contains('tour-active') || document.querySelector('.tour-brand').textContent!=='Tour · Example data') throw Error('persistent tour label/mode missing'); const tint=getComputedStyle(document.querySelector('.shell')).backgroundImage; if(!tint.includes('16, 26, 45') || (window.tourTint && window.tourTint!==tint)) throw Error('inconsistent blue surround'); window.tourTint=tint; if(getComputedStyle(document.getElementById('product-tour')).backgroundColor!==getComputedStyle(document.getElementById('setup-wizard')).backgroundColor) throw Error('dialog background differs from Setup');};"},
        {"click": "#tour-open"},
        {"eval": "inExample=true; assertTourMode(); if(document.getElementById('panel-observability').getBoundingClientRect().height || document.getElementById('inspect').getBoundingClientRect().height) throw Error('real panel visible behind intro'); if(document.getElementById('completion-popup').getBoundingClientRect().height || document.getElementById('run-state').getBoundingClientRect().height) throw Error('real status leaks into tour'); if(document.getElementById('tour-count').textContent!=='1 of 5') throw Error('intro missing');"},
        {"screenshot": str(evidence / (label + "-intro.png"))},
        {"click": "#tour-next"},
        {"waitFor": "document.querySelector('#tour-demo .card[data-id=\"9101\"]') && document.getElementById('tour-loading').hidden"},
    ]
    steps += [{"eval": "if(document.querySelector('#tour-demo .card').dataset.stage!=='Next' || document.querySelector('#tour-demo-controls button[aria-pressed=true]').textContent.trim()!=='To Do') throw Error('Tasks tour did not start at To Do'); if(document.querySelector('#tour-skip')) throw Error('Skip button retained');"}]
    for n, stage, color in ((1, 'Next', 'rgb(236, 236, 238)'), (2, 'In Progress', 'rgb(110, 168, 254)'), (3, 'Blocked', 'rgb(255, 180, 84)'), (4, 'Done', 'rgb(86, 211, 100)')):
        steps += [{"click": f"#tour-demo-controls button:nth-child({n})"},
                  {"eval": f"assertTourMode(); var sample=document.querySelector('#tour-demo .card[data-id=\\\"9101\\\"]'); if(!sample || sample.dataset.stage!=={stage!r} || getComputedStyle(sample).borderLeftColor!=={color!r}) throw Error('missing/incorrect task stage'); if(getComputedStyle(sample.closest('.lane').querySelector('h2')).color!=={color!r}) throw Error('incorrect stage heading color'); if(document.querySelectorAll('#tour-demo .card').length!==1 || [...document.querySelectorAll('#tour-demo button')].some(b=>!b.disabled) || document.querySelector('#tour-demo a[href]')) throw Error('sample controls/identity leaked');".replace('\\\"','\"')},
                  {"screenshot": str(evidence / (label + f"-tasks-{n}.png"))}]
    steps += [
        {"click": "#tour-next"},
        {"waitFor": "document.querySelector('#tour-example .usage-row') && document.getElementById('tour-loading').hidden"},
        {"eval": "assertTourMode(); const usage=document.querySelector('#tour-example .usage').textContent; for(const role of ['Planner','Implementer','Reviewer','Correction']) if(!usage.includes(role)) throw Error('missing role '+role); if(!usage.includes('Codex') || !usage.includes('Claude')) throw Error('missing providers'); if(!document.querySelector('#tour-example .current h2').textContent.includes('#9101')) throw Error('wrong example identity'); if(document.getElementById('recent-completions').getBoundingClientRect().height) throw Error('recent results on Observability');"},
        {"screenshot": str(evidence / (label + "-observability.png"))},
        {"click": "#tour-next"},
        {"waitFor": "document.getElementById('tour-count').textContent==='4 of 5' && document.getElementById('tour-loading').hidden"},
        {"eval": "assertTourMode(); if(document.querySelector('#tour-example [data-inspect]') || document.querySelector('#tour-example a[href^=\"#inspect/\"]')) throw Error('example has real route');"},
        {"screenshot": str(evidence / (label + "-inspect-entry.png"))},
        {"click": "#tour-next"},
        {"waitFor": "document.querySelector('#tour-example-report .execution-entry[data-run-id=example-plan]') && document.getElementById('tour-loading').hidden"},
        {"eval": "assertTourMode(); const report=document.getElementById('tour-example-report'); if(document.getElementById('tour-example-overview').getBoundingClientRect().height) throw Error('overview not hidden'); const roles=[...report.querySelectorAll('.execution-entry')].map(n=>n.dataset.role); if(JSON.stringify(roles)!==JSON.stringify(['planner','writer','reviewer','correction','reviewer'])) throw Error('real execution phases missing'); for(const text of ['713,357','example/evidence/','Review PASS','Edit denied']) if(!report.textContent.includes(text)) throw Error('missing recorded detail '+text); if(document.getElementById('tour-example-title').textContent!=='Example report' || !document.getElementById('tour-example').textContent.includes('adapted from a completed run')) throw Error('adaptation label missing'); if(report.querySelector('.download-html') || document.querySelector('#tour-run-controls') || !report.querySelector('.download-logs').disabled || !document.getElementById('tour-next').hidden || document.getElementById('tour-finish').hidden) throw Error('obsolete tour substeps/exports');"},
        {"screenshot": str(evidence / (label + "-report.png"))},
        {"click": '#tour-example-report [data-detail-key="run-example-review-2"] > summary'},
        {"eval": "assertTourMode(); const detail=document.querySelector('#tour-example-report [data-detail-key=run-example-review-2]'); if(!detail.open || !getComputedStyle(detail).backgroundImage.includes('16, 26, 45')) throw Error('normal detail not interactive/blue');"},
        {"screenshot": str(evidence / (label + "-report-details.png"))},
        {"click": "#tour-back"},
        {"waitFor": "document.getElementById('tour-title').textContent==='Inspect' && document.getElementById('tour-loading').hidden"},
        {"click": "#tour-next"},
        {"waitFor": "document.getElementById('tour-loading').hidden && document.getElementById('tour-count').textContent==='5 of 5'"},
        {"eval": "new Promise(resolve=>setTimeout(resolve,3100))"},
        {"eval": "assertTourMode(); if(historyReads.length) throw Error('tour reads history '+historyReads); if(fixtureReads!==1) throw Error('fixture cache dependency/repeated load'); if(obsSelection!==beforeTour.selection || localStorage.getItem('harmony.observability.task')!==beforeTour.stored || JSON.stringify((obsLast?.views||[]).map(v=>v.task_id))!==beforeTour.realIds || JSON.stringify((obsLast?.cards||[]).map(c=>c.id))!==beforeTour.cards) throw Error('example leaked into real data'); if(document.documentElement.scrollWidth>innerWidth) throw Error('overflow'); inExample=false;"},
        {"click": "#tour-close"},
        {"waitFor": "!document.getElementById('product-tour').open && document.getElementById('tour-example').hidden"},
        {"eval": "if(document.body.classList.contains('tour-active') || getComputedStyle(document.querySelector('.shell')).backgroundImage!==beforeTour.background) throw Error('tour styling not removed'); if(!document.getElementById('run-state').getBoundingClientRect().height || location.hash!==beforeTour.hash || obsSelection!==beforeTour.selection || localStorage.getItem('harmony.observability.task')!==beforeTour.stored) throw Error('live state not restored'); if(document.querySelector('#overview [data-inspect=\"9101\"]') || document.querySelector('#lanes [data-id=\"9101\"]')) throw Error('sample leaked on exit');"},
    ]
    steps += [
        {"click": "#tour-open"},
        {"eval": "inExample=true;"},
        *[{"click": "#tour-next"} for _ in range(4)],
        {"waitFor": "document.getElementById('tour-count').textContent==='5 of 5' && document.getElementById('tour-loading').hidden"},
        {"eval": "assertTourMode(); inExample=false;"},
        {"key": "Escape"},
        {"waitFor": "!document.getElementById('product-tour').open"},
        {"eval": "if(document.body.classList.contains('tour-active') || getComputedStyle(document.querySelector('.shell')).backgroundImage!==beforeTour.background || location.hash!==beforeTour.hash) throw Error('dismissal did not restore live UI');"},
    ]
    return steps


@unittest.skipUnless(CHROME, "actual Chrome required for bundled tour proof")
class BundledTourBrowser(BoardFixture):
    def test_first_launch_repeat_skip_and_provider_destinations(self):
        origin = f"http://127.0.0.1:{self.port}"
        def browser(steps):
            result = run_browser(self, origin=origin, steps=[{"viewport": {"width": 1280, "height": 900}}, {"goto": "#observability"}, *steps])
            self.assertEqual(result["errors"], [])
        browser([{"waitFor": "tourDialog.open && !setupDialog.open"}])
        self.assertEqual(self.httpd.tour_state()["status"], "started")
        self.assertFalse(json.loads(self.request("POST", "/api/tour", {"status": "started"})[1])["claimed"])
        browser([{"waitFor": "obsLast !== null && setupResponseKey !== null && !tourDialog.open && !setupDialog.open"},
                 {"click": "#tour-open"}, {"click": "#tour-close"},
                 {"waitFor": "tourPreference === 'skipped' && !tourDialog.open"}])
        self.assertEqual(self.httpd.tour_state()["status"], "skipped")

        for connected, primary, secondary in [
            ((), "Connect Codex", "Connect Claude Code"),
            (("codex",), "Go to Tasks", "Connect Claude Code"),
            (("claude",), "Go to Tasks", "Connect Codex"),
            (("codex", "claude"), "Go to Tasks", None),
        ]:
            with self.subTest(connected=connected):
                def setup(*, check_auth=False):
                    auth = {p: "authenticated" for p in connected} if check_auth else {}
                    return setup_body(auth=auth)
                with mock.patch.object(self.httpd, "setup_state", side_effect=setup):
                    for action in (["finish", "alternative"] if secondary else ["finish"]):
                        label = secondary if action == "alternative" else primary
                        destination = "codex" if label == "Connect Codex" else "claude"
                        browser([{"waitFor": "obsLast !== null && setupResponseKey !== null && !tourDialog.open && !setupDialog.open"},
                                 {"click": "#tour-open"}, *[{"click": "#tour-next"} for _ in range(4)],
                                 {"waitFor": f"document.querySelector('#tour-finish').textContent === {primary!r} && !document.querySelector('#tour-finish').disabled"},
                                 {"eval": ("if (!document.querySelector('#tour-alternative').hidden) throw Error('unexpected alternate')"
                                           if not secondary else f"if (document.querySelector('#tour-alternative').hidden || document.querySelector('#tour-alternative').textContent !== {secondary!r}) throw Error('wrong alternate')")},
                                 {"click": "#tour-" + action},
                                 {"waitFor": ("location.hash === '#kanban' && !tourDialog.open && !setupDialog.open"
                                              if label == "Go to Tasks" else
                                              f"setupDialog.open && document.activeElement.closest('[data-provider={destination}]') && !document.querySelector('#setup-troubleshooting').open")},
                                 {"eval": "if(performance.getEntriesByType('resource').some(r=>r.name.includes('/api/codex-tool-consent'))) throw Error('onboarding requested tool consent')"}])
        self.assertEqual(self.httpd.tour_state()["status"], "completed")

    def test_cold_tour_does_not_wait_for_initial_history_response(self):
        evidence = Path(os.environ.get("HARMONY_BROWSER_EVIDENCE", self.tmp / "browser"))
        evidence.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.request("POST", "/api/setup", {"dismissed": True})[0], 200)
        gate = threading.Event()
        original = server.observability_payload
        def blocked(*args, **kwargs):
            gate.wait(30)
            return original(*args, **kwargs)
        try:
            with mock.patch.object(server, "observability_payload", side_effect=blocked):
                steps = [{"viewport": {"width": 390, "height": 844}}, {"goto": "#observability", "storage": {}},
                         {"waitFor": "typeof tourDialog!=='undefined'"},
                         {"eval": "if(obsLast!==null) throw Error('history was not held');"}]
                steps += example_steps(evidence, "cold-history-held")[1:]
                result = run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=steps)
                self.assertEqual(result["errors"], [])
        finally:
            gate.set()

    def test_same_example_in_populated_and_empty_workspace_with_fresh_storage(self):
        evidence = Path(os.environ.get("HARMONY_BROWSER_EVIDENCE", self.tmp / "browser"))
        evidence.mkdir(parents=True, exist_ok=True)
        self.assertEqual(self.request("POST", "/api/setup", {"dismissed": True})[0], 200)
        self.assertEqual(self.request("POST", "/api/tour", {"status": "skipped"})[0], 200)
        # Give the populated workspace an explicit non-default selection to restore.
        ticket = self.workflow / "tickets/3.json"
        data = json.loads(ticket.read_text()); data["status"] = "IMPLEMENTING"
        ticket.write_text(json.dumps(data))
        results = []
        for case in ("populated", "empty"):
            if case == "empty":
                for folder in (self.workflow / "tickets", self.runs):
                    for path in folder.glob("*.json"):
                        path.unlink()  # only this test's temporary fixture data
            for width in (1280, 390):
                label = case + "-" + str(width)
                steps = [{"viewport": {"width": width, "height": 844}},
                         {"goto": "#observability", "storage": {"harmony.observability.task": "3"} if case == "populated" else {}}]
                steps += example_steps(evidence, label)
                result = run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=steps)
                self.assertEqual(result["errors"], [])
                results.append({"case": case, "width": width, "result": result})
        (evidence / "proof.json").write_text(json.dumps(results, indent=2))
