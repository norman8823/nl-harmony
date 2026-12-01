"""Kanban uses chat intake; existing task management stays in place."""
import unittest
import test_companion_ui as ui
from test_board_observability import BoardFixture

@unittest.skipUnless(ui.JSDOM, 'jsdom required')
class ChatOnlyKanban(BoardFixture):
    page = ui.CompanionPage.page

    def response(self, ready=True, cards=None):
        responses=ui.payloads([], cards or [])
        responses['/api/setup']={'body':ui.setup_body(missing=() if ready else ('codex_connection',), dismissed=True)}
        return responses

    def test_empty_connected_board_guides_chat_and_missing_setup_keeps_guidance(self):
        for ready in (True,False):
            self.page('#kanban',self.response(ready),[{'eval':f'''
if(document.getElementById('new-card')||document.getElementById('f-criteria')) throw Error('creation UI remains');
const guidance=document.getElementById('board-empty-guidance');
if(guidance.hidden!=={str(not ready).lower()}) throw Error('incorrect empty guidance');
if(guidance.textContent!=='Tell Codex or Claude what you want to build or fix. Your tasks and progress will appear here.') throw Error('copy');
if(!document.getElementById('setup-wizard')) throw Error('setup removed');
'''},{'snapshot':'empty'}])

    def test_chat_originated_card_appears_on_refresh_without_creation_form(self):
        updated=self.response(cards=[ui.card(117,'In Progress',title='Chat-originated request')])
        self.page('#kanban',self.response(),[
            {'respond':'/api/board','with':updated['/api/board']},
            {'eval':'__tick(3000)'},{'wait':50},
            {'eval':"if(!document.querySelector('#lanes [data-id=\"117\"]')||!document.getElementById('board-empty-guidance').hidden) throw Error('chat intake not rendered');"},
            {'snapshot':'updated'}],fake_timers=True)

    def test_existing_controls_and_tour_have_no_creation_path(self):
        shots=self.page('#kanban',self.response(cards=[ui.card(117,'In Progress',title='Existing task')]),[
            {'eval':"if(!document.querySelector('#lanes [data-id=\"117\"] .inspect')||!document.querySelector('#lanes [data-id=\"117\"] .cancel')) throw Error('existing controls removed');"},
            {'click':'#tour-open'},{'click':'#tour-next'},{'wait':50},
            {'eval':"if(document.querySelector('#new-card')||[...document.querySelectorAll('button')].some(b=>/add (a )?task/i.test(b.textContent))) throw Error('tour creation button');"},
            {'click':'#tour-close'},{'snapshot':'after'}])
        self.assertFalse(shots['after']['editor']['open'])
        self.assertEqual(shots['after']['requests'],[{'path':'/api/tour','method':'POST','body':{'status':'skipped'}}])
