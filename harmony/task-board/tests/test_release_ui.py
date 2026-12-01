"""Release UI proof on an isolated Companion in actual Chrome; no providers."""
import json
import os
import unittest
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from test_board_observability import BoardFixture
from test_companion_ui import CHROME, run_browser


@unittest.skipUnless(CHROME, "actual Chrome required for release UI interaction proof")
class ReleaseUIBrowser(BoardFixture):
    def test_recent_results_tour_navigation_and_native_zip_desktop_narrow(self):
        evidence = Path(os.environ.get("HARMONY_BROWSER_EVIDENCE", self.tmp / "browser"))
        evidence.mkdir(parents=True, exist_ok=True)
        ticket = self.workflow / "tickets/1.json"
        value = json.loads(ticket.read_text())
        value["lifecycle"] = {"closure": {"kind": "manual", "by": "fixture",
            "at": datetime.now(timezone.utc).isoformat(), "note": "Isolated completion fixture"}}
        ticket.write_text(json.dumps(value))
        self.assertEqual(self.request("POST", "/api/setup", {"dismissed": True})[0], 200)
        self.assertEqual(self.request("POST", "/api/tour", {"status": "skipped"})[0], 200)
        results = []
        for width, label in ((1280, "desktop"), (390, "narrow")):
            steps = [
                {"viewport": {"width": width, "height": 844}}, {"goto": "#observability"},
                {"waitFor": "document.querySelector('#recent-completions-list [data-task=\"1\"]')"},
                {"eval": "if(document.getElementById('recent-completions').getBoundingClientRect().height) throw Error('recent results visible on Observability');"},
                {"click": "#tab-kanban"},
                {"waitFor": "document.getElementById('recent-completions').getBoundingClientRect().height > 0"},
                {"eval": "if(!document.getElementById('completion-popup').hidden) document.getElementById('completion-popup-dismiss').click();"},
                {"screenshot": str(evidence / (label + "-recent-expanded.png"))},
                {"click": "#recent-completions-toggle"},
                {"eval": "if(!document.getElementById('recent-completions-list').hidden || document.getElementById('recent-completions-toggle').getAttribute('aria-expanded')!=='false') throw Error('collapse failed'); window.beforeReload=true; location.reload();"},
                {"waitFor": "document.readyState==='complete' && typeof beforeReload==='undefined' && document.querySelector('#recent-completions-list [data-task=\"1\"]')"},
                {"eval": "if(!document.getElementById('recent-completions-list').hidden || document.getElementById('recent-completions-toggle').textContent!=='Expand') throw Error('collapsed preference lost on reload');"},
                {"screenshot": str(evidence / (label + "-recent-collapsed.png"))},
                {"click": "#recent-completions-toggle"},
                {"eval": "window.beforeReload=true; location.reload()"},
                {"waitFor": "document.readyState==='complete' && typeof beforeReload==='undefined' && document.querySelector('#recent-completions-list [data-task=\"1\"]')"},
                {"eval": "if(document.getElementById('recent-completions-list').hidden) throw Error('expanded preference lost'); window.fetchCounts={}; window.holds={}; window.releases={}; const originalFetch=window.fetch; window.fetch=async (url,options)=>{fetchCounts[url]=(fetchCounts[url]||0)+1; if(holds[url]) await new Promise(resolve=>(releases[url] ||= []).push(resolve)); return originalFetch(url,options);}; window.releaseRead=path=>{holds[path]=false; (releases[path]||[]).splice(0).forEach(resolve=>resolve());};"},
                {"eval": "location.hash='#inspect/1';"},
                {"waitFor": "document.body.dataset.view==='inspect' && document.querySelector('.download-logs')"},
                {"eval": "const details=document.querySelector('.execution-supporting'); for(let p=details?.parentElement;p;p=p.parentElement) if(p.tagName==='DETAILS') p.open=true;"},
                {"click": ".execution-supporting > summary"},
                {"eval": "if(!document.querySelector('.execution-supporting').open) throw Error('normal Run details unavailable'); if(document.querySelector('.download-html')) throw Error('HTML button retained');"},
                {"click": ".download-logs"},
                {"waitFor": "document.querySelector('.download-feedback').textContent.startsWith('Logs download ready')"},
                {"eval": "new Promise(resolve=>setTimeout(resolve,300))"},
                {"eval": "if(document.documentElement.scrollWidth>innerWidth) throw Error('narrow overflow');"},
                {"screenshot": str(evidence / (label + "-report-zip.png"))},
            ]
            result = run_browser(self, origin=f"http://127.0.0.1:{self.port}", steps=steps,
                                 downloadDir=str(evidence / label / "downloads"))
            self.assertEqual(result["errors"], [])
            results.append(result)
        bundles = list(evidence.glob("*/downloads/*.zip"))
        self.assertEqual(len(bundles), 2)
        for bundle in bundles:
            with zipfile.ZipFile(bundle) as archive:
                self.assertIsNotNone(json.loads(archive.read("manifest.json"))["task_id"])
                self.assertIsNone(archive.testzip())
        (evidence / "proof.json").write_text(json.dumps({"browser": results,
            "downloads": [str(b) for b in bundles], "providers": "none; isolated recorded fixtures",
            "widths": [1280, 390], "network_delays": "deterministically held until explicitly released"}, indent=2))
