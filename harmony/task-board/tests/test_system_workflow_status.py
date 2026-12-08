"""Header controller state and queue stage, with no live control mutations."""
from test_toolbar_refresh import ToolbarRefresh, responses, queue


class SystemWorkflowStatus(ToolbarRefresh):
    def test_header_states_are_controller_owned_on_both_tabs(self):
        steps = []
        for state, system, label in [('stopped', None, 'Paused'), ('idle', 'ready', 'Ready'),
                                      ('idle', 'running', 'Workflow active'), ('stopping', None, 'Stopping…'),
                                      ('idle', 'unknown', 'Status unknown')]:
            q = queue(state)
            q['orchestration']['system_state'] = system
            steps += [{'respond': '/api/queue', 'with': {'body': {'queue': q}}},
                      {'eval': "await __app.loadOrchestration();if(document.getElementById('run-state-text').textContent!==" + repr(label) + ")throw Error('wrong controller state');"}]
        steps += [{'click': '#tab-observability'}, {'eval': "await __app.loadOrchestration();if(document.getElementById('run-state-text').textContent!=='Status unknown')throw Error('tab overwrote controller');"}]
        self.page(steps)

    def test_queue_stage_is_concise_and_separate_from_header(self):
        r = responses()
        q = queue('stopped')
        q.update(available=True, state='paused', message='Automatic dispatch paused',
                 entries=[{'task_id':7, 'position':1, 'title':'Fixture', 'eligible':False, 'reason':'approval needed'}])
        r['/api/queue'] = {'body': {'queue': q}}
        r['/api/board']['body']['queue'] = q
        self.page([{'eval': "if(document.getElementById('exec-queue-state').textContent!=='Workflow · Approval required')throw Error('stage missing');if(document.getElementById('run-state-text').textContent!=='Paused')throw Error('wrong system state');"}], r)

from test_task_kickoff import QueueFixture, todo_ticket

class ControllerSystemState(QueueFixture):
    def test_ready_without_workers_and_running_only_with_worker_lock(self):
        self.assertEqual(self.queue()['orchestration']['system_state'], 'ready')
        self.write(todo_ticket())
        self.start()
        self.assertEqual(self.queue()['orchestration']['system_state'], 'running')
        self.worker_exits()
        # Historical launching snapshot alone must not report Running.
        self.assertEqual(self.queue()['orchestration']['system_state'], 'ready')
