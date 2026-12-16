import unittest
from unittest.mock import patch

from scripts.workers.ean_progress import GitHubProgress, initial_state, MAX_SAVE_ATTEMPTS


class CheckpointConflictTests(unittest.TestCase):
    def test_other_shops_branch_conflicts_retry_longer_than_old_three_attempts(self):
        store = GitHubProgress('rockinoutrecords')
        store.sha = 'unchanged-own-file'
        attempts = []
        def api(method, path, payload=None):
            self.assertEqual(method, 'PUT')
            attempts.append(payload)
            if len(attempts) < MAX_SAVE_ATTEMPTS:
                raise RuntimeError('gh: branch moved while updating another shop (HTTP 409)')
            return {'content': {'sha': 'saved'}}
        with patch.object(store, '_api', side_effect=api), patch.object(store, 'load', return_value=initial_state('rockinoutrecords')), patch('scripts.workers.ean_progress.time.sleep') as wait:
            store.save(initial_state('rockinoutrecords'))
        self.assertEqual(len(attempts), MAX_SAVE_ATTEMPTS)
        self.assertEqual(wait.call_count, MAX_SAVE_ATTEMPTS-1)
        self.assertEqual(store.sha, 'saved')
        self.assertTrue(all(1 <= call.args[0] <= 8 for call in wait.call_args_list))

    def test_same_shop_conflict_blocks_followup_finally_write(self):
        store = GitHubProgress('rockinoutrecords')
        store.sha = 'old-own-file'
        def load():
            store.sha = 'changed-own-file'
            return initial_state('rockinoutrecords')
        with patch.object(store, '_api', side_effect=RuntimeError('HTTP 409')) as api, patch.object(store, 'load', side_effect=load):
            with self.assertRaisesRegex(RuntimeError, 'Another run changed'):
                store.save(initial_state('rockinoutrecords'))
            with self.assertRaisesRegex(RuntimeError, 'stale state'):
                store.save(initial_state('rockinoutrecords'))
            self.assertEqual(api.call_count, 1)

    def test_ambiguous_502_after_commit_is_confirmed_by_file_contents(self):
        store = GitHubProgress('rockinoutrecords')
        store.sha = 'old-own-file'
        state = initial_state('rockinoutrecords')
        state['budget'] = {'date': '2026-12-17', 'reserved': 100}
        api = patch.object(store, '_api', side_effect=RuntimeError('gh: Server Error (HTTP 502)'))
        def committed_load():
            store.sha = 'new-own-file'
            return state
        with api as request, patch.object(store, 'load', side_effect=committed_load):
            store.save(state)
        self.assertEqual(request.call_count, 1)
        self.assertEqual(store.sha, 'new-own-file')

    def test_uncommitted_502_retries_when_checkpoint_sha_is_unchanged(self):
        store = GitHubProgress('rockinoutrecords')
        store.sha = 'same-own-file'
        state = initial_state('rockinoutrecords')
        state['budget'] = {'date': '2026-12-17', 'reserved': 100}
        prior = initial_state('rockinoutrecords')
        def api(method, path, payload=None):
            if api.calls == 0:
                api.calls += 1
                raise RuntimeError('gh: Server Error (HTTP 502)')
            api.calls += 1
            return {'content': {'sha': 'saved'}}
        api.calls = 0
        with patch.object(store, '_api', side_effect=api), \
             patch.object(store, 'load', return_value=prior), \
             patch('scripts.workers.ean_progress.time.sleep') as wait:
            store.save(state)
        self.assertEqual(api.calls, 2)
        self.assertEqual(store.sha, 'saved')
        wait.assert_called_once()

    def test_non_conflict_error_is_not_retried(self):
        store = GitHubProgress('rockinoutrecords')
        with patch.object(store, '_api', side_effect=RuntimeError('HTTP 403')) as api:
            with self.assertRaises(RuntimeError): store.save(initial_state('rockinoutrecords'))
            self.assertEqual(api.call_count, 1)
