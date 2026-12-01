"""Elapsed display with deterministic timestamps and no live workers."""
import test_toolbar_refresh as toolbar


class TaskElapsedUI(toolbar.ToolbarRefresh):
    def test_clock_ticks_in_place_and_done_stays_frozen(self):
        responses = toolbar.responses()
        cards = responses['/api/board']['body']['cards']
        cards[0]['elapsed'] = {'state': 'running', 'started_at': '2000-01-01T00:00:00Z'}
        cards[1]['elapsed'] = {'state': 'frozen', 'started_at': '2000-01-01T00:00:00Z',
                               'ended_at': '2000-01-01T00:30:00Z'}
        cards[1]['observability'] = {'line': '10m 00s'}
        self.page([
            {'eval': """const [running, done] = document.querySelectorAll('.task-elapsed');
                if (done.textContent !== 'Elapsed 30m 00s') throw Error('wrong frozen elapsed');
                if (done.nextElementSibling.textContent !== 'Provider runs · 10m 00s') throw Error('provider label');
                window.runningClock = running;
                Date.now = () => Date.parse('2000-01-01T00:10:00Z');"""},
            {'eval': """await __app.refreshLive();
                if (runningClock.textContent !== 'Elapsed 10m 00s') throw Error('clock did not tick');
                if (document.querySelector('[data-elapsed-start]') !== runningClock) throw Error('card rebuilt');
                if (document.querySelector('.task-elapsed:not([data-elapsed-start])').textContent !== 'Elapsed 30m 00s')
                    throw Error('frozen clock moved');"""},
        ], responses)
